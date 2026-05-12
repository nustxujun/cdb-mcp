from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

from aiohttp import web

from cdb_mcp.pty_manager import CdbPtyManager
from cdb_mcp.state_manager import StateManager
from cdb_mcp.file_index import FileIndex
from cdb_mcp.ai_chat_manager import AiChatManager

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

CDB_CONTROL_COMMANDS = {
    "continue": "g",
    "stepover": "p",
    "stepinto": "t",
    "stepout": "gu",
    "break": "\x03",  # Ctrl+C
    "restart": ".restart",
}


_RE_FRAME_STANDARD = re.compile(
    r"^\s*[\s#]*(\d+)\s+"
    r"([0-9a-fA-F`]+)\s+"
    r"([0-9a-fA-F`\-]+)\s+"
    r"(.+)"
)
_RE_FRAME_INLINE = re.compile(
    r"^\s*[\s#]*(\d+)\s+"
    r"\(Inline\s+Function\)\s+"
    r"[-`\s]+\s+"
    r"(.+)",
    re.IGNORECASE,
)
_RE_SOURCE_INFO = re.compile(r"\[([^\]]+?)\s+@\s*(\d+)\]")


def _parse_callstack(raw: str) -> list[dict]:
    frames = []
    for line in raw.splitlines():
        m = _RE_FRAME_STANDARD.match(line)
        if m:
            frame_num, child_sp, ret_addr, func_info = m.groups()
            address = ret_addr.replace("`", "").replace("-", "")
        else:
            m = _RE_FRAME_INLINE.match(line)
            if m:
                frame_num = m.group(1)
                func_info = m.group(2)
                address = ""
            else:
                continue

        func_info = func_info.strip()
        src_file, src_line = "", 0
        src_match = _RE_SOURCE_INFO.search(func_info)
        if src_match:
            src_file = src_match.group(1).strip()
            src_line = int(src_match.group(2))
            func_display = func_info[:src_match.start()].strip()
        else:
            func_display = func_info

        frames.append({
            "num": int(frame_num),
            "address": address,
            "function": func_display,
            "file": src_file,
            "line": src_line,
        })
    return frames


def _parse_threads(raw: str) -> list[dict]:
    threads = []
    for line in raw.splitlines():
        m = re.match(
            r"\s*([.*#>]?)\s*(\d+)\s+Id:\s+([0-9a-fA-F]+)\.([0-9a-fA-F]+)\s+Suspend:\s+(\d+)\s+Teb:\s+([0-9a-fA-F`]+)\s*(.*)",
            line,
        )
        if m:
            marker, num, pid, tid, suspend, teb, state = m.groups()
            threads.append({
                "num": int(num),
                "current": marker.strip() in (".", "#", ">"),
                "pid": pid,
                "tid": tid,
                "suspend": int(suspend),
                "state": state.strip(),
            })
    return threads


def _parse_breakpoints(raw: str) -> list[dict]:
    bps = []
    for line in raw.splitlines():
        m = re.match(
            r"\s*(\d+)\s+(e|d)u?\s+([0-9a-fA-F`]+)\s+(.*)",
            line,
        )
        if m:
            bp_id, enabled, addr, rest = m.groups()
            src_file, src_line = "", 0
            src_match = re.search(r"\[([^\]]+)\s+@\s*(\d+)\]", rest)
            if src_match:
                src_file = src_match.group(1).strip()
                src_line = int(src_match.group(2))
            else:
                src_match = re.search(r"`([^`]+)`:(\d+)", rest)
                if src_match:
                    src_file = src_match.group(1).strip()
                    src_line = int(src_match.group(2))
            bps.append({
                "id": int(bp_id),
                "enabled": enabled == "e",
                "address": addr.replace("`", ""),
                "expression": rest.strip(),
                "file": src_file,
                "line": src_line,
            })
    return bps


def _parse_locals(raw: str) -> list[dict]:
    variables = []
    for line in raw.splitlines():
        m = re.match(r"\s*(.+?)\s*=\s*(.*)", line)
        if m:
            name, value = m.groups()
            name = name.strip()
            if name and not name.startswith("@") and "prv" not in name[:10]:
                clean_name = re.sub(r"^.*?\s+", "", name) if " " in name else name
                variables.append({"name": clean_name, "value": value.strip()})
    return variables


def create_app(manager: CdbPtyManager, state: StateManager) -> web.Application:
    app = web.Application()
    app["manager"] = manager
    app["file_index"] = FileIndex()
    app["state"] = state

    # AI Chat Manager
    ai_chat = AiChatManager(
        on_event=lambda evt: state._notify("ai_" + evt["type"], evt),
        on_cli_log=lambda msg, level: state.add_mcp_log(msg, level),
        mcp_url=state.mcp_url,
    )
    app["ai_chat"] = ai_chat

    app.router.add_get("/", handle_index)
    app.router.add_get("/ws", handle_ws)
    app.router.add_get("/api/status", handle_status)
    app.router.add_get("/api/callstack", handle_callstack)
    app.router.add_get("/api/threads", handle_threads)
    app.router.add_post("/api/threads/switch", handle_thread_switch)
    app.router.add_get("/api/output", handle_output)
    app.router.add_get("/api/output/stats", handle_output_stats)
    app.router.add_get("/api/source", handle_source)
    app.router.add_get("/api/breakpoints", handle_breakpoints)
    app.router.add_post("/api/breakpoints", handle_add_breakpoint)
    app.router.add_put("/api/breakpoints/{id}/enable", handle_enable_breakpoint)
    app.router.add_put("/api/breakpoints/{id}/disable", handle_disable_breakpoint)
    app.router.add_delete("/api/breakpoints/{id}", handle_delete_breakpoint)
    app.router.add_get("/api/watches", handle_get_watches)
    app.router.add_post("/api/watches", handle_add_watch)
    app.router.add_delete("/api/watches/{id}", handle_delete_watch)
    app.router.add_get("/api/locals", handle_locals)
    app.router.add_get("/api/memory", handle_memory)
    app.router.add_post("/api/execute", handle_execute)
    app.router.add_post("/api/control/{action}", handle_control)
    app.router.add_get("/api/mcplog", handle_mcplog)
    app.router.add_get("/api/open_file_dialog", handle_open_file_dialog)
    app.router.add_get("/api/project_root", handle_project_root)
    app.router.add_get("/api/filetree", handle_filetree)
    app.router.add_get("/api/search_files", handle_search_files)
    app.router.add_get("/api/index_status", handle_index_status)
    app.router.add_post("/api/index_rebuild", handle_index_rebuild)
    app.router.add_get("/api/processes", handle_processes)
    app.router.add_post("/api/attach", handle_attach)
    app.router.add_post("/api/detach", handle_detach)
    app.router.add_get("/api/launch/config", handle_launch_config)
    app.router.add_post("/api/launch", handle_launch)
    app.router.add_post("/api/stop", handle_stop)

    # AI Chat routes
    app.router.add_post("/api/ai/send", handle_ai_send)
    app.router.add_get("/api/ai/config", handle_ai_get_config)
    app.router.add_post("/api/ai/config", handle_ai_set_config)
    app.router.add_post("/api/ai/model", handle_ai_set_model)
    app.router.add_post("/api/ai/reset", handle_ai_reset)
    app.router.add_get("/api/ai/history", handle_ai_history)
    app.router.add_post("/api/ai/cancel", handle_ai_cancel)
    app.router.add_post("/api/ai/permission", handle_ai_permission)
    app.router.add_get("/api/ai/local_settings", handle_ai_get_local_settings)
    app.router.add_post("/api/ai/local_settings", handle_ai_set_local_settings)

    return app


def _json(data: Any, status: int = 200) -> web.Response:
    return web.json_response(data, status=status)


def _get_mgr(request: web.Request) -> CdbPtyManager:
    return request.app["manager"]


def _get_state(request: web.Request) -> StateManager:
    return request.app["state"]


def _exec_cdb(request: web.Request, cmd: str, timeout: float = 10.0) -> str:
    mgr = _get_mgr(request)
    return mgr.execute(cmd, timeout=timeout)


# -- Handlers --

async def handle_index(request: web.Request) -> web.Response:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        return web.Response(text="index.html not found", status=404)
    return web.FileResponse(index_path)


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    state = _get_state(request)
    state.register_ws(ws)
    try:
        async for msg in ws:
            pass
    finally:
        state.unregister_ws(ws)
    return ws


async def handle_status(request: web.Request) -> web.Response:
    mgr = _get_mgr(request)
    state = _get_state(request)
    session = mgr.session
    has_session = session is not None and session.is_alive
    if not has_session:
        dbg_status = "disconnected"
    elif state.is_running:
        dbg_status = "running"
    else:
        dbg_status = "broken"
    return _json({"connected": has_session, "status": dbg_status, "was_attached": mgr._was_attached})


async def handle_callstack(request: web.Request) -> web.Response:
    try:
        raw = await asyncio.to_thread(_exec_cdb, request, "kn", 10.0)
        frames = _parse_callstack(raw)
        return _json({"frames": frames, "raw": raw})
    except Exception as e:
        return _json({"frames": [], "error": str(e)})


async def handle_threads(request: web.Request) -> web.Response:
    try:
        raw = await asyncio.to_thread(_exec_cdb, request, "~", 10.0)
        threads = _parse_threads(raw)
        return _json({"threads": threads, "raw": raw})
    except Exception as e:
        return _json({"threads": [], "error": str(e)})


async def handle_thread_switch(request: web.Request) -> web.Response:
    body = await request.json()
    thread_num = body.get("thread")
    if thread_num is None:
        return _json({"error": "missing thread number"}, 400)
    try:
        raw = await asyncio.to_thread(_exec_cdb, request, f"~{thread_num}s", 10.0)
        return _json({"ok": True, "raw": raw})
    except Exception as e:
        return _json({"error": str(e)}, 500)


async def handle_output(request: web.Request) -> web.Response:
    state = _get_state(request)
    offset = int(request.query.get("offset", "0"))
    limit = int(request.query.get("limit", "500"))
    filter_text = request.query.get("filter", "")
    data = state.output.get_range(offset, limit, filter_text)
    return _json(data)


async def handle_output_stats(request: web.Request) -> web.Response:
    state = _get_state(request)
    return _json({"total": state.output.total_lines})


async def handle_source(request: web.Request) -> web.Response:
    file_path = request.query.get("file", "")
    if not file_path:
        return _json({"error": "missing file parameter"}, 400)
    try:
        p = Path(file_path)
        if not p.exists():
            return _json({"error": f"file not found: {file_path}"}, 404)
        text = p.read_text(encoding="utf-8", errors="replace")
        return _json({"file": file_path, "content": text, "lines": text.count("\n") + 1})
    except Exception as e:
        return _json({"error": str(e)}, 500)


_RE_LN_SOURCE = re.compile(r"^\s*(.+?)\((\d+)\)\s*$", re.MULTILINE)


async def handle_breakpoints(request: web.Request) -> web.Response:
    try:
        raw = await asyncio.to_thread(_exec_cdb, request, "bl", 10.0)
        bps = _parse_breakpoints(raw)
        for bp in bps:
            if bp["file"]:
                continue
            try:
                ln_out = await asyncio.to_thread(
                    _exec_cdb, request, f"ln 0x{bp['address']}", 5.0
                )
                m = _RE_LN_SOURCE.search(ln_out)
                if m:
                    bp["file"] = m.group(1).strip()
                    bp["line"] = int(m.group(2))
            except Exception:
                pass
        return _json({"breakpoints": bps, "raw": raw})
    except Exception as e:
        return _json({"breakpoints": [], "error": str(e)})


_RE_SOURCE_BP = re.compile(r"`([^`]+)`:(\d+)")


async def handle_add_breakpoint(request: web.Request) -> web.Response:
    body = await request.json()
    bp_type = body.get("type", "code")
    expr = body.get("expression", "")
    if not expr:
        return _json({"error": "missing expression"}, 400)
    state = _get_state(request)
    mgr = _get_mgr(request)
    try:
        if bp_type == "code":
            src_match = _RE_SOURCE_BP.match(expr)
            if src_match:
                filepath = src_match.group(1)
                linenum = src_match.group(2)
                resolved = await asyncio.to_thread(
                    mgr.resolve_module_for_source, filepath
                )
                if resolved:
                    state.add_mcp_log(
                        f"[WebUI] auto-loaded module {resolved} for {Path(filepath).name}",
                        "INFO",
                    )
                expr = f"`{filepath}:{linenum}`"

        if bp_type == "data":
            size = body.get("size", "4")
            access = body.get("access", "w")
            cmd = f"ba {access}{size} {expr}"
        else:
            cmd = f"bp {expr}"
        state.add_mcp_log(f"[WebUI] add breakpoint: {cmd}", "INFO")
        raw = await asyncio.to_thread(_exec_cdb, request, cmd, 10.0)
        return _json({"ok": True, "raw": raw})
    except Exception as e:
        state.add_mcp_log(f"[WebUI] add breakpoint failed: {e}", "ERROR")
        return _json({"error": str(e)}, 500)


async def handle_enable_breakpoint(request: web.Request) -> web.Response:
    bp_id = request.match_info["id"]
    state = _get_state(request)
    state.add_mcp_log(f"[WebUI] enable breakpoint {bp_id}", "INFO")
    try:
        raw = await asyncio.to_thread(_exec_cdb, request, f"be {bp_id}", 10.0)
        return _json({"ok": True, "raw": raw})
    except Exception as e:
        return _json({"error": str(e)}, 500)


async def handle_disable_breakpoint(request: web.Request) -> web.Response:
    bp_id = request.match_info["id"]
    state = _get_state(request)
    state.add_mcp_log(f"[WebUI] disable breakpoint {bp_id}", "INFO")
    try:
        raw = await asyncio.to_thread(_exec_cdb, request, f"bd {bp_id}", 10.0)
        return _json({"ok": True, "raw": raw})
    except Exception as e:
        return _json({"error": str(e)}, 500)


async def handle_delete_breakpoint(request: web.Request) -> web.Response:
    bp_id = request.match_info["id"]
    state = _get_state(request)
    state.add_mcp_log(f"[WebUI] delete breakpoint {bp_id}", "INFO")
    try:
        raw = await asyncio.to_thread(_exec_cdb, request, f"bc {bp_id}", 10.0)
        return _json({"ok": True, "raw": raw})
    except Exception as e:
        return _json({"error": str(e)}, 500)


async def handle_get_watches(request: web.Request) -> web.Response:
    state = _get_state(request)
    watches = state.get_watches()
    mgr = _get_mgr(request)
    if mgr.session and mgr.session.is_alive:
        for w in watches:
            try:
                raw = await asyncio.to_thread(_exec_cdb, request, f"?? {w['expr']}", 5.0)
                lines = [l for l in raw.splitlines() if l.strip() and not re.match(r"\d+:\d+>", l)]
                w["value"] = "\n".join(lines).strip() if lines else "(no value)"
            except Exception:
                w["value"] = "(error)"
    return _json({"watches": watches})


async def handle_add_watch(request: web.Request) -> web.Response:
    body = await request.json()
    expr = body.get("expr", "")
    watch_id = body.get("id")
    state = _get_state(request)
    if watch_id is not None:
        w = state.update_watch(int(watch_id), expr)
        if w:
            return _json(w.to_dict())
        return _json({"error": "watch not found"}, 404)
    else:
        w = state.add_watch(expr)
        return _json(w.to_dict())


async def handle_delete_watch(request: web.Request) -> web.Response:
    watch_id = int(request.match_info["id"])
    state = _get_state(request)
    if state.remove_watch(watch_id):
        return _json({"ok": True})
    return _json({"error": "watch not found"}, 404)


async def handle_locals(request: web.Request) -> web.Response:
    try:
        raw = await asyncio.to_thread(_exec_cdb, request, "dv /t /v", 10.0)
        variables = _parse_locals(raw)
        return _json({"locals": variables, "raw": raw})
    except Exception as e:
        return _json({"locals": [], "error": str(e)})


async def handle_memory(request: web.Request) -> web.Response:
    addr = request.query.get("addr", "")
    length = request.query.get("len", "128")
    fmt = request.query.get("format", "db")
    if not addr:
        return _json({"error": "missing addr parameter"}, 400)
    if fmt not in ("db", "dw", "dd", "dq", "dc"):
        fmt = "db"
    try:
        cmd = f"{fmt} {addr} L{length}"
        raw = await asyncio.to_thread(_exec_cdb, request, cmd, 10.0)
        return _json({"memory": raw, "addr": addr, "format": fmt})
    except Exception as e:
        return _json({"error": str(e)}, 500)


async def handle_execute(request: web.Request) -> web.Response:
    body = await request.json()
    cmd = body.get("command", "")
    timeout = body.get("timeout", 30)
    if not cmd:
        return _json({"error": "missing command"}, 400)
    state = _get_state(request)
    state.add_mcp_log(f"[WebUI] execute: {cmd}", "INFO")
    try:
        raw = await asyncio.to_thread(_exec_cdb, request, cmd, float(timeout))
        return _json({"output": raw})
    except Exception as e:
        state.add_mcp_log(f"[WebUI] execute failed: {e}", "ERROR")
        return _json({"error": str(e)}, 500)


async def handle_control(request: web.Request) -> web.Response:
    action = request.match_info["action"]
    cdb_cmd = CDB_CONTROL_COMMANDS.get(action)
    if cdb_cmd is None:
        return _json({"error": f"unknown action: {action}"}, 400)
    state = _get_state(request)
    state.add_mcp_log(f"[WebUI] control: {action}", "INFO")
    try:
        mgr = _get_mgr(request)
        if action == "break":
            if mgr.session and mgr.session.is_alive:
                ok = await asyncio.to_thread(mgr.break_in)
                if ok:
                    await asyncio.sleep(1.0)
                    state.set_running(False)
                    state.add_mcp_log(f"[WebUI] break signal sent (DebugBreakProcess)", "INFO")
                    return _json({"ok": True, "output": "break signal sent via DebugBreakProcess"})
                state.add_mcp_log(f"[WebUI] break_in failed", "ERROR")
                return _json({"error": "break_in failed"}, 500)
            return _json({"error": "no active session"}, 400)
        if action == "continue":
            if mgr.session and mgr.session.is_alive:
                state.set_running(True)
                result = await asyncio.to_thread(mgr.continue_execution)
                if not mgr.is_running:
                    state.set_running(False)
                return _json({"ok": True, "output": result or "running"})
            return _json({"error": "no active session"}, 400)
        raw = await asyncio.to_thread(_exec_cdb, request, cdb_cmd, 30.0)
        return _json({"ok": True, "output": raw})
    except Exception as e:
        state.add_mcp_log(f"[WebUI] control {action} failed: {e}", "ERROR")
        return _json({"error": str(e)}, 500)


async def handle_mcplog(request: web.Request) -> web.Response:
    state = _get_state(request)
    offset = int(request.query.get("offset", "0"))
    limit = int(request.query.get("limit", "500"))
    data = state.get_mcp_logs(offset, limit)
    return _json(data)


def _list_processes() -> list[dict]:
    """List running processes using tasklist on Windows."""
    try:
        result = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=10,
        )
        processes = []
        reader = csv.reader(io.StringIO(result.stdout))
        for row in reader:
            if len(row) >= 5:
                name, pid_str, session_name, session_num, mem = row[:5]
                try:
                    pid = int(pid_str)
                except ValueError:
                    continue
                processes.append({
                    "name": name.strip(),
                    "pid": pid,
                    "session": session_name.strip(),
                    "memory": mem.strip(),
                })
        return processes
    except Exception as e:
        log.error(f"Failed to list processes: {e}")
        return []




async def handle_open_file_dialog(request: web.Request) -> web.Response:
    """Open a native Windows file dialog and return the selected path."""
    def _pick_file() -> str:
        import tkinter as tk
        from tkinter import filedialog
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        root.focus_force()
        path = filedialog.askopenfilename(
            title="Open Source File",
            filetypes=[
                ("Source Files", "*.c;*.cpp;*.cc;*.cxx;*.h;*.hpp;*.hxx;*.inl;*.cs;*.py;*.js;*.ts"),
                ("C/C++ Files", "*.c;*.cpp;*.cc;*.cxx;*.h;*.hpp;*.hxx;*.inl"),
                ("All Files", "*.*"),
            ],
        )
        root.destroy()
        return path or ""

    path = await asyncio.to_thread(_pick_file)
    if path:
        return _json({"path": path.replace("/", "\\")})
    return _json({"path": None, "cancelled": True})


async def handle_project_root(request: web.Request) -> web.Response:
    """Detect project root by walking up from process exe path."""
    mgr = _get_mgr(request)
    exe_path = request.query.get("exe", "").strip().strip('"').strip("'")
    if not exe_path:
        if not mgr.session or not mgr.session.is_alive:
            return _json({"root": None, "error": "no active session"})
        try:
            raw = await asyncio.to_thread(_exec_cdb, request, "|.", 5.0)
            exe_match = re.search(r'image\s*=\s*(.+)', raw, re.IGNORECASE)
            if not exe_match:
                exe_match = re.search(r'\b([A-Za-z]:\\[^\r\n]+\.exe)', raw, re.IGNORECASE)
            if not exe_match:
                return _json({"root": None})
            exe_path = exe_match.group(1).strip().strip('"').strip("'")
        except Exception as e:
            return _json({"root": None, "error": str(e)})
    try:
        markers = {".git", ".cursor", ".claude", ".vs", ".vscode", ".idea"}
        current = Path(exe_path).parent
        for _ in range(30):
            if any((current / m).exists() for m in markers):
                idx: FileIndex = request.app["file_index"]
                idx.build_async(str(current))
                return _json({"root": str(current)})
            parent = current.parent
            if parent == current:
                break
            current = parent
        return _json({"root": None})
    except Exception as e:
        return _json({"root": None, "error": str(e)})


async def handle_filetree(request: web.Request) -> web.Response:
    """List directory contents for file tree (one level, lazy load)."""
    dir_path = request.query.get("dir", "")
    filter_text = request.query.get("filter", "").lower()
    if not dir_path:
        return _json({"error": "missing dir parameter"}, 400)
    if ".." in dir_path:
        return _json({"error": "invalid path"}, 400)
    try:
        p = Path(dir_path)
        if not p.exists() or not p.is_dir():
            return _json({"error": f"not a directory: {dir_path}"}, 404)
        entries = []
        try:
            items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        except PermissionError:
            return _json({"entries": [], "error": "permission denied"})
        for item in items:
            name = item.name
            if name.startswith("."):
                continue
            if filter_text and filter_text not in name.lower():
                continue
            entries.append({
                "name": name,
                "type": "dir" if item.is_dir() else "file",
                "path": str(item),
            })
        return _json({"entries": entries})
    except Exception as e:
        return _json({"error": str(e)}, 500)




async def handle_search_files(request: web.Request) -> web.Response:
    """Search files using the cached index (fast) or fall back to walk."""
    dir_path = request.query.get("dir", "")
    query = request.query.get("query", "").lower()
    if not dir_path or not query or len(query) < 2:
        return _json({"files": []})

    idx: FileIndex = request.app["file_index"]

    if idx.status == "ready" and idx.root == dir_path:
        results = idx.search(query)
        return _json({"files": results, "indexed": True, "total": idx.file_count})

    if idx.status == "building":
        return _json({"files": [], "indexing": True})

    if idx.status != "ready" or idx.root != dir_path:
        idx.build_async(dir_path)
        return _json({"files": [], "indexing": True})

    return _json({"files": []})


async def handle_index_status(request: web.Request) -> web.Response:
    """Return the current file index status."""
    idx: FileIndex = request.app["file_index"]
    return _json({
        "status": idx.status,
        "root": idx.root,
        "fileCount": idx.file_count,
        "buildTime": round(idx.build_time, 2),
    })


async def handle_index_rebuild(request: web.Request) -> web.Response:
    """Trigger a rebuild of the file index."""
    idx: FileIndex = request.app["file_index"]
    dir_path = request.query.get("dir", "") or idx.root
    if not dir_path:
        return _json({"error": "no directory specified"}, 400)
    idx.invalidate()
    idx.build_async(dir_path)
    return _json({"status": "building"})

async def handle_processes(request: web.Request) -> web.Response:
    filter_text = request.query.get("filter", "").lower()
    processes = await asyncio.to_thread(_list_processes)
    if filter_text:
        processes = [p for p in processes if filter_text in p["name"].lower() or filter_text in str(p["pid"])]
    return _json({"processes": processes})


async def handle_attach(request: web.Request) -> web.Response:
    body = await request.json()
    pid = body.get("pid")
    if pid is None:
        return _json({"error": "missing pid"}, 400)
    mgr = _get_mgr(request)
    state = _get_state(request)
    try:
        if mgr.session and mgr.session.is_alive:
            state.add_mcp_log(f"[WebUI] detaching current session before attach", "INFO")
            mgr.detach()
        state.add_mcp_log(f"[WebUI] attach_to_process(pid={pid})", "INFO")
        symbol_paths = body.get("symbol_paths")
        cdb_path = body.get("cdb_path")
        output = await asyncio.to_thread(mgr.attach, pid, cdb_path, symbol_paths)
        return _json({"ok": True, "output": output or "(attached)"})
    except Exception as e:
        return _json({"error": str(e)}, 500)


async def handle_detach(request: web.Request) -> web.Response:
    mgr = _get_mgr(request)
    state = _get_state(request)
    if not mgr.session or not mgr.session.is_alive:
        return _json({"error": "no active session"}, 400)
    state.add_mcp_log("[WebUI] detach_cdb()", "INFO")
    try:
        result = await asyncio.to_thread(mgr.detach)
        state.add_mcp_log(f"[WebUI] detach ok: {result}", "INFO")
    except Exception as e:
        state.add_mcp_log(f"[WebUI] detach failed: {e}", "ERROR")
        return _json({"error": str(e)}, 500)
    return _json({"ok": True, "output": str(result or "detached")})


# -- Config helpers --

_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "config.json"


def _read_config() -> dict:
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_config(updates: dict) -> None:
    cfg = _read_config()
    cfg.update(updates)
    _CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# -- Launch / Stop Handlers --

async def handle_launch_config(request: web.Request) -> web.Response:
    cfg = _read_config()
    return _json({
        "launch_exe": cfg.get("launch_exe", ""),
        "launch_args": cfg.get("launch_args", ""),
    })


async def handle_launch(request: web.Request) -> web.Response:
    body = await request.json()
    exe_path = body.get("exe_path", "").strip()
    args = body.get("args", "").strip()
    if not exe_path:
        return _json({"error": "missing exe_path"}, 400)
    mgr = _get_mgr(request)
    state = _get_state(request)
    try:
        if mgr.session and mgr.session.is_alive:
            state.add_mcp_log("[WebUI] stopping current session before launch", "INFO")
            mgr.stop()
        cdb_args = exe_path if not args else f"{exe_path} {args}"
        state.add_mcp_log(f"[WebUI] launch: {cdb_args}", "INFO")
        output = await asyncio.to_thread(mgr.start, args=cdb_args)
        # Save to config
        _write_config({"launch_exe": exe_path, "launch_args": args})
        return _json({"ok": True, "output": output or "(launched)"})
    except Exception as e:
        state.add_mcp_log(f"[WebUI] launch failed: {e}", "ERROR")
        return _json({"error": str(e)}, 500)


async def handle_stop(request: web.Request) -> web.Response:
    mgr = _get_mgr(request)
    state = _get_state(request)
    if not mgr.session or not mgr.session.is_alive:
        return _json({"error": "no active session"}, 400)
    state.add_mcp_log("[WebUI] stop (kill process)", "INFO")
    try:
        result = await asyncio.to_thread(mgr.stop)
        state.add_mcp_log(f"[WebUI] stop ok: {result}", "INFO")
        return _json({"ok": True, "output": str(result or "stopped")})
    except Exception as e:
        state.add_mcp_log(f"[WebUI] stop failed: {e}", "ERROR")
        return _json({"error": str(e)}, 500)


# -- AI Chat Handlers --

def _get_ai_chat(request: web.Request) -> AiChatManager:
    return request.app["ai_chat"]


async def handle_ai_send(request: web.Request) -> web.Response:
    body = await request.json()
    text = body.get("text", "").strip()
    if not text:
        return _json({"error": "missing text"}, 400)
    state = _get_state(request)
    state.add_mcp_log(f"[WebUI] ai_send: {text[:100]}", "INFO")
    ai = _get_ai_chat(request)
    try:
        msg_id = ai.send_message(text)
        state.add_mcp_log(f"[WebUI] ai_send ok, msg_id={msg_id}", "INFO")
        return _json({"ok": True, "id": msg_id})
    except RuntimeError as e:
        state.add_mcp_log(f"[WebUI] ai_send error: {e}", "ERROR")
        return _json({"error": str(e)}, 409)
    except Exception as e:
        state.add_mcp_log(f"[WebUI] ai_send error: {e}", "ERROR")
        return _json({"error": str(e)}, 500)


async def handle_ai_get_config(request: web.Request) -> web.Response:
    ai = _get_ai_chat(request)
    return _json(ai.config)


async def handle_ai_set_config(request: web.Request) -> web.Response:
    body = await request.json()
    ai = _get_ai_chat(request)
    ai.set_config(body)
    return _json({"ok": True, "config": ai.config})


async def handle_ai_set_model(request: web.Request) -> web.Response:
    body = await request.json()
    model = body.get("model", "")
    ai = _get_ai_chat(request)
    # set_config handles persist + restart/deferred-restart logic
    ai.set_config({"selected_model": model})
    return _json({"ok": True})


async def handle_ai_reset(request: web.Request) -> web.Response:
    ai = _get_ai_chat(request)
    ai.reset()
    return _json({"ok": True})


async def handle_ai_history(request: web.Request) -> web.Response:
    ai = _get_ai_chat(request)
    return _json({"history": ai.history})


async def handle_ai_cancel(request: web.Request) -> web.Response:
    ai = _get_ai_chat(request)
    ai.cancel()
    return _json({"ok": True})


async def handle_ai_permission(request: web.Request) -> web.Response:
    body = await request.json()
    request_id = body.get("request_id")
    if not request_id:
        return _json({"error": "missing request_id"}, 400)
    allow = body.get("allow", False)
    updated_input = body.get("updated_input")
    deny_message = body.get("deny_message")
    ai = _get_ai_chat(request)
    ai.respond_permission(request_id, allow, updated_input, deny_message)
    return _json({"ok": True})


async def handle_ai_get_local_settings(request: web.Request) -> web.Response:
    ai = _get_ai_chat(request)
    return _json({
        "path": ai.local_settings_path,
        "settings": ai._load_local_settings(),
    })


async def handle_ai_set_local_settings(request: web.Request) -> web.Response:
    body = await request.json()
    ai = _get_ai_chat(request)
    settings = body.get("settings")
    if settings is None:
        return _json({"error": "missing 'settings' field"}, 400)
    if not isinstance(settings, dict):
        return _json({"error": "'settings' must be a JSON object"}, 400)
    ok = ai._write_local_settings(settings)
    if not ok:
        return _json({"error": "failed to write local settings (no workspace?)"}, 500)
    return _json({"ok": True, "path": ai.local_settings_path})


def start_web_server(manager: CdbPtyManager, state: StateManager, port: int = 8765) -> None:
    """Blocking call that runs the aiohttp server (call from a daemon thread)."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    state._event_loop = loop
    app = create_app(manager, state)
    runner = web.AppRunner(app)
    loop.run_until_complete(runner.setup())

    max_attempts = 10
    for attempt in range(max_attempts):
        try:
            site = web.TCPSite(runner, "0.0.0.0", port + attempt)
            loop.run_until_complete(site.start())
            actual_port = port + attempt
            state.web_port = actual_port
            log.warning(f"CDB Web UI started on http://localhost:{actual_port}")
            state.add_mcp_log(f"Web UI started on http://localhost:{actual_port}", "INFO")
            loop.run_forever()
            return
        except OSError as e:
            if attempt < max_attempts - 1:
                log.warning(f"Port {port + attempt} in use, trying {port + attempt + 1}...")
            else:
                log.error(f"Failed to start Web UI: all ports {port}-{port + max_attempts - 1} in use")
                state.add_mcp_log(f"Web UI failed to start: {e}", "ERROR")
