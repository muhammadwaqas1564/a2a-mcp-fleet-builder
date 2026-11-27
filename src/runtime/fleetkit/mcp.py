"""MCP client, standard library only.

Transports: streamable HTTP (JSON or SSE responses, Mcp-Session-Id) and stdio (newline-delimited
JSON-RPC to a subprocess, e.g. `npx -y @modelcontextprotocol/server-filesystem .`).
Uses the initialize handshake (protocol 2025-11-25, older versions accepted), which current MCP
servers, including the official Python SDK 2.x, support.
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import urllib.error
import urllib.request

from fleetkit import config

PROTOCOL_VERSION = "2025-11-25"
KNOWN_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")


class MCPError(Exception):
    pass


def normalize_result(result: dict) -> dict:
    """tools/call result -> {"text", "data", "is_error"}."""
    texts = []
    for c in (result or {}).get("content") or []:
        if c.get("type") == "text":
            texts.append(c.get("text", ""))
        elif c.get("type") in ("image", "audio"):
            texts.append(f"[{c['type']} content, {c.get('mimeType', 'unknown type')}]")
        elif c.get("type") == "resource":
            res = c.get("resource") or {}
            texts.append(res.get("text") or f"[resource {res.get('uri', '')}]")
        elif c.get("type") == "resource_link":
            texts.append(f"[resource link {c.get('uri', '')}]")
    data = (result or {}).get("structuredContent")
    text = "\n".join(t for t in texts if t)
    if not text and data is not None:
        text = json.dumps(data, ensure_ascii=False)
    return {"text": text, "data": data, "is_error": bool((result or {}).get("isError"))}


class MCPClient:
    def __init__(self, server: dict, timeout: float = 120):
        self.server = server
        self.name = server["name"]
        self.timeout = timeout
        self.lock = threading.Lock()
        self.session_id = None
        self.protocol = PROTOCOL_VERSION
        self.connected = False
        self._next_id = 0
        self._proc = None
        self._lines = None

    # ---------------------------------------------------------------- public API
    def connect(self):
        with self.lock:
            self._connect()

    def list_tools(self) -> list:
        with self.lock:
            self._ensure()
            tools, cursor = [], None
            for _ in range(20):
                res = self._request("tools/list", {"cursor": cursor} if cursor else {})
                tools.extend(res.get("tools") or [])
                cursor = res.get("nextCursor")
                if not cursor:
                    break
            return tools

    def call_tool(self, name: str, arguments: dict, meta: dict = None) -> dict:
        params = {"name": name, "arguments": arguments or {}}
        if meta:
            params["_meta"] = meta
        with self.lock:
            self._ensure()
            return normalize_result(self._request("tools/call", params))

    def close(self):
        with self.lock:
            if self._proc is not None:
                try:
                    self._proc.stdin.close()
                    self._proc.terminate()
                    self._proc.wait(timeout=5)
                except Exception:
                    try:
                        self._proc.kill()
                    except Exception:
                        pass
                self._proc = None
            elif self.session_id and self.server["transport"] == "http":
                try:
                    req = urllib.request.Request(self.server["url"], method="DELETE", headers=self._headers())
                    urllib.request.urlopen(req, timeout=3).close()
                except Exception:
                    pass
            self.connected = False
            self.session_id = None

    # ---------------------------------------------------------------- internals
    def _ensure(self):
        if not self.connected:
            self._connect()

    def _connect(self):
        if self.server["transport"] == "stdio":
            self._start_process()
        self.session_id = None
        res = self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "fleetkit", "version": "1.0.0"}}, init=True)
        version = res.get("protocolVersion")
        if version not in KNOWN_VERSIONS:
            raise MCPError(f"MCP server '{self.name}' wants protocol {version!r}; supported: {', '.join(KNOWN_VERSIONS)}")
        self.protocol = version
        self._notify("notifications/initialized")
        self.connected = True

    def _new_id(self) -> int:
        self._next_id += 1
        return self._next_id

    def _request(self, method, params, init=False):
        msg = {"jsonrpc": "2.0", "id": self._new_id(), "method": method, "params": params}
        if self.server["transport"] == "stdio":
            resp = self._stdio_roundtrip(msg)
        else:
            try:
                resp = self._http_roundtrip(msg, init)
            except _SessionExpired:
                if init:
                    raise MCPError(f"MCP server '{self.name}' rejected the session")
                self.connected = False
                self._connect()
                msg["id"] = self._new_id()
                resp = self._http_roundtrip(msg, False)
        if "error" in resp:
            err = resp["error"] or {}
            raise MCPError(f"MCP server '{self.name}' {method} failed: {err.get('message')} (code {err.get('code')})")
        return resp.get("result") or {}

    def _notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params:
            msg["params"] = params
        if self.server["transport"] == "stdio":
            self._stdio_write(msg)
        else:
            self._http_post(msg)

    # ---- streamable HTTP
    def _headers(self) -> dict:
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             "MCP-Protocol-Version": self.protocol}
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
        for k, v in (self.server.get("headers") or {}).items():
            h[k] = config.expand_env(v)
        return h

    def _http_post(self, msg):
        req = urllib.request.Request(self.server["url"], data=json.dumps(msg).encode("utf-8"),
                                     method="POST", headers=self._headers())
        try:
            return urllib.request.urlopen(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and self.session_id:
                raise _SessionExpired()
            body = exc.read().decode("utf-8", "replace")[:300]
            raise MCPError(f"MCP server '{self.name}' answered HTTP {exc.code}: {body}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise MCPError(f"MCP server '{self.name}' unreachable at {self.server['url']} "
                           f"({getattr(exc, 'reason', exc)})")

    def _http_roundtrip(self, msg, init):
        resp = self._http_post(msg)
        with resp:
            if init:
                self.session_id = resp.headers.get("Mcp-Session-Id") or self.session_id
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in ctype:
                return self._read_sse(resp, msg["id"])
            raw = resp.read().decode("utf-8")
        try:
            data = json.loads(raw)
        except ValueError:
            raise MCPError(f"MCP server '{self.name}' returned invalid JSON")
        if isinstance(data, list):
            data = next((m for m in data if m.get("id") == msg["id"]), {})
        return data

    def _read_sse(self, resp, want_id):
        buf = []
        for raw in resp:
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line.startswith("data:"):
                buf.append(line[5:].lstrip())
            elif line == "" and buf:
                try:
                    m = json.loads("\n".join(buf))
                except ValueError:
                    m = None
                buf = []
                if isinstance(m, dict) and m.get("id") == want_id and ("result" in m or "error" in m):
                    return m
        raise MCPError(f"MCP server '{self.name}' closed the event stream without a response")

    # ---- stdio
    def _start_process(self):
        if self._proc is not None and self._proc.poll() is None:
            return
        cmd = list(self.server["command"])
        exe = shutil.which(cmd[0])
        if not exe:
            raise MCPError(f"MCP server '{self.name}': command '{cmd[0]}' not found on PATH")
        cmd[0] = exe
        env = dict(os.environ)
        env.update({k: config.expand_env(v) for k, v in (self.server.get("env") or {}).items()})
        errlog = open(config.data_dir() / f"mcp-{self.name}.stderr.log", "a", encoding="utf-8")
        try:
            self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errlog,
                                          env=env, cwd=str(config.ROOT), bufsize=0)
        except OSError as exc:
            raise MCPError(f"MCP server '{self.name}' could not start: {exc}")
        self._lines = queue.Queue()
        proc, lines = self._proc, self._lines

        def reader():
            for raw in iter(proc.stdout.readline, b""):
                lines.put(raw)
            lines.put(None)
        threading.Thread(target=reader, daemon=True).start()

    def _stdio_write(self, msg):
        try:
            self._proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
            self._proc.stdin.flush()
        except (OSError, ValueError, AttributeError) as exc:
            self.connected = False
            raise MCPError(f"MCP server '{self.name}' stdin closed ({exc})")

    def _stdio_roundtrip(self, msg):
        self._stdio_write(msg)
        while True:
            try:
                raw = self._lines.get(timeout=self.timeout)
            except queue.Empty:
                raise MCPError(f"MCP server '{self.name}' did not answer {msg['method']} within {self.timeout}s")
            if raw is None:
                self.connected = False
                raise MCPError(f"MCP server '{self.name}' exited (see data/mcp-{self.name}.stderr.log)")
            try:
                m = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue   # a server printing logs to stdout: ignore the line
            if not isinstance(m, dict):
                continue
            if "method" in m and "id" in m:   # server -> client request (ping, roots/list...)
                reply = {"jsonrpc": "2.0", "id": m["id"]}
                if m["method"] == "ping":
                    reply["result"] = {}
                else:
                    reply["error"] = {"code": -32601, "message": "not supported by this client"}
                self._stdio_write(reply)
                continue
            if m.get("id") == msg["id"]:
                return m


class _SessionExpired(Exception):
    pass


class ToolBox:
    """All MCP servers of the fleet; resolves a tool name to the server that offers it."""

    def __init__(self, servers: list, timeout: float = 120):
        self.clients = [MCPClient(s, timeout) for s in servers]
        self._index = None
        self._lock = threading.Lock()

    def tools(self) -> dict:
        """name -> (client, tool schema). Cached after the first call."""
        with self._lock:
            if self._index is None:
                index = {}
                for c in self.clients:
                    for t in c.list_tools():
                        index.setdefault(t["name"], (c, t))
                self._index = index
            return self._index

    def call(self, name, arguments, meta=None) -> dict:
        idx = self.tools()
        if name not in idx:
            raise MCPError(f"no MCP server offers a tool named '{name}'")
        return idx[name][0].call_tool(name, arguments, meta)

    def close(self):
        for c in self.clients:
            c.close()
