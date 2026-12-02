# SPDX-License-Identifier: MIT
"""Optional local idle-timeout daemon for CLI callers.

Keeps connectors (including slow-to-start stdio MCP servers) and a pre-warmed
sandbox process alive between ``codemode run --daemon`` / ``search --daemon`` /
``describe --daemon`` invocations, then shuts down cleanly after ``idle_s``
seconds of inactivity.

Listens on ``127.0.0.1`` with an OS-assigned ephemeral port and a random
per-instance secret token written to ``<home>/daemon.json``.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from . import procutil
from .errors import CodemodeError, NotFoundError, ToolFailure, UsageError
from .jsonutil import dumps_line
from .runtime import Runtime

_MAX_REQ_BYTES = 16 * 1024 * 1024


def info_path(home: Path) -> Path:
    return Path(home) / "daemon.json"


def _write_info(path: Path, data: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("%s.%d.tmp" % (path.name, os.getpid()))
    tmp.write_text(json.dumps(data, ensure_ascii=True, separators=(",", ":")), encoding="ascii")
    if not procutil.IS_WINDOWS:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, path)


def read_info(home: Path) -> Optional[Dict[str, Any]]:
    path = info_path(home)
    try:
        data = json.loads(path.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("port") or not data.get("token"):
        return None
    pid = data.get("pid")
    if isinstance(pid, int) and not procutil.pid_alive(pid):
        try:
            path.unlink()
        except OSError:
            pass
        return None
    return data


def daemon_request(home: Path, req: Dict[str, Any], timeout_s: float = 120.0) -> Dict[str, Any]:
    info = read_info(home)
    if info is None:
        raise ConnectionRefusedError("no daemon running")
    payload = dict(req, token=info["token"])
    with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=max(0.5, float(timeout_s))) as sock:
        sock.settimeout(max(0.5, float(timeout_s)))
        sock.sendall(dumps_line(payload))
        buf = bytearray()
        while len(buf) <= _MAX_REQ_BYTES:
            chunk = sock.recv(65536)
            if not chunk:
                break
            nl = chunk.find(b"\n")
            if nl != -1:
                buf.extend(chunk[:nl])
                break
            buf.extend(chunk)
    return json.loads(buf.decode("utf-8"))


def daemon_status(home: Path) -> Dict[str, Any]:
    info = read_info(home)
    if info is None:
        return {"running": False}
    try:
        resp = daemon_request(home, {"op": "ping"}, timeout_s=2.0)
        if resp.get("ok"):
            out = dict(resp.get("payload") or {})
            out["running"] = True
            out["port"] = info["port"]
            out["idleS"] = info.get("idle_s")
            return out
    except (OSError, ValueError):
        pass
    return {"running": False}


def daemon_stop(home: Path) -> Dict[str, Any]:
    info = read_info(home)
    if info is None:
        return {"stopped": False, "reason": "not running"}
    try:
        daemon_request(home, {"op": "stop"}, timeout_s=3.0)
    except (OSError, ValueError):
        pass
    deadline = time.monotonic() + 3.0
    pid = info.get("pid")
    while time.monotonic() < deadline:
        if not info_path(home).is_file() and (not isinstance(pid, int) or not procutil.pid_alive(pid)):
            return {"stopped": True, "pid": pid}
        time.sleep(0.05)
    return {"stopped": not info_path(home).is_file(), "pid": pid}


def start_daemon(runtime: Runtime, idle_s: float = 300.0) -> Dict[str, Any]:
    status = daemon_status(runtime.home)
    if status.get("running"):
        return status
    package = os.path.dirname(os.path.abspath(__file__))
    argv = [sys.executable, os.path.join(package, "__main__.py")]
    if runtime.config.path is not None:
        argv += ["--config", str(runtime.config.path)]
    argv += ["--home", os.path.abspath(str(runtime.home)), "--agent=" + runtime.agent, "daemon", "run", "--idle-s", str(idle_s)]
    root = str(runtime.config.root) if runtime.config.root is not None else None
    log_path = os.path.join(str(runtime.home), "daemon.log")
    procutil.spawn_detached(argv, log_path, cwd=root)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        status = daemon_status(runtime.home)
        if status.get("running"):
            return status
        time.sleep(0.05)
    raise UsageError("daemon did not become ready within 5s", hint="Check %s for details." % log_path)


def _handle_op(runtime: Runtime, req: Dict[str, Any], stop_event: threading.Event, started: float) -> Dict[str, Any]:
    op = req.get("op")
    if op == "ping":
        return {"pid": os.getpid(), "uptimeS": round(time.monotonic() - started, 2)}
    if op == "stop":
        stop_event.set()
        return {"stopped": True, "pid": os.getpid()}
    if op == "run":
        return runtime.execute(
            str(req.get("code", "")),
            session=str(req.get("session", "default")),
            args=req.get("args"),
            reuse=req.get("reuse"),
            args_text=req.get("args_text"),
        )
    if op == "check":
        return runtime.check(str(req.get("code", "")))
    if op == "search":
        hits, total = runtime.catalog.search_with_total(
            str(req.get("query", "")),
            req.get("limit"),
            req.get("namespace"),
            bool(req.get("full")),
            describe=bool(req.get("describe")),
        )
        return {"hits": hits, "total": total}
    if op == "describe":
        return runtime.describe(str(req.get("target", "")), compact=bool(req.get("compact")))
    raise UsageError("unknown daemon op %r" % (op,))


def serve_daemon(runtime: Runtime, idle_s: float = 300.0) -> None:
    """Run the local daemon until ``stop`` or ``idle_s`` seconds of inactivity."""
    if hasattr(runtime.executor, "set_warm_pool"):
        runtime.executor.set_warm_pool(True)
    idle_limit = max(0.0, float(idle_s))
    started = time.monotonic()
    token = secrets.token_hex(24)
    stop_event = threading.Event()
    state_lock = threading.Lock()
    activity = {"last": started, "active": 0}

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if not procutil.IS_WINDOWS:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    sock.settimeout(0.5)
    port = sock.getsockname()[1]
    path = info_path(runtime.home)
    _write_info(path, {
        "pid": os.getpid(),
        "port": port,
        "token": token,
        "config": str(runtime.config.path) if runtime.config.path else None,
        "started_at": time.time(),
        "idle_s": idle_limit,
    })

    def handle_conn(conn: socket.socket) -> None:
        with state_lock:
            activity["active"] += 1
            activity["last"] = time.monotonic()
        try:
            conn.settimeout(30.0)
            buf = bytearray()
            while len(buf) <= _MAX_REQ_BYTES:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                nl = chunk.find(b"\n")
                if nl != -1:
                    buf.extend(chunk[:nl])
                    break
                buf.extend(chunk)
            if not buf:
                return
            try:
                req = json.loads(buf.decode("utf-8"))
            except ValueError:
                conn.sendall(dumps_line({"ok": False, "error": {"type": "UsageError", "message": "invalid JSON"}}))
                return
            if not isinstance(req, dict) or not hmac.compare_digest(str(req.get("token", "")), token):
                conn.sendall(dumps_line({"ok": False, "error": {"type": "Unauthorized", "message": "invalid daemon token"}}))
                return
            try:
                payload = _handle_op(runtime, req, stop_event, started)
                conn.sendall(dumps_line({"ok": True, "payload": payload}))
            except ToolFailure as failure:
                err = failure.to_dict()
                if failure.kind == "UnknownTool":
                    err["exit_code"] = NotFoundError.exit_code
                conn.sendall(dumps_line({"ok": False, "error": err}))
            except CodemodeError as exc:
                err = exc.to_dict()
                err["exit_code"] = exc.exit_code
                conn.sendall(dumps_line({"ok": False, "error": err}))
            except Exception as exc:
                conn.sendall(dumps_line({"ok": False, "error": {"type": "InternalError", "message": "%s: %s" % (type(exc).__name__, exc)}}))
        except OSError:
            pass
        finally:
            with state_lock:
                activity["active"] -= 1
                activity["last"] = time.monotonic()
            try:
                conn.close()
            except OSError:
                pass

    try:
        while not stop_event.is_set():
            if idle_limit > 0:
                with state_lock:
                    idle = (activity["active"] == 0) and (time.monotonic() - activity["last"] >= idle_limit)
                if idle:
                    break
            try:
                conn, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=handle_conn, args=(conn,), daemon=True).start()
    finally:
        try:
            sock.close()
        except OSError:
            pass
        try:
            if path.is_file():
                current = json.loads(path.read_text(encoding="ascii"))
                if current.get("pid") == os.getpid():
                    path.unlink()
        except (OSError, ValueError):
            pass
        runtime.close()
