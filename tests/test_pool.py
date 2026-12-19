#!/usr/bin/env python3
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

LAUNCHER = Path(__file__).with_name("fixture_cli.py")
_FIXTURE_SPEC = importlib.util.spec_from_file_location("yaora_codex_router_fixture_cli", LAUNCHER)
_FIXTURE_MOD = importlib.util.module_from_spec(_FIXTURE_SPEC)
_FIXTURE_SPEC.loader.exec_module(_FIXTURE_MOD)
environment = _FIXTURE_MOD.environment
make_fake_cli = _FIXTURE_MOD.make_fake_cli

FAKE_CODEX_SCRIPT = r"""
import json, os, sys
args = sys.argv[1:]
if "--version" in args:
    print("codex-cli 0.99.0")
    sys.exit(0)
behavior = os.environ.get("FAKE_BEHAVIOR", "ok")
profile = None
model = None
if "--profile" in args:
    profile = args[args.index("--profile") + 1]
if "--model" in args:
    model = args[args.index("--model") + 1]
_ = sys.stdin.read()
if behavior == "quota":
    print(json.dumps({"type": "thread.started", "thread_id": "th-quota"}))
    print(json.dumps({"type": "turn.failed", "error": {"message": "HTTP 402 insufficient_quota: out of credits"}}))
    sys.exit(1)
if behavior == "rate_limit":
    print(json.dumps({"type": "thread.started", "thread_id": "th-429"}))
    print(json.dumps({"type": "turn.failed", "error": {"message": "429 Too Many Requests: rate limit exceeded"}}))
    sys.exit(1)
if behavior == "logic_error":
    print(json.dumps({"type": "thread.started", "thread_id": "th-err"}))
    print(json.dumps({"type": "turn.failed", "error": {"message": "SyntaxError in user code"}}))
    sys.exit(1)
print(json.dumps({"type": "thread.started", "thread_id": "th-ok-1"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"codex ok profile={profile} model={model}"}}))
"""

FAKE_WORKBUDDY_SCRIPT = r"""
import json, os, sys
args = sys.argv[1:]
if "--version" in args:
    print("codebuddy 2.190.0")
    sys.exit(0)
model = None
if "--model" in args:
    model = args[args.index("--model") + 1]
behavior = os.environ.get("FAKE_WB_BEHAVIOR", "ok")
if behavior == "quota_daily":
    print(json.dumps({"session_id": "wb-1", "is_error": True, "result": "今日免费额度用完"}))
    sys.exit(1)
print(json.dumps({"session_id": "wb-ok-1", "is_error": False, "result": f"workbuddy ok model={model}"}))
"""


class PoolFeatureTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "router-home"
        self.workspace = self.root / "workspace"
        self.bin_dir = self.root / "bin"
        self.workspace.mkdir()
        self.bin_dir.mkdir()
        self.codex_bin = make_fake_cli(self.bin_dir, "codex", FAKE_CODEX_SCRIPT)
        self.wb_bin = make_fake_cli(self.bin_dir, "codebuddy", FAKE_WORKBUDDY_SCRIPT)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def run_cli(self, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = environment(self.root, self.home)
        env["YAORA_CODEX_ROUTER_HOME"] = str(self.home)
        env["YAORA_CODEX_ROUTER_CODEX_BIN"] = str(self.codex_bin)
        env["YAORA_CODEX_ROUTER_WORKBUDDY_BIN"] = str(self.wb_bin)
        env.update(FIXTURE_QUOTA="quota", FIXTURE_LOGIC_ERROR="logic_error", FIXTURE_QUOTA_DAILY="quota_daily")
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-B", str(LAUNCHER), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=self.workspace, env=env,
            check=False,
        )

    def invoke(self, *args, code=0, **env):
        result = self.run_cli(*args, "--json", env_extra=env)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        return json.loads(result.stdout)

    def test_free_only_chain_and_reconfirmation(self):
        for name, billing, priority, extra in (
            ("free-by-name", "unknown", "1", []),
            ("trial", "paid", "2", []),
            ("subscription", "subscription", "3", []),
            ("last", "free", "4", ["--quota-type", "fallback"]),
            ("first", "free", "5", ["--env", "FAKE_BEHAVIOR=@FIXTURE_QUOTA"]),
            ("middle", "paid", "6", []),
            ("second", "free", "7", []),
        ):
            self.invoke("pool", "add", name, "--runner", "codex", "--model", "example/free",
                        "--priority", priority, "--billing", billing, *extra)
        self.assertEqual(self.invoke("pool", "next")["selected"]["name"], "free-by-name")
        self.assertEqual(self.invoke("pool", "next", "--free-only")["candidates"], ["first", "second"])
        run = ("run", "--free-only", "--mode", "read", "--prompt", "fixture")
        for name in ("free-by-name", "subscription", "trial", "last"):
            self.invoke(*run, "--slot", name, "--dry-run", code=1)
        for flag in ("--model", "--session", "--profile"):
            self.invoke(*run, flag, "override", code=2)
        self.invoke("pool", "next", "--profile", "override", "--free-only", code=2)
        self.assertEqual(self.invoke(*run, "--runner", "codex", "--dry-run")["slot"], "first")
        result = self.invoke(*run, "--pool")
        self.assertEqual(result["slot"], "second")
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(result["attempts"][0]["failure_kind"], "quota")
        self.invoke("pool", "update", "second", "--model", "changed")
        self.assertEqual(self.invoke(*run, code=14)["status"], "POOL_EXHAUSTED")
        self.invoke("pool", "update", "second", "--billing", "free")
        self.assertEqual(self.invoke(*run, "--slot", "second", "--dry-run")["model"], "changed")

    def test_free_only_invalid_slots_and_legacy(self):
        self.invoke("pool", "add", "legacy", "--runner", "codex", "--model", "example/free")
        path = self.home / "config.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        slot = config["pool"]["slots"][0]
        del slot["billing"]
        invalid = [
            {}, {"billing": True}, {"billing": "FREE"}, {"model": None}, {"model": " "},
            {"model": "--other"}, {"extra_args": ["--other"]}, {"enabled": False},
            {"privacy": "public_only"}, {"expires_at": "2001-01-01"},
            {"state": {"status": "exhausted"}}, {"state": {"status": "cooldown"}},
            {"state": {"status": "cooldown", "cooldown_until": "2099-01-01"}},
            {"quota_type": "unsupported"}, {"quota_type": "expiring"},
            {"env_refs": {"TEST": "MISSING_SOURCE"}},
        ]
        config["pool"]["slots"] = [
            {**slot, **({"billing": "free"} if n else {}), **fields, "name": f"slot{n}"}
            for n, fields in enumerate(invalid)
        ]
        path.write_text(json.dumps(config), encoding="utf-8")
        # Confirm real bindings so these cases exercise the independent eligibility
        # checks as well as rejection of historical unbound declarations.
        for n in range(3, len(invalid)):
            if invalid[n].get("quota_type") != "unsupported":
                self.invoke("pool", "update", f"slot{n}", "--billing", "free")
        result = self.invoke("pool", "next", "--free-only", code=14)
        self.assertEqual(len(result["skipped"]), len(invalid))
        self.assertTrue(any("referenced environment" in row["reason"] for row in result["skipped"]))
        self.assertFalse(result["candidates"])
        self.assertIn("free", result["message"])

    def test_free_binding_rejects_unconfirmed_and_legacy_edits(self):
        path = self.home / "config.json"
        env = {"ONE": "first-fixture", "TWO": "second-fixture"}
        self.invoke("pool", "add", "a", "--runner", "codex", "--model", "m",
                    "--env", "TARGET=@ONE", "--billing", "free", **env)
        before = path.read_text(encoding="utf-8")
        self.assertNotIn(env["ONE"], before)
        self.assertNotIn(self.codex_bin.name, before)
        for change in ({"free_binding": None}, {"model": "new"}, {"env_refs": {"TARGET": "TWO"}},
                       {"profile": "other"}, {"plain_env_refs": {"CUSTOM": "TWO"}},
                       {"free_binding": "not-a-binding"}):
            with self.subTest(change=change):
                cfg = json.loads(before)
                cfg["pool"]["slots"][0].update(change)
                path.write_text(json.dumps(cfg), encoding="utf-8")
                self.invoke("pool", "next", "--free-only", code=14, **env)
                self.assertEqual(self.invoke("pool", "status", **env)["slots"][0]["billing"], "unknown")
                self.assertFalse(self.invoke("pool", "check", "a", **env)["free_eligible"])
                blocked = self.invoke("pool", "check", "a", "--probe", code=1, **env)
                self.assertEqual(blocked["call"], "unverified")
                self.invoke("run", "--free-only", "--slot", "a", "--prompt", "test", code=1, **env)
        self.assertFalse((self.home / "runs").exists())
        self.invoke("pool", "update", "a", "--billing", "free", **env)
        self.assertTrue(self.invoke("pool", "check", "a", **env)["free_eligible"])

    def test_free_binding_path_changes_and_resume(self):
        self.invoke("pool", "add", "a", "--runner", "codex", "--model", "m", "--billing", "free")
        other = make_fake_cli(self.bin_dir, "other", FAKE_CODEX_SCRIPT)
        changed = {"YAORA_CODEX_ROUTER_CODEX_BIN": str(other)}
        self.invoke("pool", "next", "--free-only", code=14, **changed)
        self.assertFalse(self.invoke("pool", "check", "a", **changed)["free_eligible"])
        for args in (("--set-bin", f"codex={other}"), ("--clear-bin", "codex")):
            self.invoke("config", *args)
            self.invoke("pool", "next", "--free-only", code=14)
            self.invoke("pool", "update", "a", "--billing", "free")
            self.assertTrue(self.invoke("pool", "check", "a")["free_eligible"])
        run = ("run", "--mode", "read", "--prompt", "test")
        result = self.invoke(*run, "--free-only")
        for payload in (result, json.loads(Path(result["result_path"]).read_bytes())):
            self.assertIsNone(payload["resume_command"])
            self.assertIsNone(payload["resume_shell"])
        self.assertTrue(self.invoke(*run, "--slot", "a")["resume_command"])

    @unittest.skipUnless(os.name == "nt", "Windows executable and environment rules")
    def test_windows_check_preview_and_launch_match(self):
        fake = make_fake_cli(self.bin_dir, "external", r"""
import os, json, sys
assert os.environ["TARGET"] == "mapped"
assert os.path.samefile(os.environ["PWD"], os.getcwd())
print(json.dumps({"type":"text","sessionID":"demo","part":{"text":sys.argv[-1].split()[-1]}}))
""")
        (self.bin_dir / "opencode.exe").write_bytes(fake.read_bytes())
        env = dict(PATH=str(self.bin_dir), TARGET="inherited", SOURCE="mapped")
        self.invoke("pool", "add", "one", "--runner", "opencode", "--model", "example/test",
                    "--env", "target=@SOURCE", "--billing", "free", **env)
        self.invoke("pool", "update", "one", "--plain-env", "TARGET=@OTHER", code=1, **env)
        self.assertEqual(self.invoke("pool", "check", "one", "--probe", **env)["call"], "verified")
        args = ("run", "--free-only", "--mode", "read", "--prompt", "test")
        self.assertEqual(self.invoke(*args, **env)["status"], "completed")
        exclude = ("--workspace", str(self.bin_dir))
        self.invoke("pool", "next", "--free-only", *exclude, code=14, **env)
        check = self.invoke("pool", "check", "one", "--probe", *exclude, code=1, **env)
        self.assertEqual(check["call"], "unverified")
        self.invoke(*args, *exclude, code=14, **env)

    def test_free_only_refreshes_billing_on_retry(self):
        # Simulate another process changing billing while the first attempt runs.
        script = FAKE_CODEX_SCRIPT.replace('if behavior == "quota":', '''if behavior == "quota":
    from pathlib import Path
    path = Path(os.environ["YAORA_CODEX_ROUTER_HOME"]) / "config.json"
    cfg = json.loads(path.read_text(encoding="utf-8"))
    cfg["pool"]["slots"][1]["billing"] = "paid"
    cfg["pool"]["slots"][2]["model"] = "legacy-change"
    path.write_text(json.dumps(cfg), encoding="utf-8")''')
        self.codex_bin = make_fake_cli(self.bin_dir, "changing", script)
        for name, extra in (("a", ["--env", "FAKE_BEHAVIOR=@FIXTURE_QUOTA"]), ("b", []), ("c", [])):
            self.invoke("pool", "add", name, "--runner", "codex", "--model", "test",
                        "--billing", "free", *extra)
        result = self.invoke("run", "--free-only", "--mode", "read", "--prompt", "test", code=1)
        self.assertEqual(len(result["attempts"]), 1)
        self.assertEqual(result["slot"], "a")

    def test_check_offline_and_single_probe(self):
        fake = make_fake_cli(self.bin_dir, "probe", r"""
import os, json, sys, pathlib
root = pathlib.Path(os.environ["FAKE_ROOT"])
with (root / "calls").open("a") as f:
    f.write("1")
assert not list(pathlib.Path.cwd().iterdir())
assert "--agent" in sys.argv and "plan" in sys.argv and "--session" not in sys.argv
assert os.environ["OPENCODE_PERMISSION"] == '{"*":"deny"}'
assert "OTHER" not in os.environ and "SOURCE" not in os.environ
assert os.environ["TARGET"] == "fake-only"
marker = sys.argv[-1].split()[-1]
assert marker.startswith("YAORA_")
if os.environ.get("FAIL"):
    print("HTTP 429", file=sys.stderr)
    sys.exit(1)
print(json.dumps({"type":"text","sessionID":"fake","part":{"text":marker}}))
""")
        env = dict(YAORA_CODEX_ROUTER_OPENCODE_BIN=str(fake), OTHER="dummy", SOURCE="fake-only")
        self.invoke("pool", "add", "one", "--runner", "opencode", "--model", "example/test",
                    "--env", "TARGET=@SOURCE", "--privacy", "public_only", **env)
        self.invoke("pool", "add", "two", "--runner", "codex", "--model", "model",
                    "--billing", "free", "--env", "TOKEN=@OTHER", **env)
        check = ("pool", "check", "one")
        self.assertEqual(self.invoke(*check, "--probe", code=1, **env)["call"], "unverified")
        self.invoke("pool", "update", "one", "--billing", "free", **env)
        self.assertEqual(self.invoke(*check, code=1, YAORA_CODEX_ROUTER_OPENCODE_BIN=str(fake))["local"], "blocked")
        before = (self.home / "config.json").read_bytes()
        self.assertEqual(self.invoke(*check, **env)["local"], "ready")
        self.assertFalse((self.root / "calls").exists())
        self.assertEqual(self.invoke(*check, "--probe", **env)["call"], "verified")
        failed = self.invoke(*check, "--probe", code=1, FAIL="1", **env)
        self.assertEqual(failed["call"], "failed")
        self.assertNotIn("fake-only", str(failed))
        self.assertEqual((self.root / "calls").read_text(), "11")
        self.assertEqual((self.home / "config.json").read_bytes(), before)
        self.assertFalse((self.home / "runs").exists())

    def test_pool_add_status_priority_expiry_and_privacy(self) -> None:
        today = dt.date.today()
        yesterday = (today - dt.timedelta(days=1)).isoformat()
        in_two_days = (today + dt.timedelta(days=2)).isoformat()
        in_ten_days = (today + dt.timedelta(days=10)).isoformat()

        # Expired slot (should be skipped)
        p = self.run_cli(
            "pool", "add", "old-expired",
            "--runner", "codex",
            "--quota-type", "expiring",
            "--expires", yesterday,
        )
        self.assertEqual(p.returncode, 0, msg=p.stderr)

        # Public-only daily slot with higher priority (5), should be skipped for private tasks
        p = self.run_cli(
            "pool", "add", "pub-daily",
            "--runner", "codex",
            "--model", "ds-free",
            "--quota-type", "daily",
            "--priority", "5",
            "--privacy", "public_only",
        )
        self.assertEqual(p.returncode, 0, msg=p.stderr)

        # Two expiring slots with same priority: earlier expiry must win
        p = self.run_cli(
            "pool", "add", "exp-later",
            "--runner", "workbuddy",
            "--model", "hy4-flash",
            "--quota-type", "expiring",
            "--expires", in_ten_days,
        )
        self.assertEqual(p.returncode, 0, msg=p.stderr)

        p = self.run_cli(
            "pool", "add", "exp-soon",
            "--runner", "codex",
            "--profile", "trial",
            "--quota-type", "expiring",
            "--expires", in_two_days,
            "--env", "OPENAI_API_KEY=@FIXTURE_SUPER_SECRET_VALUE",
            "--env", "CUSTOM_FLAG=@FIXTURE_1",
        )
        self.assertEqual(p.returncode, 0, msg=p.stderr)

        # Check status JSON, alerts, and secret redaction
        status_proc = self.run_cli("pool", "status")
        self.assertEqual(status_proc.returncode, 0, msg=status_proc.stderr)
        status = json.loads(status_proc.stdout)
        self.assertEqual(status["total_slots"], 4)
        self.assertEqual(status["ready_slots"], 3)
        self.assertTrue(any("exp-soon" in alert for alert in status["alerts"]))
        exp_soon = next(s for s in status["slots"] if s["name"] == "exp-soon")
        self.assertEqual(exp_soon["env"]["OPENAI_API_KEY"], "***")
        self.assertEqual(exp_soon["env"]["CUSTOM_FLAG"], "***")

        # Table output works
        table_proc = self.run_cli("pool", "status", "--table")
        self.assertEqual(table_proc.returncode, 0, msg=table_proc.stderr)
        self.assertIn("exp-soon", table_proc.stdout)

        # Private task picks exp-soon (skips old-expired and pub-daily)
        next_priv = self.run_cli("pool", "next", "--privacy", "private")
        self.assertEqual(next_priv.returncode, 0, msg=next_priv.stderr)
        priv_payload = json.loads(next_priv.stdout)
        self.assertEqual(priv_payload["selected"]["name"], "exp-soon")
        self.assertEqual(priv_payload["candidates"], ["exp-soon", "exp-later"])

        # Public task picks pub-daily (priority 5)
        next_pub = self.run_cli("pool", "next", "--privacy", "public")
        self.assertEqual(next_pub.returncode, 0, msg=next_pub.stderr)
        pub_payload = json.loads(next_pub.stdout)
        self.assertEqual(pub_payload["selected"]["name"], "pub-daily")

    def test_pool_auto_fallback_on_quota_and_rate_limit(self) -> None:
        # Slot 1: codex expiring -> will fail with quota error -> marked exhausted
        self.run_cli(
            "pool", "add", "slot-codex-exp",
            "--runner", "codex",
            "--profile", "trial",
            "--quota-type", "expiring",
            "--priority", "10",
            "--env", "FAKE_BEHAVIOR=@FIXTURE_QUOTA",
        )
        # Slot 2: workbuddy daily -> will succeed
        self.run_cli(
            "pool", "add", "slot-wb-daily",
            "--runner", "workbuddy",
            "--model", "hy4-flash",
            "--quota-type", "daily",
            "--priority", "20",
        )

        # Run with --pool --json: should fail slot 1, mark exhausted, fallback to slot 2 and succeed
        proc = self.run_cli(
            "run", "--pool", "--mode", "read", "--json",
            "--workspace", str(self.workspace),
            "--prompt", "check repo",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["slot"], "slot-wb-daily")
        self.assertEqual(result["runner"], "workbuddy")
        self.assertIn("hy4-flash", result["response"])
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(result["attempts"][0]["slot"], "slot-codex-exp")
        self.assertEqual(result["attempts"][0]["failure_kind"], "quota")
        self.assertEqual(result["attempts"][0]["slot_status_after"], "exhausted")
        self.assertEqual(result["attempts"][1]["slot"], "slot-wb-daily")
        self.assertEqual(result["attempts"][1]["status"], "completed")

        # Verify ledger persisted
        status = json.loads(self.run_cli("pool", "status").stdout)
        s1 = next(s for s in status["slots"] if s["name"] == "slot-codex-exp")
        s2 = next(s for s in status["slots"] if s["name"] == "slot-wb-daily")
        self.assertEqual(s1["effective_status"], "exhausted")
        self.assertEqual(s1["state"]["fail_count"], 1)
        self.assertEqual(s2["effective_status"], "ready")
        self.assertEqual(s2["state"]["success_count"], 1)

        # Reset slot 1 and verify it's ready again
        reset_proc = self.run_cli("pool", "reset", "slot-codex-exp")
        self.assertEqual(reset_proc.returncode, 0, msg=reset_proc.stderr)
        status_after = json.loads(reset_proc.stdout)
        s1_after = next(s for s in status_after["slots"] if s["name"] == "slot-codex-exp")
        self.assertEqual(s1_after["effective_status"], "ready")

    def test_daily_quota_enters_cooldown_and_non_quota_error_does_not_fallback(self) -> None:
        self.run_cli(
            "pool", "add", "wb-daily",
            "--runner", "workbuddy",
            "--quota-type", "daily",
            "--reset-time", "08:00",
            "--priority", "10",
            "--env", "FAKE_WB_BEHAVIOR=@FIXTURE_QUOTA_DAILY",
        )
        self.run_cli(
            "pool", "add", "codex-logic-err",
            "--runner", "codex",
            "--quota-type", "credit",
            "--priority", "20",
            "--env", "FAKE_BEHAVIOR=@FIXTURE_LOGIC_ERROR",
        )
        self.run_cli(
            "pool", "add", "codex-backup",
            "--runner", "codex",
            "--quota-type", "fallback",
            "--priority", "90",
        )

        # wb-daily fails with daily quota -> cooldown -> falls back to codex-logic-err -> logic error -> STOPS (no fallback to codex-backup)
        proc = self.run_cli(
            "run", "--pool", "--mode", "read", "--json",
            "--workspace", str(self.workspace),
            "--prompt", "test logic error stop",
        )
        self.assertNotEqual(proc.returncode, 0)
        result = json.loads(proc.stdout)
        self.assertEqual(result["slot"], "codex-logic-err")
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(result["attempts"][0]["slot_status_after"], "cooldown")
        self.assertIsNotNone(result["attempts"][0]["cooldown_until"])
        self.assertIsNone(result["attempts"][1]["failure_kind"])

    def test_default_runner_pool_and_dry_run(self) -> None:
        self.run_cli("onboard", "--enable", "codex,workbuddy", "--default-runner", "pool")
        self.run_cli(
            "pool", "add", "codex-trial",
            "--runner", "codex",
            "--profile", "trial",
            "--model", "glm-5.4",
            "--quota-type", "expiring",
        )
        # Running without --runner or --pool uses pool automatically when default_runner=pool
        proc = self.run_cli(
            "run", "--dry-run", "--json",
            "--workspace", str(self.workspace),
            "--prompt", "preview pool",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["status"], "DRY_RUN")
        self.assertEqual(payload["slot"], "codex-trial")
        self.assertIn("--profile", payload["command"])
        self.assertIn("trial", payload["command"])
        self.assertIn("--model", payload["command"])
        self.assertIn("glm-5.4", payload["command"])
        self.assertEqual(payload["pool_candidates"], ["codex-trial"])


if __name__ == "__main__":
    unittest.main()
