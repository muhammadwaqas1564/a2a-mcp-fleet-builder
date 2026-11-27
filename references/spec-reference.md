# fleet.json reference

```text
fleet.json reference (JSON). Required: name, description, workers[].id, workers[].role.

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

```

## Design tips

- Give each agent one job and a role that says what it hands on ("...list the facts with their
  source ids"). Later agents see earlier outputs under "Results from other agents".
- A reviewer must judge against something concrete: put the criteria in its role.
- Keep tools on the agents that gather information; writers and reviewers usually need none.
- Ports: 9101, 9102, ... by default (and 9200 for the fake world). Change them if they are taken.
- `instructions` adds extra rules to one agent without changing its role.

## Real MCP servers (examples)

Filesystem (needs Node.js; tools include `list_directory`, `read_text_file`, `search_files`):
```json
{"name": "files", "transport": "stdio", "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]}
```

Any streamable-HTTP MCP server with a token from `.env`:
```json
{"name": "remote", "transport": "http", "url": "https://example.com/mcp",
 "headers": {"Authorization": "Bearer ${REMOTE_TOKEN}"}}
```

Keep the fake world for offline tests by also listing
`{"name": "world", "transport": "http", "url": "http://127.0.0.1:9200/mcp", "fake": true}`.
In `--offline` mode every tool is always served by the fake world.

## Customising an agent (agents/<id>.py)

```python
def handle(task, ctx):
    facts = ctx.call_tool("search", {"query": task["input"]})        # journaled MCP call
    msg = ctx.llm([{"role": "system", "content": ctx.system_prompt()},
                   {"role": "user", "content": ctx.render_task() + "\n\n" + facts["text"]}])
    return {"text": msg["content"]}
```
Raise `fleetkit.worker.TaskFailed("reason")` to fail a task cleanly; the job pauses and
`python fleet.py resume <job>` retries it, replaying the calls that already finished.
