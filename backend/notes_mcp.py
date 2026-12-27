"""Minimal stdio MCP client for the local Apple Notes MCP server.

The backend is the only MCP client. The language model never talks to MCP
directly. This module speaks newline-delimited JSON-RPC 2.0 over stdio,
supports ``initialize``, ``tools/list``, and ``tools/call``, enforces
timeouts, and restarts a crashed server process on the next call.
"""

from __future__ import annotations

import json
import os
import selectors
import shlex
import subprocess
import sys
import threading
import time
from typing import Any

from backend.config import get_notes_mcp_command, get_notes_mcp_timeout_seconds

PROTOCOL_VERSION = "2024-11-05"


class NotesMCPError(RuntimeError):
    """Raised when the Apple Notes MCP server is unavailable or returns an error."""


class NotesMCPUnavailable(NotesMCPError):
    """Raised when the MCP server process cannot be started."""


class NotesMCPClient:
    """Thread-safe stdio MCP client with timeout and crash recovery."""

    def __init__(
        self,
        command: str | None = None,
        timeout: float | None = None,
        cwd: str | None = None,
    ) -> None:
        self.command = command or get_notes_mcp_command()
        self.timeout = timeout if timeout is not None else get_notes_mcp_timeout_seconds()
        self.cwd = cwd or os.getcwd()
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._selector: selectors.BaseSelector | None = None
        self._buffer = b""
        self._next_id = 0
        self._tools: list[dict[str, Any]] | None = None
        self._initialized = False
        self.restart_count = 0

    # -- process lifecycle -------------------------------------------------
    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        self._tools = None
        self._buffer = b""
        if self._selector is not None:
            try:
                self._selector.close()
            except OSError:
                pass
            self._selector = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except (subprocess.TimeoutExpired, OSError):
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._stop_locked()

    def _start_locked(self) -> None:
        argv = shlex.split(self.command)
        if not argv:
            raise NotesMCPUnavailable("Apple Notes MCP command is empty.")
        self._stop_locked()
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd=self.cwd,
                bufsize=0,
            )
        except OSError as exc:
            raise NotesMCPUnavailable(
                f"Could not start Apple Notes MCP server: {exc}"
            ) from exc

        self._proc = proc
        self._selector = selectors.DefaultSelector()
        assert proc.stdout is not None
        self._selector.register(proc.stdout, selectors.EVENT_READ)

        try:
            result = self._request_locked(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "second-brain-backend", "version": "1.0"},
                },
                timeout=min(self.timeout, 30.0),
            )
            if not isinstance(result, dict) or "serverInfo" not in result:
                raise NotesMCPError("Invalid initialize response from Notes MCP server.")
            self._write_locked(
                {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
            )
            self._initialized = True
        except Exception:
            self._stop_locked()
            raise

    # -- json-rpc transport ------------------------------------------------
    def _write_locked(self, message: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise BrokenPipeError("MCP server stdin is not available.")
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        try:
            self._proc.stdin.write((payload + "\n").encode("utf-8"))
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise BrokenPipeError(f"MCP server stdin closed: {exc}") from exc

    def _read_line_locked(self, deadline: float) -> dict[str, Any]:
        if self._selector is None or self._proc is None or self._proc.stdout is None:
            raise BrokenPipeError("MCP server is not running.")
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Timed out waiting for Apple Notes MCP response.")
            events = self._selector.select(remaining)
            if not events:
                raise TimeoutError("Timed out waiting for Apple Notes MCP response.")
            try:
                chunk = os.read(self._proc.stdout.fileno(), 65536)
            except OSError as exc:
                raise BrokenPipeError(f"Could not read MCP server stdout: {exc}") from exc
            if not chunk:
                raise BrokenPipeError("Apple Notes MCP server closed stdout.")
            self._buffer += chunk

        raw_line, self._buffer = self._buffer.split(b"\n", 1)
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            return self._read_line_locked(deadline)
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError as exc:
            raise NotesMCPError(f"Invalid JSON from Apple Notes MCP server: {exc}") from exc
        if not isinstance(parsed, dict):
            raise NotesMCPError("Invalid message from Apple Notes MCP server.")
        return parsed

    def _request_locked(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        self._next_id += 1
        request_id = self._next_id
        message = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params or {},
        }
        wait_timeout = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + wait_timeout
        self._write_locked(message)
        while True:
            response = self._read_line_locked(deadline)
            if response.get("id") != request_id:
                # Ignore server-initiated notifications or unrelated messages.
                continue
            if "error" in response:
                error = response["error"]
                if isinstance(error, dict):
                    detail = error.get("message") or json.dumps(error)
                else:
                    detail = str(error)
                raise NotesMCPError(f"Apple Notes MCP error: {detail}")
            return response.get("result")

    def _ensure_started_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is not None:
            # Server crashed since the previous call; restart transparently.
            self._stop_locked()
            self.restart_count += 1
        if self._proc is None:
            self._start_locked()

    def _call_locked(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        self._ensure_started_locked()
        try:
            return self._request_locked(method, params, timeout=timeout)
        except TimeoutError as exc:
            self._stop_locked()
            raise NotesMCPError(str(exc)) from exc
        except (BrokenPipeError, OSError) as exc:
            self._stop_locked()
            raise NotesMCPError(f"Apple Notes MCP server connection failed: {exc}") from exc
        except NotesMCPError:
            if self._proc is not None and self._proc.poll() is not None:
                self._stop_locked()
            raise

    # -- public MCP API -----------------------------------------------------
    def list_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._tools is not None:
                return list(self._tools)
            result = self._call_locked("tools/list", {})
            tools = result.get("tools") if isinstance(result, dict) else None
            if not isinstance(tools, list):
                raise NotesMCPError("Invalid tools/list response from Notes MCP server.")
            self._tools = tools
            return list(tools)

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            result = self._call_locked(
                "tools/call",
                {"name": name, "arguments": arguments or {}},
                timeout=timeout,
            )
            if not isinstance(result, dict):
                raise NotesMCPError(f"Invalid tool response for {name}.")

            text_parts: list[str] = []
            for item in result.get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    text_parts.append(str(item.get("text", "")))
            combined = "\n".join(text_parts).strip()
            is_error = bool(result.get("isError"))
            if is_error:
                raise NotesMCPError(combined or f"Apple Notes MCP tool failed: {name}")

            if not combined:
                structured = result.get("structuredContent")
                if isinstance(structured, dict):
                    return structured
                return {}
            try:
                parsed = json.loads(combined)
            except json.JSONDecodeError as exc:
                raise NotesMCPError(
                    f"Apple Notes MCP tool {name} returned non-JSON text."
                ) from exc
            if isinstance(parsed, dict):
                return parsed
            return {"result": parsed}


_shared_lock = threading.Lock()
_shared_client: NotesMCPClient | None = None


def get_notes_client() -> NotesMCPClient:
    """Return a shared client, recreating it if configuration changed."""
    global _shared_client
    command = get_notes_mcp_command()
    timeout = get_notes_mcp_timeout_seconds()
    with _shared_lock:
        if (
            _shared_client is None
            or _shared_client.command != command
            or _shared_client.timeout != timeout
        ):
            if _shared_client is not None:
                _shared_client.close()
            _shared_client = NotesMCPClient(command=command, timeout=timeout)
        return _shared_client


def reset_notes_client() -> None:
    """Close and clear the shared client (used by tests and shutdown)."""
    global _shared_client
    with _shared_lock:
        if _shared_client is not None:
            _shared_client.close()
        _shared_client = None


def close_notes_client() -> None:
    reset_notes_client()


# -- typed wrappers --------------------------------------------------------
def notes_status(client: NotesMCPClient | None = None) -> dict[str, Any]:
    return (client or get_notes_client()).call_tool("status", {})


def notes_export(client: NotesMCPClient | None = None) -> dict[str, Any]:
    return (client or get_notes_client()).call_tool("export_notes", {})


def notes_get(note_id: str, client: NotesMCPClient | None = None) -> dict[str, Any]:
    return (client or get_notes_client()).call_tool("get_note", {"note_id": note_id})


def notes_get_raw(note_id: str, client: NotesMCPClient | None = None) -> dict[str, Any]:
    return (client or get_notes_client()).call_tool("get_note_raw", {"note_id": note_id})


def notes_get_texts(
    note_ids: list[str],
    client: NotesMCPClient | None = None,
) -> dict[str, Any]:
    return (client or get_notes_client()).call_tool(
        "get_notes_text",
        {"note_ids": [str(note_id) for note_id in note_ids]},
    )


def notes_create(
    account: str,
    folder: str,
    title: str,
    content: str,
    *,
    folder_id: str = "",
    client: NotesMCPClient | None = None,
) -> dict[str, Any]:
    return (client or get_notes_client()).call_tool(
        "create_note",
        {
            "account": account,
            "folder": folder,
            "folder_id": folder_id,
            "title": title,
            "content": content,
        },
    )


def notes_update(
    note_id: str,
    title: str,
    content: str,
    client: NotesMCPClient | None = None,
) -> dict[str, Any]:
    return (client or get_notes_client()).call_tool(
        "update_note",
        {"note_id": note_id, "title": title, "content": content},
    )


def notes_delete(note_id: str, client: NotesMCPClient | None = None) -> dict[str, Any]:
    return (client or get_notes_client()).call_tool("delete_note", {"note_id": note_id})


def notes_replace_html(
    note_id: str,
    html_body: str,
    *,
    expected_attachment_count: int,
    client: NotesMCPClient | None = None,
) -> dict[str, Any]:
    return (client or get_notes_client()).call_tool(
        "replace_note_html",
        {
            "note_id": note_id,
            "html_body": html_body,
            "expected_attachment_count": int(expected_attachment_count),
        },
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "status"
    try:
        if command == "tools":
            tools = get_notes_client().list_tools()
            print(json.dumps({"tools": [tool.get("name") for tool in tools]}))
        elif command in ("status", "check"):
            print(json.dumps(notes_status(), indent=2, ensure_ascii=False))
        elif command == "export":
            payload = notes_export()
            print(
                json.dumps(
                    {
                        "counts": payload.get("counts", {}),
                        "errors": payload.get("errors", []),
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            print("Usage: python -m backend.notes_mcp {status|check|tools|export}", file=sys.stderr)
            return 2
    except NotesMCPError as exc:
        print(f"Apple Notes MCP error: {exc}", file=sys.stderr)
        return 1
    finally:
        reset_notes_client()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
