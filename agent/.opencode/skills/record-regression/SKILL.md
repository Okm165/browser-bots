---
name: record-regression
description: Turn a verified browser flow into reusable Playwright test code by recording it with the slot's recording tools (start_recording, stop_recording, trace, video), then saving the snippet to the evidence dir. Use when asked for a regression test, reproduction script, or repeatable check after a bug is confirmed.
---

# When to record
Only after the flow is already verified working (or the bug is reproduced) with
the normal tools - the recording becomes the artifact, not the exploration.

# How
1. `playwright_browser_start_recording` immediately before the first step.
2. Replay the flow once, minimally: navigate, click, type, assert-able waits.
3. `playwright_browser_stop_recording` returns Playwright code for the steps.
4. Save it with `qa.files_write` (e.g. `regression/<slug>.spec.ts`) and clean it
   up: replace brittle nth-child selectors with role/testid locators, add the
   assertion that actually failed before the fix.

# Notes
- Recording does not capture assertions - add them yourself after stop.
- `playwright_browser_start_tracing` / `stop_tracing` and `start_video` /
  `stop_video` are for evidence of a live bug, not for generated tests.
- Keep clips short; stop recording before long waits so the code stays readable.

# Output contract
Path to the saved test file, the steps it covers, and the assertion(s) added.
