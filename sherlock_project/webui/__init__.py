"""sherlock --ui：启动本地 Web 界面。"""
from __future__ import annotations

import socket
import threading
import webbrowser


def _free_port() -> int:
    for port in range(5000, 5041):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def launch() -> None:
    import uvicorn

    from .app import create_app

    port = _free_port()
    url = f"http://127.0.0.1:{port}/"
    print(f"Sherlock Web UI: {url}  (Ctrl+C 退出)")
    threading.Timer(0.8, webbrowser.open, (url,)).start()
    try:
        uvicorn.run(create_app(), host="127.0.0.1", port=port, log_level="warning", access_log=False)
    except KeyboardInterrupt:
        pass
