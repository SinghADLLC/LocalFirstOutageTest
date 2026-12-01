#!/usr/bin/env python3
"""Run repeatable outage checks against local devices and services."""

import argparse
from http import client
import json
import math
import os
from pathlib import Path
import ssl
import sys
import time
from urllib import error, request

from recipe import load_recipe


class ProbeError(Exception):
    """A probe couldn't provide an observation."""


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LocalReader:
    def __init__(self, targets, ca_file=None):
        self.targets = targets
        self.opener = request.build_opener(
            request.ProxyHandler({}), NoRedirect(),
            request.HTTPSHandler(context=ssl.create_default_context(cafile=ca_file)),
        )

    def read(self, probe, timeout):
        target = self.targets[probe["target"]]
        entity = probe.get("entity")
        path = f"/api/states/{entity}" if entity else probe["path"]
        field = probe.get("field", ["state"] if entity else [])
        headers = {"Accept": "application/json", "Cache-Control": "no-cache"}
        if "token_env" in target:
            token = os.environ.get(target["token_env"])
            if not token:
                raise ProbeError("missing_token")
            headers["Authorization"] = f"Bearer {token}"
        url = target["url"].rstrip("/") + path
        try:
            with self.opener.open(request.Request(url, headers=headers), timeout=timeout) as response:
                body = response.read(1_048_577)
        except error.HTTPError as exc:
            exc.close()
            raise ProbeError(f"http_{exc.code}") from None
        except (OSError, client.HTTPException, ValueError):
            raise ProbeError("connection_error") from None
        if len(body) > 1_048_576:
            raise ProbeError("response_too_large")
        try:
            value = json.loads(body)
            for key in field:
                value = value[key]
        except (ValueError, KeyError, TypeError, RecursionError):
            raise ProbeError("invalid_json_or_field") from None
        if type(value) not in (bool, float, int, str) or (type(value) is float and not math.isfinite(value)):
            raise ProbeError("expected_scalar")
        return value


def as_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def matches(value, probe):
    expected = probe["expected"]
    op = probe.get("op", "eq")
    if op == "eq":
        if isinstance(value, bool) or isinstance(expected, bool):
            return type(value) is type(expected) and value == expected
        return value == expected
    number = as_number(value)
    if number is None:
        return False
    return number >= expected if op == "gte" else number <= expected


def baseline_verified(value, probe):
    if "entity" in probe and value in ("unknown", "unavailable"):
        return False
    if probe.get("op", "eq") != "eq" and as_number(value) is None:
        return False
    return not matches(value, probe)


def observe(reader, probe, predicate):
    started = time.monotonic()
    end = started + probe.get("timeout", 10)
    status, reason = "inconclusive", "no_observation"
    while (remaining := end - time.monotonic()) > 0:
        try:
            value = reader.read(probe, min(remaining, 2))
        except ProbeError as exc:
            status, reason = "inconclusive", str(exc)
            if reason in ("missing_token", "http_401", "http_403"):
                break
        else:
            if predicate(value):
                return {"status": "pass", "wait_ms": round(1000 * (time.monotonic() - started))}
            status, reason = "fail", "condition_not_observed"
        time.sleep(max(0, min(0.2, end - time.monotonic())))
    return {"status": status, "reason": reason}


def overall(results):
    statuses = {result["status"] for result in results}
    if "fail" in statuses:
        return "fail"
    if statuses == {"pass"}:
        return "pass"
    return "inconclusive"


def observe_condition(reader, probe):
    return observe(reader, probe, lambda value: matches(value, probe))


def run_check(name, check, probes, reader, prompt):
    results = {}
    for ref in check.get("probes", []):
        probe = probes[ref]
        if not probe.get("fresh"):
            continue
        before = observe(reader, probe, lambda value: baseline_verified(value, probe))
        if before["status"] != "pass":
            results[ref] = {"status": "inconclusive", "reason": "initial_condition_not_verified", "before": before}

    if "action" in check and not prompt(check["action"], confirmation=False):
        return {"id": name, "status": "inconclusive", "reason": "operator_skipped"}
    for ref in check.get("probes", []):
        if ref not in results:
            probe = probes[ref]
            results[ref] = observe_condition(reader, probe)

    entries = list(results.values())
    output = {"id": name, "probes": results}
    if "confirm" in check:
        answer = prompt(check["confirm"], confirmation=True)
        status = {True: "pass", False: "fail", None: "inconclusive"}[answer]
        output["manual_confirmation"] = {"status": status}
        entries.append(output["manual_confirmation"])
    output["status"] = overall(entries)
    return output


def valid_marker(value):
    return isinstance(value, (str, float, int)) and not isinstance(value, bool) and value not in (
        "", "unknown", "unavailable",
    )


def run_phase(phase, recipe, reader, prompt):
    output = {"id": phase["id"], "network": phase.get("network", "unspecified"), "checks": []}
    probes = recipe["probes"]
    if not prompt(f"[{phase['id']}] {phase['prepare']}", confirmation=False):
        return {**output, "status": "inconclusive", "reason": "operator_skipped"}

    output["network_evidence"] = "unspecified" if output["network"] == "unspecified" else "operator_confirmation"
    guard = probes.get(phase.get("guard"))
    if guard:
        output["guard_before"] = observe_condition(reader, guard)
        if output["guard_before"]["status"] != "pass":
            return {**output, "status": "inconclusive", "reason": "network_guard_not_verified"}

    marker = probes.get(phase.get("boot_marker"))
    if marker:
        try:
            previous_marker = reader.read(marker, min(2, marker.get("timeout", 10)))
        except ProbeError:
            previous_marker = None
        if not valid_marker(previous_marker):
            return {**output, "status": "inconclusive", "reason": "missing_pre_restart_marker"}
    if "restart" in phase:
        if not prompt(phase["restart"], confirmation=False):
            return {**output, "status": "inconclusive", "reason": "operator_skipped_restart"}
        output["restart_evidence"] = "operator_confirmation"
        if guard:
            output["guard_after_restart"] = observe_condition(reader, guard)
            if output["guard_after_restart"]["status"] != "pass":
                return {**output, "status": "inconclusive", "reason": "network_guard_not_verified"}
    if marker:
        output["boot_marker"] = observe(reader, marker, lambda value: valid_marker(value) and value != previous_marker)
        if output["boot_marker"]["status"] != "pass":
            return {**output, "status": "inconclusive", "reason": "restart_not_verified"}
        output["restart_evidence"] = "boot_marker_changed"

    output["checks"] = [run_check(ref, recipe["checks"][ref], probes, reader, prompt) for ref in phase["checks"]]
    if guard:
        output["guard_after"] = observe_condition(reader, guard)
        if output["guard_after"]["status"] != "pass":
            return {**output, "status": "inconclusive", "reason": "network_guard_not_verified"}
        output["network_evidence"] = "local_guard_at_phase_boundaries"
    output["status"] = overall(output["checks"])
    return output


def ask(message, *, confirmation):
    options = "[y] yes, [n] no, [s] skip" if confirmation else "Enter when done, [s] skip"
    while True:
        print(f"{message}\n{options}: ", file=sys.stderr, end="", flush=True)
        line = sys.stdin.readline()
        if not line:
            raise EOFError("Operator input ended before the run completed")
        answer = line.strip().lower()
        if answer == "s":
            return None
        if confirmation and answer in ("y", "n"):
            return answer == "y"
        if not confirmation and not answer:
            return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recipe", type=Path, help="JSON test recipe")
    parser.add_argument("--phase", action="append", help="Run only this phase; repeat to choose several")
    parser.add_argument("--list-phases", action="store_true", help="Validate the recipe and list phases without connecting")
    parser.add_argument("--ca-file", help="PEM certificate authority for local HTTPS targets")
    args = parser.parse_args()
    try:
        recipe = load_recipe(args.recipe)
        known_phases = {phase["id"] for phase in recipe["phases"]}
        if args.phase and set(args.phase) - known_phases:
            parser.error(f"Unknown phases: {', '.join(sorted(set(args.phase) - known_phases))}")
        phases = [phase for phase in recipe["phases"] if not args.phase or phase["id"] in args.phase]
        if args.list_phases:
            print("\n".join(phase["id"] for phase in phases))
            return 0
        reader = LocalReader(recipe["targets"], args.ca_file)
        results = []
        for phase in phases:
            result = run_phase(phase, recipe, reader, ask)
            results.append(result)
            print(f"{phase['id']}: {result['status']}", file=sys.stderr)
    except (ValueError, OSError, OverflowError, RecursionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except (EOFError, KeyboardInterrupt):
        print("Operator ended the run before completion.", file=sys.stderr)
        return 2
    status = overall(results)
    print(json.dumps({"schema_version": 1, "status": status, "phases": results}, indent=2))
    return {"pass": 0, "fail": 1, "inconclusive": 2}[status]


if __name__ == "__main__":
    sys.exit(main())
