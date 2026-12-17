"""Keel: a local-first personal finance analyzer."""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import threading
import webbrowser

DEFAULT_PORT = 8765
HOST = "127.0.0.1"  # localhost only by default: your financial data isn't exposed to the network
LAN_HOST = "0.0.0.0"  # --lan: also reachable from your phone on the same Wi-Fi, behind a passcode


def lan_addresses(port: int) -> list[str]:
    """Addresses a phone on the same network can use: the Mac's Bonjour name, then its IP address."""
    urls = []
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True, timeout=3).stdout.strip()
        if name:
            urls.append(f"http://{name}.local:{port}")
    except (OSError, subprocess.SubprocessError):
        pass
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.0.2.1", 9))  # picks the outgoing interface; nothing is sent
            urls.append(f"http://{s.getsockname()[0]}:{port}")
        except OSError:
            pass
    return urls


def port_free(port: int, host: str = HOST) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def pick_port(preferred: int, explicit: bool, tries: int = 20, host: str = HOST) -> int:
    """Use the preferred port, or (unless the user asked for that exact port) the next free one."""
    if port_free(preferred, host):
        return preferred
    if explicit:
        sys.exit(f"Port {preferred} is already in use by another program. Pick a different one, e.g. --port {preferred + 1}.")
    for port in range(preferred + 1, preferred + 1 + tries):
        if port_free(port, host):
            print(f"Port {preferred} is in use by another program; using {port} instead.")
            return port
    sys.exit(f"Ports {preferred}-{preferred + tries} are all in use. Choose one with --port.")


def main() -> None:
    from . import config  # loads .env files first, so KEEL_PORT can come from there

    env_port = os.environ.get("KEEL_PORT")
    parser = argparse.ArgumentParser(prog="keel", description="Run the Keel web app locally.")
    parser.add_argument("--port", type=int, help=f"Port to listen on (default {DEFAULT_PORT}, or KEEL_PORT)")
    parser.add_argument("--db", help="Path to the SQLite database (default ~/.keel-finance/finance.db)")
    parser.add_argument("--no-browser", action="store_true", help="Don't open a browser tab")
    parser.add_argument("--reload", action="store_true", help="Auto-reload on code changes (development)")
    parser.add_argument("--lan", action="store_true",
                        help="Also open it to your phone on the same Wi-Fi (needs KEEL_PASSCODE; or set KEEL_LAN=1)")
    args = parser.parse_args()
    if args.db:
        os.environ["KEEL_DB"] = args.db

    for path in config.LOADED_ENV_FILES:
        print(f"Loaded settings from {path}")

    lan = args.lan or os.environ.get("KEEL_LAN", "").strip().lower() in ("1", "true", "yes")
    if lan:
        from . import auth

        problem = auth.passcode_problem()
        if problem:
            sys.exit(f"Phone access is off. {problem}\nAnyone on your Wi-Fi could otherwise see your finances.")
    host = LAN_HOST if lan else HOST

    explicit = args.port is not None or env_port is not None
    port = pick_port(args.port or (int(env_port) if env_port else DEFAULT_PORT), explicit, host=host)

    import uvicorn

    url = f"http://{HOST}:{port}"
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    print(f"Keel running at {url}  (Ctrl+C to stop)")
    if lan:
        phone = lan_addresses(port)
        print("On your phone (same Wi-Fi), open " + (" or ".join(phone) if phone else f"this computer's address, port {port}"))
        print("then sign in with your passcode. Tip: Share → Add to Home Screen.")
    uvicorn.run("keel_finance.web:app", host=host, port=port, reload=args.reload, log_level="warning")
