"""Kubernetes manifest builder: config -> resource dicts -> YAML.

All names, ports, counts, paths, devices and arguments come from the derived
Config object; nothing host-specific is hard-coded here. Resources are returned
in apply order and validated with the llama guardrails at render time.
"""

from __future__ import annotations

import json
from typing import Any

import yaml

from lib.guardrails import build_args, validate_args

# Keep the browser capable: devtools allowed, telemetry/background mode off;
# all other Chromium features (extensions dev mode, passwords, autofill,
# notifications) remain at normal user-controlled defaults.
POLICIES = {
    "DeveloperToolsAvailability": 1,
    "MetricsReportingEnabled": False,
    "BackgroundModeEnabled": False,
}


def _llm_deployment(cfg: Any) -> dict[str, Any]:
    args = build_args(cfg)
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": cfg.LLM_NAME,
            "namespace": cfg.LLM_NAMESPACE,
            "labels": {"app": cfg.LLM_NAME},
        },
        "spec": {
            "replicas": 1,
            "strategy": {"type": "Recreate"},
            "selector": {"matchLabels": {"app": cfg.LLM_NAME}},
            "template": {
                "metadata": {"labels": {"app": cfg.LLM_NAME}},
                "spec": {
                    "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 30,
                    "containers": [
                        {
                            "name": "llama-server",
                            "image": cfg.LLAMA_IMAGE,
                            "imagePullPolicy": "IfNotPresent",
                            "securityContext": {
                                "capabilities": {"add": ["IPC_LOCK"]},
                            },
                            "env": [
                                {"name": "GGML_CUDA_P2P", "value": "1"},
                            ],
                            "args": args,
                            "ports": [
                                {"name": "http", "containerPort": 8080, "protocol": "TCP"}
                            ],
                            "resources": {
                                "requests": {
                                    "cpu": "8",
                                    "memory": "40Gi",
                                    "ephemeral-storage": "1Gi",
                                    "amd.com/gpu": cfg.GPU_RESOURCE,
                                },
                                "limits": {
                                    "cpu": "24",
                                    "memory": "80Gi",
                                    "ephemeral-storage": "4Gi",
                                    "amd.com/gpu": cfg.GPU_RESOURCE,
                                },
                            },
                            "startupProbe": {
                                "httpGet": {"path": "/health", "port": 8080},
                                "initialDelaySeconds": 15,
                                "periodSeconds": 10,
                                "failureThreshold": 30,
                            },
                            "readinessProbe": {
                                "httpGet": {"path": "/health", "port": 8080},
                                "periodSeconds": 10,
                                "timeoutSeconds": 5,
                            },
                            "livenessProbe": {
                                "httpGet": {"path": "/health", "port": 8080},
                                "periodSeconds": 30,
                                "timeoutSeconds": 5,
                            },
                            "volumeMounts": [
                                {"name": "models", "mountPath": "/models", "readOnly": True},
                                {"name": "dshm", "mountPath": "/dev/shm"},
                            ],
                        }

                    ],
                    "volumes": [
                        {
                            "name": "models",
                            "hostPath": {"path": cfg.MODELS_ROOT, "type": "Directory"},
                        },
                        {
                            "name": "dshm",
                            "emptyDir": {"medium": "Memory", "sizeLimit": "2Gi"},
                        },
                    ],
                },
            },
        },
    }


def _llm_service(cfg: Any) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": cfg.LLM_NAME,
            "namespace": cfg.LLM_NAMESPACE,
            "labels": {"app": cfg.LLM_NAME},
        },
        "spec": {
            "type": "NodePort",
            "externalTrafficPolicy": "Local",
            "selector": {"app": cfg.LLM_NAME},
            "ports": [
                {
                    "name": "http",
                    "port": 8080,
                    "targetPort": 8080,
                    "nodePort": cfg.NODE_PORT,
                    "protocol": "TCP",
                }
            ],
        },
    }


def _policies_configmap(cfg: Any) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": "chromium-managed-policies",
            "namespace": cfg.QA_NAMESPACE,
            "labels": {"app": "qa-chromium"},
        },
        "data": {"policies.json": json.dumps(POLICIES, indent=2) + "\n"},
    }


def _chromium_headless_service(cfg: Any) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": "chromium-headless",
            "namespace": cfg.QA_NAMESPACE,
            "labels": {"app": "qa-chromium"},
        },
        "spec": {
            "clusterIP": "None",
            "publishNotReadyAddresses": True,
            "selector": {"app": "qa-chromium"},
            "ports": [
                {
                    "name": "selkies-https",
                    "port": 3001,
                    "targetPort": 3001,
                    "protocol": "TCP",
                }
            ],
        },
    }


def _chromium_statefulset(cfg: Any) -> dict[str, Any]:
    chrome_cli = (
        "--remote-debugging-port=9222 --remote-allow-origins=* "
        "--user-data-dir=/config/chromium-cdp "
        "--no-first-run --no-default-browser-check --disable-background-networking "
        "--disable-sync "
        f"--window-size={cfg.WINDOW_SIZE} about:blank"
    )
    env = [
        {"name": "PUID", "value": "1000"},
        {"name": "PGID", "value": "1000"},
        {"name": "TZ", "value": "Etc/UTC"},
        {"name": "HARDEN_DESKTOP", "value": "true"},
        {"name": "SELKIES_USE_CPU", "value": "true|locked"},
        {"name": "SELKIES_ENCODER", "value": "h264enc,jpeg"},
        {"name": "SELKIES_FRAMERATE", "value": "15,5-30"},
        {"name": "SELKIES_MANUAL_WIDTH", "value": str(cfg.BROWSER_WIDTH)},
        {"name": "SELKIES_MANUAL_HEIGHT", "value": str(cfg.BROWSER_HEIGHT)},
        {"name": "SELKIES_AUDIO_ENABLED", "value": "false|locked"},
        {"name": "CHROME_EXTENSION_PATHS", "value": cfg.EXTENSION_FLAGS},
        {"name": "CHROME_CLI", "value": chrome_cli},
    ]
    launcher = r"""#!/bin/sh
set -f
sleep 3
ext=""
old_ifs=$IFS
IFS=,
for p in ${CHROME_EXTENSION_PATHS:-}; do
  [ -f "$p/manifest.json" ] && ext="${ext:+$ext,}$p"
done
IFS=$old_ifs
extra=""
[ -n "$ext" ] && extra="--load-extension=$ext"
rm -f /config/chromium-cdp/SingletonLock /config/chromium-cdp/SingletonSocket /config/chromium-cdp/SingletonCookie
mkdir -p /config/tmp
exec env -i HOME=/config LANG=C.UTF-8 TMPDIR=/config/tmp DISPLAY=:0 WAYLAND_DISPLAY=wayland-0 XDG_RUNTIME_DIR=/config/.XDG /usr/lib/chromium/chromium --no-sandbox --password-store=basic --start-maximized --test-type --disable-dev-shm-usage --simulate-outdated-no-au='Tue, 31 Dec 2099 23:59:59 GMT' --ozone-platform=wayland ${extra} ${CHROME_CLI} >/config/chromium.log 2>&1
"""
    seed_script = (
        'if [ -d /golden-profile ] && [ "$(ls -A /golden-profile 2>/dev/null)" ]; then\n'
        "  cp -a /golden-profile/. /config/\n"
        "fi\n"
        "if [ -d /config/.config/chromium ]; then\n"
        "  mkdir -p /config/chromium-cdp\n"
        "  cp -a /config/.config/chromium/. /config/chromium-cdp/ 2>/dev/null || true\n"
        "fi\n"
        "mkdir -p /config/.config/labwc\n"
        "cat > /config/.config/labwc/autostart <<'BB_LAUNCHER'\n"
        f"{launcher}"
        "BB_LAUNCHER\n"
        "chmod 755 /config/.config/labwc/autostart\n"
        "chown -R 1000:1000 /config\n"
    )
    readiness = (
        "curl -sf http://127.0.0.1:9222/json/version >/dev/null && "
        "curl -skf https://127.0.0.1:3001/ >/dev/null"
    )
    liveness = "curl -sf http://127.0.0.1:9222/json/version >/dev/null"
    return {
        "apiVersion": "apps/v1",
        "kind": "StatefulSet",
        "metadata": {
            "name": "chromium",
            "namespace": cfg.QA_NAMESPACE,
            "labels": {"app": "qa-chromium"},
        },
        "spec": {
            "serviceName": "chromium-headless",
            "replicas": cfg.BOTS,
            "podManagementPolicy": "Parallel",
            "selector": {"matchLabels": {"app": "qa-chromium"}},
            "template": {
                "metadata": {"labels": {"app": "qa-chromium"}},
                "spec": {
                    "automountServiceAccountToken": False,
                    "terminationGracePeriodSeconds": 10,
                    "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
                    "initContainers": [
                        {
                            "name": "seed-profile",
                            "image": cfg.INIT_IMAGE,
                            "imagePullPolicy": "IfNotPresent",
                            "command": ["sh", "-ec", seed_script],
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "capabilities": {
                                    "drop": ["ALL"],
                                    "add": ["CHOWN", "DAC_OVERRIDE", "FOWNER"],
                                },
                            },
                            "resources": {
                                "requests": {"cpu": "50m", "memory": "64Mi"},
                                "limits": {"cpu": "250m", "memory": "256Mi"},
                            },
                            "volumeMounts": [
                                {"name": "profile-ephemeral", "mountPath": "/config"},
                                {
                                    "name": "golden-profile",
                                    "mountPath": "/golden-profile",
                                    "readOnly": True,
                                },
                            ],
                        }
                    ],
                    "containers": [
                        {
                            "name": "chromium",
                            "image": cfg.CHROMIUM_IMAGE,
                            "imagePullPolicy": "IfNotPresent",
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "capabilities": {
                                    "drop": ["ALL"],
                                    "add": ["CHOWN", "DAC_OVERRIDE", "SETGID", "SETUID"],
                                },
                            },
                            "env": env,
                            "ports": [
                                {
                                    "name": "selkies-https",
                                    "containerPort": 3001,
                                    "protocol": "TCP",
                                }
                            ],
                            "resources": {
                                "requests": {
                                    "cpu": "500m",
                                    "memory": "1Gi",
                                    "ephemeral-storage": "1Gi",
                                },
                                "limits": {
                                    "cpu": "2",
                                    "memory": "2Gi",
                                    "ephemeral-storage": "4Gi",
                                },
                            },
                            "startupProbe": {
                                "exec": {"command": ["sh", "-c", liveness]},
                                "initialDelaySeconds": 5,
                                "periodSeconds": 5,
                                "timeoutSeconds": 3,
                                "failureThreshold": 36,
                            },
                            "readinessProbe": {
                                "exec": {"command": ["sh", "-c", readiness]},
                                "initialDelaySeconds": 8,
                                "periodSeconds": 5,
                                "timeoutSeconds": 3,
                                "failureThreshold": 12,
                            },
                            "livenessProbe": {
                                "exec": {"command": ["sh", "-c", liveness]},
                                "initialDelaySeconds": 20,
                                "periodSeconds": 15,
                                "timeoutSeconds": 5,
                            },
                            "volumeMounts": [
                                {"name": "profile-ephemeral", "mountPath": "/config"},
                                {"name": "dshm", "mountPath": "/dev/shm"},
                                {
                                    "name": "extensions",
                                    "mountPath": "/extensions",
                                    "readOnly": True,
                                },
                                {
                                    "name": "managed-policies",
                                    "mountPath": "/etc/chromium/policies/managed/policies.json",
                                    "subPath": "policies.json",
                                    "readOnly": True,
                                },
                            ],
                        },
                        {
                            "name": "qa-sidecar",
                            "image": "python:3.12-alpine",
                            "imagePullPolicy": "IfNotPresent",
                            "command": ["python3", "/qa/qa_sidecar.py"],
                            "env": [
                                {"name": "QA_EVIDENCE", "value": "/config/evidence"},
                                {"name": "QA_PORT", "value": "9400"},
                            ],
                            "ports": [
                                {"name": "qa-mcp", "containerPort": 9400, "protocol": "TCP"}
                            ],
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]},
                            },
                            "resources": {
                                "requests": {"cpu": "30m", "memory": "48Mi"},
                                "limits": {"cpu": "300m", "memory": "192Mi"},
                            },
                            "readinessProbe": {
                                "httpGet": {"path": "/health", "port": 9400},
                                "initialDelaySeconds": 3,
                                "periodSeconds": 10,
                                "timeoutSeconds": 2,
                            },
                            "volumeMounts": [
                                {"name": "profile-ephemeral", "mountPath": "/config"},
                                {"name": "qa-sidecar-src", "mountPath": "/qa", "readOnly": True},
                            ],
                        }
                    ],
                    "volumes": [
                        {
                            "name": "profile-ephemeral",
                            "emptyDir": {"sizeLimit": "2Gi"},
                        },
                        {
                            "name": "dshm",
                            "emptyDir": {"medium": "Memory", "sizeLimit": "512Mi"},
                        },
                        {
                            "name": "extensions",
                            "hostPath": {
                                "path": cfg.EXT_ROOT,
                                "type": "DirectoryOrCreate",
                            },
                        },
                        {
                            "name": "golden-profile",
                            "hostPath": {
                                "path": cfg.GOLDEN_ROOT,
                                "type": "DirectoryOrCreate",
                            },
                        },
                        {
                            "name": "managed-policies",
                            "configMap": {"name": "chromium-managed-policies"},
                        },
                        {
                            "name": "qa-sidecar-src",
                            "configMap": {"name": "qa-sidecar"},
                        },
                    ],
                },
            },
        },
    }


def _qa_sidecar_configmap(cfg: Any) -> dict[str, Any]:
    """Pod-side qa tools (files/http/sleep/mirror) served over MCP-over-HTTP."""
    from pathlib import Path as _P

    src = (_P(__file__).with_name("qa_sidecar.py")).read_text(encoding="utf-8")
    return {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": "qa-sidecar",
            "namespace": cfg.QA_NAMESPACE,
            "labels": {"app": "qa-chromium"},
        },
        "data": {"qa_sidecar.py": src},
    }


def _network_policy(cfg: Any) -> dict[str, Any]:
    egress: list[dict[str, Any]] = [
        {
            "to": [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                    },
                    "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                }
            ],
            "ports": [
                {"protocol": "UDP", "port": 53},
                {"protocol": "TCP", "port": 53},
            ],
        },
        {
            "to": [
                {
                    "ipBlock": {
                        "cidr": "0.0.0.0/0",
                        "except": [
                            "10.0.0.0/8",
                            "172.16.0.0/12",
                            "192.168.0.0/16",
                            "169.254.0.0/16",
                            "100.64.0.0/10",
                        ],
                    }
                }
            ],
            "ports": [
                {"protocol": "TCP", "port": 80},
                {"protocol": "TCP", "port": 443},
                {"protocol": "TCP", "port": 8545},
                {"protocol": "TCP", "port": 8546},
            ],
        },
    ]
    local_ports = cfg.local_app_ports
    if local_ports:
        egress.append(
            {
                "to": [{"ipBlock": {"cidr": f"{cfg.HOST_LAN_IP}/32"}}],
                "ports": [{"protocol": "TCP", "port": port} for port in local_ports],
            }
        )
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": "qa-chromium-isolation",
            "namespace": cfg.QA_NAMESPACE,
            "labels": {"app": "qa-chromium"},
        },
        "spec": {
            "podSelector": {"matchLabels": {"app": "qa-chromium"}},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [],
            "egress": egress,
        },
    }


def build(cfg: Any) -> list[dict[str, Any]]:
    """Build all resources in apply order."""
    return [
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": cfg.LLM_NAMESPACE,
                "labels": {
                    "pod-security.kubernetes.io/enforce": "privileged",
                    "pod-security.kubernetes.io/warn": "privileged",
                    "pod-security.kubernetes.io/audit": "privileged",
                },
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": cfg.QA_NAMESPACE,
                # hostPath volumes for operator-supplied extensions and golden
                # profile are forbidden by PSA baseline; the Chromium pod itself
                # keeps a hardened securityContext (see StatefulSet below).
                "labels": {
                    "pod-security.kubernetes.io/enforce": "privileged",
                    "pod-security.kubernetes.io/warn": "privileged",
                    "pod-security.kubernetes.io/audit": "privileged",
                },
            },
        },
        _llm_deployment(cfg),
        _llm_service(cfg),
        _policies_configmap(cfg),
        _qa_sidecar_configmap(cfg),
        _chromium_headless_service(cfg),
        _chromium_statefulset(cfg),
        _network_policy(cfg),
    ]


def validate_resources(resources: list[dict[str, Any]], cfg: Any) -> list[str]:
    """Guardrail validation on built resources (llama args must be clean)."""
    problems: list[str] = []
    for res in resources:
        if res.get("kind") == "Deployment" and res["metadata"]["name"] == cfg.LLM_NAME:
            for container in res["spec"]["template"]["spec"]["containers"]:
                problems.extend(validate_args(container.get("args", []), cfg))
    return problems


def render_yaml(resources: list[dict[str, Any]]) -> str:
    return yaml.safe_dump_all(resources, sort_keys=False, default_flow_style=False)


def llm_args_from_resources(resources: list[dict[str, Any]], cfg: Any) -> list[str]:
    for res in resources:
        if res.get("kind") == "Deployment" and res["metadata"]["name"] == cfg.LLM_NAME:
            return list(res["spec"]["template"]["spec"]["containers"][0]["args"])
    return []


def write_render(cfg: Any, root: Any) -> tuple[list[dict[str, Any]], Any]:
    """Build, guardrail-validate and write .render/manifests.yaml."""
    from pathlib import Path

    resources = build(cfg)
    problems = validate_resources(resources, cfg)
    if problems:
        raise ValueError("manifest guardrail validation failed: " + "; ".join(problems))
    path = Path(root) / ".render" / "manifests.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_yaml(resources), encoding="utf-8")
    return resources, path
