"""关联引擎：把命中的账号按证据链聚成实体，按置信度排序。

证据权重（用户定方向）：邮箱实证 > 同头像 > 简介互链 > 同显示名 > 同用户名（加分项）。
同用户名只作低置信加分，不单独支撑高置信结论。
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:129.0) Gecko/20100101 Firefox/129.0"}
FETCH_LIMIT = 60
FETCH_WORKERS = 8
FETCH_TIMEOUT = 8

# 证据类型 -> 权重。实体置信度 = 1 - Π(1 - w)，封顶 0.98。
WEIGHTS = {"email": 0.9, "avatar": 0.8, "bio": 0.7, "name": 0.35, "user": 0.15}
_CAP = 0.98

EMAIL_SITES = ("Gravatar", "GitHub Commits")


def _norm_url(url: str) -> str:
    try:
        parsed = urlparse(url)
        if not parsed.netloc:
            return ""
        return parsed.netloc.lower() + parsed.path.rstrip("/").lower()
    except ValueError:
        return ""


def _account_name(url: str) -> str:
    path = urlparse(url or "").path.strip("/").lower()
    return path.rsplit("/", 1)[-1] if path else ""


class _PageParser(HTMLParser):
    """抓标题/显示名/头像地址/链接/正文，供证据比对。"""

    def __init__(self):
        super().__init__()
        self.title = ""
        self.in_title = False
        self.display: str | None = None
        self.author: str | None = None
        self.image: str | None = None
        self.hrefs: list[str] = []
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            content = attrs.get("content") or ""
            if content:
                if key == "og:title" and self.display is None:
                    self.display = content
                elif key == "author" and self.author is None:
                    self.author = content
                elif key in ("og:image", "twitter:image") and self.image is None:
                    self.image = content
        elif tag == "img" and self.image is None:
            src = attrs.get("src") or ""
            if "avatar" in src.lower() or "profile" in src.lower():
                self.image = src
        elif tag == "a" and attrs.get("href"):
            self.hrefs.append(attrs["href"])

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title and not self.title:
            self.title = data.strip()
        else:
            self.text.append(data)


def _fetch(member: dict) -> dict | None:
    """抓档案页，提取显示名/头像哈希/链接/正文。失败返回 None（只少一项证据）。"""
    url = member.get("url") or ""
    if not url.startswith("http"):
        return None
    try:
        response = requests.get(url, headers=UA, timeout=FETCH_TIMEOUT)
        if response.status_code >= 300 or not response.text:
            return None
        parser = _PageParser()
        try:
            parser.feed(response.text[:400_000])
        except Exception:
            pass
    except requests.exceptions.RequestException:
        return None

    avatar_md5 = ""
    if parser.image:
        image_url = urljoin(url, parser.image)
        try:
            img = requests.get(image_url, headers=UA, timeout=FETCH_TIMEOUT)
            if img.status_code == 200 and len(img.content) <= 5 * 1024 * 1024:
                avatar_md5 = hashlib.md5(img.content).hexdigest()
        except (requests.exceptions.RequestException, OSError):
            pass
    return {
        "display": (parser.display or parser.author or "").strip(),
        "title": parser.title,
        "avatar_md5": avatar_md5,
        "hrefs": [urljoin(url, href) for href in parser.hrefs],
        "text": " ".join(parser.text)[:20_000],
    }


def _collect_members(results: list[dict]) -> tuple[list[dict], list[dict]]:
    """(成员, 邮箱锚点成员下标)。成员 = 命中档案 + Gravatar 互链账号线索，按 URL 去重。"""
    members: list[dict] = []
    seen: set[str] = set()
    anchors: list[int] = []

    def add(site: str, url: str, ident: str, lead: bool = False) -> int:
        key = _norm_url(url)
        if not key or key in seen:
            return -1
        seen.add(key)
        members.append({"site": site, "url": url, "ident": ident, "lead": lead})
        return len(members) - 1

    for result in results:
        if result.get("status") != "found":
            continue
        evidence = result.get("evidence") or {}
        site = result.get("site") or ""
        ident = result.get("ident") or ""
        own_index = add(site, result.get("url") or "", ident)
        if site in EMAIL_SITES:
            anchors.append(own_index if own_index >= 0 else _find_member(members, result.get("url")))
            continue
        if evidence.get("via") == "gravatar":
            for account in evidence.get("accounts") or []:
                if account.get("url"):
                    add((account.get("domain") or "").title() or "Gravatar 链接", account["url"], ident, lead=True)
    return members, [i for i in anchors if i is not None and i >= 0]


def _find_member(members: list[dict], url: str) -> int:
    key = _norm_url(url)
    for i, member in enumerate(members):
        if _norm_url(member["url"]) == key:
            return i
    return -1


class _DSU:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> bool:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        self.parent[rb] = ra
        return True


def build_correlation(results: list[dict]) -> dict:
    """已完成查询的 wire 结果 → 实体列表（置信度降序）+ 未关联计数。"""
    members, anchors = _collect_members(results)
    email_mode = any((r.get("site") in EMAIL_SITES) or ((r.get("ident") or "").find("@") >= 0) for r in results)
    if len(members) < 2:
        singles = len(members)
        return {"mode": "email" if email_mode else "username", "entities": [], "singles": singles, "fetched": 0}

    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        pages = list(pool.map(_fetch, members[:FETCH_LIMIT]))
    n = min(len(members), FETCH_LIMIT)

    dsu = _DSU(len(members))
    edge_kinds: list[tuple[int, int, str]] = []
    seen_pairs: set[tuple[int, int, str]] = set()

    def link(i: int, j: int, kind: str):
        if i < 0 or j < 0 or i == j:
            return
        pair = (min(i, j), max(i, j), kind)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            edge_kinds.append((i, j, kind))
        dsu.union(i, j)

    # 邮箱实证：Gravatar 互链账号 / GitHub 提交登录名 ↔ 扫站命中的同位档案
    for result in results:
        if result.get("status") != "found":
            continue
        evidence = result.get("evidence") or {}
        verified_urls: list[str] = []
        if evidence.get("via") == "gravatar":
            verified_urls = [a.get("url") or "" for a in evidence.get("accounts") or []]
        elif evidence.get("via") == "github" and evidence.get("login"):
            verified_urls = [f"https://github.com/{evidence['login']}"]
        if not verified_urls:
            continue
        anchor = _find_member(members, result.get("url") or "")
        for verified in verified_urls:
            for i, member in enumerate(members):
                if member.get("lead"):
                    continue  # 线索本身不作为互证对象
                if _norm_url(member["url"]) and _norm_url(member["url"]) == _norm_url(verified):
                    link(anchor, i, "email")

    for i in range(n):
        page = pages[i]
        if page is None:
            continue
        # 同头像 / 同显示名
        if page["avatar_md5"]:
            for j in range(i):
                if pages[j] and pages[j]["avatar_md5"] == page["avatar_md5"]:
                    link(i, j, "avatar")
        name = _clean_name(page["display"] or page["title"])
        if len(name) >= 3:
            for j in range(i):
                if pages[j] and _clean_name(pages[j]["display"] or pages[j]["title"]) == name:
                    link(i, j, "name")
        # 简介互链：A 的链接指向 B 的档案，或正文提到 B 的标识符（仅跨标识符有效）
        href_keys = {_norm_url(href) for href in page["hrefs"]}
        for j, other in enumerate(members[:n]):
            if j == i:
                continue
            other_key = _norm_url(other["url"])
            if other_key and other_key in href_keys:
                link(i, j, "bio")
            elif other["ident"] != members[i]["ident"] and len(other["ident"]) >= 4 and re.search(
                rf"(?<![A-Za-z0-9._@-]){re.escape(other['ident'])}(?![A-Za-z0-9._@-])", page["text"], re.IGNORECASE
            ):
                link(i, j, "bio")

    # 同用户名（跨标识符才有效）：最低权重的加分类证据
    by_account: dict[str, list[int]] = defaultdict(list)
    for i, member in enumerate(members[:n]):
        name = _account_name(member["url"])
        if len(name) >= 3:
            by_account[name].append(i)
    for group in by_account.values():
        for a in group:
            for b in group:
                if a < b and members[a]["ident"] != members[b]["ident"]:
                    link(a, b, "user")

    components: dict[int, list[int]] = defaultdict(list)
    for i in range(len(members)):
        components[dsu.find(i)].append(i)

    entities = []
    singles = 0
    for indices in components.values():
        kinds = [kind for (i, j, kind) in edge_kinds if i in indices and j in indices]
        if len(indices) == 1:
            member = members[indices[0]]
            if member.get("lead"):
                # 没有互证对象但来自邮箱实证的线索，单独列出
                entities.append({
                    "confidence": WEIGHTS["email"],
                    "label": member["site"],
                    "members": [{"site": member["site"], "url": member["url"], "ident": member["ident"]}],
                    "evidence": {"email": 1},
                })
            else:
                singles += 1
            continue
        confidence = 1.0
        for kind in set(kinds):
            confidence *= 1 - WEIGHTS[kind]
        confidence = round(min(1 - confidence, _CAP), 2)

        site_counts = Counter(members[i]["site"] for i in indices if not members[i].get("lead"))
        label = site_counts.most_common(1)[0][0] if site_counts else members[indices[0]]["ident"]
        entities.append({
            "confidence": confidence,
            "label": label,
            "members": [{"site": members[i]["site"], "url": members[i]["url"], "ident": members[i]["ident"]} for i in sorted(indices)],
            "evidence": dict(Counter(kinds)),
        })

    entities.sort(key=lambda e: e["confidence"], reverse=True)
    return {"mode": "email" if email_mode else "username", "entities": entities, "singles": singles, "fetched": sum(1 for p in pages if p)}


def _clean_name(name: str) -> str:
    cleaned = re.sub(r"\s*[|·—-]\s*(profile|home|user|site).*", "", (name or "").strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", cleaned).strip().casefold()
