"""
launcher.py - Starts the FastAPI server in a background thread, opens it in a
dedicated native window, and terminates all processes when that window closes.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import sys
import threading
import time

import uvicorn
import webview

HOST = "127.0.0.1"
DEFAULT_PORT = 8000
WINDOW_TITLE = "Fintech Job Radar"
WINDOW_WIDTH = 1100
WINDOW_HEIGHT = 820


class BackgroundServer(uvicorn.Server):
    """Uvicorn Server subclass safe to run inside a non-main thread."""

    def install_signal_handlers(self) -> None:
        # Python only permits signal handlers on the main thread, which pywebview owns.
        pass


def ensure_env_file() -> None:
    """Copy .env.example to .env on first launch so new users get a working setup."""
    project_root = Path(__file__).resolve().parents[2]
    env_file = project_root / ".env"
    example_file = project_root / ".env.example"

    if not env_file.exists() and example_file.exists():
        shutil.copyfile(example_file, env_file)
        print("Created .env from .env.example (add optional API keys there anytime).")


def find_open_port(host: str, start_port: int = DEFAULT_PORT, max_tries: int = 20) -> int:
    """Return start_port if available, otherwise scan upward for a free local port."""
    for port in range(start_port, start_port + max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sock.connect_ex((host, port)) != 0:
                return port
    raise RuntimeError(f"No free port found between {start_port} and {start_port + max_tries - 1}.")


def wait_for_server(host: str, port: int, timeout: float = 15.0) -> bool:
    """Block briefly until Uvicorn is listening so the window never flashes an error page."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.25)
            if sock.connect_ex((host, port)) == 0:
                return True
        time.sleep(0.1)
    return False


def main() -> None:
    ensure_env_file()
    port = find_open_port(HOST, DEFAULT_PORT)
    url = f"http://{HOST}:{port}"

    # 1. Start Uvicorn programmatically in a daemon background thread
    config = uvicorn.Config(
        "personaljobsearch.app:app",
        host=HOST,
        port=port,
        log_level="warning",
    )
    server = BackgroundServer(config)
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    if not wait_for_server(HOST, port):
        print(f"Timed out waiting for server on {url}.", file=sys.stderr)
        server.should_exit = True
        sys.exit(1)

    # 2. Open the dedicated desktop window on the main thread
    #    - text_select=True lets you highlight and copy URLs/snippets
    #    - target="_blank" job links automatically open in your default browser
    webview.create_window(
        title=WINDOW_TITLE,
        url=url,
        width=WINDOW_WIDTH,
        height=WINDOW_HEIGHT,
        text_select=True,
    )

    try:
        # Blocks here until the user clicks the window's Close (X) button
        webview.start()
    finally:
        # 3. Gracefully stop Uvicorn as soon as the window closes
        server.should_exit = True
        server_thread.join(timeout=3.0)

        # Safety net: if an async HTTP scrape is still mid-flight, force-terminate
        # so zero orphaned Python processes remain in the background.
        if server_thread.is_alive():
            os._exit(0)


if __name__ == "__main__":
    main()