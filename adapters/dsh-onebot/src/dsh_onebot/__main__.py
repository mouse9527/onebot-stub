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
from .clock import ClockServer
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
    clock_runner = None
    if settings.clock:
        # Up before dsh starts: its MCP client connects to the clock during initialization.
        clock = ClockServer(settings.clock_time_zone, version=bridge.metrics.info.get("version", "0"),
                            on_call=lambda: bridge.metrics.inc("clock_calls_total"))
        clock_runner = web.AppRunner(clock.app(), access_log=None)
        await clock_runner.setup()
        await web.TCPSite(clock_runner, settings.clock_host, settings.clock_port).start()
        log.info("clock tool (MCP) listening on %s (time zone %s)", settings.clock_url(), settings.clock_time_zone)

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
    if clock_runner is not None:
        await clock_runner.cleanup()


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
