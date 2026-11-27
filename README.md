# A2A + MCP Fleet Builder

**Describe a team of AI agents and get a working multi-agent system.** One command turns a small
JSON spec into a complete project: a coordinator plus worker agents that talk over **A2A 1.0**
(JSON-RPC, Agent Cards) and use tools through **MCP**. Each project includes:

- **Agent Cards and A2A 1.0 JSON-RPC** (`SendMessage`, `GetTask`), compatible with the official `a2a-sdk`
- **MCP tools** over streamable HTTP or stdio (for example the official filesystem server via `npx`)
- **Task keys and a SQLite journal:** a crashed agent resumes without repeating finished model or tool calls
- **A review loop:** a reviewer agent approves work or sends it back
- **Offline mode:** a fake LLM plus a fake MCP world, so everything runs and is tested without keys
- **A CLI** (`up`, `run`, `status`, `resume`, `cards`, `tools`, `logs`, `down`...) and an **end-to-end test suite**

**Zero dependencies:** the generator and every generated project use only the Python standard
library (3.9+). They work on Windows, macOS and Linux.

```
you --run--> Coordinator --A2A--> Researcher -> Writer -> Editor
review loop: Editor sends work back to Writer (up to 2 revision rounds)
Researcher --MCP--> search, fetch, save_note
```

## Quick start

```bash
git clone https://github.com/muhammadwaqas1564/a2a-mcp-fleet-builder.git
cd a2a-mcp-fleet-builder
python scripts/fleetgen.py examples/research-crew.json --out ../research-crew
cd ../research-crew
python fleet.py selftest            # offline end-to-end tests, incl. crash-and-resume
python fleet.py up --offline        # no key needed
python fleet.py run "How are heat pumps changing home heating in Europe?"
python fleet.py down
```

Live mode with a real LLM:

```bash
cp .env.example .env                # paste your Groq key after GROQ_API_KEY= (never commit .env)
python fleet.py doctor
python fleet.py up
python fleet.py run "your task"
```

The default model is Groq `openai/gpt-oss-120b`. Any OpenAI-compatible API works (OpenAI, OpenRouter,
a local Ollama at `http://localhost:11434/v1`): set `llm` in `fleet.json`, or set the environment
variables `FLEET_LLM_BASE_URL` / `FLEET_LLM_MODEL`.

## Design your own fleet

```json
{
  "name": "blog-crew",
  "description": "An outliner plans a blog post and a writer writes it.",
  "workers": [
    {"id": "outliner", "role": "Plan a 5-section outline for the requested blog post.", "tools": ["search"]},
    {"id": "writer", "role": "Write the full post from the outline, about 600 words."}
  ]
}
```

```bash
python scripts/fleetgen.py my-fleet.json --validate
python scripts/fleetgen.py my-fleet.json --out ../my-fleet
python scripts/fleetgen.py --reference          # every field explained
python scripts/fleetgen.py --example support-desk
```

See [references/spec-reference.md](references/spec-reference.md) for design tips, real MCP servers
and custom agent code. Each agent is a plain Python file (`agents/<id>.py`) you can edit.

## Examples

| Example | Agents | Shows |
|---|---|---|
| [research-crew](examples/research-crew.json) | researcher, writer, editor | MCP tools, review loop |
| [support-desk](examples/support-desk.json) | triager, responder, QA | custom tool stand-ins, review loop |
| [code-review-crew](examples/code-review-crew.json) | reader, bug hunter, summarizer | real MCP filesystem server over stdio (`npx`) |

## How crash safety works

Every step has a task key (`job:step:agent`). The coordinator stores each step before sending it,
and each agent stores every model call and tool call in a journal before moving on. After a crash,
`python fleet.py resume --last` resends the same keys:
- finished steps return their stored results;
- an interrupted step replays its journaled calls instead of repeating them.

A side effect such as saving a note therefore happens once. The only exception is a call that was in
flight at the exact moment of the crash. The generated tests kill a worker and the coordinator
mid-job to prove it.

## Compatibility (verified)

| Check | Result |
|---|---|
| Official `a2a-sdk` 1.3 client -> generated agent (card, SendMessage, GetTask) | works |
| Generated client -> official `a2a-sdk` server | works |
| Official `mcp` 2.3 client -> built-in fake world | works |
| Generated MCP client -> official MCP server (streamable HTTP and stdio) | works |
| Generated MCP client -> `@modelcontextprotocol/server-filesystem` via `npx` | works |
| Live Groq `openai/gpt-oss-120b` / `gpt-oss-20b` (tool calling) | works; provider parse errors are retried |

## Repository layout

```
scripts/fleetgen.py   the generator (single file, built from src/)
src/runtime/          the runtime copied into every generated project (fleet.py, fleetkit/)
src/gen/              generator code and templates (agents, tests, README)
src/build.py          bundles src/ into scripts/fleetgen.py   (python src/build.py [--check])
examples/             example specs
references/           spec reference and design guide
tests/                generates every example and runs its test suite (CI on Windows/macOS/Linux)
SKILL.md              instructions for AI agents (Claude Code, Cursor, Codex... agent skill format)
```

To change the runtime, edit `src/`, run `python src/build.py`, then `python -m unittest discover -s tests`.

## Limits

- A2A: blocking `SendMessage` and `GetTask`. No streaming or push notifications.
- MCP: tools only, initialize handshake up to protocol 2025-11-25.
- Agents bind to 127.0.0.1 without authentication. Put a gateway in front before exposing them.

## License

MIT (c) 2026 Muhammad Waqas
