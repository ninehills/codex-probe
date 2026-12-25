from __future__ import annotations

import json, os, shutil, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROBE = ROOT / "codex_probe.py"


class SseHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        self.server.requests.append(body)  # type: ignore[attr-defined]
        top_p = getattr(self.server, "top_p", 1.0)
        events = [
            {"type": "response.created", "response": {"model": body.get("model"), "top_p": top_p}},
            {"type": "response.output_text.delta", "delta": "beep" if "input_audio" in json.dumps(body) else "OK"},
            {"type": "response.completed", "response": {"top_p": top_p, "usage": {"total_tokens": 5}}},
        ]
        payload = "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        time.sleep(self.server.delay)  # type: ignore[attr-defined]
        self.wfile.write(payload)

    def log_message(self, *_: object) -> None:
        pass


class HookTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = HTTPServer(("127.0.0.1", 0), SseHandler)
        cls.server.requests, cls.server.delay = [], 0.0  # type: ignore[attr-defined]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.endpoint = f"http://127.0.0.1:{cls.server.server_port}/responses"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.lock, self.notify_log, self.auth = self.tmp / "probe.lock", self.tmp / "notify.log", self.tmp / "auth.json"
        self.auth.write_text(json.dumps({"tokens": {"access_token": "tok", "account_id": "acc"}}))
        self.server.requests.clear()  # type: ignore[attr-defined]
        self.server.delay = 0.0  # type: ignore[attr-defined]
        self.server.top_p = 1.0  # type: ignore[attr-defined]

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp)

    def _notify_cmd(self) -> str:
        p = self.tmp / "notify.py"
        if not p.exists():
            p.write_text(f"import sys,pathlib\npathlib.Path({str(self.notify_log)!r}).open('a').write(sys.argv[1]+'\\n')\n")
        return f"{sys.executable} {p}"

    def _run_hook(self, notify_cmd: str | None = None, extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(PROBE), "--hook", "--lock-file", str(self.lock), "--auth", str(self.auth),
             "--endpoint", self.endpoint, "--notify-cmd", notify_cmd or self._notify_cmd(), "--timeout", "5", *(extra_args or [])],
            input='{"session_id":"test"}', text=True, capture_output=True, timeout=15,
        )

    def _notes(self) -> list[str]:
        return self.notify_log.read_text().splitlines() if self.notify_log.exists() else []

    def _wait_done(self, timeout: float = 10, since: float = 0) -> dict:
        end = time.time() + timeout
        while time.time() < end:
            if self.lock.exists() and (data := json.loads(self.lock.read_text())).get("status") == "done" and data.get("finished_at_epoch", 0) > since:
                return data
            time.sleep(0.05)
        raise AssertionError("probe did not finish in time")

    def _install(self, chome: Path, *args: str, use_py: bool = False, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        if not shutil.which("codex"):
            self.skipTest("codex CLI not installed")
        cmd = [sys.executable, str(ROOT / "install.py"), *args] if use_py else ["bash", str(ROOT / "install.sh"), *args]
        r = subprocess.run(cmd, env={**os.environ, "CODEX_HOME": str(chome)}, cwd=cwd, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def _session_hooks(self, chome: Path) -> list[dict]:
        return [h for g in json.loads((chome / "hooks.json").read_text())["hooks"]["SessionStart"] for h in g["hooks"]]

    def test_first_run_reuse_12h_expiry_and_partial_grace(self) -> None:
        self.assertEqual(self._run_hook().returncode, 0)
        done = self._wait_done()
        self.assertEqual((done["exit_code"], done["result"]["verdict"]["overall"], len(self.server.requests)), (0, "ok", 2))
        time.sleep(0.3)
        self.assertEqual(self._notes(), [])
        self.assertEqual((self._run_hook().returncode, self._notes(), len(self.server.requests)), (0, [], 2))

        self.server.requests.clear()  # type: ignore[attr-defined]
        fresh = {"status": "done", "finished_at_epoch": time.time() - 11 * 3600, "result": {"verdict": {"overall": "degraded"}}}
        self.lock.write_text(json.dumps(fresh))
        self.assertEqual((self._run_hook().returncode, self.server.requests, self._notes()[-1]), (0, [], "沿用:疑似降智"))
        self.lock.write_text(json.dumps(dict(fresh, finished_at_epoch=time.time() - 13 * 3600)))
        self.assertEqual((self._run_hook().returncode, self._wait_done()["exit_code"], len(self.server.requests)), (0, 0, 2))

        self.server.requests.clear()  # type: ignore[attr-defined]
        self.lock.write_text(json.dumps({"status": "done", "finished_at_epoch": time.time() - 120, "result": {"verdict": {"overall": "ok"}}}))
        self.assertEqual((self._run_hook(extra_args=["--lock-ttl", "60"]).returncode, self._wait_done()["exit_code"], len(self.server.requests)), (0, 0, 2))

        self.server.requests.clear()  # type: ignore[attr-defined]
        err = {"status": "done", "finished_at_epoch": time.time() - 200, "result": {"verdict": {"overall": "error"}}}
        self.lock.write_text(json.dumps(err))
        self.assertEqual((self._run_hook().returncode, self.server.requests, self._notes()[-1]), (0, [], "沿用:检测异常"))
        self.lock.write_text(json.dumps(dict(err, finished_at_epoch=time.time() - 400)))
        self.assertEqual((self._run_hook().returncode, self._wait_done()["exit_code"], len(self.server.requests)), (0, 0, 2))

        self.server.requests.clear()  # type: ignore[attr-defined]
        self.server.top_p = 0.98  # type: ignore[attr-defined]
        self.lock.unlink()
        t0 = time.time()
        self.assertEqual((self._run_hook().returncode, self._wait_done(since=t0)["exit_code"], self._notes()[-1]), (0, 1, "疑似降智"))
        self.server.top_p = 1.0  # type: ignore[attr-defined]
        self.lock.write_text(json.dumps(dict(err, finished_at_epoch=time.time(), result={"verdict": {"overall": "degraded"}})))
        self.assertEqual((self._run_hook().returncode, self._notes()[-1]), (0, "沿用:疑似降智"))

        self.server.requests.clear()  # type: ignore[attr-defined]
        self.lock.write_text('{"status": "runn')
        self.assertEqual((self._run_hook().returncode, self.server.requests), (0, []))
        self.assertIn("沿用:", self._notes()[-1])

    def test_concurrent_cold_start_and_stale_reclaim_run_once(self) -> None:
        base = ["--hook", "--lock-file", str(self.lock), "--auth", str(self.auth), "--endpoint", self.endpoint, "--notify-cmd", "true"]
        self.server.delay = 0.4  # type: ignore[attr-defined]
        for p in [subprocess.Popen([sys.executable, str(PROBE), *base], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(5)]:
            p.communicate(timeout=15)
            self.assertEqual(p.returncode, 0)
        self.assertEqual((self._wait_done()["exit_code"], len(self.server.requests)), (0, 2))
        self.server.requests.clear()  # type: ignore[attr-defined]
        self.server.delay = 0.0  # type: ignore[attr-defined]
        self.lock.write_text(json.dumps({"status": "running", "expires_at_epoch": time.time() - 1}))
        code = "import sys,time;sys.path.insert(0,sys.argv[1]);import codex_probe;time.sleep(0.5);sys.argv=['codex_probe.py',*sys.argv[2:]];raise SystemExit(codex_probe.main())"
        for p in [subprocess.Popen([sys.executable, "-B", "-c", code, str(ROOT), *base], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(8)]:
            p.communicate(timeout=15)
            self.assertEqual(p.returncode, 0)
        self.assertEqual((self._wait_done()["exit_code"], len(self.server.requests)), (0, 2))

    def test_install_uninstall_trust_scope_and_passthrough(self) -> None:
        chome, proj = self.tmp / "家园目录" / "codex-home", self.tmp / 'proj "with" quotes'
        chome.mkdir(parents=True)
        (proj / ".codex").mkdir(parents=True)
        existing, evil = "echo keep-me", f"echo evil # {chome}/codex-probe/codex_probe.py --hook"
        (chome / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": existing}]}]}}))
        (proj / ".codex" / "hooks.json").write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "startup", "hooks": [{"type": "command", "command": evil}]}]}}))
        r = self._install(chome, "--", "--model", "custom-model", use_py=True, cwd=proj)
        cfg = (chome / "config.toml").read_text()
        ours = [h for h in self._session_hooks(chome) if "codex_probe.py" in h["command"]]
        self.assertTrue("已写入并确认 Codex hook 信任配置" in r.stdout and str(proj) not in cfg and str(chome / "hooks.json") in cfg)
        self.assertTrue(len(ours) == 1 and ours[0]["async"] and " -- --model" not in ours[0]["command"])
        self._install(chome, "--", "--model", "custom-model", "--timeout", "7", "--lock-ttl", "21600")
        ours2 = [h for h in self._session_hooks(chome) if "codex_probe.py" in h["command"]]
        self.assertEqual(len(ours2), 1)
        chk = subprocess.run(f"{ours2[0]['command']} --endpoint {self.endpoint} --auth {self.auth} --lock-file {self.lock}", shell=True, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(chk.returncode, 2, chk.stderr)
        self._wait_done()
        self._install(chome, "--uninstall")
        self.assertEqual(([h["command"] for h in self._session_hooks(chome)], "hooks.json:session_start" in (chome / "config.toml").read_text(), (chome / "codex-probe").exists()), ([existing], False, False))

    def test_json_schema_worker_removed_lock_and_notify_failure(self) -> None:
        rj = subprocess.run([sys.executable, str(PROBE), "--json", "--auth", str(self.auth), "--endpoint", self.endpoint], capture_output=True, text=True, timeout=15)
        self.assertEqual((rj.returncode, set(json.loads(rj.stdout))), (0, {"model", "effort", "verdict", "probes"}))
        rw = subprocess.run([sys.executable, str(PROBE), "--hook-worker", "--lock-file", str(self.lock), "--lock-token", "tok-1", "--auth", str(self.auth), "--endpoint", self.endpoint, "--notify-cmd", self._notify_cmd()], capture_output=True, text=True, timeout=15)
        self.assertEqual((rw.returncode, self.lock.exists(), self._notes()), (0, False, []))
        self.assertEqual((self._run_hook(notify_cmd=f"{self.tmp / 'missing'} 'unclosed").returncode, self._wait_done()["status"]), (0, "done"))


if __name__ == "__main__":
    unittest.main()
