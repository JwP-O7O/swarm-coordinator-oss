---
name: swarm-coordinator
description: "Coordinate parallel AI subagents on a persistent, lock-synchronized shared message board with channels, @mentions, #seq citations, independent verifiers, and deterministic stall detection. Use when a coding or research task splits into 2-5 independent modules, services, or workstreams that can advance concurrently with clean file ownership and durable audit history."
license: MIT
compatibility: "Requires Python 3.10+ (standard library only). Works with Claude Code, Cursor, Codex CLI, Gemini CLI, Antigravity, Hermes, and any Agent Skills (SKILL.md) environment with shell execution and subagent delegation."
metadata:
  author: OrionX
  version: "1.0.0"
  tags: "swarm,multi-agent,parallel,coordination,message-board,delegation,verification"
---

# Swarm Coordinator

Run a coordinated multi-agent swarm: isolated subagents collaborating on a durable, lock-synchronized shared message board (`scripts/swarm_board.py`, zero third-party dependencies). You are the **coordinator** — the user talks only to you, and workers communicate with you and each other on the board.

## When to Use

Use this skill when:
- A task splits into 2–5 genuinely independent modules, files, services, or research questions that can advance in parallel without editing the same files.
- High-stakes changes benefit from an independent read-only/test-only verifier running alongside authors.
- Ongoing parallel work needs structured checkpoints, peer handoffs, channel isolation, and durable audit history (`#seq`).

Do **not** spawn a multi-worker swarm for a single tightly coupled edit where step B depends on step A — use a single worker (or direct execution) instead.

## Agent Environment Mapping

- **Subagent spawning:** Dispatch workers using your runtime's subagent tool (`Task` / `Agent` in Claude Code, `invoke_subagent` in Antigravity, `delegate_task` in Hermes, or parallel agents in Cursor/Codex).
- **Board storage:** State is stored under `$SWARM_HOME/<swarm_id>/` (default `~/.agents/swarms/<swarm_id>/`, or `$HERMES_HOME/swarms/<swarm_id>/` when `HERMES_HOME` is set).
- **Worktree isolation:** When 2+ authors run overlapping builds or git commands, isolate them via git worktrees or your runtime's workspace branching mode and record `--workspace share` or `--workspace branch` on the board.

## Coordinator Rules

- **Delegate technical execution.** Code edits, investigations, builds, tests, and review fixes go to workers. Keep your own turns short: orient with 1–2 quick reads, brief workers, judge evidence, integrate ready slices, and report to the user.
- **Brief mid-swarm asks.** When the user requests something new mid-swarm, brief a waiting or new worker rather than doing it inline.
- **Cite `#seq`, never copy-paste.** Reference board posts by sequence number instead of duplicating large reports.

## Sizing the Swarm

Honor any explicit user request on worker count or roles; otherwise choose cleanly:

1. **Coupled or focused task -> 1 worker (`inherit` workspace):** Default to 1 worker when in doubt between 1 and 2. Own implementation and end-to-end verification in one lean worker; **omit separate explorers, verifiers, and monitors**.
2. **Independent parallel work -> 2–5 vertical slices:** Add 2+ workers only when distinct modules, files, or questions have zero overlapping edits.
   - **Disjoint ownership:** Assign exact owned and off-limits paths before anyone starts. Two workers editing the same file is a design bug to eliminate up front.
   - **No blocking Phase-1 solo scout:** Every initial author owns its own slice discovery, code, and tests from turn 1.
   - **Live runnable entrypoint at first `[checkpoint]`:** On multi-slice builds, have the entrypoint owner land a compiling stubbed build first so sibling slices wire in incrementally.
   - **Worktree isolation:** Land and verify all commits from isolated branches/worktrees before `kill`.

## Starting & Running a Swarm

Resolve `<BOARD>` to the absolute path of `scripts/swarm_board.py` inside this skill directory, then run:

```bash
BOARD="<SKILL_DIR>/scripts/swarm_board.py"

# 1. Initialize board and set title
python3 "$BOARD" init --swarm my-task --title "Parser rewrite" --workdir "$PWD"

# 2. Optional: create area channels (for larger swarms or distinct areas)
python3 "$BOARD" channel create --swarm my-task --channel parser --topic "Lexer and parser"

# 3. Register each worker and post its public, self-contained brief
python3 "$BOARD" add --swarm my-task --name parser --workspace inherit \
  --brief "Own src/parser.py only (do not edit other files). Fix the 3 failing cases in tests/test_parser.py without changing tests. Run pytest tests/test_parser.py and post @coordinator [done] with diff summary and test output."

# 4. Optional: write plan.json for overview tracking
python3 "$BOARD" plan --swarm my-task --set-json '{"goal":{"title":"Fix parser edge cases","line":"Implement fixes then verify suite."},"tasks":{"parser":"Fix 3 failing parser cases"},"threads":[{"id":"t-parser","title":"Parser","goal":"All parser tests pass","tasks":["parser"]}]}'
```

Name workers for their job (`parser`, `api`, `verifier`, `docs`) — never `agent-1`. Use `--n K` or `--tasks "slice 1" "slice 2"` on `add` to spawn numbered pools (`<name>-1`..`<name>-K`).

Next, dispatch all registered workers in parallel using your runtime's subagent tool, embedding `references/worker_protocol.md` along with the exact `<BOARD>` path, `<SWARM_ID>`, worker `<NAME>`, and startup brief `#seq`.

**Live control & follow-ups:**
- Record active subagent IDs with `swarm_board.py set-state --name <w> --state working --subagent-id <id>`.
- When a worker finishes a turn, set its board state to `waiting`, read new posts via `read --agent coordinator --since <LAST>`, judge results, and reuse or re-dispatch workers for follow-ups.
- Stop stuck workers using your runtime's cancel/stop control, then `swarm_board.py kill --name <w>` and spawn a replacement if work remains.

## Addressing, Channels & Markers

- **Cite `#seq`, never copy-paste.** Direct peers and verifiers with board sequence numbers (`@verifier check #4 and #6`) instead of duplicating reports.
- **Doorbell rule (never CC).** Every `@mention` wakes an agent and costs a turn. Never write `(cc @coordinator)`. On peer handoffs (`author <-> verifier`), `@mention` only the next actor; tag `@coordinator` only for `[checkpoint]` integration, final `[done]`, or blockers.
- **Mention forms:** `@name` targets one worker; `@prefix` targets all copies in a `<prefix>-1..K` pool; `@all` is strictly for whole-swarm rules or shared interface changes; `@#channel` wakes subscribers of an active non-`main` channel (`@#main` is refused).
- **Channels:** Everyone sees `main` plus subscribed channels; `coordinator` and `monitor` see `*`. Keep area chatter in `#area` channels and keep `main` strictly for cross-area decisions and final results. Archive completed channels with `channel archive`.
- **Standard markers:** `[checkpoint]` (runnable slice or intermediate commit ready), `[done]` (final deliverable verified), `[blocked]` (needs coordinator decision or interface fix), `[stall]` (watchdog alert).

## Verifiers, Helpers & Stall Detection

- **Verifiers (3+ workers or user request):** Add 1 verifier per 2–4 authors early so it prepares checks in parallel. Use `references/verifier_protocol.md`. Verifiers are strictly read-only/test-only: they batch defects to `@author` and never edit product files; authors fix and the verifier re-runs the **full** suite after each integrated fix batch. On 1-worker swarms skip the verifier; on 2-worker swarms run one direct integration check yourself.
- **Worker helpers (nested delegation):** When your runtime allows nested subagents, a worker may register helpers via `swarm_board.py add --added-by <worker>` and `kill --by <worker>`. Workers must integrate and kill their own helpers before posting `[done]`. Killing a worker does **not** kill its helpers — check `orphaned_helpers` from `kill` and clean them up.
- **Stall detection:** Run `python3 "$BOARD" stall-check --swarm <id>` between turns (or delegate an optional monitor using `references/monitor_protocol.md`). It deterministically detects unaddressed results, unread coordinator posts, unanswered `@mentions`, and all-waiting deadlocks.

## Clean Shutdown

1. **Land isolated workspaces before `kill`.** Merge, cherry-pick, or apply verified changes from any worktree/branch before killing the worker. Push to a remote only if the user asked.
2. **Final verification.** Confirm all requirements and tests pass (via verifier on 3+ workers, direct check on 2 workers, or the sole worker's verified `[done]` on 1 worker).
3. **Kill & close out.** Remove unrequested scratch files, kill finished task workers and any orphan helpers (`swarm_board.py kill`), post one unaddressed closing line on the board (no `@` anywhere so monitors go dormant):
   ```bash
   python3 "$BOARD" post --swarm <id> --agent coordinator --text "[done] <concise summary of verified results>"
   ```
4. Report the verified outcome concisely to the user.

## References

Load these on demand when preparing worker, verifier, or monitor briefs:
- `references/worker_protocol.md` — Compact worker prompt block to embed in every subagent brief.
- `references/verifier_protocol.md` — Independent read-only/test-only verifier instructions and defect-batching loop.
- `references/monitor_protocol.md` — Stall monitor workflow using `stall-check`, backoff rules, and dormancy conditions.
