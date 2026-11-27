---
name: a2a-mcp-fleet-builder
description: Generate a complete, working multi-agent system from a plain-language description ("one agent researches, one writes, one checks") - a coordinator plus worker agents that talk over A2A 1.0 (JSON-RPC, Agent Cards) and use tools through MCP (HTTP or stdio servers), with task keys, SQLite memory, crash-safe resume, a review loop, an offline fake world, a CLI and an end-to-end test suite. Pure Python standard library, no SDK installs. Use when the user wants to build, scaffold or prototype a multi-agent system, an A2A agent, an agent crew/team/fleet, agents that use MCP tools, or wants to learn how A2A and MCP fit together.
summary: Describe your agent team in one sentence and get a working A2A + MCP multi-agent project - coordinator, worker agents with Agent Cards, MCP tools, review loop, SQLite memory, crash-safe resume, offline mode and tests. Standard library only; verified against the official A2A and MCP SDKs.
version: 1.0.0
tags:
  [
    a2a,
    mcp,
    multi-agent,
    agents,
    agent-to-agent,
    model-context-protocol,
    python,
    scaffolding,
    llm-agents,
  ]
keywords:
  [
    A2A protocol,
    Agent2Agent,
    MCP server,
    multi-agent system,
    agent crew,
    coordinator agent,
    Agent Card,
    JSON-RPC,
    crash recovery,
    agent framework,
  ]
use_cases:
  - Turn "a researcher, a writer and an editor" into a running multi-agent system in minutes
  - Learn A2A and MCP from a small, readable, working codebase with tests
  - Prototype an agent team that uses real MCP tools (filesystem, APIs) with crash-safe jobs
docs_url: https://github.com/muhammadwaqas1564/a2a-mcp-fleet-builder
---

# A2A + MCP Fleet Builder

`scripts/fleetgen.py` turns a small JSON spec into a complete project: a coordinator and 1-10
worker agents that talk over **A2A 1.0** and call tools through **MCP**. It also generates task
keys, a SQLite journal (crash-safe resume), an optional review loop, an offline fake world, a
`fleet.py` CLI and an end-to-end test suite. The generator only writes files, and the generated
project uses only the Python standard library (3.9+).

## Ground rules

- **Never ask for API keys in chat.** The user puts their key in the generated `.env` file
  themselves. Never print or read `.env`. `python fleet.py doctor` only reports whether a key is set.
- Generate into a **new folder** the user agrees on. Do not overwrite an existing project without
  asking (`--force` keeps edited `agents/*.py` files; `--overwrite-agents` replaces them).
- Do not start live mode or real MCP servers that act on the user's files or accounts without
  telling the user what they do. Offline mode is always safe.
- Report what the commands print. Never invent test results.

## Step 1: Design the fleet with the user

Turn the user's description into a spec. Read `references/spec-reference.md` for every field.
The essentials:

- **workers**: 2-5 agents is typical. Each needs an `id` (lowercase_underscore) and a `role`
  (one or two sentences: what it does, what it hands on). Give each a clear, single job.
- **pipeline**: the order in which the coordinator calls the agents.
- **review** (optional): a reviewer agent that approves or sends work back to a reviser agent
  (`max_rounds` 1-5). Use it when the user wants checking, QA or editing.
- **tools**: MCP tool names an agent may call. Offline, the built-in fake world provides `search`,
  `fetch`, `calculator`, `save_note` and `read_notes`, and a stand-in for any other tool name. For
  real tools, add an entry to `mcp_servers` (stdio command or HTTP URL); see the reference for examples.
- **llm**: defaults to Groq `openai/gpt-oss-120b` (reliable with tools; `openai/gpt-oss-20b` is faster but fails tool calls more often) with key variable `GROQ_API_KEY`. Any
  OpenAI-compatible API works (OpenAI, OpenRouter, a local Ollama at `http://localhost:11434/v1`).

Show the user a short design summary (agents, roles, order, review, tools) before generating.
If the request is vague, propose a design and ask one question. The examples in `examples/` are
good starting points: `research-crew`, `support-desk` and `code-review-crew`.

## Step 2: Generate

Write the spec to a file (for example `fleet-spec.json`). Then write `scripts/fleetgen.py`
**unchanged** to a temporary file (do not retype or shorten it) and run it with Python 3.9+:

```bash
python <temp>/fleetgen.py fleet-spec.json --validate          # fix any "spec error" and re-run
python <temp>/fleetgen.py fleet-spec.json --out <new-folder>
```

Other options: `--example research-crew` prints an example spec, and `--reference` prints the field
reference. The generator prints the number of files written and the next commands.

## Step 3: Verify (always)

```bash
cd <new-folder>
python fleet.py selftest
```

This must end with `SELFTEST PASS` (about 13 tests, under a minute). It starts the real agent
processes offline and checks:

- a full job through A2A, MCP tool calls and the review loop;
- Agent Card format;
- task-key idempotency;
- JSON-RPC errors;
- a worker crash mid-task, then resume with no repeated tool call;
- a coordinator crash, then resume;
- live mode against a mock LLM.

If a test fails, show the user the failing lines; the usual causes are busy ports or an old Python.

## Step 4: Show it working (offline)

```bash
python fleet.py up --offline
python fleet.py run "<a task that fits the fleet>"
python fleet.py show <job_id>
python fleet.py down
```

Offline answers come from a deterministic fake model and are marked `[offline fake answer]`. Say so,
and do not present them as real results.

## Step 5: Hand over

Tell the user how to go live:

1. Copy `.env.example` to `.env` and paste their key (they do this themselves).
2. `python fleet.py doctor`, then `python fleet.py up`, then `python fleet.py run "..."`.

Also explain how to customise it:

- `agents/<id>.py` holds each agent's `handle(task, ctx)` logic: plain Python.
- `ctx.llm()` and `ctx.call_tool()` are journaled, so they are never repeated after a crash.
- `fleet.json` holds roles, pipeline, review, model, ports and MCP servers. Run `fleet.py down` and
  then `up` after changing it.
- `python fleet.py tools` shows which MCP tools each agent can reach.
- `python fleet.py resume --last` continues an interrupted job.

The generated `README.md` explains all of this for the user.

## What the generated project contains

```
fleet.json        the spec (source of truth)          agents/<id>.py   one editable handler per agent
fleet.py          CLI: doctor selftest up run status jobs show resume cards tools logs down reset
fleetkit/         runtime: a2a.py (A2A 1.0 server+client)  mcp.py (MCP client: HTTP + stdio)
                  worker.py (agent process + journal)      coordinator.py (pipeline, review, resume)
                  llm.py (OpenAI-compatible + offline fake) fakeworld.py (offline MCP server)
                  store.py (SQLite) launcher.py (processes, Windows/macOS/Linux) spec.py config.py log.py
tests/test_fleet.py   end-to-end tests        README.md  .env.example  .gitignore
```

## Limitations

- A2A: SendMessage and GetTask (blocking). No streaming, no push notifications.
- MCP: tools only, initialize handshake (protocol up to 2025-11-25). Resources and prompts are not used.
- Agents listen on 127.0.0.1 without authentication (local development). Put a gateway in front
  before exposing them.
- Crash safety covers finished calls. A model or tool call that was in flight at the moment of a
  crash can run again.

Note for reviewers: `scripts/fleetgen.py` only writes text files into the output folder. It does
not start processes, read secrets or use the network. The generated project does those things only
when the user runs its CLI.
