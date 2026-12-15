"""HTTP routes for Archiver-Bot."""

import asyncio
import hmac
import logging
import os
import re

from aiohttp import web
from pymongo.errors import PyMongoError

from archive_ids import MAX_ARCHIVE_ID
from archive_store import ArchiveError
from post_formatter import plan_post


logger = logging.getLogger(__name__)


async def _plan(design, post_id):
    try:
        return web.json_response(await asyncio.to_thread(plan_post, design))
    except Exception:
        logger.exception("Could not render archive post %s", post_id)
        return web.json_response({"error": "The post could not be rendered."}, status=500)


def create_http_app(bot):
    token = os.getenv("HTTP_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Set HTTP_TOKEN to enable the HTTP API.")
    expected = f"Bearer {token}".encode()

    @web.middleware
    async def authorize(request, handler):
        supplied = request.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(supplied, expected):
            return web.json_response({"error": "Unauthorized."}, status=401)
        return await handler(request)

    async def render(request):
        values = request.query.getall("post_id", [])
        post_id = 0
        if len(values) == 1 and re.fullmatch(r"[1-9][0-9]{0,18}", values[0]):
            post_id = int(values[0])
        if not 1 <= post_id <= MAX_ARCHIVE_ID:
            return web.json_response({"error": "Supply one positive decimal post_id."}, status=400)

        parser = bot.get_cog("Parser")
        unavailable = {"error": "The archive lookup is temporarily unavailable."}
        if parser is None:
            return web.json_response(unavailable, status=503)

        try:
            async with asyncio.timeout(2):
                await parser.ensure_database()
                design = await parser.db("design", post_id)
        except (ArchiveError, PyMongoError, TimeoutError):
            logger.warning("Could not look up archive post %s for rendering", post_id, exc_info=True)
            return web.json_response(unavailable, status=503)

        post_data = design.get("post_data") if design else None
        if not isinstance(post_data, dict) or not post_data:
            return web.json_response({"error": "Post not found."}, status=404)
        return await _plan(design, post_id)

    async def render_draft(request):
        try:
            design = await request.json()
        except ValueError:
            return web.json_response({"error": "Send the design as JSON."}, status=400)
        if not isinstance(design, dict) or not isinstance(design.get("post_data"), dict) or not design["post_data"]:
            return web.json_response({"error": "The design has no post_data to render."}, status=400)
        post_id = design.get("post_id")
        if post_id is not None and (type(post_id) is not int or not 1 <= post_id <= MAX_ARCHIVE_ID):
            return web.json_response({"error": "post_id must be a positive integer."}, status=400)
        return await _plan(design, post_id)

    app = web.Application(middlewares=[authorize], client_max_size=2 * 1024 * 1024)
    app.router.add_get("/render", render)
    app.router.add_post("/render", render_draft)
    return app
