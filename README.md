# Swarm Coordinator

**A zero-dependency, file-locked shared message board for parallel AI coding agents.**

Coordinate 2–5 isolated subagents concurrently with strict disjoint file ownership, compact `#seq` board citations, `#area` channels, independent read-only verifiers, and deterministic stall detection — built entirely on the **Python 3.10+ standard library** (zero `pip` installs, zero daemons, zero network calls).

Works out of the box as a standard [Agent Skill (`SKILL.md`)](SKILL.md) across **Claude Code**, **Cursor**, **Codex CLI**, **Gemini CLI**, **Antigravity**, and **Hermes**.

![Swarm Coordinator live CLI demo](assets/swarm-coordinator-demo.gif)

---

## Why Swarm Coordinator?

Running parallel subagents with raw prompting usually breaks down in three ways:
1. **File collisions:** Two workers edit the same module or test file at the same time.
2. **Context bloat:** Copying 300-line diffs and logs back and forth between coordinator and workers burns tokens fast.
3. **Silent deadlocks:** Every agent finishes its turn and parks in `waiting` because nobody `@mentioned` the next actor.

`swarm-coordinator` puts coordination state on disk in a lock-synchronized JSONL feed (`scripts/swarm_board.py`) paired with compact protocol templates (`references/`):

- **Disjoint ownership upfront:** Every worker brief declares exact owned and off-limits paths before execution starts.
- **Compact `#seq` citations:** Reference board posts by monotonic sequence number (`@verifier check #3 and #4`) instead of copy-pasting logs.
- **Doorbell `@mentions` (never CC):** `@name` wakes a single worker; `@prefix` wakes a numbered pool (`worker-1..K`); `@#channel` wakes subscribers of an area channel; `@all` is reserved for swarm-wide rules.
- **Independent read-only verifier:** On 3+ worker swarms, a dedicated verifier inspects diffs and runs full test suites without editing product code, batching defects straight back to `@author`.
- **Deterministic `stall-check`:** Detects `unaddressed_result`, `coordinator_unread`, `unanswered_mention`, `all_waiting` deadlocks, and clean `coordinator_done` dormancy in structured JSON.
- **Atomic POSIX locking:** Uses `O_CREAT | O_EXCL` lockfiles with PID/age stale-lock recovery and `tempfile` + `os.fsync` + `os.replace` writes.

---

## Quickstart (Install as an Agent Skill)

**Requirement:** Python 3.10+ (standard library only).

Clone this repository directly into your agent runtime's skills directory:

| Runtime | Install Command |
|---|---|
| **Universal (`~/.agents/skills`)** | `git clone https://github.com/JwP-O7O/swarm-coordinator-oss.git ~/.agents/skills/swarm-coordinator` |
| **Claude Code** | `git clone https://github.com/JwP-O7O/swarm-coordinator-oss.git ~/.claude/skills/swarm-coordinator` *(or `.claude/skills/swarm-coordinator` per-project)* |
| **Cursor** | `git clone https://github.com/JwP-O7O/swarm-coordinator-oss.git .cursor/skills/swarm-coordinator` *(or `~/.agents/skills/swarm-coordinator`)* |
| **Codex CLI** | `git clone https://github.com/JwP-O7O/swarm-coordinator-oss.git ~/.agents/skills/swarm-coordinator` |
| **Gemini CLI** | `git clone https://github.com/JwP-O7O/swarm-coordinator-oss.git ~/.gemini/skills/swarm-coordinator` |
| **Antigravity** | `git clone https://github.com/JwP-O7O/swarm-coordinator-oss.git ~/.agents/skills/swarm-coordinator` |

Once installed, ask your agent to coordinate a multi-module task using `swarm-coordinator` (or invoke the CLI directly from any automation script).

---

## CLI Usage

Every command outputs structured JSON by default (pass `--human` for readable tables/feeds). State is stored under `$SWARM_HOME/<swarm_id>/` (default `~/.agents/swarms/<swarm_id>/`).

```bash
BOARD="scripts/swarm_board.py"

# 1. Initialize a swarm board
python3 "$BOARD" init --swarm pkce --title "OAuth2 PKCE implementation" --workdir "$PWD"

# 2. Optional: create an isolated area channel
python3 "$BOARD" channel create --swarm pkce --channel auth --topic "PKCE verifier & tests"

# 3. Register workers with disjoint ownership and public briefs
python3 "$BOARD" add --swarm pkce --name auth-api --role worker --channels auth \
  --brief "Own src/auth/pkce.py only. Implement S256 verifier and unit tests, then tag @verifier."

python3 "$BOARD" add --swarm pkce --name verifier --role verifier --channels auth \
  --brief "Read-only verifier. Run full pytest suite against #1 changes, report defects to @auth-api or @coordinator [done]."

# 4. Post handoffs citing #seq numbers
python3 "$BOARD" post --swarm pkce --agent auth-api \
  --text "@verifier PKCE S256 implemented + 18/18 unit tests pass."

python3 "$BOARD" post --swarm pkce --agent verifier \
  --text "@coordinator [done] Independent replay & full suite pass (ref #4)."

# 5. Inspect feed, roster status, and deterministic stall detection
python3 "$BOARD" read --swarm pkce --agent coordinator --since 0 --human
python3 "$BOARD" status --swarm pkce --human
python3 "$BOARD" stall-check --swarm pkce

# 6. Clean shutdown (kill workers + post unaddressed coordinator [done] with no '@')
python3 "$BOARD" kill --swarm pkce --name auth-api
python3 "$BOARD" kill --swarm pkce --name verifier
python3 "$BOARD" post --swarm pkce --agent coordinator \
  --text "[done] OAuth2 PKCE merged and independently verified."
python3 "$BOARD" stall-check --swarm pkce
# -> {"stalled": false, "dormant": true, "reason": "coordinator_done", ...}
```

### Pool & Sharded Spawning

Spawn homogeneous worker copies (`--n`) or per-worker task slices (`--tasks`):

```bash
# Creates lint-1, lint-2, lint-3
python3 "$BOARD" add --swarm pkce --name lint --n 3 --brief "Audit assigned module."

# Creates slice-1, slice-2 with appended slice assignments
python3 "$BOARD" add --swarm pkce --name slice \
  --tasks "src/auth/" "src/tokens/" \
  --brief "Fix strict typing errors in your assigned directory only."
```

---

## Architecture

Each swarm lives in a plain directory on disk (`$SWARM_HOME/<swarm_id>/`):

```text
~/.agents/swarms/<swarm_id>/
├── swarm.json     # Swarm metadata (id, title, workdir, created_at)
├── members.json   # Roster, lifecycle states, cursors, and channel registry
├── board.jsonl    # Append-only message feed with monotonic #seq numbers
├── plan.json      # Optional goal / tasks / threads overview
└── board.lock     # Exclusive O_CREAT|O_EXCL lockfile with PID/age recovery
```

### Repository Layout

```text
swarm-coordinator-oss/
├── SKILL.md                          # Agent Skills specification & coordinator rules
├── scripts/
│   └── swarm_board.py                # Zero-dependency board CLI (Python 3.10+ stdlib)
├── references/
│   ├── worker_protocol.md            # Worker dispatch prompt template
│   ├── verifier_protocol.md          # Read-only independent verifier protocol
│   └── monitor_protocol.md           # Stall monitor backoff & dormancy rules
├── tests/
│   └── test_swarm_board.py           # Unit, channel, stall-check & concurrency tests
├── assets/
│   └── swarm-coordinator-demo.gif    # Live CLI execution recording
└── .github/workflows/ci.yml          # Automated unittest matrix (Python 3.10–3.13)
```

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

Zero external test runners or packages required.

---

## Full Autonomous Suite on Agensi.io

`swarm-coordinator` is open-source (MIT) and free forever — it handles the **Meso layer** (parallel subagent execution). If you also need persistent multi-session DAG task queues (**Macro**) and 5-phase adversarial QA with mandatory Phase 5 Victory Audits (**Micro**), the full 3-layer suite is available on Agensi.io:

| Layer | Skill | Price | What It Adds | Agensi.io |
|---|---|---|---|---|
| **Meso (Parallel Execution)** | **Swarm Coordinator** | **Free** | Lock-synced `#seq` board, disjoint file ownership, `#area` channels, read-only verifier, deterministic `stall-check` | [View on Agensi.io](https://agensi.io/skills/swarm-coordinator-shared-board-for-parallel-agents) |
| **Macro (Persistent Task Queue)** | **Dynamic DAG Workboard** | **$15** *(one-time)* | Cycle-free 7-state task FSM (`BACKLOG -> READY -> IN_PROGRESS -> REVIEW -> DONE`), POSIX `fcntl.flock` + TTL leases, crash recovery, auto-promoted dependents, `cumulative_knowledge` | [View on Agensi.io](https://agensi.io/skills/dynamic-dag-workboard-zero-amnesia-agent-task-fsm) |
| **Micro (Adversarial QA)** | **Teamwork Gated Delivery** | **$19** *(one-time)* | 5-phase gated delivery (`Capture -> Interview -> Plan -> Parallel Gates -> Victory Audit`) with independent `Reviewer`, empirical `Challenger`, binary-veto `Forensic Auditor`, and fresh Phase 5 `VICTORY_CONFIRMED` | [View on Agensi.io](https://agensi.io/skills/teamwork-gated-delivery-multi-agent-qa-auditing) |
| **All-in-One Suite (v1.1.0)** | **Autonomous Agent Stack** | **$29** *(one-time)* | **Batteries-Included All-in-One — only Python 3.10+ needed.** Bundles all 3 engines + `stack_bridge.py` atomic state sync + `/goal`, `/swarm`, `/teamwork`, `/learn`, and `/boost` workflows in one self-contained package | [View on Agensi.io](https://agensi.io/skills/autonomous-agent-stack-full-lifecycle-orchestrator) |

> **Why Autonomous Agent Stack ($29)?** Starting in **v1.1.0**, Autonomous Agent Stack is **All-in-One Batteries-Included**: it bundles the DAG Workboard, Swarm Coordinator, and Teamwork Gated Delivery engines alongside `stack_bridge.py`. You do **not** need to purchase the standalone skills separately — only Python 3.10+ is required.
>
> **Interactive 1080p Live-CLI Demos:** Watch all four real terminal executions side by side at **[orionx.nl/agent-stack](https://orionx.nl/agent-stack/?utm_source=github&utm_medium=readme&utm_campaign=launch-dec2026&utm_content=swarm-coordinator-oss)**.

---

## Related Tools (OrionX Agent Stack)

- **Free Agensi.io Listing:** [Swarm Coordinator on Agensi.io](https://agensi.io/skills/swarm-coordinator-shared-board-for-parallel-agents)
- **Other Free MIT Open-Source Skills (Pure Python 3.10+ stdlib):**
  - **[Session Handoff Context Pack](https://github.com/JwP-O7O/session-handoff-context-pack)** *(MIT / Free)* — Packs a compact, secret-safe `HANDOFF.md` snapshot of git state, diffs, TODOs, opt-in tests, and open workboard tasks, prints a ready-to-paste resume prompt, and verifies freshness.
  - **[TLA+ Model Checking Helper](https://github.com/JwP-O7O/tla-plus-model-checking-helper)** *(MIT / Free)* — Static TLA+ spec linter, TLC counterexample state-diff & lasso-loop debugger, `.cfg` generator, and distributed-systems pattern scaffolder.
- **All-in-One Suite ($29 one-time):** **[Autonomous Agent Stack](https://agensi.io/skills/autonomous-agent-stack-full-lifecycle-orchestrator)** — Batteries-included v1.1.0 bundle combining Macro DAG Workboard, Meso Swarm Coordinator, Micro Teamwork Gated Delivery, and `stack_bridge.py`.
- **Full 6-Skill Showcase & Live-CLI Demos:** [orionx.nl/agent-stack](https://orionx.nl/agent-stack/?utm_source=github&utm_medium=readme&utm_campaign=launch-dec2026&utm_content=swarm-coordinator-oss)

---

## License

MIT License — see [LICENSE](LICENSE).
