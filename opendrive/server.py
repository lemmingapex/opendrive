"""Web server: serves the phone controller + dashboard and a WebSocket API."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import socket
from pathlib import Path

import segno
from aiohttp import WSMsgType, web

from .certs import ssl_context
from .hub import Hub, Settings

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
CERT_DIR = Path.home() / ".opendrive"
HUB = web.AppKey("hub", Hub)


class Client:
    """One WebSocket (a phone or a dashboard). Sends are serialized."""

    def __init__(self, ws: web.WebSocketResponse, remote: str | None):
        self.ws = ws
        self.remote = remote
        self.role: str | None = None
        self.player_id: str | None = None
        self._lock = asyncio.Lock()

    async def send(self, message: dict) -> None:
        if self.ws.closed:
            return
        async with self._lock:
            try:
                await asyncio.wait_for(self.ws.send_str(json.dumps(message)), 2)
            except (ConnectionError, RuntimeError, asyncio.TimeoutError):
                pass  # the receive loop notices the close and cleans up


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    hub = request.app[HUB]
    ws = web.WebSocketResponse(heartbeat=5)  # drops phones that vanish silently
    await ws.prepare(request)
    client = Client(ws, request.remote)
    hub.add_client(client)
    await client.send(hub.snapshot())
    try:
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                try:
                    data = json.loads(message.data)
                except ValueError:
                    log.debug("Not JSON from %s: %.80s", client.remote, message.data)
                    continue
                if isinstance(data, dict):
                    await hub.handle(client, data)
            except Exception:
                log.exception("Bad message from %s: %.200s", client.remote, message.data)
    finally:
        hub.remove_client(client)
    return ws


def lan_ip() -> str:
    """The address phones on the same Wi-Fi should use (no packets are sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def qr_svg(url: str) -> bytes:
    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="svg", scale=8, border=2, dark="#000", light="#fff")
    return buf.getvalue()


def make_app(settings: Settings, join_url: str) -> web.Application:
    hub = Hub(settings)
    hub.join_url = join_url
    app = web.Application()
    app[HUB] = hub

    def page(name: str):
        async def handler(_request: web.Request) -> web.FileResponse:
            return web.FileResponse(WEB_DIR / name)

        return handler

    svg = qr_svg(join_url)

    async def qr(_request: web.Request) -> web.Response:
        return web.Response(body=svg, content_type="image/svg+xml")

    app.router.add_get("/", page("index.html"))
    app.router.add_get("/dashboard", page("dashboard.html"))
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/qr.svg", qr)
    app.router.add_static("/static/", WEB_DIR)

    async def no_cache(_request, response):
        # Phones cache aggressively; during development we always want fresh files.
        response.headers["Cache-Control"] = "no-store"

    async def on_startup(app: web.Application) -> None:
        await app[HUB].start()

    async def on_shutdown(app: web.Application) -> None:
        hub = app[HUB]
        await hub.stop()
        for client in list(hub.clients):
            await client.ws.close(code=1001, message=b"server shutting down")

    app.on_response_prepare.append(no_cache)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


async def _serve(app: web.Application, host: str, port: int, secure_port: int | None, context) -> None:
    runner = web.AppRunner(app, handle_signals=True)
    await runner.setup()
    try:
        await web.TCPSite(runner, host, port).start()
        if context:
            try:
                await web.TCPSite(runner, host, secure_port, ssl_context=context).start()
            except OSError as e:
                app[HUB].secure_url = None
                log.warning("No https page (for tilt steering): %s", e)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


def run(settings: Settings, host: str, port: int, secure_port: int | None = None) -> None:
    """secure_port: also serve https there (a homemade certificate), for tilt steering."""
    ip = lan_ip()
    join_url = f"http://{ip}:{port}/"
    app = make_app(settings, join_url)
    context = ssl_context(CERT_DIR, ip) if secure_port else None
    if context:
        app[HUB].secure_url = f"https://{ip}:{secure_port}/"

    print()
    print("  OpenDrive hub")
    print(f"  Phones join:  {join_url}")
    print(f"  Dashboard:    http://localhost:{port}/dashboard")
    print()
    segno.make(join_url, error="m").terminal(compact=True)
    print(flush=True)
    try:
        asyncio.run(_serve(app, host, port, secure_port, context))
    except (web.GracefulExit, KeyboardInterrupt):
        pass
