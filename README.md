# Local First Outage Test

A Singh AD LLC tool for testing whether a local workflow survives an Internet outage and a controller restart. Run the same check with the Internet available, with WAN access blocked, after restarting while still blocked, and after restoring access. Each run emits a local JSON report.

## Try the demo

Python 3.10 or newer is sufficient. There are no third-party packages. From the repository root:

```sh
python3 -m examples.demo
python3 -m examples.demo --fail-cold-start
```

The demo starts a temporary HTTP service on loopback. The second run shows a workflow that passes during an outage but fails after a restart. Demo reports carry `"mode": "synthetic_demo"`.

## Test a real setup

Run the tool from another machine or VM on the LAN so it stays available through the controller restart. Use a test device and apply the WAN block to the test setup while retaining its LAN access. The runner prompts the operator to change the network condition, restart the controller, and operate test devices when a recipe requires it. It only issues HTTP GET requests to the local targets in the recipe.

| Recipe | Evidence |
| --- | --- |
| `examples/home-assistant.json` | Home Assistant light state and a separate power meter's reported wattage. |
| `examples/local-http.json` | Local JSON endpoints for workload state, network policy, and a restart marker. |
| `examples/manual.json` | Operator-confirmed network conditions and a manually observed result. |

Copy the recipe you want to use and edit its LAN IPs, entity IDs, paths, and prompts. For Home Assistant, point `lamp_power` at a sensor measuring the actual load and pick a threshold between off and on draw. Set `boot_time` to an entity that changes when the **component you intend to restart** starts. A Home Assistant process start time and a VM boot time are different measurements. Set `HA_TOKEN` in your environment for the API account, then run:

```sh
python3 outage_test.py my-test.json --list-phases
python3 outage_test.py my-test.json > outage-report.json
python3 outage_test.py my-test.json --phase warm-outage --phase cold-start
```

Prompts and a phase summary appear on standard error. Press Enter to confirm preparation or an action, or type `s` to skip. For manual checks, use `y`, `n`, or `s`. The runner preserves recipe order when phases are selected. An inconclusive early phase is reported even when later phases pass.

Use a trusted test network for plain HTTP. For authenticated HTTPS, use a certificate valid for the target IP and `--ca-file` if the issuing CA is private. The runner accepts RFC 1918, IPv6 ULA, and loopback IP literals, disables HTTP redirects and proxies, and keeps tokens and raw response values out of its reports. The Home Assistant check uses the [single-entity REST API](https://contributors.home-assistant.io/core/internals/rest-api/#get-apistatesentity_id).

## Recipe options

- **Targets** define an HTTP(S) origin and an optional `token_env` to obtain a bearer token. Keep the token out of the recipe.
- **Probes** select a Home Assistant `entity` or an HTTP `path`. Use `field` to select nested JSON object keys. For Home Assistant it defaults to `["state"]`. Assert `expected` with `eq`, `gte`, or `lte`. Numeric comparisons also accept numeric strings returned by Home Assistant.
- **Fresh probes** set `fresh: true`. After preparing the device, the runner first requires a valid reading that fails the expected condition. It then prompts for the action and waits for the condition to become true. This avoids passing from an already-on lamp or an unavailable pre-test sensor. Use an outcome that lasts long enough to sample. `timeout` is the per-observation wait in seconds, defaulting to 10.
- **Checks** combine one or more probes and an optional operator `confirm` question. Reuse a check across as many phases as needed. Use an `action` prompt for fresh probes.
- **Phases** specify `prepare` instructions, an optional declared `network` state, and the checks to run. A `guard` probe confirms the configured network signal before and after the checks, and just after any restart. A `restart` prompt is recorded as operator confirmation unless paired with a `boot_marker`. The runner samples that marker before the restart prompt and waits for it to change afterward.

The network declaration records what the operator confirmed. A guard records the configured evidence at the sampling points. Neither establishes continuous isolation or checks routes that the test boundary misses, such as a device on a different network or a proxy that can still reach the Internet. For the strongest test, isolate every device involved and use a guard on the gateway enforcing that boundary.

| Exit code | Result |
| --- | --- |
| `0` | All selected phases passed. |
| `1` | At least one phase failed an observed workflow check. |
| `2` | No phase failed outright, but at least one phase was inconclusive, skipped, or the run encountered an input or runtime error. |

A probe that reads a value but never observes its expected condition reports a failure. A probe that cannot obtain a usable observation, or a failed network guard or boot verification, produces an inconclusive result. `wait_ms` measures the probe's wait after polling begins. It is not a physical button-to-actuator latency measurement.

## Development

```sh
python3 -m unittest discover -s tests -v
```

Copyright Singh AD LLC. Licensed under MIT.
