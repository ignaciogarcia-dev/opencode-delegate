"""Run: python3 -m unittest -v   (uses a fake opencode, no model calls)"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ocdelegate import events, worker  # noqa: E402
from ocdelegate.bridge import Bridge  # noqa: E402
from ocdelegate.procs import MARKER_VAR, group_members, kill_marked, marked_processes, pid_alive  # noqa: E402
from ocdelegate.store import DelegateError  # noqa: E402

FAKE = str(ROOT / "tests" / "fake_opencode.py")
MODEL = "opencode-go/deepseek-v4.1-flash"


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})


def pgrep(pattern):
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True).stdout.split()


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ocd-test-")
        base = Path(self.tmp.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        (self.repo / "README.md").write_text("base\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "base")
        self.state = base / "state"
        self.log = base / "calls.jsonl"
        os.environ.update(FAKE_OC_DB=str(base / "db.json"), FAKE_OC_LOG=str(self.log), SSH_AUTH_SOCK="/tmp/nope")
        self.bridge = self.make_bridge()

    def make_bridge(self, test_command="true"):
        return Bridge(self.repo, MODEL, FAKE, test_command, self.state)

    def tearDown(self):
        for job in self.bridge.store.list_jobs():
            for pid in (job.get("worker_pid"), job.get("child_pid")):
                if pid and pid_alive(pid):
                    os.kill(pid, signal.SIGKILL)
        self.tmp.cleanup()

    def done(self, job_id):
        res = self.bridge.await_result(job_id, 40)
        self.assertNotEqual(res["status"], "running", res)
        return res

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def wait_for(self, cond, limit=15):
        deadline = time.time() + limit
        while time.time() < deadline and not cond():
            time.sleep(0.2)


class TestFlow(Case):
    def test_delegate_and_result(self):
        r = self.bridge.delegate("Build [[edit src/catalog.py hello]] the catalog")
        res = self.done(r["job_id"])
        self.assertEqual(res["status"], "done", res)
        self.assertEqual(res["files"], ["A src/catalog.py +1 -0"])
        self.assertIn("+hello", res["diff_preview"])
        self.assertTrue(res["tests"]["passed"])
        self.assertEqual(res["usage"]["steps"], 2)
        self.assertEqual(res["usage"]["input"], 1200)
        self.assertIn("Done (fake)", res["worker_summary"])
        log = subprocess.run(["git", "-C", str(self.repo), "log", "--oneline"], capture_output=True, text=True).stdout
        self.assertEqual(len(log.splitlines()), 1)
        staged = subprocess.run(["git", "-C", str(self.repo), "diff", "--cached"], capture_output=True, text=True).stdout
        self.assertEqual(staged, "")

    def test_invocation(self):
        self.done(self.bridge.delegate("something")["job_id"])
        call = self.calls()[0]
        argv = call["argv"]
        self.assertIn("--auto", argv)
        self.assertEqual(argv[argv.index("-m") + 1], MODEL)
        self.assertEqual(argv[argv.index("--dir") + 1], str(self.repo))
        self.assertNotIn("--session", argv)
        self.assertNotIn("something", " ".join(argv))
        self.assertIsNone(call["ssh_sock"])
        perm = json.loads(call["env_config"])["permission"]
        self.assertEqual(perm["bash"]["git push*"], "deny")
        self.assertEqual(perm["task"], "deny")
        self.assertTrue(call["marker"])

    def test_follow_up_reuses_session_and_delegate_starts_new(self):
        j1 = self.bridge.delegate("one")["job_id"]
        self.done(j1)
        sid = self.bridge.store.read_job(j1)["session_out"]
        j2 = self.bridge.follow_up(j1, "Test X fails: expected 409")["job_id"]
        res2 = self.done(j2)
        self.assertIn("Previous messages: 1", res2["worker_summary"])
        self.assertEqual(self.bridge.store.read_job(j2)["session_out"], sid)
        argv = self.calls()[1]["argv"]
        self.assertEqual(argv[argv.index("--session") + 1], sid)
        self.done(self.bridge.delegate("unrelated")["job_id"])
        self.assertNotIn("--session", self.calls()[2]["argv"])

    def test_failed_tests_are_reported(self):
        res = self.done(self.bridge.delegate("x", test_command="echo 2 failed; exit 1")["job_id"])
        self.assertEqual(res["status"], "done")
        self.assertFalse(res["tests"]["passed"])
        self.assertIn("2 failed", res["tests"]["output_tail"])

    def test_compact_result(self):
        big = "x" * 4000
        res = self.done(self.bridge.delegate(f"[[edit app/foo.py {big}]] [[edit tests/test_foo.py {big}]]")["job_id"])
        self.assertIn("A tests/test_foo.py +1 -0", res["files"])
        self.assertNotIn("test_foo", res["diff_preview"])
        self.assertIn("chars in total", res["diff_preview"])
        self.assertIn("diff_not_shown", res)
        self.assertNotIn("output_tail", res["tests"])
        self.assertLess(len(json.dumps(res)), 4500)

    def test_large_non_ascii_prompt(self):
        task = "ñ" * 70_000
        self.assertEqual(self.done(self.bridge.delegate(task)["job_id"])["status"], "done")
        self.assertIn(task, self.calls()[0]["prompt"])

    def test_not_a_git_repo(self):
        plain = Path(self.tmp.name) / "plain"
        plain.mkdir()
        with self.assertRaises(DelegateError):
            Bridge(plain, MODEL, FAKE, None, self.state).delegate("x")


class TestFailures(Case):
    def test_one_job_at_a_time(self):
        j = self.bridge.delegate("slow [[sleep 4]]")["job_id"]
        with self.assertRaises(DelegateError):
            self.bridge.delegate("other")
        self.assertIn("hint", self.bridge.await_result(j, 0))
        self.assertEqual(self.done(j)["status"], "done")

    def test_concurrent_delegates_only_one_wins(self):
        ok, errors = [], []

        def go():
            try:
                ok.append(self.make_bridge().delegate("x [[sleep 2]]"))
            except DelegateError as exc:
                errors.append(exc)

        threads = [threading.Thread(target=go) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(ok), len(errors)), (1, 3))
        self.done(ok[0]["job_id"])

    def test_cancel_kills_everything_and_keeps_usage(self):
        j = self.bridge.delegate("x [[spawn-child]] [[spawn-setsid]] [[sleep 120]]")["job_id"]
        self.wait_for(lambda: pgrep("sleep 601"))
        res = self.bridge.cancel(j)
        self.assertEqual(res["status"], "cancelled", res)
        self.assertNotIn("leftover_pids", res)
        self.assertEqual(pgrep("sleep 600") + pgrep("sleep 601"), [])
        self.assertEqual(res["usage"]["steps"], 1)
        self.assertNotIn("tests", res)
        self.assertIsNone(self.bridge.store.read_state()["active_job"])
        self.assertEqual(self.done(self.bridge.follow_up(j, "go on")["job_id"])["status"], "done")

    def test_setsid_child_killed_after_normal_finish(self):
        self.assertEqual(self.done(self.bridge.delegate("x [[spawn-setsid]]")["job_id"])["status"], "done")
        self.assertEqual(pgrep("sleep 601"), [])

    def test_cancel_while_tests_run(self):
        j = self.bridge.delegate("x", test_command="sleep 77")["job_id"]
        self.wait_for(lambda: pgrep("sleep 77"), 20)
        t0 = time.time()
        self.assertEqual(self.bridge.cancel(j)["status"], "cancelled")
        self.assertLess(time.time() - t0, 20)
        self.assertEqual(pgrep("sleep 77"), [])

    def test_provider_error_and_exit_code(self):
        res = self.done(self.bridge.delegate("x [[error]]")["job_id"])
        self.assertEqual(res["status"], "failed")
        self.assertTrue(res["errors"])
        res = self.done(self.bridge.delegate("x [[fail]]")["job_id"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("exited with 3", res["end_reason"])

    def test_session_switch_fails_the_job(self):
        j1 = self.bridge.delegate("one")["job_id"]
        self.done(j1)
        res = self.done(self.bridge.follow_up(j1, "fix [[new-session]]")["job_id"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("instead of", res["end_reason"])

    def test_dead_worker_is_reconciled_with_usage(self):
        j = self.bridge.delegate("x [[sleep 60]]")["job_id"]
        events_file = self.bridge.store.job_dir(j) / "events.jsonl"
        self.wait_for(lambda: events_file.exists() and "step_finish" in events_file.read_text())
        job = self.bridge.store.read_job(j)
        os.kill(job["worker_pid"], signal.SIGKILL)
        time.sleep(0.5)
        res = self.bridge.await_result(j, 5)
        self.assertEqual(res["status"], "failed")
        self.assertIn("worker exited", res["end_reason"])
        self.assertEqual(res["usage"]["steps"], 1)
        self.assertEqual(group_members(job["child_pid"]), [])
        self.assertIsNone(self.bridge.store.read_state()["active_job"])

    def test_worker_does_not_take_a_closed_job(self):
        j = self.bridge.delegate("x")["job_id"]
        self.done(j)
        n = len(self.calls())
        with self.bridge.store.locked():
            self.bridge.store.update_job(j, status="failed")
        self.assertEqual(worker.main(str(self.bridge.store.dir), j), 0)
        self.assertEqual(len(self.calls()), n)

    def test_outer_marker_not_inherited(self):
        os.environ[MARKER_VAR] = "outer:1"
        try:
            j = self.bridge.delegate("x [[sleep 3]]")["job_id"]
            time.sleep(1.5)
            self.assertEqual(marked_processes("outer:1", {os.getpid()}), [])
            self.done(j)
        finally:
            os.environ.pop(MARKER_VAR)

    def test_marker_prefix_matching(self):
        p = subprocess.Popen(["sleep", "78"], env={**os.environ, MARKER_VAR: "r:job-009:test"}, start_new_session=True)
        q = subprocess.Popen(["sleep", "79"], env={**os.environ, MARKER_VAR: "r:job-0090"}, start_new_session=True)
        try:
            self.assertEqual(kill_marked("r:job-009", 2), [])
            self.assertIsNotNone(p.wait(timeout=5))
            self.assertIsNone(q.poll())
        finally:
            q.kill()
            q.wait()


class TestServer(Case):
    def test_stdio_roundtrip(self):
        proc = subprocess.Popen([sys.executable, str(ROOT / "server.py"), "--dir", str(self.repo), "--opencode", FAKE,
                                 "--state-dir", str(self.state), "--test-command", "true"],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)

        def send(msg):
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def rpc(i, method, params=None):
            send({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}})
            return json.loads(proc.stdout.readline())

        def tool(i, name, args):
            r = rpc(i, "tools/call", {"name": name, "arguments": args})["result"]
            return r, json.loads(r["content"][0]["text"]) if not r.get("isError") else r["content"][0]["text"]

        try:
            init = rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})["result"]
            self.assertEqual(init["serverInfo"]["name"], "opencode-delegate")
            rules = (ROOT / "ocdelegate" / "orchestration.md").read_text()
            self.assertIn(rules, init["instructions"])
            self.assertIn(rules, (ROOT / "commands" / "delegate.md").read_text())
            send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            names = {t["name"] for t in rpc(2, "tools/list")["result"]["tools"]}
            self.assertEqual(names, {"delegate", "await_result", "follow_up", "cancel", "status"})
            _, d = tool(3, "delegate", {"task": "do X"})
            _, a = tool(4, "await_result", {"job_id": d["job_id"], "wait_s": 30})
            self.assertEqual(a["status"], "done")
            self.assertTrue(a["tests"]["passed"])
            r, _ = tool(5, "follow_up", {"job_id": "job-999", "message": "x"})
            self.assertTrue(r["isError"])
            _, d2 = tool(6, "delegate", {"task": "slow [[sleep 6]]"})
            send({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                  "params": {"name": "await_result", "arguments": {"job_id": d2["job_id"], "wait_s": 30}}})
            t0 = time.time()
            _, st = tool(8, "status", {})
            self.assertLess(time.time() - t0, 3)
            self.assertEqual(st["active_job"], d2["job_id"])
            late = json.loads(proc.stdout.readline())
            self.assertEqual(late["id"], 7)
            self.assertEqual(json.loads(late["result"]["content"][0]["text"])["status"], "done")
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()


class TestParser(unittest.TestCase):
    def test_real_opencode_output(self):
        parsed = events.parse_file(ROOT / "tests" / "fixtures" / "opencode-1.19.6-tools.jsonl")
        self.assertEqual(parsed.session_id, "ses_d7914eddfffe2Bw2nhhXpMWqQy")
        self.assertEqual(len(parsed.steps), 3)
        for s in parsed.steps:
            self.assertEqual(s["total"], s["input"] + s["output"] + s["reasoning"] + s["cache_read"] + s["cache_write"])
        self.assertEqual([t["status"] for t in parsed.tools], ["completed", "error"])
        self.assertEqual(parsed.tools[1]["command"], "git commit -am prueba")
        self.assertEqual(parsed.usage()["input"], 24801 + 25010 + 317)

    def test_duplicate_step_counted_once(self):
        line = json.dumps({"type": "step_finish", "sessionID": "s", "part": {
            "id": "p1", "type": "step-finish", "tokens": {"input": 10, "output": 1}, "cost": 0}})
        parsed = events.parse_lines([line, line, "not json"])
        self.assertEqual(len(parsed.steps), 1)
        self.assertEqual(parsed.bad_lines, 1)


if __name__ == "__main__":
    unittest.main()
