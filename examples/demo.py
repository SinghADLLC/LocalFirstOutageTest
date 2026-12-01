"""Run the four phases against a synthetic HTTP service on loopback."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from threading import Thread

from outage_test import LocalReader, overall, run_phase
from recipe import load_recipe


def demo(fail_cold_start):
    state = {"wan_blocked": False, "boot_id": "first-boot", "watts": 0}
    phase_id = ""
    source = Path(__file__).with_name("local-http.json")
    recipe = load_recipe(source)

    class DemoHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            documents = {"/gateway": {"wan_blocked": state["wan_blocked"]}, "/device": state}
            body = json.dumps(documents[self.path]).encode("utf-8") if self.path in documents else b""
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    def operator(message, *, confirmation):
        if message.startswith("["):
            state["wan_blocked"] = phase_id in ("warm-outage", "cold-start")
            state["watts"] = 0
        elif message == "Restart the test controller and wait for its LAN API.":
            state["boot_id"] = "second-boot"
        else:
            state["watts"] = 0 if fail_cold_start and phase_id == "cold-start" else 12
        return True

    with ThreadingHTTPServer(("127.0.0.1", 0), DemoHandler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            recipe["targets"]["lab"]["url"] = f"http://127.0.0.1:{server.server_port}"
            reader = LocalReader(recipe["targets"])
            phases = []
            for phase in recipe["phases"]:
                phase_id = phase["id"]
                phases.append(run_phase(phase, recipe, reader, operator))
        finally:
            server.shutdown()
            thread.join()
    return {"schema_version": 1, "mode": "synthetic_demo", "status": overall(phases), "phases": phases}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fail-cold-start", action="store_true", help="simulate a failure only after restart")
    args = parser.parse_args()
    report = demo(args.fail_cold_start)
    print(json.dumps(report, indent=2))
    return {"pass": 0, "fail": 1, "inconclusive": 2}[report["status"]]


if __name__ == "__main__":
    sys.exit(main())
