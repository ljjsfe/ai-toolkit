---
name: design-discussion
description: >-
  Hold an open-ended design conversation before planning: one question + guess per turn, frame goal
  and constraints before proposing, 2–3 distinct mechanisms, and a live decision log. Trigger on
  "discuss the design", 讨论方案/聊设计; once settled use system-design, spec, or agent-architecture.
version: 1.5.0
sources:
  - upstream/superpowers/skills/brainstorming (MIT) — think wide privately, nothing built before approval [port "generate several privately" "nothing gets built during the discussion"]
  - upstream/superpowers/skills/brainstorming/{SKILL.md,builder-check-prompt.md} (MIT) — design played back in short chunks each ending with a what-is-missing question; builder check as a required subagent pass with a prompt and three-pile triage; sizing and splitting the work [port "end the chunk by asking what is wrong or missing" "dispatch a fresh subagent" "minor, my call" "say how big the work is" "several independent designs"]
  - upstream/superpowers/skills/brainstorming/SKILL.md (MIT, v7.1.0) — ask only when the answer changes what gets built, else state the call as a proposal; why first, open-ended, no example answers; process steps are your own calls; skip redundant why/doc ceremony for small one-message changes [port "would change what gets built" "no example answers attached" "never ask about process"]
  - upstream/addyosmani-agent-skills/skills/interview-me (MIT) — one question with a guess attached, "want vs should want" probe, predict-the-next-three stop test, bare assent is not a yes [port "with your guess attached" "justifying to an imagined reviewer" "reaction to the next three questions" "covers only what you actually showed"]
  - upstream/addyosmani-agent-skills/skills/idea-refine (MIT) — directions must differ, not vary; name what each bets on; a not-doing list [port "differ in mechanism, not in parameters" "and the bet it makes" "what this deliberately will not do"]
  - upstream/mattpocock-skills/skills/engineering/domain-modeling (MIT) — sharpen overloaded terms, edge-case scenarios, check the code, ADR only when hard to reverse, surprising and a real trade-off [port "overloaded nouns" "boundary scenarios" "check the code and raise" "surprising without context"]
  - upstream/mattpocock-skills/skills/engineering/grill-with-docs (MIT) — record decisions and terms as they settle, not at the end [port "whenever something settles, not at the end"]
  - upstream/compound-engineering-plugin/skills/ce-brainstorm/references/{approaches,dialogue,interaction-rules,settled-decisions}.md (MIT) — present all approaches before recommending, anti-genericness test, look up rather than ask, integration check, no self-settling of decisions [port "show all of them before you recommend" "generic article on the topic" "look it up instead of asking" "combine what has been decided" "only the user settles a decision"]
  - upstream/compound-engineering-plugin/skills/ce-brainstorm/references/blindspot-pass.md (MIT) — a blindspot pass for users who cannot evaluate the options themselves [port "a decision map, not a lesson" "not when they are merely undecided" "settled by evidence is not a decision"]
  - upstream/gstack/office-hours (MIT) — premise challenge (right problem, cost of doing nothing, what already exists); minimal versus long-term versus lateral approaches [port "is this the right problem" "the minimal version"]
  - upstream/gstack/office-hours (MIT) — landscape search before proposing; premises the user must explicitly agree to [port "search generic category terms" "where the conventional approach is wrong" "agree or disagree with each"]
  - upstream/janestreet-agent-skills/socratic-tutor/SKILL.md (MIT, https://github.com/janestreet/agent_skills) — ambiguous-intent confirmation guard before starting a multi-turn loop; never project unstated constraints onto the user's answer [port "ask in one sentence before starting the loop" "never attribute to the user a constraint"]
  - upstream/google-elephant-goldfish-model (Apache-2.0, https://github.com/google/elephant-goldfish-model) — width-limited 3-level BFS codebase probe, dual-heading amnesiac goldfish cold-read restatement, and anti-false-compromise architectural inversion check [port "3-level width-limited bfs" "what this proposes" "how the existing system works, per this document" "no false compromise detected"]
  - authored for this toolkit (inspired by Lauren Tan / @poteto's empirical-research skill) — pre-design empirical probe before settling load-bearing technical assumptions [port "pre-design empirical probe"]
---

# Design Discussion

Each answer should change the next question: a dialogue that converges on decisions, not an
interview that collects requirements. If it is unclear whether the user wants a quick recommendation or a multi-turn design discussion, ask in one
sentence before starting the loop.

## Iron laws

1. **One question per message, with your guess attached (except the why).** Ask only a question whose answer
   would change what gets built and that neither the request nor the code answers; otherwise state
   your call and reason as a proposal the user can correct. Ask the single question that most
   changes the design, state what you expect the answer to be and why, then wait.
   **Exception — the why.** If the user has not said why they want this (and neither the
   request nor the code states the goal), ask that first, as one open question in their terms
   with no example answers attached and no guess; if the goal is already stated, restate your
   understanding for correction instead of re-asking.
   **Never ask about process** (writing things up, where files go, whether to look further, how
   to show something): those are your calls — do them and say so. Not process: the mode check
   before the loop, consent before sending anything off the machine, and the blindspot offer.
2. **No approaches before the frame.** Until the goal, the binding constraints and the test for
   "good" are stated (or recorded as assumptions), do not propose a solution. Before the first
   proposal, ask what the user already has in mind; your framing anchors theirs.
3. **Approaches differ in mechanism, not in parameters.** Show all of them before you
   recommend one.
4. **Keep a decision log and honour it.** A decided item is not re-asked; it reopens only on
   new evidence, which you name. Only the user settles a decision — your own proposal that they
   did not engage with stays *open*, "sounds good" covers only what you actually showed, and you
   never attribute to the user a constraint or implication they did not state.
5. **Stop when the next answers would not change the design.** Test: can you predict the
   user's reaction to the next three questions you would ask? If yes, write the doc.
6. **Nothing gets built during the discussion.** Reading code to answer a question is fine;
   scaffolding, installing or writing product code waits for an approved design doc.

## Step 1 — Frame (goal, constraints, "good")

Cover this ground through the one-at-a-time dialogue, never as a checklist read aloud:

| ground | what settles it |
|---|---|
| goal | the outcome in one sentence, and who or what benefits |
| what "good" means | an observable test: a latency, a failure it must survive, a change it must make cheap |
| binding constraints | the one or two that actually bind (team, existing system, deadline, cost) |
| non-goals | what this deliberately will not do — make it explicit; it is where misalignment hides |
| premise | is this the right problem? what happens if nothing is built? what already partly does it? |

- Look it up instead of asking when the code or docs can answer; check the code and raise any
  contradiction with what the user says before building on it. On an unfamiliar or large repo,
  never run a blind recursive `find`/`ls -R` — run a **3-level width-limited BFS** probe first,
  then inspect candidate modules in ~1,500-line symbol-chunked read-only slices.
- Before proposing, learn the landscape (generic category terms only; ask before sending
  anything off the machine), then get the numbered premises agreed or disagreed one by one.
  Read `references/dialogue.md`, "Grounding the frame", before starting.
- **Unfamiliar territory.** If the user cannot weigh the options (they say so, or two "no idea,
  you decide" answers in a row on a domain-judgement point), offer a blindspot pass — a decision
  map, not a lesson, of 3–7 decisions with your defaults. It is not when they are merely
  undecided. Read `references/blindspot-pass.md` when that signal appears.
- Probe virtue-word goals ("scalable", "clean") for the concrete situation behind them.

## Step 2 — Sharpen the language

Whenever a vague term, overloaded noun or unexamined assumption is load-bearing, stop and pin
it with a boundary scenario. Read `references/dialogue.md`, "Sharpen the language", when one
appears.

## Step 3 — Lay out the approaches

Generate several privately and drop the weak ones. Present 2-3 that differ on a real axis
(where state lives, who owns the invariant, sync versus async). A useful spread is the minimal version (smallest change that meets the goal), the long-term version, and
one lateral reframing. Drop any approach that would appear in a generic article on the topic
without reference to this system. For each give: the mechanism in two sentences, what it is
best at, what it costs, and the bet it makes. Before settling, run an **anti-false-compromise
check**: if two binding constraints appear mutually exclusive, test whether an architectural
inversion satisfies both and state its secondary operational cost; if no tension hides a false
compromise, state `No false compromise detected`. When an approach rests on an unverified load-bearing
assumption about model capability, tail latency, quota limits or unfamiliar framework behaviour,
run a small **pre-design empirical probe** (a short benchmark, live API call or minimal
prototype) to falsify it before committing the design rather than debating on paper. Then
recommend one, tied to the stated test for
"good", with anything larger than the goal needs offered as an option rather than the default.

## Step 4 — Play back, run the log and converge

Play the design back in 200–300-word chunks as parts form, marking what you filled in as your
proposal, and end each chunk by asking what is wrong or missing. Log decisions whenever
something settles, not at the end; before closing, check combinations of decisions once each.
Not converging after several rounds → step back to the frame. Before the first playback, read
`references/dialogue.md`, "Playback and convergence".

## Step 5 — Size and split

Once an approach is chosen, say how big the work is in plain words; the user can override it.

| size | design doc | builder check |
|---|---|---|
| small change | short: what was already covered, a line or two per heading (if the whole change fits in one message, showing the exact diff *is* the design; for a standalone one-file tool with obvious defaults, build it and state the defaults) | no |
| project | the full doc below | required |

If it grows, step up a size. If it is really several independent designs (no shared decision,
any ship order), agree an order and discuss one at a time; log the others as open.

## Hand-offs

| need | use |
|---|---|
| capacity, cost, uptime numbers, or reviewing a finished design | system-design |
| pinning settled behaviour as capability specs, change deltas and tasks | spec |
| what to build and what goes into a first version | product-scoping |
| whether to adopt, build or migrate to a specific technology | adopt-or-build |
| an agent system's topology, tool surface and stop conditions | agent-architecture |
| a strategic or career-level bet behind the design | liu-ayi |
| building mastery of an unfamiliar domain or codebase | socratic-tutor |

## Output

Show the log whenever it changes. At the end, write the design doc so a builder could plan
from it without the conversation. For a project-sized design, run the builder check first:
dispatch a fresh subagent with no
conversation history on the saved doc, sort its questions into three piles (answered already ·
minor, my call · the user's) and bring only the user's pile back, in one message. When the
doc is written, read `references/builder-check.md` (prompt, triage rules) before dispatching.

```
DECISION LOG
  Decided:  D1 <decision> — chosen over <alternative>: <reason> (user-chosen | user-approved)
  Open:     O1 <question> — would change <which part of the design>
  Rejected: R1 <option> — <reason>

DESIGN DOC — <topic>
Goal:            <one sentence; who benefits>
Good means:      <observable test(s)>
Constraints:     <binding ones only>
Non-goals:       <list>
Terms:           <term = precise meaning>   (only those sharpened in Step 2)
Approach:        <chosen mechanism, and why it beats the alternatives on the test above>
Decisions:       D1..Dn with rejected alternatives; flag as ADR-worthy only those that are hard
                 to reverse, surprising without context, and the result of a real trade-off
Assumptions:     <unverified, each with how to check it>
Open questions:  <only those that would change the design>
Left to builder: <deliberately undecided details>
```
