"""Start, check and stop the fleet's background processes (Windows, macOS, Linux)."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from fleetkit import config

IS_WIN = sys.platform == "win32"
_CHILDREN = []


def port_busy(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def alive(pid) -> bool:
    if not pid:
        return False
    if IS_WIN:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))      # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259             # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                                   # reap our own finished children
        done, _ = os.waitpid(int(pid), os.WNOHANG)
        return done == 0
    except ChildProcessError:
        return True


def kill(pid, force: bool = True) -> None:
    if not alive(pid):
        return
    if IS_WIN:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        return
    try:
        os.killpg(int(pid), signal.SIGKILL if force else signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(int(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def child_env(offline: bool, data_dir: Path, extra: dict = None) -> dict:
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
    env["PYTHONPATH"] = str(config.ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["FLEET_DATA_DIR"] = str(data_dir)
    env.pop("FLEET_OFFLINE", None)
    if offline:
        env["FLEET_OFFLINE"] = "1"
    env.update(extra or {})
    return env


def spawn(name: str, module_args: list, env: dict, log_dir: Path) -> int:
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / f"{name}.log", "a", encoding="utf-8")
    kw = {}
    if IS_WIN:
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kw["start_new_session"] = True
    try:
        p = subprocess.Popen([sys.executable, "-m", *module_args], cwd=str(config.ROOT), env=env,
                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **kw)
    finally:
        log.close()            # the child keeps its own handle
    _CHILDREN.append(p)        # keep a reference: the process outlives this call
    return p.pid


def get_json(url: str, timeout: float = 2):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def start_fleet(spec: dict, offline: bool, data_dir: Path, log_dir: Path, extra_env: dict = None,
                only: list = None) -> dict:
    """Start the fake world (if used) and the workers. Returns {name: pid}. Does not wait."""
    env = child_env(offline, data_dir, extra_env)
    pids = {}
    if spec["uses_fakeworld"] and (only is None or "fakeworld" in only):
        pids["fakeworld"] = spawn("fakeworld", ["fleetkit.fakeworld"], env, log_dir)
    for w in spec["workers"]:
        if only is None or w["id"] in only:
            pids[w["id"]] = spawn(w["id"], ["fleetkit.worker", w["id"]], env, log_dir)
    return pids


def wait_ready(spec: dict, pids: dict, log_dir: Path, timeout: float = 60) -> list:
    """Wait until every started process answers. Returns a list of problems (empty = all ready)."""
    targets = {}
    if "fakeworld" in pids:
        targets["fakeworld"] = f"http://127.0.0.1:{spec['fakeworld_port']}/health"
    for w in spec["workers"]:
        if w["id"] in pids:
            targets[w["id"]] = w["url"] + "/.well-known/agent-card.json"
    pending = dict(targets)
    deadline = time.time() + timeout
    while pending and time.time() < deadline:
        for name, url in list(pending.items()):
            if not alive(pids.get(name)):
                log = log_dir / f"{name}.log"
                tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-8:] if log.exists() else []
                return [f"{name} exited during start-up. Last log lines:\n    " + "\n    ".join(tail)]
            try:
                get_json(url, 1)
                pending.pop(name)
            except Exception:
                pass
        time.sleep(0.3)
    return [f"{n} did not answer at {u} within {timeout}s" for n, u in pending.items()]


def stop_all(pids: dict) -> None:
    for pid in pids.values():
        kill(pid, force=False)
    deadline = time.time() + 5
    while time.time() < deadline and any(alive(p) for p in pids.values()):
        time.sleep(0.2)
    for pid in pids.values():
        kill(pid, force=True)
    for p in list(_CHILDREN):
        if p.pid in pids.values():
            try:
                p.wait(timeout=5)
            except Exception:
                pass
            _CHILDREN.remove(p)
