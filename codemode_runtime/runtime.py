# SPDX-License-Identifier: MIT
"""The runtime: the public API every surface uses.

The CLI, the MCP server and the agent loop all call the same few methods
here, so they cannot drift apart: ``execute``, ``get``, ``approve``,
``reject``, ``verify``. Each returns a plain dict (the payload) whose
``status`` is one of ``completed``, ``paused``, ``error``, ``rejected`` or
``running``.

``approve`` and ``reject`` are reachable from the CLI only. They are not
sandbox functions and not MCP tools: an agent must not be able to approve its
own request.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import __version__, launcher
from .catalog import Catalog, ToolListCache
from .config import Config, concurrency_limit
from .connectors import build_connector
from .engine import Approver, Pass, PassOutcome, check_program
from .errors import BusyError, CodemodeError, ConfigError, NotFoundError, StateError, ToolFailure, UsageError
from .executor import SubprocessExecutor
from .helpers import describe_helpers, load_helpers
from .jsonutil import byte_len, canonical, lookup, sha256_hex
from .records import ExecutionStore, ExecutionView, format_ts, parse_ts
from .sessions import SessionStore, SnippetStore, check_session_name
from .textio import read_text
from .truncate import budget_result, columnarize, shape_of, truncate_text

_ARGS_PREVIEW_CHARS = 2000
# How long an execution may sit recorded with no process holding its lock
# before it counts as never started. Starting a worker takes well under this.
_START_GRACE_S = 20.0

_TOOL_DESCRIPTION = """\
Run a Python program that calls tools (one program per step, not one call per step).

Inside Python (synchronous, no await):
- tools.<ns>.<tool>(**kw) or call("ns.tool", {...}) -> plain value; on_error="return" returns ToolError instead of raising.
- parallel([("ns.tool", {...}), ...], on_error=...) runs independent calls concurrently, in order. repeat("ns.tool", {...}, n=10) returns failures only.
- search(q="", namespace=None, describe=False) finds tools; describe("ns.tool") or describe(["ns.a", ...]) shows schemas; shape(val) shows keys/types.
- grep(txt, pat), head(txt, n), tail(txt, n), summarize(txt), pick(data, keys), table(rows), diff(a, b) filter/shrink data inside code.
- state (persists across runs in session), args (caller inputs), project_root (open files via project_root + "/path"), step(name, fn) (records nondeterminism for replay), run("snippet", **args).
- print() -> logs; last top-level expression (or trailing if/with/try branch, or top-level return VAL) -> result. Filter & aggregate before returning.
- Uncaught ToolError ends execution.

Outcomes: {"status":"completed","result":...}, {"status":"error","error":...}, or {"status":"paused","pending":[...]} (needs human approval; poll later with {"executionId":"..."})."""


class Runtime:
    def __init__(self, config: Config, home: Path, agent: str = "anonymous") -> None:
        self.config = config
        self.home = Path(home)
        self.agent = agent
        self.limits = config.limits
        self.store = ExecutionStore(self.home)
        self.sessions = SessionStore(self.home)
        self.snippets = SnippetStore(self.home)
        frame_bytes = max(16 * 1024 * 1024, int(config.limits["max_value_bytes"]) * 2 + 1024 * 1024)
        self.executor = SubprocessExecutor(
            config.executor_command,
            config.executor_env_passthrough,
            warm_pool_size=config.executor_warm_pool_size,
            max_frame_bytes=frame_bytes,
        )
        self.surface = "cli"  # "mcp" when served over MCP: hints then name the tool, not a command
        self._catalog: Optional[Catalog] = None
        self._catalog_lock = threading.Lock()

    # -- wiring -----------------------------------------------------------

    @property
    def catalog(self) -> Catalog:
        """Built on first use: commands that only read the log start no
        connector and no MCP server."""
        with self._catalog_lock:  # two requests of an MCP client may arrive together
            return self._build_catalog()

    def _build_catalog(self) -> Catalog:
        if self._catalog is None:
            connectors = {
                name: build_connector(name, spec, self.home, float(self.limits["startup_timeout_s"]), self.config.path_base())
                for name, spec in self.config.connectors.items()
            }
            gates = {name: concurrency_limit(spec) for name, spec in self.config.connectors.items() if concurrency_limit(spec)}
            serial: Dict[str, List[str]] = {}
            for name, spec in self.config.connectors.items():
                names = list(spec.get("serial") or [])
                if spec.get("type") == "commands":
                    for tool_name, tool_spec in (spec.get("tools") or {}).items():
                        if tool_spec.get("serial") is True and tool_name not in names:
                            names.append(tool_name)
                if names:
                    serial[name] = names
            hint = ""
            if self.config.path is None:
                hint = (
                    "No codemode.json was found in this folder or above it, so the built-in demo config is in use. "
                    "Write one for this project with: %s" % launcher.command("init")
                )
            cache = ToolListCache(self.home / "cache", float(self.limits["catalog_cache_s"]))
            # A described tool must fit in one value with room to spare.
            schema_chars = min(60000, int(self.limits["max_value_bytes"]) * 3 // 5)
            self._catalog = Catalog(
                connectors, self.config.policy, self.snippets.list, gates, cache, hint, schema_chars,
                lambda: describe_helpers(self._current_helpers()), serial=serial,
            )
        return self._catalog

    # -- project helpers ---------------------------------------------------

    def _current_helpers(self) -> Dict[str, str]:
        """The project's helper modules as they are on disk now."""
        folder = self.config.helpers_dir
        if folder is None:
            return {}
        return load_helpers(folder, int(self.limits["max_value_bytes"]), self.config.path_base().looked_in(self.config.helpers))

    def helper_listing(self) -> List[Dict[str, Any]]:
        """What the project's helper modules hold, read and never run: each
        module with its public functions, their parameters and the first
        line of their docstrings."""
        return describe_helpers(self._current_helpers())

    def _keep_helpers(self, sources: Dict[str, str]) -> Optional[str]:
        """Store one set of helper sources under its hash and return the
        hash. An execution records the hash, not the sources: hundreds of
        executions with the same helpers share one file."""
        if not sources:
            return None
        text = canonical(sources)
        digest = sha256_hex(text)
        path = self.home / "helpers" / (digest + ".json")
        if not path.is_file():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name("%s.%d.tmp" % (path.name, os.getpid()))
            tmp.write_text(text, encoding="ascii")
            os.replace(tmp, path)
        return digest

    def _helpers_of(self, start: Dict[str, Any]) -> Dict[str, str]:
        """The helpers an execution started with. A resumed pass and a
        replay run these, whatever the project's files say by now: the
        program must see the same code both times."""
        digest = start.get("helpers_sha256")
        if not digest:
            return {}
        try:
            return json.loads((self.home / "helpers" / (str(digest) + ".json")).read_text(encoding="ascii"))
        except (OSError, ValueError):
            raise StateError(
                "the helper modules execution %s started with are no longer in the data folder" % start.get("id"),
                hint="Run the program again; it will use the helpers as they are now.",
            )

    def close(self) -> None:
        if hasattr(self.executor, "close"):
            self.executor.close()
        if self._catalog is not None:
            self._catalog.close()
            self._catalog = None

    def _resolve(self, ref: str) -> str:
        """An execution id from what the caller wrote: an id, a unique
        prefix, or ``last``, which is the last execution of this agent."""
        return self.store.resolve_id(ref, self.agent)

    def clear_tool_cache(self) -> None:
        """Forget the tool lists kept on disk, so the next lookup asks the
        servers."""
        ToolListCache(self.home / "cache", 1.0).clear()

    def prune(self, max_age_days: Optional[float] = None, max_executions: Optional[int] = None, dry_run: bool = False) -> Dict[str, Any]:
        """Remove old execution records. The defaults are the config's
        ``retention`` limits; 0 turns a limit off."""
        age = self.config.retention["max_age_days"] if max_age_days is None else max_age_days
        count = self.config.retention["max_executions"] if max_executions is None else max_executions
        if age < 0 or count < 0:
            raise UsageError("the limits of prune cannot be negative", hint="Use 0 to turn a limit off.")
        return self.store.prune(float(age) * 86400.0, int(count), dry_run)

    def tool_description(self) -> str:
        """The whole static prompt. Short on purpose: it names the namespaces
        and the sandbox functions, and leaves every tool to be discovered
        (listing bare paths only when the whole catalog is tiny)."""
        ns_info = self.catalog.namespaces()
        lines = []
        total_tools = 0
        for name, info in ns_info.items():
            lines.append("%s (%s)" % (name, ("%d tools" % info) if isinstance(info, int) else info))
            if isinstance(info, int):
                total_tools += info
        text = _TOOL_DESCRIPTION + "\n\nNamespaces: " + ", ".join(lines) + "."
        if 0 < total_tools <= 15:
            names = []
            for name, info in ns_info.items():
                if isinstance(info, int) and info > 0:
                    names.extend(h["path"] for h in self.catalog.search("", limit=15, namespace=name))
            if names:
                text += " Tools: " + ", ".join(names[:15]) + "."
        try:
            modules = sorted(self._current_helpers())
        except CodemodeError:
            modules = []
        if modules:
            text += (
                " Helpers: helpers.<module>.<function>(); modules: %s. search() lists them."
                % ", ".join(modules[:30])
            )
        try:
            own = self.guidance()["text"]
        except ConfigError as exc:
            # An agent that reaches the runtime as an MCP server reads nothing
            # else. Losing the tool over a missing file would be worse than
            # saying that the project's text is missing.
            own = "(This project has guidance for its agents that could not be read: %s Tell the user.)" % exc.message
        if own:
            text += "\n\nFrom this project:\n" + own
        return text

    def guidance(self) -> Dict[str, Any]:
        """The project's own words for its agents, from the config: a text,
        or a file that is read now, so that editing it needs no restart.

        Returns ``text`` (empty when the project has none), ``chars`` (its
        full length) and ``source``. A text over
        ``limits.max_guidance_chars`` is cut and says so: it is added to a
        tool description every agent reads on every start, and a project's
        whole handbook does not belong there.
        """
        spec = self.config.guidance
        if not spec:
            return {"text": "", "chars": 0, "source": None}
        if isinstance(spec, str):
            text, source = spec, "guidance in the config"
        else:
            base = self.config.path_base()
            path = base.resolve(spec["file"])
            try:
                text = read_text(path)
            except (OSError, ValueError) as exc:
                raise ConfigError(
                    "guidance.file %s cannot be read: %s (%s)." % (spec["file"], exc, base.looked_in(spec["file"])),
                    hint="Fix the path, or take guidance out of the config.",
                )
            source = str(spec["file"])
        text = text.strip()
        total, budget = len(text), int(self.limits["max_guidance_chars"])
        if total > budget:
            text = "%s\n[... %d more chars of this project's guidance are not shown: the limit is %d (limits.max_guidance_chars). The whole text: %s ...]" % (
                text[:budget].rstrip(), total - budget, budget, source)
        return {"text": text, "chars": total, "source": source}

    # -- the five operations ---------------------------------------------

    def execute(
        self,
        code: str,
        session: str = "default",
        approver: Optional[Approver] = None,
        cancel_event: Optional[threading.Event] = None,
        args: Optional[Dict[str, Any]] = None,
        reuse: Optional[str] = None,
        args_text: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        exec_id = self.start(code, session, args=args, reuse=reuse, args_text=args_text)
        with self.store.lock(exec_id):
            return self._run_pass(exec_id, approver, cancel_event)

    def start(
        self,
        code: str,
        session: str = "default",
        args: Optional[Dict[str, Any]] = None,
        reuse: Optional[str] = None,
        args_text: Optional[Dict[str, str]] = None,
    ) -> str:
        """Record a new execution and return its id. Nothing runs yet.

        ``args_text`` maps a name given with ``--arg`` and read as a number,
        true, false or null to the text as it was typed: a number remembers
        the text (``ArgInt`` in ``sandbox_runner.py``), and true, false and
        null stay what they are, with a note."""
        if not isinstance(code, str) or not code.strip():
            raise UsageError("the program is empty", hint="Pass Python source as the code.")
        if len(code.encode("utf-8", "replace")) > int(self.limits["max_value_bytes"]):
            raise UsageError("the program is larger than limits.max_value_bytes")
        check_session_name(session)
        args = self._check_args(args)
        if self._catalog is not None:
            # In a process that serves many executions: a server whose script
            # was edited since its tools were listed is stopped and listed
            # again, so this program talks to the code that is on disk now.
            self._catalog.refresh_changed()
        reuse_from = self._resolve(reuse) if reuse else None
        exec_id = self.store.new_id()
        policy = self.config.policy
        self.store.append(exec_id, {
            "type": "start",
            "id": exec_id,
            "session": session,
            "agent": self.agent,  # stamped here, on the host; the program cannot set it
            "code": code,
            "code_sha256": sha256_hex(code),
            "args": args,  # part of the input: a resumed pass must see the same ones
            **_typed_text(args_text, args),  # an older execution has none
            # The project's folder, as the program is told it. Recorded like
            # the arguments: a pass resumed from another folder, or by another
            # process, must hand the program the folder it started with.
            "project_root": launcher._portable(os.path.abspath(str(self.config.root or Path.cwd()))),
            "helpers_sha256": self._keep_helpers(self._current_helpers()),  # and the same helper code
            "reuse_from": reuse_from,
            "state_in": self.sessions.load(session),
            "limits": self.limits,
            "policy_sha256": self._policy_hash(),
            "policy_mode": policy.mode,
            "connectors": sorted(self.config.connectors),
            "runtime_version": __version__,
        })
        return exec_id

    def check(self, code: str) -> Dict[str, Any]:
        """Compile a program in the sandbox without running it, and look up
        every tool it names. No tool is called and nothing is recorded.

        It catches what otherwise costs a run to find: a syntax error, a
        string a shell mangled, a tool name that does not exist.
        """
        if not isinstance(code, str) or not code.strip():
            raise UsageError("the program is empty", hint="Pass Python source as the code.")
        if self.config.executor_command is None:
            from .sandbox_runner import _check as sandbox_ast_check, _describe_error as sandbox_describe_error

            try:
                found = sandbox_ast_check(code)
            except BaseException as exc:
                err = sandbox_describe_error(exc)
                err.setdefault("type", "ProgramError")
                err.setdefault("message", "the program does not compile")
                found = {"error": err}
        else:
            found = check_program(self.executor, code, float(self.limits["startup_timeout_s"]))
        if found.get("error"):
            return {"status": "error", "check": True, "error": found["error"]}
        report: Dict[str, Any] = {"tools": [], "unknown": []}
        namespaces = set(self.config.connectors)
        for path, certain in [(p, True) for p in found.get("calls", [])] + [(p, False) for p in found.get("maybe", [])]:
            namespace = path.partition(".")[0]
            if not certain and namespace not in namespaces:
                continue  # a tuple that starts with "a.b" is only probably a tool path
            try:
                entry = self.catalog.resolve(path)
            except ToolFailure as failure:
                report["unknown"].append({"tool": path, "problem": failure.message})
                continue
            report["tools"].append({
                "tool": entry.path,
                "signature": entry.signature(max_params=8),
                "policy": self.config.policy.decide(entry.path, None, entry.original_path).action,
            })
        warnings = []
        if found.get("lostValue"):
            warnings.append(
                "The program ends with a block whose value is not the result: a value at the end of a loop (for, "
                "while), of a finally block, or of a try body that has an else, does not count. End the program "
                "with an expression at the top level, or write return VALUE."
            )
        if report["unknown"]:
            names = ", ".join(item["tool"] for item in report["unknown"])
            return {"status": "error", "check": True, "result": report, "error": {
                "type": "UnknownTool",
                "message": "the program names %d tool(s) that do not exist: %s" % (len(report["unknown"]), names),
                "hint": " ".join(item["problem"] for item in report["unknown"])[:1200],
            }}
        payload: Dict[str, Any] = {"status": "completed", "check": True, "result": report}
        if warnings:
            payload["warnings"] = warnings
        return payload

    def _check_args(self, args: Any) -> Dict[str, Any]:
        """Program arguments are data from the caller: a JSON object."""
        if args is None:
            return {}
        if not isinstance(args, dict) or not all(isinstance(key, str) for key in args):
            raise UsageError(
                "the program arguments must be a JSON object", hint='Example: {"app": "web", "runs": 3}; the program reads args["app"].'
            )
        try:
            size = byte_len(args)
        except (TypeError, ValueError) as exc:
            raise UsageError("the program arguments are not valid JSON: %s" % exc)
        if size > int(self.limits["max_value_bytes"]):
            raise UsageError("the program arguments are larger than limits.max_value_bytes")
        return args

    def approve(
        self,
        ref: str,
        by: str = "human",
        approver: Optional[Approver] = None,
        cancel_event: Optional[threading.Event] = None,
        stale_ok: bool = False,
        standing: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Approve what is pending and continue. ``standing`` widens the
        approval to calls this execution makes later, so that a program with
        many gated calls one after another does not pause at each:
        ``same-tool`` covers later calls to the tools being approved now,
        ``all`` every later call the policy asks about. It holds for this
        execution only, for as long as an approval is good
        (``approval.ttl_s``), and never against a deny rule."""
        if standing is not None:
            if standing not in ("same-tool", "all"):
                raise UsageError("an approval in advance is for same-tool or all, not %r" % (standing,))
            allowed = self.config.standing
            if allowed == "off" or (standing == "all" and allowed != "all"):
                raise StateError(
                    "this project does not allow an approval in advance for %s (approval.standing is %r)"
                    % ("every later call" if standing == "all" else "later calls", allowed),
                    hint="Approve what is pending with: %s    %s" % (
                        launcher.command("approve", ref),
                        "Later calls to the same tools can be covered with --same-tool." if allowed == "same-tool" else
                        "Each later call then pauses for its own approval.",
                    ),
                )
        exec_id = self._resolve(ref)
        with self.store.lock(exec_id):
            view = self.store.view(exec_id)
            if view.status != "paused":
                raise StateError(
                    "execution %s is %s, not paused" % (exec_id, view.status),
                    hint="Only a paused execution has something to approve.",
                )
            # A pause is a question asked at one moment. Much later the answer
            # may no longer mean what the person thinks it means.
            ttl = float(self.config.approval["ttl_s"])
            age = view.paused_for()
            if ttl > 0 and age > ttl and not stale_ok:
                raise StateError(
                    "execution %s has been paused for %s; approvals expire after %s (approval.ttl_s)"
                    % (exec_id, _duration(age), _duration(ttl)),
                    hint="Run the program again so the request is current. To approve this one anyway: %s"
                    % launcher.command("approve", exec_id, "--stale"),
                )
            entry: Dict[str, Any] = {"type": "approval", "seqs": [p["seq"] for p in view.pending], "by": by}
            if standing == "all":
                entry["standing"] = ["*"]
            elif standing == "same-tool":
                entry["standing"] = sorted({self._tool_path(p["name"]) for p in view.pending})
            if self._policy_hash() != view.start.get("policy_sha256"):
                # The resumed pass decides under the policy as it is now, and
                # a deny rule beats this approval. The log says both.
                entry["policy_changed"] = True
            self.store.append(exec_id, entry)
            return self._run_pass(exec_id, approver, cancel_event)

    def _tool_path(self, written: str) -> str:
        """A tool's path as the gateway knows it, from what a program wrote:
        a program may use the server's spelling, and an approval in advance
        has to name the tool the way later calls are looked up."""
        try:
            return self.catalog.resolve(written).path
        except ToolFailure:
            return written

    def _policy_hash(self) -> str:
        return sha256_hex(canonical(self.config.policy.to_dict()))

    def reject(self, ref: str, by: str = "human", reason: str = "") -> Dict[str, Any]:
        exec_id = self._resolve(ref)
        with self.store.lock(exec_id):
            view = self.store.view(exec_id)
            if view.status not in ("paused", "running"):
                raise StateError("execution %s is already %s" % (exec_id, view.status))
            # Calls that already ran stay applied. Rejecting stops the
            # execution; it does not pretend to undo it.
            self.store.append(exec_id, {
                "type": "end",
                "status": "rejected",
                "by": by,
                "reason": reason,
                "rejected_seqs": [p["seq"] for p in view.pending],
            })
        return self.get(exec_id)

    def get(self, ref: str, full: bool = False, select: Any = None, worker_gone: bool = False) -> Dict[str, Any]:
        exec_id = self._resolve(ref)
        view = self._settled(exec_id, worker_gone)
        if select:
            return self.select(view, select, full=full)
        return self._payload(view, full=full)

    # -- executions that outlive the command that started them ------------

    def run_started(self, exec_id: str, cancel_event: Optional[threading.Event] = None) -> Dict[str, Any]:
        """Run the first pass of an execution that ``start`` recorded. This
        is what a detached worker does."""
        with self.store.lock(exec_id):
            view = self.store.view(exec_id)
            if view.status != "running" or view.passes:
                raise StateError("execution %s is %s and has already been run" % (exec_id, view.status))
            return self._run_pass(exec_id, None, cancel_event)

    def wait(
        self, ref: str, timeout_s: Optional[float] = 60.0, every_s: float = 0.0, beat: Optional[Callable[[Dict[str, Any]], None]] = None
    ) -> Dict[str, Any]:
        """The outcome of an execution, waiting up to ``timeout_s`` for it to
        stop running; ``None`` waits for as long as it takes. A caller with a
        short command timeout calls this in a loop; each call returns what
        has happened so far.

        With ``beat`` and ``every_s``, ``beat(progress)`` is called that
        often while it waits, so a long wait can show that it is alive."""
        exec_id = self._resolve(ref)
        deadline = None if timeout_s is None else time.monotonic() + max(0.0, float(timeout_s))
        next_beat = (time.monotonic() + every_s) if (beat is not None and every_s > 0) else None
        while True:
            view = self._settled(exec_id)
            now = time.monotonic()
            if view.status != "running" or (deadline is not None and now >= deadline):
                return self._payload(view)
            if next_beat is not None and now >= next_beat:
                beat(self._progress(view))  # type: ignore[misc]
                next_beat = now + every_s
            time.sleep(0.25)

    def cancel(self, ref: str, by: str = "human", wait_s: float = 10.0) -> Dict[str, Any]:
        """Stop a running execution, wherever it runs. Calls that already
        ran stay applied; a call in flight is given up on and the tool source
        is told. A paused execution is rejected, which is the same thing."""
        exec_id = self._resolve(ref)
        view = self._settled(exec_id)
        if view.status == "paused":
            return self.reject(exec_id, by=by, reason="cancelled")
        if view.status != "running":
            raise StateError("execution %s is already %s" % (exec_id, view.status))
        self.store.request_cancel(exec_id)
        return self.wait(exec_id, wait_s)

    def _settled(self, exec_id: str, worker_gone: bool = False) -> ExecutionView:
        """The view of an execution, after checking that one which says
        "running" still has a process behind it. ``worker_gone`` is the
        caller's knowledge that the process meant to run it has exited.

        A command that is killed (a shell timeout, a closed terminal) cannot
        write how it ended. Without this check its execution would say
        "running" for ever, and a caller would wait for ever.
        """
        view = self.store.view(exec_id)
        if view.status != "running" or self.store.holder(exec_id) is not None:
            return view
        started = parse_ts(view.start.get("ts")) or 0.0
        if not view.passes and not worker_gone and time.time() - started < _START_GRACE_S:
            return view  # recorded a moment ago; its process has not taken the lock yet
        try:
            with self.store.lock(exec_id):
                view = self.store.view(exec_id)
                if view.status != "running":
                    return view
                detail = ""
                if not view.passes:
                    detail = " It never started." + self._worker_note(exec_id)
                self.store.append(exec_id, {"type": "end", "status": "error", "error": {
                    "type": "Interrupted",
                    "message": "the process that was running this execution%s is gone: it was killed or it crashed.%s"
                    % ((" (pid %s)" % view.pass_pid) if view.pass_pid else "", detail),
                    "hint": "A command that outlives your shell's time limit should be started with --detach and "
                    "followed with wait. A call that was in flight may or may not have completed: check the target.",
                }, "logs": "".join(view.live_logs)[-int(self.limits["max_log_chars"]):]})
        except BusyError:
            pass  # someone took the lock in the meantime: it is running after all
        return self.store.view(exec_id)

    def _worker_note(self, exec_id: str) -> str:
        try:
            text = self.store.worker_log(exec_id).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
        return (" Its output: " + text[-600:]) if text else ""

    def select(self, view: ExecutionView, path: Any, full: bool = False, live_result: Any = None) -> Dict[str, Any]:
        """One part of an execution, by dotted path: ``result.rows.0``,
        ``variables.res``, ``logs``, ``error.message``, ``args``, ``code``.

        This is how a caller reads the rest of a value that was cut to the
        output budget, or one variable of a program that failed, without
        pulling everything into its context.

        Several paths (a list, or ``a,b`` in one string) give ``select`` as
        a list and ``values`` by path; one path gives ``select`` and
        ``value``, as it always did.
        """
        whole = path if isinstance(path, str) else (path[0] if isinstance(path, (list, tuple)) and len(path) == 1 else None)
        if isinstance(whole, str) and "," in whole and view.status != "running":
            # A key may itself hold a comma, and such a path worked before
            # commas could separate paths: what it names comes first.
            try:
                one = self._select_one(view, whole.strip(), full, live_result)
                if "select" in one:
                    return one
            except NotFoundError:
                pass
        paths = _paths_of(path)
        if len(paths) == 1:
            return self._select_one(view, paths[0], full, live_result)
        values: Dict[str, Any] = {}
        cut: Dict[str, Any] = {}
        for one_path in paths:
            one = self._select_one(view, one_path, full, live_result)
            if "select" not in one:
                return one  # there is no result; the outcome says why
            values[one_path] = one["value"]
            if one.get("valueTruncated"):
                cut[one_path] = one.get("valueChars")
        out: Dict[str, Any] = {"status": view.status, "executionId": view.id, "select": paths, "values": values}
        if cut:
            out["valuesTruncated"] = cut
            out["hint"] = "Cut to the output budget: %s. Select a smaller part of each, or pass --full." % ", ".join(sorted(cut))
        return out

    def _select_one(self, view: ExecutionView, path: str, full: bool = False, live_result: Any = None) -> Dict[str, Any]:
        end = view.end or {}
        root = path.split(".")[0]
        if view.status == "running" and root in ("result", "variables"):
            if self.surface == "mcp":
                wait_for, meanwhile = 'execute {"executionId": "%s", "wait": 60}' % view.id, self._fetch_command(view.id, "logs")
            else:
                wait_for, meanwhile = launcher.command("wait", view.id, "--until-done"), self._fetch_command(view.id, "logs")
            # Not an error: callers poll with this. The outcome is the running
            # one, with a hint in front that says when the part exists.
            outcome = self._payload(view)
            mine = (
                "It is still running, so it has no %s yet: it exists when the program ends%s. Wait for that with: %s    "
                "Meanwhile read what it has printed with: %s (print() in the program shows what you need), or where it "
                "is with the part \"progress\"."
                % (root, " (and only if it fails)" if root == "variables" else "", wait_for, meanwhile)
            )
            outcome["hint"] = mine + ((" " + outcome["hint"]) if outcome.get("hint") else "")
            return outcome
        payload = self._payload(view, full=True, live_result=live_result)
        if view.status != "completed" and root == "result":
            return self._payload(view)  # there is no result; the outcome says why
        document = dict(payload)
        document["variables"] = end.get("vars") or {}
        document["args"] = view.start.get("args") or {}
        document["code"] = view.start.get("code", "")
        document["calls"] = [
            {"seq": call.get("seq"), "kind": call.get("kind"), "name": call.get("name"), "state": call.get("state")}
            for _, call in sorted(view.calls.items())
        ]
        if view.status == "running":
            document["logs"] = "".join(view.live_logs)  # all of it, empty if nothing was printed yet
        found, value = lookup(document, path)
        if not found:
            root = path.split(".")[0]
            inside = document.get(root) if root in document else document
            keys = sorted(inside) if isinstance(inside, dict) else []
            raise NotFoundError(
                "execution %s has nothing at %r" % (view.id, path),
                hint="Available%s: %s" % ((" under %s" % root) if root in document else "", ", ".join(keys[:40]) or "(nothing)"),
            )
        out: Dict[str, Any] = {"status": view.status, "executionId": view.id, "select": path}
        if full:
            out["value"] = value
            return out
        if self.config.compact_results:
            value, was_compact = columnarize(value)
            if was_compact:
                out["valueCompact"] = True
        shown, truncated, total = _apply_result_budget(value, int(self.limits["max_result_chars"]))
        out["value"] = shown
        if truncated:
            out["valueTruncated"] = True
            out["valueChars"] = total
            out["valueShape"] = shape_of(value)
            out["hint"] = "Cut to the output budget. Select a smaller part (the shape shows what is inside), or pass --full."
        return out

    def verify(self, ref: str) -> Dict[str, Any]:
        """Replay a completed execution from its log, calling no tool, and
        compare the result. This is a differential test of the record against
        the program: it shows the stored result follows from the stored calls."""
        exec_id = self._resolve(ref)
        with self.store.lock(exec_id):
            view = self.store.view(exec_id)
            if view.status != "completed" or view.end is None:
                raise StateError(
                    "execution %s is %s; only a completed execution can be verified" % (exec_id, view.status)
                )
            outcome = self._pass(view, "verify", None, None).run(
                self.executor, view.start["code"], view.start.get("state_in") or {}, view.start.get("args") or {},
                self._helpers_of(view.start), str(view.start.get("project_root") or ""),
                args_text=view.start.get("args_text") or {},
            )
            detail = ""
            if outcome.status != "completed":
                error = outcome.error or {}
                detail = "%s: %s" % (error.get("type", "error"), error.get("message", ""))
            elif sha256_hex(canonical(outcome.result)) != view.end.get("result_sha256"):
                detail = "the replayed result differs from the recorded one"
            elif sha256_hex(canonical(outcome.state_out)) != view.end.get("state_out_sha256"):
                detail = "the replayed state differs from the recorded one"
            ok = not detail
            self.store.append(exec_id, {"type": "verify", "ok": ok, "detail": detail, "replayed": outcome.stats.get("replayed")})
        return {
            "executionId": exec_id,
            "verified": ok,
            "verification": "replay-ok" if ok else "replay-failed",
            "replayedSteps": outcome.stats.get("replayed", 0),
            "detail": detail or "the replay reproduced the recorded result and state without calling any tool",
        }

    # -- discovery and listings (host side) ------------------------------

    def search(
        self, query: str, limit: Optional[int] = None, namespace: Optional[str] = None, full: bool = False,
        describe: bool = False,
    ) -> List[Dict[str, Any]]:
        """Tools, snippets and helpers that match, as ``{path, signature,
        description, policy}``. ``namespace`` keeps it to one; ``full`` gives
        whole descriptions in place of one line each; ``describe`` attaches
        compact parameter stubs and last seen result shape."""
        return self.catalog.search(query, limit, namespace, full, describe=describe)

    def describe(self, target: str, compact: bool = False) -> Dict[str, Any]:
        return self.catalog.describe(target, compact=compact)

    def list_executions(self, limit: int = 20) -> List[Dict[str, Any]]:
        ids = self.store.ids()[-max(1, int(limit)):]
        return [self._settled(i).summary() for i in reversed(ids)]

    def save_snippet(self, name: str, ref: str, description: str = "") -> Dict[str, Any]:
        """Promote the program of a completed execution to a reusable snippet.
        Only code that has run to completion can be promoted, and only from
        the host."""
        exec_id = self._resolve(ref)
        view = self.store.view(exec_id)
        if view.status != "completed":
            raise StateError(
                "execution %s is %s; only a completed execution can become a snippet" % (exec_id, view.status)
            )
        return self.snippets.save(name, view.start["code"], description, exec_id)

    # -- one pass ---------------------------------------------------------

    def _pass(self, view: ExecutionView, mode: str, approver: Optional[Approver], cancel_event: Any) -> Pass:
        reuse, reuse_id = None, ""
        if mode == "live" and view.passes == 0 and view.start.get("reuse_from"):
            # Only the first pass looks at the earlier execution. What it
            # took from there is in this execution's own log from then on.
            reuse_id = str(view.start["reuse_from"])
            try:
                reuse = self.store.view(reuse_id).calls
            except NotFoundError:
                reuse = None  # pruned since; the program simply runs live
        return Pass(
            call_timeout=self.config.call_timeout,
            standing_ttl_s=float(self.config.approval["ttl_s"]),
            reuse=reuse,
            reuse_id=reuse_id,
            store=self.store,
            exec_id=view.id,
            view=view,
            catalog=self.catalog,
            policy=self.config.policy,
            limits=self.limits,
            snippets=self.snippets,
            agent=view.start.get("agent", self.agent),
            pass_no=view.passes + 1,
            mode=mode,
            approver=approver,
            cancel_event=cancel_event,
        )

    def _run_pass(self, exec_id: str, approver: Optional[Approver], cancel_event: Any) -> Dict[str, Any]:
        """Caller holds the execution lock."""
        view = self.store.view(exec_id)
        start = view.start
        # Cancellation can come from another process (the cancel command), so
        # every pass watches for the request file as well as its own event.
        cancel_event = cancel_event or threading.Event()
        finished = threading.Event()

        def watch() -> None:
            while not finished.wait(0.5):
                if self.store.cancel_requested(exec_id):
                    cancel_event.set()
                    return

        self.store.clear_cancel(exec_id)
        threading.Thread(target=watch, daemon=True).start()
        runner = self._pass(view, "live", approver, cancel_event)
        with self.store.writer(exec_id):
            view.apply(self.store.append(exec_id, {"type": "pass_start", "pass": runner.pass_no, "pid": os.getpid()}))
            try:
                outcome = runner.run(
                    self.executor, start["code"], start.get("state_in") or {}, start.get("args") or {}, self._helpers_of(start),
                    str(start.get("project_root") or ""),
                    args_text=start.get("args_text") or {},
                )
            except KeyboardInterrupt:
                # Ctrl-C: the sandbox is already stopped (the pass kills it on
                # the way out). Say how the execution ended before leaving.
                self.store.append(exec_id, {"type": "end", "status": "error", "error": {
                    "type": "Interrupted",
                    "message": "the execution was interrupted from the keyboard",
                    "hint": "A call that was in flight may or may not have completed: check the target.",
                }})
                raise
            finally:
                finished.set()
                self.store.clear_cancel(exec_id)
            extras: Dict[str, Any] = {}
            if outcome.status == "paused":
                view.apply(self.store.append(exec_id, {
                    "type": "pass_end",
                    "pass": runner.pass_no,
                    "status": "paused",
                    "pending": [p["seq"] for p in outcome.pending],
                    "stats": outcome.stats,
                }))
            elif outcome.status == "completed":
                delta, warnings = self._state_delta(start["session"], start.get("state_in") or {}, outcome.state_out)
                self.sessions.apply_delta(start["session"], delta["set"], delta["delete"])
                if start.get("state_in") and not any(c.get("kind") == "tool" for c in view.calls.values()):
                    # A flag kept in state can make a program skip all its work and
                    # still look like a success. Say so, where the caller reads it.
                    warnings.append(
                        "No tool was called, although state was not empty when this program started: the result came "
                        "from state or from the program alone. If you expected work to be done, check state for a value "
                        "an earlier program left (a flag, a saved result) and run again."
                    )
                result_text = canonical(outcome.result)
                fits = len(result_text) <= int(self.limits["max_value_bytes"])
                view.apply(self.store.append(exec_id, {"type": "pass_end", "pass": runner.pass_no, "status": "completed"}))
                view.apply(self.store.append(exec_id, {
                    "type": "end",
                    "status": "completed",
                    # A result too large for the log is hashed, not stored; the
                    # caller still receives it, within the output budget.
                    "result": outcome.result if fits else None,
                    "result_omitted": not fits,
                    "result_chars": len(result_text),
                    "result_sha256": sha256_hex(result_text),
                    "result_repr": outcome.result_repr,
                    "state_out_sha256": sha256_hex(canonical(outcome.state_out)),
                    "state_delta": {"set": sorted(delta["set"]), "delete": delta["delete"]},
                    "logs": outcome.logs,
                    "logs_dropped": outcome.logs_dropped,
                    "stats": outcome.stats,
                    "warnings": warnings + outcome.notes,
                }))
                if not fits:
                    extras["live_result"] = outcome.result
            else:
                view.apply(self.store.append(exec_id, {"type": "pass_end", "pass": runner.pass_no, "status": "error"}))
                view.apply(self.store.append(exec_id, {
                    "type": "end",
                    "status": "error",
                    "error": outcome.error,
                    # What the program held when it failed. Kept here, where it
                    # can be fetched; the payload shows only the shapes.
                    "vars": outcome.vars,
                    "vars_omitted": outcome.vars_omitted,
                    "logs": outcome.logs,
                    "logs_dropped": outcome.logs_dropped,
                    "stats": outcome.stats,
                }))
        # Housekeeping, at most once every few hours per data directory.
        self.store.auto_prune(float(self.config.retention["max_age_days"]) * 86400.0, int(self.config.retention["max_executions"]))
        return self._payload(view, outcome=outcome, **extras)

    def _state_delta(self, session: str, before: Dict[str, Any], after: Dict[str, Any]) -> Any:
        """What this execution changed in ``state``, cut down to the size
        limit. A value that does not fit is dropped and named, so the next
        program is told rather than finding a hole."""
        changed = {k: v for k, v in after.items() if k not in before or before[k] != v}
        deleted = sorted(k for k in before if k not in after)
        warnings: List[str] = []
        limit = int(self.limits["max_state_bytes"])
        current = self.sessions.load(session)
        for key in deleted:
            current.pop(key, None)
        merged = dict(current, **changed)
        while changed and byte_len(merged) > limit:
            biggest = max(changed, key=lambda k: byte_len(changed[k]))
            warnings.append(
                "state[%r] was not saved: the session state would exceed %d bytes (limits.max_state_bytes)"
                % (biggest, limit)
            )
            del changed[biggest]
            merged = dict(current, **changed)
        return {"set": changed, "delete": deleted}, warnings

    # -- payloads ---------------------------------------------------------

    def _fetch_command(self, exec_id: str, path: str) -> str:
        """How this caller reads one part of an execution: a hint has to name
        something the reader can actually do on the surface it is using."""
        if self.surface == "mcp":
            return 'execute {"executionId": "%s", "select": "%s"}' % (exec_id, path)
        return launcher.command("get", exec_id, "--select", path)

    def _payload(
        self,
        view: ExecutionView,
        outcome: Optional[PassOutcome] = None,
        full: bool = False,
        live_result: Any = None,
    ) -> Dict[str, Any]:
        """What the caller sees. Built from the log, so ``get`` on an old
        execution and the return of a fresh one have the same shape."""
        payload: Dict[str, Any] = {"status": view.status, "executionId": view.id}
        end = view.end or {}
        budget = int(self.limits["max_result_chars"])
        if view.status == "completed":
            result = live_result if end.get("result_omitted") and live_result is not None else end.get("result")
            if end.get("result_omitted") and live_result is None:
                payload["result"] = None
                payload["resultOmitted"] = "the result was %d chars, too large to keep in the log" % end.get("result_chars", 0)
            elif full:
                payload["result"] = result
            else:
                if self.config.compact_results:
                    result, was_compact = columnarize(result)
                    if was_compact:
                        payload["resultCompact"] = True
                shown, truncated, total = _apply_result_budget(result, budget)
                payload["result"] = shown
                if truncated:
                    payload["resultTruncated"] = True
                    payload["resultChars"] = total
                    payload["resultShape"] = shape_of(result)
                    payload["hint"] = (
                        "The result was cut to %d chars; the whole value is kept. Read a part of it with: %s    "
                        "Next time return less: filter, slice or aggregate in the program."
                        % (max(0, budget), self._fetch_command(view.id, "result.KEY"))
                    )
            if end.get("result_repr"):
                payload["resultIsRepr"] = True
            payload["verification"] = view.verification
        elif view.status == "paused":
            payload["pending"] = [self._pending_item(p) for p in view.pending]
            payload["hint"] = (
                "Paused before a call that needs approval; nothing pending has run. A human approves with "
                "'%s', or refuses with the same command and 'reject' in place of 'approve'. Fetch the outcome "
                "afterwards by passing this executionId instead of code." % launcher.command("approve", view.id)
            )
        elif view.status == "rejected":
            payload["error"] = {
                "type": "Rejected",
                "message": "a human rejected this execution%s" % ((": " + end["reason"]) if end.get("reason") else ""),
                "hint": "Calls that ran before the pause stay applied.",
            }
        elif view.status == "error":
            payload["error"] = end.get("error") or {"type": "Error", "message": "failed"}
            kept = end.get("vars") or {}
            if kept or end.get("vars_omitted"):
                # Not the values: tool output that the program did not choose
                # to return stays out of the caller's context. The shapes say
                # what is there to fetch.
                payload["variables"] = {name: shape_of(value, depth=2, keys=8) for name, value in sorted(kept.items())}
                for item in end.get("vars_omitted") or []:
                    payload["variables"][str(item.get("name"))] = "not kept: %s chars" % item.get("chars")
                payload["hint"] = (
                    "The program's top-level variables at the failure were kept. Read one with: %s"
                    % self._fetch_command(view.id, "variables.NAME")
                )
            done = sum(1 for call in view.calls.values() if call.get("kind") == "tool" and call.get("state") == "applied")
            if done and (end.get("error") or {}).get("type") != "Rejected":
                # The work that finished is in the log. Saying how to pick it
                # up is the difference between a retry and a restart.
                how = ('"reuse": "%s"' % view.id) if self.surface == "mcp" else ("--reuse %s" % view.id)
                payload["hint"] = (payload.get("hint", "") + (
                    " %d tool call(s) completed before the failure. To continue without repeating them, fix the "
                    "program and run it again with %s." % (done, how)
                )).strip()
        elif view.status == "running":
            payload["progress"] = self._progress(view)
            if self.surface == "mcp":
                payload["hint"] = (
                    'Still running. Wait for it with execute {"executionId": "%s", "wait": 60}; stop it with "cancel": true '
                    'in place of "wait".' % view.id
                )
            else:
                payload["hint"] = "Still running. Wait for it with: %s    To stop it, use cancel in place of wait." % (
                    launcher.command("wait", view.id, "--timeout", "60")
                )
        warnings = list(end.get("warnings") or [])
        if view.policy_changed:
            warnings.append(
                "The policy changed between the start of this execution and its approval. Calls made after "
                "the approval were decided under the policy as it was then; a deny rule beats an approval."
            )
        if warnings:
            payload["warnings"] = warnings
        if view.standing:
            # In every outcome of this execution: whoever approves something
            # for it next has to see what was already approved in advance.
            ttl = float(self.config.approval["ttl_s"])
            payload["standingApprovals"] = [
                {
                    "tools": grant["tools"], "by": grant.get("by"), "given": grant.get("ts"),
                    "expires": format_ts((parse_ts(grant.get("ts")) or 0.0) + ttl) if ttl > 0 else None,
                    "calls": len(grant.get("seqs", ())),
                }
                for grant in view.standing
            ]
        logs = outcome.logs if outcome is not None else end.get("logs", "")
        if view.status == "running":
            # What the program has printed so far, from the entries the pass
            # writes as it goes: the end of it, where the program is now.
            logs = truncate_text("".join(view.live_logs), int(self.limits["max_log_chars"]), keep="both")[0]
        dropped = outcome.logs_dropped if outcome is not None else end.get("logs_dropped", 0)
        if logs:
            payload["logs"] = logs
        if dropped:
            payload["logsDroppedChars"] = dropped
        stats = dict(outcome.stats if outcome is not None else end.get("stats") or {})
        if stats:
            payload["stats"] = stats
        return payload

    @staticmethod
    def _progress(view: ExecutionView) -> Dict[str, Any]:
        """Where a running execution is: derived from its log, so any process
        can ask. The calls that finished, and the ones in flight with how
        long each has been running and the last thing its server reported."""
        now = time.time()
        started = parse_ts(view.start.get("ts")) or now
        tools = [call for _, call in sorted(view.calls.items()) if call.get("kind") == "tool"]
        running = []
        for call in tools:
            if call.get("state") != "executing":
                continue
            item: Dict[str, Any] = {
                "seq": call["seq"], "tool": call.get("name"),
                "forS": int(max(0.0, now - (parse_ts(call.get("ts")) or now))),
            }
            if view.progress.get(int(call["seq"])):
                item["reported"] = view.progress[int(call["seq"])]
            running.append(item)
        return {
            "phase": "running" if view.passes else "starting",
            "elapsedS": int(max(0.0, now - started)),
            "callsDone": sum(1 for call in tools if call.get("state") in ("applied", "error", "denied")),
            "callsFailed": sum(1 for call in tools if call.get("state") in ("error", "denied")),
            "running": running[:20],
        }

    @staticmethod
    def _pending_item(entry: Dict[str, Any]) -> Dict[str, Any]:
        shown, truncated, _ = budget_result(entry.get("args"), _ARGS_PREVIEW_CHARS)
        item = {"seq": entry["seq"], "tool": entry["name"], "args": shown, "rule": entry.get("rule")}
        if truncated:
            item["argsTruncated"] = True
        return item


def _apply_result_budget(value: Any, budget: int) -> Tuple[Any, bool, int]:
    """0 means no limit; negative (-1) means cut everything (budget 0)."""
    if budget == 0:
        return value, False, 0
    if budget < 0:
        return budget_result(value, 0)
    return budget_result(value, budget)


def _typed_text(args_text: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    """The ``args_text`` field of a start entry: for each name given with
    ``--arg`` and read as a number, true, false or null, the text as typed.
    Absent when there is none."""
    if not isinstance(args_text, dict):
        return {}
    kept = {name: text for name, text in args_text.items()
            if isinstance(text, str) and name in args and (args[name] is None or isinstance(args[name], (bool, int, float)))}
    return {"args_text": kept} if kept else {}


def _paths_of(select: Any) -> List[str]:
    """The paths a caller asked for: one string, ``a,b`` in one string, or a
    list of either. At least one."""
    items = [select] if isinstance(select, str) else list(select or [])
    paths: List[str] = []
    for item in items:
        for part in str(item).split(","):
            part = part.strip()
            if part and part not in paths:
                paths.append(part)
    if not paths:
        raise UsageError("--select needs a path", hint="For example result.count, variables.NAME or logs.")
    return paths


def _duration(seconds: float) -> str:
    """A span of time for a message: 45s, 12 min, 3.5 h, 2.0 days."""
    if seconds < 90:
        return "%ds" % seconds
    if seconds < 5400:
        return "%d min" % round(seconds / 60)
    if seconds < 2 * 86400:
        return "%.1f h" % (seconds / 3600)
    return "%.1f days" % (seconds / 86400)


def summarize_stats(stats: Dict[str, Any], payload: Dict[str, Any]) -> str:
    """One line a human can read: what code mode saved on this execution."""
    returned = len(canonical(payload.get("result"))) + len(payload.get("logs", ""))
    kept_in_sbx = int(stats.get("toolResultBytes", 0) or 0)
    saved_note = ""
    if kept_in_sbx > 0:
        total = kept_in_sbx + returned
        pct = max(0, min(99, int(round(100.0 * (1.0 - (returned / float(total))))))) if total else 0
        saved_note = " (~%d%% kept out of context)" % pct
    text = "%d tool call(s), %d replayed step(s), %d bytes of tool results stayed in the sandbox, %d bytes returned%s, %d ms" % (
        stats.get("toolCalls", 0),
        stats.get("replayed", 0),
        kept_in_sbx,
        returned,
        saved_note,
        stats.get("durationMs", 0),
    )
    return truncate_text(text, 400)[0]
