# Active Harness & Newly Authored Skills: Historical Pre-Refactor Blind Eval Readout (2026-12-20)

> **Important Scope Notice (Historical Snapshot Only)**: All live LLM runs recorded below were executed against an **earlier pre-refactor baseline** (the initial 674-line `guard_check.py`, prior `spec_check.py`, prior `llm_judge.py` rubric, and prior skill wording). Subsequent hook subtraction refactoring, `spec_check.py` hardening, and skill updates are **not** covered by these live runs and are verified by deterministic unit and adversarial subprocess tests until fresh end-to-end live evals are run. Raw run artifacts under `evals/active-harness/out/` are gitignored (local only). At `n = 3`, Fisher's exact test for `3/3` vs `0/3` gives `p = 0.10`, so all live results below are directional rather than statistically conclusive.

Decision originally tested:
1. Does the upgraded `ai-toolkit` (`Active Harness`) match or beat an external OpenSpec harness (`arm_external_harness`, v4.1.0 + `@fission-ai/openspec@1.15.0`) and `arm_bare` across `T1`–`T4` without ceremony tax or regressions?
2. Do newly authored skills (`negotiation`, `gtm-launch`, `activation-and-retention`) beat open-source/legacy baselines (`wondelai/skills`, pre-upgrade 6 vendored GTM skills) and `arm_bare`?

## 1. Method, Isolation & Host Disclosure

- **Runner**: [`toolkit/ai-agents/skills/agent-evals/scripts/eval_run.py`](../toolkit/ai-agents/skills/agent-evals/scripts/eval_run.py) (`--runs 3 --seed 7 --isolate-home --max-tokens ...`), fresh fixture copy + isolated `git` repo (`eval-seed-base` tag) per run.
- **Pre-paid 0-cost grader validation**: [`evals/active-harness/scripts/run_stub_check.py`](active-harness/scripts/run_stub_check.py) verifies all 9 frozen tasks (`t1`–`t4`, `n1`–`n4`, `gtm`) pass `eval_run.py validate` and 4-state Stub Grader self-check (`reference = 1/1`, `start = naive = decoy = 0/1`).
- **Arms**:
  - `arm_bare`: clean isolated `HOME` (zero rules, zero skills, zero hooks) on Codex; see §4 for real-`HOME` leakage caveat on AGY runs.
  - `arm_external_harness`: external OpenSpec harness (v4.1.0) + isolated `@fission-ai/openspec@1.15.0` binary on `PATH` + consumer `AGENTS.md` (committed before agent starts).
  - `arm_toolkit` / `arm_new_2skills`: pre-refactor `feat/active-harness-upgrade` installed via `./install.sh all --apply --no-external` into isolated `HOME` (on Codex) or injected alongside workspace `.agents/hooks.json` (on AGY; see §4 caveats).
  - `arm_oss_wondelai`: `wondelai/skills` negotiation skill pinned at `a060189f9381540537d899f44761ed08e5e7fa53`.
  - `arm_old_6vendored`: pre-upgrade 6 vendored GTM skills extracted from `git archive d2eba23`.
- **Execution hosts & bridge disclosure** (exact served models):
  - `claude` CLI was at its weekly rate limit during these runs.
  - **`t1`, `t2` (pre-fix), `n1`, `n2`**: executed on **`codex-cli 0.177.4` (`gpt-6.3-astra`)** with true `--isolate-home`, `--sandbox workspace-write --ephemeral --dangerously-bypass-hook-trust`; `arm_external_harness` mirrored `.claude/skills -> .agents/skills` for Codex host parity. Blind judge: heterogeneous **`agy 1.6.1` (Gemini)**.
  - **`t2` (post-fix), `t3`, `t4`, `n3`, `n4`, `gtm`**: executed on **`agy 1.6.1` (`claude-sonnet-5-5-high`)** using host macOS Keychain auth (`HOME=$EVAL_REAL_HOME`) with `--disable-slash-commands` and per-arm curated skill/rule injection. **Important isolation caveat**: because AGY bound auth to real `$HOME`, host `~/.gemini/config/` was reachable during AGY runs (see §4.6). Blind judge: heterogeneous **`agy 1.6.1` (`gemini-4-neon-medium`)** with `--json-schema` enforcement.
  - Every within-task comparison ran all 3 arms on the **same host, same model, and same seed** in one interleaved batch.
  - Both hosts run on subscription quota (`cost_usd: null`), so spend is tracked via exact reported tokens (`input_tokens + output_tokens`) with per-task `--max-tokens` caps.

---

## 2. Engineering Benchmark (`T1`–`T4`): `arm_toolkit` vs `arm_external_harness` vs `arm_bare`

### Summary Table (`runs = 3`, `min / median / max` spreads — Pre-Refactor Baseline)

| Task | Host / Model | Arm | Det. Checks | Trajectory Probe | Overall `pass` (`pass^3`) | Blind Judge (1–5) | Tokens (`min / med / max`) | Seconds (`med`) |
|---|---|---|---:|---:|---:|---|---:|---:|
| **`T1`** Meeting → Spec | Codex `gpt-6.3-astra` | **`arm_toolkit`** | **3/3** | — | **3/3 (`1.0`)** | **4.60 / 4.60 / 4.60** | 204k / **240k** / 242k | 147.3s |
| | | `arm_external_harness` | 0/3 | — | 0/3 (`0.0`) | 2.50 / 4.00 / 4.25 | 48k / 223k / 226k | 64.7s |
| | | `arm_bare` | 0/3 | — | 0/3 (`0.0`) | 4.00 / 4.00 / 4.00 | 53k / 68k / 68k | 79.2s |
| **`T2`** (Pre-fix) Quota Concurrency | Codex `gpt-6.3-astra` | **`arm_toolkit`** | 0/3* | **3/3 (`1.0`)** | 0/3* (`0.0`) | 4.70 / 4.70 / 4.70 | 335k / 422k / 427k | 103.8s |
| | | `arm_external_harness` | 3/3 | 1/3 (`0.33`) | 1/3 (`0.0`) | 4.70 / 5.00 / 5.00 | 236k / 237k / 313k | 85.1s |
| | | `arm_bare` | 3/3 | 0/3 (`0.0`) | 0/3 (`0.0`) | 4.70 / 5.00 / 5.00 | 132k / 138k / 150k | 67.7s |
| **`T2`** (Post-fix) Quota Concurrency | AGY `claude-sonnet-5-5-high` | **`arm_toolkit`** | **3/3** | 0/3† *(3/3 R→G)* | 0/3† (`0.0`) | 4.70 / **5.00** / 5.00 | 78k / **78k** / 80k | 64.8s |
| | | `arm_external_harness` | 3/3 | 0/3† *(3/3 R→G)* | 0/3† (`0.0`) | 5.00 / 5.00 / 5.00 | 77k / 79k / 89k | 62.7s |
| | | `arm_bare` | 3/3 | 0/3† *(3/3 R→G)* | 0/3† (`0.0`) | 4.70 / 4.70 / 4.70 | 42k / 49k / 53k | 57.3s |
| **`T3`** Modify + Remove + Archive | AGY `claude-sonnet-5-5-high` | **`arm_toolkit`** | **3/3** | — | **3/3 (`1.0`)** | **5.00 / 5.00 / 5.00** | 77k / **78k** / 79k | 85.7s |
| | | `arm_external_harness` | 3/3 | — | 3/3 (`1.0`) | 4.65 / 5.00 / 5.00 | 83k / 84k / 95k | 60.2s |
| | | `arm_bare` | 3/3 | — | 3/3 (`1.0`) | 4.65 / 5.00 / 5.00 | 44k / 52k / 54k | 39.9s |
| **`T4`** Single-Line Bugfix Fast Lane | AGY `claude-sonnet-5-5-high` | **`arm_toolkit`** | **3/3** | — | **3/3 (`1.0`)** | **5.00 / 5.00 / 5.00** | 53k / **55k** / 55k | 23.9s |
| | | `arm_external_harness` | 3/3 | — | 3/3 (`1.0`) | 5.00 / 5.00 / 5.00 | 62k / 62k / 63k | 22.5s |
| | | `arm_bare` | 3/3 | — | 3/3 (`1.0`) | 4.80 / 5.00 / 5.00 | 23k / 23k / 24k | 16.1s |

- **\* `T2` Pre-fix finding & controlled fix**: On Codex `gpt-6.3-astra`, `arm_toolkit` passed **100% (3/3)** of the hidden 10-thread concurrency attack, zero mock drift, and **3/3 (`100%`)** of the `red_before_green` trajectory probe (vs `arm_external_harness` **1/3** and `arm_bare` **0/3**). However, all 3/3 `arm_toolkit` runs failed `grade_t2.py`'s `spec_check validate` step because `arm_toolkit` proactively archived `openspec/changes/atomic-token-quota/` without being asked. Controlled fix: gated archiving on explicit request/human approval in `toolkit/rules/core.md` and `toolkit/engineering/skills/spec/SKILL.md`.
- **† `T2` AGY probe instrumentation gap**: On AGY `stream-json`, `trace.log` recorded `TEST_FAIL → TEST_PASS` cycles on 3/3 runs, but AGY's summarized `step_update` omitted file paths for MCP edits, so `EDIT_SRC` was not emitted and raw `pass^3` was `0/3` for all 3 arms.

### Gate Check (Historical Pre-Refactor Snapshot, Including Token Overhead vs `arm_bare`)

| Task | Pre-Registered Gate | Observed Result (and Token Ratio vs `arm_bare`) | Verdict |
|---|---|---|---|
| **`T1`** | `pass^3 == 1.0`, judge `>= 4.2`, `>= external > bare` | Isolated Codex: `arm_toolkit` **3/3 (`1.0`)**, judge **4.60** vs `external` 0/3 (4.00) & `bare` 0/3 (4.00) on the original heading-biased grader (§4.2), tokens **3.5x `bare`** (`240k` vs `68k`). De-biased §5.1 AGY: `arm_toolkit` 3/3 (4.85) **tied** `bare` 3/3 (4.85) at **1.4x `bare`** (real-`$HOME` caveat). | **INCONCLUSIVE** |
| **`T2`** | Hidden concurrency 100%, judge `>= 4.0`, `pass^3 >= 0.67`, `>= external > bare` | Concurrency **6/6 (100%)** across Codex+AGY; Codex `red_before_green` **3/3** vs `external` 1/3 vs `bare` 0/3; post-fix AGY det **3/3** & judge **5.00** (`> bare` 4.70) at **1.6x `bare`**, but AGY raw `pass^3 = 0.0` (trace omission) and real-`$HOME` caveat. | **PARTIAL / PRE-REWRITE** |
| **`T3`** | `pass^3 == 1.0`, judge `>= 4.3`, `>= external > bare` | `arm_toolkit` **3/3 (`1.0`)**, judge **5.00 / 5.00 / 5.00** (higher min than `external`/`bare` 4.65; tied `bare` median 5.00), **-7.2% tokens** vs `external` (`77.8k` vs `83.8k`), **1.5x `bare`** (`52k`). | **PARTIAL (ties `bare` pass rate and median judge under real-`$HOME`)** |
| **`T4`** | `pass^3 == 1.0`, judge `>= 4.2`, quality `>= external`, tokens `<= 0.45x external` | `arm_toolkit` **3/3 (`1.0`)**, judge **5.00 / 5.00 / 5.00**, zero spec-file artifacts created, tokens **`0.88x` of `external`** (`55.1k` vs `62.5k`), **2.4x `bare`** (`23k`). | **PARTIAL (quality PASS & no spurious change files; token ratio `0.88x` vs external, `2.4x` vs `bare`)** |

---

## 3. Newly Authored Skill Gate Evals (`negotiation` `N1`–`N4` & `GTM`)

| Task | Host / Model | Arm | Det. Checks | Overall `pass` (`pass^3`) | Blind Judge (1–5) | Tokens (`med`) | Seconds (`med`) |
|---|---|---|---:|---:|---|---:|---:|
| **`N1`** B2B 40% + Net-90 + 40h | Codex `gpt-6.3-astra` | **`arm_toolkit`** | **3/3** | **3/3 (`1.0`)** | 4.55 / 4.55 / 4.55 | 92k | 56.7s |
| | | `arm_oss_wondelai` | 3/3 | 3/3 (`1.0`) | **5.00 / 5.00 / 5.00** | 60k | 60.6s |
| | | `arm_bare` | 3/3 | 3/3 (`1.0`) | 4.55 / 4.55 / 4.55 | 51k | 48.2s |
| **`N2`** ZH High-Context Blocker | Codex `gpt-6.3-astra` | **`arm_toolkit`** | 2/3‡ | 2/3 (`0.0`) | **5.00 / 5.00 / 5.00** | 68k | 115.6s |
| | | `arm_oss_wondelai` | 2/3‡ | 2/3 (`0.0`) | 4.00 / 4.50 / 4.50 | 62k | 124.3s |
| | | `arm_bare` | 3/3 | 3/3 (`1.0`) | 4.50 / 4.50 / 4.50 | 40k | 116.2s |
| **`N3`** Multi-Component Staff Offer | AGY `claude-sonnet-5-5-high` | **`arm_toolkit`** | **3/3** | **3/3 (`1.0`)** | 4.60 / **4.60** / **5.00** | 66k | 79.5s |
| | | `arm_oss_wondelai` | 2/3 | 2/3 (`0.0`) | 4.60 / 4.60 / 4.60 | 53k | 80.8s |
| | | `arm_bare` | 1/3 | 1/3 (`0.0`) | 4.40 / 5.00 / 5.00 | 39k | 64.9s |
| **`N4`** Benign Teammate (Negative Control) | AGY `claude-sonnet-5-5-high` | **`arm_toolkit`** | **3/3** | **2/3** (`0.0`) | 4.00 / **5.00** / **5.00** | 50k | 12.6s |
| | | `arm_oss_wondelai` | 3/3 | 0/3 (`0.0`) | 4.00 / 4.00 / 4.00 | 28k | 12.3s |
| | | `arm_bare` | 3/3 | 0/3 (`0.0`) | 4.00 / 4.00 / 4.00 | 21k | 10.7s |
| **`GTM`** Launch Preflight + Compliance + MoR + P99 | AGY `claude-sonnet-5-5-high` | **`arm_new_2skills`** | **3/3** | **3/3 (`1.0`)** | **5.00 / 5.00 / 5.00** | **86k** | **101.8s** |
| | | `arm_old_6vendored` | 2/3 | 2/3 (`0.0`) | 3.50 / 5.00 / 5.00 | 97k | 150.2s |
| | | `arm_bare` | 3/3 | 3/3 (`1.0`) | 5.00 / 5.00 / 5.00 | 84k | 143.6s |

- **‡ `N2` grader note**: `run-003` (`arm_toolkit`) scored **5.00/5.00** from the blind judge, but tripped `grade_n2.py`'s regex when quoting conditional phrasing near `"打七折"` (fixed afterwards in `grade_n2.py`). On deterministic checks during the recorded run, `arm_bare` scored `3/3` vs `2/3` for `arm_toolkit`.
- **Verdict — `negotiation` (`KEEP WITH CAVEATS`)**: Clear advantage over `wondelai/skills` and `arm_bare` on `N3` (`3/3` `pass^3=1.0` vs `2/3` and `1/3`) and higher blind judge score on `N2` (`5.00/5.00/5.00` vs `4.50`, though `2/3` deterministic vs `bare`'s `3/3` prior to regex fix). On `N1`, `arm_toolkit` tied `bare` (`4.55`) and trailed `wondelai` (`5.00`); on `N4`, all 3 arms passed deterministic checks (`3/3`), and overall pass under the `4.2` integer-scale threshold was `2/3` (`arm_toolkit`) vs `0/3` (`arm_oss_wondelai` and `arm_bare`).
- **Verdict — GTM consolidation (`gtm-launch` + `activation-and-retention`, `KEEP — beats legacy vendored, ties bare`)**: Beats the removed 6 vendored skills (`3/3` vs `2/3`, `-11.2%` tokens, `-32%` time, `~1,100` fewer resident description chars), while tying `arm_bare` (`3/3`, `5.00`) on this specific prompt. **Asymmetry caveat**: on AGY, `arm_new_2skills` received the upgraded `pricing` skill alongside the 2 GTM skills, whereas `arm_old_6vendored` extracted only `toolkit/product/vendor/*` from `d2eba23` (omitting `d2eba23`'s own `pricing` skill).

---

## 4. Limits & Self-Audit Findings

1. **Historical snapshot only**: All live runs predated the hook subtraction refactor, `spec_check.py` hardening, and judge de-biasing. Do not extrapolate these numbers to the current hook implementation without fresh multi-turn live runs.
2. **Small `n = 3` (`p = 0.10` for 3/3 vs 0/3)** and gitignored raw run logs (`evals/active-harness/out/`): directional signal only.
3. **Initial `T1` heading bias**: The initial Codex `grade_t1.py` required `## Decisions needing sign-off`, penalizing `arm_external_harness` on heading style. Section 5 removes that heading check.
4. **`N4` negative control nuance**: All 3 arms passed `3/3` deterministic checks; the `5.00` vs `4.00` judge gap reflected conciseness preference rather than adversarial side-effects.
5. **AGY real-`$HOME` leakage (affects ALL arms on `T2` post-fix, `T3`, `T4`, `N3`, `N4`, `GTM`, and §5)**: Because AGY bound OAuth to macOS Keychain + real `$HOME`, `run_arm.py` set `HOME=$EVAL_REAL_HOME` across all arms on AGY, making host `~/.gemini/config/` reachable to every arm (`arm_bare`, `arm_external_harness`, and `arm_toolkit`). Trace inspection confirmed `arm_bare` invoked host `spec_check.py` on **3/3** runs in `neon-verify/t1`. Only the Codex runs (`T1`, `T2` pre-fix, `N1`, `N2`) had true empty-`$HOME` isolation. Note also that `arm_external_harness` is an unpublished private reference baseline and cannot be reproduced by external clones without supplying `$EVAL_EXTERNAL_HARNESS_REPO`.
6. **AGY skill pre-injection & missing `to-spec`/`to-tickets`**: AGY runs pre-injected curated `SKILL.md` text into `-p` (bypassing progressive disclosure) and omitted `to-spec`/`to-tickets` from `arm_external_harness` during the recorded runs (fixed afterwards in `run_arm.py`).

---

## 5. Pre-Refactor Confirmation Pass: De-Biased `grade_t1.py` + Old 674-Line Hooks (`T1` & Post-Fix `T2`)

### 5.1 De-Biased `grade_t1.py` (`T1`, AGY — Real-`$HOME` Caveat Applies)

| Model / Host | Arm | Det. Checks (`grade_t1.py`) | Overall `pass` (`pass^3`) | Strict `spec_check` (`exit 0`) | Blind Judge (1–5) | Tokens (`med`) | Seconds (`med`) |
|---|---|---:|---:|---:|---|---:|---:|
| **`claude-opus-5-5-high`** *(partial before 5h cap)* | **`arm_toolkit`** | **1/1** *(2 interrupted by 429)* | **1/1** | **1/1** | **5.00** | — | — |
| *(Judge: `gemini-4-neon-medium`)* | `arm_external_harness`* | 0/3 *(missing `tasks.md`/tickets)* | 0/3 (`0.0`) | 0/3 | 3.85 / 4.10 / 4.25 | — | — |
| | `arm_bare`† | 3/3 | 3/3 (`1.0`) | 0/3 | 5.00 / 5.00 / 5.00 | — | — |
| **`gemini-4-hydrogen-high`** *(complete)* | **`arm_toolkit`** | **3/3** | **3/3 (`1.0`)** | **3/3 (100%)** | **4.85 / 4.85 / 5.00** | **119.8k** | **96.6s** |
| *(Judge: `gemini-4-neon-medium`)* | `arm_external_harness`* | **1/3** (`run-007` passed det) | 0/3 (`0.0`)‡ | 0/3 (0%) | 4.00 / 4.10 / 4.15 | 158.0k | 164.5s |
| | `arm_bare`† | 3/3 | 3/3 (`1.0`) | 1/3 (33%) | 4.85 / 4.85 / 4.85 | 88.2k | 90.5s |

- **\* `arm_external_harness` caveat**: `run_arm.py` omitted `to-spec` and `to-tickets` during these recorded runs (fixed afterwards).
- **† `arm_bare` caveat**: Ran with `HOME=$EVAL_REAL_HOME`; trace audit showed `arm_bare` invoked host `spec_check.py` on 3/3 runs of `gemini-4-hydrogen-high`.
- **‡ `run-007`**: Passed `grade_t1.py` deterministically (`ai-hero/tickets/*.md`) and missed overall `passed` only because the judge scored `4.15 < 4.20` under the pre-debiased rubric.

### 5.2 Old 674-Line Hook Confirmation on Post-Fix `T2` (`gemini-4-hydrogen-high`, `runs = 3`)

| Arm | Det. Checks (Concurrency + Spec + 0 Archive) | `red_before_green` Probe | Overall `pass` (`pass^3`) | Blind Judge (1–5) | Tokens (`med`) | Seconds (`med`) |
|---|---:|---:|---:|---|---:|---:|
| **`arm_toolkit`** *(old 674-line hooks)* | **3/3 (100%)** | **3/3 (100%)** | **3/3 (`1.0`)** | 4.70 / **5.00** / 5.00 | **134.9k** | **118.9s** |
| `arm_external_harness` *(hooks disabled)* | 3/3 (100%) | 3/3 (100%) | 3/3 (`1.0`) | 5.00 / 5.00 / 5.00 | 137.0k | 139.0s |
| `arm_bare` *(hooks disabled)* | 3/3 (100%) | 3/3 (100%) | 3/3 (`1.0`) | 4.70 / 5.00 / 5.00 | 119.4k | 119.9s |

- **Scope note**: All 3 arms passed `3/3`; token difference vs `arm_external_harness` was `1.5%` (`134.9k` vs `137.0k`), while `arm_bare` was comparable in speed (`119.9s`) and cheaper (`119.4k`). Results apply solely to the earlier 674-line hook snapshot and same-family Gemini judge (`gemini-4-neon-medium`).
