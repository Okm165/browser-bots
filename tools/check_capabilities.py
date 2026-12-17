#!/usr/bin/env python3
"""Prompt linter: prose must match capabilities. Exit 1 on drift.
Usage: python3 tools/check_capabilities.py"""
import re, sys
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]
CAPS = yaml.safe_load((ROOT / "agent/.opencode/capabilities.yaml").read_text())
CMD_RE = re.compile(r"\./bin/bb\.py\s+([a-z][\w-]*)")
TOOL_RE = re.compile(r"\b((?:playwright|chrome-devtools|qa)_[A-Za-z0-9_*]+)\b")
OPERATOR_ONLY = set(CAPS.get("cli_operator_only", []))
DENIED = set(CAPS.get("denied_tools", []))
FAMILIES = {t.split("_")[0] for t in CAPS.get("allowed_tools", []) if t.endswith("_*")}

problems = []
for f in sorted((ROOT / "agent").rglob("*.md")):
    text = f.read_text(encoding="utf-8")
    rel = f.relative_to(ROOT)
    for m in CMD_RE.finditer(text):
        sub = m.group(1)
        ls = text.rfind(chr(10), 0, m.start()) + 1
        line = text[ls: text.find(chr(10), m.end())]
        if sub in OPERATOR_ONLY:
            if "operator" not in line.lower():
                problems.append(str(rel) + ": mark './bin/bb.py " + sub + "' as (operator only)")
        else:
            problems.append(str(rel) + ": './bin/bb.py " + sub + "' needs shell (denied)")
    for m in TOOL_RE.finditer(text):
        fam = m.group(1).split("_")[0]
        denied_hit = m.group(1) in DENIED or (fam + "_*") in DENIED
        allowed_hit = fam in FAMILIES or m.group(1) in CAPS.get("allowed_tools", [])
        if denied_hit and not allowed_hit:
            problems.append(str(rel) + ": tool '" + m.group(1) + "' is denied but referenced")

# skill hygiene (Agent Skills spec + authoring checklist)
SKILL_DIRS = sorted((ROOT / "agent/.opencode/skills").glob("*/SKILL.md"))
if not SKILL_DIRS:
    problems.append("no skills found under agent/.opencode/skills")
for sf in SKILL_DIRS:
    raw = sf.read_text(encoding="utf-8")
    fm = {}
    if raw.startswith("---"):
        head, _, body = raw[3:].partition("\n---")
        for line in head.splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                fm[k.strip()] = v.strip()
    else:
        body = raw
    name = fm.get("name", "")
    desc = fm.get("description", "")
    rel = sf.relative_to(ROOT)
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) or name != sf.parent.name:
        problems.append(str(rel) + ": name must match directory and be lowercase kebab-case")
    if not desc or len(desc) > 1024:
        problems.append(str(rel) + ": description missing or >1024 chars")
    if "Use when" not in desc:
        problems.append(str(rel) + ": description lacks a 'Use when ...' trigger")
    if len(body.splitlines()) >= 500:
        problems.append(str(rel) + ": body over 500 lines (split it)")

if problems:
    print("capability drift:")
    for p in problems:
        print("  -", p)
    sys.exit(1)
print("capabilities lint: clean")
