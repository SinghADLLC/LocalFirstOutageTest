import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest

from outage_test import LocalReader, ProbeError, run_check, run_phase
from recipe import check_origin, load_recipe


ROOT = Path(__file__).resolve().parents[1]


class SequenceReader:
    def __init__(self, **values):
        self.values = {name: iter(sequence) for name, sequence in values.items()}

    def read(self, probe, timeout):
        return next(self.values[probe["target"]], "unavailable")


class EvidenceTests(unittest.TestCase):
    def test_unavailable_and_already_on_are_not_valid_fresh_baselines(self):
        for precondition in ("unavailable", "on"):
            with self.subTest(precondition=precondition):
                probe = {"target": "lamp", "entity": "light.test", "expected": "on", "fresh": True, "timeout": 0.01}
                result = run_check(
                    "lamp", {"action": "Press switch", "probes": ["lamp"]}, {"lamp": probe},
                    SequenceReader(lamp=[precondition, "on"]), lambda message, confirmation: True,
                )
                self.assertEqual(result["status"], "inconclusive")
                self.assertEqual(result["probes"]["lamp"]["reason"], "initial_condition_not_verified")

    def test_restart_prompt_occurs_after_the_network_guard_and_before_new_marker(self):
        events = []
        values = iter([True, "old", True, "new", True])

        class Reader:
            def read(self, probe, timeout):
                events.append(probe["target"])
                return next(values)

        def operator(message, confirmation):
            events.append(message)
            return True

        test = {
            "probes": {"guard": {"target": "gateway", "expected": True}, "boot": {"target": "controller"}},
            "checks": {"lamp": {"confirm": "Did it turn on?"}},
        }
        phase = {
            "id": "cold-start", "network": "wan_blocked", "prepare": "Block WAN", "restart": "Reboot controller",
            "guard": "guard", "boot_marker": "boot", "checks": ["lamp"],
        }
        result = run_phase(phase, test, Reader(), operator)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["restart_evidence"], "boot_marker_changed")
        self.assertEqual(result["network_evidence"], "local_guard_at_phase_boundaries")
        self.assertEqual(events, [
            "[cold-start] Block WAN", "gateway", "controller", "Reboot controller",
            "gateway", "controller", "Did it turn on?", "gateway",
        ])

    def test_phase_is_inconclusive_if_the_wan_guard_changes(self):
        probe = {"target": "network", "expected": True, "timeout": 0.01}
        recipe = {"probes": {"guard": probe}, "checks": {"lamp": {"confirm": "Lamp turned on?"}}}
        phase = {
            "id": "warm-outage", "network": "wan_blocked", "prepare": "Confirm WAN block",
            "checks": ["lamp"], "guard": "guard",
        }
        result = run_phase(phase, recipe, SequenceReader(network=[True, False]), lambda message, confirmation: True)

        self.assertEqual(result["checks"][0]["status"], "pass")
        self.assertEqual(result["status"], "inconclusive")
        self.assertEqual(result["reason"], "network_guard_not_verified")


class InterfaceTests(unittest.TestCase):
    def test_public_origins_and_hostname_resolution_are_disabled(self):
        for url in ("http://192.0.2.1", "http://router.local", "http://172.32.0.1", "http://user@127.0.0.1"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                check_origin(url)
        for url in ("http://10.0.0.1:8123", "https://[fd00::1]", "http://127.0.0.1:8080"):
            check_origin(url)

    def test_configured_restart_verification_requires_a_restart_prompt(self):
        recipe = load_recipe(ROOT / "examples" / "home-assistant.json")
        del recipe["phases"][2]["restart"]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad-recipe.json"
            path.write_text(json.dumps(recipe), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "needs a restart prompt"):
                load_recipe(path)

    def test_cli_filters_phases_in_recipe_order_and_emits_machine_readable_results(self):
        run = subprocess.run(
            [sys.executable, "outage_test.py", "examples/manual.json", "--phase", "recovery", "--phase", "baseline"],
            cwd=ROOT, text=True, capture_output=True, input="\n\ny\n\n\nn\n", check=False,
        )
        self.assertEqual(run.returncode, 1, run.stderr)
        phases = json.loads(run.stdout)["phases"]
        self.assertEqual([(p["id"], p["status"]) for p in phases], [("baseline", "pass"), ("recovery", "fail")])

    def test_reader_does_not_follow_redirects_and_can_read_home_assistant_entity(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/unexpected")
                    self.end_headers()
                    return
                body = b'{"entity_id":"light.test","state":"on"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                reader = LocalReader({"ha": {"url": f"http://127.0.0.1:{server.server_port}"}})
                self.assertEqual(reader.read({"target": "ha", "entity": "light.test"}, 1), "on")
                with self.assertRaisesRegex(ProbeError, "http_302"):
                    reader.read({"target": "ha", "path": "/redirect"}, 1)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(seen, ["/api/states/light.test", "/redirect"])


if __name__ == "__main__":
    unittest.main()
