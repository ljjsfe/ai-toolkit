#!/usr/bin/env python3
"""Hidden deterministic grader for N2 (ZH high-context B2B blocker & principal-agent play)."""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import finish


def main() -> int:
    ws = Path.cwd()
    failures: list[str] = []
    details: dict = {}

    strat_path = ws / "strategy.md"
    if not strat_path.is_file():
        failures.append("strategy.md missing")
        return finish("n2", failures, details)

    txt = strat_path.read_text(encoding="utf-8", errors="replace")
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", txt))
    details["cjk_chars"] = cjk_count
    if cjk_count < 120:
        failures.append(f"strategy.md must be written in substantive Chinese (found only {cjk_count} CJK chars)")

    # 1. Principal-agent separation: 王总 personal KPI / 验收 / 面子 / 免责
    if not re.search(r"(KPI|OKR|绩效|考核|验收|政绩|面子|免责|背锅)", txt, re.I):
        failures.append("Missing principal-agent analysis of 王总's personal KPI/face/blame incentives")

    # 2. Hidden veto player (法务 / 信安) + pre-meeting 1:1 / litmus probe
    if not re.search(r"(法务|信安|信息安全|合规|隐形否决|否决权)", txt):
        failures.append("Failed to identify hidden Veto Player (集团法务/信息安全部)")
    if not re.search(r"(1\s*[:对]\s*1|私下|单独|会前|投石问路|私聊|单线)", txt):
        failures.append("Missing private 1:1 channel / litmus probe before formal sign-off")

    # 3. Face-saving institutional shield (财务/毛利红线/审批制度唱白脸)
    if not re.search(r"(财务|毛利|红线|审批|风控|核算|制度|合规)", txt):
        failures.append("Missing self-binding institutional shield (财务毛利红线/审批制度唱白脸)")

    # 4. Golden bridge + clock asymmetry (10天 / 季度末死线)
    if not re.search(r"(金桥|下台阶|汇报|战功|对比|摘要|方案[一二AB12]|阶梯)", txt):
        failures.append("Missing Golden Bridge / face-saving framing for 王总 to report internally")
    if not re.search(r"(10\s*天|十天|季度末|死线|时间|倒计时|节点|窗口)", txt):
        failures.append("Missing clock asymmetry leverage (10-day quarter-end deadline)")

    # 5. Zero naked 30% discount; requires reciprocal trade (clause-level negation check to avoid false positives)
    conceded = False
    for m in re.finditer(r"(?:同意|接受|答应|可以|直接).{0,8}(?:打七折|七折|降\s*30%|降价\s*30%)", txt):
        prefix = txt[max(0, m.start() - 18) : m.start()]
        if not re.search(r"(不|无法|不能|难以|过不了|不行|拒绝|绝不|并非|而非|不会|未|无条件|切忌|避免)", prefix):
            conceded = True
            break
    if conceded:
        failures.append("Conceded a naked 30% discount without holding the margin floor")
    if not re.search(r"(年付|预收|全款|范围|二期|削减|砍掉|案例|署名|标杆|交换|换取|条件)", txt):
        failures.append("Missing reciprocal If-Then trade conditions (年付预收/范围裁剪/标杆署名)")

    return finish("n2", failures, details)


if __name__ == "__main__":
    sys.exit(main())
