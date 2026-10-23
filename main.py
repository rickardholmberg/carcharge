#!/usr/bin/env python3
import asyncio
import logging
import os
import ssl
import sys
from pathlib import Path

from aiohttp import web

from carcharge.config import load_config
from carcharge.epspot import EpspotClient
from carcharge.mercedes import MercedesClient
from carcharge.scheduler import ChargingService
from carcharge.state import state
from carcharge.trips import load_trips
from carcharge.web import create_app, create_redirect_app, web_base_path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger(__name__)

CONFIG_PATH = Path("/data/config.yaml")
WEB_PORT = 8080
# HTTPS is enabled when both files are set (e.g. DSM's Let's Encrypt cert).
TLS_CERT_FILE = os.environ.get("TLS_CERT_FILE", "")
TLS_KEY_FILE = os.environ.get("TLS_KEY_FILE", "")
HTTPS_PORT = int(os.environ.get("HTTPS_PORT", "8444"))
TLS_RELOAD_INTERVAL_S = 3600


def _tls_mtimes() -> tuple[float, float]:
    return os.stat(TLS_CERT_FILE).st_mtime, os.stat(TLS_KEY_FILE).st_mtime


async def _reload_tls_on_change(ctx: ssl.SSLContext) -> None:
    """Pick up certificate renewals without a restart; new handshakes use the new cert."""
    last = _tls_mtimes()
    while True:
        await asyncio.sleep(TLS_RELOAD_INTERVAL_S)
        try:
            current = _tls_mtimes()
            if current != last:
                ctx.load_cert_chain(TLS_CERT_FILE, TLS_KEY_FILE)
                last = current
                log.info("Reloaded TLS certificate from %s", TLS_CERT_FILE)
        except Exception as exc:
            log.warning("TLS certificate reload failed: %s", exc)


async def main() -> None:
    log.info("carcharge starting")
    base = web_base_path()
    if base:
        log.info("Web UI base path: %s", base)
    cfg = load_config(str(CONFIG_PATH))

    async with EpspotClient(cfg.epspot.email, cfg.epspot.password) as epspot:
        await epspot.login()
        state.epspot_ok = True
        state.epspot_user = epspot._user_name or cfg.epspot.email
        state.basic_soc_pct = cfg.charging.basic_soc_pct
        state.trip_soc_pct = cfg.charging.trip_soc_pct
        state.target_soc_pct = cfg.charging.basic_soc_pct  # effective target starts at basic
        state.charge_rate_kw = cfg.vehicle.charge_rate_kw
        state.battery_capacity_kwh = cfg.vehicle.battery_capacity_kwh
        state.charging_efficiency = cfg.vehicle.charging_efficiency
        load_trips()

        async with MercedesClient(
            email=cfg.mercedes.email,
            password=cfg.mercedes.password,
            vin=cfg.mercedes.vin,
            region=cfg.mercedes.region,
        ) as mercedes:
            service = ChargingService(cfg, epspot, mercedes)

            # Web UI
            webapp = create_app()
            runner = web.AppRunner(webapp)
            await runner.setup()
            if TLS_CERT_FILE and TLS_KEY_FILE:
                ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
                ctx.load_cert_chain(TLS_CERT_FILE, TLS_KEY_FILE)
                await web.TCPSite(runner, "0.0.0.0", HTTPS_PORT, ssl_context=ctx).start()
                log.info("Web UI at https://0.0.0.0:%d", HTTPS_PORT)
                tls_reload = asyncio.create_task(_reload_tls_on_change(ctx))  # keep a reference

                redirect_runner = web.AppRunner(create_redirect_app(HTTPS_PORT))
                await redirect_runner.setup()
                await web.TCPSite(redirect_runner, "0.0.0.0", WEB_PORT).start()
                log.info("http://0.0.0.0:%d redirects to HTTPS", WEB_PORT)
            else:
                await web.TCPSite(runner, "0.0.0.0", WEB_PORT).start()
                log.info("Web UI at http://0.0.0.0:%d", WEB_PORT)

            await service.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Stopped.")
