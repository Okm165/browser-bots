---
name: performance-triage
description: Diagnose slow page loads, janky interactions, layout shift, heavy network waterfalls, or memory growth in the open browser page using the read-only perf-debugger subagent and Chrome DevTools metrics (Core Web Vitals, traces, heap snapshots). Use when asked about performance, a slow action, or a suspected leak.
---

# Delegate (read-only specialist)
Send `perf-debugger` a compact brief and let it run on the same browser:
```
URL: <page>
Scenario: <steps already performed or to reproduce>
Measure: <LCP/CLS/INP | long tasks | failed RPC/WS | heap growth | trace>
Time window: <after load | during action X>
```
It cannot click, type, or touch wallets - perform any UI steps yourself first (or ask it to measure an already-open state).

# What comes back
Metrics table, findings with evidence paths, root cause, recommendations.
Verify each root cause against a measurement; do not pass through speculation as fact.

# Output contract
Requested metrics with values/baselines, findings ranked by impact, root cause, concrete fixes, trace artifact paths (or "none").

# Example brief
`URL: http://localhost:5173/  Scenario: logged in, clicked "Load report", waited 10 s
Measure: LCP + long tasks during the click  Time window: 0-10 s after click`
Result: `LCP 4.2 s, 3 long tasks (1.8 s max), render blocked by JSON parse of /api/report`
- root cause tied to a measurement, not a guess.
