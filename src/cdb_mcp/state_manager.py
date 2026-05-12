from __future__ import annotations

import re
import time
import logging
from collections import deque
from threading import Lock
from typing import Optional, List, Dict, Any, Callable

log = logging.getLogger(__name__)

MAX_OUTPUT_LINES_MEMORY = 500_000


class OutputStore:
    """Thread-safe store for CDB output lines with server-side filtering."""

    def __init__(self) -> None:
        self._lines: list[str] = []
        self._lock = Lock()

    @property
    def total_lines(self) -> int:
        with self._lock:
            return len(self._lines)

    def append(self, text: str) -> int:
        new_lines = text.splitlines()
        if not new_lines:
            return 0
        with self._lock:
            self._lines.extend(new_lines)
            if len(self._lines) > MAX_OUTPUT_LINES_MEMORY * 2:
                self._lines = self._lines[-MAX_OUTPUT_LINES_MEMORY:]
        return len(new_lines)

    def get_range(self, offset: int, limit: int, filter_text: str = "") -> Dict[str, Any]:
        with self._lock:
            if filter_text:
                pat = re.compile(re.escape(filter_text), re.IGNORECASE)
                filtered = [
                    (i, line) for i, line in enumerate(self._lines) if pat.search(line)
                ]
                total = len(filtered)
                subset = filtered[offset: offset + limit]
                return {
                    "lines": [{"index": i, "text": t} for i, t in subset],
                    "total": total,
                    "filtered": True,
                }
            else:
                total = len(self._lines)
                subset = self._lines[offset: offset + limit]
                return {
                    "lines": [{"index": offset + i, "text": t} for i, t in enumerate(subset)],
                    "total": total,
                    "filtered": False,
                }

    def clear(self) -> None:
        with self._lock:
            self._lines.clear()


class WatchEntry:
    def __init__(self, id: int, expr: str, value: str = ""):
        self.id = id
        self.expr = expr
        self.value = value

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.id, "expr": self.expr, "value": self.value}


_PROMPT_RE = re.compile(r"\d+:\d+>\s*$|kd>\s*$", re.MULTILINE)
_RUNNING_CMDS = re.compile(r"^\s*g\s*$|^\s*gc\s*$|^\s*gh\s*$|^\s*gn\s*$|^\s*gu\s*$", re.IGNORECASE)


class StateManager:
    """Central state tracker aggregating CDB output, watches, and MCP logs."""

    def __init__(self) -> None:
        self.output = OutputStore()
        self._mcp_log: list[Dict[str, Any]] = []
        self._mcp_log_lock = Lock()
        self._watches: Dict[int, WatchEntry] = {}
        self._watch_next_id = 1
        self._watch_lock = Lock()
        self._ws_clients: list[Any] = []
        self._ws_lock = Lock()
        self._on_output_callbacks: list[Callable] = []
        self._is_running = False
        self._run_lock = Lock()
        self._web_port: Optional[int] = None
        self._mcp_url: Optional[str] = None
        self._event_loop: Any = None  # asyncio event loop for cross-thread _notify

    # -- WebSocket client management --

    @property
    def web_port(self) -> Optional[int]:
        return self._web_port

    @web_port.setter
    def web_port(self, port: int) -> None:
        self._web_port = port

    @property
    def web_url(self) -> Optional[str]:
        if self._web_port:
            return f"http://localhost:{self._web_port}"
        return None

    @property
    def mcp_url(self) -> Optional[str]:
        return self._mcp_url

    @mcp_url.setter
    def mcp_url(self, url: str) -> None:
        self._mcp_url = url

    def register_ws(self, ws: Any) -> None:
        with self._ws_lock:
            self._ws_clients.append(ws)

    def unregister_ws(self, ws: Any) -> None:
        with self._ws_lock:
            try:
                self._ws_clients.remove(ws)
            except ValueError:
                pass

    def get_ws_clients(self) -> list:
        with self._ws_lock:
            return list(self._ws_clients)

    # -- Output --

    @property
    def is_running(self) -> bool:
        with self._run_lock:
            return self._is_running

    def set_running(self, running: bool) -> None:
        with self._run_lock:
            changed = self._is_running != running
            self._is_running = running
        if changed:
            log.info("Debugger state changed: running=%s", running)
            self._notify("state_changed", {"running": running})

    def notify_session_changed(self) -> None:
        """Force broadcast a state_changed event (e.g. after attach/detach)."""
        with self._run_lock:
            running = self._is_running
        self._notify("state_changed", {"running": running})

    def on_cdb_output(self, text: str) -> None:
        count = self.output.append(text)
        if _PROMPT_RE.search(text):
            log.debug("CDB prompt detected in output (last 80 chars): %r", text[-80:])
            self.set_running(False)
        if count > 0:
            self._notify("output_append", {
                "count": count,
                "total": self.output.total_lines,
                "text": text,
            })

    # -- MCP Log --

    def add_mcp_log(self, message: str, level: str = "INFO") -> None:
        entry = {
            "timestamp": time.time(),
            "level": level,
            "message": message,
        }
        with self._mcp_log_lock:
            self._mcp_log.append(entry)
            if len(self._mcp_log) > 10000:
                self._mcp_log = self._mcp_log[-5000:]
        self._notify("mcplog_append", entry)

    def get_mcp_logs(self, offset: int = 0, limit: int = 500) -> Dict[str, Any]:
        with self._mcp_log_lock:
            total = len(self._mcp_log)
            subset = self._mcp_log[offset: offset + limit]
            return {"logs": subset, "total": total}

    # -- Watches --

    def add_watch(self, expr: str) -> WatchEntry:
        with self._watch_lock:
            w = WatchEntry(self._watch_next_id, expr)
            self._watches[w.id] = w
            self._watch_next_id += 1
            return w

    def update_watch(self, watch_id: int, expr: str) -> Optional[WatchEntry]:
        with self._watch_lock:
            w = self._watches.get(watch_id)
            if w:
                w.expr = expr
                w.value = ""
            return w

    def remove_watch(self, watch_id: int) -> bool:
        with self._watch_lock:
            return self._watches.pop(watch_id, None) is not None

    def get_watches(self) -> List[Dict[str, Any]]:
        with self._watch_lock:
            return [w.to_dict() for w in self._watches.values()]

    def set_watch_values(self, values: Dict[int, str]) -> None:
        with self._watch_lock:
            for wid, val in values.items():
                w = self._watches.get(wid)
                if w:
                    w.value = val

    # -- Notification helper --

    def _notify(self, event: str, data: Any) -> None:
        import asyncio
        import json
        msg = json.dumps({"event": event, "data": data})
        loop = self._event_loop
        if loop is None:
            return
        clients = self.get_ws_clients()
        for ws in clients:
            try:
                asyncio.run_coroutine_threadsafe(ws.send_str(msg), loop)
            except Exception:
                pass


class McpLogHandler(logging.Handler):
    """Logging handler that forwards records to StateManager."""

    def __init__(self, state: StateManager):
        super().__init__()
        self._state = state

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self._state.add_mcp_log(msg, level=record.levelname)
        except Exception:
            pass
