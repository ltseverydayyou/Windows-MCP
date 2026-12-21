import json
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

from manager import claude_bridge as cb

SID = "11111111-2222-3333-4444-555555555555"
NEW = "99999999-8888-7777-6666-555555555555"

FAKE = textwrap.dedent(r'''
    import json, sys, time
    args = sys.argv[1:]
    prompt = sys.stdin.read()
    model = args[args.index("--model") + 1] if "--model" in args else "claude-default"
    if "--output-format" in args and args[args.index("--output-format") + 1] == "json":
        if model == "fable":
            print(json.dumps({"type": "result", "is_error": True, "result": "Fable requires usage credits"}))
            sys.exit(1)
        print(json.dumps({"type": "result", "is_error": False, "result": "OK", "session_id": "%s",
                          "modelUsage": {"claude-" + model + "-9": {}}}))
        sys.exit(0)
    sid = args[args.index("--resume") + 1] if "--resume" in args else "%s"
    print(json.dumps({"type": "system", "subtype": "init", "session_id": sid, "model": "claude-" + model}), flush=True)
    if prompt.startswith("slow"):
        time.sleep(30)
    print(json.dumps({"type": "assistant", "session_id": sid, "message": {"content": [
        {"type": "tool_use", "name": "mcp__android__tap", "input": {"x": 1}}]}}), flush=True)
    print(json.dumps({"type": "user", "session_id": sid, "message": {"content": [
        {"type": "tool_result", "content": [{"type": "text", "text": "tapped"}]}]}}), flush=True)
    print(json.dumps({"type": "assistant", "session_id": sid, "message": {"content": [
        {"type": "text", "text": "echo: " + prompt + " " + " ".join(args)}]}}), flush=True)
    print(json.dumps({"type": "result", "is_error": prompt == "fail", "result": "boom" if prompt == "fail" else "ok",
                      "session_id": sid, "total_cost_usd": 0.01}))
''') % ("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", NEW)


def line(kind, **kw):
    return json.dumps({"type": kind, "sessionId": SID, **kw}) + "\n"


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / ".claude"
        project = self.home / "projects" / "-home-me"
        project.mkdir(parents=True)
        (project / (SID + ".jsonl")).write_text(
            line("user", cwd="/home/me", timestamp="t1", message={"content": "<system-reminder>x</system-reminder>Hello phone"})
            + line("user", isMeta=True, message={"content": "meta"})
            + line("assistant", message={"model": "claude-opus-9", "content": [{"type": "text", "text": "Hi!"},
                                                                         {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]})
            + line("user", message={"content": [{"type": "tool_result", "content": "a\nb", "is_error": False}]})
            + line("user", isSidechain=True, message={"content": "subagent"})
            + "not json\n" + line("ai-title", aiTitle="Greeting the phone"), encoding="utf-8")
        (project / "notes.jsonl").write_text("ignored")
        (root / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationType": "claude_max", "billingType": "stripe"}}))
        fake = root / "fake_claude.py"
        fake.write_text(FAKE)
        self.bridge = cb.Bridge([sys.executable, str(fake)], root / "state", "android", cwd=root, claude_home=self.home)

    def tearDown(self):
        for run in self.bridge.runs.values():
            if run["state"] in ("running", "stopping"):
                run["proc"].kill()
        self.tmp.cleanup()

    def wait(self, rid):
        deadline = time.time() + 20
        while time.time() < deadline:
            view = self.bridge.handle("GET", f"/runs/{rid}")
            if view["state"] not in ("running", "stopping"):
                return view
            time.sleep(0.05)
        self.fail("run did not finish")

    def test_list_and_read(self):
        data = self.bridge.handle("GET", "/sessions")
        self.assertEqual(len(data["sessions"]), 1)
        s = data["sessions"][0]
        self.assertEqual((s["title"], s["model"], s["cwd"], s["messages"]), ("Greeting the phone", "claude-opus-9", "/home/me", 2))
        read = self.bridge.handle("GET", f"/sessions/{SID}")
        self.assertEqual([(i["role"], i["type"]) for i in read["items"]],
                         [("user", "text"), ("assistant", "text"), ("assistant", "tool_use"), ("tool", "tool_result")])
        self.assertEqual(read["items"][0]["text"], "Hello phone")

    def test_rename_and_delete(self):
        self.bridge.handle("POST", f"/sessions/{SID}/title", {"title": "  My   chat "})
        self.assertEqual(self.bridge.handle("GET", "/sessions")["sessions"][0]["title"], "My chat")
        self.bridge.handle("DELETE", f"/sessions/{SID}")
        self.assertEqual(self.bridge.handle("GET", "/sessions")["sessions"], [])
        with self.assertRaises(FileNotFoundError):
            self.bridge.handle("GET", f"/sessions/{SID}")
        for bad in ("/sessions/../../etc", "/sessions/not-a-session"):
            with self.assertRaises((ValueError, LookupError)):
                self.bridge.handle("GET", bad)

    def test_new_run_streams_and_reports_session(self):
        run = self.bridge.handle("POST", "/runs", {"prompt": 'hi "there" & $(x)', "model": "haiku", "mode": "acceptEdits"})
        view = self.wait(run["id"])
        self.assertEqual(view["state"], "done")
        self.assertEqual(view["session"], NEW)
        self.assertEqual(view["model"], "claude-haiku")
        all_events = self.bridge.handle("GET", f"/runs/{run['id']}?after=0")["events"]
        self.assertEqual([e["type"] for e in all_events], ["text", "tool_use", "tool_result", "text"])
        reply = all_events[-1]["text"]
        self.assertIn('echo: hi "there" & $(x)', reply)
        for flag in ("--model haiku", "--permission-mode acceptEdits", "--allowedTools mcp__android", "--verbose"):
            self.assertIn(flag, reply)
        self.assertEqual(self.bridge.handle("GET", f"/runs/{run['id']}?after=4")["events"], [])

    def test_resume_and_errors(self):
        view = self.wait(self.bridge.handle("POST", "/runs", {"prompt": "again", "session": SID, "allow_mcp": False})["id"])
        self.assertEqual(view["session"], SID)
        self.assertIn("--resume " + SID, view["events"][-1]["text"])
        self.assertNotIn("--allowedTools", view["events"][-1]["text"])
        failed = self.wait(self.bridge.handle("POST", "/runs", {"prompt": "fail"})["id"])
        self.assertEqual((failed["state"], failed["error"]), ("error", "boom"))
        for bad in [{"prompt": ""}, {"prompt": "x", "model": "a b"}, {"prompt": "x", "mode": "yolo"}, {"prompt": "x", "session": NEW}]:
            with self.assertRaises((ValueError, FileNotFoundError)):
                self.bridge.handle("POST", "/runs", bad)

    def test_stop_and_busy_session(self):
        run = self.bridge.handle("POST", "/runs", {"prompt": "slow", "session": SID})
        with self.assertRaises(RuntimeError):
            self.bridge.handle("POST", "/runs", {"prompt": "x", "session": SID})
        self.assertTrue(self.bridge.handle("GET", "/sessions")["sessions"][0]["running"])
        with self.assertRaises(RuntimeError):
            self.bridge.handle("DELETE", f"/sessions/{SID}")
        self.bridge.handle("POST", f"/runs/{run['id']}/stop")
        self.assertEqual(self.wait(run["id"])["state"], "stopped")

    def test_models(self):
        info = self.bridge.handle("GET", "/models")
        self.assertEqual(info["account"]["plan"], "max")
        self.assertIsNone(info["checked"])
        self.bridge.handle("POST", "/models/check", {"models": ["opus", "fable", "bad name"]})
        deadline = time.time() + 20
        while self.bridge.handle("GET", "/models")["running"] and time.time() < deadline:
            time.sleep(0.05)
        results = {r["model"]: r for r in self.bridge.handle("GET", "/models")["results"]}
        self.assertEqual(set(results), {"opus", "fable"})
        self.assertTrue(results["opus"]["available"])
        self.assertEqual(results["opus"]["resolved"], "claude-opus-9")
        self.assertFalse(results["fable"]["available"])
        self.assertIn("usage credits", results["fable"]["detail"])

    def test_unknown_route(self):
        with self.assertRaises(LookupError):
            self.bridge.handle("GET", "/nope")


class ServerTests(unittest.TestCase):
    def test_http_auth(self):
        import threading
        import urllib.error
        import urllib.request
        with tempfile.TemporaryDirectory() as tmp:
            bridge = cb.Bridge([], Path(tmp), claude_home=Path(tmp) / ".claude")
            import socket
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            threading.Thread(target=cb.serve, args=(port, "t" * 40, bridge), daemon=True).start()
            url = f"http://127.0.0.1:{port}/health"
            for _ in range(50):
                try:
                    urllib.request.urlopen(url, timeout=1)
                except urllib.error.HTTPError as exc:
                    self.assertEqual(exc.code, 401)
                    break
                except OSError:
                    time.sleep(0.05)
            req = urllib.request.Request(url, headers={"Authorization": "Bearer " + "t" * 40})
            reply = json.loads(urllib.request.urlopen(req, timeout=2).read())
            self.assertEqual(reply, {"ok": True, "data": {"version": cb.VERSION, "claude": False}})
            req = urllib.request.Request(f"http://127.0.0.1:{port}/sessions", headers={"Authorization": "Bearer " + "t" * 40})
            self.assertEqual(json.loads(urllib.request.urlopen(req, timeout=2).read())["data"]["sessions"], [])


if __name__ == "__main__":
    unittest.main()
