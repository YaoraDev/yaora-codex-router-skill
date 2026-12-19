"""Isolated test launcher. Only temporary fake programs may be started."""
import os
from pathlib import Path
import subprocess
import sys

sys.dont_write_bytecode = True


def environment(root, state):
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "COMSPEC") if k in os.environ}
    if os.name == "nt":
        env["PATHEXT"] = ".COM;.EXE;.BAT;.CMD"
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                "CODEX_HOME", "KIMI_CODE_HOME", "CLAUDE_CONFIG_DIR", "TEMP", "TMP", "TMPDIR"):
        env[key] = str(root)
    env.update(YAORA_CODEX_ROUTER_HOME=str(state), FAKE_ROOT=str(root), PATH=str(root / "empty-path"),
               PYTHONUTF8="1", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    return env


def make_fake_cli(bin_dir, name, body):
    # .cmd via cmd.exe truncates multiline prompts and reinterprets quotes.
    # Keep the shebang short to avoid the POSIX 127-byte BINPRM_BUF_SIZE limit.
    path = bin_dir / (name + ".py" if os.name == "nt" else name)
    path.write_text(f"#!/usr/bin/env python3\n{body}", encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return path


def _is_python_fixture(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            first_line = handle.readline(128)
    except OSError:
        return False
    return first_line.startswith(b"#!") and b"python" in first_line.lower()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import router

    root = Path(os.environ["FAKE_ROOT"]).resolve()
    real_executable = router.is_executable

    def local_executable(path):
        return path.resolve().is_relative_to(root) and real_executable(path)

    class FakeProcess(subprocess.Popen):
        def __init__(self, command, **kwargs):
            exe = Path(command[0])
            if not local_executable(exe):
                raise AssertionError("Non-fixture executable blocked")
            if os.name == "nt" or _is_python_fixture(exe):
                command = [sys.executable, "-B", *command]
            super().__init__(command, **kwargs)

    router.is_executable = local_executable
    router.windows_native = lambda path: local_executable(path) and _is_python_fixture(path)
    subprocess.Popen = FakeProcess
    sys.exit(router.main())
