"""Cross-platform CLI resolution, Windows npm shim unwrapping, and process-tree termination."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

# Match npm .cmd shims pointing directly to a native .exe, e.g.:
#   "%dp0%\node_modules\@anthropic-ai\claude-code\bin\claude.exe"   %*
_CMD_DIRECT_EXE_RE = re.compile(r'"%dp0%\\([^"]+\.exe)"', re.IGNORECASE)

# Match standard npm .cmd shims invoking node on a JS entrypoint, e.g.:
#   "%_prog%"  "%dp0%\node_modules\@openai\codex\bin\codex.js" %*
_CMD_NODE_JS_RE = re.compile(r'"%_prog%"\s+"%dp0%\\([^"]+\.(?:m?c?js))"', re.IGNORECASE)


def build_clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a UTF-8 non-interactive environment dict for child coding agents."""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    env["FORCE_COLOR"] = "0"
    env.setdefault("CI", "1")
    if extra:
        for k, v in extra.items():
            if v is not None:
                env[str(k)] = str(v)
    return env


def _unwrap_windows_cmd_shim(cmd_path: Path) -> list[str]:
    """Unwrap an npm `.cmd` shim into a direct `[exe]` or `[node, script.js]` argv.

    Avoiding `cmd.exe /c` prevents Windows 8191-char command limits, shell metacharacter
    escaping bugs, and orphaned child Node processes when cancelling a turn.
    """
    try:
        text = cmd_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", str(cmd_path)]

    dp0 = cmd_path.parent

    m_exe = _CMD_DIRECT_EXE_RE.search(text)
    if m_exe:
        rel_exe = m_exe.group(1).replace("\\", "/")
        target = (dp0 / rel_exe).resolve()
        if target.is_file():
            return [str(target)]

    m_js = _CMD_NODE_JS_RE.search(text)
    if m_js:
        rel_js = m_js.group(1).replace("\\", "/")
        script = (dp0 / rel_js).resolve()
        if script.is_file():
            local_node = dp0 / "node.exe"
            node_bin = str(local_node) if local_node.is_file() else (shutil.which("node") or "node")
            return [node_bin, str(script)]

    return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", str(cmd_path)]


def find_executable_path(executable: str) -> str | None:
    """Locate an executable by absolute/relative path or PATH lookup."""
    cleaned = executable.strip().strip('"')
    if not cleaned:
        return None

    direct = Path(cleaned).expanduser()
    if direct.is_file():
        return str(direct.resolve())

    if sys.platform == "win32":
        # Prefer .exe or .cmd over PowerShell .ps1 scripts
        for candidate in (cleaned, f"{cleaned}.exe", f"{cleaned}.cmd", f"{cleaned}.bat"):
            found = shutil.which(candidate)
            if found and not found.lower().endswith(".ps1"):
                return str(Path(found).resolve())
        # Fallback to standard PATH resolution if only .ps1 exists
        found = shutil.which(cleaned)
        if found:
            p = Path(found).resolve()
            if p.suffix.lower() == ".ps1":
                sibling_cmd = p.with_suffix(".cmd")
                if sibling_cmd.is_file():
                    return str(sibling_cmd)
            return str(p)
        return None

    found = shutil.which(cleaned)
    return str(Path(found).resolve()) if found else None


def resolve_cli_argv(executable: str, args: list[str] | None = None) -> list[str] | None:
    """Resolve `executable` + `args` into an argv safe for `create_subprocess_exec`."""
    found = find_executable_path(executable)
    if not found:
        return None

    path = Path(found)
    suffix = path.suffix.lower()
    if sys.platform == "win32" and suffix in (".cmd", ".bat"):
        prefix = _unwrap_windows_cmd_shim(path)
    elif sys.platform == "win32" and suffix == ".ps1":
        prefix = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)]
    else:
        prefix = [str(path)]

    return [*prefix, *(args or [])]


def probe_cli_version(
    executable: str,
    version_args: tuple[str, ...] = ("--version",),
    *,
    timeout_sec: float = 3.0,
) -> tuple[str | None, str | None]:
    """Return `(resolved_path, first_version_line)` for diagnostics without blocking."""
    found = find_executable_path(executable)
    if not found:
        return None, None

    argv = resolve_cli_argv(found, list(version_args))
    if not argv:
        return found, None

    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            env=build_clean_env(),
            creationflags=creationflags,
        )
        raw = (proc.stdout or proc.stderr or "").strip()
        first_line = raw.splitlines()[0].strip() if raw else None
        return found, first_line[:80] if first_line else None
    except Exception:
        return found, None


async def spawn_agent_subprocess(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> asyncio.subprocess.Process:
    """Spawn a subprocess with UTF-8 pipes and proper process-group isolation."""
    kwargs: dict[str, object] = {
        "cwd": str(cwd),
        "env": env or build_clean_env(),
        "stdin": asyncio.subprocess.PIPE,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
        "limit": 8 * 1024 * 1024,  # 8 MB line buffer for large tool JSON outputs
    }
    if sys.platform == "win32":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True

    return await asyncio.create_subprocess_exec(*argv, **kwargs)  # type: ignore[arg-type]


async def terminate_process_tree(proc: asyncio.subprocess.Process, *, grace_sec: float = 1.5) -> None:
    """Cleanly terminate a subprocess and all of its child processes."""
    if proc.returncode is not None:
        return

    pid = proc.pid
    if sys.platform == "win32":
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_sec)
            return
        except asyncio.TimeoutError:
            pass
        # Force-kill full Windows process tree so no child Node/shell survives
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            await asyncio.wait_for(killer.wait(), timeout=3.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    else:
        try:
            os.killpg(pid, signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_sec)
            return
        except asyncio.TimeoutError:
            pass
        try:
            os.killpg(pid, signal.SIGKILL)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=1.5)
    except Exception:
        pass
