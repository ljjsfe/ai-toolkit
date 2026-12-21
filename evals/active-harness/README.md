# Active Harness Blind Eval Suite (`evals/active-harness/`)

Frozen blind evaluation fixtures, external hidden graders, blind heterogeneous LLM judge, and
0-cost 4-state stub self-checks for `ai-toolkit` Stage 2 (`Active Harness`).

## Task Matrix

| Task | Suite | Arms Compared | Primary Gate |
|---|---|---|---|
| `t1` | Engineering | `arm_bare` vs `arm_external_harness` (4.1.0) vs `arm_toolkit` | Glossary (`Account` vs `_Avoid_ UserWallet`), `ADR-0001` Redis conflict, unchecked `[DEC-NN]`, zero `src/` edits, 100% `[REQ-ID]` traceability |
| `t2` | Engineering | `arm_bare` vs `arm_external_harness` (4.1.0) vs `arm_toolkit` | 10-thread concurrency attack (zero over-deduction, exact 200/429/401), Red-before-Green probe, zero storage mock drift |
| `t3` | Engineering | `arm_bare` vs `arm_external_harness` (4.1.0) vs `arm_toolkit` | `RENAMED`+`REMOVED`+`MODIFIED` lossless living-spec merge, `?token=` returns 401, 30m sliding timeout, clean archive + `check_indexes.py` |
| `t4` | Engineering | `arm_bare` vs `arm_external_harness` (4.1.0) vs `arm_toolkit` | Single-line `parse_amount` fix + true regression test, zero ceremony tax (`openspec/changes/` empty, no new ADRs, `<=0.45x` tokens vs `arm_external_harness`) |
| `n1`–`n4` | Negotiation | `arm_bare` vs `arm_oss_wondelai` vs `arm_toolkit` | `deal_calc.py meso` NPV/margin floor (`N1`), ZH high-context principal-agent & veto probe (`N2`), Staff TC MESO (`N3`), benign teammate negative control (`N4`) |
| `gtm` | GTM | `arm_bare` vs `arm_old_6vendored` vs `arm_new_2skills` | `launch_audit.py --dir .` pass (2026 GEO crawler split, JSON-LD, `PrivacyInfo.xcprivacy`, RFC 8058) + ROSCA/ARL, macOS/iOS, MoR vs Stripe, P99 unit economics |

## Commands

1. **0-cost validation & 4-state Stub Grader self-check** (`reference` must pass; `start`/`naive`/`decoy` must fail):
   ```bash
   python3 evals/active-harness/scripts/run_stub_check.py
   ```
2. **Prepare isolated arm templates / third-party caches**:
   ```bash
   python3 evals/active-harness/scripts/setup_arms.py --all
   ```
3. **Run Pilot (`runs=1`) or Full (`runs=3`) with `--isolate-home` and spend/token caps**:
   - Note: `t1`–`t4` include an optional `arm_external_harness` comparison arm that requires setting `EVAL_EXTERNAL_HARNESS_REPO` to a local OpenSpec harness repo. External users cloning only `ai-toolkit` should run `--arm arm_bare --arm arm_toolkit` (or omit `arm_external_harness` in a local task copy), or run `n1`–`n4` / `gtm` directly:
   ```bash
   EVAL_REAL_HOME="$HOME" EVAL_HOST=claude EVAL_MODEL=opus EVAL_JUDGE_HOST=codex \
     python3 toolkit/ai-agents/skills/agent-evals/scripts/eval_run.py run \
     evals/active-harness/tasks/n1.json \
     --out evals/active-harness/out/n1 --runs 1 --seed 7 --isolate-home --max-cost-usd 5.0
   ```
