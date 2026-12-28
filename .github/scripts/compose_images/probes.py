"""Orchestrate hardened runtime and base probes for built service images."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from containers import ContainerTracker
from inputs import SERVICES, require
from inventory import Resource
from probe_contracts import (
    build_probe_specs,
    parse_probe_output,
    validate_service_pair,
)
from probe_scripts import BASE_FIND_SH, BASE_SCRIPT, VENV_SCRIPT

PROBE_TIMEOUT_SECONDS = 60.0
PROBE_COMMANDS: dict[str, tuple[str, list[str]]] = {
    "venv": ("/opt/venv/bin/python", ["-I", "-B", "-c", VENV_SCRIPT]),
    "base": ("/bin/sh", ["-eu", "-c", BASE_FIND_SH, "base-probe", BASE_SCRIPT]),
}


def verify_runtime_probes(
    tracker: ContainerTracker,
    context: Path,
    built: dict[str, Resource],
    expected_dists: dict[str, dict[str, str]],
) -> dict[str, dict[str, dict[str, Any]]]:
    specs = build_probe_specs(context, expected_dists)
    container_specs = tracker.register_probes(built, PROBE_COMMANDS)
    results: dict[str, dict[str, dict[str, Any]]] = {}
    seen_nonces: set[str] = set()
    for service in SERVICES:
        service_results: dict[str, dict[str, Any]] = {}
        for probe in ("venv", "base"):
            payload = specs[service][probe]
            stdin_data = json.dumps(
                payload, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
            raw = tracker.run_probe(
                container_specs[service, probe],
                stdin_data=stdin_data,
                timeout=PROBE_TIMEOUT_SECONDS,
            )
            parsed = parse_probe_output(raw, payload)
            nonce = parsed["nonce"]
            require(
                isinstance(nonce, str) and nonce not in seen_nonces,
                "duplicate probe nonce",
            )
            seen_nonces.add(nonce)
            service_results[probe] = parsed
        validate_service_pair(service, service_results["venv"], service_results["base"])
        results[service] = service_results
    require(
        set(results) == set(SERVICES) and len(seen_nonces) == len(SERVICES) * 2,
        "incomplete runtime probe results",
    )
    return results
