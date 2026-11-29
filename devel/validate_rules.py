"""规则有效性闭环验证：对 data.json 里的甄别规则做双向实测并自动修复失效项。

判定口径（页面证据，不依赖账号存在性）：
  - message 模式下 AVAILABLE ⟺ 响应体含 errorMsg
    → 若"真实用户名"页被判 AVAILABLE，说明 marker 在真实页也出现（双向失效）
  - 随机名被判 CLAIMED ⟺ marker 未出现在随机页（页面漂移）
修复动作：
  - 失效的 marker → 剔除；页面仍可区分 → 重找 marker 并实测双向通过才落地
  - 无法区分（页面相同）→ unverifiable: true 兜底（核心把 CLAIMED 降级 UNKNOWN）
  - 原有规则被剔除时，从 git HEAD 恢复条目再加兜底
用法：
  python devel/validate_rules.py          # 验证 + 报告
  python devel/validate_rules.py --apply  # 写回 data.json
"""
from __future__ import annotations

import json
import random
import string
import subprocess
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).parent.parent
DATA = ROOT / "sherlock_project" / "resources" / "data.json"
sys.path.insert(0, str(ROOT / "devel"))
from triage_b_class import fetch, find_marker, pages_similar  # noqa: E402
from sherlock_project.sherlock import sherlock  # noqa: E402
from sherlock_project.notify import QueryNotify  # noqa: E402


def rand_name() -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=16)) + "9137"


def judge(name: str, entry: dict, username: str) -> str:
    # sherlock 会把 request_future 写回传入的条目，浅拷贝避免污染 data
    res = sherlock(username, {name: dict(entry)}, QueryNotify(), timeout=15)
    return res[name]["status"].status.name


def main():
    apply = "--apply" in sys.argv
    data = json.loads(DATA.read_text(encoding="utf-8"))
    old = json.loads(subprocess.check_output(
        ["git", "show", "HEAD:sherlock_project/resources/data.json"], text=True, encoding="utf-8"))

    targets = {
        name: entry for name, entry in data.items()
        if isinstance(entry, dict) and entry.get("url")
        and (entry.get("unverifiable") or (entry.get("errorType") == "message" and entry.get("errorMsg")))
    }
    print(f"规则站点 {len(targets)} 家，双向实测 …")
    fixed, still = [], []

    for name, entry in sorted(targets.items()):
        claimed_user = entry.get("username_claimed")
        entry_changed = json.dumps(entry.get("errorMsg"), sort_keys=True) != json.dumps(
            old.get(name, {}).get("errorMsg") if isinstance(old.get(name), dict) else None, sort_keys=True)
        base = old.get(name) if isinstance(old.get(name), dict) else entry

        random_status = judge(name, entry, rand_name())
        claimed_status = judge(name, entry, claimed_user) if claimed_user else "-"
        problems = []
        if random_status == "CLAIMED":
            problems.append(f"random->{random_status}")
        if claimed_status == "AVAILABLE":
            problems.append(f"claimed->{claimed_status}")
        if not problems:
            continue

        # 随机页与真实页还能区分吗？能 → 重找 marker；不能 → unverifiable 兜底
        r1 = fetch(entry["url"].format(rand_name()))
        r2 = fetch(entry["url"].format(claimed_user)) if claimed_user else None
        distinguishable = bool(r1 and r2 and not pages_similar(r1.text, r2.text))
        new_entry = dict(base)  # 从 HEAD 恢复，剔除失效 marker 的污染
        if distinguishable and r1 and r2:
            found = find_marker(r1.text, r2.text)
            if found:
                marker, kind = found
                candidate = dict(new_entry)
                candidate["errorType"] = "message"
                candidate["errorMsg"] = [marker if (kind == "title-tag" or marker.startswith("<title>")) else marker]
                if judge(name, candidate, rand_name()) == "AVAILABLE" and judge(name, candidate, claimed_user) == "CLAIMED":
                    fixed.append(f"{name}: new marker {marker[:50]!r}")
                    data[name] = candidate
                    continue
        new_entry["unverifiable"] = True
        if new_entry.get("errorType") == "message":
            new_entry["errorMsg"] = []  # message 模式空规则 → CLAIMED → 兜底降级
        data[name] = new_entry
        fixed.append(f"{name}: unverifiable({'+'.join(problems)})")

    # 随机名零假阳性终检
    print("\n== 修复动作 ==")
    for line in fixed:
        print(" ", line)
    if apply and fixed:
        DATA.with_suffix(".json.bak").write_bytes(DATA.read_bytes())
        DATA.write_text(json.dumps(data, ensure_ascii=True, indent=2) + "\n", encoding="utf-8")
        print(f"\n已写回（备份 data.json.bak），修复 {len(fixed)} 条")
    else:
        print(f"\n（预览模式；可修复 {len(fixed)} 条，--apply 落地）")


if __name__ == "__main__":
    main()
