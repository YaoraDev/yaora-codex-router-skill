"""Subprocess regressions for pool safety. All data lives under a new temporary root."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

LAUNCHER = Path(__file__).with_name("fixture_cli.py")
_FIXTURE_SPEC = importlib.util.spec_from_file_location("yaora_codex_router_fixture_cli", LAUNCHER)
_FIXTURE_MOD = importlib.util.module_from_spec(_FIXTURE_SPEC)
_FIXTURE_SPEC.loader.exec_module(_FIXTURE_MOD)
environment = _FIXTURE_MOD.environment
make_fake_cli = _FIXTURE_MOD.make_fake_cli

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "router.py"
_ROUTER_SPEC = importlib.util.spec_from_file_location("router_safety_under_test", SCRIPT_PATH)
ROUTER = importlib.util.module_from_spec(_ROUTER_SPEC)
_ROUTER_SPEC.loader.exec_module(ROUTER)

FAKE = r'''
import hashlib, json, os, pathlib, subprocess, sys, time
root = pathlib.Path(os.environ["FAKE_ROOT"])
args = sys.argv[1:]
if os.environ.get("TRACE_ENV"):
    stage = "probe" if "--help" in args else pathlib.Path(sys.argv[0]).stem
    with (root / "env-check").open("a") as log:
        log.write(json.dumps([stage, "A_SRC" in os.environ, "B_SRC" in os.environ,
                              os.environ.get("KEY") == "mock-A", os.environ.get("KEY") == "mock-B"])+"\n")
if os.environ.get("CHECK_ENV"):
    if any(k in os.environ for k in ("OTHER_SRC", "SHARED_SRC")):
        (root / "unexpected-source").touch()
    if os.environ.get("NATIVE_AUTH") != "native-fixture":
        sys.exit(19)
    if "--version" in args:
        print(os.environ.get("REPLAY", "fake"))
        sys.exit()
if "--version" in args:
    if os.environ.get("FAKE_PROBE_SLEEP"):
        print("partial-version-before-timeout", flush=True)
        time.sleep(float(os.environ["FAKE_PROBE_SLEEP"]))
    if os.environ.get("FAKE_PROBE_FAIL"):
        print("version error detail", file=sys.stderr)
        sys.exit(2)
    print("fake")
    sys.exit()
if "--help" in args:
    if os.environ.get("FAKE_PROBE_SLEEP"):
        print("--json --session-id --permission-mode --approval-policy", flush=True)
        time.sleep(float(os.environ["FAKE_PROBE_SLEEP"]))
    if os.environ.get("FAKE_PROBE_FAIL"):
        print("--json --session-id", file=sys.stderr)
        sys.exit(2)
    print("--json --permission-mode --approval-policy --session-id")
    sys.exit()
model = args[args.index("--model")+1] if "--model" in args else "default"
with (root / "calls").open("a") as log:
    log.write(json.dumps([pathlib.Path(sys.argv[0]).stem, args])+"\n")
if os.environ.get("HOLD"):
    (root / ("started-" + str(os.getpid()))).touch()
    deadline = time.monotonic()+20
    while not (root / "release").exists() and time.monotonic() < deadline:
        time.sleep(.025)
if "INJECTED" in os.environ:
    value = os.environ["INJECTED"]
    if os.environ.get("FAIL_WITH_SENTINEL"):
        esc_ascii = json.dumps(value)[1:-1]
        esc_upper = esc_ascii.replace("\\u96ea", "\\u96EA")
        # Place sentinel right across a >2000 char stderr boundary as well as JSON error
        pad = "x" * 1995
        print(f"prefix {esc_ascii} {value} {esc_upper} " + pad + value + " tail", file=sys.stderr)
        print(json.dumps({"type":"thread.started","thread_id":"fail-sid"}))
        print(json.dumps({"type":"turn.failed","error":{"message": f"escaped={esc_ascii} upper={esc_upper} raw={value}"}}))
        sys.exit(1)
    print(value, file=sys.stderr)
    sid = os.environ.get("CUSTOM_SID", "ok")
    if os.environ.get("FAIL"):
        print(json.dumps({"type":"thread.started","thread_id":sid}))
        print(json.dumps({"type":"turn.failed","error":{"message":os.environ["FAIL"]}}))
        sys.exit(1)
    print(json.dumps({"type":"thread.started","thread_id":sid}))
    print(json.dumps({"type":"item.completed","item":{"type":"agent_message",
        "text":hashlib.sha256(value.encode()).hexdigest()+" "+value}}))
    sys.exit()
if model == "hang":
    print(json.dumps({"type":"turn.failed","error":{"message":"HTTP 429 Too Many Requests"}}), flush=True)
    child = subprocess.Popen([sys.executable, "-c",
        "import time,pathlib; time.sleep(2); pathlib.Path('leaked').touch(); time.sleep(3)"])
    (root / "child").write_text(str(child.pid))
    sys.exit()
if model == "write":
    (root / "write-marker").touch()
if model in ("first", "write") and os.environ.get("FAIL"):
    print(json.dumps({"type":"thread.started","thread_id":os.environ.get("CUSTOM_SID", "ok")}))
    print(json.dumps({"type":"turn.failed","error":{"message":os.environ["FAIL"]}}))
    sys.exit(1)
sid = os.environ.get("CUSTOM_SID", "ok")
runner_stem = pathlib.Path(sys.argv[0]).stem
if os.environ.get("BAD_ITEM"):
    print(json.dumps({"type":"thread.started","thread_id":sid}))
    for malformed in ("malformed", [1], 17, True, None):
        print(json.dumps({"type":"item.completed","item":malformed}))
    print("diagnostic", file=sys.stderr)
    if os.environ["BAD_ITEM"] == "only":
        sys.exit()
if runner_stem == "dsh" and os.environ.get("TRACE_ENV"):
    print(json.dumps({"type":"final","sessionId":sid,"text":"done"}))
elif runner_stem == "workbuddy":
    print(json.dumps({"type":"result","subtype":"success","session_id":sid,"result":"done","is_error":False}))
elif runner_stem == "claude":
    print(json.dumps({"type":"result","subtype":"success","session_id":sid,"result":"done","is_error":False}))
elif runner_stem == "kimi":
    print(json.dumps({"role":"assistant","content":"done"}))
    print(json.dumps({"type":"session.resume_hint","session_id":sid}))
else:
    print(json.dumps({"type":"thread.started","thread_id":sid}))
    print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"done"}}))
'''


class SafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "state"
        self.config = self.home / "config.json"
        self.env = environment(self.root, self.home)
        binary = self.root / "bin"
        binary.mkdir()
        for runner in ("codex", "workbuddy", "dsh", "claude", "kimi"):
            self.env[f"YAORA_CODEX_ROUTER_{runner.upper()}_BIN"] = str(make_fake_cli(binary, runner, FAKE))

    def start(self, *args, **env):
        return subprocess.Popen(
            [sys.executable, "-B", str(LAUNCHER), *args], cwd=self.root, env={**self.env, **env},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf8",
        )

    def finish(self, proc, code=0):
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, code, out + err)
        self.assertEqual(err, "")
        return json.loads(out)

    def cli(self, *args, code=0, **env):
        return self.finish(self.start(*args, "--json", **env), code)

    def add(self, name, *opts):
        return self.cli("pool", "add", name, "--runner", "codex", "--model", name, *opts)

    def pool(self, *args, **env):
        return self.cli("run", "--pool", "--prompt", "fixture", "--mode", "read", *args, **env)

    def calls(self):
        p = self.root / "calls"
        return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []

    def test_explicit_and_automatic_eligibility(self):
        for name, options in (("private", ["--privacy", "public_only"]), ("disabled", ["--disabled"]),
                              ("expired", ["--expires", "2000-01-01"]), ("marked", [])):
            self.add(name, *options)
            if name == "marked":
                self.cli("pool", "mark", name, "--status", "exhausted")
            self.cli("run", "--slot", name, "--prompt", "x", code=1)
        self.pool(code=14)
        self.assertFalse(self.calls())
        self.assertFalse((self.home / "runs").exists())
        self.cli("run", "--slot", "private", "--prompt", "x", "--privacy", "public")
        self.assertEqual(len(self.calls()), 1)

    def test_onboarded_runner_must_be_enabled(self):
        self.add("first")
        self.cli("onboard", "--enable", "workbuddy")
        self.pool(code=14)
        self.cli("run", "--slot", "first", "--prompt", "x", code=1)
        self.assertFalse(self.calls())

    def test_env_secrets_and_old_config(self):
        sentinel = 'fake-S3cr3t-"雪-998'
        for args in (("add", "bad", "--runner", "codex"), ("update", "first")):
            if args[0] == "update":
                self.add("first", "--env", "INJECTED=@SOURCE")
            proc = self.start("pool", *args, "--env", "INJECTED="+sentinel, "--json")
            out, err = proc.communicate(timeout=10)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn(sentinel, out+err)
            self.assertNotIn("S3cr3t", out+err)
        self.pool(code=1)
        self.assertFalse(self.calls())
        self.cli("pool", "update", "first", "--env", "INJECTED=@REPLACEMENT")
        result = self.pool(REPLACEMENT=sentinel)
        self.assertIn(hashlib.sha256(sentinel.encode()).hexdigest(), result["response"])
        for obj in (result, self.pool("--dry-run", REPLACEMENT=sentinel), self.cli("pool", "next"),
                    self.cli("pool", "status")):
            self.assertNotIn("S3cr3t", json.dumps(obj))
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"S3cr3t", path.read_bytes())
        cfg = json.loads(self.config.read_text(encoding="utf8"))
        slot = cfg["pool"]["slots"][0]
        slot.pop("env_refs")
        slot["env"] = {"INJECTED": sentinel}
        slot["state"]["last_error"] = sentinel
        self.config.write_text(json.dumps(cfg), encoding="utf8")
        for args in (("pool", "status"), ("pool", "policy", "--auto-fallback", "off"),
                     ("run", "--slot", "first", "--prompt", "x")):
            self.assertNotIn("S3cr3t", json.dumps(self.cli(*args, code=1)))
        migrated = self.cli("pool", "migrate-env")
        self.assertNotIn("S3cr3t", json.dumps(migrated)+self.config.read_text(encoding="utf8"))
        self.assertFalse(migrated["slots"][0]["enabled"])
        self.cli("pool", "update", "first", "--enable")
        self.pool(INJECTED=sentinel)

    def test_isolate_sources_across_slots_direct_runs_and_probes(self):
        self.add("other", "--disabled", "--env", "UNUSED=@OTHER_SRC")
        self.add("first", "--env", "INJECTED=@SHARED_SRC")
        self.add("second", "--env", "INJECTED=@SHARED_SRC")
        other = 'fixture-other-雪"456'
        shared = "fixture-shared-789"
        env = dict(CHECK_ENV="1", NATIVE_AUTH="native-fixture", OTHER_SRC=other, SHARED_SRC=shared)
        # Replay via a separate fixture channel even after source inheritance is blocked.
        scan = self.cli("onboard", "--scan", REPLAY=other, **env)
        self.assertEqual(scan["detected_runners"]["codex"]["version"], "***")
        self.assertTrue(scan["detected_runners"]["dsh"]["capabilities"]["json"])
        for name in ("first", "second"):
            result = self.cli("run", "--slot", name, "--prompt", "inspect", **env)
            self.assertIn(hashlib.sha256(shared.encode()).hexdigest(), result["response"])
            self.assertNotIn(shared, str(result))
        direct = self.cli("run", "--runner", "codex", "--prompt", "inspect", CUSTOM_SID=other, **env)
        self.assertIsNone(direct["resume_command"])
        self.assertFalse((self.root / "unexpected-source").exists())
        failure = self.cli("run", "--slot", "first", "--prompt", other, FAIL=other,
                           CUSTOM_SID=other, code=1, **env)
        self.assertIn("***", failure["error"])
        self.assertIsNone(failure["resume_command"])
        preview = self.cli("run", "--slot", "first", "--prompt", "inspect", "--dry-run",
                           "--model", other, "--session", other, **env)
        for obj in (failure, direct, preview, scan):
            self.assertNotIn("fixture-other-", str(obj))
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"fixture-other-", path.read_bytes())
                self.assertNotIn(shared.encode(), path.read_bytes())

    def test_sensitive_source_cannot_be_forwarded_as_plain(self):
        self.add("other", "--env", "INJECTED=@OTHER_SRC")
        source = "other_src" if os.name == "nt" else "OTHER_SRC"
        self.add("alias", "--plain-env", "FLAG=@" + source)
        failed = self.cli("run", "--slot", "alias", "--prompt", "inspect", code=1, OTHER_SRC="fixture")
        self.assertIn("--plain-env", failed["error"])
        self.assertFalse(self.calls())

    def test_packaged_entry_hints(self):
        parser = ROUTER.build_parser()
        self.assertIn(" scripts/router.py", parser.prog)
        help_text, err = self.start("--help").communicate(timeout=15)
        self.assertFalse(err)
        # The fixture masks PATH, so the child's launcher can differ from the parent's.
        entry, separator, _ = help_text.splitlines()[0].removeprefix("usage: ").partition(" scripts/router.py")
        self.assertTrue(separator)
        self.assertIn(entry, ("py -3", "python", "python3"))
        entry += separator
        table, err = self.start("pool", "status", "--table").communicate(timeout=15)
        self.assertFalse(err)
        self.assertIn(entry + " pool add", table)
        parser.parse_args(table.split(entry + " ", 1)[1].rstrip().removesuffix(")").split())
        hint = self.cli("run", "--prompt", "inspect", code=10)["how_to_onboard"]
        self.assertTrue(hint.startswith(entry + " onboard "))
        parser.parse_args(hint.removeprefix(entry).split())

    def test_json_parse_errors(self):
        for args in ((), ("run",), ("run", "--prompt", "x", "--unknown"),
                     ("run", "--prompt", "x", "--timeout", "no"),
                     ("run", "--prompt", "x", "--mode", "bad"),
                     ("run", "--prompt", "x", "--timeout", "0"),
                     ("pool", "add", "a", "--runner", "codex", "--privacy", "bad")):
            obj = self.cli(*args, code=2)
            self.assertEqual((obj["status"], obj["contract_version"]), ("ERROR", 1))
        self.assertEqual(self.cli("run", "--prompt", "--json", "x", code=2)["status"], "ERROR")
        self.assertFalse(self.calls())

    def test_profiles_and_model_override(self):
        for args in (("pool", "add", "bad", "--runner", "workbuddy"),
                     ("run", "--runner", "workbuddy", "--prompt", "x")):
            self.assertIn("--profile", self.cli(*args, "--profile", "bad", code=1)["error"])
        self.add("first", "--profile", "test")
        self.cli("pool", "update", "first", "--runner", "workbuddy", code=1)
        self.cli("pool", "update", "first", "--extra-arg=--model=wrong", code=1)
        self.assertFalse(self.calls())
        r = self.pool("--model", "override")
        self.assertEqual(r["attempts"][0]["model"], "override")
        argv = self.calls()[0][1]
        self.assertEqual(argv[argv.index("--profile")+1], "test")
        self.assertEqual(argv[argv.index("--model")+1], "override")

    def test_default_model_and_explicit_attempt(self):
        self.cli("pool", "add", "test", "--runner", "codex")
        result = self.cli("run", "--slot", "test", "--prompt", "x")
        self.assertIsNone(result["model"])
        self.assertIsNone(result["attempts"][0]["model"])
        self.assertNotIn("--model", self.calls()[0][1])
        self.assertEqual(json.loads(Path(result["result_path"]).read_text(encoding="utf8"))["attempts"],
                         result["attempts"])

    def test_exact_signals_and_argv(self):
        self.add("first", "--priority", "1")
        self.add("second")
        for error in ("line 429", "429 files", "HTTP 503 service unavailable", "HTTP 502",
                      "timeout after HTTP 429", "credit balance", "not a rate limit", "402 tests"):
            result = self.pool(FAIL=error, code=1)
            self.assertEqual(len(result["attempts"]), 1)
            self.assertIsNone(result["attempts"][0]["failure_kind"])
            self.assertEqual(result["attempts"][0]["slot_status_after"], "ready")
        for message, kind in (("HTTP 429 Too Many Requests", "rate_limit"), ("HTTP 402", "quota")):
            result = self.pool(FAIL=message)
            self.assertEqual(len(result["attempts"]), 2)
            self.assertEqual(result["attempts"][0]["failure_kind"], kind)
            for attempt, (runner, argv) in zip(result["attempts"], self.calls()[-2:]):
                self.assertEqual(attempt["runner"], runner)
                self.assertEqual(attempt["model"], argv[argv.index("--model")+1])
                self.assertEqual(attempt["slot"], attempt["model"])
            self.cli("pool", "reset", "first")

    def test_write_failure_has_no_replay(self):
        self.add("write", "--priority", "1")
        self.add("second")
        r = self.cli("run", "--pool", "--prompt", "x", FAIL="HTTP 402", code=1)
        self.assertTrue((self.root / "write-marker").exists())
        self.assertEqual(len(r["attempts"]), 1)
        self.assertEqual(len(self.calls()), 1)

    def test_timeout_kills_pipe_holder_after_leader_exit(self):
        self.add("hang", "--priority", "1")
        self.add("second")
        start = time.monotonic()
        result = self.pool("--timeout", "1", code=124)
        self.assertLess(time.monotonic()-start, 4)
        self.assertEqual(result["exit_code"], 124)
        self.assertTrue((self.root / "child").is_file())
        self.assertIsNone(result["attempts"][0]["failure_kind"])
        self.assertEqual(len(self.calls()), 1)
        time.sleep(2.1)
        self.assertFalse((self.root / "leaked").exists())
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            pid = int((self.root / "child").read_text())
            handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if handle:
                try:
                    self.assertEqual(kernel.WaitForSingleObject(handle, 0), 0)
                finally:
                    kernel.CloseHandle(handle)
            else:
                self.assertEqual(ctypes.get_last_error(), 87)  # PID no longer exists


    def held(self, count=1, **env):
        procs = [self.start("run", "--pool", "--mode", "read", "--prompt", "x", "--json",
                            HOLD="1", **env) for _ in range(count)]
        def _cleanup_held():
            (self.root / "release").touch()
            for proc in procs:
                if proc.poll() is None:
                    try:
                        proc.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2)
        self.addCleanup(_cleanup_held)
        end = time.monotonic() + 15
        while time.monotonic() < end and len(list(self.root.glob("started-*"))) < count:
            time.sleep(.025)
        self.assertEqual(len(list(self.root.glob("started-*"))), count)
        return procs

    def test_concurrent_counts_and_policy_edits(self):
        self.add("first")
        cfg = json.loads(self.config.read_text(encoding="utf8"))
        del cfg["pool"]["slots"][0]["slot_id"]
        self.config.write_text(json.dumps(cfg), encoding="utf8")
        procs = self.held(5)
        self.cli("pool", "update", "first", "--note", "keep", "--privacy", "public_only")
        self.cli("pool", "policy", "--auto-fallback", "off")
        (self.root / "release").touch()
        for proc in procs:
            self.finish(proc)
        status = self.cli("pool", "status")
        self.assertFalse(status["auto_fallback"])
        slot = status["slots"][0]
        self.assertEqual((slot["note"], slot["privacy"]), ("keep", "public_only"))
        self.assertEqual(slot["state"]["success_count"], 5)

    def test_no_settlement_on_recreated_name(self):
        self.add("first")
        proc, = self.held()
        self.cli("pool", "remove", "first")
        self.add("first")
        (self.root / "release").touch()
        result = self.finish(proc)
        self.assertFalse(result["attempts"][0]["ledger_updated"])
        self.assertEqual(self.cli("pool", "status")["slots"][0]["state"]["success_count"], 0)

    def check_source_retention(self, *change):
        self.add("first", "--priority", "1", "--env", "KEY=@A_SRC")
        self.cli("pool", "add", "second", "--runner", "dsh", "--priority", "2", "--env", "KEY=@B_SRC")
        proc, = self.held(FAIL="HTTP 429", TRACE_ENV="1", A_SRC="mock-A", B_SRC="mock-B")
        self.cli("pool", *change)
        (self.root / "release").touch()
        result = self.finish(proc)
        self.assertEqual([a["slot"] for a in result["attempts"]], ["first", "second"])
        # Read presence flags written directly by the child, outside router redaction.
        observed = [json.loads(line) for line in (self.root / "env-check").read_text().splitlines()]
        self.assertEqual(observed, [
            ["codex", False, False, True, False],
            ["probe", False, False, False, False],
            ["dsh", False, False, False, True],
        ])

    def test_fallback_after_slot_removal(self):
        self.check_source_retention("remove", "first")

    def test_fallback_after_last_mapping_cleared(self):
        self.check_source_retention("update", "first", "--clear-env")

    def test_invalid_selection_never_echoes_secret(self):
        self.add("first", "--env", "KEY=@A_SRC")
        value = "mock-misplaced-credential"
        for flag, code in (("--runner", 2), ("--slot", 1)):
            for fmt in ([], ["--json"]):
                with self.subTest(flag=flag, fmt=fmt):
                    proc = self.start("run", flag, value, "--prompt", "inspect", *fmt, A_SRC=value)
                    out, err = proc.communicate(timeout=15)
                    self.assertEqual(proc.returncode, code)
                    self.assertNotIn(value, out + err)
                    self.assertTrue(json.loads(out)["error"] if fmt else err)
        self.assertFalse(self.calls())

    def test_non_object_completed_item(self):
        for kind, code in (("mixed", 0), ("only", 1)):
            with self.subTest(kind=kind):
                result = self.cli("run", "--runner", "codex", "--prompt", "inspect",
                                  BAD_ITEM=kind, code=code)
                self.assertEqual(result["status"], "failed" if code else "completed")
                self.assertEqual(result["response"], "" if code else "done")
                self.assertIn("malformed", Path(result["events_path"]).read_text(encoding="utf8"))
                self.assertIn("diagnostic", Path(result["stderr_path"]).read_text(encoding="utf8"))
                self.assertTrue(Path(result["output_path"]).is_file())
                self.assertEqual(json.loads(Path(result["result_path"]).read_text(encoding="utf8"))["status"],
                                 result["status"])

    def test_recheck_policy_before_retry(self):
        self.add("first", "--priority", "1")
        self.add("second")
        proc, = self.held(FAIL="HTTP 429")
        self.cli("pool", "policy", "--auto-fallback", "off")
        (self.root / "release").touch()
        self.assertEqual(len(self.finish(proc, 1)["attempts"]), 1)
        self.assertEqual(len(self.calls()), 1)

    def test_recheck_privacy_before_retry(self):
        self.add("first", "--priority", "1")
        self.add("second")
        proc, = self.held(FAIL="HTTP 402")
        self.cli("pool", "update", "second", "--privacy", "public_only")
        (self.root / "release").touch()
        self.assertEqual(len(self.finish(proc, 1)["attempts"]), 1)
        self.assertEqual(len(self.calls()), 1)

    def test_failed_cli_json_escaped_and_non_ascii_sentinel_scrubbed(self):
        sentinel = 'fake-S3cr3t-"雪-998'
        esc_ascii = json.dumps(sentinel)[1:-1]
        esc_upper = esc_ascii.replace("\\u96ea", "\\u96EA")
        self.add("first", "--env", "INJECTED=@REPLACEMENT")
        proc = self.start(
            "run", "--slot", "first", "--mode", "read",
            "--prompt", f"check {esc_ascii} and {esc_upper}", "--json",
            REPLACEMENT=sentinel, FAIL_WITH_SENTINEL="1",
        )
        result = self.finish(proc, code=1)
        self.assertEqual(result["status"], "failed")
        serialized = json.dumps(result, ensure_ascii=False)
        for token in (sentinel, esc_ascii, esc_upper, "S3cr3t", "998"):
            self.assertNotIn(token, serialized)
        for path in self.home.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                for token in (sentinel, esc_ascii, esc_upper, "S3cr3t"):
                    self.assertNotIn(token, text, msg=f"Leaked {token!r} in {path}")

    def test_short_plain_env_vs_short_sensitive_env(self):
        # Sensitive-looking names must be rejected by --plain-env with exit code 2.
        for bad in ("OPENAI_API_KEY=@MY_KEY", "CUSTOM_FLAG=@API_TOKEN", "MY_SECRET=@VAL"):
            self.cli("pool", "add", "bad-plain", "--runner", "codex", "--plain-env", bad, code=2)

        # Ordinary short values ("1", "quota") via --plain-env must not corrupt session_id, resume, or classification.
        self.add("plain-ok", "--priority", "1", "--plain-env", "CUSTOM_FLAG=@ONE")
        res_ok = self.cli("run", "--slot", "plain-ok", "--mode", "read", "--prompt", "hi", ONE="1", CUSTOM_SID="th-ok-1")
        self.assertEqual(res_ok["session_id"], "th-ok-1")
        self.assertIn("th-ok-1", res_ok["resume_command"])
        self.assertEqual(res_ok["environment_overrides"]["CUSTOM_FLAG"], "@ONE")

        self.cli("pool", "remove", "plain-ok")

        # Sensitive short secrets ("1", "quota") via --env MUST still be scrubbed AND keep internal classification working.
        self.add("first", "--priority", "1", "--env", "INJECTED=@SHORT_QUOTA")
        self.add("second", "--priority", "2")
        res_fb = self.pool(SHORT_QUOTA="quota", FAIL="insufficient_quota: out of credits", CUSTOM_SID="th-quota")
        self.assertEqual(res_fb["status"], "completed")
        self.assertEqual(res_fb["slot"], "second")
        self.assertEqual(res_fb["attempts"][0]["failure_kind"], "quota")
        first_res = json.loads(Path(res_fb["attempts"][0]["result_path"]).read_text(encoding="utf-8"))
        self.assertNotIn("quota", first_res["error"])
        self.assertNotIn("quota", first_res["session_id"])
        self.assertIsNone(first_res["resume_command"])

        self.add("short-one", "--priority", "3", "--env", "INJECTED=@SHORT_ONE")
        res_one = self.cli("run", "--slot", "short-one", "--mode", "read", "--prompt", "step 1", SHORT_ONE="1", CUSTOM_SID="th-1")
        self.assertEqual(res_one["status"], "completed")
        self.assertTrue(Path(res_one["result_path"]).is_file())
        self.assertTrue(Path(res_one["output_path"]).is_file())
        self.assertNotIn("1", res_one["session_id"])
        self.assertIsNone(res_one["resume_command"])
        self.assertNotIn("1", Path(res_one["stderr_path"]).read_text(encoding="utf-8"))

    def test_default_pool_with_session_exits_2(self):
        self.cli("onboard", "--enable", "codex", "--default-runner", "pool")
        self.add("first")
        err_json = self.cli("run", "--session", "sid-123", "--prompt", "continue", code=2)
        self.assertEqual(err_json["status"], "ERROR")
        self.assertEqual(err_json["contract_version"], 1)
        self.assertIn("--runner", err_json["error"])
        self.assertIn("--slot", err_json["error"])
        proc = self.start("run", "--session", "sid-123", "--prompt", "continue")
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(out, "")
        self.assertIn("--slot", err)
        self.assertFalse(self.calls())

    def test_lock_timeout_and_settlement_failure_preserves_result(self):
        self.add("first")
        lock_file = self.home / "config.lock"
        # Hold config.lock from a separate child process so bounded retry times out.
        holder_code = (
            "import os, pathlib, sys, time\n"
            "p = pathlib.Path(sys.argv[1]); r = pathlib.Path(sys.argv[2]); stop = pathlib.Path(sys.argv[3])\n"
            "p.parent.mkdir(parents=True, exist_ok=True)\n"
            "with p.open('a+b') as h:\n"
            "    if os.name == 'nt':\n"
            "        import msvcrt; h.seek(0); msvcrt.locking(h.fileno(), msvcrt.LK_NBLCK, 1)\n"
            "    else:\n"
            "        import fcntl; fcntl.flock(h, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    r.touch()\n"
            "    deadline = time.monotonic() + 10\n"
            "    while not stop.exists() and time.monotonic() < deadline:\n"
            "        time.sleep(0.02)\n"
        )
        ready_flag = self.root / "lock-held"
        stop_flag = self.root / "lock-stop"
        holder = subprocess.Popen([sys.executable, "-B", "-c", holder_code, str(lock_file), str(ready_flag), str(stop_flag)])
        try:
            end = time.monotonic() + 5
            while not ready_flag.exists() and time.monotonic() < end:
                time.sleep(0.02)
            self.assertTrue(ready_flag.exists())
            start = time.monotonic()
            with self.assertRaises(ROUTER.RouterError) as cm:
                with ROUTER.config_lock(self.home, timeout=0.15):
                    pass
            self.assertLess(time.monotonic() - start, 3.0)
            self.assertIn("Timed out acquiring config lock", str(cm.exception))

            # Settlement failure during settle_attempt must preserve real execution result & paths.
            slot = ROUTER.normalize_slot(json.loads(self.config.read_text(encoding="utf-8"))["pool"]["slots"][0])
            fake_result = {
                "status": "completed", "exit_code": 0, "runner": "codex", "model": "first",
                "profile": None, "result_path": str(self.root / "fake-result.json"),
                "output_path": str(self.root / "fake-output.md"), "events_path": str(self.root / "fake-events.jsonl"),
                "response": "done", "session_id": "ok", "error": None, "elapsed_seconds": 0.1,
            }
            with mock.patch.object(ROUTER, "CONFIG_LOCK_TIMEOUT", 0.15):
                attempt = ROUTER.settle_attempt(self.home, slot, fake_result, failure_kind=None)
            self.assertFalse(attempt["ledger_updated"])
            self.assertIn("Timed out acquiring config lock", attempt["settlement_error"])
            self.assertEqual(attempt["result_path"], fake_result["result_path"])
        finally:
            stop_flag.touch()
            holder.wait(timeout=5)

    def test_probe_timeout_124_and_nonzero_do_not_misreport(self):
        fake_timeout = subprocess.CompletedProcess(["fake"], 124, "--json --session-id", "Timeout expired after 10s")
        with mock.patch.object(ROUTER, "run_process", return_value=fake_timeout):
            ver = ROUTER.probe_version("fake-bin")
            self.assertIsNone(ver["version"])
            self.assertIn("124", ver["probe_error"])
            caps = ROUTER.probe_dsh_capabilities("fake-dsh", profile="custom")
            self.assertFalse(caps["json"])
            self.assertFalse(caps["resume"])
            self.assertFalse(caps["permission_flag"])
            self.assertFalse(caps["approval_flag"])
            self.assertIn("custom", caps["probe_error"])
            self.assertIn("124", caps["probe_error"])

        # Real subprocess scan with failing --version / --help must not report error text or flags.
        scan_ok = self.cli("onboard", "--scan")
        self.assertEqual(scan_ok["detected_runners"]["codex"]["version"], "fake")
        self.assertTrue(scan_ok["detected_runners"]["dsh"]["capabilities"]["json"])

        scan_fail = self.cli("onboard", "--scan", FAKE_PROBE_FAIL="1")
        self.assertIsNone(scan_fail["detected_runners"]["codex"]["version"])
        self.assertIn("exited 2", scan_fail["detected_runners"]["codex"]["probe_error"])
        self.assertFalse(scan_fail["detected_runners"]["dsh"]["capabilities"]["json"])
        self.assertIn("exited 2", scan_fail["detected_runners"]["dsh"]["probe_error"])

    def test_role_does_not_override_explicit_slot_or_pool(self):
        self.cli("onboard", "--enable", "claude,codex,kimi")
        self.cli("config", "--set-role", "review=claude")
        self.cli("config", "--set-role", "critique=host")
        self.add("cx-slot", "--priority", "10")
        self.cli("pool", "add", "km-slot", "--runner", "kimi", "--priority", "5")

        res_slot = self.cli("run", "--role", "review", "--slot", "cx-slot", "--prompt", "review code")
        self.assertEqual(res_slot["status"], "completed")
        self.assertEqual(res_slot["slot"], "cx-slot")
        self.assertEqual(res_slot["runner"], "codex")
        self.assertEqual(res_slot["mode"], "read")
        self.assertEqual(res_slot["role"], "review")

        res_pool = self.cli("run", "--role", "critique", "--pool", "--prompt", "critique plan")
        self.assertEqual(res_pool["status"], "completed")
        self.assertEqual(res_pool["slot"], "cx-slot")
        self.assertEqual(res_pool["runner"], "codex")
        self.assertEqual(res_pool["mode"], "read")

        # Role read mode must still block read-only-unsupported explicit slot (kimi).
        err = self.cli("run", "--role", "review", "--slot", "km-slot", "--prompt", "review code", code=1)
        self.assertIn("read-only", err["error"])

    def test_interrupt_cleanup_and_windows_job_checks(self):
        # Simulate KeyboardInterrupt during communicate() and verify child & grandchild die and pipes close.
        child_pid_file = self.root / "int-child-pid"
        leaked_file = self.root / "int-leaked"
        script = (
            "import pathlib, subprocess, sys, time\n"
            f"c = subprocess.Popen([sys.executable, '-c', \"import time, pathlib; time.sleep(1.5); pathlib.Path({str(leaked_file)!r}).touch(); time.sleep(3)\"])\n"
            f"pathlib.Path({str(child_pid_file)!r}).write_text(str(c.pid))\n"
            "time.sleep(5)\n"
        )
        orig_popen = subprocess.Popen
        created = []

        class InterruptPopen(orig_popen):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                created.append(self)

            def communicate(self, *a, **kw):
                deadline = time.monotonic() + 5
                while not child_pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                raise KeyboardInterrupt("simulated ctrl-c")

        with mock.patch.object(ROUTER.subprocess, "Popen", InterruptPopen):
            with self.assertRaises(KeyboardInterrupt):
                ROUTER.run_process([sys.executable, "-B", "-c", script], timeout=10)
        self.assertEqual(len(created), 1)
        proc = created[0]
        self.assertIsNotNone(proc.poll())
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                self.assertTrue(stream.closed)
        time.sleep(1.7)
        self.assertFalse(leaked_file.exists())

        if os.name == "nt":
            # Verify WindowsJob sets KILL_ON_JOB_CLOSE: closing the job handle terminates assigned child.
            job_kill = ROUTER.WindowsJob()
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", "import time; time.sleep(30)"],
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000004,
            )
            try:
                job_kill.start(child)
                self.assertIsNone(child.poll())
                job_kill.close_job()
                child.wait(timeout=3)
                self.assertIsNotNone(child.poll())
            finally:
                job_kill.close_job()
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=2)

            # Verify WindowsJob.start skips non-suspended thread (prev==0) and raises if none resumed.
            job = ROUTER.WindowsJob()
            try:
                fake_proc = types.SimpleNamespace(_handle=1, pid=4242)
                calls = []
                def fake_first(snap, entry):
                    entry[2] = 100
                    entry[3] = 4242
                    return 1
                with mock.patch.object(job, "assign", return_value=1), \
                     mock.patch.object(job, "snapshot", return_value=99), \
                     mock.patch.object(job, "first", side_effect=fake_first), \
                     mock.patch.object(job, "next", return_value=0), \
                     mock.patch.object(job, "open_thread", return_value=77), \
                     mock.patch.object(job, "resume", side_effect=lambda h: (calls.append(h), 0)[1]), \
                     mock.patch.object(job, "close", return_value=1):
                    with self.assertRaises(OSError):
                        job.start(fake_proc)
                self.assertEqual(calls, [77])
            finally:
                job.close_job()

    def test_pool_status_and_table_match_enabled_and_profile(self):
        self.add("cx-disabled-runner", "--priority", "10")
        self.cli("pool", "add", "wb-ok", "--runner", "workbuddy", "--priority", "20")
        self.cli("pool", "add", "wb-bad-prof", "--runner", "workbuddy", "--priority", "30")
        # Inject an unsupported profile into wb-bad-prof directly (simulating hand-edited or legacy config).
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        for slot in cfg["pool"]["slots"]:
            if slot["name"] == "wb-bad-prof":
                slot["profile"] = "unsupported"
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        self.cli("onboard", "--enable", "workbuddy")

        status = self.cli("pool", "status")
        self.assertEqual(status["contract_version"], 1)
        self.assertEqual(status["total_slots"], 3)
        self.assertEqual(status["ready_slots"], 1)
        by_name = {s["name"]: s for s in status["slots"]}
        self.assertEqual(by_name["cx-disabled-runner"]["effective_status"], "runner-off")
        self.assertFalse(by_name["cx-disabled-runner"]["runner_enabled"])
        self.assertEqual(by_name["wb-bad-prof"]["effective_status"], "bad-profile")
        self.assertFalse(by_name["wb-bad-prof"]["profile_supported"])
        self.assertEqual(by_name["wb-ok"]["effective_status"], "ready")

        table_proc = self.start("pool", "status", "--table")
        table_out, table_err = table_proc.communicate(timeout=10)
        self.assertEqual(table_proc.returncode, 0, table_err)
        self.assertIn("1/3 ready", table_out)
        self.assertIn("runner-off", table_out)
        self.assertIn("bad-profile", table_out)

    def test_legacy_env_refs_null_or_malformed(self):
        self.add("first")
        sentinel = "legacy-secret-xyz-777"
        # Case 1: env_refs is null alongside legacy env -> safely migrate via pool migrate-env.
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        cfg["pool"]["slots"][0]["env"] = {"API_KEY": sentinel}
        cfg["pool"]["slots"][0]["env_refs"] = None
        self.config.write_text(json.dumps(cfg), encoding="utf-8")

        blocked = self.cli("pool", "status", code=1)
        self.assertNotIn(sentinel, json.dumps(blocked))
        self.assertNotIn("Traceback", json.dumps(blocked))

        migrated = self.cli("pool", "migrate-env")
        self.assertEqual(migrated["contract_version"], 1)
        self.assertFalse(migrated["slots"][0]["enabled"])
        self.assertNotIn(sentinel, self.config.read_text(encoding="utf-8"))
        cfg_after = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(cfg_after["pool"]["slots"][0]["env_refs"], {"API_KEY": "API_KEY"})

        # Case 2: malformed env_refs (list) alongside legacy env -> refuse cleanly, preserve original file, no traceback/leak.
        cfg["pool"]["slots"][0]["env"] = {"API_KEY": sentinel}
        cfg["pool"]["slots"][0]["env_refs"] = ["malformed"]
        raw_before = json.dumps(cfg)
        self.config.write_text(raw_before, encoding="utf-8")
        proc = self.start("pool", "migrate-env", "--json")
        out, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(err, "")
        self.assertNotIn("Traceback", out)
        self.assertNotIn(sentinel, out)
        self.assertEqual(json.loads(out)["status"], "ERROR")
        self.assertEqual(self.config.read_text(encoding="utf-8"), raw_before)

        # Case 3: env_refs is null without legacy env -> refuse cleanly with RouterError (no traceback).
        cfg["pool"]["slots"][0].pop("env")
        cfg["pool"]["slots"][0]["env_refs"] = None
        self.config.write_text(json.dumps(cfg), encoding="utf-8")
        err_null = self.cli("pool", "status", code=1)
        self.assertEqual(err_null["status"], "ERROR")

    def test_unified_json_contract_and_exit_code_2(self):
        self.assertEqual(self.cli("onboard", "--scan")["contract_version"], 1)
        self.assertEqual(self.cli("onboard", "--enable", "codex")["contract_version"], 1)
        self.assertEqual(self.cli("config")["contract_version"], 1)
        self.assertEqual(self.add("first")["contract_version"], 1)
        self.assertEqual(self.cli("pool", "next")["contract_version"], 1)

        bad_arg_cases = (
            ("run", "--role", "diagnose", "--role-slot", "3", "--prompt", "x"),
            ("pool", "add", "   ", "--runner", "codex"),
            ("pool", "add", "s2", "--runner", "not-a-runner"),
            ("pool", "add", "s2", "--runner", "codex", "--expires", "not-a-date"),
            ("pool", "add", "s2", "--runner", "codex", "--reset-time", "99:99"),
            ("pool", "update", "first", "--enable", "--disable"),
            ("pool", "reset"),
            ("pool", "reset", "first", "--all"),
            ("pool", "mark", "first", "--status", "cooldown", "--cooldown-minutes", "0"),
            ("pool", "next", "--runner", "not-a-runner"),
            ("config", "--set-bin", "bad-format"),
            ("config", "--set-role", "triage=codex"),
            ("config", "--clear-bin", "not-a-runner"),
            ("onboard", "--scan", "--enable", "codex"),
            ("onboard", "--enable", "not-a-runner"),
        )
        for case in bad_arg_cases:
            with self.subTest(case=case):
                obj = self.cli(*case, code=2)
                self.assertEqual((obj["status"], obj["contract_version"]), ("ERROR", 1))
                plain = self.start(*case)
                p_out, p_err = plain.communicate(timeout=10)
                self.assertEqual(plain.returncode, 2, msg=p_out + p_err)

    def test_pool_profile_filter_and_fallback_config_error(self):
        self.cli("pool", "add", "wb-top", "--runner", "workbuddy", "--priority", "5")
        self.add("cx-prof", "--priority", "10")
        nxt = self.cli("pool", "next", "--mode", "read", "--profile", "trial")
        self.assertEqual(nxt["selected"]["name"], "cx-prof")
        res = self.pool("--profile", "trial")
        self.assertEqual(res["slot"], "cx-prof")
        self.assertEqual(res["profile"], "trial")
        self.assertIn("--profile", self.calls()[-1][1])

        # Fallback slot config error: stop without expanding to third slot, emit hint in JSON and plain text.
        self.cli("pool", "remove", "wb-top")
        self.cli("pool", "remove", "cx-prof")
        self.add("first", "--priority", "1")
        self.add("second", "--priority", "2", "--env", "INJECTED=@MISSING_ENV_VAR")
        self.add("third", "--priority", "3")
        before_calls = len(self.calls())
        res_err = self.pool(FAIL="HTTP 429 Too Many Requests", code=1)
        self.assertEqual(len(res_err["attempts"]), 1)
        self.assertEqual(res_err["fallback_slot"], "second")
        self.assertIn("Missing or empty", res_err["fallback_error"])
        self.assertEqual(len(self.calls()) - before_calls, 1)

        # Plain text mode must also surface fallback_slot and fallback_error.
        self.cli("pool", "reset", "--all")
        plain = self.start("run", "--pool", "--mode", "read", "--prompt", "x", FAIL="HTTP 429 Too Many Requests")
        out, err = plain.communicate(timeout=15)
        self.assertEqual(plain.returncode, 1, err)
        self.assertIn("fallback_slot=second", out)
        self.assertIn("fallback_error=", out)

    def test_429_insufficient_quota_classified_as_quota(self):
        self.assertEqual(ROUTER.classify_failure("HTTP 429 Too Many Requests: insufficient_quota"), "quota")
        self.assertEqual(ROUTER.classify_failure("429 insufficient_quota: You exceeded your current quota"), "quota")
        self.assertEqual(ROUTER.classify_failure("HTTP 429 Too Many Requests\ninsufficient_quota"), "quota")
        self.assertIsNone(ROUTER.classify_failure("429 files had insufficient_quota string"))
        self.assertIsNone(ROUTER.classify_failure("line 429"))

        self.add("first", "--priority", "1", "--quota-type", "expiring")
        self.add("second", "--priority", "2")
        res = self.pool(FAIL="HTTP 429 Too Many Requests: insufficient_quota - You exceeded your current quota")
        self.assertEqual(res["status"], "completed")
        self.assertEqual(res["attempts"][0]["failure_kind"], "quota")
        self.assertEqual(res["attempts"][0]["slot_status_after"], "exhausted")

    def test_fixture_long_path_and_no_new_cache(self):
        # Create a >135-char deep directory to exercise POSIX shebang length limits and Windows long paths.
        deep_dir = self.root / ("a" * 35) / ("b" * 35) / ("c" * 35) / ("d" * 35)
        deep_dir.mkdir(parents=True)
        deep_bin = make_fake_cli(deep_dir, "codex", FAKE)
        self.assertGreater(len(str(deep_bin)), 135)
        self.add("deep-slot")
        res = self.cli(
            "run", "--slot", "deep-slot", "--mode", "read", "--prompt", "hi",
            YAORA_CODEX_ROUTER_CODEX_BIN=str(deep_bin),
        )
        self.assertEqual(res["status"], "completed")

    def test_package_compliance_branding_and_privacy(self):
        import re

        pkg_root = Path(__file__).resolve().parent.parent
        required_files = (
            pkg_root / "LICENSE",
            pkg_root / "THIRD-PARTY-NOTICES.md",
            pkg_root / "SKILL.md",
            pkg_root / "scripts" / "router.py",
        )
        for req in required_files:
            self.assertTrue(req.is_file(), f"Required package file missing: {req.name}")

        notices_text = (pkg_root / "THIRD-PARTY-NOTICES.md").read_text(encoding="utf-8")
        self.assertIn("MIT License", notices_text)

        skill_text = (pkg_root / "SKILL.md").read_text(encoding="utf-8")
        fm_match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", skill_text, flags=re.DOTALL)
        self.assertIsNotNone(fm_match, "SKILL.md must start with YAML frontmatter")
        frontmatter = fm_match.group(1)
        self.assertRegex(frontmatter, r"(?m)^name:\s*yaora-codex-router\s*$")
        self.assertRegex(frontmatter, r"(?m)^license:\s*MIT\s*$")

        self.assertFalse(
            (pkg_root / "assets" / "readme").exists(),
            "assets/readme must not exist in distribution package",
        )

        package_paths = [
            p for p in pkg_root.rglob("*") if p.relative_to(pkg_root).parts[0] != ".git"
        ]
        cache_artifacts = [
            p.relative_to(pkg_root).as_posix()
            for p in package_paths
            if p.name == "__pycache__" or "__pycache__" in p.parts or p.suffix in (".pyc", ".pyo")
        ]
        self.assertEqual(
            cache_artifacts,
            [],
            f"Bytecode/cache artifacts must not exist in package (run with python -B): {cache_artifacts}",
        )

        personal_path_re = re.compile(
            r"(?:"
            r"(?<![A-Za-z0-9_])[c-zC-Z]:[/\\][Uu]sers[/\\](?!(?:you|user|username|example)[/\\])[A-Za-z0-9._-]+"
            r"|(?<![A-Za-z0-9_])/Users/(?!(?:you|user|username|example)/)[A-Za-z0-9._-]+/"
            r"|(?<![A-Za-z0-9_])/home/(?!(?:you|user|username|example)/)[A-Za-z0-9._-]+/"
            r")"
        )
        self_rel = Path(__file__).resolve().relative_to(pkg_root).as_posix()
        for path in package_paths:
            if not path.is_file():
                continue
            rel = path.relative_to(pkg_root).as_posix()
            self.assertFalse(
                rel.lower().startswith("assets/readme"),
                f"Forbidden assets/readme file found: {rel}",
            )
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(
                personal_path_re.search(text),
                msg=f"Personal absolute path found in {rel}",
            )
            if rel != self_rel:
                self.assertNotIn(
                    "assets/readme",
                    text.lower(),
                    msg=f"Reference to assets/readme found in {rel}",
                )
