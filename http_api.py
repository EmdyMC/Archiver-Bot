"""HTTP routes for Archiver-Bot."""

import asyncio
import logging
import re

from aiohttp import web
from pymongo.errors import PyMongoError

from archive_ids import MAX_ARCHIVE_ID
from archive_store import ArchiveError
from post_formatter import plan_post


logger = logging.getLogger(__name__)


def create_http_app(bot):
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

        try:
            plan = await asyncio.to_thread(plan_post, design)
        except Exception:
            logger.exception("Could not render archive post %s", post_id)
            return web.json_response({"error": "The post could not be rendered."}, status=500)
        return web.json_response(plan)

    app = web.Application()
    app.router.add_get("/render", render)
    return app
