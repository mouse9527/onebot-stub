"""Entry point: `dsh-onebot` (all configuration from environment variables, see README)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

from aiohttp import web

from .backend import DshBackend
from .bridge import Bridge
from .config import Settings

log = logging.getLogger("dsh_onebot")


async def _start_backend(backend: DshBackend) -> None:
    delay = 5.0
    while True:
        try:
            await backend.start()
            return
        except Exception:
            log.exception("dsh runtime failed to start; retrying in %.0fs", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120.0)


async def serve(settings: Settings) -> None:
    backend = DshBackend(settings)
    bridge = Bridge(settings, backend)
    bridge.attach_runtime_events(asyncio.get_running_loop())
    runner = web.AppRunner(bridge.server.app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, settings.listen_host, settings.listen_port)
    await site.start()
    log.info("OneBot reverse WS listening on ws://%s:%d%s", settings.listen_host, settings.listen_port, settings.ws_path)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # pragma: no cover - Windows
            pass
    starter = asyncio.create_task(_start_backend(backend))
    await stop.wait()
    log.info("shutting down")
    starter.cancel()
    await runner.cleanup()
    await backend.close()


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    settings = Settings.from_env()
    try:
        settings.validate()
    except ValueError as exc:
        log.error("configuration error: %s", exc)
        sys.exit(2)
    asyncio.run(serve(settings))


if __name__ == "__main__":
    main()
