---
name: agent-architecture
description: >-
  Design or review a production or unattended LLM agent system: whether an agent is needed,
  topology, append-only state, tool surface, context/cache pipeline, stop conditions, and human
  gates. Not for dispatching subagents in this session (use agent-orchestration); pair with
  agent-security once tools or credentials are involved.
version: 1.3.0
sources:
  - upstream/humanlayer-12-factor-agents/content/factor-{05-unify-execution-state,07-contact-humans-with-tools,09-compact-errors}.md (prose CC BY-SA 4.0 — ideas only, no wording) — unified event-log state, human contact as a tool call, compact errors with a ceiling [port "one append-only event log is the state" "human gate that is a tool call" "consecutive-error ceiling"]
  - upstream/muratcankoylan-agent-skills-for-context-engineering/skills/{multi-agent-patterns,tool-design,context-optimization,context-compression,self-managed-context,filesystem-context,long-horizon-prompting,harness-engineering} (MIT) — fan-out caps, verbatim pass-through, few general tools, cache-aware ordering, staged reduction, files for large outputs, persistence paired with verification, harness surfaces [port "cap fan-out at about 3–5 workers" "do not let the supervisor paraphrase" "a few general primitives" "order the prompt from stable to volatile" "an edit is priced by its tail" "reduce in stages" "large outputs go to files" "pair persistence with verification" "harness surfaces"]
  - upstream/everything-claude-code/skills/{agent-architecture-audit,prompt-caching-strategy,regex-vs-llm-structured-text,cost-aware-llm-pipeline} (MIT) — layered review, cache savings from usage counters, code-first parsing, pinned model per role [port "walk the layers in order" "claim savings only" "parse with code first" "pin the model per role"]
  - upstream/everything-claude-code/skills/agent-architecture-audit (MIT) — the full 12-layer stack (incl. distillation, active recall, hidden repair loops, stale persistence), ready rg anti-pattern queries, per-finding symptom / mechanism / evidence / confidence, code-first fix order, severity model and report schema [port "falsify each wrapper layer before blaming the model" "hidden repair loops" "stale persistence" "Ready anti-pattern queries" "symptom, mechanism, source layer, root cause, evidence" "Fix in code before touching prompt wording" "Fix order — code first, prompt last" "primary_failure_mode" "Severity model"]
  - upstream/oh-my-claudecode/skills/autopilot/SKILL.md (MIT) — AFK assumption protocol for unattended runs (assumptions with basis and reversibility, hard-to-reverse guesses parked, report led by veto-ranked assumptions) [port "when no human can be reached" "statement, basis, reversibility" "build only its reversible direction" "ranked by how likely the returning"]
  - authored for this toolkit — agent system architecture [idea]
  - authored for this toolkit (post-mortem hardening) — code vs. LLM semantic boundary, strict typed tool schemas without untyped dicts, and early real-boundary tracer bullet [port "never build Python regex wordlists" "never untyped" "real-boundary tracer bullet"]
---

# Agent Architecture

Design the system on paper before writing the loop. Most agent failures are architecture
failures that look like model failures.

## Iron laws

1. **Write the stop conditions before the loop.** Every loop has a turn cap, a spend cap, a
   consecutive-error ceiling for runtime tool errors (the same failure three times in a row → stop and escalate to a human), and a success check that is not the agent's own claim of success.
2. **A requirement that lives only in the prompt is a wish.** If the agent *must* call a tool
   or validate an output, enforce it in code and confirm from the trace that it happened.
   Models can report tool calls they never made. (Permissions and limits: `agent-security`.)
3. **One append-only event log is the state.** Derive the current step, retry count and
   "waiting for human" from that log instead of keeping a parallel state machine. Logging an
   intent before a side effect does not make a crash safe — afterwards you cannot tell whether
   the action happened. Pass an idempotency key derived from the event ID to every
   side-effecting call, so a resumed run can repeat it harmlessly (see `production-ops`).
4. **Pair persistence with verification.** Never add "keep going / don't give up" pressure
   without an equally strong check on the result, and list the near-misses that do not count
   (narrowed scope, a survey instead of the artifact, "reduced to" an unproven step). Pressure
   without a gate produces confident fake completion.
5. **Irreversible actions pass a human gate that is a tool call** (`request_approval(action,
   diff)`), not a sentence in the prompt asking the model to be careful. The rest of the rules
   for destructive actions are in `agent-security`.

## Step 1 — One agent or several?

Valid reasons for more than one agent: **context isolation** (a subtask would flood the main
context with material the main task does not need), **parallelism** over independent inputs,
or a **separate evaluator** that must not share the generator's context. "It mirrors a team"
is not a reason: a planner persona and a coder persona can share one context.

For large volumes of templated text, parse with code first, score each parse's confidence,
and send only the low-confidence items to the cheapest model that handles them.

**Code vs. LLM boundary:** code owns hard invariants, permissions, state transactions,
structured filtering, numeric comparisons and deterministic rendering. Open-ended
natural-language intent, paraphrase/synonym resolution and entity/metric classification belong
to the model's typed tool schema or closed enum — never build Python regex wordlists or
denylists to parse free-form user prose.

## Step 2 — Topology and handoffs

- **Subagents isolate context; they do not reproduce an org chart.**
- **Cap fan-out at about 3–5 workers per supervisor that reads their output into its own
  context.** Past that its context fills with worker output; add a tier, or have workers write
  results to files and pass back only paths and summaries.
- **Do not let the supervisor paraphrase the answer.** When a worker's output *is* the result,
  pass it through verbatim; every restatement loses detail.
- **Handoffs are typed contracts, not personas.** Write the return schema before the worker
  prompt: named fields and named checks (`sources: list[url]`, `tests_passed: bool`,
  `open_questions: list[str]`). Downstream steps wait on fields, not on prose.

## Step 3 — Tool surface

- With a strong model, a few general primitives (shell, SQL, HTTP) often beat many narrow
  tools. Use narrow tools where you need a safety boundary, not for convenience.
- **Keep tool schemas strictly typed:** define explicit fields and closed enums — never untyped
  `dict[str, Any]` or open `object` blobs, which defeat constrained decoding and trigger schema
  compilation or decode-time timeouts.
- Repeated identical tool errors count toward the error ceiling.
- **Mark every destructive tool** and design it to `agent-security`'s rules (exact
  identifiers, dry run, human gate). When packaging tools as an MCP server, see optional
  `mcp-builder` / `mcp-server-dev` in `toolkit/external.yaml`.

## Step 4 — Context pipeline

- **Order the prompt from stable to volatile.** Nothing that changes per request (timestamps,
  request IDs, user names) goes into the system prompt or early in the prefix: one changed byte
  invalidates the cache for everything after it. Tool definitions sit before the system prompt
  in the cached prefix on some providers (Anthropic: tools → system → messages), so adding,
  removing or reordering tools mid-session — dynamic tool loading, MCP reconnects — invalidates
  the whole cache.
- **An edit is priced by its tail.** Changing early context re-bills every token after it.
  Batch edits; do not compact a small early region that sits under a long, still-useful tail.
- **Reduce in stages, each with its own trigger:** cap tool outputs → drop stale tool results →
  summarise old turns → full compaction. One blunt summarise-at-the-limit step loses the wrong
  things. Qualify each model/version/prompt before delegating self-compaction to the model
  (uptake varies by an order of magnitude across models), and always keep a harness-scheduled
  threshold as fallback.
- **Large outputs go to files;** the context gets a path and a short summary.
- **Model-written notes are untrusted input** to the next context — see `agent-security`.
- **Measure tokens per completed task,** including re-fetches. Frequent re-fetching of
  compressed material means compression is too aggressive.

## Step 5 — Cost and model choice

- **Pin the model per role in the system's code or config,** so a default never decides cost.
  (For dispatching subagents yourself, see `agent-orchestration`.)
- **Caching:** on providers that charge for cache writes, a prefix used once costs more cached
  than uncached. Claim savings only
  from the provider's usage counters (cache-read / cache-write tokens), never from arithmetic.

## Step 6 — Harness surfaces (autonomous or long-running agents)

Before granting autonomy, assign every file and resource to one of four surfaces:

| surface | examples | agent may |
|---|---|---|
| locked | eval suite, rubric (see `agent-evals`), secrets, CI config | read only, or not at all |
| editable | the code or document being worked on | read and write |
| append-only | run logs, results — failed attempts included | add, never edit or delete |
| human-controlled | budget, deploys, merges, credentials | request via the human gate |

**When no human can be reached** (headless or overnight run, unanswered question), the agent
keeps going but never guesses silently:

- Record each guess that would have been a question as an assumption — statement, basis,
  reversibility — in an assumptions file the human will read.
- A guess that is hard to undo, surprising, or a real trade-off is not assumed: park it as a
  pending decision (options, recommendation) and build only its reversible direction, or defer it.
- The completion report opens with the open assumptions, ranked by how likely the returning
  human is to veto each.

## Output — the design note

Produce a design note before code, with one line or a short table for each:
goal and success check · one agent or several, and why · topology and fan-out · handoff schemas ·
tool list with destructive tools marked · state/event log shape · context budget and reduction
stages · model per role and the expected cost per task · stop conditions · human gates ·
harness surfaces · early real-boundary tracer bullet (live model, real auth/protocol and p95
latency probe at Slice 1–2 before scaling offline eval loops) · how it will be evaluated (see
`agent-evals`).

## Review mode — an existing agent misbehaves

Do not blame the model first. Walk the layers in order, and falsify each wrapper layer before
blaming the model:

| layer | question |
|---|---|
| 1 system prompt | does it contradict itself or the tool descriptions? |
| 2 session history | are stale turns still injected? |
| 3 long-term memory | does an old fact outrank the user's correction? |
| 4 distillation | does a summary re-enter as if it were a source fact? |
| 5 active recall | is the same material re-summarised by several layers? |
| 6 tool selection | can the model skip a required tool and still answer? |
| 7 tool execution | did the call actually run, with the arguments in the log? |
| 8 tool interpretation | is the tool output truncated, misparsed or ignored? |
| 9 answer shaping | is the final format corrupted on the way out? |
| 10 platform rendering | does the UI, API or CLI alter a correct answer? |
| 11 hidden repair loops | does a fallback or auto-fix step run a second model pass? |
| 12 stale persistence | is an expired or cached artifact served as live evidence? |

Each finding states symptom, mechanism, source layer, root cause, evidence (`file:line` or
trace row) and confidence 0.0–1.0, with a severity of critical / high / medium / low. Fix in
code before touching prompt wording (for wrapper, plumbing and contract bugs — never by bolting
regex patches onto open-ended natural language). Fix the first layer that fails, then re-check
from that layer down.

Read `references/review-audit.md` when running a full audit: ready `rg` anti-pattern queries,
the severity model, the code-first fix order and the JSON report schema.
