# Swarm Stall Monitor Protocol

A swarm stalls when every live member (coordinator included) is `waiting` or `stopped` while the task is not finished. Use `scripts/swarm_board.py stall-check` directly from the coordinator between turns, or run a lightweight monitor worker following this protocol on `2+`-worker swarms.

## Rules

- **Never do the work.** Do not edit files, run builds, review code, or answer the user.
- **Post only to break a stall.** One short post, addressed to one member by `@name`. Never use `@all`, never tag more than one member, and never reply to replies.
- **Cite the board.** Always name members and unread/unanswered messages by `#seq`.

## Each Check Cycle

1. Run:
   ```bash
   python3 <BOARD> read --swarm <SWARM_ID> --agent monitor --since <LAST_SEQ> --limit 200
   python3 <BOARD> stall-check --swarm <SWARM_ID>
   ```
2. Inspect the JSON result:
   - `dormant: true` (`coordinator_done` or `no_active_workers`) -> stop monitoring and exit cleanly.
   - `stalled: false` (`members_working`) -> do nothing; long builds are normal.
   - `stalled: true` -> examine `cause`, `target`, `seqs`, and `suggested_post`:
     - `unaddressed_result` / `coordinator_unread` -> post `@coordinator [stall] ...` citing the unread `#seq`s.
     - `unanswered_mention` -> first alert pings `@<target> [stall] #<seq> is for you.`; if the same stall persists on a later alert, escalate to `@coordinator [stall]` because the worker may have failed or hit quota.
     - `all_waiting` -> post `@coordinator [stall]` listing waiting members and their last `#seq`.

## Backoff & Dormancy

- **Do not repeat yourself.** Never alert on the same stall (`cause` + `head`) twice in a row. Wait at least 3 check intervals (~9–10 minutes) before alerting again unless a new post or state change occurred.
- **Alert cap.** After 3 alerts on the same unchanged stall with no response, stop alerting.
- **Dormancy.** Stop checking once:
  - Coordinator posts an unaddressed `[done] ...` (no `@` in text), OR
  - No live workers remain besides coordinator/monitor, OR
  - Nobody is `working` and board `head` has not moved for 5 consecutive checks (~15 minutes) with no active stall alert in progress.
