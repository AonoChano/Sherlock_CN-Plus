"""B 类站点甄别：随机用户名与站点宣称用户名（username_claimed）的响应对比。

背景：devel/audit_false_positives.py 发现 106 家站点对随机用户名返回 2xx+有body
（软 404 / SPA 壳），核心会照单全收判成 CLAIMED。本工具逐站对比两种用户名的
响应，自动落地可验证的规则到 data.json：

  - 能找到特征句（random 页有、claimed 页没有，优先含 not-found 关键词）
      → errorType 改为 message，errorMsg 追加该特征（真实档案不含特征 → 照常命中）
  - 两页内容几乎相同（站点根本不区分用户名）
      → 标记 "unverifiable": true（sherlock 核心把 CLAIMED 降级为 UNKNOWN）
  - 其余（请求失败、拿不准）→ 只报告，不动 data.json

用法：
  python devel/triage_b_class.py            # 只探测与报告
  python devel/triage_b_class.py --apply    # 写回 data.json
"""
from __future__ import annotations

import hashlib
import json
import random
import re
import string
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from difflib import SequenceMatcher
from pathlib import Path

import requests

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).parent.parent
DATA = ROOT / "sherlock_project" / "resources" / "data.json"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:129.0) Gecko/20100101 Firefox/129.0"}
TIMEOUT = 12
WORKERS = 12

# 特征句优先级关键词（多语言软 404 常见措辞）
NOT_FOUND_HINTS = (
    "not found", "no results", "couldn't find", "can't find", "doesn't exist", "doesn’t exist",
    "page not", "user not", "404", "no user", "no account", "not exist", "unavailable",
    "找不到", "不存在", "没有找到", "查无", "無此",
)
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def fetch(url: str) -> requests.Response | None:
    try:
        return requests.get(url, headers=UA, timeout=TIMEOUT, allow_redirects=True)
    except requests.exceptions.RequestException:
        return None


def text_chunks(html: str) -> list[str]:
    """标签文本切成 8–160 字符的候选短语。保留响应原文（实体不转义），
    message 模式要匹配的是原始响应体。"""
    pieces = TAG_RE.split(html)
    chunks = []
    for piece in pieces:
        text = WS_RE.sub(" ", piece).strip()
        if 8 <= len(text) <= 160:
            chunks.append(text)
    return chunks


def html_unescape(s: str) -> str:
    from html import unescape
    return unescape(s)


def page_title(html: str) -> tuple[str | None, str | None]:
    """返回 (带标签的原文 title, 去标签的裸 title)。"""
    m = re.search(r"<title[^>]*>.*?</title>", html, re.IGNORECASE | re.DOTALL)
    if not m:
        return None, None
    raw = WS_RE.sub(" ", m.group(0)).strip()
    bare = WS_RE.sub(" ", re.sub(r"</?title[^>]*>", "", m.group(0), flags=re.IGNORECASE)).strip()
    return raw, bare


def find_marker(random_html: str, claimed_html: str) -> tuple[str, str] | None:
    """(特征句原文, 来源类型)。random 页独有、claimed 页没有；
    只有含 not-found 关键词的正文句或差异化的 title 才可信。"""
    if not random_html or not claimed_html:
        return None
    title_raw, title_bare = page_title(random_html)
    candidates: list[tuple[str, str]] = []
    if title_raw:
        candidates.append(("title-tag", title_raw))   # 原文最可靠
    if title_bare:
        candidates.append(("title", title_bare))
    for chunk in text_chunks(random_html):
        candidates.append(("chunk", chunk))
    lower_claimed = claimed_html.lower()

    scored = []
    for kind, marker in candidates:
        if marker.lower() in lower_claimed:
            continue
        hint = sum(1 for kw in NOT_FOUND_HINTS if kw in html_unescape(marker).lower())
        if hint == 0 and kind == "chunk":
            continue  # 无关键词的正文差异块误伤风险高，不做规则
        scored.append((hint, len(marker), kind, marker))
    if not scored:
        return None
    scored.sort(key=lambda item: (-item[0], item[1]))
    hint, _, kind, marker = scored[0]
    return (marker, kind)


def pages_similar(a: str, b: str) -> bool:
    if not a or not b:
        return False
    na, nb = WS_RE.sub(" ", TAG_RE.sub(" ", a)).strip(), WS_RE.sub(" ", TAG_RE.sub(" ", b)).strip()
    if hashlib.sha1(na.encode()).hexdigest() == hashlib.sha1(nb.encode()).hexdigest():
        return True
    return SequenceMatcher(None, na[:20000], nb[:20000]).ratio() > 0.97


def triage(name: str, entry: dict) -> dict:
    """单站甄别。返回 {name, verdict, marker?, kind?, note}"""
    username = "".join(random.choices(string.ascii_lowercase + string.digits, k=16)) + "9137"
    claimed = entry.get("username_claimed")
    if not entry.get("url") or not claimed:
        return {"name": name, "verdict": "skip", "note": "no url or claimed username"}
    random_resp = fetch(entry["url"].format(username))
    claimed_resp = fetch(entry["url"].format(claimed))
    if random_resp is None or claimed_resp is None:
        return {"name": name, "verdict": "neterr", "note": "request failed"}
    note = f"random={random_resp.status_code} claimed={claimed_resp.status_code}"

    if pages_similar(random_resp.text, claimed_resp.text):
        return {"name": name, "verdict": "unverifiable", "note": note + " pages identical"}
    found = find_marker(random_resp.text, claimed_resp.text)
    if found:
        marker, kind = found
        # 含随机用户名的特征串换名就失效；bot 墙特征应归 WAF 指纹而非 errorMsg
        if username in marker:
            return {"name": name, "verdict": "manual", "note": note + " marker embeds the probe username"}
        if any(kw in marker.lower() for kw in ("not a bot", "captcha", "challenge", "checking your browser")):
            return {"name": name, "verdict": "botwall", "note": note + f" marker={marker!r} belongs in WAF fingerprints"}
        return {"name": name, "verdict": "marker", "marker": marker, "kind": kind, "note": note}
    return {"name": name, "verdict": "manual", "note": note + " pages differ but no marker"}


def main():
    apply = "--apply" in sys.argv
    data = json.loads(DATA.read_text(encoding="utf-8"))

    # 复用审计口径：先全站随机探测出 B 类（2xx + 有 body），再逐站甄别
    b_class: list[tuple[str, dict]] = []
    def probe(name, entry):
        if not entry.get("url"):
            return name, "skip"
        username = "".join(random.choices(string.ascii_lowercase + string.digits, k=16)) + "9137"
        resp = fetch(entry["url"].format(username))
        if resp is not None and 200 <= resp.status_code < 300 and len(resp.text) > 0:
            return name, "B"
        return name, "ok"

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(probe, name, entry) for name, entry in data.items()]
        for f in as_completed(futures):
            try:
                name, kind = f.result()
            except Exception:
                continue
            if kind == "B":
                b_class.append((name, data[name]))

    print(f"B 类候选 {len(b_class)} 家，开始逐站对比 random vs claimed …")
    results = []
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futures = [pool.submit(triage, name, entry) for name, entry in b_class]
        for f in as_completed(futures):
            try:
                results.append(f.result())
            except Exception as error:
                continue

    groups: dict[str, list[dict]] = {}
    for row in results:
        groups.setdefault(row["verdict"], []).append(row)

    changed = 0
    for verdict in ("marker", "unverifiable", "botwall", "manual", "neterr", "skip"):
        rows = groups.get(verdict, [])
        print(f"\n== {verdict}: {len(rows)} ==")
        for row in sorted(rows, key=lambda item: item["name"]):
            extra = f" marker={row['marker']!r}" if row.get("marker") else ""
            print(f"  {row['name']:26s} {row['note']}{extra}")
            if apply and verdict == "marker":
                entry = data[row["name"]]
                marker, kind = row["marker"], row.get("kind")
                # message 模式匹配原始响应体：title 来源包 <title> 保持上游风格，正文句原样
                if kind == "title" and not marker.startswith("<title>"):
                    marker = f"<title>{marker}</title>"
                errors = entry.get("errorMsg")
                if isinstance(errors, str):
                    errors = [errors]
                elif not isinstance(errors, list):
                    errors = []
                if marker not in errors:
                    errors.append(marker)
                entry["errorMsg"] = errors
                entry["errorType"] = "message"
                changed += 1
            elif apply and verdict == "unverifiable":
                entry = data[row["name"]]
                entry["unverifiable"] = True
                changed += 1

    if apply:
        backup = DATA.with_suffix(".json.bak")
        backup.write_bytes(DATA.read_bytes())
        DATA.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\n已写回 {DATA.name}（备份 {backup.name}），落地规则 {changed} 条")
    else:
        print(f"\n（预览模式，未修改文件；命中规则 {changed} 条可用 --apply 落地）")


if __name__ == "__main__":
    main()
