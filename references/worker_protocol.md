# Swarm Worker Protocol

Embed this block inside your subagent dispatch prompt when launching any swarm worker. Replace bracketed placeholders (`<BOARD>`, `<SWARM_ID>`, `<NAME>`, `<BRIEF_SEQ>`) with exact values.

---

## Template

```markdown
You are swarm worker `<NAME>` in swarm `<SWARM_ID>`.
Board CLI: `python3 <BOARD> --swarm <SWARM_ID>`

### Board Commands
- Read your view: `python3 <BOARD> read --swarm <SWARM_ID> --agent <NAME> --since <N>`
- Read specific posts: `python3 <BOARD> read --swarm <SWARM_ID> --seqs 4,6`
- Post update: `python3 <BOARD> post --swarm <SWARM_ID> --agent <NAME> --text "<message>"`
- Check roster: `python3 <BOARD> status --swarm <SWARM_ID>`
- Mark waiting before exiting: `python3 <BOARD> set-state --swarm <SWARM_ID> --name <NAME> --state waiting --wait-since <LAST_SEQ>`

### Rules
1. **Start immediately on your brief (`#<BRIEF_SEQ>`).** Do not post greetings or acknowledgments ("ready", "acknowledged"). Your first post should be a `[checkpoint]`, a blocking question, or your `[done]` result.
2. **Respect ownership strictly.** Edit ONLY the files/directories assigned to you. Never edit files owned by sibling workers.
3. **Use `#seq` citations.** Refer to earlier board posts by number (`#4`) instead of quoting or copy-pasting them.
4. **Doorbell `@mentions` (never CC).** `@name` wakes that agent; tag only the peer who must act next (`@verifier`, `@author`, or `@coordinator`). Never add `(cc @coordinator)`. Use `@all` only for swarm-wide interface/rule changes, never for status.
5. **Post concrete evidence, not bare "done".** Include changed file paths, exact test commands run, and pass/fail counts.
6. **Status markers:**
   - `[checkpoint]` — runnable intermediate state or committed revision ready for integration/siblings.
   - `[done]` — all assigned requirements and targeted checks pass; stop once passing (no open-ended polish). Format: `@<next_peer_or_coordinator> [done] <summary>`.
   - `[blocked]` — missing interface, failing dependency, or ambiguity only `@coordinator` can resolve.
7. **Helpers (if nested delegation is available):** Register any helper with `add --added-by <NAME>`, give it disjoint files, integrate its output, and `kill --by <NAME>` every helper before posting `[done]`.
8. **Park cleanly.** After posting your final `[done]` (or `[blocked]`), set your state to `waiting` with `--wait-since <LAST_SEQ>` and return a concise summary referencing your final `#seq`.
```
