"""A2A protocol 1.0, JSON-RPC binding. Standard library only.

Implements what a coordinator/worker fleet needs and what the official a2a-sdk (1.x) client and
server speak on the wire:
  GET  /.well-known/agent-card.json   Agent Card (also served at /.well-known/agent.json)
  POST /   JSON-RPC 2.0  SendMessage  -> {"task": Task}
                         GetTask      -> Task
Streaming and push notifications are not implemented (the card says so).
"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROTOCOL_VERSION = "1.0"
CARD_PATH = "/.well-known/agent-card.json"
LEGACY_CARD_PATH = "/.well-known/agent.json"

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
COMPLETED = "TASK_STATE_COMPLETED"
FAILED = "TASK_STATE_FAILED"
REJECTED = "TASK_STATE_REJECTED"
CANCELED = "TASK_STATE_CANCELED"
TERMINAL = {COMPLETED, FAILED, REJECTED, CANCELED}

PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL = -32700, -32600, -32601, -32602, -32603
TASK_NOT_FOUND, VERSION_NOT_SUPPORTED = -32001, -32009


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id() -> str:
    return str(uuid.uuid4())


# ------------------------------------------------------------------ message helpers
def text_part(text: str) -> dict:
    return {"text": text}


def data_part(data: dict) -> dict:
    return {"data": data}


def message(role: str, parts: list, task_id=None, context_id=None) -> dict:
    m = {"messageId": new_id(), "role": role, "parts": parts}
    if task_id:
        m["taskId"] = task_id
    if context_id:
        m["contextId"] = context_id
    return m


def task_obj(task_id, context_id, state, result=None, note=None, history=None) -> dict:
    status = {"state": state, "timestamp": now_iso()}
    if note:
        status["message"] = message("ROLE_AGENT", [text_part(note)], task_id, context_id)
    t = {"id": task_id, "contextId": context_id, "status": status}
    if result is not None:
        parts = [data_part(result)]
        if isinstance(result, dict) and isinstance(result.get("text"), str):
            parts.append(text_part(result["text"]))
        t["artifacts"] = [{"artifactId": f"{task_id}-result", "name": "result", "parts": parts}]
    if history:
        t["history"] = history
    return t


def payload_of(msg: dict) -> dict:
    """Turn an incoming message into a dict: data parts are merged; a JSON text part is parsed;
    plain text becomes {"input": text}. So any A2A client can talk to a worker."""
    out, texts = {}, []
    for p in msg.get("parts") or []:
        if isinstance(p.get("data"), dict):
            out.update(p["data"])
        elif isinstance(p.get("text"), str):
            texts.append(p["text"])
    if texts and not out:
        joined = "\n".join(texts).strip()
        try:
            parsed = json.loads(joined)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
        out["input"] = joined
    return out


def result_of(task: dict):
    """The data result carried by a task's artifacts (or None)."""
    for a in task.get("artifacts") or []:
        for p in a.get("parts") or []:
            if isinstance(p.get("data"), dict):
                return p["data"]
    for a in task.get("artifacts") or []:
        for p in a.get("parts") or []:
            if isinstance(p.get("text"), str):
                try:                                   # agents that return JSON as text
                    obj = json.loads(p["text"])
                    if isinstance(obj, dict):
                        return obj
                except ValueError:
                    pass
                return {"text": p["text"]}
    return None


def status_text(task: dict) -> str:
    msg = (task.get("status") or {}).get("message") or {}
    return " ".join(p.get("text", "") for p in msg.get("parts") or [] if isinstance(p.get("text"), str))


# ------------------------------------------------------------------------- server
class RPCError(Exception):
    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


class A2AApp:
    """Implement these in the worker."""

    def card(self) -> dict:
        raise NotImplementedError

    def send_message(self, params: dict) -> dict:
        raise NotImplementedError

    def get_task(self, params: dict) -> dict:
        raise NotImplementedError


def make_handler(app: A2AApp):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "fleetkit-a2a/1.0"

        def log_message(self, *args):   # quiet: the worker logs events itself
            pass

        def _send(self, status: int, body: dict):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path in (CARD_PATH, LEGACY_CARD_PATH):
                return self._send(200, app.card())
            if path == "/health":
                return self._send(200, {"ok": True, "agent": app.card().get("name")})
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            rid = None
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 10_000_000:
                    raise RPCError(INVALID_REQUEST, "request too large")
                try:
                    req = json.loads(self.rfile.read(length).decode("utf-8"))
                except ValueError:
                    raise RPCError(PARSE_ERROR, "invalid JSON")
                if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
                    raise RPCError(INVALID_REQUEST, "not a JSON-RPC 2.0 request")
                rid = req.get("id")
                version = (self.headers.get("A2A-Version") or PROTOCOL_VERSION).strip()
                if version not in ("1.0", "1"):
                    raise RPCError(VERSION_NOT_SUPPORTED, f"A2A version {version} not supported; this agent speaks 1.0")
                params = req.get("params") or {}
                if not isinstance(params, dict):
                    raise RPCError(INVALID_PARAMS, "params must be an object")
                method = req["method"]
                if method == "SendMessage":
                    result = app.send_message(params)
                elif method == "GetTask":
                    result = app.get_task(params)
                else:
                    raise RPCError(METHOD_NOT_FOUND, f"method '{method}' not supported (SendMessage, GetTask)")
                return self._send(200, {"jsonrpc": "2.0", "id": rid, "result": result})
            except RPCError as exc:
                err = {"code": exc.code, "message": exc.message}
                if exc.data is not None:
                    err["data"] = exc.data
                return self._send(200, {"jsonrpc": "2.0", "id": rid, "error": err})
            except Exception as exc:  # never leak a traceback to the caller
                return self._send(200, {"jsonrpc": "2.0", "id": rid,
                                        "error": {"code": INTERNAL, "message": f"internal error: {type(exc).__name__}"}})

    return Handler


def serve(app: A2AApp, port: int, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    httpd.daemon_threads = True
    return httpd


def serve_in_thread(app: A2AApp, port: int) -> ThreadingHTTPServer:
    httpd = serve(app, port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


# ------------------------------------------------------------------------- client
class A2AError(Exception):
    """The agent answered with a JSON-RPC error."""

    def __init__(self, code, message):
        super().__init__(f"A2A error {code}: {message}")
        self.code = code


class A2AUnavailable(Exception):
    """The agent could not be reached (down, crashed or timed out)."""


class A2AClient:
    def __init__(self, base_url: str, timeout: float = 600):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.rpc_url = self.base_url
        self.agent_card = None

    def _http(self, url, body=None, timeout=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method="POST" if body is not None else "GET",
                                     headers={"Content-Type": "application/json", "A2A-Version": PROTOCOL_VERSION,
                                              "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise A2AUnavailable(f"{url} answered HTTP {exc.code}")
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            raise A2AUnavailable(f"{url} unreachable ({getattr(exc, 'reason', exc)})")
        except ValueError:
            raise A2AUnavailable(f"{url} returned invalid JSON")

    def card(self, timeout: float = 5) -> dict:
        self.agent_card = self._http(self.base_url + CARD_PATH, timeout=timeout)
        for itf in self.agent_card.get("supportedInterfaces") or []:
            if itf.get("protocolBinding") == "JSONRPC" and itf.get("url"):
                self.rpc_url = itf["url"].rstrip("/")
                break
        return self.agent_card

    def _rpc(self, method, params, timeout=None):
        resp = self._http(self.rpc_url, {"jsonrpc": "2.0", "id": new_id(), "method": method, "params": params},
                          timeout=timeout)
        if "error" in resp:
            err = resp["error"] or {}
            raise A2AError(err.get("code"), err.get("message"))
        return resp.get("result")

    def send(self, payload: dict, summary: str = "", timeout=None) -> dict:
        parts = [data_part(payload)]
        if summary:
            parts.append(text_part(summary))
        result = self._rpc("SendMessage", {"message": message("ROLE_USER", parts), "configuration": {}}, timeout)
        if isinstance(result, dict) and "task" in result:
            return result["task"]
        if isinstance(result, dict) and "message" in result:   # agent replied with a message, not a task
            msg = result["message"]
            return {"id": "", "status": {"state": COMPLETED}, "artifacts": [{"parts": msg.get("parts", [])}]}
        return result

    def get_task(self, task_id: str, timeout: float = 10) -> dict:
        result = self._rpc("GetTask", {"id": task_id}, timeout)
        return result["task"] if isinstance(result, dict) and "task" in result and "status" not in result else result
