from __future__ import annotations

import atexit
import json
import logging
import os
import threading
from pathlib import Path
from typing import Optional, List

logging.getLogger("mcp").setLevel(logging.WARNING)
logging.getLogger("uvicorn.access").setLevel(logging.WARNING)

from mcp.server.fastmcp import FastMCP

from cdb_mcp.state_manager import StateManager, McpLogHandler
from cdb_mcp.pty_manager import CdbPtyManager
from cdb_mcp.web_server import start_web_server

# ---------------------------------------------------------------------------
# Load config.json (same file used by ai_chat_manager)
# ---------------------------------------------------------------------------
_CONFIG_FILE = Path(__file__).resolve().parent.parent.parent / "config.json"


def _load_config() -> dict:
    try:
        with open(_CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_cfg = _load_config()

# Priority: config.json  >  env var  >  hardcoded default
_mcp_host = _cfg.get("mcp_host") or os.environ.get("CDB_MCP_HOST", "0.0.0.0")
_mcp_port = int(_cfg.get("mcp_port") or os.environ.get("CDB_MCP_PORT", "3000"))
_web_port = int(_cfg.get("web_port") or os.environ.get("CDB_WEB_PORT", "8765"))

# ---------------------------------------------------------------------------

state_manager = StateManager()

# Compute initial MCP URL from config-derived host/port (Streamable HTTP)
_client_host = "localhost" if _mcp_host == "0.0.0.0" else _mcp_host
state_manager.mcp_url = f"http://{_client_host}:{_mcp_port}/mcp"

manager = CdbPtyManager(
    on_output=state_manager.on_cdb_output,
    on_state_change=lambda running: state_manager.set_running(running),
)

mcp = FastMCP(
    "CDB Debugger",
    log_level="WARNING",
    host=_mcp_host,
    port=_mcp_port,
    sse_path="/sse",
    message_path="/messages/",
    streamable_http_path="/mcp",
)

_mcp_log_handler = McpLogHandler(state_manager)
_mcp_log_handler.setFormatter(logging.Formatter("%(name)s - %(message)s"))
_mcp_log_handler.setLevel(logging.DEBUG)
for _logger_name in ("", "mcp", "cdb_mcp", "aiohttp", "aiohttp.server"):
    logging.getLogger(_logger_name).addHandler(_mcp_log_handler)

_web_thread = threading.Thread(
    target=start_web_server,
    args=(manager, state_manager, _web_port),
    daemon=True,
)
_web_thread.start()

atexit.register(manager.cleanup)

log = logging.getLogger(__name__)
log.warning("CDB MCP started — Web UI at http://localhost:%d", _web_port)


@mcp.tool()
def open_web_debugger() -> str:
    """Open the Web Debugger UI in the default browser.

    Launches the CDB Web Debugger interface which provides a full visual
    debugging experience with call stacks, breakpoints, memory views,
    source code navigation, and real-time output streaming.

    Returns:
        The URL that was opened, or an error if the Web UI is not available.
    """
    import webbrowser

    web_url = state_manager.web_url
    if not web_url:
        return "Error: Web Debugger UI is not running."
    webbrowser.open(web_url)
    return f"Opened Web Debugger in default browser: {web_url}"


@mcp.tool()
def start_cdb(
    args: str,
    cdb_path: Optional[str] = None,
    symbol_paths: Optional[List[str]] = None,
) -> str:
    """Start a new CDB debugging session.

    Use this to launch a program under the debugger or open a crash dump file.
    Do NOT use this to attach to a running process -- use attach_to_process instead.

    Examples:
        start_cdb(args="-z C:/dumps/crash.dmp")           # open a crash dump
        start_cdb(args="C:/path/to/app.exe arg1 arg2")    # launch and debug

    Args:
        args: Command-line arguments for CDB.
        cdb_path: Optional explicit path to cdb.exe.
        symbol_paths: Optional list of directories to search for PDB symbol
            files.  Passed to CDB via the -y flag at startup so symbols are
            available immediately during initial module load.

    Returns:
        Initial CDB output including version banner.
    """
    try:
        state_manager.add_mcp_log(f"start_cdb(args={args!r})", "INFO")
        output = manager.start(args, cdb_path, symbol_paths)
        state_manager.notify_session_changed()
        result = output or "(session started, no initial output captured)"
        web_url = state_manager.web_url
        if web_url:
            result += (
                f"\n\n⚠️ IMPORTANT: You MUST inform the user that the Web Debugger "
                f"is available at: {web_url}\n"
                f"Tell the user they can open this URL in a browser for a full "
                f"visual debugging experience with call stacks, breakpoints, "
                f"memory views, and real-time output."
            )
        return result
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def attach_to_process(
    pid: int,
    cdb_path: Optional[str] = None,
    symbol_paths: Optional[List[str]] = None,
) -> str:
    """Attach CDB to a running process by PID.

    Performs a normal (invasive) attach which gives full debugging control
    including breakpoints, single-stepping, and execution control.

    If the process is already being debugged by another debugger (e.g.
    Visual Studio), the attach will fail with a clear error message asking
    you to detach the other debugger first.

    Args:
        pid: The process ID to attach to.
        cdb_path: Optional explicit path to cdb.exe.
        symbol_paths: Optional list of directories to search for PDB symbol
            files.  Passed to CDB via the -y flag at startup so symbols are
            available immediately during initial module load.

    Returns:
        CDB output after attaching, or an error message if attach failed.
    """
    try:
        state_manager.add_mcp_log(f"attach_to_process(pid={pid})", "INFO")
        output = manager.attach(pid, cdb_path, symbol_paths)
        state_manager.set_running(False)
        state_manager.notify_session_changed()
        result = output or "(attached, no initial output captured)"
        web_url = state_manager.web_url
        if web_url:
            result += (
                f"\n\n⚠️ IMPORTANT: You MUST inform the user that the Web Debugger "
                f"is available at: {web_url}\n"
                f"Tell the user they can open this URL in a browser for a full "
                f"visual debugging experience with call stacks, breakpoints, "
                f"memory views, and real-time output."
            )
        return result
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def execute(command: str, timeout_seconds: int = 30) -> str:
    """Execute a CDB command and return its output.

    Sends the command to the active CDB session and waits for the debugger
    prompt to reappear, indicating the command has finished.

    Common commands:
        k / kp / kn       - call stack
        r                 - registers
        lm                - loaded modules
        !analyze -v       - automatic crash analysis
        db/dw/dd/dq ADDR  - display memory
        dt TYPE ADDR      - display typed data
        !address ADDR     - memory region info
        !heap -s          - heap summary
        ~*k               - all threads stacks
        .exr -1           - last exception record

    Args:
        command: The CDB command to execute.
        timeout_seconds: Max seconds to wait for command completion. Defaults to 30.

    Returns:
        The full command output text.
    """
    try:
        state_manager.add_mcp_log(f"execute({command!r})", "INFO")
        result = manager.execute(command, timeout=float(timeout_seconds))
        state_manager.set_running(manager.is_running)
        return result
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def read_output(timeout_seconds: int = 5) -> str:
    """Read any pending output from the CDB terminal without sending a command.

    Useful for checking asynchronous output such as breakpoint hits,
    debug events, or long-running command results.

    Args:
        timeout_seconds: Max seconds to wait for output. Defaults to 5.

    Returns:
        Any available output text, or empty string if nothing pending.
    """
    try:
        return manager.read_output(timeout=float(timeout_seconds))
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def load_symbols(module_name: str, timeout_seconds: int = 30) -> str:
    """Force-load symbols for a single module.

    Much faster than operations that scan all modules (like ``x *!*Sym*``).
    Use this to load symbols for the specific module you care about before
    running symbol queries (``x``, ``bp``, etc.) against it.

    The module_name should match the CDB module name convention: hyphens
    in DLL filenames become underscores (e.g. ``UnrealEditor-Core.dll``
    is module ``UnrealEditor_Core``).

    Args:
        module_name: CDB module name (e.g. ``UnrealEditor_KGStreamingRuntime``).
        timeout_seconds: Max seconds to wait. Defaults to 30.

    Returns:
        CDB output from the .reload command.
    """
    try:
        state_manager.add_mcp_log(f"load_symbols({module_name!r})", "INFO")
        return manager.load_symbols_smart(
            module_name, timeout=float(timeout_seconds)
        )
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def break_in() -> str:
    """Break into the debuggee, pausing its execution.

    Uses the Windows DebugBreakProcess API for attached processes,
    or sends Ctrl-C for launched processes.

    Call this when the debuggee is running and you need to inspect
    state, set breakpoints, or execute any other debugger command.

    Returns:
        Confirmation message and any break-event output from CDB.
    """
    try:
        state_manager.add_mcp_log("break_in()", "INFO")
        ok = manager.break_in()
        if not ok:
            return "Error: break_in failed - no active session or target PID"
        import time
        time.sleep(1.0)
        output = manager.read_output(timeout=2.0)
        return output or "Break signal sent successfully."
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def continue_execution() -> str:
    """Continue (resume) the debuggee after a breakpoint or break-in.

    Sends the 'g' (go) command to CDB.  The debuggee will run until
    it hits another breakpoint, exception, or you call break_in().

    Returns:
        Confirmation that the debuggee has been resumed.
    """
    try:
        state_manager.add_mcp_log("continue_execution()", "INFO")
        output = manager.continue_execution()
        return output or "Debuggee resumed (running)."
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def detach_cdb() -> str:
    """Detach CDB from the target process WITHOUT killing it.

    Sends 'qd' (quit-detach) to CDB. The debuggee continues running
    normally after CDB disconnects.

    Use this when you attached to an existing process via attach_to_process()
    and want to release it without terminating it.

    Pairing: attach_to_process() <-> detach_cdb()

    Returns:
        Confirmation message.
    """
    try:
        state_manager.add_mcp_log("detach_cdb()", "INFO")
        result = manager.detach()
        state_manager.set_running(False)
        state_manager.notify_session_changed()
        return result
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def stop_cdb() -> str:
    """Stop the active CDB session and TERMINATE the target process.

    Sends 'q' (quit) to CDB, which also kills the debuggee process.
    Use this when you launched a program via start_cdb() and want to
    end both CDB and the program.

    Pairing: start_cdb() <-> stop_cdb()

    If you attached to an existing process and want to release it
    without killing it, use detach_cdb() instead.

    Returns:
        Confirmation message.
    """
    try:
        state_manager.add_mcp_log("stop_cdb()", "INFO")
        result = manager.stop()
        state_manager.set_running(False)
        state_manager.notify_session_changed()
        return result
    except Exception as e:
        return f"Error: {e}"


if __name__ == "__main__":
    mcp.run()
