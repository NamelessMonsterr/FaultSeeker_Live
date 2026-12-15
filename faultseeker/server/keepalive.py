"""Hold the instance awake by asking our own public URL for the health path on a timer.

Render's free plan spins an instance down after about fifteen minutes with no inbound traffic, and a spin-down kills
a long analysis: the worker process goes down with the container. A request that arrives at the public URL counts as
inbound traffic even when it comes from the instance itself, so a timer that polls `/api/health` keeps the service
alive with no outside dependency and no cost.

Off unless a public URL is known, and switchable: FAULTSEEKER_SELF_PING=off disables it, FAULTSEEKER_SELF_PING_URL
overrides the URL (RENDER_EXTERNAL_URL is used when it is set), and FAULTSEEKER_SELF_PING_SECONDS changes the interval
(minimum 60 seconds).
"""
import asyncio
import logging
import os

import httpx

log = logging.getLogger("faultseeker.server")

DEFAULT_INTERVAL_SECONDS = 300
MIN_INTERVAL_SECONDS = 60
OFF = ("0", "off", "false", "no", "disabled")


def config():
    """(url, interval_seconds) to ping, or (None, 0) when the self ping is off."""
    if (os.environ.get("FAULTSEEKER_SELF_PING") or "").strip().lower() in OFF:
        return None, 0
    url = (os.environ.get("FAULTSEEKER_SELF_PING_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").strip()
    if not url:
        return None, 0
    try:
        interval = int(os.environ.get("FAULTSEEKER_SELF_PING_SECONDS") or DEFAULT_INTERVAL_SECONDS)
    except ValueError:
        interval = DEFAULT_INTERVAL_SECONDS
    return url.rstrip("/"), max(MIN_INTERVAL_SECONDS, interval)


async def _ping_forever(url, interval, transport=None):
    target = f"{url}/api/health"
    async with httpx.AsyncClient(timeout=30, follow_redirects=False, transport=transport) as client:
        while True:
            await asyncio.sleep(interval)
            try:
                response = await client.get(target)
                log.debug("self ping %s -> %s", target, response.status_code)
            except asyncio.CancelledError:
                raise
            except Exception as exc:                      # a failed ping must never stop the next one
                log.info("self ping to %s failed: %s", target, exc)


def start(transport=None):
    """The running keep-alive task, or None when it is switched off or no public URL is known."""
    url, interval = config()
    if not url:
        log.info("self ping off: set FAULTSEEKER_SELF_PING_URL or RENDER_EXTERNAL_URL to keep the instance awake")
        return None
    log.info("self ping every %ss to %s/api/health (FAULTSEEKER_SELF_PING=off disables it)", interval, url)
    return asyncio.create_task(_ping_forever(url, interval, transport))


async def stop(task):
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
