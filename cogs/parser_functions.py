"""Archive lookup commands and the site-to-Discord synchronization worker."""

import asyncio
import logging
import os

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from pymongo.errors import PyMongoError

from archive_ids import decode_post_id, encode_post_id, post_website_url
from archive_store import ArchiveError, ArchiveStore
from constants import ARCHIVE_CATEGORIES, HIGHER_ROLES
from discord_sync import DiscordSyncWorker
from manual_measurements import load_manual_measurements
from post_formatter import ACTION_ROW, BUTTON, MEDIA_GALLERY, SEPARATOR, TEXT_DISPLAY, plan_post
from post_title_search import PostTitleSearch


logger = logging.getLogger(__name__)

POST_TITLE_REFRESH_INTERVAL = 24 * 60 * 60
POST_TITLE_REFRESH_RETRY = 30


def archive_forum(channel):
    return isinstance(channel, discord.ForumChannel) and channel.category_id in ARCHIVE_CATEGORIES


def archive_thread(channel):
    return isinstance(channel, discord.Thread) and archive_forum(channel.parent)


def _rendered_post_component(component):
    component_type = component["type"]
    if component_type == TEXT_DISPLAY:
        return discord.ui.TextDisplay(component["content"])
    if component_type == BUTTON:
        return discord.ui.Button(label=component["label"], url=component["url"], style=discord.ButtonStyle.link)
    if component_type == ACTION_ROW:
        return discord.ui.ActionRow(*(_rendered_post_component(child) for child in component["components"]))
    if component_type == MEDIA_GALLERY:
        gallery = discord.ui.MediaGallery()
        for item in component["items"]:
            gallery.add_item(media=item["media"]["url"])
        return gallery
    if component_type == SEPARATOR:
        return discord.ui.Separator(visible=component["divider"], spacing=discord.SeparatorSpacing(component["spacing"]))
    raise ArchiveError(f"Unsupported render component type {component_type}.")


def rendered_post_views(design, *, top_message_url=None, manual_measurements=None):
    views = []
    plan = plan_post(design, top_message_url=top_message_url, manual_measurements=manual_measurements)
    for message in plan["messages"]:
        view = discord.ui.LayoutView()
        for component in message["components"]:
            view.add_item(_rendered_post_component(component))
        views.append(view)
    return views


async def archive_error(interaction, error):
    if isinstance(error, (ValueError, discord.HTTPException)):
        content = str(error)
    else:
        logger.error("Discord command failed", exc_info=error)
        content = "The Discord change could not be confirmed. Check the bot logs before retrying."
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(content[:1950] or type(error).__name__, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class Parser(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.store = None
        self.init_lock = asyncio.Lock()
        self.initialized = False
        self.post_titles = PostTitleSearch()
        self.post_titles_changed = asyncio.Event()
        self.post_titles_worker = None
        self.discord_sync_worker = None

    async def cog_load(self):
        self.post_titles_worker = asyncio.create_task(self.refresh_post_titles())
        self.discord_sync_worker = asyncio.create_task(DiscordSyncWorker(self, rendered_post_views).run())

    async def cog_unload(self):
        workers = [worker for worker in (self.post_titles_worker, self.discord_sync_worker)
                   if worker is not None]
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        if self.store:
            self.store.close()

    async def db(self, method, *args, **kwargs):
        return await asyncio.to_thread(getattr(self.store, method), *args, **kwargs)

    async def ensure_database(self):
        if self.initialized:
            return
        async with self.init_lock:
            if self.initialized:
                return
            uri = os.getenv("MONGO_URI", "").strip()
            if not uri:
                raise ArchiveError("The archive database is unavailable. MONGO_URI is unset.")
            if self.store is None:
                self.store = ArchiveStore(uri)
            await self.db("check_schema")
            self.initialized = True

    async def refresh_post_titles(self):
        loop = asyncio.get_running_loop()
        next_daily_refresh = loop.time() + POST_TITLE_REFRESH_INTERVAL
        while True:
            self.post_titles_changed.clear()
            try:
                await self.ensure_database()
                designs = await self.db("website_designs")
            except (ArchiveError, PyMongoError):
                logger.warning("Could not refresh archive post titles", exc_info=True)
                await asyncio.sleep(POST_TITLE_REFRESH_RETRY)
                continue

            self.post_titles = await asyncio.to_thread(PostTitleSearch, designs)
            now = loop.time()
            if now >= next_daily_refresh:
                next_daily_refresh = now + POST_TITLE_REFRESH_INTERVAL
                utility = self.bot.get_cog("Utility")
                if utility is not None:
                    try:
                        await utility.log(
                            title="Daily archive title cache refreshed",
                            message=f"Cached {len(self.post_titles):,} post titles for `/find`.",
                        )
                    except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
                        logger.warning("Could not send the daily archive title cache log", exc_info=True)
            try:
                await asyncio.wait_for(self.post_titles_changed.wait(), timeout=next_daily_refresh - loop.time())
            except TimeoutError:
                pass

    async def fetch_thread(self, thread_id):
        try:
            channel = await self.bot.fetch_channel(int(thread_id))
        except discord.NotFound as error:
            if error.code == 10003:
                return None
            raise
        if not isinstance(channel, discord.Thread):
            raise ArchiveError("The target is not a Discord thread.")
        if channel.parent is None:
            raise ArchiveError(f"Discord did not provide the parent forum for {channel.jump_url}.")
        return channel

    async def starter(self, thread):
        try:
            return await thread.fetch_message(thread.id)
        except discord.NotFound as error:
            if error.code == 10008:
                return None
            raise

    @app_commands.command(name="find", description="Share an archive post's website link in this channel")
    @app_commands.describe(design="Enter a base-36 post ID or search by title", ping_user="Member to ping with the link")
    @app_commands.guild_only()
    async def find(self, interaction: discord.Interaction, design: str, ping_user: discord.Member | None = None):
        try:
            post_id = decode_post_id(design)
        except ValueError:
            await interaction.response.send_message("Invalid post selection.", ephemeral=True)
            return

        try:
            async with asyncio.timeout(2):
                await self.ensure_database()
                designs = await self.db("website_designs", post_id)
        except (ArchiveError, PyMongoError, TimeoutError):
            logger.warning("Could not look up archive post %s", post_id, exc_info=True)
            await interaction.response.send_message("The archive lookup is temporarily unavailable.", ephemeral=True)
            return

        if not designs:
            await interaction.response.send_message("Invalid post selection.", ephemeral=True)
            return

        url = post_website_url(post_id)
        if ping_user is None:
            await interaction.response.send_message(url)
            return

        await interaction.response.send_message(
            f"{url} {ping_user.mention}",
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[ping_user], replied_user=False),
        )

    @app_commands.command(name="render_from_db", description="Post a Discord preview of an archive post in this channel")
    @app_commands.describe(post_id="Enter a base-36 post ID or search by title")
    @app_commands.guild_only()
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def render_from_db(self, interaction: discord.Interaction, post_id: str):
        try:
            archive_id = decode_post_id(post_id)
        except ValueError:
            await interaction.response.send_message("Invalid post selection.", ephemeral=True)
            return

        channel = interaction.channel
        if not isinstance(channel, discord.abc.Messageable):
            await interaction.response.send_message("Run this command in a channel or thread that can receive messages.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        display_id = encode_post_id(archive_id)
        allowed_mentions = discord.AllowedMentions.none()
        posted = []
        try:
            async with asyncio.timeout(2):
                await self.ensure_database()
                design = await self.db("design", archive_id)
            if (not design or design.get("guild_id") not in (None, str(interaction.guild_id))
                    or design.get("is_deleted") is True or design.get("is_unpublished") is True):
                raise ArchiveError(f"Published post #{display_id} was not found in this server.")
            post_data = design.get("post_data")
            if not isinstance(post_data, dict) or not post_data:
                raise ArchiveError(f"Post #{display_id} has no design data to render.")

            measurements = await asyncio.to_thread(load_manual_measurements)
            views = rendered_post_views(design, manual_measurements=measurements)
            top_message = await channel.send(view=views[0], allowed_mentions=allowed_mentions)
            posted.append(top_message)
            footer_view = rendered_post_views(
                design, top_message_url=top_message.jump_url, manual_measurements=measurements,
            )[-1]
            if len(views) == 1:
                await top_message.edit(view=footer_view, allowed_mentions=allowed_mentions)
            else:
                for view in [*views[1:-1], footer_view]:
                    posted.append(await channel.send(view=view, allowed_mentions=allowed_mentions))
        except Exception as error:
            remaining_url = None
            for message in reversed(posted):
                try:
                    await message.delete()
                except discord.NotFound:
                    pass
                except Exception:
                    remaining_url = message.jump_url
                    logger.exception("Could not remove partial archive preview message %s", message.id)
            if remaining_url:
                logger.error("Could not finish rendering post #%s", display_id, exc_info=error)
                error = ArchiveError(f"Rendering post #{display_id} failed. A partial preview remains at {remaining_url}.")
            await archive_error(interaction, error)
            return

        await interaction.edit_original_response(content=f"Rendered post #{display_id}. {top_message.jump_url}")

    @app_commands.command(name="sync_post", description="Queue a fresh Discord render of one archive post")
    @app_commands.describe(design="Enter a base-36 post ID or search by title")
    @app_commands.guild_only()
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def sync_post(self, interaction: discord.Interaction, design: str):
        try:
            post_id = decode_post_id(design)
        except ValueError:
            await interaction.response.send_message("Invalid post selection.", ephemeral=True)
            return
        await self.queue_sync(interaction, post_id)

    @app_commands.command(name="sync_archive", description="Queue a full Discord sync for archive conversion or recovery")
    @app_commands.guild_only()
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def sync_archive(self, interaction: discord.Interaction):
        await self.queue_sync(interaction)

    async def queue_sync(self, interaction, post_id=None):
        await interaction.response.defer(ephemeral=True)
        try:
            await self.ensure_database()
            queued = await self.db("request_discord_render", post_id)
        except ArchiveError as error:
            await archive_error(interaction, error)
            return
        except PyMongoError:
            logger.exception("Could not finish queuing the Discord sync request")
            await interaction.edit_original_response(
                content="The queue request could not be confirmed. Check the bot logs before retrying.",
            )
            return

        if not queued:
            content = "No published archive posts found." if post_id is None else "Published archive post not found."
        elif post_id is None:
            label = "post" if queued == 1 else "posts"
            content = f"Queued a Discord sync for {queued:,} published archive {label}."
        else:
            content = f"Queued a Discord sync for post #{encode_post_id(post_id)}."
        await interaction.edit_original_response(content=content)

    @find.autocomplete("design")
    @sync_post.autocomplete("design")
    @render_from_db.autocomplete("post_id")
    async def find_autocomplete(self, interaction: discord.Interaction, current: str):
        post_ids = [post_id for post_id, _ in self.post_titles.search(current)]
        if not post_ids:
            return []
        try:
            async with asyncio.timeout(2):
                await self.ensure_database()
                designs = await self.db("website_designs_for_ids", [decode_post_id(post_id) for post_id in post_ids])
        except (ArchiveError, PyMongoError, TimeoutError):
            logger.warning("Could not verify archive autocomplete results", exc_info=True)
            return []

        titles = {encode_post_id(design["post_id"]): design["title"] for design in designs}
        return [
            app_commands.Choice(name=f"{post_id} | {titles[post_id]}"[:100], value=post_id)
            for post_id in post_ids if post_id in titles
        ]

async def setup(bot):
    await bot.add_cog(Parser(bot))
