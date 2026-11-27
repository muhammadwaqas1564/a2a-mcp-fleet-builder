"""Fleet spec (fleet.json) validation and defaults. Standard library only.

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
