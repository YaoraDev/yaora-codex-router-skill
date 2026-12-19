#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
from contextlib import contextmanager, nullcontext
import errno
import re
import datetime as dt
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

if sys.version_info < (3, 10):
    sys.stderr.write("[ERROR] yaora-codex-router requires Python 3.10 or newer.\n")
    sys.exit(1)

VERSION = "1.1.0"
SCHEMA_VERSION = 1
ENTRY = ("py -3" if os.name == "nt" and shutil.which("py") else
         "python3" if os.name != "nt" else "python") + " scripts/router.py"
SUPPORTED_RUNNERS = (
    "claude",
    "workbuddy",
    "antigravity",
    "codex",
    "opencode",
    "dsh",
    "grok",
    "kimi",
    "cursor",
)
RUNNER_LABELS = {
    "claude": "Claude Code (claude/cc)",
    "workbuddy": "WorkBuddy (codebuddy/cbc/wb)",
    "antigravity": "Antigravity (agy/anti)",
    "codex": "Codex (codex)",
    "opencode": "OpenCode (opencode)",
    "dsh": "DeepSeek Harness (dsh)",
    "grok": "Grok Build (grok)",
    "kimi": "Kimi Code (kimi)",
    "cursor": "Cursor (cursor/cursor-agent)",
}
RUNNER_BINARIES = {
    "claude": ("claude",),
    "workbuddy": ("codebuddy", "cbc"),
    "antigravity": ("agy",),
    "codex": ("codex",),
    "opencode": ("opencode",),
    "dsh": ("dsh",),
    "grok": ("grok",),
    "kimi": ("kimi",),
    "cursor": ("cursor-agent",),
}
RUNNER_ALIASES = {
    "cc": "claude",
    "claude-code": "claude",
    "wb": "workbuddy",
    "codebuddy": "workbuddy",
    "cbc": "workbuddy",
    "agy": "antigravity",
    "anti": "antigravity",
    "deepseek": "dsh",
    "deepseek-harness": "dsh",
    "grok-build": "grok",
    "kimi-code": "kimi",
    "cursor-agent": "cursor",
    "cursor-cli": "cursor",
}
# Bump when the `run --json` result fields change incompatibly.
CONTRACT_VERSION = 1
RESUME_SHELL = "powershell" if os.name == "nt" else "posix-sh"
# Interactive commands that reopen a headless session; {bin} is the detected executable name.
RESUME_TEMPLATES = {
    "claude": ("{bin}", "--resume", "{sid}"),
    "workbuddy": ("{bin}", "--resume", "{sid}"),
    "antigravity": ("{bin}", "--conversation", "{sid}"),
    "codex": ("{bin}", "resume", "{sid}"),
    "opencode": ("{bin}", "--session", "{sid}"),
    "dsh": ("{bin}", "tui", "--resume", "{sid}"),
    "grok": ("{bin}", "--resume", "{sid}"),
    "kimi": ("{bin}", "-S", "{sid}"),
    "cursor": ("{bin}", "--resume", "{sid}"),
}
EXIT_NEEDS_ONBOARDING = 10
EXIT_NEEDS_RUNNER_CHOICE = 11
EXIT_NEEDS_ROLE_CHOICE = 12
EXIT_USE_HOST = 13
EXIT_POOL_EXHAUSTED = 14
POOL_RUNNER = "pool"
BILLING_TYPES = ("unknown", "free", "paid", "subscription")
QUOTA_TYPES = ("expiring", "daily", "monthly", "credit", "fallback")
QUOTA_DEFAULT_PRIORITIES = {
    "expiring": 10,
    "daily": 20,
    "monthly": 30,
    "credit": 40,
    "fallback": 90,
}
PRIVACY_LEVELS = ("private_ok", "public_only")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SENSITIVE_ENV_NAME = re.compile(
    r"(?i)(?:key|token|secret|pass|passwd|pwd|auth|cred|cookie|bearer|private|jwt|oauth)"
)
PROFILE_RUNNERS = {"codex", "dsh"}
CONFIG_LOCK_TIMEOUT = 15.0


ROLE_MODES = {
    "review": "read",
    "critique": "read",
    "diagnose": "read",
    "implement": "write",
}
ROLE_DESCRIPTIONS = {
    "review": "independent code review",
    "critique": "independent critique of a plan before implementation",
    "diagnose": "two independent root-cause analyses of a stuck problem",
    "implement": "implementing an approved plan",
}
ROLE_SLOTS = {"diagnose": 2}
HOST_AGENT = "host"
READ_ONLY_UNSUPPORTED = {"kimi"}
DEFAULT_RUN_TIMEOUT = 3600


class RouterError(Exception):
    pass


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def default_pool() -> dict[str, Any]:
    return {
        "auto_fallback": True,
        "slots": [],
    }


def default_slot_state() -> dict[str, Any]:
    return {
        "status": "ready",
        "cooldown_until": None,
        "last_used_at": None,
        "last_error": None,
        "success_count": 0,
        "fail_count": 0,
    }


def default_config() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "onboarded": False,
        "enabled_runners": [],
        "default_runner": None,
        "runner_paths": {},
        "roles": {},
        "pool": default_pool(),
    }


def resolve_state_dir(explicit: str | None = None) -> Path:
    value = explicit or os.environ.get("YAORA_CODEX_ROUTER_HOME")
    if value:
        return Path(value).expanduser().resolve()
    return (Path.home() / ".yaora-codex-router").resolve()


@contextmanager
def config_lock(state_dir: Path, *, timeout: float | None = None):
    """Serialize local config transactions with bounded retries. Never hold across a CLI call."""
    state_dir.mkdir(parents=True, exist_ok=True)
    effective_timeout = CONFIG_LOCK_TIMEOUT if timeout is None else max(0.0, float(timeout))
    deadline = time.monotonic() + effective_timeout
    lock_path = state_dir / "config.lock"
    delay = 0.01
    handle = None
    locked = False
    try:
        while True:
            try:
                if handle is None:
                    handle = lock_path.open("a+b")
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                retryable = isinstance(exc, (BlockingIOError, PermissionError)) or exc.errno in (
                    errno.EACCES,
                    errno.EAGAIN,
                    errno.EDEADLK,
                    getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
                ) or getattr(exc, "winerror", None) in (32, 33)
                if not retryable:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RouterError(
                        f"Timed out acquiring config lock after {effective_timeout:.1f}s"
                    ) from exc
                time.sleep(min(delay, remaining))
                delay = min(0.05, delay * 1.5)
        yield
    finally:
        if handle is not None:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(handle, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                handle.close()
            except OSError:
                pass


def _valid_env_ref_map(refs: Any) -> bool:
    return isinstance(refs, dict) and all(
        isinstance(k, str)
        and ENV_NAME.fullmatch(k)
        and isinstance(v, str)
        and ENV_NAME.fullmatch(v)
        for k, v in refs.items()
    )


def check_env_targets(raw):
    if os.name == "nt":
        names = [*(raw.get("env_refs") or {}), *(raw.get("plain_env_refs") or {})]
        if len(names) != len({name.upper() for name in names}):
            raise RouterError("Duplicate Windows environment target (case-insensitive)")


def load_config(state_dir: Path, *, migrate: bool = False) -> dict[str, Any]:
    path = state_dir / "config.json"
    if not path.exists():
        return default_config()
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RouterError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise RouterError(f"Config must be a JSON object: {path}")
    merged = {**default_config(), **loaded}
    if not isinstance(merged.get("enabled_runners"), list):
        raise RouterError("config.enabled_runners must be a list")
    if not isinstance(merged.get("runner_paths"), dict):
        raise RouterError("config.runner_paths must be an object")
    if not isinstance(merged.get("roles"), dict):
        raise RouterError("config.roles must be an object")
    raw_pool = merged.get("pool")
    if not isinstance(raw_pool, dict):
        raise RouterError("config.pool must be an object")
    pool = {**default_pool(), **raw_pool}
    if not isinstance(pool.get("slots"), list):
        raise RouterError("config.pool.slots must be a list")
    for raw in pool["slots"]:
        if not isinstance(raw, dict):
            raise RouterError("Invalid pool slot")
        if "env" in raw and raw["env"] is not None:
            if not isinstance(raw["env"], dict):
                raise RouterError("Invalid legacy env mapping")
            if raw["env"]:
                if not migrate:
                    raise RouterError("Legacy plaintext env blocked. See README and run pool migrate-env.")
                existing_refs = raw.get("env_refs")
                if existing_refs is None:
                    refs: dict[str, str] = {}
                elif _valid_env_ref_map(existing_refs):
                    refs = dict(existing_refs)
                else:
                    raise RouterError("Invalid environment reference in slot; fix or migrate offline.")
                for name in raw["env"]:
                    if not isinstance(name, str) or not ENV_NAME.fullmatch(name):
                        raise RouterError("Invalid legacy env name. Migrate offline.")
                    refs.setdefault(name, name)
                raw["env_refs"] = refs
                raw.pop("env")
                raw["enabled"] = False
                if isinstance(raw.get("state"), dict):
                    raw["state"]["last_error"] = None
            elif migrate:
                raw.pop("env", None)
        elif "env" in raw and raw["env"] is None and migrate:
            raw.pop("env", None)

        if "env_refs" not in raw:
            refs = {}
        elif raw["env_refs"] is None:
            if migrate:
                raw["env_refs"] = {}
                refs = {}
            else:
                raise RouterError("Invalid environment reference")
        else:
            refs = raw["env_refs"]
        if not _valid_env_ref_map(refs):
            raise RouterError("Invalid environment reference")

        if "plain_env_refs" in raw:
            if raw["plain_env_refs"] is None:
                if migrate:
                    raw["plain_env_refs"] = {}
                    plain_refs: dict[str, str] = {}
                else:
                    raise RouterError("Invalid plain environment reference")
            else:
                plain_refs = raw["plain_env_refs"]
            if not _valid_env_ref_map(plain_refs) or any(
                SENSITIVE_ENV_NAME.search(k) or SENSITIVE_ENV_NAME.search(v) or k in refs
                for k, v in plain_refs.items()
            ):
                raise RouterError("Invalid plain environment reference")
        check_env_targets(raw)
    merged["pool"] = pool
    return merged


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        # Windows readers (or antivirus) can briefly deny replacement.
        for attempt in range(10):
            try:
                tmp_path.replace(path)
                break
            except PermissionError:
                if os.name != "nt" or attempt == 9:
                    raise
                time.sleep(0.025)
    finally:
        tmp_path.unlink(missing_ok=True)


def save_config(state_dir: Path, config: dict[str, Any]) -> None:
    atomic_write_json(state_dir / "config.json", config)


def canonical_runner(value: str, *, error_cls: type[RouterError] = RouterError) -> str:
    runner = value.strip().lower()
    runner = RUNNER_ALIASES.get(runner, runner)
    if runner not in SUPPORTED_RUNNERS:
        raise error_cls(
            f"Unsupported runner. Choose from: {', '.join(SUPPORTED_RUNNERS)}"
        )
    return runner


def parse_runner_list(raw: str, *, error_cls: type[RouterError] = RouterError) -> list[str]:
    result: list[str] = []
    for item in raw.replace(";", ",").replace(" ", ",").split(","):
        if not item.strip():
            continue
        runner = canonical_runner(item, error_cls=error_cls)
        if runner not in result:
            result.append(runner)
    return result


def is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def chatgpt_codex_candidates() -> tuple[Path, ...]:
    rel = Path("ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
    return (
        Path("/Applications") / rel,
        Path.home() / "Applications" / rel,
    )


def windows_native(path: Path) -> bool:
    """Reject scripts and invalid PE headers without running the candidate."""
    if path.suffix.lower() != ".exe" or not is_executable(path):
        return False
    with path.open("rb") as stream:
        if stream.read(2) != b"MZ":
            return False
        stream.seek(60)
        stream.seek(int.from_bytes(stream.read(4), "little"))
        return stream.read(4) == b"PE\0\0"


def windows_opencode(configured: str | None, source: str,
                     workspace: Path | None = None) -> dict[str, Any]:
    hint = "Set YAORA_CODEX_ROUTER_OPENCODE_BIN to an absolute trusted native opencode.exe."
    if configured is not None:
        paths = [(configured, source)]
    else:
        paths = []
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            directory = Path(entry.strip('"'))
            if directory.is_absolute():
                paths.extend((directory / name, "PATH") for name in ("opencode.exe", "opencode.cmd"))
        for directory in (Path.home() / ".opencode/bin", Path.home() / ".local/bin"):
            paths.extend((directory / name, "known-path") for name in ("opencode.exe", "opencode.cmd"))
        if os.environ.get("APPDATA"):
            paths.append((Path(os.environ["APPDATA"]) / "npm/opencode.cmd", "known-path"))

    blocked = {Path.cwd().resolve(), workspace}
    reason = "Command not found: opencode."
    for raw, origin in paths:
        try:
            path = Path(raw).expanduser()
            if not path.is_absolute() or path.drive.startswith("\\\\"):
                reason = "Expected an absolute local path."
                continue
            if configured is None and path.parent.resolve() in blocked:
                continue
            if not path.is_file():
                if configured is not None:
                    reason = "Configured OpenCode file is missing."
                continue
            path = path.resolve(strict=True)
            if configured is None and path.parent in blocked:
                continue
            # Never feed prompts to cmd.exe. Recognize only npm layouts and
            # a literal two-line launcher pointing to the npm .bin shim.
            if path.name.lower() == "opencode.cmd":
                origin += "-npm"
                reason = "Unsupported OpenCode wrapper or missing native npm executable."
                if path.stat().st_size <= 4096:
                    match = re.fullmatch(
                        r'(?i)\s*@echo off\s+"([a-z]:\\[^"%\r\n]+\\\.bin\\opencode\.cmd)"\s+%\*\s*',
                        path.read_text(encoding="utf-8-sig", errors="replace"),
                    )
                    if match:
                        path = Path(match[1]).resolve(strict=True)
                base = path.parent
                modules = base.parent if base.name == ".bin" else base / "node_modules"
                path = (modules / "opencode-ai/bin/opencode.exe").resolve(strict=True)
            if configured is None and path.parent in blocked:
                continue
            if windows_native(path):
                return {"installed": True, "path": str(path), "source": origin, "error": None}
            reason = "Invalid OpenCode executable or unsupported wrapper."
        except (ValueError, TypeError, RuntimeError, OSError):
            reason = "Cannot resolve or read OpenCode executable."
    return {"installed": False, "path": None, "source": source if configured is not None else None,
            "error": f"{reason} {hint}"}


def detect_binary(runner: str, config: dict[str, Any], workspace: Path | None = None) -> dict[str, Any]:
    env_key = f"YAORA_CODEX_ROUTER_{runner.upper()}_BIN"
    configured = os.environ.get(env_key) or config.get("runner_paths", {}).get(runner)
    source = "environment" if os.environ.get(env_key) else "config"
    if os.name == "nt" and runner == "opencode":
        if env_key in os.environ:
            configured, source = os.environ[env_key], "environment"
        return windows_opencode(configured, source, workspace)
    if configured:
        path = Path(configured).expanduser().resolve()
        return {
            "installed": is_executable(path),
            "path": str(path),
            "source": source,
            "error": None if is_executable(path) else f"{env_key} or configured path is not executable",
        }

    if runner == "codex" and sys.platform == "darwin":
        for candidate in chatgpt_codex_candidates():
            if is_executable(candidate):
                return {
                    "installed": True,
                    "path": str(candidate),
                    "source": "chatgpt-app",
                    "error": None,
                }

    for binary in RUNNER_BINARIES[runner]:
        found = shutil.which(binary)
        if found and is_executable(Path(found)):
            return {"installed": True, "path": os.path.abspath(found), "source": "PATH", "error": None}

    home = Path.home()
    fallback_dirs = [
        home / ".local" / "bin",
        home / ".kimi-code" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ]
    if os.environ.get("LOCALAPPDATA"):
        fallback_dirs.append(Path(os.environ["LOCALAPPDATA"]) / "cursor-agent")
    for directory in fallback_dirs:
        for binary in RUNNER_BINARIES[runner]:
            candidate = directory / binary
            if is_executable(candidate):
                return {
                    "installed": True,
                    "path": str(candidate.resolve()),
                    "source": "known-path",
                    "error": None,
                }
            if os.name == "nt" and directory.is_dir():
                win_found = shutil.which(binary, path=str(directory))
                if win_found and is_executable(Path(win_found)):
                    return {
                        "installed": True,
                        "path": str(Path(win_found).resolve()),
                        "source": "known-path",
                        "error": None,
                    }

    if runner == "workbuddy" and sys.platform == "darwin":
        candidate = Path(
            "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy"
        )
        if is_executable(candidate):
            return {
                "installed": True,
                "path": str(candidate),
                "source": "workbuddy-app",
                "error": None,
            }

    return {
        "installed": False,
        "path": None,
        "source": None,
        "error": f"Command not found: {' or '.join(RUNNER_BINARIES[runner])}",
    }


def probe_version(path: str, *, env=None, variants=frozenset()) -> dict[str, Any]:
    try:
        proc = run_process(
            [path, "--version"],
            timeout=10, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"version": None, "probe_error": scrub(str(exc), variants)}
    if proc.returncode == 124:
        return {"version": None, "probe_error": "--version timed out (exit 124)"}
    if proc.returncode != 0:
        return {"version": None, "probe_error": f"--version exited {proc.returncode}"}
    output = scrub(proc.stdout or proc.stderr or "", variants).strip()
    return {
        "version": output.splitlines()[0][:200] if output else None,
        "probe_error": None,
    }


def probe_dsh_capabilities(path: str, profile: str = "headless", *, env=None, variants=frozenset(), cwd=None) -> dict[str, bool | str | None]:
    try:
        proc = run_process(
            [path, "--profile", profile, "--help"],
            timeout=15, env=env, cwd=cwd,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "json": False,
            "resume": False,
            "permission_flag": False,
            "approval_flag": False,
            "probe_error": scrub(str(exc), variants),
        }
    if proc.returncode == 124:
        return {
            "json": False,
            "resume": False,
            "permission_flag": False,
            "approval_flag": False,
            "probe_error": f"{profile} --help timed out (exit 124)",
        }
    if proc.returncode != 0:
        return {
            "json": False,
            "resume": False,
            "permission_flag": False,
            "approval_flag": False,
            "probe_error": f"{profile} --help exited {proc.returncode}",
        }
    text = f"{proc.stdout}\n{proc.stderr}"
    return {
        "json": "--json" in text,
        "resume": "--session-id" in text,
        "permission_flag": "--permission-mode" in text,
        "approval_flag": "--approval-policy" in text,
        "probe_error": None,
    }


def scan_runners(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    env, variants = runner_environment(config)
    enabled = config.get("enabled_runners", [])
    default_runner = config.get("default_runner")
    result: dict[str, dict[str, Any]] = {}
    for runner in SUPPORTED_RUNNERS:
        info = {
            "runner": runner,
            "label": RUNNER_LABELS[runner],
            "aliases": sorted(
                alias for alias, target in RUNNER_ALIASES.items() if target == runner
            ),
            **detect_binary(runner, config),
            "enabled": runner in enabled,
            "is_default": runner == default_runner,
            "version": None,
            "probe_error": None,
        }
        if info["installed"]:
            info.update(probe_version(info["path"], env=env, variants=variants))
            if runner == "dsh":
                info["capabilities"] = probe_dsh_capabilities(info["path"], env=env, variants=variants)
        result[runner] = info
    return result


def onboarding_payload(state_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    detected = scan_runners(config)
    onboarded = bool(config.get("onboarded") and config.get("enabled_runners"))
    return {
        "status": "ONBOARDED" if onboarded else "NEEDS_ONBOARDING",
        "onboarded": onboarded,
        "state_dir": str(state_dir),
        "enabled_runners": config.get("enabled_runners", []),
        "default_runner": config.get("default_runner"),
        "roles": config.get("roles", {}),
        "installed_runners": [name for name, info in detected.items() if info["installed"]],
        "detected_runners": detected,
        "next_step_hint": (
            "Onboarding complete; dispatch tasks with run."
            if onboarded
            else "Show detected runners, ask which to enable and whether to set a default, then rerun onboard with --enable and --default-runner."
        ),
    }


def validate_installed(runners: list[str], config: dict[str, Any]) -> None:
    missing = [runner for runner in runners if not detect_binary(runner, config)["installed"]]
    if missing:
        raise RouterError(
            f"Cannot enable missing or non-executable runners: {', '.join(missing)}. "
            "Install them or configure an executable path first."
        )


def apply_enabled_runners(config: dict[str, Any], raw: str) -> None:
    enabled = parse_runner_list(raw, error_cls=ArgumentError)
    validate_installed(enabled, config)
    config["enabled_runners"] = enabled
    config["onboarded"] = bool(enabled)
    if config.get("default_runner") not in (*enabled, POOL_RUNNER):
        config["default_runner"] = None
    # A role that points at a runner the user just disabled falls back to asking again.
    config["roles"] = {
        role: choices
        for role, choices in config.get("roles", {}).items()
        if all(choice == HOST_AGENT or choice in enabled for choice in choices)
    }


def apply_default_runner(config: dict[str, Any], raw: str) -> None:
    value = raw.strip().lower()
    if value in ("ask", "none", "null", ""):
        config["default_runner"] = None
        return
    if value == POOL_RUNNER:
        config["default_runner"] = POOL_RUNNER
        return
    runner = canonical_runner(value, error_cls=ArgumentError)
    validate_installed([runner], config)
    enabled = list(config.get("enabled_runners", []))
    if runner not in enabled:
        enabled.append(runner)
    config["enabled_runners"] = enabled
    config["default_runner"] = runner
    config["onboarded"] = True


def canonical_role(value: str, *, error_cls: type[RouterError] = RouterError) -> str:
    role = value.strip().lower()
    if role not in ROLE_MODES:
        raise error_cls(f"Unknown role '{value}'. Choose from: {', '.join(ROLE_MODES)}")
    return role


def apply_role(config: dict[str, Any], assignment: str) -> list[str]:
    """Save ROLE=<runner|host|ask>; diagnose takes two comma-separated choices. Returns warnings."""
    if "=" not in assignment:
        raise ArgumentError("--set-role expects ROLE=<runner|host|ask>, e.g. review=codex")
    role_raw, value_raw = assignment.split("=", 1)
    role = canonical_role(role_raw, error_cls=ArgumentError)
    roles = dict(config.get("roles", {}))
    value = value_raw.strip().lower()
    if value in ("ask", "none", "null", ""):
        roles.pop(role, None)
        config["roles"] = roles
        return []

    slots = ROLE_SLOTS.get(role, 1)
    choices: list[str] = []
    for item in value.replace(";", ",").split(","):
        if item.strip():
            choices.append(
                HOST_AGENT if item.strip() == HOST_AGENT else canonical_runner(item, error_cls=ArgumentError)
            )
    if len(choices) != slots or len(set(choices)) != slots:
        need = f"{slots} different choices" if slots > 1 else "exactly one choice"
        raise ArgumentError(f"Role '{role}' needs {need}; got: {value_raw.strip()}")
    runners = [choice for choice in choices if choice != HOST_AGENT]
    if ROLE_MODES[role] == "read":
        blocked = [runner for runner in runners if runner in READ_ONLY_UNSUPPORTED]
        if blocked:
            raise RouterError(
                f"Role '{role}' runs read-only, which {', '.join(blocked)} cannot guarantee; choose another runner or host"
            )
    validate_installed(runners, config)
    if runners:
        enabled = list(config.get("enabled_runners", []))
        enabled.extend(runner for runner in runners if runner not in enabled)
        config["enabled_runners"] = enabled
        config["onboarded"] = True
    roles[role] = choices
    config["roles"] = roles
    return role_warnings(roles)


def role_warnings(roles: dict[str, list[str]]) -> list[str]:
    warnings: list[str] = []
    implementer = (roles.get("implement") or [None])[0]
    if implementer and implementer != HOST_AGENT:
        for role in ("review", "critique"):
            if (roles.get(role) or [None])[0] == implementer:
                warnings.append(
                    f"'{role}' uses the same runner as 'implement' ({implementer}); "
                    "an independent review works best with a different agent"
                )
    return warnings


def resolve_role(args: argparse.Namespace, config: dict[str, Any]) -> tuple[int, dict[str, Any]] | None:
    """Fill args.runner and args.mode from a role. Returns (exit_code, payload) when the caller must act first."""
    role = canonical_role(args.role, error_cls=ArgumentError)
    mode = ROLE_MODES[role]
    if args.mode and args.mode != mode:
        raise RouterError(f"Role '{role}' always runs in {mode} mode; drop --mode {args.mode}")
    args.mode = mode
    slots = ROLE_SLOTS.get(role, 1)
    if not 1 <= args.role_slot <= slots:
        raise ArgumentError(f"--role-slot for '{role}' must be between 1 and {slots}")
    args.resolved_role = role

    if not args.runner and not args.slot and not args.pool:
        choices = config.get("roles", {}).get(role) or []
        if len(choices) != slots:
            onboarded = bool(config.get("onboarded") and config.get("enabled_runners"))
            pool = (
                config.get("enabled_runners", [])
                if onboarded
                else [r for r in SUPPORTED_RUNNERS if detect_binary(r, config)["installed"]]
            )
            candidates = [HOST_AGENT] + [
                r for r in pool if not (mode == "read" and r in READ_ONLY_UNSUPPORTED)
            ]
            return EXIT_NEEDS_ROLE_CHOICE, {
                "status": "NEEDS_ROLE_CHOICE",
                "role": role,
                "role_description": ROLE_DESCRIPTIONS[role],
                "mode": mode,
                "slots": slots,
                "candidates": candidates,
                "message": (
                    "Ask the user once which agent should handle this role "
                    f"({HOST_AGENT} = the current agent's own fresh subagent). Save it with "
                    f"config --set-role {role}=<choice>, or pass --runner for this run only."
                ),
            }
        choice = choices[args.role_slot - 1]
        if choice == HOST_AGENT:
            return EXIT_USE_HOST, {
                "status": "USE_HOST",
                "role": role,
                "role_description": ROLE_DESCRIPTIONS[role],
                "mode": mode,
                "role_slot": args.role_slot,
                "message": (
                    "The user prefers the host agent for this role: run it in a fresh subagent "
                    f"of the current agent ({mode} only) instead of an external CLI."
                ),
            }
        args.runner = choice

    if args.runner and mode == "read" and canonical_runner(args.runner) in READ_ONLY_UNSUPPORTED:
        raise RouterError(f"Role '{role}' runs read-only, which {args.runner} cannot guarantee")
    return None


def config_view_payload(state_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    onboarded = bool(config.get("onboarded") and config.get("enabled_runners"))
    pool_slots = config.get("pool", {}).get("slots", [])
    return {
        "status": "ONBOARDED" if onboarded else "NEEDS_ONBOARDING",
        "onboarded": onboarded,
        "state_dir": str(state_dir),
        "enabled_runners": config.get("enabled_runners", []),
        "default_runner": config.get("default_runner"),
        "runner_paths": config.get("runner_paths", {}),
        "roles": config.get("roles", {}),
        "role_names": list(ROLE_MODES),
        "pool_slot_count": len(pool_slots),
        "pool_auto_fallback": bool(config.get("pool", {}).get("auto_fallback", True)),
    }


def cmd_onboard(args: argparse.Namespace, state_dir: Path) -> int:
    changed = args.enable is not None or args.default_runner is not None
    if args.scan and changed:
        raise ArgumentError("--scan is read-only and cannot be combined with configuration changes")
    with config_lock(state_dir) if changed else nullcontext():
        config = load_config(state_dir)
        if args.enable is not None:
            apply_enabled_runners(config, args.enable)
        if args.default_runner is not None:
            apply_default_runner(config, args.default_runner)
        if changed:
            save_config(state_dir, config)
    emit(onboarding_payload(state_dir, config))
    return 0


def parse_bin_assignment(value: str) -> tuple[str, str]:
    if "=" not in value:
        raise ArgumentError("--set-bin expects RUNNER=/path/to/executable")
    runner_raw, path = value.split("=", 1)
    runner = canonical_runner(runner_raw, error_cls=ArgumentError)
    if not path.strip():
        raise ArgumentError("--set-bin requires a non-empty path")
    return runner, path.strip()


def cmd_config(args: argparse.Namespace, state_dir: Path) -> int:
    changed = any(
        (
            args.set_enabled_runners is not None,
            args.set_default_runner is not None,
            bool(args.set_bin),
            bool(args.clear_bin),
            bool(args.set_role),
        )
    )

    with config_lock(state_dir) if changed else nullcontext():
        config = load_config(state_dir)
        old_paths = config["runner_paths"]
        for assignment in args.set_bin or []:
            runner, raw_path = parse_bin_assignment(assignment)
            if os.name == "nt" and runner == "opencode":
                info = windows_opencode(raw_path, "config")
                if not info["installed"]:
                    raise RouterError(info["error"])
                raw_path = info["path"]
            path = Path(raw_path).expanduser().resolve()
            if not is_executable(path):
                raise RouterError(f"Not executable: {path}")
            paths = dict(config.get("runner_paths", {}))
            paths[runner] = str(path)
            config["runner_paths"] = paths

        for runner_raw in args.clear_bin or []:
            runner = canonical_runner(runner_raw, error_cls=ArgumentError)
            paths = dict(config.get("runner_paths", {}))
            if runner in paths:
                del paths[runner]
                config["runner_paths"] = paths

        for raw in config["pool"]["slots"]:
            runner = canonical_runner(raw["runner"])
            if old_paths.get(runner) != config["runner_paths"].get(runner) and raw.get("billing") == "free":
                raw["billing"] = "unknown"
                raw.pop("free_binding", None)

        if args.set_enabled_runners is not None:
            apply_enabled_runners(config, args.set_enabled_runners)
        if args.set_default_runner is not None:
            apply_default_runner(config, args.set_default_runner)
        warnings: list[str] = []
        for assignment in args.set_role or []:
            warnings = apply_role(config, assignment)

        if changed:
            save_config(state_dir, config)
    if changed:
        payload = onboarding_payload(state_dir, config)
    else:
        payload = config_view_payload(state_dir, config)
    if warnings:
        payload["warnings"] = warnings
    emit(payload)
    return 0


def local_now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def parse_datetime_value(
    raw: str | None,
    *,
    end_of_day: bool = False,
    error_cls: type[RouterError] = RouterError,
) -> dt.datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            date_val = dt.date.fromisoformat(text)
        except ValueError as exc:
            raise error_cls(f"Invalid date '{raw}'. Expected YYYY-MM-DD or ISO datetime") from exc
        tz = local_now().tzinfo
        t = dt.time(23, 59, 59) if end_of_day else dt.time(0, 0, 0)
        return dt.datetime.combine(date_val, t, tzinfo=tz)
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise error_cls(f"Invalid datetime '{raw}'. Expected YYYY-MM-DD or ISO datetime") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local_now().tzinfo)
    return parsed


def parse_reset_time(
    raw: str | None,
    *,
    error_cls: type[RouterError] = RouterError,
) -> tuple[int, int]:
    if not raw:
        return 0, 0
    parts = raw.strip().split(":")
    if len(parts) != 2:
        raise error_cls(f"Invalid --reset-time '{raw}'. Expected HH:MM (e.g. 08:00)")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError as exc:
        raise error_cls(f"Invalid --reset-time '{raw}'. Expected HH:MM") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise error_cls(f"Invalid --reset-time '{raw}'. Hour must be 0-23, minute 0-59")
    return hour, minute


def parse_env_assignments(items: list[str] | None) -> dict[str, str]:
    refs = {}
    for item in items or []:
        target, sep, source = item.partition("=@")
        if not sep or not ENV_NAME.fullmatch(target) or not ENV_NAME.fullmatch(source):
            raise ArgumentError("--env requires TARGET=@SOURCE (variable names only)")
        refs[target] = source
    return refs


def parse_plain_env_assignments(items: list[str] | None) -> dict[str, str]:
    refs = {}
    for item in items or []:
        target, sep, source = item.partition("=@")
        if not sep or not ENV_NAME.fullmatch(target) or not ENV_NAME.fullmatch(source):
            raise ArgumentError("--plain-env requires TARGET=@SOURCE (variable names only)")
        if SENSITIVE_ENV_NAME.search(target) or SENSITIVE_ENV_NAME.search(source):
            raise ArgumentError(
                "Sensitive-looking variable name cannot use --plain-env; use --env TARGET=@SOURCE instead"
            )
        refs[target] = source
    return refs


def resolve_env(refs: dict[str, str]) -> dict[str, str]:
    if any(not os.environ.get(key) for key in refs.values()):
        raise RouterError("Missing or empty referenced environment variable")
    return {target: os.environ[source] for target, source in refs.items()}


def sensitive_sources(config: dict[str, Any]) -> set[str]:
    # Include disabled slots. Windows environment keys are case-insensitive.
    return {
        os.path.normcase(name)
        for slot in config["pool"]["slots"]
        for name in slot.get("env_refs", {}).values()
    }


def runner_environment(
    config: dict[str, Any], plain_refs: dict[str, str] | None = None,
    run_sources: set[str] | None = None,
) -> tuple[dict[str, str], set[str]]:
    # Never unreserve a name during fallback, even if its last mapping disappears.
    sources = run_sources if run_sources is not None else set()
    sources.update(sensitive_sources(config))
    if any(os.path.normcase(name) in sources for name in (plain_refs or {}).values()):
        raise RouterError("A sensitive source cannot be reused with --plain-env")
    env = os.environ.copy()
    secrets = {env.pop(name) for name in list(env) if os.path.normcase(name) in sources}
    return env, secret_variants(secrets)


def redact_env(env_map: dict[str, str]) -> dict[str, str]:
    return dict.fromkeys(env_map, "***")


def format_plain_env(refs: dict[str, str]) -> dict[str, str]:
    return {target: f"@{source}" for target, source in refs.items()}


def secret_variants(secrets: set[str]) -> set[str]:
    variants: set[str] = set()
    for value in secrets:
        if not value:
            continue
        escaped_ascii = json.dumps(value)[1:-1]
        escaped_utf8 = json.dumps(value, ensure_ascii=False)[1:-1]
        escaped_upper = re.sub(
            r"\\u[0-9a-f]{4}",
            lambda m: "\\u" + m.group(0)[2:].upper(),
            escaped_ascii,
        )
        candidates = [
            value,
            escaped_ascii,
            escaped_utf8,
            escaped_upper,
            repr(value)[1:-1],
            json.dumps(escaped_ascii)[1:-1],
            json.dumps(escaped_utf8, ensure_ascii=False)[1:-1],
            json.dumps(escaped_upper)[1:-1],
        ]
        if "/" in value:
            candidates.extend(
                [
                    escaped_ascii.replace("/", "\\/"),
                    escaped_utf8.replace("/", "\\/"),
                ]
            )
        for form in candidates:
            if form:
                variants.add(form)
    return variants


def scrub(text: str, secrets: set[str] | frozenset[str]) -> str:
    if not text or not secrets:
        return text
    for value in sorted(secrets, key=len, reverse=True):
        if value:
            text = text.replace(value, "***")
    return text


def extra_args_error(runner: str, extras: list[str]) -> str | None:
    if any(
        arg.partition("=")[0] in {"--model", "--profile", "-m", "-p"}
        or arg.startswith("-m")
        or (runner == "codex" and arg.startswith("-p"))
        for arg in extras
    ):
        return "Use --model or --profile instead of overriding them via --extra-arg"
    return None


def validate_target(runner: str, profile: str | None, extras: list[str]) -> None:
    if profile and runner not in PROFILE_RUNNERS:
        raise RouterError(f"Runner {runner} does not support --profile")
    err = extra_args_error(runner, extras)
    if err:
        raise RouterError(err)


def normalize_slot(raw: dict[str, Any]) -> dict[str, Any]:
    if any(raw.get(key) is not None and not isinstance(raw[key], str)
           for key in ("expires_at", "reset_time", "model", "profile")):
        raise RouterError("Invalid slot date, model or profile")
    quota_type = str(raw.get("quota_type") or "credit").strip().lower()
    if quota_type not in QUOTA_TYPES:
        quota_type = "credit"
    privacy = str(raw.get("privacy") or "private_ok").strip().lower()
    if privacy not in PRIVACY_LEVELS:
        raise RouterError("Invalid slot privacy")
    state = {**default_slot_state(), **(raw.get("state") if isinstance(raw.get("state"), dict) else {})}
    return {
        "slot_id": raw.get("slot_id"),
        "name": str(raw.get("name") or "").strip(),
        "runner": canonical_runner(str(raw.get("runner") or "")),
        "model": raw.get("model") or None,
        "profile": raw.get("profile") or None,
        "extra_args": [str(x) for x in (raw.get("extra_args") or [])],
        "env_refs": dict(raw.get("env_refs") or {}),
        "plain_env_refs": dict(raw.get("plain_env_refs") or {}),
        "billing": raw.get("billing") if raw.get("billing") in BILLING_TYPES else "unknown",
        "quota_type": quota_type,
        "expires_at": raw.get("expires_at") or None,
        "reset_time": raw.get("reset_time") or None,
        "priority": int(raw["priority"]) if raw.get("priority") is not None else QUOTA_DEFAULT_PRIORITIES[quota_type],
        "privacy": privacy,
        "enabled": raw.get("enabled", True) is True,
        "note": str(raw.get("note") or ""),
        "state": state,
    }


def find_slot(config: dict[str, Any], name: str) -> tuple[int, dict[str, Any]]:
    target = name.strip().lower()
    for idx, raw in enumerate(config.get("pool", {}).get("slots", [])):
        if str(raw.get("name") or "").strip().lower() == target:
            return idx, normalize_slot(raw)
    raise RouterError("Pool slot not found. Check pool status for available slots.")


def evaluate_slot(slot: dict[str, Any], now: dt.datetime | None = None) -> dict[str, Any]:
    now = now or local_now()
    state = slot["state"]
    expires_dt = parse_datetime_value(slot.get("expires_at"), end_of_day=True)
    if state.get("cooldown_until") is not None and not isinstance(state["cooldown_until"], str):
        raise RouterError("Invalid cooldown date")
    cooldown_dt = parse_datetime_value(state.get("cooldown_until"), end_of_day=False)
    days_until_expiry: int | None = None
    if expires_dt is not None:
        delta_seconds = (expires_dt - now).total_seconds()
        days_until_expiry = int(delta_seconds // 86400) if delta_seconds >= 0 else -1

    effective_status = "ready"
    reason: str | None = None
    cooldown_remaining_minutes: int | None = None
    if not slot.get("enabled", True):
        effective_status = "disabled"
        reason = "disabled"
    elif expires_dt is not None and now >= expires_dt:
        effective_status = "expired"
        reason = f"expired at {slot['expires_at']}"
    elif state.get("status") == "exhausted":
        effective_status = "exhausted"
        reason = "marked exhausted"
    elif state.get("status") == "cooldown" and cooldown_dt is not None and now < cooldown_dt:
        effective_status = "cooldown"
        cooldown_remaining_minutes = max(1, int((cooldown_dt - now).total_seconds() // 60) + 1)
        reason = f"cooldown until {cooldown_dt.isoformat()}"

    expiring_soon = days_until_expiry is not None and 0 <= days_until_expiry <= 3
    return {
        "effective_status": effective_status,
        "reason": reason,
        "days_until_expiry": days_until_expiry,
        "expiring_soon": expiring_soon,
        "cooldown_remaining_minutes": cooldown_remaining_minutes,
    }


def slot_sort_key(slot: dict[str, Any]) -> tuple[int, float, str]:
    expires_dt = parse_datetime_value(slot.get("expires_at"), end_of_day=True)
    expiry_ts = expires_dt.timestamp() if expires_dt is not None else float("inf")
    return (int(slot["priority"]), expiry_ts, slot["name"].lower())


def next_daily_reset(now: dt.datetime, reset_time: str | None) -> dt.datetime:
    hour, minute = parse_reset_time(reset_time)
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate = candidate + dt.timedelta(days=1)
    return candidate


def next_monthly_reset(now: dt.datetime) -> dt.datetime:
    year = now.year + (1 if now.month == 12 else 0)
    month = 1 if now.month == 12 else now.month + 1
    return now.replace(year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0)


def classify_failure(error_text: str | None) -> str | None:
    if not error_text or re.search(
        r"(?i)\b(?:timeout|timed out|deadline exceeded|50[0234]|529)\b|超时", error_text
    ):
        return None
    quota_detail_re = re.compile(
        r"(?:\binsufficient[_ ](?:quota|balance)\b|\bquota[_ ]exceeded\b|\bout of credits\b|"
        r"\byou exceeded your current quota\b|\bpayment required\b|"
        r"(?:今日|当日)?(?:免费)?(?:额度(?:已?用完|已耗尽|不足)|余额不足|积分不足))"
    )
    rate_limit_kind: str | None = None
    for line in error_text.casefold().splitlines():
        line = re.sub(r"^(?:(?:api |cli |request )?error:\s*)+", "", line.strip())
        if re.match(
            r"^(?:(?:http(?:/\d(?:\.\d)?)?|status(?: code)?)[: =]+402\b|402 payment required\b|"
            r"insufficient[_ ](?:quota|balance)\b|quota[_ ]exceeded\b|out of credits\b|"
            r"you exceeded your current quota\b|payment required\b|"
            r"(?:今日|当日)?(?:免费)?(?:额度(?:已?用完|已耗尽|不足)|余额不足|积分不足))",
            line,
        ):
            return "quota"
        if re.match(
            r"^(?:(?:http(?:/\d(?:\.\d)?)?|status(?: code)?)[: =]+429\b|"
            r"429(?:\s*[:=-]\s*|\s+)(?:too many requests|rate[_ ]limit|"
            r"insufficient[_ ](?:quota|balance)|quota[_ ]exceeded|you exceeded your current quota)\b|"
            r"rate[_ ]limit(?:[_ ](?:error|exceeded|reached))\b|too many requests\b|请求过于频繁|触发限流)",
            line,
        ):
            if quota_detail_re.search(line):
                return "quota"
            if re.search(r"\b(?:per day|daily|rpd|today)\b|每日|当日|今日", line):
                rate_limit_kind = "rate_limit_daily"
            elif rate_limit_kind is None:
                rate_limit_kind = "rate_limit"
    return rate_limit_kind


def apply_slot_outcome(
    config: dict[str, Any],
    slot_name: str,
    *,
    succeeded: bool,
    failure_kind: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    now = now or local_now()
    idx, slot = find_slot(config, slot_name)
    state = dict(slot["state"])
    state["last_used_at"] = now.replace(microsecond=0).isoformat()
    if succeeded:
        # A concurrent failure or manual mark may already have closed this slot.
        if evaluate_slot(slot, now)["effective_status"] == "ready":
            state.update(status="ready", cooldown_until=None, last_error=None)
        state["success_count"] = int(state.get("success_count", 0)) + 1
    else:
        state["fail_count"] = int(state.get("fail_count", 0)) + 1
        state["last_error"] = failure_kind or "runner_failed"
        quota_type = slot["quota_type"]
        if failure_kind == "quota":
            if quota_type == "daily":
                state["status"] = "cooldown"
                state["cooldown_until"] = next_daily_reset(now, slot.get("reset_time")).replace(microsecond=0).isoformat()
            elif quota_type == "monthly":
                state["status"] = "cooldown"
                state["cooldown_until"] = next_monthly_reset(now).replace(microsecond=0).isoformat()
            else:
                state["status"] = "exhausted"
                state["cooldown_until"] = None
        elif failure_kind == "rate_limit_daily":
            state["status"] = "cooldown"
            state["cooldown_until"] = next_daily_reset(now, slot.get("reset_time")).replace(microsecond=0).isoformat()
        elif failure_kind == "rate_limit":
            minutes = 60 if quota_type == "daily" else 15
            state["status"] = "cooldown"
            state["cooldown_until"] = (now + dt.timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
    slot["state"] = state
    config["pool"]["slots"][idx]["state"] = state
    return slot


NO_FREE = "No eligible explicitly free slots; paid, subscription, unknown and fallback slots are excluded."


def local_env_issue(slot, config):
    refs = slot["plain_env_refs"]
    if any(os.path.normcase(name) in sensitive_sources(config) for name in refs.values()):
        return "Sensitive source reserved; check --plain-env"
    if any(not os.environ.get(key) for key in (*slot["env_refs"].values(), *refs.values())):
        return "Missing or empty referenced environment variable"
    return None


def target_binding(config, slot, info):
    """Versioned change detector for local routing metadata, never credential values."""
    if not info["installed"] or not slot["slot_id"]:
        return None
    target = {key: slot[key] for key in (
        "slot_id", "runner", "model", "profile", "extra_args", "env_refs", "plain_env_refs",
        "quota_type", "expires_at", "reset_time",
    )}
    target.update(source=info["source"], binary=info["path"], real_path=os.path.realpath(info["path"]),
                  configured=config["runner_paths"].get(slot["runner"]))
    data = json.dumps(target, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "v1:" + hashlib.sha256(data).hexdigest()


def confirm_billing(config, raw):
    raw.pop("free_binding", None)
    if raw.get("billing") == "free":
        if not raw.get("slot_id"):
            raw["slot_id"] = uuid.uuid4().hex
        slot = normalize_slot(raw)
        binding = target_binding(config, slot, detect_binary(slot["runner"], config))
        if not binding:
            raise RouterError("Cannot confirm free billing without a local executable. Check the runner path first.")
        raw["free_binding"] = binding


def effective_billing(config, slot, raw, info):
    if slot["billing"] == "free":
        binding = raw.get("free_binding")
        if not binding or binding != target_binding(config, slot, info):
            return "unknown"
    return slot["billing"]


def free_issue(slot, raw):
    if slot["billing"] != "free":
        return "Missing or stale free confirmation. Verify the current target before setting --billing free."
    if raw.get("quota_type") not in QUOTA_TYPES or slot["quota_type"] == "fallback":
        return "Unknown or fallback quota type"
    if slot["quota_type"] == "expiring" and not parse_datetime_value(slot["expires_at"]):
        return "Expiring slot requires an expiry date"
    if not isinstance(raw.get("name"), str) or not slot["name"] or not isinstance(raw.get("state", {}), dict):
        return "Invalid slot"
    state = slot["state"]
    if state["status"] not in ("ready", "cooldown") or (
        state["status"] == "cooldown" and not parse_datetime_value(state["cooldown_until"])
    ):
        return "Invalid or unavailable slot state"
    if slot["extra_args"]:
        return "Free-only disallows extra arguments"
    if slot["reset_time"]:
        parse_reset_time(slot["reset_time"])
    for target in (slot["model"], slot["profile"] or "default"):
        if not isinstance(target, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./:@+-]*", target):
            return "Free-only requires a specific model and safe target identifiers"
    return None


def select_pool_candidates(
    config: dict[str, Any],
    *,
    mode: str,
    privacy: str,
    runner_filter: str | None = None,
    profile_override: str | None = None,
    free_only: bool = False,
    workspace: Path | None = None,
    binaries: dict[str, dict[str, Any]] | None = None,
    now: dt.datetime | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    now = now or local_now()
    canonical_filter = canonical_runner(runner_filter) if runner_filter else None
    ready: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    if binaries is None:
        binaries = {}
    normalized = [(normalize_slot(raw), raw) for raw in config.get("pool", {}).get("slots", [])]
    normalized.sort(key=lambda pair: slot_sort_key(pair[0]))

    for slot, raw in normalized:
        eval_info = evaluate_slot(slot, now=now)
        effective_profile = profile_override or slot["profile"]
        extra_err = extra_args_error(slot["runner"], slot["extra_args"])
        skip_reason: str | None = None
        if canonical_filter and slot["runner"] != canonical_filter:
            skip_reason = f"runner mismatch ({slot['runner']} != {canonical_filter})"
        elif eval_info["effective_status"] != "ready":
            skip_reason = eval_info["reason"] or eval_info["effective_status"]
        elif privacy == "private" and slot["privacy"] == "public_only":
            skip_reason = "public_only slot skipped for private task"
        elif config.get("onboarded") and slot["runner"] not in config["enabled_runners"]:
            skip_reason = "runner is not enabled"
        elif effective_profile and slot["runner"] not in PROFILE_RUNNERS:
            skip_reason = f"runner {slot['runner']} does not support --profile"
        elif extra_err:
            skip_reason = extra_err
        elif mode == "read" and slot["runner"] in READ_ONLY_UNSUPPORTED:
            skip_reason = f"runner {slot['runner']} does not support read-only mode"
        else:
            runner = slot["runner"]
            if runner not in binaries:
                binaries[runner] = detect_binary(runner, config, workspace)
            binary_info = binaries[runner]
            slot["billing"] = effective_billing(config, slot, raw, binary_info)
            if free_only:
                skip_reason = free_issue(slot, raw) or local_env_issue(slot, config)
            if not binary_info["installed"]:
                skip_reason = binary_info["error"] or f"runner {slot['runner']} not installed"

        if skip_reason:
            skipped.append(
                {
                    "name": slot["name"],
                    "runner": slot["runner"],
                    "priority": slot["priority"],
                    "status": eval_info["effective_status"],
                    "reason": skip_reason,
                }
            )
        else:
            ready.append(slot)
    return ready, skipped


def pool_status_payload(config: dict[str, Any], now: dt.datetime | None = None) -> dict[str, Any]:
    now = now or local_now()
    normalized = [(normalize_slot(raw), raw) for raw in config.get("pool", {}).get("slots", [])]
    normalized.sort(key=lambda pair: slot_sort_key(pair[0]))
    items: list[dict[str, Any]] = []
    alerts: list[str] = []
    ready_count = 0
    onboarded = bool(config.get("onboarded"))
    enabled_runners = set(config.get("enabled_runners", []))
    for slot, raw in normalized:
        eval_info = evaluate_slot(slot, now=now)
        binary_info = detect_binary(slot["runner"], config)
        installed = bool(binary_info["installed"])
        runner_enabled = (not onboarded) or (slot["runner"] in enabled_runners)
        profile_supported = (not slot["profile"]) or (slot["runner"] in PROFILE_RUNNERS)
        extra_err = extra_args_error(slot["runner"], slot["extra_args"])
        effective_status = eval_info["effective_status"]
        reason = eval_info["reason"]
        if effective_status == "ready":
            if not runner_enabled:
                effective_status = "runner-off"
                reason = "runner is not enabled"
            elif not profile_supported:
                effective_status = "bad-profile"
                reason = f"runner {slot['runner']} does not support --profile"
            elif extra_err:
                effective_status = "bad-config"
                reason = extra_err
            elif not installed:
                effective_status = "no-cli"
                reason = binary_info["error"] or f"runner {slot['runner']} not installed"
            else:
                ready_count += 1
        if eval_info["expiring_soon"] and effective_status in ("ready", "cooldown"):
            alerts.append(
                f"Slot '{slot['name']}' expires in {eval_info['days_until_expiry']} day(s) ({slot['expires_at']}); use it first!"
            )
        items.append(
            {
                "name": slot["name"],
                "runner": slot["runner"],
                "installed": installed,
                "runner_enabled": runner_enabled,
                "profile_supported": profile_supported,
                "model": slot["model"],
                "profile": slot["profile"],
                "extra_args": slot["extra_args"],
                "env": redact_env(slot["env_refs"]),
                "plain_env": format_plain_env(slot["plain_env_refs"]),
                "billing": effective_billing(config, slot, raw, binary_info),
                "quota_type": slot["quota_type"],
                "priority": slot["priority"],
                "privacy": slot["privacy"],
                "enabled": slot["enabled"],
                "expires_at": slot["expires_at"],
                "reset_time": slot["reset_time"],
                "note": slot["note"],
                **eval_info,
                "effective_status": effective_status,
                "reason": reason,
                "state": slot["state"],
            }
        )
    return {
        "status": "OK",
        "auto_fallback": bool(config.get("pool", {}).get("auto_fallback", True)),
        "default_runner": config.get("default_runner"),
        "total_slots": len(items),
        "ready_slots": ready_count,
        "alerts": alerts,
        "slots": items,
    }


def format_pool_table(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(
        f"Pool slots: {payload['ready_slots']}/{payload['total_slots']} ready | "
        f"auto_fallback={payload['auto_fallback']} | default_runner={payload['default_runner'] or 'ask'}"
    )
    if payload["alerts"]:
        lines.append("Alerts:")
        for alert in payload["alerts"]:
            lines.append(f"  ! {alert}")
    if not payload["slots"]:
        lines.append(f"(no slots configured; from the Skill root: {ENTRY} pool add my-slot --runner codex)")
        return "\n".join(lines)
    header = f"{'PRI':<4} {'NAME':<22} {'RUNNER':<10} {'MODEL/PROFILE':<22} {'BILLING':<12} {'TYPE':<9} {'STATUS':<11} {'EXPIRES':<11} {'PRIVACY':<11} {'OK/ERR'}"
    lines.append(header)
    lines.append("-" * len(header))
    for item in payload["slots"]:
        target = item["model"] or (f"profile:{item['profile']}" if item["profile"] else "-")
        status = item["effective_status"]
        if status == "ready" and not item["installed"]:
            status = "no-cli"
        elif status == "cooldown" and item["cooldown_remaining_minutes"] is not None:
            status = f"cd:{item['cooldown_remaining_minutes']}m"
        expires = item["expires_at"] or "-"
        if item["expiring_soon"]:
            expires = f"{expires}*"
        counts = f"{item['state']['success_count']}/{item['state']['fail_count']}"
        lines.append(
            f"{item['priority']:<4} {item['name'][:22]:<22} {item['runner']:<10} "
            f"{target[:22]:<22} {item['billing']:<12} {item['quota_type']:<9} {status:<11} {expires[:11]:<11} "
            f"{item['privacy']:<11} {counts}"
        )
    return "\n".join(lines)


def invocation_environment(env, overrides, runner, binary, directory):
    if os.name == "nt":
        overrides = {key.upper(): value for key, value in overrides.items()}
    env.update(overrides)
    env.pop("OLDPWD", None)
    env["PWD"] = str(directory)
    if runner == "codex":
        extra = Path(binary).parent.parent / "codex-path"
        if extra.is_dir():
            current = env.get("PATH", "")
            env["PATH"] = f"{current}{os.pathsep}{extra}" if current else str(extra)


def probe_slot(config, slot, binary):
    """One fixed read-only challenge. Never use task prompts, sessions, logs or fallback."""
    runner = slot["runner"]
    env, variants = runner_environment(config, slot["plain_env_refs"])
    marker = "YAORA_" + uuid.uuid4().hex[:12]
    prompt = "Do not use tools or access files. Reply only with " + marker
    with tempfile.TemporaryDirectory(prefix="yaora-check-") as directory:
        # Do not forward a shell's previous workspace to tools via PWD.
        env.pop("OLDPWD", None)
        env["PWD"] = directory
        profile = slot["profile"]
        capabilities = None
        if runner == "dsh":
            profile = profile or "headless"
            capabilities = probe_dsh_capabilities(binary, profile, env=env, variants=variants, cwd=directory)
        command, stdin_input, overrides = build_invocation(
            runner, binary, Path(directory), prompt, None, "read", capabilities,
            model=slot["model"], profile=profile, extra_env=resolve_env(slot["env_refs"]),
            plain_env=resolve_env(slot["plain_env_refs"]),
        )
        invocation_environment(env, overrides, runner, binary, directory)
        if runner == "opencode":
            env["OPENCODE_PERMISSION"] = '{"*":"deny"}'
        proc = run_process(command, cwd=directory, env=env, stdin_input=stdin_input, timeout=60)
        parsed = parse_runner_output(runner, proc.stdout, proc.stderr, proc.returncode, None, mode="read")
        if parsed["status"] == "completed" and parsed["response"].strip() == marker:
            return None
        if proc.returncode == 124:
            return "timeout"
        return classify_failure(parsed["error"]) or "CLI failure or unexpected reply"


def check_slot(args, config):
    idx, slot = find_slot(config, args.name)
    raw = config["pool"]["slots"][idx]
    single = {**config, "pool": {**config["pool"], "slots": [raw]}}
    workspace = resolve_workspace(args.workspace)
    info = detect_binary(slot["runner"], config, workspace)
    _, skipped = select_pool_candidates(single, mode="read", privacy="public", workspace=workspace,
                                        binaries={slot["runner"]: info})
    slot["billing"] = effective_billing(config, slot, raw, info)
    issue = skipped[0]["reason"] if skipped else local_env_issue(slot, config)
    restriction = issue or free_issue(slot, raw) or info["error"]
    payload = {
        "slot": slot["name"], "runner": slot["runner"], "model": slot["model"],
        "billing": slot["billing"], "binary_source": info["source"],
        "local": "blocked" if issue else "ready", "reason": issue,
        "free_eligible": restriction is None, "free_reason": restriction,
        "call": "unverified",
    }
    if args.probe and restriction:
        payload["reason"] = restriction
    elif args.probe:
        try:
            failure = probe_slot(config, slot, info["path"])
        except (RouterError, OSError, ValueError, subprocess.TimeoutExpired):
            failure = "Probe could not complete; check CLI installation and configuration"
        payload.update(call="failed" if failure else "verified", reason=failure)
    failed = bool(issue or (args.probe and payload["call"] != "verified"))
    emit({"status": "CHECK_FAILED" if failed else "OK", **payload})
    return int(failed)


def cmd_pool(args: argparse.Namespace, state_dir: Path) -> int:
    action = args.pool_action
    if action == "policy" and args.auto_fallback is None:
        action = "status"
    if action == "check":
        return check_slot(args, load_config(state_dir))
    if action not in ("status", "list", "next"):
        with config_lock(state_dir):
            config = load_config(state_dir, migrate=action == "migrate-env")
            update_pool(args, config)
            save_config(state_dir, config)
        emit(pool_status_payload(config))
        return 0

    config = load_config(state_dir)

    if action in ("status", "list"):
        payload = pool_status_payload(config)
        if getattr(args, "table", False):
            print(format_pool_table(payload))
        else:
            emit(payload)
        return 0

    if action == "next":
        runner_filter = canonical_runner(args.runner, error_cls=ArgumentError) if args.runner else None
        profile_override = getattr(args, "profile", None)
        if args.free_only and profile_override is not None:
            raise ArgumentError("--free-only forbids --profile overrides")
        if profile_override is not None and not profile_override.strip():
            raise ArgumentError("Empty --profile")
        ready, skipped = select_pool_candidates(
            config,
            mode=args.mode,
            privacy=args.privacy,
            runner_filter=runner_filter,
            profile_override=profile_override, free_only=args.free_only, workspace=resolve_workspace(args.workspace),
        )
        payload = {
            "status": "OK" if ready else "POOL_EXHAUSTED",
            **({"message": NO_FREE} if args.free_only and not ready else {}),
            "selected": (
                {
                    **ready[0],
                    "env": redact_env(ready[0]["env_refs"]),
                    "plain_env": format_plain_env(ready[0]["plain_env_refs"]),
                }
                if ready
                else None
            ),
            "candidates": [s["name"] for s in ready],
            "skipped": skipped,
        }
        emit(payload)
        return 0 if ready else EXIT_POOL_EXHAUSTED

    raise ArgumentError("Unknown pool action")


def update_pool(args: argparse.Namespace, config: dict[str, Any]) -> None:
    action = args.pool_action
    if action == "migrate-env":
        return
    if action == "add":
        name = args.name.strip()
        if not name:
            raise ArgumentError("Slot name cannot be empty")
        for existing in config["pool"]["slots"]:
            if str(existing.get("name") or "").strip().lower() == name.lower():
                raise RouterError(f"Pool slot already exists: {name}. Use 'pool update' to modify it.")
        runner = canonical_runner(args.runner, error_cls=ArgumentError)
        if args.expires:
            parse_datetime_value(args.expires, end_of_day=True, error_cls=ArgumentError)
        if args.reset_time:
            parse_reset_time(args.reset_time, error_cls=ArgumentError)
        env_map = parse_env_assignments(args.env)
        plain_env_map = parse_plain_env_assignments(getattr(args, "plain_env", None))
        if set(env_map) & set(plain_env_map):
            raise ArgumentError("Cannot specify the same target variable in both --env and --plain-env")
        quota_type = args.quota_type
        priority = args.priority if args.priority is not None else QUOTA_DEFAULT_PRIORITIES[quota_type]
        slot = {
            "slot_id": uuid.uuid4().hex,
            "name": name,
            "runner": runner,
            "model": args.model,
            "profile": args.profile,
            "extra_args": list(args.extra_arg or []),
            "env_refs": env_map,
            "plain_env_refs": plain_env_map,
            "billing": args.billing,
            "quota_type": quota_type,
            "expires_at": args.expires,
            "reset_time": args.reset_time,
            "priority": priority,
            "privacy": args.privacy,
            "enabled": not args.disabled,
            "note": args.note or "",
            "state": default_slot_state(),
        }
        validate_target(runner, args.profile, slot["extra_args"])
        check_env_targets(slot)
        confirm_billing(config, slot)
        config["pool"]["slots"].append(slot)
        return

    if action == "update":
        if args.enable and args.disable:
            raise ArgumentError("Cannot combine --enable and --disable")
        idx, slot = find_slot(config, args.name)
        if args.runner is not None:
            slot["runner"] = canonical_runner(args.runner, error_cls=ArgumentError)
        if args.model is not None:
            slot["model"] = args.model or None
        if args.profile is not None:
            slot["profile"] = args.profile or None
        if args.extra_arg is not None:
            slot["extra_args"] = list(args.extra_arg)
        if args.clear_extra_args:
            slot["extra_args"] = []
        if args.clear_env:
            slot["env_refs"] = {}
        if getattr(args, "clear_plain_env", False):
            slot["plain_env_refs"] = {}
        new_env = parse_env_assignments(args.env) if args.env else {}
        new_plain = (
            parse_plain_env_assignments(getattr(args, "plain_env", None))
            if getattr(args, "plain_env", None)
            else {}
        )
        if set(new_env) & set(new_plain):
            raise ArgumentError("Cannot specify the same target variable in both --env and --plain-env")
        if new_env:
            slot["env_refs"].update(new_env)
            for k in new_env:
                slot["plain_env_refs"].pop(k, None)
        if new_plain:
            overlap = set(new_plain) & set(slot["env_refs"])
            if overlap:
                raise ArgumentError(
                    "Target already configured as sensitive --env; pass --clear-env to replace with --plain-env"
                )
            slot["plain_env_refs"].update(new_plain)
        if args.quota_type is not None:
            slot["quota_type"] = args.quota_type
        if args.expires is not None:
            if args.expires.strip().lower() in ("", "none", "null"):
                slot["expires_at"] = None
            else:
                parse_datetime_value(args.expires, end_of_day=True, error_cls=ArgumentError)
                slot["expires_at"] = args.expires
        if args.reset_time is not None:
            if args.reset_time.strip().lower() in ("", "none", "null"):
                slot["reset_time"] = None
            else:
                parse_reset_time(args.reset_time, error_cls=ArgumentError)
                slot["reset_time"] = args.reset_time
        if args.priority is not None:
            slot["priority"] = args.priority
        if args.privacy is not None:
            slot["privacy"] = args.privacy
        if args.note is not None:
            slot["note"] = args.note
        if args.enable:
            slot["enabled"] = True
        if args.disable:
            slot["enabled"] = False
        validate_target(slot["runner"], slot["profile"], slot["extra_args"])
        original = normalize_slot(config["pool"]["slots"][idx])
        if args.billing is not None:
            slot["billing"] = args.billing
        elif any(slot[k] != original[k] for k in (
            "runner", "model", "profile", "env_refs", "plain_env_refs", "extra_args",
            "quota_type", "expires_at", "reset_time",
        )):
            slot["billing"] = "unknown"
        raw = config["pool"]["slots"][idx]
        raw.update(slot)
        check_env_targets(raw)
        if args.billing is not None or slot["billing"] != "free":
            confirm_billing(config, raw)
        return

    if action == "remove":
        idx, _ = find_slot(config, args.name)
        config["pool"]["slots"].pop(idx)
        return

    if action == "reset":
        if args.all and args.name:
            raise ArgumentError("Cannot combine a slot name with --all")
        if args.all:
            for idx, raw in enumerate(config["pool"]["slots"]):
                slot = normalize_slot(raw)
                slot["state"]["status"] = "ready"
                slot["state"]["cooldown_until"] = None
                slot["state"]["last_error"] = None
                config["pool"]["slots"][idx].update(slot)
        elif args.name:
            idx, slot = find_slot(config, args.name)
            slot["state"]["status"] = "ready"
            slot["state"]["cooldown_until"] = None
            slot["state"]["last_error"] = None
            config["pool"]["slots"][idx].update(slot)
        else:
            raise ArgumentError("Specify a slot name or --all")
        return

    if action == "mark":
        if args.cooldown_minutes is not None and args.cooldown_minutes <= 0:
            raise ArgumentError("--cooldown-minutes must be greater than zero")
        idx, slot = find_slot(config, args.name)
        now = local_now()
        slot["state"]["status"] = args.status
        if args.status == "cooldown":
            minutes = args.cooldown_minutes if args.cooldown_minutes is not None else 60
            slot["state"]["cooldown_until"] = (now + dt.timedelta(minutes=minutes)).replace(microsecond=0).isoformat()
        else:
            slot["state"]["cooldown_until"] = None
        config["pool"]["slots"][idx].update(slot)
        return

    if action == "policy":
        if args.auto_fallback is not None:
            config["pool"]["auto_fallback"] = args.auto_fallback == "on"
        return

    raise ArgumentError(f"Unknown pool action: {action}")


def resolve_workspace(raw: str) -> Path:
    workspace = Path(raw).expanduser().resolve()
    if not workspace.is_dir():
        raise RouterError(f"Workspace is not a directory: {workspace}")
    return workspace


def compose_prompt(prompt: str, workspace: Path, mode: str, files: list[str]) -> str:
    resolved_files: list[str] = []
    for raw in files:
        path = Path(raw).expanduser()
        resolved = path.resolve() if path.is_absolute() else (workspace / path).resolve()
        if not resolved.is_file():
            raise RouterError(f"Entry file does not exist: {resolved}")
        if not resolved.is_relative_to(workspace):
            raise RouterError("Entry file must be inside the workspace")
        resolved_files.append(resolved.relative_to(workspace).as_posix())
    lines = [
        prompt.strip(),
        "",
        "[yaora-codex-router runtime context]",
        "Workspace: . (current working directory)",
        f"Mode: {mode}",
    ]
    if resolved_files:
        lines.append("Entry files to inspect first: " + ", ".join(resolved_files))
    if mode == "read":
        lines.append("Read only: do not create, edit, delete, or otherwise modify files; avoid side-effecting commands.")
    else:
        lines.append("Keep all changes inside the workspace and within the requested scope.")
    lines.extend(
        [
            "Final report: summarize changes or findings, list files involved, give exact verification commands and results, and identify anything blocked or unverified.",
        ]
    )
    return "\n".join(lines)


def build_invocation(
    runner: str,
    binary: str,
    workspace: Path,
    prompt: str,
    session_id: str | None,
    mode: str,
    dsh_capabilities: dict[str, Any] | None,
    *,
    model: str | None = None,
    profile: str | None = None,
    extra_args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    plain_env: dict[str, str] | None = None,
) -> tuple[list[str], str | None, dict[str, str]]:
    validate_target(runner, profile, extra_args or [])
    env: dict[str, str] = {**(plain_env or {}), **(extra_env or {})}
    stdin_input: str | None = None
    extras = list(extra_args or [])

    if runner == "claude":
        cmd = [binary]
        if session_id:
            cmd.extend(["--resume", session_id])
        if model:
            cmd.extend(["--model", model])
        if extras:
            cmd.extend(extras)
        cmd.extend(["-p", prompt, "--output-format", "json"])
        cmd.extend(
            ["--permission-mode", "plan", "--permission-prompts", "none"]
            if mode == "read"
            else ["--dangerously-skip-permissions"]
        )
        return cmd, stdin_input, env

    if runner == "workbuddy":
        cmd = [binary]
        if session_id:
            cmd.extend(["--resume", session_id])
        if model:
            cmd.extend(["--model", model])
        if extras:
            cmd.extend(extras)
        cmd.extend(["-p", prompt, "--output-format", "json"])
        cmd.extend(
            ["--permission-mode", "plan", "-y"]
            if mode == "read"
            else ["--permission-mode", "bypassPermissions", "-y"]
        )
        env["CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
        if mode == "write":
            env["CODEBUDDY_IS_SANDBOX"] = "1"
        return cmd, stdin_input, env

    if runner == "antigravity":
        cmd = [binary]
        if session_id:
            cmd.extend(["--conversation", session_id])
        if model:
            cmd.extend(["--model", model])
        if extras:
            cmd.extend(extras)
        cmd.extend(["-p", prompt, "--output-format", "json"])
        cmd.extend(["--mode", "plan"] if mode == "read" else ["--dangerously-skip-permissions"])
        return cmd, stdin_input, env

    if runner == "codex":
        if mode == "read":
            permission = ["-c", 'sandbox_mode="read-only"'] if session_id else ["--sandbox", "read-only"]
        else:
            permission = ["--dangerously-bypass-approvals-and-sandbox"]
        overrides: list[str] = []
        if profile:
            overrides.extend(["--profile", profile])
        if model:
            overrides.extend(["--model", model])
        if extras:
            overrides.extend(extras)
        if session_id:
            cmd = [binary, "exec", "resume", "--json", "--skip-git-repo-check", *permission, *overrides, session_id, "-"]
        else:
            cmd = [binary, "exec", "--cd", ".", "--json", "--skip-git-repo-check", *permission, *overrides, "-"]
        return cmd, prompt, env

    if runner == "grok":
        cmd = [binary, "--cwd", "."]
        if session_id:
            cmd.extend(["--resume", session_id])
        if model:
            cmd.extend(["--model", model])
        if extras:
            cmd.extend(extras)
        cmd.extend(["-p", prompt, "--output-format", "json"])
        cmd.extend(["--permission-mode", "plan"] if mode == "read" else ["--always-approve"])
        return cmd, stdin_input, env

    if runner == "kimi":
        if mode == "read":
            raise RouterError(
                "Kimi Code non-interactive mode uses auto permissions and cannot guarantee read-only"
            )
        cmd = [binary]
        if session_id:
            cmd.extend(["-S", session_id])
        if model:
            cmd.extend(["--model", model])
        if extras:
            cmd.extend(extras)
        cmd.extend(["-p", prompt, "--output-format", "stream-json"])
        return cmd, stdin_input, env

    if runner == "opencode":
        cmd = [binary, "run", "--format", "json", "--dir", "."]
        if session_id:
            cmd.extend(["--session", session_id])
        if model:
            cmd.extend(["--model", model])
        if mode == "read":
            cmd.extend(["--agent", "plan"])
        if extras:
            cmd.extend(extras)
        cmd.append(prompt)
        permission = {
            "*": "allow",
            "edit": "deny" if mode == "read" else "allow",
            "bash": "deny" if mode == "read" else "allow",
            "external_directory": "deny" if mode == "read" else "allow",
            "question": "deny",
        }
        env["OPENCODE_PERMISSION"] = json.dumps(permission, separators=(",", ":"))
        return cmd, stdin_input, env

    if runner == "dsh":
        capabilities = dsh_capabilities or {}
        if not capabilities.get("json"):
            raise RouterError("This DSH headless installation lacks --json; upgrade DSH to use yaora-codex-router")
        if session_id and not capabilities.get("resume"):
            raise RouterError("This DSH headless installation lacks --session-id; upgrade DSH to resume sessions")
        cmd = [binary, "--profile", profile or "headless"]
        permission = "read-only" if mode == "read" else "danger-full-access"
        if capabilities.get("permission_flag"):
            cmd.extend(["--permission-mode", permission])
        else:
            env["DSH_PERMISSION_MODE"] = permission
        if capabilities.get("approval_flag"):
            cmd.extend(["--approval-policy", "never"])
        if model:
            cmd.extend(["--model", model])
        if extras:
            cmd.extend(extras)
        if session_id:
            cmd.extend(["--session-id", session_id])
        cmd.extend(["--json", "-"])
        return cmd, prompt, env

    if runner == "cursor":
        cmd = [binary, "-p", "--output-format", "json", "--workspace", ".", "--trust"]
        if session_id:
            cmd.extend(["--resume", session_id])
        if model:
            cmd.extend(["--model", model])
        if extras:
            cmd.extend(extras)
        cmd.extend(["--mode", "plan"] if mode == "read" else ["--force"])
        return cmd, prompt, env

    raise RouterError(f"Unsupported runner: {runner}")


def resume_command(
    runner: str,
    binary: str,
    session_id: str | None,
    source: str | None = None,
) -> str | None:
    if not session_id:
        return None
    # Pin the executable even when its basename is also found on PATH.
    argv = [part.format(bin=binary, sid=session_id) for part in RESUME_TEMPLATES[runner]]
    if any(any(c in arg for c in "\r\n\0") for arg in argv):
        return None
    if RESUME_SHELL == "powershell":
        # Avoid ambiguous smart quotes and a second round of batch-file parsing.
        if any(any(c in arg for c in "\u2018\u2019\u201a\u201b") for arg in argv):
            return None
        if binary.lower().endswith((".cmd", ".bat")) and not re.fullmatch(r"[\w.:-]+", session_id):
            return None
        return "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
    return shlex.join(argv)


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps({"contract_version": CONTRACT_VERSION, **payload}, ensure_ascii=False, indent=2))


def redact_command(command: list[str], prompt: str) -> list[str]:
    return ["<prompt>" if part == prompt else part for part in command]


def json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        value = json.loads(stripped)
        if isinstance(value, dict):
            return value
    except json.JSONDecodeError:
        pass
    for line in reversed(stripped.splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def json_events(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def nested_session_id(value: Any) -> str | None:
    if not isinstance(value, dict):
        return None
    for key in ("sessionID", "sessionId", "session_id", "conversation_id", "thread_id"):
        item = value.get(key)
        if isinstance(item, str) and item:
            return item
    for key in ("part", "session", "final", "result", "init"):
        nested = nested_session_id(value.get(key))
        if nested:
            return nested
    return None


def error_message(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("message", "error", "reason", "content"):
            found = error_message(value.get(key))
            if found:
                return found
        for key in ("data", "error"):
            found = error_message(value.get(key))
            if found:
                return found
    return str(value)


def parse_runner_output(
    runner: str,
    raw_out: str,
    raw_err: str,
    exit_code: int,
    previous_session: str | None,
    *,
    mode: str = "write",
) -> dict[str, Any]:
    session_id = previous_session
    response = ""
    error: str | None = None
    protocol_ok = True
    workbuddy_text = False

    if runner in ("claude", "workbuddy", "antigravity", "cursor"):
        obj = json_object(raw_out)
        if not obj:
            text = raw_out.strip()
            workbuddy_text = (
                runner == "workbuddy"
                and mode == "read"
                and previous_session is None
                and exit_code == 0
                and not raw_err.strip()
                and bool(text)
                and not text.startswith(("{", "["))
                and not re.match(r"(?i)^(?:error:|fatal:|login required)", text)
                and classify_failure(text) is None
            )
            if workbuddy_text:
                response = text
            else:
                protocol_ok = False
                error = "CLI did not return a JSON result"
        elif runner == "antigravity":
            session_id = obj.get("conversation_id") or session_id
            response = str(obj.get("response") or "")
            if obj.get("status") != "SUCCESS":
                error = error_message(obj.get("error") or obj.get("status"))
        else:
            session_id = obj.get("session_id") or nested_session_id(obj) or session_id
            response = str(obj.get("result") or "")
            if obj.get("is_error") or (
                runner == "cursor" and obj.get("subtype") not in (None, "success")
            ):
                error = (
                    error_message(obj.get("error") or response or obj.get("subtype"))
                    or "CLI reported an error"
                )

    elif runner == "grok":
        obj = json_object(raw_out)
        if not obj:
            protocol_ok = False
            error = "CLI did not return a JSON result"
        else:
            session_id = obj.get("sessionId") or nested_session_id(obj) or session_id
            response = str(obj.get("text") or "")
            if obj.get("type") == "error":
                error = error_message(obj.get("message") or obj)
            elif obj.get("stopReason") in ("cancelled", "refusal", "error", "error_during_execution"):
                error = error_message(obj.get("message") or obj.get("stopReason"))
            protocol_ok = bool(session_id and (response or error))

    elif runner == "kimi":
        chunks: list[str] = []
        for event in json_events(raw_out):
            session_id = nested_session_id(event) or session_id
            if event.get("type") == "session.resume_hint" and event.get("session_id"):
                session_id = str(event["session_id"])
            if event.get("role") == "assistant" and event.get("content"):
                content = event["content"]
                if isinstance(content, str):
                    chunks.append(content)
                elif isinstance(content, list):
                    chunks.extend(
                        str(block["text"])
                        for block in content
                        if isinstance(block, dict) and block.get("type") == "text" and block.get("text")
                    )
            elif event.get("type") == "error" or event.get("role") == "error":
                error = error_message(event.get("content") or event.get("message") or event)
        response = "\n".join(chunks).strip()
        protocol_ok = bool(session_id and (chunks or error))

    elif runner == "codex":
        messages: list[str] = []
        for event in json_events(raw_out):
            session_id = nested_session_id(event) or session_id
            event_type = event.get("type")
            if event_type == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
                    messages.append(str(item["text"]))
            elif event_type in ("turn.failed", "error"):
                error = error_message(event.get("error") or event.get("message")) or "Codex turn failed"
        response = messages[-1] if messages else ""
        protocol_ok = bool(session_id and (messages or error))

    elif runner == "opencode":
        chunks: list[str] = []
        for event in json_events(raw_out):
            session_id = nested_session_id(event) or session_id
            event_type = event.get("type")
            part = event.get("part") if isinstance(event.get("part"), dict) else {}
            if event_type == "text" and part.get("text"):
                chunks.append(str(part["text"]))
            elif event_type == "error":
                error = error_message(event.get("error") or event.get("message") or event)
        response = "".join(chunks)
        protocol_ok = bool(session_id and (chunks or error))

    elif runner == "dsh":
        chunks: list[str] = []
        final: dict[str, Any] | None = None
        turn_reason: Any = None
        for event in json_events(raw_out):
            session_id = nested_session_id(event) or session_id
            event_type = event.get("type")
            if event_type == "text" and event.get("text"):
                chunks.append(str(event["text"]))
            elif event_type == "status" and event.get("phase") == "turn_end":
                turn_reason = event.get("reason")
            elif event_type == "final":
                final = event
            elif event_type == "error":
                error = error_message(event.get("message") or event.get("error") or event)
        if final:
            response = str(final.get("text") or "")
            reason = final.get("reason") or turn_reason
            if reason is not None and (
                not isinstance(reason, dict) or reason.get("kind") != "completed"
            ):
                error = error_message(reason) or "DSH final reason is not completed"
            elif reason is None and exit_code != 0 and not error:
                error = "DSH run did not complete"
        else:
            response = "".join(chunks)
            if not error:
                error = "DSH stream ended without a final event"
        protocol_ok = bool(session_id and final and not error)

    if not isinstance(session_id, str):
        session_id = None  # Never persist nested, unsanitized protocol data as a session ID.
    status = (
        "completed"
        if exit_code == 0 and protocol_ok and not error and (session_id or workbuddy_text) and response.strip()
        else "failed"
    )
    if status == "failed":
        if not error:
            if not protocol_ok:
                error = "Runner returned an invalid or incomplete response"
            elif not session_id:
                error = "Runner did not return a session ID"
            elif not response.strip():
                error = "Runner returned an empty response"
            elif exit_code != 0:
                error = f"Runner exited with code {exit_code}"
            else:
                error = "Runner failed"
        stderr_detail = raw_err.strip()[-2000:]
        if stderr_detail and (not error or stderr_detail not in error):
            error = f"{error}\n{stderr_detail}" if error else stderr_detail
    return {
        "status": status,
        "session_id": session_id,
        "response": response,
        "error": error,
    }


class WindowsJob:
    """Attach a suspended process before it can spawn a pipe-holding child."""

    def __init__(self):
        import ctypes as ct
        from ctypes import wintypes as wt

        api = ct.WinDLL("kernel32", use_last_error=True)

        def function(name, returns, *args):
            fn = getattr(api, name)
            fn.restype = returns
            fn.argtypes = args
            return fn

        handle, number, boolean = wt.HANDLE, wt.DWORD, wt.BOOL
        pointer = ct.c_void_p
        self.assign = function("AssignProcessToJobObject", boolean, handle, handle)
        self.set_info = function("SetInformationJobObject", boolean, handle, number, pointer, number)
        self.terminate = function("TerminateJobObject", boolean, handle, number)
        self.close = function("CloseHandle", boolean, handle)
        self.snapshot = function("CreateToolhelp32Snapshot", handle, number, number)
        self.first = function("Thread32First", boolean, handle, pointer)
        self.next = function("Thread32Next", boolean, handle, pointer)
        self.open_thread = function("OpenThread", handle, number, boolean, number)
        self.resume = function("ResumeThread", number, handle)
        self.handle = function("CreateJobObjectW", handle, pointer, wt.LPCWSTR)(None, None)
        if not self.handle:
            raise ct.WinError(ct.get_last_error())
        try:
            class _IO_COUNTERS(ct.Structure):
                _fields_ = [
                    ("ReadOperationCount", ct.c_uint64),
                    ("WriteOperationCount", ct.c_uint64),
                    ("OtherOperationCount", ct.c_uint64),
                    ("ReadTransferCount", ct.c_uint64),
                    ("WriteTransferCount", ct.c_uint64),
                    ("OtherTransferCount", ct.c_uint64),
                ]

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ct.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ct.c_int64),
                    ("PerJobUserTimeLimit", ct.c_int64),
                    ("LimitFlags", wt.DWORD),
                    ("MinimumWorkingSetSize", ct.c_size_t),
                    ("MaximumWorkingSetSize", ct.c_size_t),
                    ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ct.c_size_t),
                    ("PriorityClass", wt.DWORD),
                    ("SchedulingClass", wt.DWORD),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ct.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ct.c_size_t),
                    ("JobMemoryLimit", ct.c_size_t),
                    ("PeakProcessMemoryUsed", ct.c_size_t),
                    ("PeakJobMemoryUsed", ct.c_size_t),
                ]

            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.set_info(self.handle, 9, ct.byref(info), ct.sizeof(info)):
                raise ct.WinError(ct.get_last_error())
        except Exception:
            self.close_job()
            raise

    def close_job(self) -> None:
        if self.handle:
            handle = self.handle
            self.handle = None
            self.close(handle)

    def start(self, proc):
        import ctypes as ct

        if not self.assign(self.handle, int(proc._handle)):
            raise ct.WinError(ct.get_last_error())
        snapshot = self.snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
        if snapshot in (None, 0, ct.c_void_p(-1).value):
            raise ct.WinError(ct.get_last_error())
        try:
            # THREADENTRY32: size, usage, thread id, owner pid, priorities, flags.
            entry = (ct.c_uint32 * 7)()
            entry[0] = ct.sizeof(entry)
            found = self.first(snapshot, entry)
            resumed = False
            while found:
                if entry[3] == proc.pid:
                    thread = self.open_thread(0x0002, False, entry[2])  # THREAD_SUSPEND_RESUME
                    if not thread:
                        raise ct.WinError(ct.get_last_error())
                    try:
                        prev = self.resume(thread)
                        if prev == 0xFFFFFFFF:
                            raise ct.WinError(ct.get_last_error())
                        if prev >= 1:
                            remaining = prev - 1
                            while remaining > 0:
                                prev = self.resume(thread)
                                if prev == 0xFFFFFFFF:
                                    raise ct.WinError(ct.get_last_error())
                                if prev <= 1:
                                    break
                                remaining -= 1
                            resumed = True
                            return
                    finally:
                        self.close(thread)
                entry[0] = ct.sizeof(entry)
                found = self.next(snapshot, entry)
            if not resumed:
                raise OSError("Cannot locate or resume suspended CLI main thread")
        finally:
            self.close(snapshot)


def _terminate_tree(proc: subprocess.Popen[str], job: WindowsJob | None, exit_code: int = 124) -> None:
    if job and job.handle:
        if not job.terminate(job.handle, exit_code):
            try:
                proc.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass


def _close_pipes(proc: subprocess.Popen[str]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def run_process(command, *, timeout, stdin_input=None, **kwargs):
    """Bound both execution and pipe draining, including after the leader exits."""
    job = WindowsJob() if os.name == "nt" else None
    proc: subprocess.Popen[str] | None = None
    try:
        if job:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000004  # CREATE_SUSPENDED
        else:
            kwargs["start_new_session"] = True
        # communicate() writes stdin synchronously on Windows. Use a seekable
        # input there so a runner that never reads cannot stall the timeout.
        with tempfile.TemporaryFile() if job and stdin_input else nullcontext() as stream:
            if stream is not None:
                stream.write(stdin_input.encode("utf-8"))
                stream.seek(0)
                stdin_input = None
            proc = subprocess.Popen(
                command, stdin=stream if stream is not None else subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                errors="replace", **kwargs,
            )
            try:
                if job:
                    try:
                        job.start(proc)
                    except BaseException:
                        _terminate_tree(proc, job, exit_code=1)
                        _close_pipes(proc)
                        try:
                            proc.wait(timeout=1)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
                        raise
                try:
                    out, err = proc.communicate(input=stdin_input, timeout=timeout)
                    return subprocess.CompletedProcess(command, proc.returncode, out, err)
                except subprocess.TimeoutExpired:
                    _terminate_tree(proc, job, exit_code=124)
                    try:
                        out, err = proc.communicate(timeout=1)
                    except subprocess.TimeoutExpired as partial:
                        def decode(value):
                            return value.decode("utf-8", "replace") if isinstance(value, bytes) else value or ""
                        out, err = decode(partial.stdout), decode(partial.stderr)
                        _close_pipes(proc)
                        if proc.poll() is None:
                            try:
                                proc.kill()
                            except OSError:
                                pass
                            try:
                                proc.wait(timeout=0.5)
                            except (subprocess.TimeoutExpired, OSError):
                                pass
                    return subprocess.CompletedProcess(command, 124, out, f"{err}\nTimeout expired after {timeout}s".strip())
                except BaseException:
                    _terminate_tree(proc, job, exit_code=130)
                    _close_pipes(proc)
                    try:
                        proc.wait(timeout=1)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                    raise
            finally:
                _close_pipes(proc)
                if proc.poll() is None:
                    _terminate_tree(proc, job, exit_code=124)
                    try:
                        proc.wait(timeout=0.5)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
    finally:
        if job:
            job.close_job()


def _emit_run_result(args: argparse.Namespace, result: dict[str, Any], return_code: int) -> int:
    if args.json:
        emit(result)
        return return_code
    print(f"status={result['status']}")
    print(f"session_id={result.get('session_id') or ''}")
    print(f"runner={result['runner']}")
    if result.get("slot"):
        print(f"slot={result['slot']}")
    print(f"model={result.get('model') or 'CLI default'}")
    if result.get("attempts") and len(result["attempts"]) > 1:
        tried = " -> ".join(f"{a['slot']}/{a['runner']}/{a['model'] or 'CLI default'}({a['status']})" for a in result["attempts"])
        print(f"fallback_chain={tried}")
    if result.get("fallback_slot"):
        print(f"fallback_slot={result['fallback_slot']}")
    if result.get("fallback_error"):
        print(f"fallback_error={result['fallback_error']}")
    if result.get("settlement_error"):
        print(f"settlement_error={result['settlement_error']}")
    print(f"output_path={result['output_path']}")
    print(f"result_path={result['result_path']}")
    print(f"events_path={result['events_path']}")
    print(f"elapsed={result['elapsed_seconds']:.1f}s")
    return return_code


def _run_once(
    args: argparse.Namespace,
    state_dir: Path,
    config: dict[str, Any],
    *,
    runner: str,
    model: str | None = None,
    profile: str | None = None,
    extra_args: list[str] | None = None,
    extra_env: dict[str, str] | None = None,
    plain_env: dict[str, str] | None = None,
    plain_env_refs: dict[str, str] | None = None,
    slot_name: str | None = None,
    run_variants: set[str] | None = None,
    run_sources: set[str] | None = None,
    require_enabled: bool = True,
    selected_binary: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any], bool, str | None]:
    """Run one external CLI invocation. Returns (exit_code, payload, is_dry_run, failure_kind)."""
    env, variants = runner_environment(config, plain_env_refs, run_sources)
    if not args.dry_run and extra_env:
        variants.update(secret_variants(set(extra_env.values())))
    if run_variants is not None:
        # Keep earlier attempts protected even if the pool changes during fallback.
        run_variants.update(variants)
        variants = run_variants
    try:
        runner = canonical_runner(runner)
        if require_enabled and runner not in config.get("enabled_runners", []):
            raise RouterError(f"Runner '{runner}' is not enabled; enable it with onboard or config")
        workspace = resolve_workspace(args.workspace)
        if args.timeout <= 0:
            raise RouterError("--timeout must be greater than zero")
        prompt = compose_prompt(args.prompt, workspace, args.mode, args.file or [])
        binary_info = selected_binary or detect_binary(runner, config, workspace)
        if not binary_info["installed"]:
            raise RouterError(binary_info["error"] or f"Runner not installed: {runner}")
        validate_target(runner, profile, extra_args or [])
        capabilities = None
        if runner == "dsh":
            profile = profile or "headless"
            env.pop("OLDPWD", None)
            env["PWD"] = str(workspace)
            capabilities = probe_dsh_capabilities(binary_info["path"], profile, env=env, variants=variants, cwd=str(workspace))
        command, stdin_input, env_updates = build_invocation(
            runner,
            binary_info["path"],
            workspace,
            prompt,
            args.session,
            args.mode,
            capabilities,
            model=model,
            profile=profile,
            extra_args=extra_args,
            extra_env=extra_env,
            plain_env=plain_env,
        )
        safe_command = [
            scrub(part, variants) for part in redact_command(command, prompt)
        ]
        safe_env = {
            **env_updates,
            **format_plain_env(plain_env_refs or {}),
            **redact_env(extra_env or {}),
        }

        if args.dry_run:
            payload: dict[str, Any] = {
                "status": "DRY_RUN",
                "runner": runner,
                "role": getattr(args, "resolved_role", None),
                "workspace": str(workspace),
                "mode": args.mode,
                "session_id": scrub(args.session, variants) if args.session else None,
                "command": safe_command,
                "stdin": stdin_input is not None,
                "environment_overrides": safe_env,
            }
            if slot_name:
                payload["slot"] = slot_name
            payload["model"] = scrub(model, variants) if model else model
            if profile:
                payload["profile"] = scrub(profile, variants)
            return 0, payload, True, None

        run_id = f"{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:10]}"
        run_dir = state_dir / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=False)
        paths = {
            "prompt": run_dir / "prompt.txt",
            "stderr": run_dir / "stderr.log",
            "events": run_dir / "events.jsonl",
            "output": run_dir / "output.md",
            "result": run_dir / "result.json",
        }
        paths["prompt"].write_text(scrub(prompt, variants), encoding="utf-8")
        started_at = now_iso()
        started = time.monotonic()
        raw_out = ""
        raw_err = ""
        exit_code = 1
        invocation_environment(env, env_updates, runner, binary_info["path"], workspace)

        try:
            proc = run_process(command, cwd=str(workspace), env=env, stdin_input=stdin_input, timeout=args.timeout)
            raw_out, raw_err, exit_code = proc.stdout, proc.stderr, proc.returncode
        except OSError as exc:
            raw_err = str(exc)
            exit_code = 127

        # Internal classification runs on unredacted protocol output before output scrubbing.
        raw_parsed = parse_runner_output(
            runner, raw_out, raw_err, exit_code, args.session, mode=args.mode
        )
        failure_kind = (
            None
            if raw_parsed["status"] == "completed" or exit_code == 124
            else classify_failure(raw_parsed["error"])
        )

        scrubbed_err = scrub(raw_err, variants)
        scrubbed_out = scrub(raw_out, variants)
        paths["stderr"].write_text(scrubbed_err, encoding="utf-8")
        paths["events"].write_text(scrubbed_out, encoding="utf-8")

        # Rebuild stderr-augmented error from already-scrubbed stderr so -2000 slicing cannot bisect a secret.
        base_parsed = parse_runner_output(
            runner, raw_out, "", exit_code, args.session, mode=args.mode
        )
        parsed = dict(raw_parsed)
        if parsed["status"] == "failed":
            base_err = scrub(base_parsed["error"], variants) if isinstance(base_parsed["error"], str) else None
            stderr_detail = scrubbed_err.strip()[-2000:]
            if stderr_detail and (not base_err or stderr_detail not in base_err):
                parsed["error"] = f"{base_err}\n{stderr_detail}" if base_err else stderr_detail
            else:
                parsed["error"] = base_err
        elif isinstance(parsed["error"], str):
            parsed["error"] = scrub(parsed["error"], variants)
        for key in ("response", "session_id"):
            if isinstance(parsed[key], str):
                parsed[key] = scrub(parsed[key], variants)

        elapsed = time.monotonic() - started
        finished_at = now_iso()

        title = f"{runner} / {slot_name}" if slot_name else runner
        markdown = f"## Summary ({title})\n\n{parsed['response']}\n"
        if parsed["error"]:
            markdown += f"\n## Error\n\n```text\n{parsed['error']}\n```\n"
        paths["output"].write_text(markdown, encoding="utf-8")

        session_tainted = (
            isinstance(raw_parsed["session_id"], str)
            and parsed["session_id"] != raw_parsed["session_id"]
        )
        res_cmd = (
            None
            if args.free_only or session_tainted or safe_command[0] != binary_info["path"]
            else resume_command(
                runner,
                binary_info["path"],
                parsed["session_id"],
                source=binary_info.get("source"),
            )
        )

        result: dict[str, Any] = {
            **parsed,
            "exit_code": exit_code,
            "runner": runner,
            "role": getattr(args, "resolved_role", None),
            "workspace": str(workspace),
            "mode": args.mode,
            "resume_command": res_cmd,
            "resume_shell": RESUME_SHELL if res_cmd else None,
            "command": safe_command,
            "environment_overrides": safe_env,
            "output_path": str(paths["output"]),
            "result_path": str(paths["result"]),
            "events_path": str(paths["events"]),
            "raw_stdout_path": str(paths["events"]),
            "stderr_path": str(paths["stderr"]),
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_seconds": round(elapsed, 3),
        }
        if slot_name:
            result["slot"] = slot_name
        result["model"] = scrub(model, variants) if isinstance(model, str) else model
        if profile:
            result["profile"] = scrub(profile, variants)
        atomic_write_json(paths["result"], result)

        if parsed["status"] == "completed":
            return_code = 0
        else:
            return_code = exit_code if 0 < exit_code < 256 else 1
        return return_code, result, False, failure_kind
    except ArgumentError as exc:
        raise ArgumentError(scrub(str(exc), variants)) from exc
    except RouterError as exc:
        raise RouterError(scrub(str(exc), variants)) from exc
    except OSError as exc:
        raise RouterError(scrub(str(exc), variants)) from exc


def execute_run(
    args: argparse.Namespace,
    state_dir: Path,
    config: dict[str, Any],
    *,
    require_enabled: bool = True,
) -> int:
    code, result, dry, _ = _run_once(
        args, state_dir, config, runner=args.runner, model=args.model,
        profile=args.profile, require_enabled=require_enabled,
    )
    if dry:
        emit(result)
        return 0
    return _emit_run_result(args, result, code)


def settle_attempt(
    state_dir: Path,
    slot: dict[str, Any],
    result: dict[str, Any],
    *,
    failure_kind: str | None = None,
    variants=frozenset(),
    run_sources: set[str] | None = None,
) -> dict[str, Any]:
    succeeded = result["status"] == "completed"
    kind = None if succeeded or result["exit_code"] == 124 else failure_kind
    state: dict[str, Any] = {}
    settlement_error: str | None = None
    try:
        with config_lock(state_dir):
            current = load_config(state_dir)
            if run_sources is not None:
                run_sources.update(sensitive_sources(current))
            for raw in current["pool"]["slots"]:
                if raw.get("slot_id") == slot["slot_id"] and raw["name"] == slot["name"]:
                    updated = apply_slot_outcome(current, slot["name"], succeeded=succeeded, failure_kind=kind)
                    state = updated["state"]
                    save_config(state_dir, current)
                    break
    except (RouterError, OSError) as exc:
        settlement_error = scrub(str(exc), variants)
    attempt: dict[str, Any] = {
        "slot": slot["name"], "runner": result["runner"], "model": result["model"],
        "profile": result.get("profile"), "status": result["status"], "failure_kind": kind,
        "slot_status_after": state.get("status"), "cooldown_until": state.get("cooldown_until"),
        "ledger_updated": bool(state) and settlement_error is None, "result_path": result["result_path"],
    }
    if settlement_error is not None:
        attempt["settlement_error"] = settlement_error
    return attempt


def execute_pool_run(args: argparse.Namespace, state_dir: Path, run_sources: set[str]) -> int:
    if args.session and not args.slot:
        raise ArgumentError("Cannot combine --pool with --session; resume must target the original --runner or --slot")
    attempts = []
    variants: set[str] = set()
    remaining = set()
    while True:
        with config_lock(state_dir) if not args.dry_run else nullcontext():
            config = load_config(state_dir)
            if attempts and not config["pool"]["auto_fallback"]:
                break
            if args.slot:
                _, requested = find_slot(config, args.slot)
            binaries = {}
            ready, skipped = select_pool_candidates(
                config,
                mode=args.mode,
                privacy=args.privacy,
                runner_filter=args.runner,
                profile_override=args.profile, free_only=args.free_only,
                workspace=resolve_workspace(args.workspace), binaries=binaries,
            )
            if args.slot:
                ready = [s for s in ready if s["name"] == requested["name"]]
                if not ready:
                    reason = next(s["reason"] for s in skipped if s["name"] == requested["name"])
                    raise RouterError(f"Slot {requested['name']} unavailable: {reason}")
            if attempts:
                ready = [s for s in ready if s["slot_id"] in remaining]
                if not ready:
                    break
            if not args.dry_run and ready and not attempts:
                # Upgrade pre-ID slots exactly once, before releasing the lock.
                changed = False
                for candidate in ready:
                    if not candidate["slot_id"]:
                        idx, _ = find_slot(config, candidate["name"])
                        candidate["slot_id"] = uuid.uuid4().hex
                        config["pool"]["slots"][idx]["slot_id"] = candidate["slot_id"]
                        changed = True
                if changed:
                    save_config(state_dir, config)
                remaining = {s["slot_id"] for s in ready}
        if not ready:
            emit({"status": "POOL_EXHAUSTED", "mode": args.mode, "privacy": args.privacy,
                  "runner_filter": canonical_runner(args.runner) if args.runner else None,
                  "skipped": skipped, "message": NO_FREE if args.free_only else "No ready pool slots match this task."})
            return EXIT_POOL_EXHAUSTED
        slot = ready[0]
        remaining.discard(slot["slot_id"])
        try:
            sensitive_env = redact_env(slot["env_refs"]) if args.dry_run else resolve_env(slot["env_refs"])
            ordinary_env = {} if args.dry_run else resolve_env(slot["plain_env_refs"])
            code, result, dry, failure_kind = _run_once(
                args, state_dir, config, runner=slot["runner"],
                model=args.model or slot["model"], profile=args.profile or slot["profile"],
                extra_args=slot["extra_args"], slot_name=slot["name"], require_enabled=False,
                extra_env=sensitive_env, selected_binary=binaries[slot["runner"]],
                plain_env=ordinary_env,
                plain_env_refs=slot["plain_env_refs"], run_variants=variants, run_sources=run_sources,
            )
        except RouterError as exc:
            if not attempts:
                raise
            result["fallback_slot"] = slot["name"]
            result["fallback_error"] = scrub(str(exc), variants)
            try:
                atomic_write_json(Path(result["result_path"]), result)
            except OSError:
                pass
            break
        if args.free_only:
            result["free_only"] = True
        if dry:
            result.update(pool_candidates=[s["name"] for s in ready], pool_skipped=skipped)
            emit(result)
            return 0
        attempt = settle_attempt(
            state_dir, slot, result, failure_kind=failure_kind, variants=variants, run_sources=run_sources,
        )
        attempts.append(attempt)
        result["attempts"] = attempts
        if attempt.get("settlement_error"):
            result["settlement_error"] = attempt["settlement_error"]
        try:
            atomic_write_json(Path(result["result_path"]), result)
        except OSError as exc:
            result.setdefault("settlement_error", scrub(str(exc), variants))
        if (args.slot or args.mode != "read" or args.no_fallback or not remaining
                or not config["pool"]["auto_fallback"] or not attempt["failure_kind"]
                or attempt.get("settlement_error")):
            break
    return _emit_run_result(args, result, code)


def cmd_run(args: argparse.Namespace, state_dir: Path) -> int:
    config = load_config(state_dir)
    if args.free_only:
        if args.model or args.profile or args.session:
            raise ArgumentError("--free-only forbids --model, --profile and --session overrides")
        if not args.slot:
            args.pool = True
    if args.slot and args.pool:
        raise ArgumentError("Cannot combine --slot with --pool")
    if args.role:
        pending = resolve_role(args, config)
        if pending:
            exit_code, payload = pending
            emit(payload)
            return exit_code
    args.mode = args.mode or "write"

    if (
        args.session
        and not args.runner
        and not args.slot
        and config.get("default_runner") == POOL_RUNNER
    ):
        raise ArgumentError(
            "Default runner is 'pool' and cannot be used with --session; specify the original --runner or --slot"
        )

    use_pool = bool(args.pool) or (
        not args.runner
        and not args.session
        and config.get("default_runner") == POOL_RUNNER
    )
    if use_pool or args.slot:
        return execute_pool_run(args, state_dir, sensitive_sources(config))

    if not (config.get("onboarded") and config.get("enabled_runners")):
        if args.runner:
            return execute_run(args, state_dir, config, require_enabled=False)
        payload = onboarding_payload(state_dir, config)
        payload["how_to_onboard"] = (
            f"{ENTRY} onboard --enable codex --default-runner codex"
        )
        emit(payload)
        return EXIT_NEEDS_ONBOARDING

    if not args.runner and not config.get("default_runner"):
        payload = {
            "status": "NEEDS_RUNNER_CHOICE",
            "enabled_runners": config.get("enabled_runners", []),
            "available_runners": {
                runner: detect_binary(runner, config)
                for runner in config.get("enabled_runners", [])
            },
            "message": "Choose a runner for this task or configure a default runner.",
        }
        emit(payload)
        return EXIT_NEEDS_RUNNER_CHOICE

    if not args.runner:
        args.runner = config["default_runner"]
    return execute_run(args, state_dir, config)


class ArgumentError(RouterError):
    def __init__(self, message: str, *, from_argparse: bool = False):
        super().__init__(message)
        self.from_argparse = from_argparse


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)
        self.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                          help="Print one JSON object instead of plain text")

    def error(self, message):
        raise ArgumentError(message, from_argparse=True)


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(
        prog=ENTRY,
        description="Yaora Codex Router (yaora-codex-router): route and dispatch a task to Codex/GPT, free-quota model pools, or supported CLI agents",
    )
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--home", help="Override the yaora-codex-router state directory")
    sub = parser.add_subparsers(dest="command", required=True)

    onboard = sub.add_parser("onboard", help="Scan and configure external CLI runners")
    onboard.add_argument("--scan", action="store_true", help="Probe installed CLIs with --version and DSH --help without saving configuration")
    onboard.add_argument("--enable", help="Comma-separated runner names or aliases")
    onboard.add_argument("--default-runner", help="Default runner, pool, or ask")

    config = sub.add_parser("config", help="Read or update runner configuration")
    config.add_argument("--set-enabled-runners")
    config.add_argument("--set-default-runner", help="Default runner, pool, or ask")
    config.add_argument("--set-bin", action="append", help="RUNNER=/path/to/executable")
    config.add_argument("--clear-bin", action="append", help="Runner whose configured path should be cleared")
    config.add_argument(
        "--set-role",
        action="append",
        help="ROLE=<runner|host|ask>; roles: review, critique, diagnose (two choices), implement",
    )

    pool = sub.add_parser("pool", help="Manage free-quota slot pool, priorities, and cooldown ledger")
    pool_sub = pool.add_subparsers(dest="pool_action", required=True)

    pool_sub.add_parser("migrate-env", help="Discard legacy values, disable affected slots and use same-name references")

    for status_name in ("status", "list"):
        p_status = pool_sub.add_parser(status_name, help="Show pool slots, expiry alerts, and usage ledger")
        p_status.add_argument("--table", action="store_true", help="Render a human-readable table")

    check = pool_sub.add_parser("check", help="Check a single slot locally without starting its CLI")
    check.add_argument("name")
    check.add_argument("--workspace", default=os.getcwd(), help="Use the same path exclusions as run")
    check.add_argument("--probe", action="store_true",
                       help="Send one real read-only challenge to a declared free slot; may consume quota")

    p_next = pool_sub.add_parser("next", help="Preview which pool slot will be chosen next")
    p_next.add_argument("--workspace", default=os.getcwd(), help="Use the same path exclusions as run")
    p_next.add_argument("--free-only", action="store_true", help="Require declared free, non-fallback slots with a model")
    p_next.add_argument("--mode", choices=("read", "write"), default="write")
    p_next.add_argument("--privacy", choices=("private", "public"), default="private")
    p_next.add_argument("--runner", help="Optional runner filter")
    p_next.add_argument("--profile", help="Optional profile compatibility filter")

    p_add = pool_sub.add_parser("add", help="Add a named slot to the free-quota pool")
    p_add.add_argument("name", help="Unique slot name, e.g. codex-trial-7d")
    p_add.add_argument("--billing", choices=BILLING_TYPES, default="unknown")
    p_add.add_argument("--runner", required=True, help="Underlying CLI runner name or alias")
    p_add.add_argument("--model", help="Optional model passed via --model")
    p_add.add_argument("--profile", help="Optional CLI profile (e.g. codex --profile)")
    p_add.add_argument("--extra-arg", action="append", help="Extra CLI argument (repeatable)")
    p_add.add_argument("--env", action="append", help="TARGET=@SOURCE sensitive environment reference (repeatable)")
    p_add.add_argument("--plain-env", action="append", help="TARGET=@SOURCE non-sensitive environment reference (repeatable)")
    p_add.add_argument("--quota-type", choices=QUOTA_TYPES, default="credit")
    p_add.add_argument("--expires", help="Expiry date YYYY-MM-DD or ISO datetime")
    p_add.add_argument("--reset-time", help="Daily reset time HH:MM (local time, default 00:00)")
    p_add.add_argument("--priority", type=int, help="Lower runs first (default derived from --quota-type)")
    p_add.add_argument("--privacy", choices=PRIVACY_LEVELS, default="private_ok")
    p_add.add_argument("--note", default="", help="Free-form reminder note")
    p_add.add_argument("--disabled", action="store_true", help="Create slot in disabled state")

    p_update = pool_sub.add_parser("update", help="Update an existing pool slot")
    p_update.add_argument("name")
    p_update.add_argument("--billing", choices=BILLING_TYPES)
    p_update.add_argument("--runner")
    p_update.add_argument("--model")
    p_update.add_argument("--profile")
    p_update.add_argument("--extra-arg", action="append")
    p_update.add_argument("--clear-extra-args", action="store_true")
    p_update.add_argument("--env", action="append", help="TARGET=@SOURCE sensitive environment reference")
    p_update.add_argument("--clear-env", action="store_true")
    p_update.add_argument("--plain-env", action="append", help="TARGET=@SOURCE non-sensitive environment reference")
    p_update.add_argument("--clear-plain-env", action="store_true")
    p_update.add_argument("--quota-type", choices=QUOTA_TYPES)
    p_update.add_argument("--expires")
    p_update.add_argument("--reset-time")
    p_update.add_argument("--priority", type=int)
    p_update.add_argument("--privacy", choices=PRIVACY_LEVELS)
    p_update.add_argument("--note")
    p_update.add_argument("--enable", action="store_true")
    p_update.add_argument("--disable", action="store_true")

    p_remove = pool_sub.add_parser("remove", help="Remove a slot from the pool")
    p_remove.add_argument("name")

    p_reset = pool_sub.add_parser("reset", help="Clear cooldown/exhausted state back to ready")
    p_reset.add_argument("name", nargs="?")
    p_reset.add_argument("--all", action="store_true")

    p_mark = pool_sub.add_parser("mark", help="Manually set a slot status")
    p_mark.add_argument("name")
    p_mark.add_argument("--status", choices=("ready", "cooldown", "exhausted"), required=True)
    p_mark.add_argument("--cooldown-minutes", type=int)

    p_policy = pool_sub.add_parser("policy", help="View or update pool fallback policy")
    p_policy.add_argument("--auto-fallback", choices=("on", "off"))

    run = sub.add_parser("run", help="Run or resume one routed task")
    run.add_argument("--prompt", required=True)
    run.add_argument("--runner")
    run.add_argument("--slot", help="Run using a specific named pool slot")
    run.add_argument("--pool", action="store_true", help="Pick the best ready slot from the free-quota pool with auto-fallback")
    run.add_argument("--free-only", action="store_true", help="Use only declared free pool slots, including on retries")
    run.add_argument("--no-fallback", action="store_true", help="Disable auto-fallback for this --pool run")
    run.add_argument("--privacy", choices=("private", "public"), default="private", help="Task privacy level (private skips public_only slots)")
    run.add_argument("--model", help="Override model for this run")
    run.add_argument("--profile", help="Override CLI profile for this run")
    run.add_argument("--workspace", default=os.getcwd())
    run.add_argument("--mode", choices=("read", "write"), help="Defaults to write, or to the role's mode")
    run.add_argument("--role", help="review, critique, diagnose or implement; picks the saved agent and mode")
    run.add_argument("--role-slot", type=int, default=1, help="Which saved choice to use for diagnose (1 or 2)")
    run.add_argument("--file", action="append", help="Entry file inside the workspace (repeatable)")
    run.add_argument("--session")
    run.add_argument("--timeout", type=int, default=DEFAULT_RUN_TIMEOUT)
    run.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in argv
    try:
        args = parser.parse_args(argv)
        want_json = bool(getattr(args, "json", False))
        args.json = want_json
        if args.command == "run":
            if args.timeout <= 0 or not args.prompt.strip():
                raise ArgumentError("Provide a non-empty prompt and positive timeout")
            if any(v is not None and not v.strip() for v in (args.runner, args.slot, args.profile, args.model, args.session)):
                raise ArgumentError("Empty runner, slot, profile, model or session")
            if args.role_slot < 1:
                raise ArgumentError("--role-slot must be at least 1")
            if args.runner:
                canonical_runner(args.runner, error_cls=ArgumentError)
            if args.role:
                role = canonical_role(args.role, error_cls=ArgumentError)
                slots = ROLE_SLOTS.get(role, 1)
                if not 1 <= args.role_slot <= slots:
                    raise ArgumentError(f"--role-slot for '{role}' must be between 1 and {slots}")
        if want_json and getattr(args, "table", False):
            raise ArgumentError("--table cannot be used with --json")
        state_dir = resolve_state_dir(args.home)
        if args.command == "onboard":
            return cmd_onboard(args, state_dir)
        if args.command == "config":
            return cmd_config(args, state_dir)
        if args.command == "pool":
            return cmd_pool(args, state_dir)
        if args.command == "run":
            return cmd_run(args, state_dir)
        raise RouterError(f"Unknown command: {args.command}")
    except (RouterError, OSError) as exc:
        # argparse can include raw argument values in diagnostics.
        has_env_flag = any(
            a in ("--env", "--plain-env") or a.startswith(("--env=", "--plain-env="))
            for a in argv
        )
        message = (
            "Invalid arguments. Use --env TARGET=@SOURCE (or --plain-env TARGET=@SOURCE for non-sensitive values)."
            if has_env_flag and isinstance(exc, ArgumentError) and exc.from_argparse
            else str(exc)
        )
        if want_json:
            emit({"status": "ERROR", "error": message})
        else:
            sys.stderr.write(f"[ERROR] {message}\n")
        return 2 if isinstance(exc, ArgumentError) else 1


if __name__ == "__main__":
    sys.exit(main())
