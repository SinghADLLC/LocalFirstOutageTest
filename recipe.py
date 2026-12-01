"""Load and validate a local-first outage test recipe."""

import ipaddress
import json
import math
import re
from urllib.parse import urlsplit


LOCAL_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "::1/128", "fc00::/7",
))


def fields(value, where, *, required=(), optional=()):
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be an object")
    missing = set(required) - value.keys()
    extra = value.keys() - set(required) - set(optional)
    if missing or extra:
        raise ValueError(f"{where} has missing fields {sorted(missing)} or unknown fields {sorted(extra)}")


def nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def check_origin(url):
    if not nonempty_text(url) or any(character.isspace() for character in url):
        raise ValueError("A target URL must contain an HTTP(S) origin")
    parts = urlsplit(url)
    if (
        parts.scheme not in ("http", "https") or not parts.hostname
        or parts.username is not None or parts.password is not None
        or parts.path not in ("", "/") or parts.query or parts.fragment
    ):
        raise ValueError("Use an HTTP(S) origin without credentials, query, or path")
    address = ipaddress.ip_address(parts.hostname)
    if not any(address in network for network in LOCAL_NETWORKS):
        raise ValueError("Target hosts must be loopback or private LAN IP literals")
    if parts.port == 0:
        raise ValueError("Port zero is not a usable HTTP target port")


def validate_probe(name, probe, targets):
    fields(probe, f"probe {name}", required=("target",), optional=(
        "entity", "path", "field", "op", "expected", "fresh", "timeout",
    ))
    if not isinstance(probe["target"], str) or probe["target"] not in targets:
        raise ValueError(f"Probe {name} must reference a known target")
    if ("entity" in probe) == ("path" in probe):
        raise ValueError(f"Probe {name} requires exactly one of entity or path")
    if "entity" in probe:
        entity = probe["entity"]
        if not isinstance(entity, str) or not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", entity):
            raise ValueError(f"Probe {name} requires a Home Assistant entity ID")
    else:
        path = probe["path"]
        if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                or any(character.isspace() for character in path) or "#" in path or "\\" in path):
            raise ValueError(f"Probe {name} requires a path on its configured target")
    field = probe.get("field", [])
    if not isinstance(field, list) or any(not nonempty_text(key) for key in field):
        raise ValueError(f"Probe {name} field must be a list of JSON object keys")
    op = probe.get("op", "eq")
    if op not in ("eq", "gte", "lte"):
        raise ValueError(f"Probe {name} op must be eq, gte, or lte")
    expected = probe.get("expected")
    if op != "eq" and (type(expected) not in (int, float) or not math.isfinite(expected)):
        raise ValueError(f"Probe {name} requires a finite numeric threshold")
    if "expected" in probe and type(expected) not in (str, int, float, bool):
        raise ValueError(f"Probe {name} expected must be a JSON string, number, or boolean")
    if type(expected) is float and not math.isfinite(expected):
        raise ValueError(f"Probe {name} expected must be finite")
    if type(probe.get("fresh", False)) is not bool:
        raise ValueError(f"Probe {name} fresh must be true or false")
    timeout = probe.get("timeout", 10)
    if type(timeout) not in (int, float) or not 0 < timeout <= 600:
        raise ValueError(f"Probe {name} timeout must be between 0 and 600 seconds")


def references(value, choices, label, *, allow_empty=False):
    if (not isinstance(value, list) or (not value and not allow_empty)
            or any(not isinstance(item, str) or item not in choices for item in value)
            or len(value) != len(set(value))):
        raise ValueError(f"{label} must list known IDs without duplicates")


def load_recipe(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    fields(data, "recipe", required=("targets", "probes", "checks", "phases"))
    for section in ("targets", "probes", "checks"):
        if not isinstance(data[section], dict) or any(not nonempty_text(key) for key in data[section]):
            raise ValueError(f"{section} must map nonempty IDs to definitions")

    for name, target in data["targets"].items():
        fields(target, f"target {name}", required=("url",), optional=("token_env",))
        check_origin(target["url"])
        token_env = target.get("token_env", "")
        if not isinstance(token_env, str) or ("token_env" in target and not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*", token_env,
        )):
            raise ValueError(f"Target {name} token_env must contain an environment variable name")
    probes = data["probes"]
    for name, probe in probes.items():
        validate_probe(name, probe, data["targets"])
    assertions = {name for name, probe in probes.items() if "expected" in probe}

    for name, check in data["checks"].items():
        fields(check, f"check {name}", optional=("action", "confirm", "probes"))
        for key in ("action", "confirm"):
            if key in check and not nonempty_text(check[key]):
                raise ValueError(f"Check {name} {key} must be text")
        check_probes = check.get("probes", [])
        references(check_probes, assertions, f"Check {name} probes", allow_empty=True)
        if not check_probes and "confirm" not in check:
            raise ValueError(f"Check {name} needs a probe or manual confirmation")
        if "action" not in check and any(probes[ref].get("fresh") for ref in check_probes):
            raise ValueError(f"Check {name} needs an action prompt for a fresh probe")

    if not isinstance(data["phases"], list) or not data["phases"]:
        raise ValueError("phases must be a nonempty list")
    phase_ids = set()
    for phase in data["phases"]:
        fields(phase, "phase", required=("id", "prepare", "checks"), optional=(
            "network", "guard", "restart", "boot_marker",
        ))
        name = phase["id"]
        if not nonempty_text(name) or name in phase_ids or not nonempty_text(phase["prepare"]):
            raise ValueError("Each phase needs a unique ID and preparation text")
        phase_ids.add(name)
        if phase.get("network", "unspecified") not in ("online", "wan_blocked", "unspecified"):
            raise ValueError(f"Phase {name} network must be online, wan_blocked, or unspecified")
        if ("restart" in phase and not nonempty_text(phase["restart"])) or (
            "boot_marker" in phase and "restart" not in phase
        ):
            raise ValueError(f"Phase {name} needs a restart prompt to verify a boot marker")
        references(phase["checks"], data["checks"], f"Phase {name} checks")
        for key, choices in (("guard", assertions), ("boot_marker", probes)):
            if key in phase:
                references([phase[key]], choices, f"Phase {name} {key}")
                if probes[phase[key]].get("fresh"):
                    raise ValueError(f"Phase {name} {key} cannot use a fresh probe")
    return data
