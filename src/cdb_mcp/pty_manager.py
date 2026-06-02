from __future__ import annotations

import ctypes
import logging
import os
import re
import time
import shutil
from pathlib import Path
from threading import Thread, Lock
from typing import Optional, List, Callable

log = logging.getLogger(__name__)

from winpty import PtyProcess


PROMPT_PATTERN = re.compile(r"\d+:\d+>|kd>")
ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\].*?\x07|\x1b[^[\]].?")
ATTACH_FAIL_PATTERNS = [
    re.compile(r"NTSTATUS\s+0xC0000048", re.IGNORECASE),
    re.compile(r"Cannot debug pid", re.IGNORECASE),
    re.compile(r"already being debugged", re.IGNORECASE),
    re.compile(r"Win32 error\s+0n5\b", re.IGNORECASE),
]

SYMOPT_INIT_COMMANDS = [
    ".symopt+0x10000",   # SYMOPT_DISABLE_SYMSRV_AUTODETECT
    ".symopt-0x40000",   # clear SYMOPT_FAIL_CRITICAL_ERRORS
    ".lines -e",         # enable source line info in k commands
]

MS_SYMBOL_SERVER = "srv*https://msdl.microsoft.com/download/symbols"

# Matches PEB module lines: <hex_base> <timestamp> <date_string> <path>
PEB_MODULE_RE = re.compile(
    r"^\s+([0-9a-fA-F]+)\s+[0-9a-fA-F]+\s+"
    r"\w+\s+\d+\s+[\d:]+\s+\d{4}\s+"
    r"(.+\.dll)\s*$",
    re.IGNORECASE,
)

# Matches lm output lines: <start> <end> <module_name> ...
LM_MODULE_RE = re.compile(
    r"^[0-9a-fA-F`]+\s+[0-9a-fA-F`]+\s+(\S+)",
)


def _build_symbol_path_arg(symbol_paths: Optional[List[str]] = None) -> str:
    """Build the -y argument for CDB from explicit paths and _NT_SYMBOL_PATH."""
    parts: List[str] = []
    if symbol_paths:
        parts.extend(p for p in symbol_paths if p)
    env_val = os.environ.get("_NT_SYMBOL_PATH", "")
    if env_val:
        parts.append(env_val)
    if not parts:
        return ""
    joined = ";".join(parts)
    return f'-y "{joined}"'


def _repo_root() -> Path:
    """cdb-mcp repository root (parent of src/)."""
    return Path(__file__).resolve().parents[2]


def _resolve_cdb_path(path: str) -> Optional[str]:
    """Resolve cdb path; relative paths are anchored at the repo root."""
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = _repo_root() / candidate
    if candidate.is_file():
        return str(candidate.resolve())
    return None


def _bundled_cdb_path() -> Optional[str]:
    """Bundled cdb at <repo>/cdb_exe/cdb.exe (relative layout)."""
    return _resolve_cdb_path("cdb_exe/cdb.exe")


def _find_cdb() -> str:
    """Resolve cdb.exe path: bundled copy > CDB_PATH > PATH > well-known installs."""
    bundled = _bundled_cdb_path()
    if bundled:
        return bundled

    env_path = os.environ.get("CDB_PATH")
    if env_path:
        resolved = _resolve_cdb_path(env_path)
        if resolved:
            return resolved

    found = shutil.which("cdb.exe") or shutil.which("cdb")
    if found:
        return found

    well_known_paths = [
        r"C:\Program Files (x86)\Windows Kits\10\Debuggers\x64\cdb.exe",
    ]
    for p in well_known_paths:
        if os.path.isfile(p):
            return p

    raise FileNotFoundError(
        "Cannot find cdb.exe. Bundle it under cdb_exe/cdb.exe, or set CDB_PATH."
    )


def strip_ansi(text: str) -> str:
    return ANSI_ESCAPE.sub("", text)


class CdbSession:
    """Manages a single CDB process running inside a Windows pseudo-terminal."""

    def __init__(self, cdb_path: str, args: str,
                 on_output: Optional[Callable[[str], None]] = None):
        self._proc: PtyProcess = PtyProcess.spawn("cmd.exe")
        self._buffer = ""
        self._lock = Lock()
        self._send_lock = Lock()
        self._alive = True
        self._on_output = on_output

        self._reader_thread = Thread(target=self._read_loop, daemon=True)
        self._reader_thread.start()

        time.sleep(0.5)
        with self._lock:
            self._buffer = ""
        cdb_cmd = f'"{cdb_path}" {args}'
        self._proc.write(cdb_cmd + "\r\n")

    def _read_loop(self) -> None:
        while self._alive:
            try:
                data = self._proc.read()
                if data:
                    clean = strip_ansi(data)
                    with self._lock:
                        self._buffer += data
                    if self._on_output:
                        try:
                            self._on_output(clean)
                        except Exception:
                            pass
            except EOFError:
                self._alive = False
                break
            except Exception:
                time.sleep(0.05)

    def _drain(self) -> str:
        with self._lock:
            out = self._buffer
            self._buffer = ""
        return strip_ansi(out)

    def wait_for_prompt(self, timeout: float) -> str:
        """Block until a CDB prompt appears in the output."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                clean = strip_ansi(self._buffer)
                if PROMPT_PATTERN.search(clean):
                    self._buffer = ""
                    return clean
            time.sleep(0.1)
        return self._drain()

    def send(self, text: str) -> None:
        with self._send_lock:
            self._proc.write(text)

    def execute(self, command: str, timeout: float = 30.0) -> str:
        with self._lock:
            self._buffer = ""
        self.send(command + "\r\n")
        return self.wait_for_prompt(timeout)

    def read_output(self, timeout: float = 5.0) -> str:
        time.sleep(min(timeout, 0.5))
        return self._drain()

    @property
    def is_alive(self) -> bool:
        return self._alive and self._proc.isalive()

    def stop(self, detach: bool = True) -> None:
        self._alive = False
        try:
            if self._proc.isalive():
                cmd = "qd" if detach else "q"
                self.send(cmd + "\r\n")
                deadline = time.monotonic() + (3.0 if detach else 1.0)
                while time.monotonic() < deadline and self._proc.isalive():
                    time.sleep(0.1)
                if self._proc.isalive():
                    self._proc.terminate()
        except Exception:
            pass


def _debug_break_process(pid: int) -> bool:
    """Use Windows API DebugBreakProcess to break into the debuggee."""
    try:
        kernel32 = ctypes.windll.kernel32
        PROCESS_ALL_ACCESS = 0x1F0FFF
        handle = kernel32.OpenProcess(PROCESS_ALL_ACCESS, False, pid)
        if handle:
            result = kernel32.DebugBreakProcess(handle)
            kernel32.CloseHandle(handle)
            return bool(result)
        return False
    except Exception:
        return False


class CdbPtyManager:
    """Singleton-style manager that holds at most one CDB session."""

    def __init__(self, on_output: Optional[Callable[[str], None]] = None,
                 on_state_change: Optional[Callable[[bool], None]] = None) -> None:
        self._session: Optional[CdbSession] = None
        self._user_on_output = on_output
        self._on_output = self._output_monitor
        self._on_state_change = on_state_change
        self._target_pid: Optional[int] = None
        self._exec_lock = Lock()
        self._was_attached = False
        self._is_running = False
        self._peb_cache: dict[str, tuple[str, str]] = {}

    def _output_monitor(self, text: str) -> None:
        """Wraps the user on_output callback to auto-detect break events."""
        if self._is_running and PROMPT_PATTERN.search(text):
            self._is_running = False
            log.info("Auto-detected break: prompt appeared while running")
            if self._on_state_change:
                try:
                    self._on_state_change(False)
                except Exception:
                    pass
        if self._user_on_output:
            self._user_on_output(text)

    @property
    def is_running(self) -> bool:
        return self._is_running

    @property
    def session(self) -> Optional[CdbSession]:
        return self._session

    def _ensure_no_session(self) -> None:
        if self._session is not None and self._session.is_alive:
            raise RuntimeError(
                "A CDB session is already running. Call stop_cdb first."
            )

    def _apply_symopt(self) -> None:
        if self._session is None:
            return
        for cmd in SYMOPT_INIT_COMMANDS:
            self._session.execute(cmd, timeout=5.0)

    def start(
        self,
        args: str,
        cdb_path: Optional[str] = None,
        symbol_paths: Optional[List[str]] = None,
    ) -> str:
        self._ensure_no_session()
        resolved_path = cdb_path or _find_cdb()
        sym_arg = _build_symbol_path_arg(symbol_paths)
        full_args = f"{sym_arg} {args}".strip() if sym_arg else args
        self._session = CdbSession(resolved_path, full_args, on_output=self._on_output)
        self._was_attached = False
        self._is_running = False
        output = self._session.wait_for_prompt(timeout=15.0)

        # If no CDB prompt appeared, the launch target likely failed
        if not PROMPT_PATTERN.search(strip_ansi(output)):
            self._session.stop()
            self._session = None
            # Try to extract a meaningful error from the output
            clean = strip_ansi(output).strip()
            # Take last few lines which usually contain the error
            tail = "\n".join(clean.splitlines()[-5:]) if clean else "(no output)"
            raise RuntimeError(f"Failed to launch: CDB prompt not detected.\n{tail}")

        self._apply_symopt()
        self._session.execute("l+t", timeout=5.0)
        return output

    def attach(
        self,
        pid: int,
        cdb_path: Optional[str] = None,
        symbol_paths: Optional[List[str]] = None,
    ) -> str:
        self._ensure_no_session()
        resolved_path = cdb_path or _find_cdb()
        sym_arg = _build_symbol_path_arg(symbol_paths)
        attach_args = f"{sym_arg} -p {pid}".strip() if sym_arg else f"-p {pid}"

        self._session = CdbSession(resolved_path, attach_args, on_output=self._on_output)
        output = self._session.wait_for_prompt(timeout=15.0)

        if any(p.search(output) for p in ATTACH_FAIL_PATTERNS):
            self._session.stop()
            self._session = None
            self._target_pid = None
            raise RuntimeError(
                f"Cannot attach to PID {pid}: the process is already being "
                f"debugged by another debugger (e.g. Visual Studio). "
                f"Detach the other debugger first, then retry."
            )

        self._target_pid = pid
        self._was_attached = True
        self._is_running = False
        self._apply_symopt()
        self._session.execute("l+t", timeout=5.0)

        try:
            cache_summary = self._cache_peb_modules()
            log.info("Post-attach PEB cache: %s", cache_summary)
            output += f"\n\n[Module cache] {cache_summary}"
        except Exception as e:
            log.warning("Post-attach PEB cache failed: %s", e)
            output += f"\n\n[Module cache] Warning: failed to cache PEB modules: {e}"

        return output

    def _cache_peb_modules(self) -> str:
        """Cache all loaded modules from the PEB for lazy on-demand loading.

        Only reads and parses the PEB — does NOT reload any modules.
        The cache is used later by ``load_symbols_smart`` when a specific
        module is actually needed (breakpoint, callstack, manual load).
        """
        if self._session is None:
            return "No active session."

        self._peb_cache.clear()

        self._session.execute(
            f".sympath+ {MS_SYMBOL_SERVER}", timeout=10.0
        )
        self._session.execute(".reload /f ntdll.dll", timeout=30.0)

        peb_output = self._session.execute("!peb", timeout=60.0)
        for line in peb_output.splitlines():
            m = PEB_MODULE_RE.match(line)
            if m:
                base_hex = m.group(1)
                dll_path = m.group(2).strip()
                dll_filename = os.path.basename(dll_path)
                self._peb_cache[dll_filename.lower()] = (base_hex, dll_path)

        if not self._peb_cache:
            msg = "Warning: !peb returned no modules — ntdll symbols may not have loaded."
            log.warning(msg)
            return msg

        msg = f"PEB cached {len(self._peb_cache)} modules (lazy load on demand)."
        log.info(msg)
        return msg

    def load_symbols_smart(self, module_name: str, timeout: float = 30.0) -> str:
        """Load symbols for a module, falling back to PEB cache if needed.

        If the module is already in CDB's module list, performs a normal
        ``.reload /f``.  Otherwise looks up the PEB cache for the base
        address and reloads with an explicit address.

        Thread-safe: acquires ``_exec_lock`` for the entire operation.
        """
        if self._session is None or not self._session.is_alive:
            raise RuntimeError("No active CDB session.")
        if not self._exec_lock.acquire(timeout=min(timeout, 10.0)):
            raise RuntimeError(
                "Debugger is busy with another command. "
                "Use break_in() to interrupt the current operation."
            )
        try:
            self._ensure_broken()

            lm_out = self._session.execute(f"lm m {module_name}", timeout=10.0)
            if LM_MODULE_RE.search(lm_out):
                return self._session.execute(
                    f".reload /f {module_name}.dll", timeout=timeout,
                )

            dll_filename = module_name.replace("_", "-") + ".dll"
            cache_entry = self._peb_cache.get(dll_filename.lower())
            if cache_entry:
                base_hex, full_path = cache_entry
                result = self._session.execute(
                    f".reload /f {dll_filename}=0x{base_hex}", timeout=timeout,
                )
                log.info("Loaded %s via PEB cache (base=0x%s)", module_name, base_hex)
                return result

            return (
                f"Module '{module_name}' not found in CDB module list or PEB cache. "
                f"Verify the module name (use underscores, e.g. UnrealEditor_Core)."
            )
        finally:
            self._exec_lock.release()

    def resolve_module_for_source(self, source_path: str) -> Optional[str]:
        """Ensure the module containing *source_path* is loaded in CDB.

        Uses two strategies:
          1. UE convention — extract ``Source/<ModuleName>/`` from the path
             and look for ``UnrealEditor-<ModuleName>.dll`` in the PEB cache.
          2. Longest common path prefix — compare *source_path* against every
             DLL full path in the PEB cache and pick the best match.

        If the module is already known to CDB, this is a no-op.
        If it is found in the PEB cache but missing from CDB, it is loaded.

        Returns the CDB module name on success, or ``None`` if no match.

        Thread-safe: acquires ``_exec_lock``.
        """
        if self._session is None or not self._session.is_alive:
            return None
        if not self._peb_cache:
            return None
        if not self._exec_lock.acquire(timeout=10.0):
            log.warning("resolve_module_for_source: lock busy")
            return None
        try:
            self._ensure_broken()
            norm = source_path.replace("/", "\\").lower()

            # --- Strategy 1: UE convention (Source/<ModuleName>/...) ---
            parts = norm.split("\\")
            for i, part in enumerate(parts):
                if part == "source" and i + 1 < len(parts):
                    ue_module = parts[i + 1]
                    dll_key = f"unrealeditor-{ue_module}.dll"
                    if dll_key in self._peb_cache:
                        return self._ensure_module_loaded(dll_key)
                    break

            # --- Strategy 2: longest common path prefix ---
            best_key: Optional[str] = None
            best_len = 0
            for dll_lower, (_, full_path) in self._peb_cache.items():
                dll_dir = os.path.dirname(full_path).lower()
                if not dll_dir:
                    continue
                try:
                    prefix = os.path.commonpath([norm, dll_dir])
                except ValueError:
                    continue
                if len(prefix) > best_len:
                    best_len = len(prefix)
                    best_key = dll_lower

            if best_key and best_len > 3:
                return self._ensure_module_loaded(best_key)

            return None
        except Exception as e:
            log.warning("resolve_module_for_source failed: %s", e)
            return None
        finally:
            self._exec_lock.release()

    def _ensure_module_loaded(self, dll_filename_lower: str) -> Optional[str]:
        """Check if a module is in CDB's list; if not, load it via PEB cache.

        Must be called while holding ``_exec_lock``.
        Returns the CDB module name, or ``None`` on failure.
        """
        cdb_name = dll_filename_lower.replace("-", "_")
        if cdb_name.endswith(".dll"):
            cdb_name = cdb_name[:-4]

        lm_out = self._session.execute(f"lm m {cdb_name}", timeout=10.0)
        if LM_MODULE_RE.search(lm_out):
            return cdb_name

        cache_entry = self._peb_cache.get(dll_filename_lower)
        if not cache_entry:
            return None

        base_hex, full_path = cache_entry
        dll_filename = os.path.basename(full_path)
        try:
            self._session.execute(
                f".reload /f {dll_filename}=0x{base_hex}", timeout=15.0,
            )
            log.info(
                "resolve_module_for_source: loaded %s (base=0x%s)",
                cdb_name, base_hex,
            )
            return cdb_name
        except Exception as e:
            log.warning("Failed to load %s: %s", cdb_name, e)
            return None

    def execute(self, command: str, timeout: float = 30.0) -> str:
        if self._session is None or not self._session.is_alive:
            raise RuntimeError("No active CDB session. Call start_cdb first.")
        if not self._exec_lock.acquire(timeout=min(timeout, 10.0)):
            raise RuntimeError(
                "Debugger is busy with another command. "
                "Use break_in() to interrupt the current operation."
            )
        try:
            self._ensure_broken()
            result = self._session.execute(command, timeout)
            if not PROMPT_PATTERN.search(strip_ansi(result)):
                self._is_running = True
            return result
        finally:
            self._exec_lock.release()

    def read_output(self, timeout: float = 5.0) -> str:
        if self._session is None or not self._session.is_alive:
            raise RuntimeError("No active CDB session. Call start_cdb first.")
        return self._session.read_output(timeout)

    def break_in(self) -> bool:
        """Break into the debuggee. Safe to call from any thread without lock."""
        if self._target_pid:
            result = _debug_break_process(self._target_pid)
            if result:
                self._is_running = False
            return result
        if self._session and self._session.is_alive:
            self._session.send("\x03")
            self._is_running = False
            return True
        return False

    def _ensure_broken(self) -> None:
        """Ensure debuggee is in break state. Must be called under _exec_lock."""
        if self._session is None or not self._session.is_alive:
            return

        if self._is_running:
            log.info("Auto-breaking: debuggee is running (flag set)")
            self.break_in()
            self._session.wait_for_prompt(timeout=5.0)
            return

        with self._session._lock:
            clean = strip_ansi(self._session._buffer)
            if PROMPT_PATTERN.search(clean):
                return

        self._session.send("* probe\r\n")
        time.sleep(0.3)

        with self._session._lock:
            clean = strip_ansi(self._session._buffer)
            if PROMPT_PATTERN.search(clean):
                return

        log.info("Auto-breaking: debuggee appears to be running (probe)")
        self.break_in()
        self._session.wait_for_prompt(timeout=5.0)

    def continue_execution(self) -> str:
        """Resume the debuggee. Thread-safe, usable from both MCP and Web UI."""
        if self._session is None or not self._session.is_alive:
            raise RuntimeError("No active CDB session. Call start_cdb first.")
        if self._is_running:
            return "Debuggee is already running."
        if not self._exec_lock.acquire(timeout=5.0):
            raise RuntimeError("Debugger is busy with another command.")
        try:
            with self._session._lock:
                self._session._buffer = ""
            self._is_running = True
            self._session.send("g\r\n")
            time.sleep(0.3)
            return self._session.read_output(timeout=0.5)
        finally:
            self._exec_lock.release()

    @property
    def target_pid(self) -> Optional[int]:
        return self._target_pid

    def detach(self) -> str:
        """Detach from the debuggee without killing it (qd). Pairs with attach()."""
        if self._session is None:
            return "No active CDB session."
        if self._is_running:
            self.break_in()
            self._session.wait_for_prompt(timeout=5.0)
        self._is_running = False
        self._peb_cache.clear()
        self._session.stop(detach=True)
        self._session = None
        self._target_pid = None
        return "CDB detached - target process continues running."

    def stop(self) -> str:
        """Quit CDB and terminate the debuggee (q). Pairs with start()."""
        if self._session is None:
            return "No active CDB session."
        self._is_running = False
        self._peb_cache.clear()
        self._session.stop(detach=False)
        self._session = None
        self._target_pid = None
        return "CDB session stopped - target process terminated."

    def cleanup(self) -> None:
        """Shutdown cleanup: detach if attached, terminate if started."""
        if self._session is None or not self._session.is_alive:
            return
        try:
            if self._was_attached:
                log.warning("MCP shutting down - detaching from PID %s (process keeps running)", self._target_pid)
                self._session.stop(detach=True)
            else:
                log.warning("MCP shutting down - terminating CDB session and debuggee")
                self._session.stop(detach=False)
        except Exception as e:
            log.error("Cleanup failed: %s", e)
        finally:
            self._is_running = False
            self._session = None
            self._target_pid = None
