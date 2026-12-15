"""MCP-side client for the daemon: starts it on demand (one per machine, guarded by a file lock) and makes RPC calls."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from . import config


class DaemonError(RuntimeError):
    pass


def _client(timeout: float) -> httpx.Client:
    return httpx.Client(transport=httpx.HTTPTransport(uds=str(config.SOCKET)), timeout=timeout)


def _alive() -> bool:
    if not config.SOCKET.exists():
        return False
    try:
        with _client(3) as c:
            return c.get("http://localgen/ping").status_code == 200
    except httpx.HTTPError:
        return False


def ensure_daemon() -> None:
    if _alive():
        return
    config.RUN.mkdir(parents=True, exist_ok=True)
    config.LOGS.mkdir(parents=True, exist_ok=True)
    with open(config.RUN / "daemon.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if _alive():
            return
        log = open(config.LOGS / "daemon.out", "ab")
        env = {k: v for k, v in os.environ.items() if not k.startswith("MCP_")}
        subprocess.Popen([sys.executable, "-m", "localgen.daemon"], cwd=str(config.ROOT), stdout=log, stderr=log,
                         stdin=subprocess.DEVNULL, env=env, start_new_session=True)
        for _ in range(150):
            time.sleep(0.2)
            if _alive():
                return
    raise DaemonError(f"localgen daemon did not start; see {config.LOGS}/daemon.log and daemon.out")


def rpc(method: str, params: dict | None = None, timeout: float = 120) -> dict:
    ensure_daemon()
    try:
        with _client(timeout) as c:
            r = c.post("http://localgen/rpc", json={"method": method, "params": params or {}})
    except httpx.HTTPError as e:
        raise DaemonError(f"daemon call {method} failed: {e}") from e
    data = r.json()
    if not data.get("ok"):
        raise DaemonError(data.get("error") or "daemon error")
    return data["result"]


def default_project() -> str:
    """LOCALGEN_PROJECT, else the git root (or cwd) folder name of the session that started the MCP server."""
    env = os.environ.get("LOCALGEN_PROJECT")
    if env:
        return env
    cwd = Path(os.getcwd()).resolve()
    if cwd in (Path.home(), Path("/")):
        return "default"
    for p in [cwd, *cwd.parents]:
        if (p / ".git").exists():
            return p.name
        if p == Path.home():
            break
    return cwd.name
