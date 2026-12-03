# SPDX-License-Identifier: MIT
"""Cases the real CLI cannot reach on purpose: races and half-written files.

Run from the project root:  python -m unittest discover -s tests -v

Everything that can be shown end to end is in ``e2e.py``. What is here needs
a state that a command line cannot produce reliably: two threads finding the
same stale lock, a log cut in the middle of a line, a worker that died
before it started. Each case quotes its entry in ``tests/FAILURE_MODES.md``.
These cases use real files in a temporary directory and nothing else.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from codemode_runtime import runtime as runtime_module  # noqa: E402
from codemode_runtime.catalog import Catalog, ToolListCache  # noqa: E402
from codemode_runtime.config import DEMO_CONFIG, config_from_dict  # noqa: E402
from codemode_runtime import procutil  # noqa: E402
from codemode_runtime.connectors import CallContext, Connector  # noqa: E402
from codemode_runtime.connectors.mcp_common import McpConnector  # noqa: E402
from codemode_runtime.connectors.stdio_pool import StdioPool  # noqa: E402
from codemode_runtime.errors import BusyError, ConfigError, NotFoundError, StateError, ToolFailure  # noqa: E402
from codemode_runtime.helpers import load_helpers  # noqa: E402
from codemode_runtime.policy import Policy  # noqa: E402
from codemode_runtime.procutil import pid_alive  # noqa: E402
from codemode_runtime.project import find_server_list  # noqa: E402
from codemode_runtime.records import ExecutionStore  # noqa: E402
from codemode_runtime.runtime import Runtime  # noqa: E402
from codemode_runtime.sessions import SessionStore  # noqa: E402


def dead_pid() -> int:
    """The id of a process that has exited."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _read_http_request(sock_conn: Any) -> bytes:
    """Read HTTP headers and any Content-Length body before closing a test socket."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock_conn.recv(4096)
        if not chunk:
            return buf
        buf += chunk
    hdr, _, rest = buf.partition(b"\r\n\r\n")
    cl = 0
    for hline in hdr.split(b"\r\n"):
        if hline.lower().startswith(b"content-length:"):
            cl = int(hline.split(b":", 1)[1].strip())
    while len(rest) < cl:
        chunk = sock_conn.recv(4096)
        if not chunk:
            break
        rest += chunk
    return hdr


class Temp(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp(prefix="codemode-isolated-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.store = ExecutionStore(self.home)


class LogReading(Temp):
    def write(self, exec_id: str, data: bytes) -> None:
        folder = self.home / "executions"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (exec_id + ".jsonl")).write_bytes(data)

    def test_R7_a_half_written_last_line_is_ignored(self):
        whole = b'{"type":"start","id":"ex_a","ts":"2026-01-01T00:00:00Z"}\n{"type":"pass_start","pass":1,"pid":1}\n'
        for tail in (b'{"type":"call","seq":1,"kind":"tool","na', b'{"type":"end","status":"comp', b"{", b'{"type":'):
            self.write("ex_a", whole + tail)
            entries = self.store.read("ex_a")
            self.assertEqual([e["type"] for e in entries], ["start", "pass_start"], tail)
            self.assertEqual(self.store.view("ex_a").status, "running")

    def test_R7_a_damaged_line_in_the_middle_is_an_error_that_names_the_file(self):
        self.write("ex_b", b'{"type":"start","id":"ex_b"}\n{"type":"call","seq":1,"ki\n{"type":"end","status":"completed"}\n')
        with self.assertRaises(NotFoundError) as caught:
            self.store.read("ex_b")
        self.assertIn("line 2", caught.exception.message)
        self.assertIn("ex_b.jsonl", caught.exception.hint)

    def test_R7_blank_lines_and_a_missing_final_newline_are_fine(self):
        self.write("ex_c", b'{"type":"start","id":"ex_c"}\n\n\r\n{"type":"end","status":"completed"}')
        self.assertEqual(self.store.view("ex_c").status, "completed")


class Locks(Temp):
    def lock_file(self, exec_id: str) -> Path:
        folder = self.home / "executions"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / (exec_id + ".lock")

    def test_R8_the_lock_of_a_dead_process_is_cleared(self):
        self.lock_file("ex_a").write_text(str(dead_pid()))
        with self.store.lock("ex_a"):
            self.assertEqual(self.store.holder("ex_a"), os.getpid())
        self.assertFalse(self.lock_file("ex_a").exists())

    def test_R8_the_lock_of_a_live_process_is_never_cleared(self):
        self.lock_file("ex_b").write_text(str(os.getpid()))
        for _ in range(3):
            with self.assertRaises(BusyError):
                with self.store.lock("ex_b"):
                    self.fail("took a lock that a live process holds")
        self.assertEqual(self.lock_file("ex_b").read_text(), str(os.getpid()))

    def test_R8_a_lock_file_with_no_readable_owner_counts_as_stale(self):
        self.lock_file("ex_c").write_text("not a pid")
        with self.store.lock("ex_c"):
            pass

    def test_R8_many_threads_finding_one_stale_lock_never_hold_it_together(self):
        for round_no in range(20):
            exec_id = "ex_race%d" % round_no
            self.lock_file(exec_id).write_text(str(dead_pid()))
            inside = []
            most = [0]
            guard = threading.Lock()
            start = threading.Barrier(8)

            def contend() -> None:
                start.wait()
                try:
                    with self.store.lock(exec_id):
                        with guard:
                            inside.append(1)
                            most[0] = max(most[0], len(inside))
                        threading.Event().wait(0.01)
                        with guard:
                            inside.pop()
                except BusyError:
                    pass

            threads = [threading.Thread(target=contend) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(most[0], 1, "round %d: %d holders at once" % (round_no, most[0]))

    def test_pid_alive(self):
        self.assertTrue(pid_alive(os.getpid()))
        self.assertFalse(pid_alive(dead_pid()))
        for odd in (0, -1, None, "x", ""):
            self.assertFalse(pid_alive(odd), repr(odd))

    @unittest.skipUnless(os.path.isdir("/proc/self"), "needs /proc: a process that exited and was not collected can only be told apart there")
    def test_R11_a_process_that_exited_and_was_not_collected_is_not_alive(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and pid_alive(proc.pid):   # it has exited; nobody has waited for it yet
                time.sleep(0.02)
            self.assertFalse(pid_alive(proc.pid))
            os.kill(proc.pid, 0)                                         # and yet a signal to it still succeeds
        finally:
            proc.wait()


class StubConnector(Connector):
    """Counts how often its tools are listed, which is what starts a server."""

    cacheable = True

    def __init__(self, names, stamp="stamp-1"):
        self.names = list(names)
        self.listed = 0
        self.current_stamp = stamp

    def list_tools(self):
        self.listed += 1
        return [{"name": name, "description": "", "inputSchema": {"type": "object", "properties": {}}} for name in self.names]

    def stamp(self):
        return self.current_stamp


class ToolListCaching(Temp):
    def catalog(self, connector, ttl=300.0):
        return Catalog({"srv": connector}, Policy(default="allow"), lambda: [], cache=ToolListCache(self.home / "cache", ttl))

    def test_M14_a_second_process_does_not_list_the_tools_again(self):
        first = StubConnector(["alpha", "beta"])
        self.assertEqual(sorted(e["path"] for e in self.catalog(first).search("")), ["srv.alpha", "srv.beta"])
        self.assertEqual(first.listed, 1)
        second = StubConnector(["alpha", "beta"])
        catalog = self.catalog(second)
        self.assertEqual(sorted(e["path"] for e in catalog.search("")), ["srv.alpha", "srv.beta"])
        self.assertEqual(catalog.resolve("srv.alpha").name, "alpha")
        self.assertEqual(second.listed, 0)

    def test_H21_forgetting_the_cache_forgets_the_shapes_of_results(self):
        cache = ToolListCache(self.home / "cache", 300.0)
        cache.save("srv", "stamp", [{"name": "alpha"}])
        cache.save_shape("srv.alpha", {"rows": [{"id": 1, "name": "x"}]})
        self.assertEqual(sorted(cache.load_shape("srv.alpha")), ["rows"])
        self.assertNotIn('"x"', "".join(path.read_text(encoding="ascii") for path in (self.home / "cache").glob("shape-*.json")))  # keys and types only
        cache.clear()
        self.assertIsNone(cache.load_shape("srv.alpha"))
        self.assertIsNone(cache.load("srv", "stamp"))
        self.assertEqual(list((self.home / "cache").iterdir()), [])

    def test_M14_a_changed_stamp_drops_the_cached_list(self):
        self.catalog(StubConnector(["alpha"])).search("")
        edited = StubConnector(["alpha", "gamma"], stamp="stamp-2")
        self.assertEqual(sorted(e["path"] for e in self.catalog(edited).search("")), ["srv.alpha", "srv.gamma"])
        self.assertEqual(edited.listed, 1)

    def test_M14_a_tool_the_cached_list_lacks_is_looked_up_on_the_server(self):
        self.catalog(StubConnector(["alpha"])).search("")
        grown = StubConnector(["alpha", "new_tool"])          # same stamp: the cache cannot know
        catalog = self.catalog(grown)
        self.assertEqual(catalog.resolve("srv.new_tool").name, "new_tool")
        self.assertEqual(grown.listed, 1)
        same = StubConnector(["alpha"])
        catalog = self.catalog(same)
        with self.assertRaises(ToolFailure) as caught:
            catalog.resolve("srv.missing")
        self.assertEqual(caught.exception.kind, "UnknownTool")   # asked the server once, then said so
        self.assertEqual(same.listed, 1)

    def test_M14_an_old_entry_or_a_cache_that_is_off_is_not_used(self):
        self.catalog(StubConnector(["alpha"])).search("")
        off = StubConnector(["alpha"])
        self.catalog(off, ttl=0).search("")
        self.assertEqual(off.listed, 1)
        cache_file = self.home / "cache" / "tools-srv.json"
        entry = json.loads(cache_file.read_text(encoding="ascii"))
        entry["saved"] -= 1000
        cache_file.write_text(json.dumps(entry), encoding="ascii")
        stale = StubConnector(["alpha"])
        self.catalog(stale, ttl=300).search("")
        self.assertEqual(stale.listed, 1)
        cache_file.write_text("{ not json", encoding="ascii")
        broken = StubConnector(["alpha"])
        self.catalog(broken).search("")
        self.assertEqual(broken.listed, 1)                       # a damaged cache file is only a slower start

    def test_M14_a_connector_that_starts_nothing_is_not_cached(self):
        plain = StubConnector(["alpha"])
        plain.cacheable = False
        self.catalog(plain).search("")
        self.assertFalse((self.home / "cache").exists())

    def test_C9_what_a_server_printed_while_failing_is_cleaned_too(self):
        secret = "tok_given_to_the_server_123"

        class Failing(StubConnector):
            def list_tools(self):
                raise ToolFailure("ConnectorUnavailable", "the server exited; server stderr: cannot log in with %s" % secret, "a hint")

            def secrets(self):
                return [secret]

        catalog = self.catalog(Failing(["x"]))
        for _ in range(2):   # the first failure, and the remembered one
            with self.assertRaises(ToolFailure) as caught:
                catalog.resolve("srv.x")
            self.assertNotIn(secret, caught.exception.message)
            self.assertIn("[redacted]", caught.exception.message)
            self.assertEqual(caught.exception.hint, "a hint")
        self.assertNotIn(secret, json.dumps(catalog.namespaces()))

    def test_M16_a_changed_server_is_listed_again_and_stopped(self):
        connector = StubConnector(["alpha"])
        closed = []
        connector.close = lambda: closed.append(True)            # type: ignore[method-assign]
        catalog = self.catalog(connector, ttl=0)
        catalog.search("")
        self.assertEqual(catalog.refresh_changed(), [])
        connector.current_stamp = "stamp-2"
        connector.names.append("beta")
        self.assertEqual(catalog.refresh_changed(), ["srv"])
        self.assertEqual(closed, [True])
        self.assertEqual(sorted(e["path"] for e in catalog.search("")), ["srv.alpha", "srv.beta"])


class HelperFiles(Temp):
    def folder(self, **files: str) -> Path:
        folder = self.home / "codemode_helpers"
        folder.mkdir()
        for name, text in files.items():
            (folder / name).write_text(text, encoding="utf-8")
        return folder

    def test_P4_which_files_are_helper_modules(self):
        folder = self.folder(**{"ci.py": "A = 1\n", "git_tools.py": "B = 2\n", "_private.py": "raise RuntimeError\n", "notes.txt": "not python"})
        (folder / "sub").mkdir()
        (folder / "sub" / "deeper.py").write_text("C = 3\n")
        self.assertEqual(load_helpers(folder, 10 ** 6), {"ci": "A = 1\n", "git_tools": "B = 2\n"})

    def test_P4_a_name_that_cannot_be_a_module_is_an_error_that_suggests_one(self):
        for bad in ("Bad-Name.py", "2fast.py", "CamelCase.py"):
            folder = self.home / ("h_" + bad.replace(".", "_"))
            folder.mkdir()
            (folder / bad).write_text("x = 1\n")
            with self.assertRaises(ConfigError) as caught:
                load_helpers(folder, 10 ** 6)
            self.assertIn(bad, caught.exception.message)
            self.assertIn(".py", caught.exception.hint)

    def test_P4_a_missing_folder_and_helpers_over_the_limit(self):
        with self.assertRaises(ConfigError) as caught:
            load_helpers(self.home / "nowhere", 10 ** 6)
        self.assertIn("does not exist", caught.exception.message)
        folder = self.folder(**{"big.py": "x = '%s'\n" % ("y" * 5000)})
        with self.assertRaises(ConfigError) as caught:
            load_helpers(folder, 1000)
        self.assertIn("limit", caught.exception.message)

    def test_P4_a_helper_file_with_a_byte_order_mark_and_crlf(self):
        folder = self.home / "codemode_helpers"
        folder.mkdir()
        (folder / "win.py").write_bytes(b"\xef\xbb\xbfdef f():\r\n    return 1\r\n")
        (folder / "unix.py").write_bytes(b"def f():\n    return 1\n")
        loaded = load_helpers(folder, 10 ** 6)
        self.assertEqual(loaded["win"], "def f():\n    return 1\n")
        self.assertEqual(loaded["win"], loaded["unix"])     # the same helper, whatever the checkout's line ends

    def test_P3_one_set_of_helpers_is_stored_once(self):
        folder = self.folder(**{"ci.py": "def f():\n    return 1\n"})
        config = config_from_dict(dict(DEMO_CONFIG, helpers=str(folder)), "test")
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)
        first, second = runtime.start("1"), runtime.start("2")
        stored = list((self.home / "helpers").glob("*.json"))
        self.assertEqual(len(stored), 1)
        self.assertEqual(runtime._helpers_of(runtime.store.view(first).start), {"ci": "def f():\n    return 1\n"})
        (folder / "ci.py").write_text("def f():\n    return 2\n", encoding="utf-8")
        third = runtime.start("3")
        self.assertEqual(len(list((self.home / "helpers").glob("*.json"))), 2)
        self.assertEqual(runtime._helpers_of(runtime.store.view(second).start)["ci"], "def f():\n    return 1\n")   # what it started with
        self.assertEqual(runtime._helpers_of(runtime.store.view(third).start)["ci"], "def f():\n    return 2\n")
        stored[0].unlink()
        with self.assertRaises(StateError):
            runtime._helpers_of(runtime.store.view(first).start)


class Retention(Temp):
    """Executions of different ages, made by setting the time of their log
    files: what ``prune`` goes by."""

    def runtime(self) -> Runtime:
        runtime = Runtime(config_from_dict(DEMO_CONFIG, "test"), self.home, agent="test")
        self.addCleanup(runtime.close)
        return runtime

    def age(self, exec_id: str, days: float) -> None:
        path = self.home / "executions" / (exec_id + ".jsonl")
        then = time.time() - days * 86400
        os.utime(path, (then, then))

    def finished(self, runtime: Runtime, days: float, code: str = "1 + 1") -> str:
        exec_id = runtime.execute(code)["executionId"]
        self.age(exec_id, days)
        return exec_id

    def test_U9_old_finished_executions_go_with_their_side_files(self):
        runtime = self.runtime()
        old, recent = self.finished(runtime, 40), self.finished(runtime, 2)
        for folder, name in (("blobs", old + "-3.json"), ("outputs", old + "-4.txt"), ("blobs", recent + "-1.json")):
            (self.home / folder).mkdir(exist_ok=True)
            (self.home / folder / name).write_text("data")
        runtime.store.worker_log(old).write_text("worker output")
        preview = runtime.prune(max_age_days=30, max_executions=0, dry_run=True)
        self.assertEqual((preview["removed"], preview["kept"], preview["dryRun"]), (1, 1, True))
        self.assertGreater(preview["freedBytes"], 0)
        self.assertEqual(sorted(runtime.store.ids()), sorted([old, recent]))                 # a dry run removes nothing
        report = runtime.prune(max_age_days=30, max_executions=0)
        self.assertEqual((report["removed"], report["kept"]), (1, 1))
        self.assertEqual(runtime.store.ids(), [recent])
        left = sorted(p.name for folder in ("executions", "blobs", "outputs") for p in (self.home / folder).iterdir())
        self.assertEqual(left, sorted([recent + ".jsonl", recent + "-1.json"]))

    def test_U9_the_count_limit_keeps_the_newest(self):
        runtime = self.runtime()
        ids = [self.finished(runtime, days) for days in (5, 4, 3, 2, 1)]
        report = runtime.prune(max_age_days=0, max_executions=2)
        self.assertEqual((report["removed"], runtime.store.ids()), (3, ids[-2:]))
        self.assertEqual(runtime.prune(max_age_days=0, max_executions=0)["removed"], 0)       # both limits off: nothing goes

    def test_U9_what_is_never_removed_to_make_room(self):
        runtime = self.runtime()
        paused = runtime.execute("tools.demo.create_note(title='t', body='b')")["executionId"]
        self.age(paused, 3)
        live = runtime.start("1")
        runtime.store.append(live, {"type": "pass_start", "pass": 1, "pid": os.getpid()})
        (self.home / "executions" / (live + ".lock")).write_text(str(os.getpid()))             # held by a live process: this one
        self.age(live, 90)
        newest = [self.finished(runtime, 0) for _ in range(2)]
        runtime.prune(max_age_days=0, max_executions=2)
        self.assertEqual(sorted(runtime.store.ids()), sorted([paused, live] + newest))       # a pause waits for a person; a live run is in use
        runtime.prune(max_age_days=2, max_executions=0)
        self.assertEqual(sorted(runtime.store.ids()), sorted([live] + newest))               # the pause was older than the age limit
        (self.home / "executions" / (live + ".lock")).unlink()

    def test_U9_helper_snapshots_in_use_stay(self):
        folder = self.home / "codemode_helpers"
        folder.mkdir()
        (folder / "h.py").write_text("V = 1\n")
        runtime = Runtime(config_from_dict(dict(DEMO_CONFIG, helpers=str(folder)), "test"), self.home, agent="test")
        self.addCleanup(runtime.close)
        old = self.finished(runtime, 40)
        (folder / "h.py").write_text("V = 2\n")
        recent = self.finished(runtime, 1)
        self.assertEqual(len(list((self.home / "helpers").glob("*.json"))), 2)
        runtime.prune(max_age_days=30, max_executions=0)
        kept = [p.stem for p in (self.home / "helpers").glob("*.json")]
        self.assertEqual(kept, [runtime.store.view(recent).start["helpers_sha256"]])
        self.assertEqual(runtime.store.ids(), [recent])
        self.assertNotIn(old, runtime.store.ids())

    def test_U9_retention_runs_by_itself_but_not_on_every_run(self):
        config = config_from_dict(dict(DEMO_CONFIG, retention={"max_age_days": 30, "max_executions": 0}), "test")
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)
        old = self.finished(runtime, 40)                       # this run wrote the stamp; the record aged afterwards
        self.finished(runtime, 0)
        self.assertIn(old, runtime.store.ids())                # too soon since the last sweep
        stamp = self.home / "pruned.stamp"
        then = time.time() - 7 * 3600
        os.utime(stamp, (then, then))
        self.finished(runtime, 0)
        self.assertNotIn(old, runtime.store.ids())

    def test_U9_malformed_retention_is_a_config_error(self):
        for bad in ({"max_age_days": -1}, {"max_executions": "many"}, {"max_age": 3}, [], {"max_age_days": True}):
            with self.assertRaises(ConfigError, msg=repr(bad)):
                config_from_dict(dict(DEMO_CONFIG, retention=bad), "test")


class SharedDataFolder(Temp):
    def runtime(self, agent: str) -> Runtime:
        runtime = Runtime(config_from_dict(DEMO_CONFIG, "test"), self.home, agent=agent)
        self.addCleanup(runtime.close)
        return runtime

    def test_U10_last_is_the_callers_own_execution(self):
        alice, bob, nobody = self.runtime("alice"), self.runtime("bob"), self.runtime("anonymous")
        first = alice.execute("'from alice'")["executionId"]
        second = bob.execute("'from bob'")["executionId"]
        self.assertEqual(alice.get("last")["result"], "from alice")
        self.assertEqual(bob.get("last")["result"], "from bob")
        self.assertEqual(nobody.get("last")["executionId"], second)       # with no name, the newest of all, as before
        self.assertEqual(alice.get(second)["result"], "from bob")         # an id still reaches anyone's execution
        with self.assertRaises(NotFoundError) as caught:
            self.runtime("carol").get("last")
        self.assertIn("carol", caught.exception.message)
        self.assertNotEqual(first, second)

    def test_U10_writers_to_one_session_lose_nothing(self):
        store = SessionStore(self.home)
        errors = []

        def write(n: int) -> None:
            try:
                for i in range(10):
                    store.apply_delta("shared", {"k%d_%d" % (n, i): i}, [])
            except Exception as exc:  # collected: an assertion in a thread would be lost
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(store.load("shared")), 80)
        self.assertFalse(list((self.home / "sessions").glob("*.lock")))
        self.assertFalse(list((self.home / "sessions").glob("*.tmp")))

    def test_U10_a_session_lock_left_by_a_dead_process_is_cleared(self):
        store = SessionStore(self.home)
        store.apply_delta("s", {"a": 1}, [])
        (self.home / "sessions" / "s.json.lock").write_text(str(dead_pid()))
        store.apply_delta("s", {"b": 2}, ["a"])
        self.assertEqual(store.load("s"), {"b": 2})


class ServerLists(Temp):
    def test_U1_where_a_projects_server_list_is_found(self):
        project = self.home / "project"
        (project / ".editor-b").mkdir(parents=True)
        (project / ".editor-a").mkdir()
        (project / "docs").mkdir()
        self.assertIsNone(find_server_list(project))
        (project / "docs" / "mcp.json").write_text("{}")             # not a dot-folder: somebody's document
        (project / "mcp.json").write_text("{}")                      # not the name clients use in the root
        self.assertIsNone(find_server_list(project))
        (project / ".editor-b" / "mcp.json").write_text("{}")
        self.assertEqual(find_server_list(project), project / ".editor-b" / "mcp.json")
        (project / ".editor-a" / "mcp.json").write_text("{}")
        self.assertEqual(find_server_list(project), project / ".editor-a" / "mcp.json")    # by name, so the answer is always the same
        (project / ".mcp.json").write_text("{}")
        self.assertEqual(find_server_list(project), project / ".mcp.json")                 # the root one wins


class NeverStarted(Temp):
    def runtime(self) -> Runtime:
        return Runtime(config_from_dict(DEMO_CONFIG, "test"), self.home, agent="test")

    def test_R6_an_execution_whose_worker_is_gone_ends_as_interrupted_with_the_workers_output(self):
        runtime = self.runtime()
        self.addCleanup(runtime.close)
        exec_id = runtime.start("1 + 1")
        runtime.store.worker_log(exec_id).write_text("error: the config could not be read\n", encoding="utf-8")
        waiting = runtime.get(exec_id)
        self.assertEqual((waiting["status"], waiting["progress"]["phase"]), ("running", "starting"))  # inside the grace period
        payload = runtime.get(exec_id, worker_gone=True)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"]["type"], "Interrupted")
        self.assertIn("never started", payload["error"]["message"])
        self.assertIn("the config could not be read", payload["error"]["message"])
        # Settled once: asking again reads the same outcome, and a late
        # worker could not run it any more.
        self.assertEqual(runtime.get(exec_id)["error"]["type"], "Interrupted")

    def test_R6_the_grace_period_ends(self):
        runtime = self.runtime()
        self.addCleanup(runtime.close)
        exec_id = runtime.start("1 + 1")
        saved = runtime_module._START_GRACE_S
        runtime_module._START_GRACE_S = 0.0
        try:
            self.assertEqual(runtime.get(exec_id)["error"]["type"], "Interrupted")
        finally:
            runtime_module._START_GRACE_S = saved

    def test_R5_a_pass_whose_process_died_is_interrupted_and_its_lock_does_not_block(self):
        runtime = self.runtime()
        self.addCleanup(runtime.close)
        exec_id = runtime.start("tools.demo.list_notes()")
        gone = dead_pid()
        runtime.store.append(exec_id, {"type": "pass_start", "pass": 1, "pid": gone})
        (self.home / "executions" / (exec_id + ".lock")).write_text(str(gone))
        payload = runtime.get(exec_id)
        self.assertEqual(payload["error"]["type"], "Interrupted")
        self.assertIn("pid %d" % gone, payload["error"]["message"])
        self.assertFalse((self.home / "executions" / (exec_id + ".lock")).exists())


class HeldServer(McpConnector):
    """An MCP transport with no process: every call waits until it is let go,
    and the notifications sent are kept."""

    def __init__(self) -> None:
        super().__init__("held", {}, 5.0)
        self.release = threading.Event()
        self.waiting: list = []
        self.notes: list = []

    def _ensure(self) -> None:
        pass

    def _exchange(self, request: dict, timeout: float, on_progress: object) -> dict:
        self.waiting.append(request["id"])
        self.release.wait(10)
        return {"jsonrpc": "2.0", "id": request["id"], "result": {"content": []}}

    def _notify(self, method: str, params: dict) -> None:
        self.notes.append((method, params))


class SameStepInTwoExecutions(unittest.TestCase):
    def test_cancel_finds_the_request_of_its_own_execution(self) -> None:
        """M23: one process serves two executions, and both are at step 3.
        Cancelling step 3 of the first must name the first one's request: with
        on_abandon "restart", a cancel that found the other request would stop
        a server busy for the other execution."""
        server = HeldServer()
        first, second = CallContext("exec-a", "agent", 3, 5.0), CallContext("exec-b", "agent", 3, 5.0)
        threads = []
        for ctx in (first, second):  # one after the other: the second is the later entry
            thread = threading.Thread(target=server.call, args=("slow", {}, ctx), daemon=True)
            thread.start()
            threads.append(thread)
            deadline = time.monotonic() + 5
            while len(server.waiting) < len(threads) and time.monotonic() < deadline:
                time.sleep(0.01)
        try:
            self.assertEqual(len(server.waiting), 2)
            server.cancel(first)
            self.assertEqual(server.notes, [("notifications/cancelled", {"requestId": server.waiting[0], "reason": "the caller gave up on this call"})])
        finally:
            server.release.set()
            for thread in threads:
                thread.join(5)


class SlowJobAttribute:
    """Stands in for a Popen: reading its job handle takes a while, so two
    threads that read it without a lock both get it."""

    def __init__(self) -> None:
        self._job = 1234

    @property
    def _codemode_job(self) -> object:
        job = self._job
        time.sleep(0.2)
        return job

    @_codemode_job.setter
    def _codemode_job(self, value: object) -> None:
        self._job = value


class JobHandleClosedOnce(unittest.TestCase):
    def test_two_threads_close_one_handle_once(self) -> None:
        """M24: a watch thread stops a server while close() lets go of it.
        Exactly one of them may close the job handle."""
        closed: list = []

        class Kernel:
            def CloseHandle(self, handle: object) -> int:
                closed.append(handle)
                return 1

            def TerminateJobObject(self, handle: object, code: int) -> int:
                return 1

        real = procutil._kernel32
        procutil._kernel32 = Kernel  # type: ignore[assignment]
        try:
            popen = SlowJobAttribute()
            threads = [threading.Thread(target=procutil._end_job, args=(popen,)), threading.Thread(target=procutil.release, args=(popen,))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
        finally:
            procutil._kernel32 = real  # type: ignore[assignment]
        self.assertEqual(closed, [1234])
class _Copy(Connector):
    """One copy of a server in a pool: a call waits until ``release`` is
    set, or ends as the test says."""

    def __init__(self, release: threading.Event, outcome: Any = "done") -> None:
        self.release = release
        self.outcome = outcome
        self.calls: List[str] = []

    def call(self, tool, args, ctx):
        self.calls.append(tool)
        if tool == "long":
            self.release.wait(10)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class PoolOfCopies(unittest.TestCase):
    """M20: what the gateway giving up on a call does to a pool of copies."""

    @staticmethod
    def ctx(seq: int, timeout_s: float = 5.0) -> CallContext:
        return CallContext("ex_test", "test", seq, timeout_s)

    def test_M20_a_call_that_finds_no_free_copy_fails_in_its_time_and_never_starts(self):
        release = threading.Event()
        copy = _Copy(release)
        pool = StdioPool("srv", 1, lambda: copy)
        # The gateway gave up on this one and freed its place; the copy is
        # still busy with it.
        holder = threading.Thread(target=pool.call, args=("long", {}, self.ctx(1)), daemon=True)
        holder.start()
        self.addCleanup(holder.join, 10)
        self.addCleanup(release.set)
        deadline = time.monotonic() + 5
        while copy.calls != ["long"] and time.monotonic() < deadline:
            time.sleep(0.01)
        began = time.monotonic()
        with self.assertRaises(ToolFailure) as caught:
            pool.call("short", {}, self.ctx(2, timeout_s=0.3))
        self.assertLess(time.monotonic() - began, 3)                    # it did not wait for the copy
        self.assertEqual(caught.exception.kind, "ToolTimeout")
        self.assertIn("no copy", caught.exception.message)
        self.assertIn("not started", caught.exception.message)
        self.assertTrue(getattr(caught.exception, "never_started", False))
        release.set()
        holder.join(10)
        self.assertEqual(copy.calls, ["long"])                          # the short call never ran, not even later
        self.assertEqual(pool.call("short", {}, self.ctx(3)), "done")   # and the pool works on

    def test_M20_a_copy_whose_call_timed_out_is_used_last_and_trusted_again_after_an_answer(self):
        release = threading.Event()
        release.set()
        made: List[_Copy] = []

        def make() -> _Copy:
            made.append(_Copy(release))
            return made[-1]

        pool = StdioPool("srv", 2, make)
        made[0].outcome = ToolFailure("ToolTimeout", "did not answer")
        with self.assertRaises(ToolFailure):
            pool.call("slow", {}, self.ctx(1))
        made[0].outcome = "first again"
        self.assertEqual(pool.call("next", {}, self.ctx(2)), "done")    # a new copy, not the one that timed out
        self.assertEqual(len(made), 2)
        self.assertEqual(made[1].calls, ["next"])
        # Copy 1 busy: copy 0 is all there is, and its answer trusts it again.
        hold = threading.Event()
        made[1].release = hold
        holder = threading.Thread(target=pool.call, args=("long", {}, self.ctx(3)), daemon=True)
        holder.start()
        self.addCleanup(holder.join, 10)
        self.addCleanup(hold.set)
        deadline = time.monotonic() + 5
        while made[1].calls != ["next", "long"] and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(pool.call("x", {}, self.ctx(4)), "first again")
        hold.set()
        holder.join(10)
        self.assertEqual(pool.call("y", {}, self.ctx(5)), "first again")  # first in order once trusted
        self.assertEqual(made[0].calls, ["slow", "x", "y"])


class SerialTurns(Temp):
    """M21: a serial call's turn, on the paths where the gateway gives up."""

    def test_M21_a_call_given_up_on_while_it_waits_for_its_turn_does_not_keep_it(self):
        config = config_from_dict({
            "connectors": {"holder": {"type": "chaos", "serial": ["hold"]}},
            "policy": {"default": "allow"},
            "limits": {"timeout_s": 3, "call_timeouts": {"holder.hold": 1}},
        }, "test")
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)
        first = runtime.execute('''
try:
    tools.holder.hold(seconds=4)  # given up on at about 1.5 s; the tool goes on to 4 s, holding the turn
    first = "no error"
except ToolError as error:
    first = error.kind
try:
    tools.holder.hold(seconds=0.1)  # waits for the turn; the program's 3 s run out first
    second = "no error"
except ToolError as error:
    second = error.message
[first, second]
''')
        self.assertEqual(first["result"][0], "ToolTimeout", first)
        self.assertIn("never started", first["result"][1])
        self.assertIn("serial", first["result"][1])
        # The waiting call gets the turn once the first has ended, sees it was
        # given up on, and gives it back: a later execution in the same
        # process (as in serve) gets it.
        later = runtime.execute("tools.holder.hold(seconds=0.1)")
        self.assertEqual(later.get("result"), {"seconds": 0.1, "beside": 0}, later)


class WarmPoolAndLazyStateAndDaemon(Temp):
    """P20, P22, P23, P24: warm sandbox pool, lazy state replay, batch describe, daemon."""

    def test_P20_warm_sandbox_pool_isolates_and_cleans_up(self):
        config = config_from_dict({"connectors": {"demo": {"type": "demo"}}, "policy": {"default": "allow"}}, "test")
        runtime = Runtime(config, self.home, agent="test")
        runtime.executor.set_warm_pool(True)
        self.addCleanup(runtime.close)
        # Wait briefly for background warmup so the next call hits the standby.
        deadline = time.monotonic() + 5.0
        while runtime.executor._standby is None and time.monotonic() < deadline:
            time.sleep(0.02)
        r1 = runtime.execute("secret_x = 99; secret_x")
        self.assertEqual(r1.get("result"), 99)
        deadline = time.monotonic() + 5.0
        while runtime.executor._standby is None and time.monotonic() < deadline:
            time.sleep(0.02)
        r2 = runtime.execute("'secret_x' in globals()")
        self.assertIs(r2.get("result"), False)
        runtime.close()
        self.assertIsNone(runtime.executor._standby)

    def test_P22_lazy_large_state_preserves_untouched_and_replays(self):
        config = config_from_dict({"connectors": {"demo": {"type": "demo"}}, "policy": {"default": "allow"}}, "test")
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)
        big = "z" * 12000
        r1 = runtime.execute('state["big"] = args["big"]; state["small"] = 1; "ok"', args={"big": big})
        self.assertEqual(r1.get("status"), "completed")

        # Run a program that does NOT read state["big"], only checks membership and modifies small.
        r2 = runtime.execute('has = ("big" in state); state["small"] = 2; [has, len(state)]')
        self.assertEqual(r2.get("result"), [True, 2])
        entries2 = runtime.store.read(r2["executionId"])
        self.assertFalse(any(e.get("kind") == "state_get" for e in entries2))
        self.assertTrue(runtime.verify(r2["executionId"])["verified"])

        # Run a program that DOES read state["big"], then verify deterministic replay.
        r3 = runtime.execute('len(state["big"]) + state["small"]')
        self.assertEqual(r3.get("result"), 12002)
        entries3 = runtime.store.read(r3["executionId"])
        self.assertTrue(any(e.get("kind") == "state_get" and e.get("name") == "big" for e in entries3))
        self.assertTrue(runtime.verify(r3["executionId"])["verified"])

    def test_P23_batch_describe_and_search_describe_replay(self):
        config = config_from_dict({"connectors": {"demo": {"type": "demo"}}, "policy": {"default": "allow"}}, "test")
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)
        r = runtime.execute('''
hits = search("note", describe=True, limit=2)
many = describe(["demo.list_notes", "demo.read_note", "demo.nope"])
[len(hits), "params" in many["demo.read_note"], "inputSchema" not in many["demo.read_note"], "error" in many["demo.nope"]]
''')
        self.assertEqual(r.get("status"), "completed", r)
        self.assertEqual(r.get("result"), [2, True, True, True])
        self.assertTrue(runtime.verify(r["executionId"])["verified"])

    def test_P24_local_daemon_lifecycle_and_auth(self):
        from codemode_runtime import daemon

        config = config_from_dict({"connectors": {"demo": {"type": "demo"}}, "policy": {"default": "allow"}}, "test")
        runtime = Runtime(config, self.home, agent="test")
        t = threading.Thread(target=daemon.serve_daemon, args=(runtime, 10.0), daemon=True)
        t.start()
        self.addCleanup(lambda: daemon.daemon_stop(self.home))

        deadline = time.monotonic() + 5.0
        st = {"running": False}
        while time.monotonic() < deadline:
            st = daemon.daemon_status(self.home)
            if st.get("running"):
                break
            time.sleep(0.02)
        self.assertTrue(st.get("running"))

        res = daemon.daemon_request(self.home, {"op": "run", "code": "len(tools.demo.list_notes())"})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res["payload"]["result"], 10)

        # Bad token must be rejected.
        info = daemon.read_info(self.home)
        assert info is not None
        import socket as _sock
        with _sock.create_connection(("127.0.0.1", int(info["port"])), timeout=2.0) as s:
            s.sendall(b'{"token":"wrong","op":"ping"}\n')
            bad = json.loads(s.recv(4096).decode("utf-8"))
        self.assertFalse(bad.get("ok"))
        self.assertEqual(bad["error"]["type"], "Unauthorized")

        stopped = daemon.daemon_stop(self.home)
        self.assertTrue(stopped.get("stopped"))
        t.join(timeout=5.0)
        self.assertFalse(daemon.info_path(self.home).exists())

    def test_P25_http_pool_retries_only_safe_methods_on_dropped_keepalive(self):
        import socket as _sock
        import urllib.error as _uerr
        from codemode_runtime.connectors.http_pool import HttpConnectionPool

        def run_sequence(method: str):
            hits: List[str] = []
            srv = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
            srv.bind(("127.0.0.1", 0))
            srv.listen(4)
            srv.settimeout(5.0)
            port = srv.getsockname()[1]

            def serve() -> None:
                try:
                    # Conn 1: serve warm request, then read 2nd request completely and drop without replying.
                    c1, _ = srv.accept()
                    with c1:
                        c1.settimeout(2.0)
                        req1 = _read_http_request(c1)
                        if req1:
                            hits.append("warm:" + req1.decode("ascii", "replace").splitlines()[0])
                            c1.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                        try:
                            req2 = _read_http_request(c1)
                            if req2:
                                hits.append("drop:" + req2.decode("ascii", "replace").splitlines()[0])
                        except OSError:
                            pass
                    # If the client retries on a 2nd socket, answer it.
                    srv.settimeout(0.4)
                    try:
                        c2, _ = srv.accept()
                    except _sock.timeout:
                        return
                    with c2:
                        c2.settimeout(2.0)
                        req3 = _read_http_request(c2)
                        if req3:
                            hits.append("retry:" + req3.decode("ascii", "replace").splitlines()[0])
                            c2.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nretry")
                except OSError:
                    pass
                finally:
                    srv.close()

            th = threading.Thread(target=serve, daemon=True)
            th.start()
            pool = HttpConnectionPool()
            try:
                with pool.open("GET", "http://127.0.0.1:%d/warm" % port, {}, None, 2.0) as r1:
                    self.assertEqual(r1.read(), b"ok")
                if method == "GET":
                    with pool.open("GET", "http://127.0.0.1:%d/item" % port, {}, None, 2.0) as r2:
                        body = r2.read()
                    self.assertEqual(body, b"retry")
                else:
                    with self.assertRaises(_uerr.URLError):
                        pool.open(method, "http://127.0.0.1:%d/item" % port, {}, b"{}", 2.0)
            finally:
                pool.close()
                th.join(timeout=5.0)
            return hits

        get_hits = run_sequence("GET")
        self.assertEqual(len([h for h in get_hits if "/item" in h]), 2, get_hits)

        for unsafe in ("POST", "DELETE"):
            unsafe_hits = run_sequence(unsafe)
            self.assertEqual(len([h for h in unsafe_hits if "/item" in h]), 1, (unsafe, unsafe_hits))

    def test_P26_mcp_http_and_sse_block_redirects_even_under_proxy(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from codemode_runtime.connectors.mcp_http import McpHttpConnector, McpSseConnector

        target_headers: List[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:%d/secret" % self.server.server_port)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/secret":
                    target_headers.append(self.headers.get("Authorization") or "")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, fmt: str, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_port
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        base = "http://127.0.0.1:%d" % port
        headers = {"Authorization": "Bearer super-secret-token"}

        http_conn = McpHttpConnector("r", {"type": "mcp-http", "url": base + "/redirect", "headers": headers}, 2.0)
        self.addCleanup(http_conn.close)
        http_conn._pool.should_bypass = lambda _scheme: True  # exercise urllib proxy path
        with self.assertRaises(ToolFailure) as ctx1:
            http_conn.list_tools()
        self.assertIn("302", ctx1.exception.message)
        self.assertEqual(target_headers, [])

        sse_conn = McpSseConnector("s", {"type": "mcp-sse", "url": base + "/sse", "headers": headers}, 2.0)
        sse_conn._post_url = base + "/redirect"
        with self.assertRaises(ToolFailure) as ctx2:
            sse_conn._send({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertIn("302", ctx2.exception.message)
        self.assertEqual(target_headers, [])

        from codemode_runtime.connectors.openapi import OpenApiConnector

        api_conn = OpenApiConnector("a", {"spec": "unused.json"}, 2.0)
        self.addCleanup(api_conn.close)
        api_conn._pool.should_bypass = lambda _scheme: True
        with self.assertRaises(ToolFailure) as ctx3:
            api_conn._send("POST /redirect", "POST", base + "/redirect", base, headers, b"{}", 2.0)
        self.assertIn("302", ctx3.exception.message)
        self.assertEqual(target_headers, [])

    def test_P27_daemon_delivery_error_oversize_and_config_stamp(self):
        import socket as _sock
        from codemode_runtime import cli, daemon
        from codemode_runtime.config import load_config

        cfg_path = self.home / "codemode.json"
        cfg_path.write_text(json.dumps({"connectors": {"demo": {"type": "demo"}}, "policy": {"default": "allow"}}), encoding="utf-8")
        config = load_config(cfg_path)
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)

        # (a) Mock daemon answers ping, receives run request, then drops socket without replying.
        srv = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        srv.settimeout(5.0)
        port = srv.getsockname()[1]
        stop_mock = threading.Event()
        seen_ops: List[str] = []

        def mock_daemon() -> None:
            try:
                while not stop_mock.is_set():
                    try:
                        c, _ = srv.accept()
                    except _sock.timeout:
                        continue
                    with c:
                        line = c.recv(65536).decode("utf-8", "replace").strip()
                        if not line:
                            continue
                        req = json.loads(line)
                        op = req.get("op")
                        seen_ops.append(str(op))
                        if op == "ping":
                            c.sendall(json.dumps({"ok": True, "payload": {"pid": os.getpid()}}).encode("utf-8") + b"\n")
                        elif op == "oversize":
                            c.sendall((b'{"ok":true,"payload":{"x":"' + b"a" * 4096 + b'"}}\n'))
                        # op == "run": intentionally close without replying
            except OSError:
                pass
            finally:
                srv.close()

        th = threading.Thread(target=mock_daemon, daemon=True)
        th.start()
        self.addCleanup(lambda: (stop_mock.set(), th.join(timeout=3.0)))

        daemon._write_info(daemon.info_path(self.home), {
            "pid": os.getpid(),
            "port": port,
            "token": "tok",
            "config": str(cfg_path),
            "config_stamp": daemon.config_stamp(cfg_path),
            "started_at": time.time(),
            "idle_s": 60.0,
        })

        with self.assertRaises(daemon.DaemonDeliveryError):
            cli._via_daemon(runtime, {"op": "run", "code": "1 + 1"})
        self.assertIn("run", seen_ops)

        with self.assertRaises(daemon.DaemonDeliveryError) as ov:
            daemon.daemon_request(self.home, {"op": "oversize"}, max_response_bytes=1024)
        self.assertIn("exceeded", ov.exception.message)

        # (b) Config stamp changes when config file is edited.
        before = daemon.config_stamp(cfg_path)
        self.assertIsNotNone(before)
        time.sleep(0.02)
        cfg_path.write_text(json.dumps({"connectors": {"demo": {"type": "demo"}}, "policy": {"default": "deny"}}), encoding="utf-8")
        after = daemon.config_stamp(cfg_path)
        self.assertNotEqual(before, after)
        stop_mock.set()
        try:
            daemon.info_path(self.home).unlink()
        except OSError:
            pass

        # (c) spawn_detached creates missing parent directories for its log file.
        nested_log = self.home / "fresh_dir" / "sub" / "worker.log"
        pid = procutil.spawn_detached([sys.executable, "-c", "print('ok')"], str(nested_log))
        self.assertIsInstance(pid, int)
        deadline = time.monotonic() + 3.0
        while (not nested_log.exists() or procutil.pid_alive(pid)) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(nested_log.is_file())

    def test_P28_sandbox_check_mode_never_executes_program(self):
        from codemode_runtime.executor import RUNNER_SOURCE, SubprocessExecutor

        executor = SubprocessExecutor()
        proc = executor.start()
        try:
            proc.send({"op": "init", "runner": RUNNER_SOURCE})
            ready = proc.recv(5.0)
            self.assertEqual(ready.get("op"), "ready")
            proc.send({
                "op": "run",
                "code": "raise RuntimeError('must not run')",
                "state": {},
                "args": {},
                "helpers": {},
                "check": True,
            })
            frame = proc.recv(5.0)
            self.assertEqual(frame.get("op"), "done")
            self.assertIs(frame.get("ok"), True)
            self.assertIsInstance(frame.get("result"), dict)
        finally:
            proc.kill()
            executor.close()

    def test_P30_commands_per_tool_serial_and_child_output(self):
        trace_file = self.home / "serial_trace.txt"
        serial_script = (
            "import sys, time, pathlib;"
            "p = pathlib.Path(sys.argv[1]);"
            "f = p.open('a', encoding='utf-8'); f.write('start\\n'); f.close();"
            "time.sleep(0.15);"
            "f = p.open('a', encoding='utf-8'); f.write('end\\n'); f.close();"
            "print('done')"
        )
        child_script = (
            "import subprocess, sys;"
            "r = subprocess.run([sys.executable, '-c', 'print(\"from-grandchild\")'], capture_output=True, text=True);"
            "print(r.stdout.strip())"
        )
        config = config_from_dict({
            "connectors": {
                "ci": {
                    "type": "commands",
                    "tools": {
                        "slow_serial": {
                            "command": [sys.executable, "-c", serial_script, str(trace_file)],
                            "serial": True,
                        },
                        "with_child": {
                            "command": [sys.executable, "-c", child_script],
                        },
                    },
                }
            },
            "policy": {"default": "allow"},
        }, "test")
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)

        res = runtime.execute('''
out = parallel([
    ("ci.slow_serial", {}),
    ("ci.slow_serial", {}),
    ("ci.with_child", {}),
])
[o["stdout"].strip() for o in out]
''')
        self.assertEqual(res.get("status"), "completed", res)
        self.assertEqual(res.get("result"), ["done", "done", "from-grandchild"])
        events = trace_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(events, ["start", "end", "start", "end"], events)

    def test_P31_max_result_chars_zero_unlimited_and_minus_one_cuts_all(self):
        cfg_zero = config_from_dict({
            "connectors": {"demo": {"type": "demo"}},
            "policy": {"default": "allow"},
            "limits": {"max_result_chars": 0},
        }, "test")
        rt_zero = Runtime(cfg_zero, self.home / "z", agent="test")
        self.addCleanup(rt_zero.close)
        r_big = rt_zero.execute("'x' * 40000")
        self.assertEqual(r_big.get("status"), "completed")
        self.assertFalse(r_big.get("resultTruncated", False))
        self.assertEqual(len(r_big.get("result", "")), 40000)

        cfg_cut = config_from_dict({
            "connectors": {"demo": {"type": "demo"}},
            "policy": {"default": "allow"},
            "limits": {"max_result_chars": -1},
        }, "test")
        rt_cut = Runtime(cfg_cut, self.home / "c", agent="test")
        self.addCleanup(rt_cut.close)
        r_small = rt_cut.execute("{'a': 1}")
        self.assertEqual(r_small.get("status"), "completed")
        self.assertTrue(r_small.get("resultTruncated"))

    def test_P32_tool_examples_in_describe(self):
        config = config_from_dict({
            "connectors": {
                "ci": {
                    "type": "commands",
                    "tools": {
                        "greet": {
                            "description": "Say hello.",
                            "command": [sys.executable, "-c", "print('hi')", "{who}"],
                            "params": {"who": {"type": "string"}},
                            "examples": [{"who": "world"}],
                        }
                    },
                }
            },
            "policy": {"default": "allow"},
        }, "test")
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)
        full = runtime.describe("ci.greet", compact=False)
        compact = runtime.describe("ci.greet", compact=True)
        self.assertEqual(full.get("examples"), [{"who": "world"}])
        self.assertEqual(compact.get("examples"), [{"who": "world"}])

    def test_P33_programmatic_catalog_query_and_replay(self):
        config = config_from_dict(DEMO_CONFIG, "test")
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)
        res = runtime.execute('''
all_tools = catalog()
demo_tools = catalog("demo")
allowed = [t["path"] for t in demo_tools if t["policy"] == "allow"]
missing_ok = False
try:
    catalog("no_such_ns")
except ToolError:
    missing_ok = True
{"n_all": len(all_tools), "n_demo": len(demo_tools), "allowed": allowed, "missing_ok": missing_ok}
''')
        self.assertEqual(res.get("status"), "completed", res)
        self.assertGreater(res["result"]["n_demo"], 0)
        self.assertIn("demo.list_notes", res["result"]["allowed"])
        self.assertNotIn("demo.delete_note", res["result"]["allowed"])
        self.assertTrue(res["result"]["missing_ok"])
        self.assertTrue(runtime.verify(res["executionId"])["verified"])

    def test_P34_mcp_expose_direct_honors_policy_and_logs(self):
        from codemode_runtime.mcp_server import McpServer

        cfg = config_from_dict({
            "connectors": {"demo": {"type": "demo"}},
            "policy": {"default": "ask", "allow": ["demo.list_notes"], "deny": ["demo.delete_note"]},
            "mcp": {"expose_direct": ["demo.list_notes", "demo.delete_note"]},
        }, "test")
        runtime = Runtime(cfg, self.home, agent="test")
        self.addCleanup(runtime.close)

        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        fin = os.fdopen(in_r, "rb", buffering=0)
        fout = os.fdopen(out_w, "wb", buffering=0)
        win = os.fdopen(in_w, "wb", buffering=0)
        rout = os.fdopen(out_r, "rb")

        server = McpServer(runtime, fin, fout)
        th = threading.Thread(target=server.serve, daemon=True)
        th.start()

        def rpc(req_id: int, method: str, params: Any = None) -> dict:
            msg = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                msg["params"] = params
            win.write(json.dumps(msg).encode("utf-8") + b"\n")
            win.flush()
            return json.loads(rout.readline().decode("utf-8"))

        try:
            listed = rpc(1, "tools/list")["result"]["tools"]
            names = [t["name"] for t in listed]
            self.assertEqual(names[0], "execute")
            self.assertIn("demo__list_notes", names)
            self.assertIn("demo__delete_note", names)
            self.assertNotIn("approve", names)

            ok_resp = rpc(2, "tools/call", {"name": "demo__list_notes", "arguments": {}})["result"]
            self.assertFalse(ok_resp["isError"], ok_resp)
            self.assertEqual(len(ok_resp["structuredContent"]["result"]), 10)

            deny_resp = rpc(3, "tools/call", {"name": "demo__delete_note", "arguments": {"id": "1"}})["result"]
            self.assertTrue(deny_resp["isError"], deny_resp)
            self.assertIn("denied", json.dumps(deny_resp))

            bad_resp = rpc(4, "tools/call", {"name": "approve", "arguments": {}})
            self.assertIn("error", bad_resp)
        finally:
            try:
                win.close()
            except OSError:
                pass
            th.join(timeout=5.0)
            for stream in (fin, fout, rout):
                try:
                    stream.close()
                except OSError:
                    pass

    def test_P35_last_args_example_cached_and_redacted(self):
        config = config_from_dict({
            "connectors": {
                "ci": {
                    "type": "commands",
                    "tools": {
                        "run": {
                            "description": "Echo inputs.",
                            "command": [sys.executable, "-c", "print('ok')", "{query}", "{api_key}"],
                            "params": {"query": {"type": "string"}, "api_key": {"type": "string"}},
                        }
                    },
                }
            },
            "policy": {"default": "allow"},
        }, "test")
        runtime = Runtime(config, self.home, agent="test")
        self.addCleanup(runtime.close)

        res = runtime.execute('tools.ci.run(query="hello", api_key="secret-val-123")["ok"]')
        self.assertEqual(res.get("result"), True, res)
        desc = runtime.describe("ci.run", compact=True)
        self.assertEqual(desc.get("lastArgsExample"), {"query": "str[5]", "api_key": "[redacted]"})

    def test_P36_multi_standby_warm_pool_lifecycle(self):
        from codemode_runtime.executor import SubprocessExecutor

        ex = SubprocessExecutor(warm_pool=True, warm_pool_size=2)
        self.addCleanup(ex.close)
        deadline = time.monotonic() + 10.0
        while len(ex._standbys) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(ex._standbys), 2)

        p1, ready1 = ex.acquire()
        p2, ready2 = ex.acquire()
        try:
            self.assertTrue(ready1)
            self.assertTrue(ready2)
        finally:
            p1.kill()
            p2.kill()
        ex.close()
        self.assertEqual(len(ex._standbys), 0)

    def test_P37_compact_results_lossless_columnar_mode(self):
        cfg = config_from_dict({
            "connectors": {"demo": {"type": "demo"}},
            "policy": {"default": "allow"},
            "compact_results": True,
        }, "test")
        runtime = Runtime(cfg, self.home, agent="test")
        self.addCleanup(runtime.close)

        res = runtime.execute("tools.demo.list_notes()")
        self.assertEqual(res.get("status"), "completed", res)
        self.assertTrue(res.get("resultCompact"))
        packed = res.get("result")
        self.assertIn("$cols", packed)
        self.assertIn("$rows", packed)
        reconstructed = [dict(zip(packed["$cols"], row)) for row in packed["$rows"]]
        full = runtime.get(res["executionId"], full=True)["result"]
        self.assertEqual(reconstructed, full)

    def test_P38_executor_max_frame_bytes_scales_with_max_value_bytes(self):
        cfg = config_from_dict({
            "connectors": {"demo": {"type": "demo"}},
            "limits": {"max_value_bytes": 20_000_000},
        }, "test")
        rt = Runtime(cfg, self.home, agent="test")
        self.addCleanup(rt.close)
        self.assertGreaterEqual(rt.executor._max_frame_bytes, 40_000_000)

    def test_P39_llm_agent_blocks_redirects_and_sse_blocks_cross_origin(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from codemode_runtime import llm_agent
        from codemode_runtime.connectors.mcp_http import McpSseConnector

        secret_hits: List[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/sse":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b"event: endpoint\ndata: http://evil.example/post\n\n")
                    self.wfile.flush()
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                if self.path.endswith("/chat/completions"):
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:%d/secret" % self.server.server_port)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/secret":
                    secret_hits.append(self.headers.get("Authorization") or "")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "15")
                self.end_headers()
                self.wfile.write(b'{"choices":[{}]}')

            def log_message(self, fmt: str, *args: Any) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_port
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        base = "http://127.0.0.1:%d" % port
        with self.assertRaises(llm_agent.ModelEndpointError) as ctx_llm:
            llm_agent._chat({"base_url": base, "model": "test-model", "api_key": "sk-top-secret", "timeout_s": 2.0}, [{"role": "user", "content": "hi"}], "{}")
        self.assertIn("302", ctx_llm.exception.message)
        self.assertEqual(secret_hits, [])

        sse = McpSseConnector("s", {"type": "mcp-sse", "url": base + "/sse"}, 2.0)
        self.addCleanup(sse.close)
        with self.assertRaises(ToolFailure) as ctx_sse:
            sse.list_tools()
        self.assertIn("cross-origin", ctx_sse.exception.message.lower())

    def test_P40_http_pool_discards_closed_idle_socket_before_post(self):
        import select as _select
        import socket as _sock
        from codemode_runtime.connectors.http_pool import HttpConnectionPool

        srv = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv.settimeout(5.0)
        port = srv.getsockname()[1]
        c1_closed = threading.Event()

        def serve() -> None:
            try:
                c1, _ = srv.accept()
                with c1:
                    _read_http_request(c1)
                    c1.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                c1_closed.set()
                c2, _ = srv.accept()
                with c2:
                    _read_http_request(c2)
                    c2.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\n\r\ncreated")
            finally:
                srv.close()

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        pool = HttpConnectionPool()
        try:
            with pool.open("GET", "http://127.0.0.1:%d/warm" % port, {}, None, 2.0) as r1:
                self.assertEqual(r1.read(), b"ok")
            self.assertTrue(c1_closed.wait(2.0))
            idle_bucket = next(iter(pool._idle.values()), [])
            if idle_bucket:
                _select.select([idle_bucket[0][0].sock], [], [], 2.0)
            with pool.open("POST", "http://127.0.0.1:%d/create" % port, {}, b"{}", 2.0) as r2:
                self.assertEqual(r2.read(), b"created")
        finally:
            pool.close()
            th.join(timeout=5.0)

    def test_P41_daemon_refuses_stop_while_busy(self):
        from codemode_runtime import daemon

        marker = self.home / "started.flag"
        release_flag = self.home / "release.flag"
        wait_script = (
            "import pathlib, sys, time\n"
            "pathlib.Path(sys.argv[1]).write_text('1')\n"
            "dl = time.monotonic() + 5.0\n"
            "while not pathlib.Path(sys.argv[2]).exists() and time.monotonic() < dl:\n"
            "    time.sleep(0.02)\n"
            "print('done')\n"
        )
        cfg = config_from_dict({
            "connectors": {
                "ci": {
                    "type": "commands",
                    "tools": {"hold": {"command": [sys.executable, "-c", wait_script, str(marker), str(release_flag)]}},
                }
            },
            "policy": {"default": "allow"},
        }, "test")
        rt = Runtime(cfg, self.home, agent="test")
        t_srv = threading.Thread(target=daemon.serve_daemon, args=(rt, 15.0), daemon=True)
        t_srv.start()
        self.addCleanup(lambda: (release_flag.write_text("1"), daemon.daemon_stop(self.home, force=True)))

        dl = time.monotonic() + 5.0
        while time.monotonic() < dl and not daemon.daemon_status(self.home).get("running"):
            time.sleep(0.02)

        op_result: List[dict] = []
        t_op = threading.Thread(target=lambda: op_result.append(daemon.daemon_request(self.home, {"op": "run", "code": "tools.ci.hold()['ok']"})), daemon=True)
        t_op.start()

        dl = time.monotonic() + 5.0
        while not marker.exists() and time.monotonic() < dl:
            time.sleep(0.02)
        self.assertTrue(marker.exists())

        busy_stop = daemon.daemon_stop(self.home)
        self.assertEqual(busy_stop.get("stopped"), False, busy_stop)
        self.assertGreaterEqual(int(busy_stop.get("running", 0)), 1)

        release_flag.write_text("1")
        t_op.join(timeout=5.0)
        self.assertTrue(op_result and op_result[0].get("ok"), op_result)

        idle_stop = daemon.daemon_stop(self.home)
        self.assertEqual(idle_stop.get("stopped"), True, idle_stop)
        t_srv.join(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
