"""A worker agent process.

python -m fleetkit.worker <worker_id>

- serves its Agent Card and the A2A 1.0 JSON-RPC endpoint (SendMessage, GetTask)
- runs agents/<worker_id>.py:handle(task, ctx) for each task
- idempotent by task_key: a completed key returns the stored result, never re-runs
- durable: every ctx.llm() and ctx.call_tool() is journaled in SQLite before the task moves on,
  so a task interrupted by a crash is resumed by replaying the journal, not by repeating calls
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
import threading

from fleetkit import a2a, config
from fleetkit.llm import LLMError, make_llm
from fleetkit.log import event
from fleetkit.mcp import MCPError, ToolBox
from fleetkit.spec import review_role
from fleetkit.store import WorkerStore, _j


class TaskFailed(Exception):
    """Raise from a handler to fail the task with a clear message."""


def build_card(spec: dict, w: dict) -> dict:
    skill = w["skill"]
    return {
        "name": w["name"],
        "description": w["role"],
        "version": spec["version"],
        "supportedInterfaces": [{"url": w["url"], "protocolBinding": "JSONRPC", "protocolVersion": a2a.PROTOCOL_VERSION}],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["application/json", "text/plain"],
        "defaultOutputModes": ["application/json", "text/plain"],
        "skills": [{"id": skill["id"], "name": skill["name"], "description": skill["description"],
                    "tags": [spec["name"], w["id"]] + w["tools"],
                    "examples": [f"{{\"input\": \"{spec['objective'][:80]}\"}}"]}],
    }


def parse_verdict(text: str) -> dict:
    """Find {"verdict": "approve"|"revise", "feedback": "..."} in a model answer.
    Anything unclear counts as 'revise' (the coordinator caps the number of rounds)."""
    found = None
    for m in re.finditer(r"\{.*?\}", text or "", re.S):
        try:
            obj = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(obj, dict) and "verdict" in obj:
            found = obj
    if not found:
        try:
            obj = json.loads(text)
            found = obj if isinstance(obj, dict) else None
        except (ValueError, TypeError):
            found = None
    verdict = str((found or {}).get("verdict", "")).strip().lower()
    if verdict not in ("approve", "revise"):
        return {"verdict": "revise", "feedback": "The reviewer's answer was not a clear verdict; please re-check "
                                                 "the work against the objective.", "parsed": False}
    return {"verdict": verdict, "feedback": str(found.get("feedback") or "").strip(), "parsed": True}


class TaskContext:
    """What a handler gets as `ctx`. All model and tool calls go through the journal."""

    def __init__(self, rt: "WorkerRuntime", task_key: str, task: dict):
        self.rt, self.task_key, self.task = rt, task_key, task
        self.worker, self.spec = rt.worker, rt.spec
        self.role_kind = review_role(rt.spec, rt.worker["id"])
        self.seq = 0
        self.replayed = 0

    # ------------------------------------------------------------ prompts
    def system_prompt(self) -> str:
        w, spec = self.worker, self.spec
        lines = [f"You are {w['name']}, one agent in the \"{spec['name']}\" multi-agent fleet.",
                 f"Fleet objective: {spec['objective']}",
                 f"Your role: {w['role']}"]
        if w.get("instructions"):
            lines.append(w["instructions"])
        lines.append("Do only your part; other agents handle the rest. Use your tools when they help and never "
                     "invent tool results or sources.")
        if w["tools"] and not self.rt.offline and any(s.get("fake") for s in spec["mcp_servers"]):
            lines.append("Note: your tools are a built-in demo that returns sample data marked [offline fake data]. "
                         "Use that data as your source for this run, and say in your answer that it is demo data.")
        if self.role_kind == "reviewer":
            reviser = config.worker(spec, spec["review"]["reviser"])["name"]
            lines.append(f"You review the work of {reviser}. Reply with ONLY a JSON object: "
                         "{\"verdict\": \"approve\" or \"revise\", \"feedback\": \"specific, actionable feedback\"}. "
                         "Approve when the work meets the objective; ask for a revision only for real problems.")
        elif self.role_kind == "reviser":
            lines.append("If reviewer feedback is included, revise your previous answer so it addresses every point, "
                         "and return the full improved answer.")
        if self.role_kind != "reviewer":
            lines.append("Your final answer is plain text (Markdown allowed), complete and self-contained.")
        return "\n".join(lines)

    def render_task(self, task: dict = None) -> str:
        t = task or self.task
        parts = [f"Task: {t.get('input', '')}"]
        prev = t.get("previous") or {}
        if prev:
            parts.append("\nResults from other agents:")
            for wid, out in prev.items():
                try:
                    name = config.worker(self.spec, wid)["name"]
                except Exception:
                    name = wid
                label = "your previous answer" if wid == self.worker["id"] else name
                parts.append(f"\n### {label} ({wid})\n{out}")
        if t.get("feedback"):
            parts.append(f"\nReviewer feedback: {t['feedback']}")
        return "\n".join(parts)

    # ------------------------------------------------------------ journaled calls
    def _journal(self, kind: str, request: dict, fn):
        self.seq += 1
        row = self.rt.store.journal_get(self.task_key, self.seq)
        if row is not None:
            if row["kind"] == kind and row["request_json"] == _j(request):
                self.replayed += 1
                return json.loads(row["response_json"])
            event("journal.diverged", worker=self.worker["id"], task_key=self.task_key, seq=self.seq,
                  note="handler took a different path than the journal; continuing live from here")
            self.rt.store.journal_truncate(self.task_key, self.seq)
        response = fn()
        self.rt.store.journal_put(self.task_key, self.seq, kind, request, response)
        self.rt.crash_hook(self.seq)
        return response

    def llm(self, messages: list, tools: list = None) -> dict:
        """One chat completion. Returns the assistant message dict."""
        req = {"messages": messages, "tools": tools or []}
        resp = self._journal("llm", req, lambda: self.rt.llm.chat(messages, tools or None))
        return resp["choices"][0]["message"]

    def call_tool(self, name: str, arguments: dict) -> dict:
        """Call an MCP tool this worker is allowed to use. Returns {"text", "data", "is_error"}."""
        if name not in self.worker["tools"]:
            return {"text": f"tool '{name}' is not available to this agent", "data": None, "is_error": True}
        req = {"name": name, "arguments": arguments}
        return self._journal("tool", req, lambda: self.rt.toolbox.call(
            name, arguments, meta={"fleetkit/task_key": self.task_key}))

    def tool_schemas(self) -> list:
        """OpenAI-style function definitions for this worker's tools (from the MCP servers)."""
        if not self.worker["tools"]:
            return []
        index = self.rt.toolbox.tools()
        missing = [t for t in self.worker["tools"] if t not in index]
        if missing:
            raise TaskFailed(f"tool(s) {', '.join(missing)} not offered by any MCP server "
                             f"(available: {', '.join(sorted(index)) or 'none'})")
        out = []
        for name in self.worker["tools"]:
            t = index[name][1]
            schema = t.get("inputSchema") or {"type": "object", "properties": {}}
            out.append({"type": "function", "function": {"name": name, "description": (t.get("description") or name)[:1000],
                                                          "parameters": schema}})
        return out

    def agent_loop(self, system: str = None, user: str = None, max_steps: int = None) -> str:
        """Standard tool-using loop: the model calls tools until it gives a final answer."""
        messages = [{"role": "system", "content": system or self.system_prompt()},
                    {"role": "user", "content": user or self.render_task()}]
        tools = self.tool_schemas()
        steps = max_steps or self.spec["llm"]["max_steps"]
        for _ in range(steps):
            msg = self.llm(messages, tools)
            calls = msg.get("tool_calls") or []
            if not calls:
                return self._non_empty(msg, messages)
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for call in calls:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        raise ValueError
                    res = self.call_tool(fn.get("name", ""), args)
                    content = ("ERROR: " if res["is_error"] else "") + (res["text"] or "")
                except ValueError:
                    content = "ERROR: tool arguments were not a JSON object"
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": content[:8000]})
        messages.append({"role": "user", "content": "Stop using tools now and give your final answer."})
        return self._non_empty(self.llm(messages, None), messages)

    def _non_empty(self, msg: dict, messages: list) -> str:
        """Never hand an empty answer to the next agent: ask once more, then fail clearly."""
        text = (msg.get("content") or "").strip()
        if text:
            return text
        retry = messages + [{"role": "user", "content": "Your last reply was empty. Reply now with your complete "
                                                        "final answer as plain text."}]
        text = (self.llm(retry, None).get("content") or "").strip()
        if text:
            return text
        raise TaskFailed(f"the model ({self.spec['llm']['model']}) returned an empty answer twice. Try another model "
                         "in fleet.json (llm.model) or simplify this agent's role, then: python fleet.py resume --last")

    def parse_verdict(self, text: str) -> dict:
        return parse_verdict(text)

    def log(self, message: str, **fields):
        event("agent.note", worker=self.worker["id"], task_key=self.task_key, message=message, **fields)


class WorkerRuntime(a2a.A2AApp):
    def __init__(self, spec: dict, worker_id: str, offline: bool):
        self.spec = spec
        self.worker = config.worker(spec, worker_id)
        self.offline = offline
        self.store = WorkerStore(config.data_dir() / f"{worker_id}.sqlite3")
        self.toolbox = ToolBox(spec["mcp_servers"])
        self.llm = make_llm(spec["llm"], offline)
        if str(config.ROOT) not in sys.path:
            sys.path.insert(0, str(config.ROOT))
        self.module = importlib.import_module(f"agents.{worker_id}")
        if not callable(getattr(self.module, "handle", None)):
            raise SystemExit(f"agents/{worker_id}.py must define handle(task, ctx)")
        self._card = build_card(spec, self.worker)
        self._locks, self._locks_guard = {}, threading.Lock()
        self.running = set()
        crash = os.environ.get("FLEET_CRASH_AT", "")
        self._crash = None
        if crash.startswith(worker_id + ":"):
            self._crash = int(crash.split(":", 1)[1])

    def crash_hook(self, seq: int):
        """Test hook: FLEET_CRASH_AT=<worker>:<seq> kills this process once, right after journal entry <seq>."""
        if self._crash is not None and seq == self._crash:
            marker = config.data_dir() / f"crash-{self.worker['id']}-{seq}.done"
            if not marker.exists():
                marker.write_text("crashed once", encoding="utf-8")
                event("test.crash", worker=self.worker["id"], seq=seq)
                os._exit(17)

    def card(self) -> dict:
        return self._card

    def _lock(self, key):
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    def send_message(self, params: dict) -> dict:
        msg = params.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("parts"), list):
            raise a2a.RPCError(a2a.INVALID_PARAMS, "params.message with parts is required")
        payload = a2a.payload_of(msg)
        key = str(payload.get("task_key") or f"msg:{msg.get('messageId') or a2a.new_id()}")
        history = [dict(msg)]
        if key in self.running:     # same key already executing (a retry while we work): report progress
            row = self.store.get(key)
            return {"task": a2a.task_obj(row["a2a_task_id"], row["context_id"], a2a.WORKING, note="still working")}
        with self._lock(key):
            row = self.store.get(key)
            if row and row["status"] == "completed":
                event("a2a.cached", worker=self.worker["id"], task_key=key,
                      note="task_key already completed: returning the stored result, nothing re-run")
                return {"task": a2a.task_obj(row["a2a_task_id"], row["context_id"], a2a.COMPLETED,
                                             json.loads(row["result_json"]), "cached result", history)}
            task_id = row["a2a_task_id"] if row else a2a.new_id()
            context_id = row["context_id"] if row else (msg.get("contextId") or a2a.new_id())
            task = {"input": payload.get("input", ""), "previous": payload.get("previous") or {},
                    "feedback": payload.get("feedback"), "round": payload.get("round", 0),
                    "job_id": payload.get("job_id"), "step": payload.get("step"), "task_key": key}
            row = self.store.start(key, task_id, context_id, task)
            resumed = row["attempts"] > 1
            event("task.started", worker=self.worker["id"], task_key=key, attempt=row["attempts"],
                  resumed=resumed)
            self.running.add(key)
            ctx = TaskContext(self, key, task)
            try:
                result = self.module.handle(task, ctx)
                if isinstance(result, str):
                    result = {"text": result}
                if not isinstance(result, dict):
                    raise TaskFailed("handle() must return a dict (or a string)")
                json.dumps(result)
                self.store.finish(key, "completed", result)
                event("task.completed", worker=self.worker["id"], task_key=key, journal_calls=ctx.seq,
                      replayed=ctx.replayed)
                return {"task": a2a.task_obj(task_id, context_id, a2a.COMPLETED, result,
                                             f"done ({ctx.replayed} journaled call(s) replayed)" if ctx.replayed else "done",
                                             history)}
            except (TaskFailed, LLMError, MCPError, TypeError, ValueError, KeyError) as exc:
                err = f"{type(exc).__name__}: {exc}"[:1000]
            except Exception as exc:   # a bug in the handler: fail the task, keep the worker alive
                err = f"{type(exc).__name__}: {exc}"[:1000]
            finally:
                self.running.discard(key)
            self.store.finish(key, "failed", error=err)
            event("task.failed", worker=self.worker["id"], task_key=key, error=err)
            return {"task": a2a.task_obj(task_id, context_id, a2a.FAILED, note=err, history=history)}

    def get_task(self, params: dict) -> dict:
        tid = params.get("id")
        if not isinstance(tid, str):
            raise a2a.RPCError(a2a.INVALID_PARAMS, "params.id is required")
        row = self.store.by_id(tid)
        if not row:
            raise a2a.RPCError(a2a.TASK_NOT_FOUND, f"task {tid} not found")
        if row["status"] == "completed":
            return a2a.task_obj(tid, row["context_id"], a2a.COMPLETED, json.loads(row["result_json"]))
        if row["status"] == "failed":
            return a2a.task_obj(tid, row["context_id"], a2a.FAILED, note=row["error"])
        if row["task_key"] in self.running:
            return a2a.task_obj(tid, row["context_id"], a2a.WORKING, note="working")
        return a2a.task_obj(tid, row["context_id"], a2a.FAILED,
                            note="interrupted (worker restarted); send the same task_key again to resume")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Run one worker agent of this fleet")
    ap.add_argument("worker_id")
    args = ap.parse_args(argv)
    spec = config.load_spec()
    rt = WorkerRuntime(spec, args.worker_id, config.offline())
    httpd = a2a.serve(rt, rt.worker["port"])
    event("worker.ready", worker=rt.worker["id"], url=rt.worker["url"], offline=rt.offline,
          tools=rt.worker["tools"])
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        rt.toolbox.close()


if __name__ == "__main__":
    main()
