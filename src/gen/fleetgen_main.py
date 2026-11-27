
# ============================================================================ generator
EXAMPLES = {
    "research-crew": {
        "name": "research-crew",
        "description": "A researcher gathers facts with tools, a writer turns them into a brief, and an editor reviews it.",
        "objective": "Produce an accurate, well-sourced one-page brief on the user's topic.",
        "workers": [
            {"id": "researcher", "name": "Researcher",
             "role": "Find 3-5 relevant, reliable facts about the topic using the search and fetch tools, note the "
                     "source id of each fact, and save a short note of your findings.",
             "skill": {"id": "research", "name": "Research a topic"}, "tools": ["search", "fetch", "save_note"]},
            {"id": "writer", "name": "Writer",
             "role": "Write a clear one-page brief from the researcher's facts: a one-line summary, then 3-5 bullet "
                     "points, each citing its source id. Do not add facts that are not in the research.",
             "skill": {"id": "write_brief", "name": "Write a brief"}},
            {"id": "editor", "name": "Editor",
             "role": "Check the brief against the research: every claim must be supported and cited, and the "
                     "summary must match the bullets.",
             "skill": {"id": "review_brief", "name": "Review a brief"}},
        ],
        "pipeline": ["researcher", "writer", "editor"],
        "review": {"reviewer": "editor", "reviser": "writer", "max_rounds": 2},
    },
    "support-desk": {
        "name": "support-desk",
        "description": "A triager classifies a customer ticket, a responder drafts the reply from the knowledge base, "
                       "and a QA agent checks tone and accuracy.",
        "objective": "Send the customer a correct, polite, ready-to-send reply to their ticket.",
        "workers": [
            {"id": "triager", "name": "Triager",
             "role": "Classify the ticket (billing, technical, account, other), rate urgency (low/medium/high) and "
                     "list the customer's actual questions.",
             "skill": {"id": "triage_ticket", "name": "Triage a ticket"}, "tools": ["kb_search"]},
            {"id": "responder", "name": "Responder",
             "role": "Draft a reply that answers every question from the triage, using knowledge-base articles found "
                     "with kb_search. Friendly, concise, no promises the policy does not allow.",
             "skill": {"id": "draft_reply", "name": "Draft a reply"}, "tools": ["kb_search"]},
            {"id": "qa", "name": "QA Reviewer",
             "role": "Check the draft: answers every question, matches the knowledge base, polite tone, no "
                     "internal information leaked.",
             "skill": {"id": "qa_reply", "name": "Quality-check a reply"}},
        ],
        "pipeline": ["triager", "responder", "qa"],
        "review": {"reviewer": "qa", "reviser": "responder", "max_rounds": 2},
    },
    "code-review-crew": {
        "name": "code-review-crew",
        "description": "A reader explores a code folder through the MCP filesystem server, a reviewer finds bugs, "
                       "and a summarizer writes the review.",
        "objective": "Give the developer a prioritized code review of the requested files.",
        "workers": [
            {"id": "reader", "name": "Code Reader",
             "role": "List the folder and read the files relevant to the request; report their structure and the "
                     "parts worth reviewing, quoting short code excerpts with file names.",
             "skill": {"id": "read_code", "name": "Read code"}, "tools": ["list_directory", "read_text_file"]},
            {"id": "bug_hunter", "name": "Bug Hunter",
             "role": "From the reader's excerpts, find real bugs, security issues and risky patterns. For each: "
                     "file, why it is a problem, and a concrete fix.",
             "skill": {"id": "find_bugs", "name": "Find bugs"}},
            {"id": "summarizer", "name": "Summarizer",
             "role": "Write the final review: verdict, issues ranked by severity with fixes, and one strength of "
                     "the code.",
             "skill": {"id": "write_review", "name": "Write the review"}},
        ],
        "pipeline": ["reader", "bug_hunter", "summarizer"],
        "mcp_servers": [{"name": "files", "transport": "stdio",
                         "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]}],
    },
}

SPEC_REFERENCE = """fleet.json reference (JSON). Required: name, description, workers[].id, workers[].role.

{
  "name": "research-crew",                 lowercase-dashes, 2-41 chars
  "description": "...",                    what the fleet does
  "objective": "...",                      optional: the goal every agent works toward
  "workers": [                             1-10 agents
    {"id": "researcher",                   lowercase_underscore id (file agents/<id>.py)
     "name": "Researcher",                 optional display name
     "role": "What this agent does...",    becomes its instructions and Agent Card description
     "instructions": "...",                optional extra instructions
     "skill": {"id": "research", "name": "...", "description": "..."},   optional, A2A skill on the card
     "tools": ["search", "fetch"],         optional MCP tool names this agent may call
     "port": 9101}                         optional, default 9101, 9102, ...
  ],
  "pipeline": ["researcher", "writer", "editor"],     optional, default: workers in order
  "review": {"reviewer": "editor", "reviser": "writer", "max_rounds": 2},   optional review loop
  "llm": {"base_url": "https://api.groq.com/openai/v1", "model": "openai/gpt-oss-120b",
          "api_key_env": "GROQ_API_KEY", "max_steps": 6, "timeout_s": 120,
          "temperature": 0.7},                optional; leave out to use the provider default
  "mcp_servers": [                         optional; default: the built-in offline fake world
    {"name": "world", "transport": "http", "url": "http://127.0.0.1:9200/mcp", "fake": true},
    {"name": "files", "transport": "stdio", "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]},
    {"name": "remote", "transport": "http", "url": "https://example.com/mcp",
     "headers": {"Authorization": "Bearer ${REMOTE_TOKEN}"}}
  ],
  "fakeworld_port": 9200,
  "coordinator": {"timeout_s": 600}
}
Fake-world tools (offline, no keys): search, fetch, calculator, save_note, read_notes, plus an offline
stand-in for any other tool name used by a worker.
"""

AGENT_TEMPLATE = '''"""{name}: {role_short}

Edit this file to change how the agent works. handle() receives the task and a durable context
and returns a JSON-serialisable dict ("text" is shown to the next agents and in the final answer).

ctx.agent_loop()            model + this agent's MCP tools until it gives an answer
ctx.llm(messages, tools)    one model call          (journaled: never repeated after a crash)
ctx.call_tool(name, args)   one MCP tool call       (journaled: never repeated after a crash)
ctx.system_prompt(), ctx.render_task(task), ctx.log("message")
Raise fleetkit.worker.TaskFailed("why") to fail the task with a clear message.

task = {{"input": job text, "previous": {{agent_id: text}}, "feedback": reviewer feedback or None,
        "round": revision round, "job_id": ..., "task_key": ...}}
"""
{imports}

def handle(task, ctx):
{body}
'''

BODY_WORKER = '''    answer = ctx.agent_loop()
    return {"text": answer}
'''

BODY_REVIEWER = '''    raw = ctx.agent_loop()
    verdict = ctx.parse_verdict(raw)          # {"verdict": "approve"|"revise", "feedback": "..."}
    return {"text": raw, "verdict": verdict["verdict"], "feedback": verdict["feedback"]}
'''

TEST_TEMPLATE = r'''"""Offline tests for this fleet (no API key, no internet).

Unit checks, then real end-to-end runs with separate processes: A2A between the coordinator and
the agents, MCP tool calls against the fake world, the review loop, and crash recovery for both a
worker and the coordinator. Run: python fleet.py selftest   (or: python -m unittest discover -s tests)
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
OFFSET = 3000 + (os.getpid() % 500)        # test ports never clash with a running fleet
os.environ["FLEET_PORT_OFFSET"] = str(OFFSET)
os.environ["FLEET_OFFLINE"] = "1"
os.environ.setdefault("FLEET_QUIET", "1")    # set FLEET_QUIET=0 to see every event while testing

from fleetkit import a2a, config, launcher  # noqa: E402
from fleetkit.coordinator import Coordinator, JobPaused, plan_next  # noqa: E402
from fleetkit.mcp import MCPClient  # noqa: E402
from fleetkit.store import WorkerStore  # noqa: E402
from fleetkit.worker import parse_verdict  # noqa: E402


def post(url, body, headers=None):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers=dict({"Content-Type": "application/json"}, **(headers or {})))
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


class FleetCase(unittest.TestCase):
    """Starts the fleet offline in a temp folder; each class gets its own data and processes."""
    crash_env = {}
    offline = True

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="fleet-test-"))
        os.environ["FLEET_DATA_DIR"] = str(cls.tmp / "data")
        cls.spec = config.load_spec()
        cls.logs = cls.tmp / "run"
        cls.pids = launcher.start_fleet(cls.spec, cls.offline, cls.tmp / "data", cls.logs, cls.crash_env)
        problems = launcher.wait_ready(cls.spec, cls.pids, cls.logs)
        if problems:
            launcher.stop_all(cls.pids)
            raise RuntimeError("fleet did not start: " + "; ".join(problems))
        cls.coord = Coordinator(cls.spec)

    @classmethod
    def tearDownClass(cls):
        launcher.stop_all(cls.pids)
        cls.coord.store.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def expected_steps(self):
        review = self.spec["review"]
        n = len(self.spec["pipeline"])
        return n + (2 if review else 0)   # fake reviewer asks for exactly one revision

    def ledger(self):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.spec['fakeworld_port']}/ledger", timeout=5) as r:
            return json.loads(r.read().decode())


class TestUnits(unittest.TestCase):
    def test_spec_is_valid(self):
        spec = config.load_spec()
        self.assertTrue(spec["workers"])

    def test_payload_parsing(self):
        self.assertEqual(a2a.payload_of({"parts": [{"text": "hello"}]}), {"input": "hello"})
        self.assertEqual(a2a.payload_of({"parts": [{"text": '{"input": "x", "task_key": "k"}'}]})["task_key"], "k")
        self.assertEqual(a2a.payload_of({"parts": [{"data": {"input": "d"}}, {"text": "summary"}]}), {"input": "d"})

    def test_verdict_parsing(self):
        self.assertEqual(parse_verdict('{"verdict": "approve", "feedback": "ok"}')["verdict"], "approve")
        self.assertEqual(parse_verdict('Sure!\n```json\n{"verdict":"revise","feedback":"cite"}\n```')["feedback"], "cite")
        self.assertEqual(parse_verdict("looks good to me")["verdict"], "revise")

    def test_plan_is_deterministic(self):
        spec = config.load_spec()
        steps = []
        for _ in range(30):
            nxt = plan_next(spec, steps)
            if nxt is None:
                break
            worker, rnd = nxt
            out = {"text": "x"}
            if spec["review"] and worker == spec["review"]["reviewer"]:
                out = {"verdict": "approve" if rnd >= 1 else "revise", "feedback": "f"}
            steps.append({"step_no": len(steps) + 1, "worker": worker, "output_json": json.dumps(out)})
        self.assertIsNone(plan_next(spec, steps))
        self.assertEqual(len(steps), len(spec["pipeline"]) + (2 if spec["review"] else 0))

    def _ctx(self, replies):
        from fleetkit.worker import TaskContext
        tmp = Path(tempfile.mkdtemp(prefix="ctx-"))
        spec = config.load_spec()
        w = dict(spec["workers"][0], tools=[])

        class LLM:
            def chat(self, messages, tools=None):
                return {"choices": [{"message": {"role": "assistant", "content": replies.pop(0)}}]}

        class RT:
            pass
        rt = RT()
        rt.spec, rt.worker, rt.offline, rt.llm = spec, w, True, LLM()
        rt.store, rt.toolbox, rt.crash_hook = WorkerStore(tmp / "w.sqlite3"), None, (lambda seq: None)
        return TaskContext(rt, "k1", {"input": "x"}), rt, tmp

    def test_empty_answer_is_retried_then_fails_clearly(self):
        from fleetkit.worker import TaskFailed
        ctx, rt, tmp = self._ctx(["", "the real answer"])
        self.assertEqual(ctx.agent_loop(), "the real answer")
        rt.store.close()
        ctx, rt, tmp2 = self._ctx(["", "  "])
        with self.assertRaises(TaskFailed):
            ctx.agent_loop()
        rt.store.close()
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmp2, ignore_errors=True)

    def test_fakeworld_over_mcp(self):
        from fleetkit import fakeworld
        tmp = Path(tempfile.mkdtemp(prefix="fw-"))
        os.environ["FLEET_DATA_DIR"] = str(tmp)
        spec = config.load_spec()
        port = spec["fakeworld_port"] + 7
        httpd, world = fakeworld.serve(spec, port)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            c = MCPClient({"name": "w", "transport": "http", "url": f"http://127.0.0.1:{port}/mcp", "headers": {}})
            names = {t["name"] for t in c.list_tools()}
            self.assertTrue({"search", "fetch", "calculator", "save_note", "read_notes"} <= names)
            for w in spec["workers"]:
                self.assertTrue(set(w["tools"]) <= names, f"offline stand-ins missing for {w['id']}")
            self.assertEqual(c.call_tool("calculator", {"expression": "(2+3)*4"})["text"], "20")
            self.assertTrue(c.call_tool("fetch", {"id": "nope"})["is_error"])
            c.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            world.db.close()
            shutil.rmtree(tmp, ignore_errors=True)


class TestEndToEnd(FleetCase):
    def test_1_job_runs_through_the_fleet(self):
        job = self.coord.run("Impact of solar power on rural electricity costs")
        self.assertEqual(job["status"], "completed", job.get("error"))
        final = json.loads(job["final_json"])
        self.assertTrue(final["answer"].strip())
        steps = self.coord.store.steps(job["job_id"])
        self.assertEqual(len(steps), self.expected_steps())
        self.assertEqual(len({s["task_key"] for s in steps}), len(steps))
        if self.spec["review"]:
            self.assertTrue(final["approved"])
            self.assertEqual(final["revision_rounds"], 1)
            self.assertIn("[revised]", final["answer"])
        if any(w["tools"] for w in self.spec["workers"]):
            self.assertTrue(self.ledger()["calls"], "no MCP tool was called")
            self.assertIn("demo world", final.get("note", ""))
        self.__class__.job = job

    def test_2_agent_cards_follow_a2a_1_0(self):
        for w in self.spec["workers"]:
            card = launcher.get_json(w["url"] + a2a.CARD_PATH)
            self.assertEqual(card["supportedInterfaces"][0]["protocolBinding"], "JSONRPC")
            self.assertEqual(card["supportedInterfaces"][0]["protocolVersion"], "1.0")
            self.assertEqual(card["skills"][0]["id"], w["skill"]["id"])

    def test_3_same_task_key_is_never_run_twice(self):
        step = self.coord.store.steps(self.job["job_id"])[0]
        w = config.worker(self.spec, step["worker"])
        task = a2a.A2AClient(w["url"]).send({"task_key": step["task_key"], "input": "different input"})
        self.assertEqual(task["status"]["state"], a2a.COMPLETED)
        self.assertEqual(a2a.result_of(task), json.loads(step["output_json"]))
        store = WorkerStore(config.data_dir() / f"{w['id']}.sqlite3")
        row = store.get(step["task_key"])
        store.close()
        self.assertEqual(row["attempts"], 1)
        again = a2a.A2AClient(w["url"]).get_task(task["id"])
        self.assertEqual(again["status"]["state"], a2a.COMPLETED)

    def test_4_json_rpc_errors(self):
        url = self.spec["workers"][0]["url"]
        r = post(url, {"jsonrpc": "2.0", "id": 1, "method": "NoSuchMethod", "params": {}}, {"A2A-Version": "1.0"})
        self.assertEqual(r["error"]["code"], -32601)
        r = post(url, {"jsonrpc": "2.0", "id": 2, "method": "GetTask", "params": {"id": "missing"}})
        self.assertEqual(r["error"]["code"], -32001)
        r = post(url, {"jsonrpc": "2.0", "id": 3, "method": "SendMessage", "params": {}}, {"A2A-Version": "0.3"})
        self.assertEqual(r["error"]["code"], -32009)

    def test_5_plain_text_message_from_any_a2a_client(self):
        w = self.spec["workers"][-1]
        r = post(w["url"], {"jsonrpc": "2.0", "id": 9, "method": "SendMessage",
                            "params": {"message": {"messageId": "m-1", "role": "ROLE_USER",
                                                   "parts": [{"text": "Say hello"}]}}}, {"A2A-Version": "1.0"})
        self.assertEqual(r["result"]["task"]["status"]["state"], a2a.COMPLETED)


class MockLLM(BaseHTTPRequestHandler):
    """A tiny OpenAI-compatible chat API that behaves like a tool-calling model."""
    requests = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode())
        MockLLM.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
        if len(MockLLM.requests) == 1:     # behave like Groq when gpt-oss output cannot be parsed
            raw = json.dumps({"error": {"message": "Parsing failed.", "type": "invalid_request_error",
                                        "code": "output_parse_failed", "failed_generation": ""}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        msgs, tools = body["messages"], body.get("tools") or []
        if tools and not any(m["role"] == "tool" for m in msgs):
            fn = tools[0]["function"]
            props = fn["parameters"].get("properties", {})
            args = {p: "mock value" for p in fn["parameters"].get("required", list(props))}
            msg = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_a", "type": "function", "function": {"name": fn["name"], "arguments": json.dumps(args)}}]}
        elif '"verdict"' in msgs[0]["content"]:
            msg = {"role": "assistant", "content": '{"verdict": "approve", "feedback": "good"}'}
        else:
            msg = {"role": "assistant", "content": "LIVE-PATH ANSWER from " + msgs[0]["content"].split(",")[0]}
        raw = json.dumps({"id": "x", "object": "chat.completion", "model": body["model"],
                          "choices": [{"index": 0, "message": msg, "finish_reason": "stop"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


MOCK_PORT = OFFSET + 9300
_ONLY_FAKE_TOOLS = all(s.get("fake") for s in json.loads((ROOT / "fleet.json").read_text(encoding="utf-8"))
                       .get("mcp_servers", [{"fake": True}]))


@unittest.skipUnless(_ONLY_FAKE_TOOLS, "live-path test needs the fake world (this fleet uses real MCP servers)")
class TestLiveModeWithMockLLM(FleetCase):
    """Live mode (real LLM client, real tool-calling protocol) against a local mock model."""
    offline = False
    crash_env = {"FLEET_LLM_BASE_URL": f"http://127.0.0.1:{MOCK_PORT}/v1", "FLEET_LLM_MODEL": "mock-model"}

    @classmethod
    def setUpClass(cls):
        cls.mock = ThreadingHTTPServer(("127.0.0.1", MOCK_PORT), MockLLM)
        threading.Thread(target=cls.mock.serve_forever, daemon=True).start()
        spec = config.load_spec()
        cls.crash_env = dict(cls.crash_env, **{spec["llm"]["api_key_env"]: "test-key-123"})
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.mock.shutdown()
        cls.mock.server_close()

    def test_live_path(self):
        job = self.coord.run("Live path check")
        self.assertEqual(job["status"], "completed", job.get("error"))
        final = json.loads(job["final_json"])
        self.assertIn("LIVE-PATH ANSWER", final["answer"])
        reqs = MockLLM.requests
        self.assertTrue(reqs and all(r["path"] == "/v1/chat/completions" for r in reqs))
        self.assertTrue(all(r["auth"] == "Bearer test-key-123" for r in reqs))
        self.assertTrue(all(r["body"]["model"] == "mock-model" for r in reqs))
        self.assertEqual(reqs[0]["body"], reqs[1]["body"], "a provider parse error must be retried")
        if self.spec["llm"]["temperature"] is None:
            self.assertNotIn("temperature", reqs[1]["body"])
        tool_followups = [r for r in reqs if any(m["role"] == "tool" for m in r["body"]["messages"])]
        if any(w["tools"] for w in self.spec["workers"]):
            self.assertTrue(tool_followups, "the model's tool call was not executed and sent back")
            m = tool_followups[0]["body"]["messages"]
            assistant = next(x for x in m if x["role"] == "assistant")
            tool = next(x for x in m if x["role"] == "tool")
            self.assertEqual(tool["tool_call_id"], assistant["tool_calls"][0]["id"])
        if self.spec["review"]:
            self.assertTrue(final["approved"])


def _crash_target(spec):
    first = spec["pipeline"][0]
    w = config.worker(spec, first)
    return first, (2 if w["tools"] else 1)


class TestWorkerCrashRecovery(FleetCase):
    """The first agent is killed right after a journaled call; the job resumes without repeating it."""
    target, seq = _crash_target(config.load_spec())
    crash_env = {"FLEET_CRASH_AT": f"{target}:{seq}"}

    def test_crash_then_resume(self):
        with self.assertRaises(JobPaused):
            self.coord.run("Battery storage trends")
        self.assertFalse(launcher.alive(self.pids[self.target]), "the worker should have crashed")
        job = self.coord.store.jobs(1)[0]
        self.assertEqual(job["status"], "paused")
        new = launcher.start_fleet(self.spec, True, self.tmp / "data", self.logs, self.crash_env, only=[self.target])
        self.pids.update(new)
        self.assertEqual(launcher.wait_ready(self.spec, new, self.logs), [])
        job = self.coord.resume(job["job_id"])
        self.assertEqual(job["status"], "completed", job.get("error"))
        first = self.coord.store.steps(job["job_id"])[0]
        store = WorkerStore(config.data_dir() / f"{self.target}.sqlite3")
        self.assertEqual(store.get(first["task_key"])["attempts"], 2)
        tool_entries = store.all("SELECT request_json FROM journal WHERE task_key=? AND kind='tool'",
                                 (first["task_key"],))
        executed = sum(self.ledger()["by_task"].get(first["task_key"], {}).values())
        self.assertEqual(executed, len(tool_entries), "a tool call was repeated after the crash")
        store.close()
        events = (config.data_dir() / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn('"replayed": %d' % self.seq, events)


class TestCoordinatorCrashRecovery(FleetCase):
    """The coordinator dies after the first step; resume continues and step 1 is not re-run."""

    def test_coordinator_exit_then_resume(self):
        env = dict(os.environ, FLEET_COORD_EXIT_AFTER="1", PYTHONPATH=str(ROOT))
        code = ("from fleetkit import config\nfrom fleetkit.coordinator import Coordinator\n"
                "Coordinator(config.load_spec()).run('Heat pumps in cold climates')\n")
        r = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env, capture_output=True, text=True,
                           timeout=120)
        self.assertEqual(r.returncode, 18, r.stderr[-800:])
        job = self.coord.store.jobs(1)[0]
        self.assertEqual(job["status"], "running")
        job = self.coord.resume(job["job_id"])
        self.assertEqual(job["status"], "completed", job.get("error"))
        steps = self.coord.store.steps(job["job_id"])
        self.assertEqual(len(steps), self.expected_steps())
        first_worker = config.worker(self.spec, steps[0]["worker"])
        store = WorkerStore(config.data_dir() / f"{first_worker['id']}.sqlite3")
        row = store.get(steps[0]["task_key"])
        store.close()
        self.assertEqual(row["attempts"], 1, "step 1 was executed twice")


if __name__ == "__main__":
    unittest.main()
'''


def _diagram(spec):
    names = {w["id"]: w["name"] for w in spec["workers"]}
    flow = " -> ".join(names[p] for p in spec["pipeline"])
    lines = [f"you --run--> Coordinator --A2A--> {flow}"]
    if spec["review"]:
        rv = spec["review"]
        lines.append(f"review loop: {names[rv['reviewer']]} sends work back to {names[rv['reviser']]} "
                     f"(up to {rv['max_rounds']} revision round(s))")
    for w in spec["workers"]:
        if w["tools"]:
            lines.append(f"{w['name']} --MCP--> {', '.join(w['tools'])}")
    return "\n".join(lines)


def render_readme(spec):
    rows = "\n".join(f"| `{w['id']}` | {w['name']} | {w['role'][:110]} | {', '.join(w['tools']) or '-'} | {w['port']} |"
                     for w in spec["workers"])
    servers = "\n".join(f"- `{s['name']}`: " + ("offline fake world (built in)" if s.get("fake") else
                        (f"stdio `{' '.join(s['command'])}`" if s["transport"] == "stdio" else f"HTTP {s['url']}"))
                        for s in spec["mcp_servers"])
    key = spec["llm"]["api_key_env"]
    first = dict(spec["workers"][0], url=f"http://127.0.0.1:{spec['workers'][0]['port']}")
    return f"""# {spec['name']}

{spec['description']}

**Objective:** {spec['objective']}

Generated by **A2A + MCP Fleet Builder**: a coordinator and {len(spec['workers'])} agents that talk
over **A2A 1.0** (JSON-RPC, Agent Cards) and use tools through **MCP**. It has durable SQLite memory and
crash-safe resume. Standard library only: no packages to install. Python 3.9+.

```
{_diagram(spec)}
```

| Agent | Name | Role | MCP tools | Port |
|---|---|---|---|---|
{rows}

MCP servers:
{servers}

## Quick start

```bash
python fleet.py selftest                 # offline tests incl. crash-and-resume (~1 min)
python fleet.py up --offline             # fake LLM + fake world: no key, no internet
python fleet.py run "your task here"
python fleet.py status
python fleet.py down
```

Live mode (real LLM):
1. Copy `.env.example` to `.env` and put your key after `{key}=` (never commit `.env`).
2. `python fleet.py doctor`, then `python fleet.py up` and `python fleet.py run "your task"`.

The model is `{spec['llm']['model']}` at `{spec['llm']['base_url']}`. Any OpenAI-compatible API works
(Groq, OpenAI, OpenRouter, a local Ollama at `http://localhost:11434/v1`): change `llm` in `fleet.json`.

## Commands

| Command | What it does |
|---|---|
| `python fleet.py doctor` | check fleet.json, ports, key, MCP commands |
| `python fleet.py up [--offline]` | start the agents (and the fake world) in the background |
| `python fleet.py run "task"` | run a job; prints the answer and writes `data/<mode>/jobs/<job>.md` |
| `python fleet.py status` / `jobs` / `show <job>` | processes, history, step-by-step detail |
| `python fleet.py resume <job>` / `--last` | continue an interrupted job: finished steps and calls are not repeated |
| `python fleet.py cards` / `tools` | the Agent Cards; the MCP tools each agent can use |
| `python fleet.py logs [--errors]` | recent events |
| `python fleet.py down` | stop the agents (memory is kept) |

## How it works

- **Agent Cards:** each agent serves `/.well-known/agent-card.json`. The coordinator discovers every
  agent and checks it offers the expected skill before a job starts.
- **Task keys:** every step gets `job:step:agent`. An agent that receives a key it already finished
  returns the stored result and runs nothing.
- **Journal:** every model call and tool call made through `ctx` is stored before the agent moves on. If
  an agent crashes mid-task, the resumed task replays the finished calls instead of repeating them, so
  side effects are not duplicated. A call that was cut off while in flight may run again.
- **Review loop:** {('the ' + spec['review']['reviewer'] + ' agent approves or sends work back to ' + spec['review']['reviser'] + '.') if spec['review'] else 'not used in this fleet (add "review" to fleet.json).'}
- **Offline fake world:** an MCP server with fake data (search, fetch, calculator, notes, plus a stand-in for
  every other tool name), so the whole fleet runs and is tested without keys.

## Customize

- **Change what an agent does:** edit `agents/<id>.py`. `handle(task, ctx)` is plain Python: call the
  model, call tools, or skip the LLM entirely.
- **Change roles, pipeline, review, model or ports:** edit `fleet.json`, then `python fleet.py down` and `up`.
- **Add real tools:** add an MCP server to `mcp_servers` (stdio command or HTTP URL; use `${{ENV_VAR}}`
  in headers/env for secrets) and list its tool names in an agent's `tools`. `python fleet.py tools`
  shows what is available and what is missing. In `--offline` mode every tool is served by the fake world.

## Talk to an agent from any A2A client

```bash
curl -s {first['url']}/.well-known/agent-card.json
curl -s -X POST {first['url']} -H "Content-Type: application/json" -H "A2A-Version: 1.0" \\
  -d '{{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{{"message":{{"messageId":"m1","role":"ROLE_USER","parts":[{{"text":"hello"}}]}}}}}}'
```

## Limits

- A2A: SendMessage and GetTask (blocking requests). No streaming or push notifications.
- MCP client: tools only (no resources/prompts/sampling); initialize handshake up to protocol 2025-11-25.
- Agents bind to 127.0.0.1 (your machine only), with no authentication. Put a gateway in front before
  exposing them.
"""


GITIGNORE = ".env\n.venv/\n__pycache__/\n*.pyc\ndata/\nrun/\n"


def env_example(spec):
    key = spec["llm"]["api_key_env"]
    lines = ["# Copy to .env and fill in. Never commit .env.", f"{key}=PASTE_YOUR_KEY_HERE"]
    refs = set()
    for s in spec["mcp_servers"]:
        for v in list((s.get("headers") or {}).values()) + list((s.get("env") or {}).values()):
            refs.update(re.findall(r"\$\{([A-Z_][A-Z0-9_]*)\}", v))
    for r in sorted(refs - {key}):
        lines.append(f"{r}=PASTE_VALUE_HERE")
    return "\n".join(lines) + "\n"


def agent_file(spec, w):
    rv = spec.get("review") or {}
    reviewer = rv.get("reviewer") == w["id"]
    role_short = w["role"].replace('"""', "'''").split(". ")[0][:120]
    return AGENT_TEMPLATE.format(name=w["name"], role_short=role_short, imports="",
                                 body=BODY_REVIEWER if reviewer else BODY_WORKER)


def generate(raw_spec: dict, out: Path, force: bool = False, overwrite_agents: bool = False) -> list:
    spec = validate_spec(raw_spec)
    out = Path(out)
    if out.exists() and any(out.iterdir()) and not force:
        raise SpecError(f"{out} is not empty. Choose a new folder, or add --force to update the generated "
                        f"files (agents/*.py you edited are kept unless --overwrite-agents)")
    written = []

    def put(rel, text):
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as fh:   # LF endings on every OS
            fh.write(text)
        written.append(rel)

    for rel, text in RUNTIME_FILES.items():
        put(rel, text)
    put("fleet.json", json.dumps(raw_spec, indent=2, ensure_ascii=False) + "\n")
    put("agents/__init__.py", '"""Agent handlers: one module per worker id."""\n')
    for w in spec["workers"]:
        rel = f"agents/{w['id']}.py"
        if (out / rel).exists() and not overwrite_agents:
            continue
        put(rel, agent_file(spec, w))
    put("tests/__init__.py", "")
    put("tests/test_fleet.py", TEST_TEMPLATE)
    put("README.md", render_readme(spec))
    put(".env.example", env_example(spec))
    put(".gitignore", GITIGNORE)
    return written


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fleetgen",
                                 description="Generate a working A2A + MCP multi-agent fleet from a JSON spec.")
    ap.add_argument("spec", nargs="?", help="path to a fleet spec (JSON)")
    ap.add_argument("--out", help="folder to create (default: ./<spec name>)")
    ap.add_argument("--force", action="store_true", help="write into an existing folder (keeps edited agents)")
    ap.add_argument("--overwrite-agents", action="store_true", help="with --force: also replace agents/*.py")
    ap.add_argument("--validate", action="store_true", help="only check the spec")
    ap.add_argument("--example", choices=sorted(EXAMPLES), help="print an example spec")
    ap.add_argument("--reference", action="store_true", help="print the spec reference")
    ap.add_argument("--version", action="version", version=f"fleetgen {__version__}")
    a = ap.parse_args(argv)
    if a.reference:
        print(SPEC_REFERENCE)
        return 0
    if a.example:
        print(json.dumps(EXAMPLES[a.example], indent=2))
        return 0
    if not a.spec:
        ap.print_usage()
        print("error: give a spec file, or --example NAME / --reference", file=sys.stderr)
        return 2
    try:
        raw = json.loads(Path(a.spec).read_text(encoding="utf-8"))
    except FileNotFoundError:
        print(f"error: {a.spec} not found", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"error: {a.spec} is not valid JSON: {exc}", file=sys.stderr)
        return 2
    try:
        spec = validate_spec(raw)
        if a.validate:
            print(f"OK: '{spec['name']}' - {len(spec['workers'])} agents, pipeline {' -> '.join(spec['pipeline'])}"
                  + (f", review {spec['review']['reviewer']} -> {spec['review']['reviser']}" if spec["review"] else ""))
            return 0
        out = Path(a.out or spec["name"])
        files = generate(raw, out, a.force, a.overwrite_agents)
    except SpecError as exc:
        print(f"spec error: {exc}", file=sys.stderr)
        return 1
    print(f"generated '{spec['name']}' in {out} ({len(files)} files)")
    print("next:")
    print(f"  cd {out}")
    print("  python fleet.py selftest")
    print("  python fleet.py up --offline")
    print('  python fleet.py run "your task"')
    return 0


if __name__ == "__main__":
    sys.exit(main())
