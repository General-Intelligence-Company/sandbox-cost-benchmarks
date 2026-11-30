"""Local browser editing workload, driven only through the agent-browser CLI."""

import argparse
import base64
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import traceback
import urllib.request


def now():
    return datetime.now(timezone.utc).isoformat()


class BrowserWorkload:
    def __init__(self, app, evidence, browser, config, node_bin):
        self.app = Path(app)
        self.evidence = Path(evidence)
        self.browser = browser
        self.config = config
        self.env = {**os.environ, "PATH": node_bin + ":" + os.environ["PATH"]}
        self.log = None

    def command(self, args, timeout=60, browser=False):
        started = time.monotonic()
        result = subprocess.run(args, cwd=self.app, env=self.env, capture_output=True,
                                text=True, timeout=timeout)
        if self.log:
            with self.log.open("a") as stream:
                stream.write(json.dumps({"at": now(), "args": args,
                    "duration_s": time.monotonic() - started, "exit_code": result.returncode,
                    "stdout": result.stdout, "stderr": result.stderr}) + "\n")
        if result.returncode:
            raise RuntimeError(f"Command exited {result.returncode}: {args}: {result.stderr[-3000:]} {result.stdout[-3000:]}")
        if browser:
            data = json.loads(result.stdout)
            if not data.get("success"):
                raise RuntimeError("agent-browser: " + json.dumps(data))
            return data.get("data")
        return result.stdout

    def ab(self, *args):
        return self.command([self.browser, "--config", self.config, "--session", "bench",
                             "--json", *args], browser=True)

    def evaluate(self, script):
        return self.ab("eval", "-b", base64.b64encode(script.encode()).decode())["result"]

    def start_app(self, folder):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8000/", timeout=0.3) as response:
                assert response.status == 200
            return {"reused": True}
        except (OSError, AssertionError):
            pass
        log = (folder / "dev-server.log").open("a")
        process = subprocess.Popen(["npm", "run", "dev"], cwd=self.app, env=self.env,
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        log.close()
        (self.evidence / "dev-server-pid").write_text(str(process.pid))
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Dev server exited: " + (folder / "dev-server.log").read_text()[-3000:])
            try:
                with urllib.request.urlopen("http://127.0.0.1:8000/", timeout=0.3) as response:
                    if response.status == 200:
                        return {"reused": False, "pid": process.pid}
            except OSError:
                pass
            time.sleep(0.05)
        raise TimeoutError("Dev server readiness exceeded 120 seconds")

    def check(self, appearance, name):
        self.ab("wait", "--fn", "document.querySelector('#heading')?.textContent === " + json.dumps(appearance["heading"]))
        self.ab("fill", "#name", name)
        self.ab("click", "#greet")
        self.ab("wait", "--fn", "document.querySelector('#greeting')?.textContent === " + json.dumps("Hello, " + name + "!"))
        count = self.evaluate("Number(document.querySelector('#counter').textContent.split(': ')[1])")
        self.ab("click", "#counter")
        self.ab("wait", "--fn", "document.querySelector('#counter')?.textContent === " + json.dumps(f"Clicks: {count + 1}"))
        state = self.evaluate("({heading:document.querySelector('#heading').textContent,color:getComputedStyle(document.querySelector('#heading')).color,greeting:document.querySelector('#greeting').textContent,counter:document.querySelector('#counter').textContent,url:location.href,width:innerWidth,height:innerHeight})")
        rgb = "rgb(" + ", ".join(str(int(appearance["color"][i:i + 2], 16)) for i in (1, 3, 5)) + ")"
        assert state == {"heading": appearance["heading"], "color": rgb,
            "greeting": "Hello, " + name + "!", "counter": f"Clicks: {count + 1}",
            "url": "http://127.0.0.1:8000/", "width": 1280, "height": 900}, state
        state["counter_before"] = count
        return state

    def task(self, payload):
        task_id = payload["task_id"]
        if not task_id.replace("-", "").isalnum():
            raise ValueError("Invalid task identifier")
        folder = self.evidence / task_id
        folder.mkdir(parents=True, exist_ok=False)
        self.log = folder / "commands.jsonl"
        start = time.monotonic()
        result = {"task_id": task_id, "started_at": now(), "started_monotonic": start,
                  "milestones": {}, "status": "running"}
        try:
            source = self.app / "src/appearance.json"
            original = source.read_text()
            before = json.loads(original)
            assert before["heading"] == payload["previous_marker"], before
            result["before_source"] = before
            result["app"] = self.start_app(folder)
            result["milestones"]["server_listening_s"] = time.monotonic() - start
            self.ab("open", "http://127.0.0.1:8000")
            self.ab("set", "viewport", "1280", "900", "1")
            result["before"] = self.check(before, task_id + "-before")
            result["milestones"]["app_ready_s"] = time.monotonic() - start
            self.ab("screenshot", str(folder / "before.png"))
            result["milestones"]["before_screenshot_s"] = time.monotonic() - start
            after = {"heading": task_id, "color": payload["color"]}
            self.evaluate("window.__benchBeforeEdit = " + json.dumps(task_id))
            source.write_text(json.dumps(after) + "\n")
            result["after_source"] = after
            result["diff"] = self.command(["git", "diff", "--", "src/appearance.json"])
            (folder / "source.diff").write_text(result["diff"])
            # This fixture's entry module triggers a document reload on edit.
            # Wait for that new document before sending interaction commands.
            self.ab("wait", "--fn", "window.__benchBeforeEdit !== " + json.dumps(task_id)
                    + " && document.readyState === 'complete' && document.querySelector('#heading')?.textContent === "
                    + json.dumps(task_id))
            result["after"] = self.check(after, task_id + "-after")
            self.ab("screenshot", str(folder / "after.png"))
            result["completed_monotonic"] = time.monotonic()
            result["completed_at"] = now()
            result["milestones"]["verified_after_screenshot_s"] = result["completed_monotonic"] - start
            result["screenshots"] = {name: {"sha256": hashlib.sha256((folder / name).read_bytes()).hexdigest(),
                "bytes": (folder / name).stat().st_size} for name in ("before.png", "after.png")}
            result["status"] = "passed"
            return result
        except BaseException as error:
            result.update(status="failed", error=type(error).__name__ + ": " + str(error), traceback=traceback.format_exc())
            raise
        finally:
            result["finished_at"] = now()
            (folder / "result.json").write_text(json.dumps(result, indent=2))

    def stop(self):
        self.ab("close")
        pid = self.evidence / "dev-server-pid"
        if pid.exists():
            os.killpg(int(pid.read_text()), signal.SIGTERM)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", default="/workspace/browser-app")
    parser.add_argument("--evidence", default="/workspace/bench-evidence")
    parser.add_argument("--browser", default="/opt/browser-tools/node_modules/.bin/agent-browser")
    parser.add_argument("--config", default="/opt/bench/agent-browser.json")
    parser.add_argument("--node-bin", default="/opt/browser-node/bin")
    parser.add_argument("--check-prepared", action="store_true")
    args = parser.parse_args()
    workload = BrowserWorkload(args.app, args.evidence, args.browser, args.config, args.node_bin)
    if args.check_prepared:
        try:
            result = workload.task({"task_id": "preparation-check", "previous_marker": "Ready to edit", "color": "#0aa67d"})
            print(json.dumps(result))
        finally:
            workload.stop()
        return

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            start = time.monotonic()
            try:
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                result = workload.task(payload) if payload["op"] == "task" else {"ready": True}
                response = {"ok": True, "result": result}
            except BaseException as error:
                response = {"ok": False, "error": type(error).__name__ + ": " + str(error), "traceback": traceback.format_exc()}
            response["guest_timing"] = {"duration_s": time.monotonic() - start, "started_monotonic": start, "finished_monotonic": time.monotonic()}
            data = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    HTTPServer(("127.0.0.1", 8123), Handler).serve_forever()


if __name__ == "__main__":
    main()
