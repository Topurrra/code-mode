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
from .errors import CodemodeError, EXIT_FAILED, NotFoundError, ToolFailure, UsageError
from .jsonutil import dumps_line
from .runtime import Runtime

_MAX_REQ_BYTES = 16 * 1024 * 1024


class DaemonDeliveryError(CodemodeError):
    """Raised when the request was already handed to the daemon and delivery failed or timed out."""

    exit_code = EXIT_FAILED
    kind = "DaemonDeliveryError"


def config_stamp(path: Optional[Path]) -> Optional[str]:
    if path is None:
        return None
    try:
        st = Path(path).stat()
    except OSError:
        return None
    return "%s:%d:%d" % (os.path.abspath(str(path)), st.st_size, st.st_mtime_ns)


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


def daemon_request(
    home: Path, req: Dict[str, Any], timeout_s: float = 120.0, max_response_bytes: int = 0
) -> Dict[str, Any]:
    info = read_info(home)
    if info is None:
        raise ConnectionRefusedError("no daemon running")
    limit = int(max_response_bytes) if max_response_bytes > 0 else _MAX_REQ_BYTES
    payload = dict(req, token=info["token"])
    timeout = max(0.5, float(timeout_s))
    with socket.create_connection(("127.0.0.1", int(info["port"])), timeout=timeout) as sock:
        sent = False
        try:
            sock.settimeout(timeout)
            sent = True
            sock.sendall(dumps_line(payload))
            buf = bytearray()
            overflow = False
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                nl = chunk.find(b"\n")
                if nl != -1:
                    buf.extend(chunk[:nl])
                    if len(buf) > limit:
                        overflow = True
                    break
                buf.extend(chunk)
                if len(buf) > limit:
                    overflow = True
                    break
            if overflow:
                raise DaemonDeliveryError(
                    "daemon response exceeded %d bytes" % limit,
                    hint="The request was already sent to the local daemon; check 'executions' before retrying.",
                )
            return json.loads(buf.decode("utf-8"))
        except DaemonDeliveryError:
            raise
        except (OSError, ValueError) as exc:
            if sent:
                raise DaemonDeliveryError(
                    "lost connection or timed out waiting for local daemon: %s" % exc,
                    hint="The request was already sent to the local daemon and may have run. Check 'executions' before retrying.",
                ) from exc
            raise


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


def daemon_stop(home: Path, force: bool = False) -> Dict[str, Any]:
    info = read_info(home)
    if info is None:
        return {"stopped": False, "reason": "not running"}
    req: Dict[str, Any] = {"op": "stop"}
    if force:
        req["force"] = True
    try:
        resp = daemon_request(home, req, timeout_s=3.0)
        if resp.get("ok") and isinstance(resp.get("payload"), dict) and resp["payload"].get("stopped") is False:
            return dict(resp["payload"])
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
        info = read_info(runtime.home)
        if info is not None and info.get("config_stamp") == config_stamp(runtime.config.path):
            return status
        stop_res = daemon_stop(runtime.home)
        if stop_res.get("running"):
            raise UsageError(
                "daemon is busy with %d running op(s); cannot restart for config change" % stop_res["running"]
            )
    package = os.path.dirname(os.path.abspath(__file__))
    argv = [sys.executable, os.path.join(package, "__main__.py")]
    if runtime.config.path is not None:
        argv += ["--config", str(runtime.config.path)]
    argv += ["--home", os.path.abspath(str(runtime.home)), "--agent=" + runtime.agent, "daemon", "run", "--idle-s", str(idle_s)]
    root = str(runtime.config.root) if runtime.config.root is not None else None
    Path(runtime.home).mkdir(parents=True, exist_ok=True)
    log_path = os.path.join(str(runtime.home), "daemon.log")
    procutil.spawn_detached(argv, log_path, cwd=root)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        status = daemon_status(runtime.home)
        if status.get("running"):
            return status
        time.sleep(0.05)
    raise UsageError("daemon did not become ready within 5s", hint="Check %s for details." % log_path)


def _handle_op(
    runtime: Runtime,
    req: Dict[str, Any],
    stop_event: threading.Event,
    started: float,
    activity: Optional[Dict[str, Any]] = None,
    state_lock: Optional[threading.Lock] = None,
) -> Dict[str, Any]:
    op = req.get("op")
    if op == "ping":
        return {"pid": os.getpid(), "uptimeS": round(time.monotonic() - started, 2)}
    if op == "stop":
        running_ops = 0
        if activity is not None and state_lock is not None:
            with state_lock:
                running_ops = int(activity.get("ops", 0))
        if running_ops > 0 and not req.get("force"):
            return {"stopped": False, "running": running_ops}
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
    activity = {"last": started, "active": 0, "ops": 0}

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
        "config_stamp": config_stamp(runtime.config.path),
        "started_at": time.time(),
        "idle_s": idle_limit,
    })

    req_limit = max(_MAX_REQ_BYTES, int(runtime.config.limits.get("max_value_bytes", 0)) * 2 + 1024 * 1024)

    def handle_conn(conn: socket.socket) -> None:
        with state_lock:
            activity["active"] += 1
            activity["last"] = time.monotonic()
        try:
            conn.settimeout(30.0)
            buf = bytearray()
            while len(buf) <= req_limit:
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
            tracked_op = req.get("op") not in ("ping", "stop")
            if tracked_op:
                with state_lock:
                    activity["ops"] += 1
            try:
                payload = _handle_op(runtime, req, stop_event, started, activity=activity, state_lock=state_lock)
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
            finally:
                if tracked_op:
                    with state_lock:
                        activity["ops"] = max(0, activity["ops"] - 1)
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
