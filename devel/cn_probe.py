#!/usr/bin/env python3
"""Re-verify the Chinese target pack in resources/data.cn.json.

For every target the script requests the known-claimed identifier and a random
identifier, then reports whether the detection rule separates the two. Run it
after changing a target, or when a platform starts returning unexpected
results.

Usage:
    python devel/cn_probe.py [--site NAME]
"""

import argparse
import json
import os
import random
import re
import secrets

import requests

RESOURCES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "sherlock_project",
    "resources",
)
PACK_PATH = os.path.join(RESOURCES, "data.cn.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def probe(url):
    try:
        response = requests.get(url, headers=HEADERS, timeout=20, allow_redirects=True)
    except Exception as error:  # noqa: BLE001
        return None, f"{type(error).__name__}: {error}"
    return response, None


def random_identifier(net_info):
    """Generate a random identifier that still satisfies regexCheck."""
    pattern = net_info.get("regexCheck", "")
    digits_only = ("\\d" in pattern or "[0-9]" in pattern) and not re.search(
        r"A-Za-z", pattern
    )
    if digits_only:
        length = 12
        bound = re.search(r"\{(\d+),(\d+)\}", pattern)
        if bound:
            length = min(int(bound.group(2)), 15)
        return "".join(random.choice("123456789" if i == 0 else "0123456789") for i in range(length))
    return "zzq" + secrets.token_hex(6)


def verdict(net_info, response):
    error_type = as_list(net_info["errorType"])

    if "message" in error_type:
        return any(marker in response.text for marker in as_list(net_info["errorMsg"]))

    if "status_code" in error_type:
        return response.status_code in as_list(net_info.get("errorCode", 404))

    return not (200 <= response.status_code < 300)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", help="Only check the named target")
    parser.add_argument("--timeout", type=float, default=20)
    args = parser.parse_args()

    with open(PACK_PATH, "r", encoding="utf-8") as handle:
        pack = json.load(handle)
    pack.pop("$schema", None)

    failures = 0
    for name, net_info in pack.items():
        if args.site and args.site.lower() not in name.lower():
            continue

        claimed = net_info["username_claimed"]
        random_name = random_identifier(net_info)
        endpoint = net_info.get("urlProbe") or net_info["url"]
        print(f"\n=== {name} ({net_info['errorType']}) ===")

        for label, identifier, expect_missing in (
            ("claimed", claimed, False),
            ("random ", random_name, True),
        ):
            response, error = probe(endpoint.replace("{}", identifier))
            if error:
                print(f"  {label} {identifier:<14} ERR {error}")
                failures += 1
                continue

            missing = verdict(net_info, response)
            ok = missing is expect_missing
            profile_url = response.url
            rule = net_info.get("urlFromResponse")
            if rule and not missing:
                try:
                    match = re.search(rule["regex"], response.text)
                except re.error:
                    match = None
                if match:
                    profile_url = rule["url"].format(*match.groups())

            print(
                f"  {label} {identifier:<14} {response.status_code} "
                f"{len(response.content):>7}B  missing={str(missing):<5} "
                f"{'OK' if ok else 'MISMATCH'}  {profile_url[:70]}"
            )
            failures += 0 if ok else 1

    print(f"\n{'All targets behaved as expected.' if not failures else f'{failures} check(s) failed.'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
