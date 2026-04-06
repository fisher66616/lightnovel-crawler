#!/usr/bin/env python3
from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import subprocess
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

HOST = "127.0.0.1"
DEFAULT_PORT = 8080
REPO_DIR = Path(__file__).resolve().parents[2]
PYTHON = REPO_DIR / ".venv" / "bin" / "python"
RUNTIME_ROOT = REPO_DIR / "lncrawl"
DATA_DIR = Path.home() / ".lncrawl"
STATE_FILE = DATA_DIR / "launcher_state.json"
LOG_FILE = Path("/tmp/lncrawl.log")
READY_TIMEOUT = 15.0
STOP_TIMEOUT = 10.0


def log(message: str) -> None:
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        fh.write(f"[{timestamp}] {message}\n")


def runtime_fingerprint() -> str:
    sha = hashlib.sha256()
    for path in sorted(RUNTIME_ROOT.rglob("*.py")):
        stat = path.stat()
        sha.update(path.relative_to(REPO_DIR).as_posix().encode("utf-8"))
        sha.update(b"\0")
        sha.update(str(stat.st_size).encode("ascii"))
        sha.update(b"\0")
        sha.update(str(stat.st_mtime_ns).encode("ascii"))
        sha.update(b"\0")
    return sha.hexdigest()


def read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_state(port: int, pid: int, fingerprint: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "port": port,
        "pid": pid,
        "runtime_fingerprint": fingerprint,
        "updated_at": int(time.time()),
    }
    STATE_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def parse_int(value: object) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def run_command(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )


def get_pid_command(pid: int) -> str:
    result = run_command(["ps", "-p", str(pid), "-o", "command="])
    return result.stdout.strip()


def get_listening_pids(port: int) -> list[int]:
    result = run_command(
        ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"]
    )
    if result.returncode not in (0, 1):
        log(
            f"Failed to inspect listeners on port {port}: "
            f"{result.stderr.strip() or result.stdout.strip()}"
        )
        return []
    pids: list[int] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


def pid_listens_on_port(pid: int, port: int) -> bool:
    return pid in get_listening_pids(port)


def is_port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((HOST, port)) == 0


def is_lncrawl_server(port: int) -> bool:
    try:
        with urlopen(f"http://{HOST}:{port}/openapi.json", timeout=1.0) as resp:
            payload = json.load(resp)
        return payload.get("info", {}).get("title") == "Lightnovel Crawler"
    except (OSError, ValueError, URLError):
        return False


def is_managed_command(command: str) -> bool:
    return (
        str(PYTHON) in command
        and " -m lncrawl " in command
        and " server " in command
    )


def find_managed_listener_pid(port: int) -> int | None:
    managed_pids = [
        pid
        for pid in get_listening_pids(port)
        if is_managed_command(get_pid_command(pid))
    ]
    if len(managed_pids) == 1:
        return managed_pids[0]
    if managed_pids:
        log(f"Multiple managed listeners found on port {port}: {managed_pids}")
    return None


def wait_for_port_state(port: int, should_be_open: bool, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_port_open(port) == should_be_open:
            return True
        time.sleep(0.2)
    return is_port_open(port) == should_be_open


def stop_server(pid: int, port: int, reason: str) -> bool:
    log(f"Stopping managed server pid={pid} port={port}: {reason}")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True

    deadline = time.monotonic() + STOP_TIMEOUT
    while time.monotonic() < deadline:
        if not is_pid_alive(pid) and not pid_listens_on_port(pid, port):
            wait_for_port_state(port, should_be_open=False, timeout=1.0)
            return True
        time.sleep(0.2)

    log(f"Managed server pid={pid} did not stop gracefully; sending SIGKILL")
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True

    stopped = wait_for_port_state(port, should_be_open=False, timeout=3.0)
    if not stopped:
        log(f"Port {port} still appears occupied after killing pid={pid}")
    return stopped


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((HOST, 0))
        return sock.getsockname()[1]


def base_env() -> dict:
    env = os.environ.copy()
    env["LNCRAWL_DATA_PATH"] = str(DATA_DIR)
    return env


def start_server(port: int) -> int:
    env = base_env()
    with LOG_FILE.open("a", encoding="utf-8") as fh:
        process = subprocess.Popen(
            [str(PYTHON), "-m", "lncrawl", "-ll", "server", "--host", HOST, "--port", str(port)],
            stdout=fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            cwd=str(REPO_DIR),
            env=env,
            start_new_session=True,
        )
    log(f"Started lncrawl server on port {port} with pid {process.pid}")
    return process.pid


def wait_for_server(port: int) -> None:
    deadline = time.monotonic() + READY_TIMEOUT
    while time.monotonic() < deadline:
        if is_lncrawl_server(port):
            return
        time.sleep(0.2)
    raise RuntimeError(f"Timed out waiting for lncrawl server on {HOST}:{port}")


def generate_token(port: int) -> str:
    env = base_env()
    code = """
from lncrawl.context import ctx
from lncrawl.dao.enums import UserRole

ctx.setup()
token = ctx.users.generate_token(
    user=ctx.users.get_admin(),
    scopes=[UserRole.LOCAL],
    expiry_minutes=100 * 365 * 24 * 60,
)
print(token)
ctx.destroy()
""".strip()
    result = subprocess.run(
        [str(PYTHON), "-c", code],
        cwd=str(REPO_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        stderr = result.stderr.strip()
        raise RuntimeError(f"Token generation failed on port {port}: {stderr}")
    token = result.stdout.strip().splitlines()[-1].strip()
    if not token:
        raise RuntimeError(f"Token generation returned empty output on port {port}")
    return token


def open_url(url: str) -> None:
    subprocess.run(["open", url], check=False)
    log(f"Opened URL: {url}")


def resolve_active_server(current_fingerprint: str) -> tuple[int, int | None, bool]:
    state = read_state()
    state_port = parse_int(state.get("port"))
    state_pid = parse_int(state.get("pid"))
    state_fingerprint = state.get("runtime_fingerprint")

    if (
        state_port
        and state_pid
        and is_pid_alive(state_pid)
        and pid_listens_on_port(state_pid, state_port)
        and is_lncrawl_server(state_port)
        and state_fingerprint == current_fingerprint
    ):
        log(
            f"Reusing managed server pid={state_pid} port={state_port} "
            f"with matching fingerprint"
        )
        return state_port, state_pid, False

    if state_port and state_pid and is_pid_alive(state_pid):
        if pid_listens_on_port(state_pid, state_port) and is_managed_command(
            get_pid_command(state_pid)
        ):
            if stop_server(
                state_pid,
                state_port,
                "managed instance fingerprint mismatch or stale state",
            ):
                return state_port, None, True

    if state_port and is_lncrawl_server(state_port):
        managed_pid = find_managed_listener_pid(state_port)
        if managed_pid is not None:
            if stop_server(
                managed_pid,
                state_port,
                "legacy launcher state without fingerprint metadata",
            ):
                return state_port, None, True

    if is_lncrawl_server(DEFAULT_PORT):
        managed_pid = find_managed_listener_pid(DEFAULT_PORT)
        if managed_pid is not None:
            if stop_server(
                managed_pid,
                DEFAULT_PORT,
                "default-port managed server without matching launcher fingerprint",
            ):
                return DEFAULT_PORT, None, True
        port = pick_free_port()
        log(
            f"Default port {DEFAULT_PORT} is occupied by an unknown lncrawl server; "
            f"starting current runtime on port {port}"
        )
        return port, None, True

    if not is_port_open(DEFAULT_PORT):
        log(f"Default port {DEFAULT_PORT} is free; starting current runtime there")
        return DEFAULT_PORT, None, True

    port = pick_free_port()
    log(
        f"Default port {DEFAULT_PORT} is busy with a non-lncrawl service; "
        f"starting current runtime on port {port}"
    )
    return port, None, True


def main() -> int:
    try:
        LOG_FILE.write_text("", encoding="utf-8")
    except Exception:
        pass
    log("Launcher started")
    if not PYTHON.exists():
        raise RuntimeError(f"Patched runtime not found: {PYTHON}")

    current_fingerprint = runtime_fingerprint()
    log(f"Current runtime fingerprint: {current_fingerprint}")

    active_port, active_pid, should_start = resolve_active_server(current_fingerprint)
    if should_start:
        active_pid = start_server(active_port)
    else:
        log(f"Reusing existing lncrawl server on port {active_port}")

    wait_for_server(active_port)

    if active_pid is None:
        active_pid = find_managed_listener_pid(active_port)
    if active_pid is None:
        raise RuntimeError(
            f"Unable to determine managed server pid for active port {active_port}"
        )

    write_state(active_port, active_pid, current_fingerprint)
    log(f"Active managed server pid={active_pid} port={active_port}")

    try:
        token = generate_token(active_port)
        open_url(f"http://{HOST}:{active_port}/?authToken={token}")
    except Exception as exc:
        log(f"Auth token flow failed: {exc}")
        open_url(f"http://{HOST}:{active_port}/")

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"Launcher failed: {exc}")
        raise
