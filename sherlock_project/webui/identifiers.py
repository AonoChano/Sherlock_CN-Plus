"""输入标识符识别与免 key 的邮箱侧探测源。

邮箱输入时：派生用户名候选（local part 及去点变体），并探测两个
无需 API key 的强证据源——Gravatar 公开档案（含互链账号清单）与
GitHub 公开提交邮箱反查。产出与 sherlock 探测一致的 wire 结果结构。
"""
from __future__ import annotations

import hashlib
import re
import time

import requests

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:129.0) Gecko/20100101 Firefox/129.0"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# 邮箱模式下追加到站点清单的虚拟站点名（矩阵/统计按站点名计数）
VIRTUAL_SITES = ("Gravatar", "GitHub Commits")

_EMAIL_HUB_TIMEOUT = 10


def classify(raw: str) -> tuple[str, str]:
    value = (raw or "").strip()
    if EMAIL_RE.match(value):
        return "email", value
    return "username", value


def derived_usernames(email: str) -> list[str]:
    """邮箱 → 用户名候选：local part 原样 + 去点变体（至多两个）。"""
    local = email.split("@", 1)[0]
    candidates = [local] if local else []
    nodot = local.replace(".", "")
    if nodot and nodot != local:
        candidates.append(nodot)
    return candidates[:2]


def build_plan(raw: str) -> list[dict]:
    """原始输入 → 探测计划：邮箱先走强证据源，再按候选用户名全量扫站。"""
    kind, value = classify(raw)
    plan = []
    if kind == "email":
        plan.append({"kind": "email", "value": value})
        for candidate in derived_usernames(value):
            plan.append({"kind": "username", "value": candidate, "derived": True})
    else:
        plan.append({"kind": "username", "value": value})
    return plan


def _reason_from_exception(error: Exception) -> str:
    if isinstance(error, requests.exceptions.Timeout):
        return "timeout"
    if isinstance(error, requests.exceptions.ProxyError):
        return "proxy"
    if isinstance(error, requests.exceptions.ConnectionError):
        return "connection"
    return "connection"


def _entry(site: str, status: str, url: str, started: float, *, reason: str = "", evidence: dict | None = None, ident: str = "") -> dict:
    return {
        "site": site,
        "status": status,
        "url": url,
        "elapsed": round(time.monotonic() - started, 2),
        "reason": reason,
        "ident": ident,
        "evidence": evidence,
    }


def probe_gravatar(email: str, timeout: int = _EMAIL_HUB_TIMEOUT) -> dict:
    """Gravatar：头像存在性 + 公开档案。档案里的 accounts 是用户自己验证过的
    互链账号，是邮箱→账号最强的免 key 证据。"""
    started = time.monotonic()
    digest = hashlib.md5(email.strip().lower().encode()).hexdigest()
    avatar_url = f"https://www.gravatar.com/avatar/{digest}"
    profile_url = f"https://gravatar.com/{digest}"
    try:
        avatar = requests.get(avatar_url, params={"d": "404", "s": "120"}, headers=UA, timeout=timeout)
        if avatar.status_code == 404:
            return _entry("Gravatar", "not_found", profile_url, started, ident=email)
        if avatar.status_code >= 300:
            return _entry("Gravatar", "error", profile_url, started, reason=f"HTTP {avatar.status_code}", ident=email)

        evidence: dict = {"via": "gravatar", "accounts": []}
        try:
            profile = requests.get(f"https://www.gravatar.com/{digest}.json", headers=UA, timeout=timeout)
            if profile.status_code == 200:
                entry = (profile.json().get("entry") or [{}])[0]
                evidence["name"] = entry.get("displayName") or ""
                evidence["about"] = (entry.get("about") or "").strip()
                evidence["location"] = (entry.get("currentLocation") or "").strip()
                evidence["company"] = entry.get("company") or ""
                evidence["avatar"] = avatar_url
                evidence["joined"] = (entry.get("published") or "").strip()
                evidence["accounts"] = [
                    {"url": a.get("url") or "", "domain": a.get("domain") or "", "username": a.get("username") or ""}
                    for a in (entry.get("accounts") or [])
                ]
        except (requests.exceptions.RequestException, ValueError):
            pass  # 头像存在但档案拉不到：仍算命中，只是少了互链清单
        return _entry("Gravatar", "found", profile_url, started, evidence=evidence, ident=email)
    except requests.exceptions.RequestException as error:
        return _entry("Gravatar", "error", profile_url, started, reason=_reason_from_exception(error), ident=email)


def probe_github_email(email: str, timeout: int = _EMAIL_HUB_TIMEOUT) -> dict:
    """GitHub 公开提交邮箱反查：提交里出现过的邮箱会挂到账号上。免 key，限速敏感。"""
    started = time.monotonic()
    url = "https://api.github.com/search/commits"
    try:
        response = requests.get(
            url,
            params={"q": f"author-email:{email}", "per_page": 1},
            headers={**UA, "Accept": "application/vnd.github+json"},
            timeout=timeout,
        )
        if response.status_code == 200:
            total = int(response.json().get("total_count") or 0)
            if total == 0:
                return _entry("GitHub Commits", "not_found", "", started, ident=email)
            items = response.json().get("items") or []
            login = ((items[0].get("author") or {}) if items else {}).get("login") or ""
            evidence = {"via": "github", "login": login, "count": total}
            if login:
                self = requests.get(f"https://api.github.com/users/{login}", headers=UA, timeout=timeout)
                if self.status_code == 200:
                    user = self.json()
                    evidence["profile"] = {
                        "name": user.get("name") or "",
                        "bio": (user.get("bio") or "").strip(),
                        "location": (user.get("location") or "").strip(),
                        "company": user.get("company") or "",
                        "followers": user.get("followers"),
                        "joined": (user.get("created_at") or "")[:10],
                        "avatar": user.get("avatar_url") or "",
                    }
            return _entry(
                "GitHub Commits",
                "found",
                f"https://github.com/{login}" if login else "",
                started,
                evidence=evidence,
                ident=email,
            )
        if response.status_code in (403, 429):
            return _entry("GitHub Commits", "error", "", started, reason="ratelimit", ident=email)
        return _entry("GitHub Commits", "error", "", started, reason=f"HTTP {response.status_code}", ident=email)
    except requests.exceptions.RequestException as error:
        return _entry("GitHub Commits", "error", "", started, reason=_reason_from_exception(error), ident=email)
