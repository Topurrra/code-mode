# codemode-runtime

**Give any agent one tool — `execute(code)` — instead of dozens of schemas and round trips.**

The agent writes a short Python program. Your tools run behind a host-side policy gateway, intermediate data stays inside the sandbox, and only the final answer comes back.

- **Zero dependencies.** Python 3.9+, standard library only.
- **Any agent, any model.** Works as an MCP server (`codemode serve`) or from any CLI (`codemode run --json`).
- **Any backend.** Connects to MCP servers (`stdio`, streamable HTTP, SSE), OpenAPI 3.0/3.1 APIs, or plain CLI commands.
- **Fast & token-light.** Pre-warmed sandbox pool, HTTP/1.1 keep-alive, lazy large `state` loading, smart discovery, and compact result helpers.
- **Safe by design.** Credentials stay on the host; every call is checked against `deny` / `ask` / `allow`, logged to JSONL, and replayable without re-running side effects.

---

## Why Code Mode?

| | Traditional tool calling | `codemode-runtime` |
|---|---|---|
| **Context cost** | Every tool schema loaded up front | One small `execute` tool; schemas discovered on demand with `search()` / `describe()` |
| **Multi-step work** | 1 LLM round trip per tool call | 1 program chains calls, loops, and runs independent calls in `parallel()` |
| **Large payloads** | Raw tool JSON floods the prompt | Intermediate data stays in Python; use `pick()`, `table()`, `grep()`, `summarize()`, `diff()` |
| **Approvals** | Blocks the turn or skips checks | `ask` pauses cleanly; a human approves in a terminal and replay skips already-completed calls |

---

## 30-Second Quick Start

Run the built-in zero-config demo (no network, no API keys needed):

```bash
python main.py
```

Or try a few commands directly (use `python main.py ...` before `pip install .`, or `codemode ...` after):

```bash
codemode run "notes = tools.demo.list_notes(); len(notes)"        # 10
codemode run "tools.demo.create_note(title='Hi', body='There')"   # pauses for approval (exit 3)
codemode approve last                                             # human approves in terminal
codemode show last                                                # inspect the JSONL audit log
codemode verify last                                              # replay from log and verify
codemode bench                                                    # run local latency benchmark
```

---

## Using It in a Project

```bash
cd your-project
codemode init            # generates codemode.json from .mcp.json, checks servers, updates .gitignore
codemode doctor          # verifies config, sandbox, connectors, and policy
codemode instructions    # prints the prompt block for AGENTS.md / CLAUDE.md
```

### Option A — As an MCP Server (recommended)

Register `codemode serve` like any stdio MCP server. Your agent sees a single `execute` tool, and the runtime keeps connectors and a pre-warmed sandbox alive between turns:

```json
{
  "mcpServers": {
    "codemode": { "command": "codemode", "args": ["serve"] }
  }
}
```

### Option B — From the CLI (with optional fast daemon)

```bash
codemode run --json -f program.py            # one-shot CLI execution
codemode run --daemon --json -f program.py   # fast path: reuses warm servers & sandbox (auto idle-shutdown)
codemode daemon status                       # check or stop: codemode daemon stop
```

---

## Writing a Program

Programs are plain, synchronous Python (no `await`). The final top-level expression — or a top-level `return VALUE` — is returned to the model:

```python
notes = tools.demo.list_notes()
bodies = parallel([("demo.read_note", {"id": n["id"]}) for n in notes])

actions = [
    {"id": b["id"], "line": line[7:].strip()}
    for b in bodies
    for line in b["body"].splitlines()
    if line.startswith("ACTION:")
]

state["open_actions"] = actions
table(actions)   # compact {"cols": [...], "rows": [...]} — 2-4x fewer tokens than repeated keys
```

11 tool calls, 1 round trip, and ~4.7 KB of raw note bodies never enter the model's context.

### Sandbox Built-ins

| Helper | What it does |
|---|---|
| `tools.<ns>.<tool>(**args)` / `call("ns.tool", {...})` | Call a tool synchronously (`on_error="return"` returns `ToolError` instead of raising). |
| `parallel([...], on_error=...)` | Run independent calls concurrently; results return in list order. |
| `repeat("ns.tool", {...}, n=10)` | Run one call `n` times and return failures only. |
| `search(query="", namespace=None, describe=False)` | Find tools (`describe=True` includes param stubs & `lastResultShape` in one call). |
| `describe(target, compact=None)` | Inspect a tool, namespace, snippet, or pass a list `["ns.a", "ns.b"]` to batch-describe. |
| `pick(data, keys)` / `table(rows)` / `diff(a, b)` | Project fields, pack lists of dicts compactly, or diff values before returning. |
| `grep(text, pat)` / `head` / `tail` / `summarize` / `shape` | Slice and inspect long logs or unknown response shapes inside code. |
| `state`, `args`, `project_root` | Persistent session dict (large >8 KB keys load lazily on first read), caller args, project folder. |
| `step("name", fn)` / `run("snippet", **args)` | Record nondeterminism for deterministic replay; run saved host snippets. |
| `helpers.<module>.<fn>()` | Call your project's own Python helpers inside the sandbox. |

Full contract in [`docs/INTERFACE.md`](docs/INTERFACE.md).

---

## Configuration (`codemode.json`)

Connect MCP servers, local CLI commands, or any HTTP API with an OpenAPI 3.0/3.1 JSON spec:

```json
{
  "connectors": {
    "files":   { "type": "mcp-stdio", "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."] },
    "tracker": { "type": "openapi", "spec": "https://tracker.example.com/openapi.json",
                 "headers": { "Authorization": "Bearer ${TRACKER_TOKEN}" } },
    "ci":      { "type": "commands", "tools": { "test": { "command": ["pytest", "-q"] } } }
  },
  "policy": {
    "default": "ask",
    "allow": ["files.read_*", "files.list_*", "tracker.get_*", "ci.test"],
    "deny":  ["*.delete_*", { "tool": "files.write_file", "args": { "path": "*.env" } }]
  },
  "limits": { "timeout_s": 600, "call_timeouts": { "ci.test": 900 } }
}
```

- **OpenAPI tools** name the HTTP method first (`GET /issues/{id}` -> `tracker.get_issues_id`), so `tracker.get_*` allows all reads and `tracker.delete_*` blocks all deletes.
- **Secrets** use `${ENV_VAR}` syntax, stay on the host, are never sent to redirects, and are scrubbed from errors and logs.
- **Full config reference:** [`docs/ADOPTING.md`](docs/ADOPTING.md).

---

## Safety Model & Isolation

**What the gateway enforces:**
- The sandbox starts with a scrubbed environment and **no credentials**.
- Every inner call is policy-checked on the host (`deny` > `ask` > `allow`) at runtime with its real arguments.
- `ask` calls pause cleanly; only a human at a terminal can `approve` or `reject`. Programs and MCP tools cannot approve or edit policy/logs.
- Every pass writes an append-only audit log (`.codemode/executions/<id>.jsonl`) with per-call sequence numbers, timeouts, and size caps.

**Important boundary:** The default executor runs as a local child process under your OS user. For untrusted code, wrap the sandbox in a container via `executor.command` so tools become the only way out:

```json
{
  "executor": {
    "command": [
      "docker", "run", "--rm", "-i", "--network", "none", "--read-only",
      "python:3.12-alpine", "python", "-I", "-u", "-c", "{bootstrap}"
    ]
  }
}
```

---

## Outcomes & Exit Codes

Every surface (`serve`, `run --json`, `get`, `wait`) returns the same structured envelope:

```json
{"status": "completed", "executionId": "...", "result": "..."}
{"status": "paused",    "executionId": "...", "pending": [{"seq": 2, "tool": "...", "args": {}}]}
{"status": "error",     "executionId": "...", "error": {"type": "...", "message": "...", "hint": "..."}}
{"status": "running",   "executionId": "...", "progress": {}}
```

Exit codes: `0` completed · `1` failed/rejected · `2` usage/config error · `3` paused · `4` verify mismatch · `5` not found · `6` still running.

---

## Documentation & Tests

| Document | Purpose |
|---|---|
| [`docs/ADOPTING.md`](docs/ADOPTING.md) | Project setup, policy rules, long-running programs, helpers, OpenAPI |
| [`docs/INTERFACE.md`](docs/INTERFACE.md) | CLI commands, JSON fields, exit codes, and `execute` tool contract |
| [`docs/SERVER_AUTHORS.md`](docs/SERVER_AUTHORS.md) | Writing MCP tools that work cleanly in code mode |
| [`docs/DESIGN.md`](docs/DESIGN.md) | Architecture, principles, and design trade-offs |
| [`docs/VERIFICATION.md`](docs/VERIFICATION.md) | Test coverage, platforms, and what is intentionally out of scope |
| [`AGENTS.md`](AGENTS.md) | Contributor rules, module map, and test commands |

Run the full verification suite (demo + unit + isolated + end-to-end CLI + mutation check):

```bash
python tests/run_all.py
```

MIT License · [`LICENSE`](LICENSE)
