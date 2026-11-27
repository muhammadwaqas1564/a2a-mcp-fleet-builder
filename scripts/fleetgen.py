#!/usr/bin/env python3
"""fleetgen - A2A + MCP Fleet Builder.

Generates a complete, working multi-agent project from a small JSON spec: a coordinator plus
worker agents that talk over A2A 1.0 (JSON-RPC, Agent Cards) and use tools through MCP, with
task keys, a SQLite journal for crash-safe resume, an offline fake world, a CLI and tests.
The generated project uses only the Python standard library (3.9+).

  python fleetgen.py --example research-crew > fleet.json
  python fleetgen.py fleet.json --out my-fleet
  python fleetgen.py fleet.json --validate
  python fleetgen.py --reference

This script only writes files into the output folder. It does not run them or use the network.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from pathlib import Path

__version__ = "1.0.0"


# ============================================================================ spec validation
# (identical to fleetkit/spec.py inside the generated project)

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
TOOL_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
TOP_KEYS = {"name", "description", "objective", "workers", "pipeline", "review", "llm",
            "mcp_servers", "fakeworld_port", "coordinator", "version"}
WORKER_KEYS = {"id", "name", "role", "skill", "tools", "port", "instructions"}
DEFAULT_LLM = {"base_url": "https://api.groq.com/openai/v1", "model": "openai/gpt-oss-120b",
               "api_key_env": "GROQ_API_KEY", "max_steps": 6, "temperature": None, "timeout_s": 120}
FAKE_SERVER = {"name": "world", "transport": "http", "url": "http://127.0.0.1:{port}/mcp", "fake": True}


class SpecError(ValueError):
    """The fleet spec is invalid. The message says what to change."""


def _need(cond, msg):
    if not cond:
        raise SpecError(msg)


def _str(v, field, required=True, max_len=4000):
    if v is None and not required:
        return ""
    _need(isinstance(v, str) and v.strip(), f"'{field}' must be a non-empty string")
    _need(len(v) <= max_len, f"'{field}' is too long (max {max_len} characters)")
    return v.strip()


def validate_spec(raw: dict) -> dict:
    """Return a normalised copy of the spec with defaults filled in, or raise SpecError."""
    _need(isinstance(raw, dict), "the spec must be a JSON object")
    spec = copy.deepcopy(raw)
    unknown = sorted(set(spec) - TOP_KEYS)
    _need(not unknown, f"unknown top-level key(s): {', '.join(unknown)} (allowed: {', '.join(sorted(TOP_KEYS))})")

    spec["name"] = _str(spec.get("name"), "name", max_len=41)
    _need(SLUG_RE.match(spec["name"]), "'name' must be lowercase letters, digits and dashes, "
                                       "start with a letter, 2-41 characters (e.g. research-crew)")
    spec["description"] = _str(spec.get("description"), "description", max_len=1000)
    spec["objective"] = _str(spec.get("objective") or spec["description"], "objective", max_len=2000)
    spec["version"] = str(spec.get("version") or "1.0.0")

    workers = spec.get("workers")
    _need(isinstance(workers, list) and 1 <= len(workers) <= 10, "'workers' must be a list of 1 to 10 agents")
    seen_ids, seen_ports = set(), set()
    for i, w in enumerate(workers):
        _need(isinstance(w, dict), f"workers[{i}] must be an object")
        bad = sorted(set(w) - WORKER_KEYS)
        _need(not bad, f"workers[{i}] has unknown key(s): {', '.join(bad)} (allowed: {', '.join(sorted(WORKER_KEYS))})")
        wid = w.get("id")
        _need(isinstance(wid, str) and ID_RE.match(wid),
              f"workers[{i}].id must be lowercase letters, digits or _ and start with a letter (got {wid!r})")
        _need(wid not in seen_ids, f"duplicate worker id '{wid}'")
        _need(wid not in {"coordinator", "world", "fleetkit", "tests", "agents"}, f"worker id '{wid}' is reserved")
        seen_ids.add(wid)
        w["name"] = _str(w.get("name") or wid.replace("_", " ").title(), f"workers[{i}].name", max_len=60)
        w["role"] = _str(w.get("role"), f"workers[{i}].role (what this agent does)", max_len=2000)
        _need(len(w["role"]) >= 10, f"workers[{i}].role is too short: describe what the agent does")
        w["instructions"] = _str(w.get("instructions"), f"workers[{i}].instructions", required=False)
        skill = w.get("skill") or {}
        _need(isinstance(skill, dict), f"workers[{i}].skill must be an object")
        skill = {"id": skill.get("id") or wid, "name": skill.get("name") or w["name"],
                 "description": skill.get("description") or w["role"]}
        _need(ID_RE.match(skill["id"]), f"workers[{i}].skill.id must look like an id (e.g. 'research')")
        w["skill"] = skill
        tools = w.get("tools") or []
        _need(isinstance(tools, list) and all(isinstance(t, str) and TOOL_RE.match(t) for t in tools),
              f"workers[{i}].tools must be a list of tool names (letters, digits, _ . -)")
        _need(len(tools) == len(set(tools)), f"workers[{i}].tools has duplicates")
        w["tools"] = tools
        port = w.get("port", 9101 + i)
        _need(isinstance(port, int) and 1024 <= port <= 65000, f"workers[{i}].port must be 1024-65000")
        _need(port not in seen_ports, f"port {port} is used twice")
        seen_ports.add(port)
        w["port"] = port

    fw_port = spec.get("fakeworld_port", 9200)
    _need(isinstance(fw_port, int) and 1024 <= fw_port <= 65000, "'fakeworld_port' must be 1024-65000")
    _need(fw_port not in seen_ports, f"'fakeworld_port' {fw_port} clashes with a worker port")
    spec["fakeworld_port"] = fw_port

    ids = [w["id"] for w in workers]
    pipeline = spec.get("pipeline") or list(ids)
    _need(isinstance(pipeline, list) and 1 <= len(pipeline) <= 20, "'pipeline' must list 1-20 worker ids")
    for p in pipeline:
        _need(p in ids, f"pipeline step '{p}' is not a worker id (workers: {', '.join(ids)})")
    spec["pipeline"] = pipeline

    review = spec.get("review")
    if review:
        _need(isinstance(review, dict), "'review' must be an object")
        bad = sorted(set(review) - {"reviewer", "reviser", "max_rounds"})
        _need(not bad, f"'review' has unknown key(s): {', '.join(bad)}")
        rv, rs = review.get("reviewer"), review.get("reviser")
        _need(rv in ids and rs in ids and rv != rs, "'review.reviewer' and 'review.reviser' must be two different worker ids")
        _need(rv in pipeline and rs in pipeline, "the reviewer and the reviser must both be in the pipeline")
        _need(pipeline.index(rs) < pipeline.index(rv), "the reviser must come before the reviewer in the pipeline")
        rounds = review.get("max_rounds", 2)
        _need(isinstance(rounds, int) and 1 <= rounds <= 5, "'review.max_rounds' must be 1-5")
        spec["review"] = {"reviewer": rv, "reviser": rs, "max_rounds": rounds}
    else:
        spec["review"] = None

    llm = dict(DEFAULT_LLM)
    llm.update(spec.get("llm") or {})
    bad = sorted(set(llm) - set(DEFAULT_LLM))
    _need(not bad, f"'llm' has unknown key(s): {', '.join(bad)}")
    _need(isinstance(llm["base_url"], str) and re.match(r"^https?://", llm["base_url"]),
          "'llm.base_url' must start with http:// or https:// (an OpenAI-compatible API)")
    llm["base_url"] = llm["base_url"].rstrip("/")
    _need(isinstance(llm["model"], str) and llm["model"].strip(), "'llm.model' must be a model name")
    _need(isinstance(llm["api_key_env"], str) and ENV_RE.match(llm["api_key_env"]),
          "'llm.api_key_env' must be an environment variable NAME like GROQ_API_KEY (never the key itself)")
    _need(isinstance(llm["max_steps"], int) and 1 <= llm["max_steps"] <= 20, "'llm.max_steps' must be 1-20")
    _need(llm["temperature"] is None or (isinstance(llm["temperature"], (int, float)) and 0 <= llm["temperature"] <= 2),
          "'llm.temperature' must be 0-2, or left out to use the provider's default")
    _need(isinstance(llm["timeout_s"], (int, float)) and 5 <= llm["timeout_s"] <= 900, "'llm.timeout_s' must be 5-900")
    spec["llm"] = llm

    servers = spec.get("mcp_servers")
    if servers is None:
        servers = [dict(FAKE_SERVER, url=FAKE_SERVER["url"].format(port=fw_port))]
    _need(isinstance(servers, list) and len(servers) <= 10, "'mcp_servers' must be a list (max 10)")
    names = set()
    for i, s in enumerate(servers):
        _need(isinstance(s, dict), f"mcp_servers[{i}] must be an object")
        bad = sorted(set(s) - {"name", "transport", "url", "headers", "command", "env", "fake"})
        _need(not bad, f"mcp_servers[{i}] has unknown key(s): {', '.join(bad)}")
        _need(isinstance(s.get("name"), str) and ID_RE.match(s["name"]), f"mcp_servers[{i}].name must look like an id")
        _need(s["name"] not in names, f"duplicate MCP server name '{s['name']}'")
        names.add(s["name"])
        s["fake"] = bool(s.get("fake", False))
        tr = s.get("transport", "http")
        _need(tr in {"http", "stdio"}, f"mcp_servers[{i}].transport must be 'http' or 'stdio'")
        s["transport"] = tr
        if tr == "http":
            _need(isinstance(s.get("url"), str) and re.match(r"^https?://", s["url"]),
                  f"mcp_servers[{i}].url must be an http(s) URL (streamable HTTP endpoint, usually ending in /mcp)")
            hd = s.get("headers") or {}
            _need(isinstance(hd, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in hd.items()),
                  f"mcp_servers[{i}].headers must map strings to strings (use ${{ENV_VAR}} for secrets)")
            s["headers"] = hd
        else:
            cmd = s.get("command")
            _need(isinstance(cmd, list) and cmd and all(isinstance(c, str) and c for c in cmd),
                  f"mcp_servers[{i}].command must be a list like [\"npx\", \"-y\", \"@modelcontextprotocol/server-filesystem\", \".\"]")
            env = s.get("env") or {}
            _need(isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()),
                  f"mcp_servers[{i}].env must map strings to strings (use ${{ENV_VAR}} for secrets)")
            s["env"] = env
    spec["mcp_servers"] = servers

    coord = dict({"timeout_s": 600}, **(spec.get("coordinator") or {}))
    _need(set(coord) <= {"timeout_s"}, "'coordinator' only supports 'timeout_s'")
    _need(isinstance(coord["timeout_s"], (int, float)) and 10 <= coord["timeout_s"] <= 7200,
          "'coordinator.timeout_s' must be 10-7200")
    spec["coordinator"] = coord
    return spec


def review_role(spec: dict, worker_id: str) -> str:
    """'reviewer', 'reviser' or 'worker'."""
    rv = spec.get("review") or {}
    if rv.get("reviewer") == worker_id:
        return "reviewer"
    if rv.get("reviser") == worker_id:
        return "reviser"
    return "worker"


# ============================================================================ embedded runtime
RUNTIME_FILES = {
    'fleet.py': r'''#!/usr/bin/env python3
"""Command line for this multi-agent fleet (standard library only, Python 3.9+).

  python fleet.py doctor                  check setup
  python fleet.py selftest                offline tests incl. crash-and-resume (about 1 minute)
  python fleet.py up [--offline]          start the agents in the background
  python fleet.py run "your task"         run a job through the fleet (prints the answer)
  python fleet.py status                  processes, agents and recent jobs
  python fleet.py jobs | show <job_id>    job history and step-by-step detail
  python fleet.py resume <job_id|--last>  continue an interrupted job (nothing is repeated)
  python fleet.py cards | tools           Agent Cards / MCP tools per agent
  python fleet.py logs [-n 40] [--errors] recent events
  python fleet.py down                    stop the agents
  python fleet.py reset --yes             delete local job data (agents must be stopped)
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

if sys.version_info < (3, 9):
    sys.exit("Python 3.9 or newer is required.")

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from fleetkit import a2a, config, launcher  # noqa: E402
from fleetkit.log import say  # noqa: E402
from fleetkit.spec import SpecError  # noqa: E402

RUN = ROOT / "run"
STATE = RUN / "state.json"


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(st: dict) -> None:
    RUN.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(st, indent=2), encoding="utf-8")


def mode_data_dir(offline: bool) -> Path:
    return ROOT / "data" / ("offline" if offline else "live")


def use_state_env(st: dict) -> None:
    """Point this process at the data dir / mode of the running fleet."""
    import os
    offline = st.get("offline", False)
    os.environ["FLEET_DATA_DIR"] = str(mode_data_dir(offline))
    if offline:
        os.environ["FLEET_OFFLINE"] = "1"
    else:
        os.environ.pop("FLEET_OFFLINE", None)


def load_spec_or_exit() -> dict:
    try:
        return config.load_spec()
    except SpecError as exc:
        say(f"fleet.json problem: {exc}")
        raise SystemExit(2)


def running(st: dict) -> dict:
    return {n: p for n, p in (st.get("pids") or {}).items() if launcher.alive(p)}


# --------------------------------------------------------------------- commands
def cmd_doctor(a) -> int:
    ok = True
    say(f"[ok] Python {sys.version.split()[0]}")
    try:
        spec = config.load_spec()
        say(f"[ok] fleet.json valid: '{spec['name']}', {len(spec['workers'])} agent(s), "
            f"pipeline {' -> '.join(spec['pipeline'])}")
    except SpecError as exc:
        say(f"[!!] fleet.json: {exc}")
        return 1
    st = read_state()
    alive = running(st)
    for w in spec["workers"]:
        if w["id"] in alive:
            say(f"[ok] port {w['port']} used by this fleet's {w['id']}")
        elif launcher.port_busy(w["port"]):
            say(f"[!!] port {w['port']} ({w['id']}) is used by another program: change 'port' in fleet.json")
            ok = False
        else:
            say(f"[ok] port {w['port']} free for {w['id']}")
    import os
    key_env = spec["llm"]["api_key_env"]
    if os.environ.get(key_env):
        say(f"[ok] {key_env} is set (live mode can call {spec['llm']['model']})")
    else:
        say(f"[--] {key_env} not set: offline mode works; for live mode put it in .env")
    real = [s for s in spec["mcp_servers"] if not s.get("fake")]
    for s in real:
        if s["transport"] == "stdio":
            found = shutil.which(s["command"][0])
            say(f"[{'ok' if found else '!!'}] MCP '{s['name']}' (stdio): command '{s['command'][0]}' "
                f"{'found' if found else 'NOT found on PATH'}")
            ok = ok and bool(found)
        else:
            say(f"[--] MCP '{s['name']}' (http) at {s['url']} - checked when the agents start")
    if spec["uses_fakeworld"]:
        say(f"[ok] offline fake world MCP server on port {spec['fakeworld_port']}")
    return 0 if ok else 1


def cmd_selftest(a) -> int:
    args = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v" if a.verbose else "-q"]
    say("running offline tests (agents, A2A, MCP, review loop, crash-and-resume)...")
    r = subprocess.run(args, cwd=str(ROOT))
    say("SELFTEST PASS" if r.returncode == 0 else "SELFTEST FAIL")
    return r.returncode


def cmd_up(a) -> int:
    st = read_state()
    if running(st):
        say(f"already running ({', '.join(running(st))}). Use: python fleet.py down")
        return 1
    import os
    if a.offline:
        os.environ["FLEET_OFFLINE"] = "1"
    spec = load_spec_or_exit()
    busy = [f"{w['id']}:{w['port']}" for w in spec["workers"] if launcher.port_busy(w["port"])]
    if spec["uses_fakeworld"] and launcher.port_busy(spec["fakeworld_port"]):
        busy.append(f"fakeworld:{spec['fakeworld_port']}")
    if busy:
        say(f"ports in use: {', '.join(busy)}. Stop the other program or change the ports in fleet.json")
        return 1
    if not a.offline and not os.environ.get(spec["llm"]["api_key_env"]) and not \
            spec["llm"]["base_url"].startswith(("http://127.0.0.1", "http://localhost")):
        say(f"{spec['llm']['api_key_env']} is not set. Put it in .env, or try: python fleet.py up --offline")
        return 1
    data = mode_data_dir(a.offline)
    pids = launcher.start_fleet(spec, a.offline, data, RUN)
    write_state({"pids": pids, "offline": a.offline, "started": time.time()})
    problems = launcher.wait_ready(spec, pids, RUN)
    if problems:
        say("start-up failed:\n  " + "\n  ".join(problems))
        launcher.stop_all(pids)
        write_state({})
        return 1
    say(f"fleet '{spec['name']}' is up ({'OFFLINE: fake LLM + fake world' if a.offline else 'LIVE: ' + spec['llm']['model']})")
    for w in spec["workers"]:
        say(f"  {w['id']:<14} {w['url']}  skill={w['skill']['id']}  tools={','.join(w['tools']) or '-'}")
    if "fakeworld" in pids:
        say(f"  {'fakeworld':<14} http://127.0.0.1:{spec['fakeworld_port']}/mcp  (offline MCP tools)")
    say('next: python fleet.py run "your task"')
    return 0


def cmd_down(a) -> int:
    st = read_state()
    pids = st.get("pids") or {}
    if not running(st):
        say("nothing running")
        write_state({})
        return 0
    launcher.stop_all(pids)
    write_state({})
    say("stopped. Job memory is kept in data/.")
    return 0


def _coordinator(st):
    use_state_env(st)
    from fleetkit.coordinator import Coordinator
    return Coordinator(load_spec_or_exit())


def _print_job(job) -> None:
    final = json.loads(job["final_json"]) if job.get("final_json") else {}
    say(f"\n=== {job['job_id']}: {job['status']} ===")
    if final.get("approved") is not None:
        say(f"review: {'approved' if final['approved'] else 'NOT approved'} after "
            f"{final.get('revision_rounds', 0)} revision round(s)")
    if final.get("note"):
        say(f"NOTE: {final['note']}")
    say("\n" + (final.get("answer") or "(no answer)"))
    report = config.data_dir() / "jobs" / f"{job['job_id']}.md"
    if report.exists():
        say(f"\nreport: {report}")


def cmd_run(a) -> int:
    st = read_state()
    if not running(st):
        say("the fleet is not running. Start it first: python fleet.py up   (or: python fleet.py up --offline)")
        return 1
    from fleetkit.coordinator import FleetDown, JobPaused
    coord = _coordinator(st)
    try:
        job = coord.run(a.task)
    except FleetDown as exc:
        say(str(exc))
        return 1
    except JobPaused as exc:
        say(f"job paused: {exc}")
        return 1
    _print_job(job)
    return 0


def cmd_resume(a) -> int:
    st = read_state()
    if not running(st):
        say("the fleet is not running. Start it first: python fleet.py up")
        return 1
    from fleetkit.coordinator import FleetDown, JobPaused
    coord = _coordinator(st)
    job_id = a.job_id
    if a.last or not job_id:
        jobs = [j for j in coord.store.jobs(50) if j["status"] != "completed"]
        if not jobs:
            say("no unfinished job")
            return 0
        job_id = jobs[0]["job_id"]
    try:
        job = coord.resume(job_id)
    except (FleetDown, JobPaused) as exc:
        say(str(exc))
        return 1
    _print_job(job)
    return 0


def cmd_status(a) -> int:
    st = read_state()
    spec = load_spec_or_exit()
    alive = running(st)
    say(f"fleet '{spec['name']}' - {'running' if alive else 'stopped'}"
        + (f" ({'offline' if st.get('offline') else 'live'})" if alive else ""))
    for w in spec["workers"]:
        card = "-"
        if w["id"] in alive:
            try:
                c = launcher.get_json(w["url"] + a2a.CARD_PATH)
                card = f"A2A up ({c.get('name')}, skills: {', '.join(s['id'] for s in c.get('skills', []))})"
            except Exception:
                card = "A2A not answering"
        say(f"  {w['id']:<14} {'running' if w['id'] in alive else 'stopped':<8} {card}")
    if "fakeworld" in (st.get("pids") or {}):
        say(f"  {'fakeworld':<14} {'running' if 'fakeworld' in alive else 'stopped'}")
    use_state_env(st)
    from fleetkit.store import CoordinatorStore
    db = config.data_dir() / "coordinator.sqlite3"
    if db.exists():
        jobs = CoordinatorStore(db).jobs(5)
        if jobs:
            say("recent jobs:")
            for j in jobs:
                say(f"  {j['job_id']}  {j['status']:<10} {j['input'][:60]}")
    return 0


def cmd_jobs(a) -> int:
    use_state_env(read_state())
    from fleetkit.store import CoordinatorStore
    for j in CoordinatorStore(config.data_dir() / "coordinator.sqlite3").jobs(a.n):
        say(f"{j['job_id']}  {j['status']:<10} {time.strftime('%Y-%m-%d %H:%M', time.localtime(j['created']))}  "
            f"{j['input'][:70]}")
    return 0


def cmd_show(a) -> int:
    use_state_env(read_state())
    from fleetkit.store import CoordinatorStore
    store = CoordinatorStore(config.data_dir() / "coordinator.sqlite3")
    job = store.job(a.job_id)
    if not job:
        say(f"no job {a.job_id} (in {config.data_dir()})")
        return 1
    say(f"{job['job_id']}  status={job['status']}  input={job['input'][:100]}")
    if job.get("error"):
        say(f"last error: {job['error']}")
    for s in store.steps(a.job_id):
        out = json.loads(s["output_json"]) if s["output_json"] else {}
        extra = f" verdict={out.get('verdict')}" if isinstance(out, dict) and out.get("verdict") else ""
        say(f"  step {s['step_no']:<2} {s['worker']:<12} round={s['round']} {s['status']:<11}{extra}"
            + (f"  error={s['error'][:80]}" if s.get("error") else ""))
    if job["status"] == "completed":
        _print_job(job)
    return 0


def cmd_cards(a) -> int:
    spec = load_spec_or_exit()
    for w in spec["workers"]:
        try:
            card = launcher.get_json(w["url"] + a2a.CARD_PATH)
        except Exception:
            say(f"{w['id']}: not reachable at {w['url']} (python fleet.py up)")
            continue
        say(json.dumps(card, indent=2))
    return 0


def cmd_tools(a) -> int:
    st = read_state()
    use_state_env(st)
    spec = load_spec_or_exit()
    from fleetkit.mcp import MCPError, ToolBox
    box = ToolBox(spec["mcp_servers"], timeout=20)
    try:
        index = box.tools()
    except MCPError as exc:
        say(f"MCP problem: {exc}")
        return 1
    finally:
        box.close()
    say(f"MCP tools available: {', '.join(sorted(index)) or 'none'}")
    for w in spec["workers"]:
        missing = [t for t in w["tools"] if t not in index]
        say(f"  {w['id']:<14} uses {', '.join(w['tools']) or '-'}" + (f"   MISSING: {', '.join(missing)}" if missing else ""))
    return 0


def cmd_logs(a) -> int:
    use_state_env(read_state())
    path = config.data_dir() / "events.jsonl"
    if not path.exists():
        say("no events yet")
        return 0
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if a.errors and not any(k in e["kind"] for k in ("fail", "paused", "error", "diverged", "crash")):
            continue
        rest = " ".join(f"{k}={str(v)[:70]}" for k, v in e.items() if k not in ("t", "kind"))
        out.append(f"{time.strftime('%H:%M:%S', time.localtime(e['t']))} {e['kind']:<18} {rest}")
    for line in out[-a.n:]:
        say(line)
    return 0


def cmd_reset(a) -> int:
    if running(read_state()):
        say("stop the fleet first: python fleet.py down")
        return 1
    if not a.yes:
        say("this deletes data/ (all job history). Re-run with --yes to confirm")
        return 1
    shutil.rmtree(ROOT / "data", ignore_errors=True)
    shutil.rmtree(RUN, ignore_errors=True)
    say("data/ and run/ deleted")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fleet.py", description="Run and inspect this A2A + MCP agent fleet")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    p = sub.add_parser("selftest")
    p.add_argument("-v", "--verbose", action="store_true")
    p = sub.add_parser("up")
    p.add_argument("--offline", action="store_true", help="fake LLM + fake world: no keys, no internet")
    sub.add_parser("down")
    p = sub.add_parser("run")
    p.add_argument("task")
    p = sub.add_parser("resume")
    p.add_argument("job_id", nargs="?")
    p.add_argument("--last", action="store_true")
    sub.add_parser("status")
    p = sub.add_parser("jobs")
    p.add_argument("-n", type=int, default=20)
    p = sub.add_parser("show")
    p.add_argument("job_id")
    sub.add_parser("cards")
    sub.add_parser("tools")
    p = sub.add_parser("logs")
    p.add_argument("-n", type=int, default=40)
    p.add_argument("--errors", action="store_true")
    p = sub.add_parser("reset")
    p.add_argument("--yes", action="store_true")
    a = ap.parse_args(argv)
    return {"doctor": cmd_doctor, "selftest": cmd_selftest, "up": cmd_up, "down": cmd_down, "run": cmd_run,
            "resume": cmd_resume, "status": cmd_status, "jobs": cmd_jobs, "show": cmd_show, "cards": cmd_cards,
            "tools": cmd_tools, "logs": cmd_logs, "reset": cmd_reset}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
''',
    'fleetkit/__init__.py': r'''"""fleetkit: runtime for an A2A + MCP agent fleet (generated by A2A + MCP Fleet Builder). Standard library only."""
__version__ = "1.0.0"
''',
    'fleetkit/spec.py': r'''"""Fleet spec (fleet.json) validation and defaults. Standard library only.

The same code is used by the generator (fleetgen.py) and by the generated project, so a spec
that generates also runs.
"""
from __future__ import annotations

import copy
import re

SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
TOOL_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
TOP_KEYS = {"name", "description", "objective", "workers", "pipeline", "review", "llm",
            "mcp_servers", "fakeworld_port", "coordinator", "version"}
WORKER_KEYS = {"id", "name", "role", "skill", "tools", "port", "instructions"}
DEFAULT_LLM = {"base_url": "https://api.groq.com/openai/v1", "model": "openai/gpt-oss-120b",
               "api_key_env": "GROQ_API_KEY", "max_steps": 6, "temperature": None, "timeout_s": 120}
FAKE_SERVER = {"name": "world", "transport": "http", "url": "http://127.0.0.1:{port}/mcp", "fake": True}


class SpecError(ValueError):
    """The fleet spec is invalid. The message says what to change."""


def _need(cond, msg):
    if not cond:
        raise SpecError(msg)


def _str(v, field, required=True, max_len=4000):
    if v is None and not required:
        return ""
    _need(isinstance(v, str) and v.strip(), f"'{field}' must be a non-empty string")
    _need(len(v) <= max_len, f"'{field}' is too long (max {max_len} characters)")
    return v.strip()


def validate_spec(raw: dict) -> dict:
    """Return a normalised copy of the spec with defaults filled in, or raise SpecError."""
    _need(isinstance(raw, dict), "the spec must be a JSON object")
    spec = copy.deepcopy(raw)
    unknown = sorted(set(spec) - TOP_KEYS)
    _need(not unknown, f"unknown top-level key(s): {', '.join(unknown)} (allowed: {', '.join(sorted(TOP_KEYS))})")

    spec["name"] = _str(spec.get("name"), "name", max_len=41)
    _need(SLUG_RE.match(spec["name"]), "'name' must be lowercase letters, digits and dashes, "
                                       "start with a letter, 2-41 characters (e.g. research-crew)")
    spec["description"] = _str(spec.get("description"), "description", max_len=1000)
    spec["objective"] = _str(spec.get("objective") or spec["description"], "objective", max_len=2000)
    spec["version"] = str(spec.get("version") or "1.0.0")

    workers = spec.get("workers")
    _need(isinstance(workers, list) and 1 <= len(workers) <= 10, "'workers' must be a list of 1 to 10 agents")
    seen_ids, seen_ports = set(), set()
    for i, w in enumerate(workers):
        _need(isinstance(w, dict), f"workers[{i}] must be an object")
        bad = sorted(set(w) - WORKER_KEYS)
        _need(not bad, f"workers[{i}] has unknown key(s): {', '.join(bad)} (allowed: {', '.join(sorted(WORKER_KEYS))})")
        wid = w.get("id")
        _need(isinstance(wid, str) and ID_RE.match(wid),
              f"workers[{i}].id must be lowercase letters, digits or _ and start with a letter (got {wid!r})")
        _need(wid not in seen_ids, f"duplicate worker id '{wid}'")
        _need(wid not in {"coordinator", "world", "fleetkit", "tests", "agents"}, f"worker id '{wid}' is reserved")
        seen_ids.add(wid)
        w["name"] = _str(w.get("name") or wid.replace("_", " ").title(), f"workers[{i}].name", max_len=60)
        w["role"] = _str(w.get("role"), f"workers[{i}].role (what this agent does)", max_len=2000)
        _need(len(w["role"]) >= 10, f"workers[{i}].role is too short: describe what the agent does")
        w["instructions"] = _str(w.get("instructions"), f"workers[{i}].instructions", required=False)
        skill = w.get("skill") or {}
        _need(isinstance(skill, dict), f"workers[{i}].skill must be an object")
        skill = {"id": skill.get("id") or wid, "name": skill.get("name") or w["name"],
                 "description": skill.get("description") or w["role"]}
        _need(ID_RE.match(skill["id"]), f"workers[{i}].skill.id must look like an id (e.g. 'research')")
        w["skill"] = skill
        tools = w.get("tools") or []
        _need(isinstance(tools, list) and all(isinstance(t, str) and TOOL_RE.match(t) for t in tools),
              f"workers[{i}].tools must be a list of tool names (letters, digits, _ . -)")
        _need(len(tools) == len(set(tools)), f"workers[{i}].tools has duplicates")
        w["tools"] = tools
        port = w.get("port", 9101 + i)
        _need(isinstance(port, int) and 1024 <= port <= 65000, f"workers[{i}].port must be 1024-65000")
        _need(port not in seen_ports, f"port {port} is used twice")
        seen_ports.add(port)
        w["port"] = port

    fw_port = spec.get("fakeworld_port", 9200)
    _need(isinstance(fw_port, int) and 1024 <= fw_port <= 65000, "'fakeworld_port' must be 1024-65000")
    _need(fw_port not in seen_ports, f"'fakeworld_port' {fw_port} clashes with a worker port")
    spec["fakeworld_port"] = fw_port

    ids = [w["id"] for w in workers]
    pipeline = spec.get("pipeline") or list(ids)
    _need(isinstance(pipeline, list) and 1 <= len(pipeline) <= 20, "'pipeline' must list 1-20 worker ids")
    for p in pipeline:
        _need(p in ids, f"pipeline step '{p}' is not a worker id (workers: {', '.join(ids)})")
    spec["pipeline"] = pipeline

    review = spec.get("review")
    if review:
        _need(isinstance(review, dict), "'review' must be an object")
        bad = sorted(set(review) - {"reviewer", "reviser", "max_rounds"})
        _need(not bad, f"'review' has unknown key(s): {', '.join(bad)}")
        rv, rs = review.get("reviewer"), review.get("reviser")
        _need(rv in ids and rs in ids and rv != rs, "'review.reviewer' and 'review.reviser' must be two different worker ids")
        _need(rv in pipeline and rs in pipeline, "the reviewer and the reviser must both be in the pipeline")
        _need(pipeline.index(rs) < pipeline.index(rv), "the reviser must come before the reviewer in the pipeline")
        rounds = review.get("max_rounds", 2)
        _need(isinstance(rounds, int) and 1 <= rounds <= 5, "'review.max_rounds' must be 1-5")
        spec["review"] = {"reviewer": rv, "reviser": rs, "max_rounds": rounds}
    else:
        spec["review"] = None

    llm = dict(DEFAULT_LLM)
    llm.update(spec.get("llm") or {})
    bad = sorted(set(llm) - set(DEFAULT_LLM))
    _need(not bad, f"'llm' has unknown key(s): {', '.join(bad)}")
    _need(isinstance(llm["base_url"], str) and re.match(r"^https?://", llm["base_url"]),
          "'llm.base_url' must start with http:// or https:// (an OpenAI-compatible API)")
    llm["base_url"] = llm["base_url"].rstrip("/")
    _need(isinstance(llm["model"], str) and llm["model"].strip(), "'llm.model' must be a model name")
    _need(isinstance(llm["api_key_env"], str) and ENV_RE.match(llm["api_key_env"]),
          "'llm.api_key_env' must be an environment variable NAME like GROQ_API_KEY (never the key itself)")
    _need(isinstance(llm["max_steps"], int) and 1 <= llm["max_steps"] <= 20, "'llm.max_steps' must be 1-20")
    _need(llm["temperature"] is None or (isinstance(llm["temperature"], (int, float)) and 0 <= llm["temperature"] <= 2),
          "'llm.temperature' must be 0-2, or left out to use the provider's default")
    _need(isinstance(llm["timeout_s"], (int, float)) and 5 <= llm["timeout_s"] <= 900, "'llm.timeout_s' must be 5-900")
    spec["llm"] = llm

    servers = spec.get("mcp_servers")
    if servers is None:
        servers = [dict(FAKE_SERVER, url=FAKE_SERVER["url"].format(port=fw_port))]
    _need(isinstance(servers, list) and len(servers) <= 10, "'mcp_servers' must be a list (max 10)")
    names = set()
    for i, s in enumerate(servers):
        _need(isinstance(s, dict), f"mcp_servers[{i}] must be an object")
        bad = sorted(set(s) - {"name", "transport", "url", "headers", "command", "env", "fake"})
        _need(not bad, f"mcp_servers[{i}] has unknown key(s): {', '.join(bad)}")
        _need(isinstance(s.get("name"), str) and ID_RE.match(s["name"]), f"mcp_servers[{i}].name must look like an id")
        _need(s["name"] not in names, f"duplicate MCP server name '{s['name']}'")
        names.add(s["name"])
        s["fake"] = bool(s.get("fake", False))
        tr = s.get("transport", "http")
        _need(tr in {"http", "stdio"}, f"mcp_servers[{i}].transport must be 'http' or 'stdio'")
        s["transport"] = tr
        if tr == "http":
            _need(isinstance(s.get("url"), str) and re.match(r"^https?://", s["url"]),
                  f"mcp_servers[{i}].url must be an http(s) URL (streamable HTTP endpoint, usually ending in /mcp)")
            hd = s.get("headers") or {}
            _need(isinstance(hd, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in hd.items()),
                  f"mcp_servers[{i}].headers must map strings to strings (use ${{ENV_VAR}} for secrets)")
            s["headers"] = hd
        else:
            cmd = s.get("command")
            _need(isinstance(cmd, list) and cmd and all(isinstance(c, str) and c for c in cmd),
                  f"mcp_servers[{i}].command must be a list like [\"npx\", \"-y\", \"@modelcontextprotocol/server-filesystem\", \".\"]")
            env = s.get("env") or {}
            _need(isinstance(env, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()),
                  f"mcp_servers[{i}].env must map strings to strings (use ${{ENV_VAR}} for secrets)")
            s["env"] = env
    spec["mcp_servers"] = servers

    coord = dict({"timeout_s": 600}, **(spec.get("coordinator") or {}))
    _need(set(coord) <= {"timeout_s"}, "'coordinator' only supports 'timeout_s'")
    _need(isinstance(coord["timeout_s"], (int, float)) and 10 <= coord["timeout_s"] <= 7200,
          "'coordinator.timeout_s' must be 10-7200")
    spec["coordinator"] = coord
    return spec


def review_role(spec: dict, worker_id: str) -> str:
    """'reviewer', 'reviser' or 'worker'."""
    rv = spec.get("review") or {}
    if rv.get("reviewer") == worker_id:
        return "reviewer"
    if rv.get("reviser") == worker_id:
        return "reviser"
    return "worker"
''',
    'fleetkit/config.py': r'''"""Paths, .env loading and the validated spec for this fleet."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from fleetkit.spec import SpecError, validate_spec

ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDER = re.compile(r"^(paste|your|<|changeme|xxx)", re.I)
ENV_REF = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """KEY=VALUE lines from .env into os.environ (real environment variables win; placeholders skipped)."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        val = val.strip().strip("'\"")
        if key and val and not PLACEHOLDER.match(val) and key not in os.environ:
            os.environ[key] = val


def expand_env(value: str) -> str:
    """Replace ${NAME} with the environment variable (empty if unset)."""
    return ENV_REF.sub(lambda m: os.environ.get(m.group(1), ""), value)


def offline() -> bool:
    return os.environ.get("FLEET_OFFLINE") == "1"


def port_offset() -> int:
    try:
        return int(os.environ.get("FLEET_PORT_OFFSET", "0"))
    except ValueError:
        return 0


def data_dir() -> Path:
    d = Path(os.environ.get("FLEET_DATA_DIR") or (ROOT / "data"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def spec_path() -> Path:
    return Path(os.environ.get("FLEET_SPEC") or (ROOT / "fleet.json"))


def load_spec() -> dict:
    """The validated spec with runtime fields: worker['url'], fakeworld url, offline server swap."""
    load_dotenv()
    path = spec_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SpecError(f"{path} not found")
    except ValueError as exc:
        raise SpecError(f"{path} is not valid JSON: {exc}")
    spec = validate_spec(raw)
    if os.environ.get("FLEET_LLM_BASE_URL"):           # switch model/provider without editing fleet.json
        spec["llm"]["base_url"] = os.environ["FLEET_LLM_BASE_URL"].rstrip("/")
    if os.environ.get("FLEET_LLM_MODEL"):
        spec["llm"]["model"] = os.environ["FLEET_LLM_MODEL"]
    off = port_offset()
    for w in spec["workers"]:
        w["port"] += off
        w["url"] = f"http://127.0.0.1:{w['port']}"
    spec["fakeworld_port"] += off
    fake_url = f"http://127.0.0.1:{spec['fakeworld_port']}/mcp"
    servers = []
    for s in spec["mcp_servers"]:
        if s.get("fake"):
            s = dict(s, url=fake_url, transport="http", headers={})
        servers.append(s)
    if offline():
        # every tool is served by the offline fake world, whatever the real servers are
        servers = [{"name": "world", "transport": "http", "url": fake_url, "headers": {}, "fake": True}]
    spec["mcp_servers"] = servers
    spec["uses_fakeworld"] = any(s.get("fake") for s in servers)
    return spec


def worker(spec: dict, worker_id: str) -> dict:
    for w in spec["workers"]:
        if w["id"] == worker_id:
            return w
    raise SpecError(f"no worker '{worker_id}' in fleet.json")
''',
    'fleetkit/log.py': r'''"""Structured event log (data/events.jsonl) with secret redaction."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time

from fleetkit import config

_LOCK = threading.Lock()
SENSITIVE_KEYS = re.compile(r"(api_?key|authorization|password|passwd|secret|token|cookie|session_?id)", re.I)
SENSITIVE_VALUES = re.compile(r"(gsk_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9_\-]{10,}|Bearer\s+[A-Za-z0-9._\-]{8,})")


def redact(obj):
    if isinstance(obj, dict):
        return {k: ("[redacted]" if SENSITIVE_KEYS.search(str(k)) else redact(v)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v) for v in obj]
    if isinstance(obj, str):
        return SENSITIVE_VALUES.sub("[redacted]", obj)
    return obj


def event(kind: str, **fields) -> None:
    rec = redact({"t": round(time.time(), 3), "kind": kind, **fields})
    line = json.dumps(rec, ensure_ascii=False, default=str)
    with _LOCK:
        try:
            with open(config.data_dir() / "events.jsonl", "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass
    if os.environ.get("FLEET_QUIET") != "1":
        short = " ".join(f"{k}={str(v)[:80]}" for k, v in rec.items() if k not in {"t", "kind"})
        say(f"[{time.strftime('%H:%M:%S')}] {kind} {short}", err=True)


def say(msg: str, err: bool = False) -> None:
    """Print that never crashes (non-UTF-8 Windows consoles, closed pipes)."""
    stream = sys.stderr if err else sys.stdout
    try:
        print(msg, file=stream, flush=True)
    except UnicodeEncodeError:
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), file=stream, flush=True)
        except (OSError, ValueError):
            pass
    except (OSError, ValueError):
        pass
''',
    'fleetkit/store.py': r'''"""Durable memory in SQLite.

WorkerStore      - one per worker: tasks by task_key + a journal of every LLM call and tool call,
                   so a task interrupted by a crash replays its finished calls instead of repeating them.
CoordinatorStore - jobs and their steps, so an interrupted job resumes where it stopped.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path


class _DB:
    def __init__(self, path: Path, schema: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.conn().executescript(schema)

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(str(self.path), timeout=30, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")
            c.execute("PRAGMA busy_timeout=30000")
            self._local.c = c
        return c

    def close(self):
        c = getattr(self._local, "c", None)
        if c is not None:
            c.close()
            self._local.c = None

    def tx(self, sql_list):
        """Run several statements atomically."""
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            for sql, args in sql_list:
                c.execute(sql, args)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise

    def one(self, sql, args=()):
        r = self.conn().execute(sql, args).fetchone()
        return dict(r) if r else None

    def all(self, sql, args=()):
        return [dict(r) for r in self.conn().execute(sql, args).fetchall()]


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


class WorkerStore(_DB):
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS tasks (
        task_key TEXT PRIMARY KEY, a2a_task_id TEXT NOT NULL, context_id TEXT NOT NULL,
        status TEXT NOT NULL, input_json TEXT, result_json TEXT, error TEXT,
        attempts INTEGER NOT NULL DEFAULT 0, created REAL, updated REAL);
    CREATE UNIQUE INDEX IF NOT EXISTS tasks_by_id ON tasks(a2a_task_id);
    CREATE TABLE IF NOT EXISTS journal (
        task_key TEXT NOT NULL, seq INTEGER NOT NULL, kind TEXT NOT NULL,
        request_json TEXT NOT NULL, response_json TEXT NOT NULL, created REAL,
        PRIMARY KEY (task_key, seq));
    """

    def __init__(self, path):
        super().__init__(path, self.SCHEMA)

    def get(self, task_key):
        return self.one("SELECT * FROM tasks WHERE task_key=?", (task_key,))

    def by_id(self, a2a_task_id):
        return self.one("SELECT * FROM tasks WHERE a2a_task_id=?", (a2a_task_id,))

    def start(self, task_key, a2a_task_id, context_id, task_input) -> dict:
        """Create the task (or reopen an interrupted/failed one) and count the attempt."""
        now = time.time()
        self.tx([("INSERT INTO tasks(task_key,a2a_task_id,context_id,status,input_json,attempts,created,updated) "
                  "VALUES(?,?,?,?,?,0,?,?) ON CONFLICT(task_key) DO NOTHING",
                  (task_key, a2a_task_id, context_id, "working", _j(task_input), now, now)),
                 ("UPDATE tasks SET status='working', error=NULL, attempts=attempts+1, updated=? WHERE task_key=?",
                  (now, task_key))])
        return self.get(task_key)

    def finish(self, task_key, status, result=None, error=None):
        self.tx([("UPDATE tasks SET status=?, result_json=?, error=?, updated=? WHERE task_key=?",
                  (status, _j(result) if result is not None else None, error, time.time(), task_key))])

    def journal_get(self, task_key, seq):
        return self.one("SELECT * FROM journal WHERE task_key=? AND seq=?", (task_key, seq))

    def journal_put(self, task_key, seq, kind, request, response):
        self.tx([("INSERT OR REPLACE INTO journal(task_key,seq,kind,request_json,response_json,created) "
                  "VALUES(?,?,?,?,?,?)", (task_key, seq, kind, _j(request), _j(response), time.time()))])

    def journal_truncate(self, task_key, from_seq):
        self.tx([("DELETE FROM journal WHERE task_key=? AND seq>=?", (task_key, from_seq))])

    def journal_count(self, task_key):
        return self.one("SELECT COUNT(*) AS n FROM journal WHERE task_key=?", (task_key,))["n"]


class CoordinatorStore(_DB):
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY, input TEXT NOT NULL, status TEXT NOT NULL,
        final_json TEXT, error TEXT, created REAL, updated REAL);
    CREATE TABLE IF NOT EXISTS steps (
        job_id TEXT NOT NULL, step_no INTEGER NOT NULL, worker TEXT NOT NULL, round INTEGER NOT NULL,
        task_key TEXT NOT NULL UNIQUE, status TEXT NOT NULL, output_json TEXT, error TEXT,
        a2a_task_id TEXT, created REAL, updated REAL, PRIMARY KEY (job_id, step_no));
    """

    def __init__(self, path):
        super().__init__(path, self.SCHEMA)

    def create_job(self, job_id, text):
        now = time.time()
        self.tx([("INSERT INTO jobs(job_id,input,status,created,updated) VALUES(?,?,?,?,?)",
                  (job_id, text, "running", now, now))])

    def job(self, job_id):
        return self.one("SELECT * FROM jobs WHERE job_id=?", (job_id,))

    def jobs(self, limit=20):
        return self.all("SELECT * FROM jobs ORDER BY created DESC LIMIT ?", (limit,))

    def set_job(self, job_id, status, final=None, error=None):
        self.tx([("UPDATE jobs SET status=?, final_json=COALESCE(?, final_json), error=?, updated=? WHERE job_id=?",
                  (status, _j(final) if final is not None else None, error, time.time(), job_id))])

    def steps(self, job_id):
        return self.all("SELECT * FROM steps WHERE job_id=? ORDER BY step_no", (job_id,))

    def add_step(self, job_id, step_no, worker, rnd, task_key):
        now = time.time()
        self.tx([("INSERT OR IGNORE INTO steps(job_id,step_no,worker,round,task_key,status,created,updated) "
                  "VALUES(?,?,?,?,?,?,?,?)", (job_id, step_no, worker, rnd, task_key, "pending", now, now))])

    def update_step(self, job_id, step_no, status, output=None, error=None, a2a_task_id=None):
        self.tx([("UPDATE steps SET status=?, output_json=COALESCE(?, output_json), error=?, "
                  "a2a_task_id=COALESCE(?, a2a_task_id), updated=? WHERE job_id=? AND step_no=?",
                  (status, _j(output) if output is not None else None, error, a2a_task_id, time.time(),
                   job_id, step_no))])
''',
    'fleetkit/a2a.py': r'''"""A2A protocol 1.0, JSON-RPC binding. Standard library only.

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
''',
    'fleetkit/mcp.py': r'''"""MCP client, standard library only.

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
''',
    'fleetkit/llm.py': r'''"""LLM access: any OpenAI-compatible chat-completions API (Groq, OpenAI, OpenRouter, Ollama, vLLM...)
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
''',
    'fleetkit/fakeworld.py': r'''"""Offline 'fake world': a small MCP server (streamable HTTP, standard library only).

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
''',
    'fleetkit/worker.py': r'''"""A worker agent process.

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
''',
    'fleetkit/coordinator.py': r'''"""The coordinator: runs a job through the fleet over A2A.

- discovers every worker through its Agent Card and checks it offers the expected skill
- follows the pipeline in fleet.json, including the review loop (reviewer -> reviser -> reviewer)
- gives every step a stable task_key (job:step:worker) and stores it before sending, so a job
  interrupted at any point resumes where it stopped and no worker ever runs the same step twice
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime

from fleetkit import a2a, config
from fleetkit.log import event
from fleetkit.store import CoordinatorStore


class FleetDown(Exception):
    pass


class JobPaused(Exception):
    """The job stopped part-way (a worker was unreachable or a step failed). `resume` continues it."""


class _Next(Exception):
    pass


def output_text(out) -> str:
    if out is None:
        return ""
    if isinstance(out, dict):
        if isinstance(out.get("text"), str):
            return out["text"]
        return json.dumps(out, ensure_ascii=False)
    return str(out)


def plan_next(spec: dict, steps: list):
    """Pure planning: given the completed steps (in order), return the next (worker, round) or None
    when the job is done. The same steps always give the same answer, which makes resume exact."""
    review = spec.get("review")
    it = iter(steps)

    def take(worker, rnd):
        s = next(it, None)
        if s is None:
            raise _Next((worker, rnd))
        if s["worker"] != worker:
            raise RuntimeError(f"stored step {s['step_no']} is for '{s['worker']}' but the plan expects '{worker}' "
                               "(did fleet.json change during this job? start a new job)")
        return json.loads(s["output_json"]) if s.get("output_json") else None

    try:
        for wid in spec["pipeline"]:
            if review and wid == review["reviewer"]:
                rnd = 0
                out = take(wid, 0)
                while _verdict(out) == "revise" and rnd < review["max_rounds"]:
                    rnd += 1
                    take(review["reviser"], rnd)
                    out = take(wid, rnd)
            else:
                take(wid, 0)
        return None
    except _Next as n:
        return n.args[0]


def _verdict(out) -> str:
    v = str((out or {}).get("verdict", "")).lower() if isinstance(out, dict) else ""
    return v if v in ("approve", "revise") else "revise"


class Coordinator:
    def __init__(self, spec: dict):
        self.spec = spec
        self.store = CoordinatorStore(config.data_dir() / "coordinator.sqlite3")
        timeout = spec["coordinator"]["timeout_s"]
        self.clients = {w["id"]: a2a.A2AClient(w["url"], timeout) for w in spec["workers"]}
        self.timeout = timeout
        exit_after = os.environ.get("FLEET_COORD_EXIT_AFTER", "")
        self._exit_after = int(exit_after) if exit_after.isdigit() else None

    # ------------------------------------------------------------------ discovery
    def discover(self) -> dict:
        cards, down = {}, []
        for w in self.spec["workers"]:
            try:
                card = self.clients[w["id"]].card()
            except a2a.A2AUnavailable as exc:
                down.append(f"{w['id']} ({exc})")
                continue
            skills = {s.get("id") for s in card.get("skills") or []}
            if w["skill"]["id"] not in skills:
                raise FleetDown(f"agent at {w['url']} does not offer skill '{w['skill']['id']}' "
                                f"(it offers {', '.join(sorted(s for s in skills if s)) or 'nothing'}); "
                                "another program may be using that port")
            cards[w["id"]] = card
        if down:
            raise FleetDown("worker(s) not reachable: " + "; ".join(down) + ". Start them with: python fleet.py up")
        return cards

    # ------------------------------------------------------------------ jobs
    def new_job(self, text: str) -> str:
        job_id = datetime.now().strftime("job-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        self.store.create_job(job_id, text)
        event("job.created", job_id=job_id, input=text[:200])
        return job_id

    def run(self, text: str) -> dict:
        self.discover()
        return self.drive(self.new_job(text))

    def resume(self, job_id: str) -> dict:
        job = self.store.job(job_id)
        if not job:
            raise JobPaused(f"no job {job_id}")
        if job["status"] == "completed":
            return job
        self.discover()
        self.store.set_job(job_id, "running")
        event("job.resumed", job_id=job_id)
        return self.drive(job_id)

    def drive(self, job_id: str) -> dict:
        job = self.store.job(job_id)
        while True:
            steps = self.store.steps(job_id)
            open_step = next((s for s in steps if s["status"] != "completed"), None)
            if open_step:
                self._execute(job, open_step, steps)
                continue
            nxt = plan_next(self.spec, steps)
            if nxt is None:
                return self._finish(job, steps)
            worker, rnd = nxt
            step_no = len(steps) + 1
            self.store.add_step(job_id, step_no, worker, rnd, f"{job_id}:{step_no}:{worker}")

    def _payload(self, job, step, steps) -> dict:
        previous, feedback = {}, None
        for s in steps:
            if s["step_no"] >= step["step_no"] or s["status"] != "completed":
                continue
            out = json.loads(s["output_json"]) if s["output_json"] else None
            previous[s["worker"]] = output_text(out)
            review = self.spec.get("review")
            if review and s["worker"] == review["reviewer"]:
                feedback = (out or {}).get("feedback") if isinstance(out, dict) else None
        review = self.spec.get("review")
        if not (review and step["worker"] == review["reviser"] and step["round"] > 0):
            feedback = None
        if review and step["worker"] == review["reviewer"]:
            previous.pop(review["reviewer"], None)   # the reviewer judges the latest draft, not its own past notes
        return {"task_key": step["task_key"], "job_id": job["job_id"], "step": step["step_no"],
                "round": step["round"], "input": job["input"], "objective": self.spec["objective"],
                "previous": previous, "feedback": feedback}

    def _execute(self, job, step, steps):
        payload = self._payload(job, step, steps)
        client = self.clients[step["worker"]]
        self.store.update_step(job["job_id"], step["step_no"], "sent")
        event("a2a.task_sent", job_id=job["job_id"], step=step["step_no"], worker=step["worker"],
              round=step["round"], task_key=step["task_key"])
        try:
            task = client.send(payload, summary=f"{step['worker']}: step {step['step_no']} of {job['job_id']}")
            state = (task.get("status") or {}).get("state")
            deadline = time.time() + self.timeout
            while state not in a2a.TERMINAL:
                if time.time() > deadline:
                    raise a2a.A2AUnavailable("timed out waiting for the task")
                time.sleep(1.0)
                task = client.get_task(task["id"])
                state = (task.get("status") or {}).get("state")
        except (a2a.A2AUnavailable, a2a.A2AError) as exc:
            self.store.update_step(job["job_id"], step["step_no"], "interrupted", error=str(exc)[:500])
            self.store.set_job(job["job_id"], "paused", error=f"{step['worker']}: {exc}")
            event("job.paused", job_id=job["job_id"], step=step["step_no"], worker=step["worker"], error=str(exc)[:300])
            raise JobPaused(f"step {step['step_no']} ({step['worker']}) could not finish: {exc}. "
                            f"Fix the cause (python fleet.py status), then: python fleet.py resume {job['job_id']}")
        if state != a2a.COMPLETED:
            err = a2a.status_text(task) or state
            self.store.update_step(job["job_id"], step["step_no"], "failed", error=err[:1000],
                                   a2a_task_id=task.get("id"))
            self.store.set_job(job["job_id"], "paused", error=f"{step['worker']}: {err[:300]}")
            event("job.paused", job_id=job["job_id"], step=step["step_no"], worker=step["worker"], error=err[:300])
            raise JobPaused(f"step {step['step_no']} ({step['worker']}) failed: {err[:300]}. "
                            f"Fix the cause, then: python fleet.py resume {job['job_id']}")
        out = a2a.result_of(task)
        self.store.update_step(job["job_id"], step["step_no"], "completed", output=out, a2a_task_id=task.get("id"))
        event("step.completed", job_id=job["job_id"], step=step["step_no"], worker=step["worker"],
              round=step["round"], verdict=(out or {}).get("verdict") if isinstance(out, dict) else None,
              note=a2a.status_text(task))
        if self._exit_after is not None:
            done = sum(1 for s in self.store.steps(job["job_id"]) if s["status"] == "completed")
            marker = config.data_dir() / f"coord-exit-{self._exit_after}.done"
            if done == self._exit_after and not marker.exists():
                marker.write_text("exited once", encoding="utf-8")
                event("test.coordinator_exit", job_id=job["job_id"], after_steps=done)
                os._exit(18)

    def _finish(self, job, steps) -> dict:
        review = self.spec.get("review")
        outputs = [(s["worker"], json.loads(s["output_json"]) if s["output_json"] else None) for s in steps]
        approved, rounds = None, 0
        if review:
            last_review = [o for w, o in outputs if w == review["reviewer"]]
            approved = bool(last_review) and _verdict(last_review[-1]) == "approve"
            rounds = sum(1 for w, _ in outputs if w == review["reviser"]) - 1
        answer_from = [w for w in self.spec["pipeline"] if not (review and w == review["reviewer"])]
        final_worker = answer_from[-1] if answer_from else outputs[-1][0]
        answer = next((output_text(o) for w, o in reversed(outputs) if w == final_worker), "")
        final = {"answer": answer, "answered_by": final_worker, "approved": approved,
                 "revision_rounds": max(rounds, 0), "steps": len(steps)}
        if any(w["tools"] for w in self.spec["workers"]) and any(s.get("fake") for s in self.spec["mcp_servers"]):
            final["note"] = ("Tool results came from the built-in demo world (sample data, not real sources). "
                             "Facts in this answer are not verified; add real MCP servers in fleet.json for real data.")
        self.store.set_job(job["job_id"], "completed", final=final)
        report = write_report(self.spec, self.store.job(job["job_id"]), self.store.steps(job["job_id"]))
        event("job.completed", job_id=job["job_id"], steps=len(steps), approved=approved, report=str(report))
        return self.store.job(job["job_id"])


def write_report(spec, job, steps):
    final = json.loads(job["final_json"]) if job.get("final_json") else {}
    lines = [f"# {spec['name']}: {job['job_id']}", "", f"**Input:** {job['input']}", "",
             f"**Status:** {job['status']}" + (f" - review: {'approved' if final.get('approved') else 'not approved'} "
                                                f"after {final.get('revision_rounds', 0)} revision round(s)"
                                                if final.get("approved") is not None else ""), "",
             "## Answer", "", (f"> **Note:** {final['note']}\n" if final.get("note") else ""),
             final.get("answer", ""), "", "## Steps", "",
             "| # | Agent | Round | Status | Result |", "|---|---|---|---|---|"]
    for s in steps:
        out = json.loads(s["output_json"]) if s["output_json"] else None
        summary = output_text(out).replace("\n", " ").replace("|", "/")[:100]
        if isinstance(out, dict) and out.get("verdict"):
            summary = f"verdict: {out['verdict']} - {str(out.get('feedback', ''))[:80]}"
        lines.append(f"| {s['step_no']} | {s['worker']} | {s['round']} | {s['status']} | {summary} |")
    path = config.data_dir() / "jobs" / f"{job['job_id']}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
''',
    'fleetkit/launcher.py': r'''"""Start, check and stop the fleet's background processes (Windows, macOS, Linux)."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from fleetkit import config

IS_WIN = sys.platform == "win32"
_CHILDREN = []


def port_busy(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def alive(pid) -> bool:
    if not pid:
        return False
    if IS_WIN:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))      # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259             # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                                   # reap our own finished children
        done, _ = os.waitpid(int(pid), os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


def kill(pid, force: bool = True) -> None:
    if not alive(pid):
        return
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        return
    try:
        os.killpg(int(pid), signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def child_env(offline: bool, data_dir: Path, extra: dict = None) -> dict:
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    env["PYTHONPATH"] = str(config.ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["FLEET_DATA_DIR"] = str(data_dir)
    env.pop("FLEET_OFFLINE", None)
    if offline:
        env["FLEET_OFFLINE"] = "1"
    env.update(extra or {})
    return env


def spawn(name: str, module_args: list, env: dict, log_dir: Path) -> int:
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / f"{name}.log", "a", encoding="utf-8")
    kw = {}
    if IS_WIN:
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kw["start_new_session"] = True
    try:
        p = subprocess.Popen([sys.executable, "-m", *module_args], cwd=str(config.ROOT), env=env,
                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **kw)
    finally:
        log.close()            # the child keeps its own handle
    _CHILDREN.append(p)        # keep a reference: the process outlives this call
    return p.pid


def get_json(url: str, timeout: float = 2):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def start_fleet(spec: dict, offline: bool, data_dir: Path, log_dir: Path, extra_env: dict = None,
                only: list = None) -> dict:
    """Start the fake world (if used) and the workers. Returns {name: pid}. Does not wait."""
    env = child_env(offline, data_dir, extra_env)
    pids = {}
    if spec["uses_fakeworld"] and (only is None or "fakeworld" in only):
        pids["fakeworld"] = spawn("fakeworld", ["fleetkit.fakeworld"], env, log_dir)
    for w in spec["workers"]:
        if only is None or w["id"] in only:
            pids[w["id"]] = spawn(w["id"], ["fleetkit.worker", w["id"]], env, log_dir)
    return pids


def wait_ready(spec: dict, pids: dict, log_dir: Path, timeout: float = 60) -> list:
    """Wait until every started process answers. Returns a list of problems (empty = all ready)."""
    targets = {}
    if "fakeworld" in pids:
        targets["fakeworld"] = f"http://127.0.0.1:{spec['fakeworld_port']}/health"
    for w in spec["workers"]:
        if w["id"] in pids:
            targets[w["id"]] = w["url"] + "/.well-known/agent-card.json"
    pending = dict(targets)
    deadline = time.time() + timeout
    while pending and time.time() < deadline:
        for name, url in list(pending.items()):
            if not alive(pids.get(name)):
                log = log_dir / f"{name}.log"
                tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-8:] if log.exists() else []
                return [f"{name} exited during start-up. Last log lines:\n    " + "\n    ".join(tail)]
            try:
                get_json(url, 1)
                pending.pop(name)
            except Exception:
                pass
        time.sleep(0.3)
    return [f"{n} did not answer at {u} within {timeout}s" for n, u in pending.items()]


def stop_all(pids: dict) -> None:
    for pid in pids.values():
        kill(pid, force=False)
    deadline = time.time() + 5
    while time.time() < deadline and any(alive(p) for p in pids.values()):
        time.sleep(0.2)
    for pid in pids.values():
        kill(pid, force=True)
    for p in list(_CHILDREN):
        if p.pid in pids.values():
            try:
                p.wait(timeout=5)
            except Exception:
                pass
            _CHILDREN.remove(p)
''',
}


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
