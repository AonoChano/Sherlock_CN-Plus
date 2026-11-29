"""Local settings persistence and credential checking for the web UI.

Credentials (browser cookies) are stored in a per-user JSON file outside the
repository and never returned in full by the API — only masked previews.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

SETTINGS_DIR = Path.home() / ".sherlock_cn"
SETTINGS_PATH = SETTINGS_DIR / "settings.json"

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:129.0) Gecko/20100101 Firefox/129.0"

# 需要登录态的平台目录。check 规则基于 2026-11 实测的未登录响应形态：
# 微博未登录会被跳转到 passport.weibo.com 的访客系统；贴吧未登录直接 403
# 「百度安全验证」；快手未登录只返回 63 字节的 API 错误壳。小红书登录与
# 未登录的页面内容一致，纯 HTTP 无法自动检测（check 为 None）。
# 规则会随平台风控变化，除微博外均标注为实验性。
CREDENTIAL_PLATFORMS = {
    "微博": {
        "home": "https://weibo.com/",
        "hint": "网页版登录后，F12 → 网络 → 任意请求的请求头里复制 Cookie 整段。",
        "experimental": False,
        "check": {
            "url": "https://weibo.com/",
            "allow_redirects": True,
            "invalid_hosts": ["passport.weibo.com"],
        },
    },
    "小红书": {
        "home": "https://www.xiaohongshu.com/",
        "hint": "网页版登录后，F12 → 网络 → 任意请求的请求头里复制 Cookie 整段。",
        "experimental": True,
        "check": None,
    },
    "快手": {
        "home": "https://www.kuaishou.com/",
        "hint": "网页版登录后，F12 → 网络 → 任意请求的请求头里复制 Cookie 整段。",
        "experimental": True,
        "check": {
            "url": "https://www.kuaishou.com/",
            "min_length": 500,
            "invalid_markers": ['"result":2'],
        },
    },
    "百度贴吧": {
        "home": "https://tieba.baidu.com/",
        "hint": "网页版登录后，F12 → 网络 → 任意请求的请求头里复制 Cookie 整段。",
        "experimental": True,
        "check": {
            "url": "https://tieba.baidu.com/",
            "invalid_markers": ["安全验证"],
        },
    },
}


def mask(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 12:
        return "•••"
    return value[:4] + "•••" + value[-4:]


class SettingsStore:
    """Reads/writes the settings JSON file; all mutation under a lock."""

    def __init__(self, path: Path = SETTINGS_PATH):
        self.path = path
        self.lock = threading.Lock()

    def _load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as file:
                data = json.load(file)
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            pass
        except Exception:
            pass
        return {"cookies": {}, "tests": {}}

    def _save(self, data: dict):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
        tmp.replace(self.path)

    # ---- credentials ----

    def set_credential(self, name: str, cookie: str):
        with self.lock:
            data = self._load()
            cookies = data.setdefault("cookies", {})
            tests = data.setdefault("tests", {})
            if cookie:
                cookies[name] = cookie
            else:
                cookies.pop(name, None)
                tests.pop(name, None)
            self._save(data)

    def get_credential(self, name: str) -> str:
        with self.lock:
            return self._load().get("cookies", {}).get(name, "")

    def record_test(self, name: str, ok: bool, message: str):
        with self.lock:
            data = self._load()
            data.setdefault("tests", {})[name] = {
                "ok": ok,
                "message": message,
                "at": int(time.time()),
            }
            self._save(data)

    def view(self) -> dict:
        """Masked view for the API: never returns raw cookie values."""
        with self.lock:
            data = self._load()
        cookies = data.get("cookies", {})
        tests = data.get("tests", {})
        credentials = {}
        for name in CREDENTIAL_PLATFORMS:
            configured = bool(cookies.get(name))
            test = tests.get(name)
            credentials[name] = {
                "configured": configured,
                "preview": mask(cookies.get(name, "")) if configured else "",
                "last_test": test,
            }
        return {"credentials": credentials, "platforms": platform_catalog()}


def platform_catalog() -> list[dict]:
    return [
        {
            "name": name,
            "home": entry["home"],
            "hint": entry["hint"],
            "experimental": entry["experimental"],
            "checkable": entry["check"] is not None,
        }
        for name, entry in CREDENTIAL_PLATFORMS.items()
    ]


def check_credential(name: str, cookie: str) -> tuple[bool | None, str]:
    """Probe a platform with the given cookie and judge whether it is valid.

    Returns (None, message) when the platform has no automatic check.
    """
    entry = CREDENTIAL_PLATFORMS.get(name)
    if entry is None:
        return False, "不支持的平台"
    check = entry["check"]
    if check is None:
        return None, "该平台无法自动检测，以实际使用为准。"
    headers = {"User-Agent": USER_AGENT, "Cookie": cookie}
    try:
        response = requests.get(
            check["url"],
            headers=headers,
            timeout=10,
            allow_redirects=check.get("allow_redirects", True),
        )
    except Exception:
        return False, "请求失败"

    if response.status_code >= 400:
        return False, f"状态码 {response.status_code}"

    final_host = urlsplit(response.url).netloc.lower()
    for marker in check.get("invalid_hosts", []):
        if marker in final_host:
            return False, "已跳转到登录页"

    body_head = response.text[:200000]
    for marker in check.get("invalid_markers", []):
        if marker in body_head:
            return False, "出现未登录特征"
    if len(body_head) < check.get("min_length", 0):
        return False, "响应内容异常"

    return True, "有效"
