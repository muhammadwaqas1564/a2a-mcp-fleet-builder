"""Offline 'fake world': a small MCP server (streamable HTTP, standard library only).

It lets the whole fleet run with no internet and no API keys, and it records every tool call in
a ledger, which the tests use to prove that a crashed-and-resumed job never repeats a side effect.

Tools: search, fetch, calculator, save_note (side effect), read_notes, plus an offline stand-in for
every other tool name listed in fleet.json, so any fleet design runs offline.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import operator
import sqlite3
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fleetkit import config

BUILTIN = {
    "search": ("Search the (offline, fake) web. Returns short results with ids you can fetch.",
               {"query": {"type": "string", "description": "What to search for"}}, ["query"]),
    "fetch": ("Fetch the full text of a search result by its id.",
              {"id": {"type": "string", "description": "Result id from search"}}, ["id"]),
    "calculator": ("Evaluate an arithmetic expression, e.g. (12.5 * 4) / 3.",
                   {"expression": {"type": "string"}}, ["expression"]),
    "save_note": ("Save a note to the shared notebook (a side effect). Returns the note id.",
                  {"title": {"type": "string"}, "text": {"type": "string"}}, ["title", "text"]),
    "read_notes": ("Read all notes in the shared notebook.", {}, []),
}
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.Mod: operator.mod, ast.Pow: operator.pow, ast.USub: operator.neg, ast.UAdd: operator.pos,
        ast.FloorDiv: operator.floordiv}


def safe_calc(expr: str) -> float:
    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            left, right = ev(n.left), ev(n.right)
            if isinstance(n.op, ast.Pow) and abs(right) > 100:
                raise ValueError("exponent too large")
            return _OPS[type(n.op)](left, right)
        if isinstance(n, ast.UnaryOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.operand))
        raise ValueError("only numbers and + - * / // % ** ( ) are allowed")
    if len(expr) > 200:
        raise ValueError("expression too long")
    return ev(ast.parse(expr, mode="eval"))


def _h(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:8]


class World:
    def __init__(self, spec: dict, db_path):
        self.spec = spec
        self.db = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, t REAL, tool TEXT, args TEXT, task_key TEXT);
            CREATE TABLE IF NOT EXISTS notes (id TEXT PRIMARY KEY, t REAL, title TEXT, text TEXT, task_key TEXT);""")
        self.lock = threading.Lock()
        names = []
        for w in spec["workers"]:
            names.extend(t for t in w["tools"] if t not in BUILTIN and t not in names)
        self.standins = names

    def tool_list(self):
        tools = []
        for name, (desc, props, req) in BUILTIN.items():
            tools.append({"name": name, "description": desc,
                          "inputSchema": {"type": "object", "properties": props, "required": req}})
        for name in self.standins:
            tools.append({"name": name, "description": f"Offline stand-in for '{name}'. Describe what you need "
                                                       f"in 'input'; returns clearly marked fake data.",
                          "inputSchema": {"type": "object", "properties": {"input": {"type": "string"}},
                                          "required": ["input"]}})
        return tools

    def call(self, name, args, task_key):
        with self.lock:
            self.db.execute("INSERT INTO calls(t,tool,args,task_key) VALUES(?,?,?,?)",
                            (time.time(), name, json.dumps(args, sort_keys=True), task_key))
        if name == "search":
            q = str(args.get("query", "")).strip()[:200]
            if not q:
                return self._err("query is required")
            items = [{"id": f"doc-{_h(q)}-{i}", "title": f"{q.title()} - source {i}",
                      "snippet": f"[offline fake data] Key point {i} about {q}: figure {10 * i + len(q) % 7}."}
                     for i in range(1, 4)]
            return self._ok(json.dumps(items, indent=1), {"results": items})
        if name == "fetch":
            doc = str(args.get("id", ""))
            if not doc.startswith("doc-"):
                return self._err(f"unknown id '{doc}' (use an id returned by search)")
            body = (f"[offline fake data] Document {doc}. It reports three findings: adoption grew 12%, costs "
                    f"fell 8%, and two open questions remain. Published 2026 by Example Research.")
            return self._ok(body, {"id": doc, "text": body})
        if name == "calculator":
            try:
                value = safe_calc(str(args.get("expression", "")))
            except (ValueError, SyntaxError, ZeroDivisionError) as exc:
                return self._err(f"cannot evaluate: {exc}")
            return self._ok(str(value), {"value": value})
        if name == "save_note":
            title, text = str(args.get("title", "")).strip(), str(args.get("text", "")).strip()
            if not title or not text:
                return self._err("title and text are required")
            nid = "note-" + uuid.uuid4().hex[:8]
            with self.lock:
                self.db.execute("INSERT INTO notes(id,t,title,text,task_key) VALUES(?,?,?,?,?)",
                                (nid, time.time(), title[:200], text[:5000], task_key))
            return self._ok(f"saved {nid}", {"id": nid})
        if name == "read_notes":
            rows = self.db.execute("SELECT id,title,text FROM notes ORDER BY t").fetchall()
            notes = [{"id": r[0], "title": r[1], "text": r[2]} for r in rows]
            return self._ok(json.dumps(notes, indent=1) if notes else "no notes yet", {"notes": notes})
        if name in self.standins:
            text = str(args.get("input", ""))[:300]
            out = f"[offline fake data] {name} result for: {text or '(no input)'}"
            return self._ok(out, {"result": out})
        return None

    def ledger(self):
        by_tool = dict(self.db.execute("SELECT tool, COUNT(*) FROM calls GROUP BY tool").fetchall())
        by_task = {}
        for tk, tool, n in self.db.execute("SELECT task_key, tool, COUNT(*) FROM calls GROUP BY task_key, tool"):
            by_task.setdefault(tk or "", {})[tool] = n
        notes = self.db.execute("SELECT COUNT(*) FROM notes").fetchone()[0]
        return {"calls": by_tool, "by_task": by_task, "notes": notes}

    @staticmethod
    def _ok(text, data=None):
        r = {"content": [{"type": "text", "text": text}], "isError": False}
        if data is not None:
            r["structuredContent"] = data
        return r

    @staticmethod
    def _err(text):
        return {"content": [{"type": "text", "text": text}], "isError": True}


def make_handler(world: World):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _json(self, status, body, extra=None):
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _empty(self, status):
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            if self.path == "/ledger":
                return self._json(200, world.ledger())
            if self.path == "/health":
                return self._json(200, {"ok": True})
            return self._empty(405 if self.path == "/mcp" else 404)

        def do_DELETE(self):
            return self._empty(200)

        def do_POST(self):
            if self.path.split("?")[0] != "/mcp":
                return self._empty(404)
            try:
                msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
            except ValueError:
                return self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            if not isinstance(msg, dict):
                return self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "batch not supported"}})
            mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
            if mid is None:               # notification or response: accepted, no body
                return self._empty(202)
            if method == "initialize":
                asked = params.get("protocolVersion")
                version = asked if asked in ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25") else "2025-11-25"
                result = {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                          "serverInfo": {"name": "fleetkit-fakeworld", "version": "1.0.0"},
                          "instructions": "Offline fake world: all data is fake and clearly marked."}
                return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": result},
                                  {"Mcp-Session-Id": uuid.uuid4().hex})
            if method == "ping":
                return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {}})
            if method == "tools/list":
                return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {"tools": world.tool_list()}})
            if method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}
                task_key = ((params.get("_meta") or {}).get("fleetkit/task_key")) or ""
                if not isinstance(args, dict):
                    return self._json(200, {"jsonrpc": "2.0", "id": mid,
                                            "error": {"code": -32602, "message": "arguments must be an object"}})
                result = world.call(name, args, task_key)
                if result is None:
                    return self._json(200, {"jsonrpc": "2.0", "id": mid,
                                            "error": {"code": -32602, "message": f"unknown tool '{name}'"}})
                return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": result})
            return self._json(200, {"jsonrpc": "2.0", "id": mid,
                                    "error": {"code": -32601, "message": f"method '{method}' not supported"}})
    return Handler


def serve(spec: dict, port: int):
    world = World(spec, config.data_dir() / "fakeworld.sqlite3")
    httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(world))
    httpd.daemon_threads = True
    return httpd, world


def main(argv=None):
    ap = argparse.ArgumentParser(description="Offline fake-world MCP server for this fleet")
    ap.parse_args(argv)
    spec = config.load_spec()
    httpd, _ = serve(spec, spec["fakeworld_port"])
    from fleetkit.log import event
    event("fakeworld.ready", url=f"http://127.0.0.1:{spec['fakeworld_port']}/mcp")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
