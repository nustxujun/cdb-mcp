"""AI Chat Manager – spawns Claude CLI and communicates via stdin/stdout JSON line protocol."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

log = logging.getLogger(__name__)

# Path to config.json relative to this file:
#   src/cdb_mcp/ai_chat_manager.py  →  ../../config.json
_CONFIG_FILE = Path(__file__).resolve().parent.parent.parent / "config.json"


def _load_file_config() -> dict:
    """Load config.json and return a dict (empty dict on any failure)."""
    try:
        with open(_CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception as e:
        log.debug("Could not load %s: %s", _CONFIG_FILE, e)
    return {}


def _write_file_config(cfg: dict) -> None:
    """Write config dict to config.json."""
    try:
        with open(_CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
            f.write("\n")
    except Exception as e:
        log.warning("Failed to write config: %s", e)


class AiChatManager:
    """Manages a long-lived Claude CLI subprocess with streaming JSON protocol.

    The CLI process is kept alive across messages.  Each user message is sent
    via stdin as a JSON line; responses stream back on stdout.  The process is
    only killed on explicit cancel/reset or when it exits on its own.

    Events are dispatched via a single ``on_event(event: dict)`` callback.
    Every event dict contains at least a ``"type"`` key.  Event types:

        chunk              – text chunk from assistant
        done               – turn complete with result text & metadata
        error              – error occurred
        permission_request – tool needs user approval
        permission_cancel  – permission request cancelled by CLI
        tool_use           – assistant invoked a tool
        tool_result        – tool execution result from CLI
        status             – system/status message (init, api_retry, model…)
        thinking           – model is thinking
    """

    def __init__(
        self,
        on_event: Callable[[dict], None] = lambda evt: None,
        on_cli_log: Callable[[str, str], None] = lambda msg, level: None,
        mcp_url: Optional[str] = None,
    ):
        self._on_event = on_event
        self.on_cli_log = on_cli_log
        self._mcp_url = mcp_url

        self._workspace: str = ""

        self._session_id: Optional[str] = None
        self._proc: Optional[subprocess.Popen] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._current_msg_id: Optional[str] = None
        self._busy = False
        self._lock = threading.Lock()

        self._pending_permissions: Dict[str, dict] = {}
        self._pending_restart = False  # restart CLI after current turn finishes
        self._current_model: str = ""  # cached model name for current turn
        self._history: List[dict] = []

    # -- Event emission -------------------------------------------------------

    def _emit(self, event_type: str, **kwargs: Any) -> None:
        """Emit an event dict to the on_event callback."""
        evt = {"type": event_type, **kwargs}
        try:
            self._on_event(evt)
        except Exception as e:
            self._log(f"[AI] on_event error ({event_type}): {e}", "ERROR")

    # -- Public API -----------------------------------------------------------

    def _get_current_provider(self) -> dict:
        """Return the currently selected AI provider config dict."""
        file_cfg = _load_file_config()
        providers = file_cfg.get("ai_providers", [])
        idx = file_cfg.get("ai_selected_provider", 0)
        if not providers:
            return {
                "name": "default",
                "cli_command": "claude",
                "cli_args": "--output-format stream-json --input-format stream-json --verbose",
                "models": [],
                "default_model": "",
                "permission_mode": "default",
                "extra_args": "",
                "local_settings_path": ".claude/settings.local.json",
                "mcp_settings_path": ".mcp.json",
                "model_apply": {"method": "file", "key": "model"},
            }
        idx = max(0, min(idx, len(providers) - 1))
        return providers[idx]

    @property
    def _conversation_mode(self) -> str:
        """Return the conversation mode for the current provider: 'session' or 'print'."""
        return self._get_current_provider().get("conversation_mode", "session")

    @property
    def local_settings_path(self) -> Optional[str]:
        """Return the absolute path to workspace-local settings file for the current provider, or None."""
        if not self._workspace:
            return None
        provider = self._get_current_provider()
        rel = provider.get("local_settings_path", "")
        if not rel:
            return None
        p = Path(self._workspace) / rel
        return str(p)

    @property
    def mcp_settings_path(self) -> Optional[str]:
        """Return the absolute path to the MCP config file for the current provider, or None."""
        if not self._workspace:
            return None
        provider = self._get_current_provider()
        rel = provider.get("mcp_settings_path", "")
        if not rel:
            return None
        p = Path(self._workspace) / rel
        return str(p)

    def _load_mcp_settings(self) -> dict:
        """Load the MCP settings file for the current provider."""
        path = self.mcp_settings_path
        if not path:
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_mcp_settings(self, settings: dict) -> bool:
        """Write settings to the MCP config file. Returns True on success."""
        path = self.mcp_settings_path
        if not path:
            self._log("[AI] Cannot write MCP settings: no mcp_settings_path", "WARNING")
            return False
        try:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2, ensure_ascii=False)
                f.write("\n")
            self._log(f"[AI] Wrote MCP settings to {path}")
            return True
        except Exception as e:
            self._log(f"[AI] Failed to write MCP settings: {e}", "ERROR")
            return False

    def _load_local_settings(self) -> dict:
        """Load .claude/settings.local.json from the current workspace."""
        path = self.local_settings_path
        if not path:
            return {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_local_settings(self, settings: dict) -> bool:
        """Write settings to .claude/settings.local.json. Returns True on success."""
        path = self.local_settings_path
        if not path:
            self._log("[AI] Cannot write local settings: no workspace set", "WARNING")
            return False
        try:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2, ensure_ascii=False)
                f.write("\n")
            self._log(f"[AI] Wrote local settings to {path}")
            return True
        except Exception as e:
            self._log(f"[AI] Failed to write local settings: {e}", "ERROR")
            return False

    def _apply_model_to_local_settings(self, model: str) -> bool:
        """Apply model to local settings file according to provider's model_apply config.

        Supports ``model_apply.method``:
          - ``"file"``  — write to ``local_settings_path`` using ``model_apply.key``
                          as the top-level JSON key (default ``"model"``).
          - ``"cli_arg"`` — no file write; model is passed via CLI flag in
                            ``_build_command``.
          - absent / empty — do nothing.
        """
        provider = self._get_current_provider()
        model_apply = provider.get("model_apply", {})
        method = model_apply.get("method", "")

        if method == "file":
            key = model_apply.get("key", "model")
            settings = self._load_local_settings()
            if settings.get(key) == model:
                return True  # already correct
            settings[key] = model
            ok = self._write_local_settings(settings)
            if ok:
                self._log(f"[AI] Set {key}={model} in {self.local_settings_path}")
            return ok

        if method == "cli_arg":
            # Nothing to write — _build_command will append the flag
            self._log(f"[AI] Model {model} will be passed via CLI argument")
            return True

        # No model_apply configured — skip silently
        return True

    @property
    def config(self) -> dict:
        file_cfg = _load_file_config()
        providers = file_cfg.get("ai_providers", [])
        selected_idx = file_cfg.get("ai_selected_provider", 0)
        selected_model = file_cfg.get("ai_selected_model", "")
        return {
            "providers": providers,
            "selected_provider": selected_idx,
            "selected_model": selected_model,
            "workspace": self._workspace,
            "session_id": self._session_id,
            "busy": self._busy,
            "local_settings_path": self.local_settings_path,
            "local_settings": self._load_local_settings(),
            "mcp_settings_path": self.mcp_settings_path,
        }

    def set_config(self, cfg: dict) -> None:
        """Write config values to config.json so they persist and are read live."""
        file_cfg = _load_file_config()
        changed = False
        need_reset = False  # Only reset on provider or permission_mode change
        need_restart = False  # Restart CLI (preserving session) on model change

        if "selected_provider" in cfg:
            old = file_cfg.get("ai_selected_provider", 0)
            new = cfg["selected_provider"]
            file_cfg["ai_selected_provider"] = new
            changed = True
            if old != new:
                need_reset = True  # Different CLI, must restart

        if "selected_model" in cfg:
            old_model = file_cfg.get("ai_selected_model", "")
            new_model = cfg["selected_model"]
            if old_model != new_model:
                file_cfg["ai_selected_model"] = new_model
                changed = True
                # Write model to local_settings.json so CLI picks it up on (re)start
                self._apply_model_to_local_settings(new_model)
                need_restart = True

        if "permission_mode" in cfg:
            providers = file_cfg.get("ai_providers", [])
            idx = file_cfg.get("ai_selected_provider", 0)
            if 0 <= idx < len(providers):
                old_pm = providers[idx].get("permission_mode", "default")
                if old_pm != cfg["permission_mode"]:
                    providers[idx]["permission_mode"] = cfg["permission_mode"]
                    changed = True
                    need_reset = True  # permission mode is a startup argument

        if "extra_args" in cfg:
            providers = file_cfg.get("ai_providers", [])
            idx = file_cfg.get("ai_selected_provider", 0)
            if 0 <= idx < len(providers):
                providers[idx]["extra_args"] = cfg["extra_args"]
                changed = True

        if changed:
            _write_file_config(file_cfg)

        if "workspace" in cfg:
            self._workspace = cfg["workspace"]

        if need_reset and self._is_proc_alive():
            self._log("[AI] Provider/permission changed, resetting session")
            self.reset()
        elif need_restart and self._is_proc_alive():
            self._restart_cli_for_model()

    def _restart_cli_for_model(self) -> None:
        """Restart CLI to apply new model.  If busy, defer until current turn ends."""
        with self._lock:
            busy = self._busy
        if busy:
            self._log("[AI] Model changed while busy — will restart after current turn")
            self._pending_restart = True
            self._emit("status", id=self._current_msg_id or "",
                        subtype="model_pending",
                        message="Model will switch after current response completes")
        else:
            self._do_restart_cli()

    def _do_restart_cli(self) -> None:
        """Kill the current CLI process and respawn with --resume to restore session."""
        self._pending_restart = False

        # Print mode: no persistent process to restart; next send_message will use new model
        if self._conversation_mode == "print":
            self._log("[AI] Print mode: model change will take effect on next message")
            self._emit("status", id="",
                        subtype="model_switched",
                        message="Model switched, will take effect on next message")
            return

        self._log("[AI] Restarting CLI to apply new model (preserving session)")
        with self._lock:
            proc = self._proc
        if proc:
            try:
                proc.kill()
                self._log(f"[AI] killed CLI process pid={proc.pid} for restart")
            except Exception:
                pass
        with self._lock:
            self._proc = None
            self._busy = False
            self._pending_permissions.clear()
        # Respawn — _build_command() uses --resume with current session_id
        if self._session_id:
            self._spawn_cli()
            self._log(f"[AI] CLI restarted with session {self._session_id}")
            self._emit("status", id="",
                        subtype="model_switched",
                        message="Model switched, session resumed")
        else:
            self._log("[AI] No session_id, CLI will start fresh on next message")

    def set_workspace(self, path: str) -> None:
        self._workspace = path

    @property
    def history(self) -> List[dict]:
        return list(self._history)

    def send_message(self, text: str) -> str:
        """Send a user message.  Returns the message id.

        If the CLI process is already running, reuses it (multi-turn).
        Otherwise spawns a new one.
        """
        if not self._workspace:
            raise RuntimeError("Workspace not set. Attach to a process first so the project root can be detected.")

        msg_id = uuid.uuid4().hex[:12]
        self._current_msg_id = msg_id
        self._history.append({"role": "user", "id": msg_id, "text": text, "ts": time.time()})
        self._log(f"[AI] send_message id={msg_id} text={text[:100]}")

        with self._lock:
            if self._busy:
                raise RuntimeError("AI chat is busy processing a message")
            self._busy = True

        # Cache current model from settings for this turn
        file_cfg = _load_file_config()
        provider = self._get_current_provider()
        self._current_model = file_cfg.get("ai_selected_model", "") or provider.get("default_model", "")

        if self._conversation_mode == "print":
            self._send_print_message(text)
            return msg_id

        # Session mode: ensure CLI process is running, send via stdin
        if not self._is_proc_alive():
            self._spawn_cli()

        # Send message via stdin
        if not self._send_stdin_message(msg_id, text):
            return msg_id

        return msg_id

    def _send_print_message(self, text: str) -> None:
        """Print mode: kill any leftover process, then spawn a new CLI with prompt as positional arg."""
        # Kill leftover process from previous turn (safety measure)
        with self._lock:
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
                self._log(f"[AI] killed leftover print-mode process pid={proc.pid}")
            except Exception:
                pass
            with self._lock:
                self._proc = None

        self._spawn_cli(prompt_text=text)

    def respond_permission(
        self,
        request_id: str,
        allow: bool,
        updated_input: Optional[dict] = None,
        deny_message: Optional[str] = None,
    ) -> None:
        """Write a control_response to the CLI process stdin."""
        self._log(f"[AI] respond_permission: request_id={request_id} allow={allow}")
        with self._lock:
            proc = self._proc
        if proc is None or proc.stdin is None:
            self._log("[AI] respond_permission: no active process", "WARNING")
            return

        if allow:
            response = {"behavior": "allow"}
            if updated_input:
                response["updatedInput"] = updated_input
        else:
            response = {"behavior": "deny", "message": deny_message or "User denied"}

        msg = {
            "type": "control_response",
            "response": {
                "request_id": request_id,
                "subtype": "success",
                "response": response,
            },
        }
        try:
            line = (json.dumps(msg) + "\n").encode("utf-8")
            proc.stdin.write(line)
            proc.stdin.flush()
            self._log(f"[AI] Wrote control_response for {request_id}: allow={allow}")
        except Exception as e:
            self._log(f"[AI] Failed to write control_response: {e}", "ERROR")

        self._pending_permissions.pop(request_id, None)

    def cancel(self) -> None:
        """Cancel the current turn by killing the CLI process.

        The process will be automatically respawned on the next send_message().
        """
        self._log("[AI] cancel requested")
        with self._lock:
            proc = self._proc
            msg_id = self._current_msg_id
        if proc:
            try:
                proc.kill()
                self._log(f"[AI] killed CLI process pid={proc.pid}")
            except Exception:
                pass
        with self._lock:
            self._proc = None
            self._busy = False
            self._pending_permissions.clear()
        if msg_id:
            self._emit("error", id=msg_id, error="Cancelled by user")

    def reset(self) -> None:
        """Kill process, clear history and session."""
        self._log("[AI] reset: clearing session and history")
        self.cancel()
        self._session_id = None
        self._history.clear()

    def _log(self, msg: str, level: str = "INFO") -> None:
        """Log to both Python logger and MCP Log panel."""
        try:
            if level == "ERROR":
                log.error(msg)
            elif level == "WARNING":
                log.warning(msg)
            else:
                log.info(msg)
        except Exception:
            pass
        try:
            self.on_cli_log(msg, level)
        except Exception:
            pass

    # -- Internal -------------------------------------------------------------

    def _is_proc_alive(self) -> bool:
        with self._lock:
            proc = self._proc
        return proc is not None and proc.poll() is None

    def _resolve_cli_path(self, cli_command: str) -> list[str]:
        """Resolve a CLI command to an argv list that can be executed directly.

        On Windows, npm installs commands as .cmd batch wrappers which cannot be
        reliably piped via subprocess (stdout buffering through cmd.exe).  This
        method detects .cmd/.bat wrappers and extracts the underlying
        ``node <entry.js>`` invocation so we can call node directly with clean
        piped I/O.
        """
        import shutil

        exe = cli_command
        if not os.path.isfile(exe):
            resolved = shutil.which(exe)
            if resolved:
                exe = resolved

        if os.name == 'nt' and exe.lower().endswith(('.cmd', '.bat')):
            unwrapped = self._unwrap_cmd_shim(exe)
            if unwrapped:
                return unwrapped
            self._log(f"[AI] WARNING: could not unwrap {exe}, trying direct execution", "WARNING")

        return [exe]

    def _unwrap_cmd_shim(self, cmd_path: str) -> list[str] | None:
        """Parse an npm .cmd shim and extract [node_path, entry.js]."""
        import re
        import shutil
        try:
            content = open(cmd_path, 'r', encoding='utf-8', errors='replace').read()
            m = re.search(
                r'["\']?(%_prog%|node(?:\.exe)?)["\']?\s+["\']([^"\']+\.js)["\']',
                content, re.IGNORECASE,
            )
            if m:
                js_path = m.group(2)
                dp0 = os.path.dirname(cmd_path) + os.sep
                js_path = js_path.replace('%dp0%', dp0).replace('/', os.sep)
                js_path = os.path.normpath(js_path)
                if os.path.isfile(js_path):
                    node = shutil.which('node') or 'node'
                    self._log(f"[AI] Unwrapped .cmd shim: {node} {js_path}")
                    return [node, js_path]
        except Exception as e:
            self._log(f"[AI] Failed to parse .cmd shim: {e}", "WARNING")
        return None

    def _build_command(self, prompt_text: Optional[str] = None) -> list[str]:
        import shlex

        provider = self._get_current_provider()
        cli_command = provider.get("cli_command", "claude")
        cli_args = self._resolve_cli_path(cli_command)
        permission_mode = provider.get("permission_mode", "default")

        # cli_args from config (e.g. "--output-format stream-json --verbose")
        base_args = provider.get("cli_args", "")
        cmd = cli_args + (shlex.split(base_args) if base_args else [])

        if permission_mode and permission_mode != "default":
            cmd.extend(["--permission-mode", permission_mode])

        if self._session_id:
            cmd.extend(["--resume", self._session_id])

        # Apply model via CLI argument if configured
        model_apply = provider.get("model_apply", {})
        if model_apply.get("method") == "cli_arg":
            file_cfg = _load_file_config()
            model = file_cfg.get("ai_selected_model", "") or provider.get("default_model", "")
            if model:
                flag = model_apply.get("flag", "--model")
                cmd.extend([flag, model])

        extra_args = provider.get("extra_args", "")
        if extra_args:
            cmd.extend(shlex.split(extra_args))

        # Print mode: append prompt as positional argument (after all flags)
        if prompt_text is not None:
            cmd.append(prompt_text)

        return cmd

    def _ensure_cdb_mcp_configured(self) -> None:
        """Ensure cdb-mcp is correctly registered in the provider's MCP config file.

        Reads the file pointed to by the provider's ``mcp_settings_path``,
        checks for a ``mcpServers.cdb`` entry.  If missing or misconfigured,
        writes the correct entry so the spawned CLI can call CDB tools.

        The entry format is determined by the provider's ``mcp_server_entry``
        template in config.json.  The ``{port}`` placeholder is replaced with
        the actual MCP port.  Defaults to ``{"url": "http://localhost:{port}/mcp"}``.
        """
        if not self.mcp_settings_path:
            self._log("[AI] No mcp_settings_path configured, skipping cdb-mcp auto-config", "WARNING")
            return

        if not self._mcp_url:
            self._log("[AI] No MCP URL available, skipping cdb-mcp auto-config", "WARNING")
            return

        # Determine the MCP port from the running server URL
        file_cfg = _load_file_config()
        port = str(file_cfg.get("mcp_port", 3000))

        # Build expected config from provider's mcp_server_entry template
        provider = self._get_current_provider()
        entry_template = provider.get("mcp_server_entry", {"url": "http://localhost:{port}/mcp"})
        # Deep-replace {port} placeholder in all string values
        expected = {}
        for k, v in entry_template.items():
            if isinstance(v, str):
                expected[k] = v.replace("{port}", port)
            else:
                expected[k] = v

        settings = self._load_mcp_settings()
        mcp_servers = settings.get("mcpServers", {})
        existing = mcp_servers.get("cdb")

        if existing == expected:
            self._log("[AI] cdb-mcp already correctly configured in MCP settings")
            return

        # Log what we're fixing
        if existing is None:
            self._log(f"[AI] cdb-mcp not found in MCP settings, adding: {expected}")
        else:
            self._log(f"[AI] cdb-mcp config mismatch, updating: {existing} -> {expected}")

        mcp_servers["cdb"] = expected
        settings["mcpServers"] = mcp_servers

        if self._write_mcp_settings(settings):
            self._log(f"[AI] cdb-mcp configured in {self.mcp_settings_path}: {expected}")
        else:
            self._log("[AI] WARNING: Failed to configure cdb-mcp in MCP settings", "WARNING")

    def _spawn_cli(self, prompt_text: Optional[str] = None) -> None:
        """Spawn a new CLI process and start the stdout reader thread."""
        cmd = self._build_command(prompt_text=prompt_text)
        self._log(f"[AI] Spawning CLI: {subprocess.list2cmdline(cmd)}")
        self._log(f"[AI] cwd={self._workspace or '(none)'}")

        # Ensure cdb-mcp is configured as MCP server before spawn
        self._ensure_cdb_mcp_configured()

        # Ensure model is written to local_settings.json before spawn
        file_cfg = _load_file_config()
        provider = self._get_current_provider()
        model = file_cfg.get("ai_selected_model", "") or provider.get("default_model", "")
        if model:
            self._apply_model_to_local_settings(model)

        cwd = self._workspace or None

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=cwd,
                bufsize=0,  # unbuffered binary I/O for real-time streaming
            )
            self._log(f"[AI] CLI process started, pid={proc.pid}")
        except Exception as e:
            self._log(f"[AI] Failed to spawn CLI: {e}", "ERROR")
            raise

        with self._lock:
            self._proc = proc

        # Start long-lived stdout reader thread
        reader = threading.Thread(target=self._stdout_reader_loop, args=(proc,), daemon=True)
        reader.start()
        self._reader_thread = reader

        # Start stderr reader thread
        stderr_thread = threading.Thread(target=self._read_stderr, args=(proc,), daemon=True)
        stderr_thread.start()

    def _send_stdin_message(self, msg_id: str, text: str) -> bool:
        """Send a user message JSON line to the CLI stdin. Returns True on success."""
        with self._lock:
            proc = self._proc
        if proc is None or proc.stdin is None:
            self._log("[AI] No active process to send message", "ERROR")
            self._emit("error", id=msg_id, error="CLI process not running")
            with self._lock:
                self._busy = False
            return False

        user_msg = {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": text}],
            },
        }
        if self._session_id:
            user_msg["session_id"] = self._session_id
        try:
            raw = (json.dumps(user_msg) + "\n").encode("utf-8")
            proc.stdin.write(raw)
            proc.stdin.flush()
            self._log(f"[AI] Sent user message via stdin ({len(raw)} bytes)")
            return True
        except Exception as e:
            self._log(f"[AI] Failed to write stdin: {e}", "ERROR")
            self._emit("error", id=msg_id, error=f"Failed to send message: {e}")
            with self._lock:
                self._busy = False
            return False

    def _stdout_reader_loop(self, proc: subprocess.Popen) -> None:
        """Long-lived stdout reader.  Runs for the lifetime of the CLI process.

        Dispatches events via _emit().  When a ``result`` message arrives,
        sets ``_busy = False`` so the next ``send_message`` can proceed.
        When the process exits, cleans up state.
        """
        accumulated_text = ""
        line_count = 0
        self._log(f"[AI] Starting stdout reader loop (pid={proc.pid})")

        try:
            for raw_bytes in iter(proc.stdout.readline, b""):
                raw_line = raw_bytes.decode("utf-8", errors="replace").strip()
                if not raw_line:
                    continue
                line_count += 1

                try:
                    msg = json.loads(raw_line)
                except json.JSONDecodeError:
                    self._log(f"[AI] Non-JSON line: {raw_line[:500]}", "WARNING")
                    continue

                msg_type = msg.get("type", "")
                self._log(f"[AI] CLI stdout: {raw_line[:500]}")

                # Read current msg_id
                with self._lock:
                    msg_id = self._current_msg_id or ""

                try:
                    if msg_type == "control_request":
                        req = msg.get("request", {}) or msg.get("control_request", {})
                        request_id = msg.get("request_id", "") or req.get("request_id", "")
                        self._pending_permissions[request_id] = msg
                        self._log(f"[AI] permission request: tool={req.get('tool_name', '')} request_id={request_id}")
                        self._emit("permission_request",
                            id=msg_id,
                            request_id=request_id,
                            tool_name=req.get("tool_name", ""),
                            input=req.get("input", {}),
                        )

                    elif msg_type == "control_cancel_request":
                        request_id = msg.get("request_id", "")
                        self._pending_permissions.pop(request_id, None)
                        self._log(f"[AI] permission cancel: request_id={request_id}")
                        self._emit("permission_cancel",
                            id=msg_id,
                            request_id=request_id,
                        )

                    elif msg_type == "assistant":
                        # Each assistant message contains either text or tool_use blocks.
                        content = msg.get("message", {}).get("content", [])
                        for block in content:
                            if block.get("type") == "text":
                                text = block.get("text", "")
                                if text:
                                    accumulated_text = text
                                    self._emit("chunk", id=msg_id, text=text, model=self._current_model)
                            elif block.get("type") == "tool_use":
                                self._log(f"[AI] tool_use: {block.get('name', '')}")
                                self._emit("tool_use",
                                    id=msg_id,
                                    tool_name=block.get("name", ""),
                                    input=block.get("input", {}),
                                    tool_use_id=block.get("id", ""),
                                )
                    elif msg_type == "result":
                        self._session_id = msg.get("session_id") or self._session_id
                        result_text = msg.get("result", accumulated_text)
                        # Fallback: if no text arrived via assistant messages
                        if not accumulated_text and result_text:
                            self._log(f"[AI] using result text as fallback (result={len(result_text)})")
                            self._emit("chunk", id=msg_id, text=result_text)
                        # Extract metadata
                        cost = msg.get("total_cost_usd") or msg.get("cost_usd")
                        duration_ms = msg.get("duration_ms")
                        num_turns = msg.get("num_turns")
                        usage = msg.get("usage", {})
                        meta_parts = [f"session_id={self._session_id}", f"text_len={len(result_text)}"]
                        if cost is not None:
                            meta_parts.append(f"cost=${cost:.4f}")
                        if duration_ms is not None:
                            meta_parts.append(f"duration={duration_ms}ms")
                        if num_turns is not None:
                            meta_parts.append(f"turns={num_turns}")
                        if usage:
                            meta_parts.append(f"usage={usage}")
                        self._log(f"[AI] result received, {', '.join(meta_parts)}")
                        self._history.append({
                            "role": "assistant",
                            "id": msg_id,
                            "text": result_text,
                            "ts": time.time(),
                            "session_id": self._session_id,
                        })
                        self._emit("done",
                            id=msg_id,
                            text=result_text,
                            session_id=self._session_id,
                            total_cost_usd=cost,
                            duration_ms=duration_ms,
                            num_turns=num_turns,
                        )
                        # Turn done — ready for next message
                        accumulated_text = ""
                        with self._lock:
                            self._busy = False
                            self._pending_permissions.clear()

                        # Check if a model change requested restart while we were busy
                        if self._pending_restart:
                            self._log("[AI] Pending restart detected after turn, restarting CLI")
                            self._do_restart_cli()
                            if self._conversation_mode != "print":
                                return  # Session mode: exit reader — new process has its own reader
                            # Print mode: no new process spawned, continue to natural exit

                    elif msg_type == "system":
                        subtype = msg.get("subtype", "")
                        if subtype == "init":
                            self._session_id = msg.get("session_id") or self._session_id
                            self._log(f"[AI] system init, session_id={self._session_id}")
                        elif subtype == "api_retry":
                            attempt = msg.get("attempt", "?")
                            self._log(f"[AI] API retry, attempt={attempt}", "WARNING")
                        self._emit("status", id=msg_id, **{k: v for k, v in msg.items() if k != "type"})

                    elif msg_type == "user":
                        # Tool result messages from CLI — forward to frontend
                        content = msg.get("message", {}).get("content", [])
                        # content can be a plain string (e.g. /compact summary) or a list of blocks
                        if isinstance(content, str):
                            # Plain text user message (e.g. compact summary) — just log it
                            self._log(f"[AI] user message (text, {len(content)} chars)")
                            continue
                        results = []
                        for block in content:
                            if block.get("type") == "tool_result":
                                results.append({
                                    "tool_use_id": block.get("tool_use_id", ""),
                                    "content": block.get("content", ""),
                                    "is_error": block.get("is_error", False),
                                })
                        if results:
                            self._emit("tool_result", id=msg_id, results=results)

                    else:
                        self._log(f"[AI] WARNING: unknown message type: {msg_type}, data={json.dumps(msg)[:300]}", "WARNING")

                except Exception as msg_err:
                    self._log(f"[AI] Error processing message: {msg_err}, line={raw_line[:300]}", "ERROR")

        except Exception as e:
            self._log(f"[AI] Error reading CLI stdout: {e}", "ERROR")
            with self._lock:
                mid = self._current_msg_id or ""
            self._emit("error", id=mid, error=str(e))

        # Process exited — read stderr for clues
        ret = proc.poll()
        stderr_tail = ""
        try:
            remaining = proc.stderr.read()
            if remaining:
                stderr_tail = remaining.decode("utf-8", errors="replace").strip()[-500:]
        except Exception:
            pass

        exit_msg = f"CLI process exited (code={ret})"
        if stderr_tail:
            exit_msg += f", stderr: {stderr_tail}"
        self._log(f"[AI] {exit_msg}, total_lines={line_count}")

        with self._lock:
            self._proc = None
            was_busy = self._busy
            mid = self._current_msg_id or ""
            self._busy = False
            self._pending_permissions.clear()

        if self._conversation_mode == "print":
            # Print mode: process exit is normal behavior
            if was_busy and mid:
                if ret is not None and ret != 0:
                    # Process exited with error before result was received
                    self._emit("error", id=mid, error=exit_msg)
                else:
                    # Exit code 0 but no result received — emit done as fallback
                    self._log("[AI] Print mode: process exited before result (exit=0), emitting done")
                    self._emit("done", id=mid, text=accumulated_text, session_id=self._session_id)
            # If not busy (result already received), silent exit — nothing to do
        else:
            # Session mode: process exit while busy is an error
            if was_busy and mid:
                self._emit("error", id=mid, error=exit_msg)
            elif ret is not None and ret != 0:
                # Process crashed while idle — notify via status
                self._log(f"[AI] WARNING: {exit_msg}", "WARNING")

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        """Read stderr in background – forward to MCP Log."""
        try:
            for raw_bytes in iter(proc.stderr.readline, b""):
                line = raw_bytes.decode("utf-8", errors="replace").strip()
                if line:
                    self._log(f"[AI] CLI stderr: {line}", "WARNING")
        except Exception:
            pass
