"""Routes: the API, served out of memory the same way R2 serves it for the Worker, and the refresh loop."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from .api import api_status, build_api
from .constants import PROGRAM_VERSION
from .network import build_network, load_cache, save_cache

if TYPE_CHECKING:
    from fastapi import FastAPI

logger = logging.getLogger(__name__)

REFRESH_INTERVAL_SECONDS = 21600  # 6 hours
# Two hours of slack past a refresh, the same as the Worker's daily cron: a refresh loop that has died shows up.
STALE_AFTER_SECONDS = REFRESH_INTERVAL_SECONDS + 2 * 60 * 60

# After a failed scan: soon enough that fixing the cause (a privilege, a reboot) shows up without a restart.
NETWORK_RETRY_SECONDS = 300

router = APIRouter()


async def refresh_api(app: FastAPI) -> None:
    """Build the API, then rebuild it every REFRESH_INTERVAL_SECONDS.

    The result replaces app.state.api only once a build has succeeded, so a failed one keeps serving the last
    good copy, the same as the bucket does for the Worker. Runs as a background task for the life of the app, so
    it logs its own failures. Nothing awaits it, an unhandled exception here would otherwise be silent and the API
    would never update again.
    """
    try:
        while True:
            app.state.api = await build_api(app.state.config.cmdb)
            app.state.built_at = datetime.now(UTC)
            logger.info("Sleeping for %s seconds before next refresh", REFRESH_INTERVAL_SECONDS)
            await asyncio.sleep(REFRESH_INTERVAL_SECONDS)
    except asyncio.CancelledError:
        logger.info("Refresh task cancelled")
        raise
    except Exception:
        logger.exception("Refresh task died, the API will not update until restart")
        raise


async def refresh_network(app: FastAPI) -> None:
    """Scan the LAN every config.network.interval_seconds, into app.state.network.

    Starts from the scan cached in the instance path, if any, and only rescans once it's interval_seconds old, so
    a restart doesn't cost an nmap run. Waits for the first API build, since the scan is reconciled against the
    inventories. Unlike refresh_api a failed scan doesn't end the loop: OPNsense being down for a reboot is normal,
    and the last good scan stays up.
    """
    config = app.state.config.network
    cache = Path(app.state.instance_path) / "network.json"
    if cached := load_cache(cache):
        app.state.network, age = cached
        logger.info("Serving the cached network scan from %s seconds ago", round(age))
        await asyncio.sleep(max(0, config.interval_seconds - age))
    while app.state.api is None:  # noqa: ASYNC110 An Event would need refresh_api to set it, for one wait
        await asyncio.sleep(5)
    while True:
        delay = config.interval_seconds
        try:
            app.state.network = await build_network(config, app.state.api, app.state.network)
            save_cache(cache, app.state.network)
        except Exception:
            delay = min(delay, NETWORK_RETRY_SECONDS)
            logger.exception("Network scan failed, keeping the last one. Retrying in %s seconds", delay)
        await asyncio.sleep(delay)


@router.get("/health")
def health() -> dict:
    """Health check endpoint."""
    return {"version": PROGRAM_VERSION}


@router.get("/status")
def status(request: Request) -> JSONResponse:
    """When the API was last built, as JSON. 503 once that's too long ago, so an uptime monitor needs no parsing."""
    body = api_status(request.app.state.built_at, STALE_AFTER_SECONDS)
    return JSONResponse(body, status_code=HTTPStatus.OK if body["ok"] else HTTPStatus.SERVICE_UNAVAILABLE)


@router.get("/api/network.json")
def network(request: Request) -> Response:
    """The LAN view. Not part of build_api, so the Worker doesn't have it: 404 there, and here when unconfigured."""
    if request.app.state.config.network is None:
        raise HTTPException(HTTPStatus.NOT_FOUND)
    if request.app.state.network is None:
        raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, "Network not scanned yet")
    return Response(request.app.state.network, media_type="application/json")


@router.get("/api/{key:path}")
def api_object(request: Request, key: str) -> Response:
    """Serve one object of the API by its key, exactly the bytes the Worker writes to R2 under the same key."""
    api: dict[str, bytes] | None = request.app.state.api
    if api is None:
        raise HTTPException(HTTPStatus.SERVICE_UNAVAILABLE, "CMDB not built yet")
    if key not in api:
        raise HTTPException(HTTPStatus.NOT_FOUND)
    return Response(api[key], media_type="application/json")
