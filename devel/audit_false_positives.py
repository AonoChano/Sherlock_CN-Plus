"""全站假阳性审计：用一个不存在的用户名探测所有站点，标记"怎么输都命中"的站点。

判定口径：
  A 类：2xx 且响应体为空（如 7Cups 的 202 空体）——响应不携带任何证据却会被判 CLAIMED
  B 类：2xx 且有响应体——需要人工/特征规则进一步甄别，脚本只列出清单
输出汇总到 stdout，供 data.json 修正与核心判定改进使用。
"""
from __future__ import annotations

import json
import random
import string
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests

sys.stdout.reconfigure(encoding="utf-8")

DATA = Path(__file__).parent.parent / "sherlock_project" / "resources" / "data.json"
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:129.0) Gecko/20100101 Firefox/129.0"}
TIMEOUT = 10


def probe(name: str, entry: dict):
    if not entry.get("url"):
        return name, "skip", 0, 0
    username = "".join(random.choices(string.ascii_lowercase + string.digits, k=16)) + "9137"
    url = entry["url"].format(username)
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT, allow_redirects=True)
    except Exception as e:
        return name, "neterr", 0, str(type(e).__name__)
    body_len = len(r.text)
    if 200 <= r.status_code < 300:
        return name, ("A-empty" if body_len == 0 else "B-body"), r.status_code, body_len
    return name, "ok", r.status_code, body_len


def main():
    data = json.loads(DATA.read_text(encoding="utf-8"))
    results = {}
    with ThreadPoolExecutor(max_workers=40) as pool:
        futures = [pool.submit(probe, name, entry) for name, entry in data.items()]
        for f in as_completed(futures):
            try:
                name, kind, status, extra = f.result()
            except Exception:
                continue
            results[name] = (kind, status, extra)

    groups = {}
    for name, (kind, status, extra) in results.items():
        groups.setdefault(kind, []).append((name, status, extra))

    for kind in ["A-empty", "B-body", "ok", "neterr", "skip"]:
        rows = groups.get(kind, [])
        print(f"\n== {kind}: {len(rows)} 个站点 ==")
        for name, status, extra in sorted(rows):
            print(f"  {name:24s} status={status} extra={extra}")


if __name__ == "__main__":
    main()
