# Browser Bots QA harness - one entrypoint for clean, build, test, deploy, roll.
set shell := ["bash", "-eu", "-o", "pipefail", "-c"]

python := "python3"
bb := "./bin/bb.py"

# List available recipes.
default:
    @just --list

# Remove runtime state, rendered manifests, and Python caches.
clean:
    rm -rf .state .render
    find . -name "__pycache__" -not -path "./.git/*" -type d -prune -exec rm -rf {} +
    find . -name "*.pyc" -not -path "./.git/*" -delete
    echo "cleaned: .state .render __pycache__"

# Generate per-slot OpenCode projects under .state/slots.
slots:
    {{bb}} slots

# Lint prompts/capabilities and skill hygiene.
lint:
    {{python}} tools/check_capabilities.py

# Render Kubernetes manifests to .render/manifests.yaml.
render:
    {{bb}} render

# Regenerate slots, lint, and render manifests.
build: slots lint render

# Run the offline static test suite.
test: lint
    {{bb}} test static

# Install Python dependencies.
deps:
    {{python}} -m pip install -r requirements.txt

# Run host/environment preflight checks.
preflight:
    {{bb}} preflight

# Build and apply manifests, waiting for rollouts.
deploy: build
    {{bb}} deploy

# Build, preflight, deploy, start fleet, and check sidecar health.
up: build preflight
    {{bb}} deploy
    {{bb}} fleet up
    @just _health

# From-scratch setup: dependencies, host config, deploy, fleet, and checks.
setup: deps
    {{bb}} up
    {{bb}} slots
    {{python}} tools/check_capabilities.py
    {{bb}} test static
    @just _health

# Full rollout: clean, rebuild, deploy, recreate all pods, verify health.
roll: clean build deploy
    -{{bb}} fleet down
    {{bb}} fleet up
    {{bb}} fleet reset all
    {{bb}} fleet up
    {{bb}} slots
    @just _health

# Wait for qa sidecars and print fleet status.
_health:
    @for p in 9400 9401 9402 9403; do \
      ok=""; \
      for i in 1 2 3 4 5 6 7 8 9 10; do \
        if curl -sf "http://127.0.0.1:$p/health" >/dev/null; then ok=yes; break; fi; \
        sleep 2; \
      done; \
      if [ -n "$ok" ]; then echo "qa sidecar $p: ok"; else echo "qa sidecar $p: NOT reachable"; fi; \
    done
    {{bb}} fleet status

# Show port-forward fleet health.
status:
    {{bb}} fleet status

# llama.cpp/Qwen inference stack: up | down | restart | status (down frees GPUs).
llm action:
    #!/usr/bin/env bash
    set -euo pipefail
    ns=$({{bb}} config --json 2>/dev/null | {{python}} -c 'import json,sys; print(json.load(sys.stdin)["values"]["LLM_NAMESPACE"])')
    name=$({{bb}} config --json 2>/dev/null | {{python}} -c 'import json,sys; print(json.load(sys.stdin)["values"]["LLM_NAME"])')
    case "{{action}}" in
      up)
        if ! kubectl -n "$ns" get deployment "$name" >/dev/null 2>&1; then
          {{bb}} render >/dev/null
          kubectl apply -f .render/manifests.yaml >/dev/null
        fi
        kubectl -n "$ns" scale deployment/"$name" --replicas=1
        kubectl -n "$ns" rollout status deployment/"$name" --timeout=300s
        ;;
      down)
        kubectl -n "$ns" scale deployment/"$name" --replicas=0
        kubectl -n "$ns" wait --for=delete pod -l app="$name" --timeout=120s 2>/dev/null || true
        echo "llm down: $ns/deployment/$name scaled to 0 (GPUs free)"
        ;;
      restart)
        kubectl -n "$ns" rollout restart deployment/"$name"
        kubectl -n "$ns" rollout status deployment/"$name" --timeout=300s
        ;;
      status)
        kubectl -n "$ns" get deployment/"$name" -o wide
        kubectl -n "$ns" get pods -l app="$name" -o wide
        ;;
      *) echo "usage: just llm up|down|restart|status" >&2; exit 2 ;;
    esac

# Chromium pods + port-forward fleet: up | down | restart | status.
browsers action:
    #!/usr/bin/env bash
    set -euo pipefail
    ns=$({{bb}} config --json 2>/dev/null | {{python}} -c 'import json,sys; print(json.load(sys.stdin)["values"]["QA_NAMESPACE"])')
    bots=$({{bb}} config --json 2>/dev/null | {{python}} -c 'import json,sys; print(json.load(sys.stdin)["values"]["BOTS"])')
    case "{{action}}" in
      up)
        if ! kubectl -n "$ns" get statefulset chromium >/dev/null 2>&1; then
          {{bb}} render >/dev/null
          kubectl apply -f .render/manifests.yaml >/dev/null
        fi
        kubectl -n "$ns" scale statefulset/chromium --replicas="$bots"
        kubectl -n "$ns" rollout status statefulset/chromium --timeout=300s
        {{bb}} fleet up
        ;;
      down)
        {{bb}} fleet down || true
        kubectl -n "$ns" scale statefulset/chromium --replicas=0
        kubectl -n "$ns" wait --for=delete pod -l app=qa-chromium --timeout=120s 2>/dev/null || true
        echo "browsers down: $ns/statefulset/chromium scaled to 0"
        ;;
      restart)
        {{bb}} fleet reset all
        ;;
      status)
        kubectl -n "$ns" get statefulset/chromium -o wide
        kubectl -n "$ns" get pods -l app=qa-chromium -o wide
        {{bb}} fleet status
        ;;
      *) echo "usage: just browsers up|down|restart|status" >&2; exit 2 ;;
    esac

# Port-forward supervisors only: up | down | status.
fleet action:
    #!/usr/bin/env bash
    set -euo pipefail
    case "{{action}}" in
      up) {{bb}} fleet up ;;
      down) {{bb}} fleet down ;;
      status) {{bb}} fleet status ;;
      *) echo "usage: just fleet up|down|status" >&2; exit 2 ;;
    esac

# Whole stack (llm + browsers): up | down | status.
stack action:
    #!/usr/bin/env bash
    set -euo pipefail
    case "{{action}}" in
      up)
        just llm up
        just browsers up
        ;;
      down)
        just browsers down
        just llm down
        ;;
      status)
        just llm status
        just browsers status
        ;;
      *) echo "usage: just stack up|down|status" >&2; exit 2 ;;
    esac

# Shorthand for `just llm up`.
llm-up:
    @just llm up

# Shorthand for `just llm down`.
llm-down:
    @just llm down

# Shorthand for `just browsers up`.
browsers-up:
    @just browsers up

# Shorthand for `just browsers down`.
browsers-down:
    @just browsers down

# Shorthand for `just fleet up`.
fleet-up:
    @just fleet up

# Shorthand for `just fleet down`.
fleet-down:
    @just fleet down

# Shorthand for `just stack up`.
stack-up:
    @just stack up

# Shorthand for `just stack down`.
stack-down:
    @just stack down

# Supervise a long-horizon mission on one slot.
mission slot="0" hours="8" turns="200":
    {{python}} tools/mission.py --slot {{slot}} --hours {{hours}} --max-turns {{turns}}

# Delete and recreate one Chromium pod, waiting for CDP reconnect.
reset slot:
    {{bb}} fleet reset {{slot}}
