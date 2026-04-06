import logging
import socket
import threading
import time

import webview

from ..commands.server import server
from ..context import ctx
from ..dao.enums import UserRole

logger = logging.getLogger(__name__)


def _pick_free_port(host: str) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return s.getsockname()[1]


def _wait_for_port(host: str, port: int, timeout: float = 5.0, interval: float = 0.1) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(interval)
            if s.connect_ex((host, port)) == 0:
                return
        time.sleep(interval)
    raise TimeoutError(f"Timed out waiting for {host}:{port}")


def start() -> None:
    host = "127.0.0.1"
    port = _pick_free_port(host)
    ctx.setup()

    t = threading.Thread(
        target=server,
        kwargs={
            "host": host,
            "port": port,
        },
        daemon=True,
        name="server",
    )
    t.start()
    _wait_for_port(host, port)

    token = ctx.users.generate_token(
        user=ctx.users.get_admin(),
        expiry_minutes=100 * 365 * 24 * 60,  # 100 years
        scopes=[UserRole.LOCAL],
    )
    webview.create_window(
        "Lightnovel Crawler",
        f"http://{host}:{port}/?authToken={token}",
        # maximized=True,
        width=1280,
        height=800,
    )
    webview.start()
