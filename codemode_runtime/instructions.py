# SPDX-License-Identifier: MIT
"""The instructions an agent needs to use code mode in a project.

``codemode instructions`` prints this block for a project to paste into the
file where it keeps instructions for its agents. It is written for any
project and any agent: it names no tool, no language, no layout and no
product. The one thing that varies is how the agent reaches the runtime, so
there are two forms: the command line (any agent that can run a command) and
the MCP tool (any MCP client).

It lives in code so that it is tested: every command it shows is one the
CLI has, and ``docs/ADOPTING.md`` carries the same text.
"""

from __future__ import annotations

from typing import Sequence, Tuple

_INSIDE = """\
### Inside a program

| Name | Use |
|---|---|
| `tools.<ns>.<tool>(**args)` | Call a tool (returns plain Python value). |
| `call("ns.tool", {...})` | Call by name. `on_error="return"` returns `ToolError` instead of raising. |
| `parallel([("ns.tool", {...}), ...])` | Run independent calls concurrently, in order. Takes `on_error="return"`. |
| `repeat("ns.tool", {...}, n=10)` | Run one call n times; return failures only. |
| `search("words", describe=False)` | Find tools (`describe=True` includes param stubs & result shape; `namespace="name"` filters one server). `.more` shows omitted count. |
| `describe("ns.tool")` / `describe([...])` | Signature, schema (`compact=True` omits raw schema), policy; pass a list to batch. |
| `shape(value)` | Keys and types without content. |
| `grep(text, pat)`, `head(text, n)`, `tail(text, n)`, `summarize(text)` | Filter long text inside the program. |
| `pick(data, keys)`, `table(rows)`, `diff(a, b)` | Project fields, pack tabular dicts compactly, or diff values before returning. |
| `state` | Dict persisted across programs in this session. |
| `args` | Caller inputs (`--arg` / `args`). |
| `project_root` | Project folder (`open(project_root + "/path")`, since sandbox cwd is empty). |
| `step("name", fn)` | Record nondeterministic values (time, random) for replay. |
| `helpers.<mod>.<fn>()` | Project helpers (`search()` lists them). |
| `ToolError` | Raised on failure/denial (`.kind`, `.message`, `.hint`). |

Rules:
- **One program per step**; put independent calls in `parallel(...)`.
- **Discover before calling:** use `search` and `describe`; if no output schema, inspect one sample with `shape(value)`.
- **Return only what you need:** last top-level expression (or trailing `if`/`with`/`try` branch, or top-level `return VALUE`) is the result; values inside loops are ignored. Keep `print()` short.
- **Handle errors & counts:** catch `ToolError` or use `on_error="return"`; trust `.more`, `total`, and `truncated: true`.
- **Cache fetched data in `state`** across turns.
"""

_APPROVALS = """\
### Approvals and denials

An `ask` call pauses (`status: paused`); nothing pending ran.
- Report what is pending and the command from `hint`; only a human at a terminal approves.
- Never approve it yourself, or edit policy, config, or the `{data}/` folder to bypass a pause or denial.
- `PolicyDenied` is final; tell the user which rule denied it.
- After approval, fetch the outcome via `executionId`.

### When not to use it
- Single trivial call: call directly. Plain file edits with no tool: use normal file tools.

### Care
- Stay inside the project folder; keep secrets in env vars, never in code or config.
"""

_CLI = """\
## Code mode

In this project you use code mode for every task that needs more than one
tool call. You write one short Python program per step. The program calls
the tools, filters and joins the results, and returns only what you need.
Tool output that the program does not return never enters your context.

### Run a program

Write the program to a file with your file tool, in `{work}/`, then
run it:

```text
{cmd} run --json -f {work}/<name>.py
```

The output is one JSON object. Its `status` is `completed` (read `result`),
`error` (read `error.type`, `error.message` and `error.hint`), `paused`
(read `pending`) or `running`. Exit codes: 0 completed, 1 failed, 2 usage or
config error, 3 paused, 5 not found, 6 still running.

- **Write the program with your file tool.** Never pass it through a shell
  heredoc, `-c` or `echo`: shells change backslashes, and `\\n` in a string
  becomes a real line break.
- **Pass inputs as arguments**, not by editing the program:
  `--arg name=value`, read in the program as `args["name"]`. A value that
  is valid JSON is read as JSON: `--arg n=40` gives the number 40,
  `--arg dry=false` the boolean `False`, `--arg l=[1,2]` a list. For text
  every time, pass `--arg-text dry=false`.
- `--check` compiles the program and looks up the tools it names, without
  running it.
- `--select result.count` prints one part of the outcome and nothing else.

{inside}
### Long programs

Your shell gives a command only so long (often two or three minutes). A
program that may run longer is started detached and waited for:

```text
{cmd} run --detach --json -f {work}/<name>.py     # returns the executionId at once
{cmd} wait <executionId> --until-done --json              # no time limit: start it as one background command
{cmd} wait <executionId> --timeout 100 --json             # or in steps: exit 6 and status "running" until it ends, repeat
{cmd} get <executionId> --json                            # where it is: calls done, the call in flight, output so far
{cmd} get <executionId> --select logs                     # only what it has printed so far
{cmd} cancel <executionId>                                # stop it
```

`--until-done` writes a short line to stderr now and then and the outcome to
stdout once, at the end. `wait` takes `--select` like `get`; repeat it for
several parts. `result` and `variables` do not exist until the program ends:
asking for them meanwhile returns the running outcome. `print()` in the
program what you want to see meanwhile.

If you lost the executionId: `wait last` or `get last` is your latest
execution (one that is still running too), and `{cmd} executions` lists the
recent ones. A file name from `executions/` (`ex_....jsonl`) works as an id.

### When a program fails

- Read `error.hint`. It says what to do next.
- A failed program keeps its top-level variables. `variables` in the
  outcome shows their shapes;
  `{cmd} get <executionId> --select variables.NAME` returns one.
- To continue after a fix without repeating the calls that worked:
  `{cmd} run --reuse <executionId> --json -f <the fixed program>`.

{approvals}"""

_MCP = """\
## Code mode

In this project you use code mode for every task that needs more than one
tool call: the `execute` tool. You write one short Python program per step.
The program calls the tools, filters and joins the results, and returns only
what you need. Tool output that the program does not return never enters
your context.

### Run a program

Call `execute` with `code`. The answer is one object. Its `status` is
`completed` (read `result`), `error` (read `error.type`, `error.message` and
`error.hint`), `paused` (read `pending`) or `running`.

- **Pass inputs as `args`**, an object the program reads as `args["name"]`,
  instead of writing them into the code.
- `"check": true` compiles the program and looks up the tools it names,
  without running it.

{inside}
### Long programs

A program that may run for minutes is started in the background and asked
about:

```text
execute {{"code": "...", "background": true}}            returns the executionId at once
execute {{"executionId": "...", "wait": 60}}             its outcome, or status "running" after 60 s: repeat
execute {{"executionId": "..."}}                         where it is: calls done, the call in flight, output so far
execute {{"executionId": "...", "cancel": true}}         stop it
```

### When a program fails

- Read `error.hint`. It says what to do next.
- A failed program keeps its top-level variables. `variables` in the
  outcome shows their shapes;
  `execute {{"executionId": "...", "select": "variables.NAME"}}` returns one.
- To continue after a fix without repeating the calls that worked:
  `execute {{"code": "<the fixed program>", "reuse": "<executionId>"}}`.

{approvals}"""


MAX_HELPERS_LISTED = 30


def helpers_section(functions: Sequence[Tuple[str, str]]) -> str:
    """The project's helper functions as a list for its agents: (signature,
    first line of the docstring) each. A helper nobody is told about is
    written again as a script. Past ``MAX_HELPERS_LISTED`` the list stops
    and says how many more there are and how to see them."""
    if not functions:
        return ""
    lines = ["- `%s`%s" % (signature, (": " + doc) if doc else "") for signature, doc in functions[:MAX_HELPERS_LISTED]]
    if len(functions) > MAX_HELPERS_LISTED:
        lines.append('- and %d more: `search(namespace="helpers")` lists them all.' % (len(functions) - MAX_HELPERS_LISTED))
    return (
        "\n### This project's helpers\n\nFunctions this project keeps for its programs. Use one before you write "
        "the same thing again; `describe(\"helpers.<module>.<function>\")` says more.\n\n%s\n" % "\n".join(lines)
    )


def instructions(
    command: str = "codemode", surface: str = "cli", work_dir: str = ".codemode-work", data_dir: str = ".codemode", guidance: str = "",
    helpers: Sequence[Tuple[str, str]] = (),
) -> str:
    """The block for an agent, for the command line (``cli``) or for an MCP
    client (``mcp``). ``command`` is how the CLI is started in this project,
    including ``--config`` and ``--home`` if it needs them. ``work_dir`` is
    the folder agents write their programs into and ``data_dir`` the folder
    they must leave alone: a project may keep either somewhere of its own.
    ``helpers`` lists the project's helper functions, when it has any.
    ``guidance`` is the project's own text; it goes last, under its own
    heading, so that what the project says is told apart from what holds
    everywhere."""
    approvals = _APPROVALS.format(data=str(data_dir).rstrip("/"))
    if surface == "mcp":
        text = _MCP.format(inside=_INSIDE, approvals=approvals)
    else:
        text = _CLI.format(cmd=command, work=str(work_dir).rstrip("/"), inside=_INSIDE, approvals=approvals)
    text += helpers_section(helpers)
    if guidance.strip():
        text += "\n### In this project\n\n%s\n" % guidance.strip()
    return text
