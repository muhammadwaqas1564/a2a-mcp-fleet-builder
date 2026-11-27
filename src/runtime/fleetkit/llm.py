"""LLM access: any OpenAI-compatible chat-completions API (Groq, OpenAI, OpenRouter, Ollama, vLLM...)
with tool calling, plus FakeLLM, a deterministic stand-in used offline and in the tests.
Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request


class LLMError(Exception):
    pass


# Provider errors where the model's own output could not be parsed (e.g. Groq + gpt-oss tool calls).
# Asking again, at a higher temperature, usually works.
RETRYABLE_400 = ("tool_use_failed", "output_parse_failed", "json_validate_failed")


class OpenAICompatible:
    def __init__(self, llm_cfg: dict):
        self.cfg = llm_cfg
        self.url = llm_cfg["base_url"] + "/chat/completions"
        self.key_env = llm_cfg["api_key_env"]

    def chat(self, messages: list, tools: list = None) -> dict:
        key = os.environ.get(self.key_env, "").strip()
        local = re.match(r"^https?://(127\.0\.0\.1|localhost)", self.cfg["base_url"])
        if not key and not local:
            raise LLMError(f"no API key: set {self.key_env} in .env (or run offline with --offline)")
        body = {"model": self.cfg["model"], "messages": messages}
        if self.cfg.get("temperature") is not None:
            body["temperature"] = self.cfg["temperature"]
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        headers = {"Content-Type": "application/json", "User-Agent": "fleetkit/1.0"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        last = ""
        parse_retries = 0
        for attempt in range(5):
            req = urllib.request.Request(self.url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.cfg["timeout_s"]) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if not data.get("choices"):
                    raise LLMError("the API returned no choices")
                return data
            except urllib.error.HTTPError as exc:
                text = exc.read().decode("utf-8", "replace")[:500]
                last = f"HTTP {exc.code}: {text}"
                if exc.code == 401:
                    raise LLMError(f"the API key in {self.key_env} was rejected (401)")
                if exc.code == 404:
                    raise LLMError(f"model '{self.cfg['model']}' or URL not found (404): {text[:200]}")
                if exc.code == 429:
                    wait = min(float(exc.headers.get("retry-after") or 5 * (attempt + 1)), 30)
                    time.sleep(wait)
                    continue
                if exc.code == 400 and any(c in text for c in RETRYABLE_400) and parse_retries < 2:
                    parse_retries += 1        # the model's output could not be parsed: ask again
                    if parse_retries == 2:
                        body["temperature"] = 1.0
                    continue
                if exc.code >= 500:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise LLMError(last)
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last = f"unreachable: {getattr(exc, 'reason', exc)}"
                time.sleep(2 * (attempt + 1))
            except ValueError:
                last = "invalid JSON from the API"
        raise LLMError(f"LLM call failed after retries ({last})")


class FakeLLM:
    """Deterministic offline LLM. It follows the same tool-calling protocol as a real model:
    first it calls the tools it was given, then it answers. A reviewer approves only drafts that
    were revised once, so the review loop is exercised end to end."""

    def __init__(self, llm_cfg: dict = None):
        self.cfg = llm_cfg or {}

    @staticmethod
    def _schema_args(tool: dict, topic: str, seen_ids: list) -> dict:
        fn = tool["function"]
        props = (fn.get("parameters") or {}).get("properties") or {}
        req = (fn.get("parameters") or {}).get("required") or list(props)
        args = {}
        for p in req:
            typ = (props.get(p) or {}).get("type", "string")
            if p == "id" and seen_ids:
                args[p] = seen_ids[0]
            elif p == "expression":
                args[p] = "(12 + 30) * 2"
            elif p == "title":
                args[p] = f"Notes: {topic[:60]}"
            elif typ in ("number", "integer"):
                args[p] = 3
            elif typ == "boolean":
                args[p] = True
            elif typ == "array":
                args[p] = [topic[:60]]
            elif typ == "object":
                args[p] = {}
            else:
                args[p] = f"{topic[:120]}"
        return args

    def chat(self, messages: list, tools: list = None) -> dict:
        system = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
        user = next((m["content"] for m in messages if m["role"] == "user"), "")
        topic = re.sub(r"\s+", " ", user.split("\n", 1)[0]).replace("Task:", "").strip() or "the task"
        called = [tc["function"]["name"] for m in messages if m["role"] == "assistant"
                  for tc in (m.get("tool_calls") or [])]
        results = [m["content"] for m in messages if m["role"] == "tool"]
        seen_ids = re.findall(r"doc-[0-9a-f]{8}-\d", " ".join(results))
        tools = tools or []
        names = [t["function"]["name"] for t in tools]

        todo = []
        if not called:
            todo = [t for t in tools if t["function"]["name"] not in ("fetch", "read_notes")][:2]
            if not todo and "read_notes" in names:
                todo = [t for t in tools if t["function"]["name"] == "read_notes"]
        elif "fetch" in names and "fetch" not in called and seen_ids:
            todo = [t for t in tools if t["function"]["name"] == "fetch"]
        if todo:
            calls = [{"id": f"call_{len(called) + i + 1}", "type": "function",
                      "function": {"name": t["function"]["name"],
                                   "arguments": json.dumps(self._schema_args(t, topic, seen_ids))}}
                     for i, t in enumerate(todo)]
            return self._reply(None, calls)

        if '"verdict"' in system:
            ok = "[revised]" in user
            verdict = {"verdict": "approve" if ok else "revise",
                       "feedback": "Looks complete and consistent." if ok else
                       "Add a one-line summary at the top and cite the sources you used."}
            return self._reply(json.dumps(verdict))
        who = re.search(r"You are (?:the )?([^.,\n]+)", system)
        who = who.group(1).strip() if who else "agent"
        revised = "Reviewer feedback:" in user
        lines = [f"[offline fake answer from {who}]" + (" [revised]" if revised else ""),
                 f"Summary: {topic[:100]}"]
        if results:
            lines.append(f"Based on {len(results)} tool result(s), e.g.: {results[0][:160]}")
        others = re.findall(r"^### (.+?) \((\w+)\)$", user, re.M)
        if others:
            lines.append("Builds on: " + ", ".join(name for name, _ in others))
        return self._reply("\n".join(lines))

    @staticmethod
    def _reply(content, tool_calls=None):
        msg = {"role": "assistant", "content": content}
        if tool_calls:
            msg["tool_calls"] = tool_calls
        return {"choices": [{"message": msg, "finish_reason": "tool_calls" if tool_calls else "stop"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0}}


def make_llm(llm_cfg: dict, offline: bool):
    return FakeLLM(llm_cfg) if offline else OpenAICompatible(llm_cfg)
