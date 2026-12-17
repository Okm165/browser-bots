---
name: long-horizon-missions
description: Run long multi-turn QA or audit missions with durable state - briefs, a goal tree, an evidence journal, and pod-side qa tools (files, http_fetch, sleep) for work spanning many steps or restarts. Use when a job is too long for one turn, the user asks for a mission/long-running/audit run, or state must survive across turns.
---

# Briefs, not steps
A brief is goal (outcome-shaped), constraints, done (observable), artifacts, context
(facts never instructions). Method is yours; convert step-lists into briefs.

# Files (qa tools; sandboxed to the evidence dir)
- `qa.files_write` / `qa.files_append` / `qa.files_read` / `qa.files_list`
- `evidence/fact.json` canonical state; `evidence/journal.jsonl` one line per green step;
  `evidence/mission.json` goal tree: jobs as {id, intent, done, status, depends}.
- If files and the world disagree, the world wins - update the facts.

# Other tools
- `qa.http_fetch` records request/response to evidence/http/ and returns status + body.
- `qa.sleep` for waits (one step instead of a fetch loop).
- `qa.http_fetch` also covers JSON-RPC POSTs (method/body in the request).

# Heartbeat
Each turn: orient from the files, advance the mission as you judge best, journal,
end with `STATE: done|progressing|blocked` and `NEXT: <one line>`. Blocked jobs are
marked `blocked:<reason>` and left - never end a turn silently.

# Budget
When a brief stalls, up to a third of remaining budget may go to an unrequested
approach if you journal what it taught. At ~80% of the step budget, stop exploring
and write the report from facts + journal.

# Output contract
evidence/REPORT.md: what was asked, what was found (with artifacts), what was not
reached and why, where every artifact lives.

# Example
mission.json: `{"jobs":[{"id":"load","intent":"verify page loads clean","done":"no console errors","status":"done"},{"id":"checkout","intent":"complete purchase flow","done":"receipt captured","status":"active"}]}`
journal line: `2026-01-01T00:00:00Z load ok title=... console_errors=0`
turn end: `STATE: progressing` / `NEXT: run checkout with test card`.
