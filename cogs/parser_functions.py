import discord
import difflib
import hashlib
import json
import re
import aiohttp
import json
import os
import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import logging
from discord.ext import commands
from discord import app_commands
from pymongo.errors import ConnectionFailure, PyMongoError
from typing import Any
from parser import (
    ContributorProfile,
    message_parse,
    parse_crosspost,
    reset_contributor_profile_lookup,
    set_contributor_profile_lookup,
)
from dimensions import DimensionResolver, apply_dimensions
from manual_measurements import ManualMeasurementsError, load_manual_measurements, merge_manual_measurements
from manual_schematics import ManualSchematicsError, load_manual_schematics, merge_manual_schematics
from thumbnails import VIDEO_EXTENSIONS, apply_thumbnails, url_extension
from links import DISCORD_URL_RE, DiscordTarget, discord_target, iter_discord_links, link_url, new_discord_link
from MessageDict import DiscordLink
from archive_ids import decode_post_id, encode_post_id, post_website_url
from archive_store import ArchiveError, ArchiveStore
from constants import ARCHIVE_CATEGORIES, MENTION_RE, HIGHER_ROLES, PARSE_ROLES, MAIN_ARCHIVE_CATEGORIES
from post_formatter import ACTION_ROW, BUTTON, MEDIA_GALLERY, SEPARATOR, TEXT_DISPLAY, plan_post

logger = logging.getLogger(__name__)

POST_TITLE_REFRESH_INTERVAL = 24 * 60 * 60
POST_TITLE_REFRESH_RETRY = 30

class DiscordLinkResolver:
    def __init__(self, bot: commands.Bot, *, fresh_thread_id=None):
        self.bot = bot
        self.fresh_thread_id = fresh_thread_id
        self._targets: dict[DiscordTarget, asyncio.Task] = {}
        self._lookups: dict[tuple, asyncio.Task] = {}
        self._semaphore = asyncio.Semaphore(4)

    async def _lookup(self, key: tuple, fetch: Callable[[], Awaitable[Any]]) -> Any:
        async def load():
            async with self._semaphore:
                try:
                    async with asyncio.timeout(10):
                        return await fetch()
                except (discord.HTTPException, discord.InvalidData,
                        aiohttp.ClientError, TimeoutError):
                    # Missing access, deleted messages, expired invites, or an outage.
                    return None

        if key not in self._lookups:
            self._lookups[key] = asyncio.create_task(load())
        return await self._lookups[key]

    async def _channel(self, channel_id: int):
        channel = self.bot.get_channel(channel_id)
        if channel is not None:
            return channel
        return await self._lookup(
            ("channel", channel_id), lambda: self.bot.fetch_channel(channel_id)
        )

    async def _message(self, channel, message_id: int):
        if channel.id != self.fresh_thread_id:
            for message in self.bot.cached_messages:
                if message.id == message_id and message.channel.id == channel.id:
                    return message
        if not hasattr(channel, "fetch_message"):
            return None
        return await self._lookup(
            ("message", channel.id, message_id),
            lambda: channel.fetch_message(message_id),
        )

    @staticmethod
    def _guild_fields(data: dict, guild) -> None:
        data["server"] = guild.name
        data["server_icon_url"] = str(guild.icon) if guild.icon else None

    async def _resolve(self, target: DiscordTarget) -> dict:
        data = dict(new_discord_link(""))
        del data["url"]
        if target.kind == "invite":
            invite = await self._lookup(
                ("invite", target.invite_code),
                lambda: self.bot.fetch_invite(target.invite_code, with_counts=False),
            )
            if invite is not None and invite.guild is not None:
                self._guild_fields(data, invite.guild)
                if invite.channel is not None:
                    data["channel"] = getattr(invite.channel, "name", None)
            return data

        guild = self.bot.get_guild(target.server_id)
        if guild is not None:
            self._guild_fields(data, guild)
        channel = await self._channel(target.channel_id)
        if channel is None:
            if guild is None:
                preview = await self._lookup(
                    ("guild_preview", target.server_id),
                    lambda: self.bot.fetch_guild_preview(target.server_id),
                )
                if preview is not None:
                    self._guild_fields(data, preview)
            return data
        # Ignore forged server/channel pairs and never preview direct messages.
        guild = getattr(channel, "guild", None)
        if guild is None or guild.id != target.server_id:
            return data
        self._guild_fields(data, guild)

        message_channel = channel
        message_id = target.message_id
        if isinstance(channel, discord.Thread):
            data["title"] = channel.name
            parent = channel.parent
            if parent is None and channel.parent_id is not None:
                parent = await self._channel(channel.parent_id)
            data["channel"] = parent.name if parent is not None else None
            if message_id is None:
                message_id = channel.id
                # Forum starters live inside the thread; ordinary thread starters
                # are messages in the parent text/announcement channel.
                if parent is None:
                    return data
                if not isinstance(parent, discord.ForumChannel):
                    message_channel = parent
        else:
            data["channel"] = channel.name

        if message_id is not None:
            message = await self._message(message_channel, message_id)
            if message is not None:
                data["content"] = message.content or None
        return data

    async def resolve(self, url: str) -> DiscordLink:
        link = new_discord_link(url)
        target = discord_target(url)
        if target is None:
            return link
        if target not in self._targets:
            self._targets[target] = asyncio.create_task(self._resolve(target))
        link.update(await self._targets[target])
        return link


async def apply_discord_links(resolver: DiscordLinkResolver, post_data: dict) -> None:
    links = list(iter_discord_links(post_data))
    resolved = await asyncio.gather(*(resolver.resolve(link["url"]) for link in links))
    for link, metadata in zip(links, resolved):
        link.update(metadata)


def archive_forum(channel, categories=MAIN_ARCHIVE_CATEGORIES):
    return isinstance(channel, discord.ForumChannel) and channel.category_id in categories


def archive_thread(thread):
    return isinstance(thread, discord.Thread) and archive_forum(thread.parent)


def post_tags(tags):
    return [{"id": str(tag.id), "name": tag.name} for tag in sorted(tags, key=lambda tag: tag.id)]


def slugify(title):
    title = re.sub(r"[\s_]+", "-", title.lower())
    return re.sub(r"-{2,}", "-", re.sub(r"[^a-z0-9-]", "", title)).strip("-")


def parsed_text(messages):
    return [message.content for message in messages if message.content and message.type == discord.MessageType.default]


def split_post_messages(*parts):
    messages = []
    for part in parts:
        chunk = ""
        for line in part.splitlines(keepends=True):
            if len(line.rstrip("\r\n")) > 2000:
                raise ArchiveError("A line in the draft is longer than Discord's 2,000-character message limit.")
            if len(chunk) + len(line) > 2000:
                messages.append(chunk.rstrip("\r\n"))
                chunk = ""
            chunk += line
        if chunk.strip():
            messages.append(chunk.rstrip("\r\n"))
    return [message for message in messages if message.strip()]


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
        logger.error("Archive operation failed", exc_info=error)
        content = "The archive update could not be confirmed. Check the bot logs before retrying."
    send = interaction.followup.send if interaction.response.is_done() else interaction.response.send_message
    await send(content[:1950] or type(error).__name__, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def require_post_editor(interaction):
    if any(role.id in HIGHER_ROLES for role in getattr(interaction.user, "roles", ())):
        return True
    await archive_error(interaction, ArchiveError("Only archivers and moderators can edit this post."))
    return False


def parse_error_text(error):
    if isinstance(error, (ValueError, discord.HTTPException)):
        return str(error) or type(error).__name__
    logger.error("Archive parsing failed", exc_info=error)
    return "The archive sync encountered an error. Check the bot logs for details."


@dataclass(frozen=True)
class ParsedPost:
    data: dict | None
    original_thread_id: str | None = None
    source_messages: tuple[str, ...] = ()


class ParserErrorItem(discord.ui.Container):
    def __init__(self, thread, error, messages):
        super().__init__(accent_color=discord.Color.red())
        self.add_item(discord.ui.TextDisplay(f"{thread.jump_url}\n**{type(error).__name__}**: {str(error)[:3000]}"))
        if messages:
            row = discord.ui.ActionRow()
            for index, message in enumerate(messages[:5], 1):
                button = discord.ui.Button(label=f"Edit {index}")

                async def edit(interaction, target=message):
                    if await require_post_editor(interaction):
                        await interaction.response.send_modal(PostEditModal(target))

                button.callback = edit
                row.add_item(button)
            self.add_item(row)


class PostEditModal(discord.ui.Modal, title="Edit Post"):
    def __init__(self, message):
        super().__init__()
        self.message = message
        self.change_notes = discord.ui.TextInput(label="Change Notes", style=discord.TextStyle.long, required=False)
        self.message_input = discord.ui.TextInput(label="Edit Raw Post", style=discord.TextStyle.paragraph, default=message.content)
        self.add_item(self.change_notes)
        self.add_item(self.message_input)

    async def on_submit(self, interaction):
        if not await require_post_editor(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            parser = interaction.client.get_cog("Parser")
            await parser.change_message(self.message.channel, "edit", target=self.message, content=self.message_input.value)
        except Exception as error:
            await archive_error(interaction, error)
            return
        await interaction.followup.send("Post updated and synced.", ephemeral=True)
        change = "\n".join(difflib.unified_diff(
            self.message.content.splitlines(), self.message_input.value.splitlines(), lineterm="",
        ))
        await interaction.client.get_cog("Utility").log(
            title="Archive message edited",
            message=f"{self.message.jump_url}\nBy: {interaction.user.mention}\n{self.change_notes.value[:300]}\n"
                    f"```diff\n{change[:1400]}\n```",
        )


class Parser(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.store = None
        self.dimension_resolver = DimensionResolver(bot)
        self.write_lock = asyncio.Lock()
        self.init_lock = asyncio.Lock()
        self.rebuild_lock = asyncio.Lock()
        self.initialized = False
        self.active_resyncs = 0
        self.gateway_retries = {}
        self.worker = None
        self.post_titles: tuple[tuple[str, str, str], ...] = ()
        self.post_titles_changed = asyncio.Event()
        self.post_titles_worker = None

    async def cog_load(self):
        self.worker = asyncio.create_task(self.run_pending_work())
        self.post_titles_worker = asyncio.create_task(self.refresh_post_titles())

    async def cog_unload(self):
        workers = [worker for worker in (self.worker, self.post_titles_worker) if worker is not None]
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
                loop = asyncio.get_running_loop()
                self.store = ArchiveStore(
                    uri, on_post_titles_changed=lambda: loop.call_soon_threadsafe(self.post_titles_changed.set),
                )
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

            self.post_titles = tuple(
                (encode_post_id(design["post_id"]), design["title"], " ".join(design["title"].casefold().split()))
                for design in designs
            )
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

    async def history(self, thread):
        return [message async for message in thread.history(limit=None, oldest_first=True)]

    async def post_id_for(self, thread_id):
        identity = await self.db("identity_for_thread", thread_id)
        if identity:
            return identity["_id"]
        alias = await self.db("alias", thread_id)
        return alias.get("own_post_id") if alias else None

    async def prepare(self, messages, post_id=None, *, manual=None):
        lines = "\n".join(messages).splitlines()
        if not any(line.strip() for line in lines):
            raise ArchiveError("The archive post has no parsable text.")
        measurements, schematics = manual if manual is not None else self.load_manual()
        target = parse_crosspost(lines)
        if target is not None:
            if post_id is not None and (str(post_id) in measurements or str(post_id) in schematics):
                raise ArchiveError(f"Post #{encode_post_id(post_id)} has manual overrides and cannot become a crosspost.")
            return ParsedPost(None, target)
        user_ids = {int(match[1]) for text in messages for match in MENTION_RE.finditer(text)}
        profiles = {}
        for user_id in sorted(user_ids):
            user = self.bot.get_user(user_id)
            if user is None:
                try:
                    user = await self.bot.fetch_user(user_id)
                except discord.HTTPException:
                    continue
            profiles[user_id] = ContributorProfile(display_name=user.display_name, avatar_url=user.display_avatar.url)
        token = set_contributor_profile_lookup(profiles)
        try:
            data = message_parse(lines)
        finally:
            reset_contributor_profile_lookup(token)
        if post_id is not None:
            merge_manual_measurements(post_id, data, measurements)
            merge_manual_schematics(post_id, data, schematics)
        return ParsedPost(data, source_messages=tuple(messages))

    @staticmethod
    def load_manual():
        return load_manual_measurements(), load_manual_schematics()

    async def original_post_id(self, original_thread_id, guild_id, *, excluded=None, index=True):
        if original_thread_id == excluded:
            raise ArchiveError("A crosspost cannot point to itself.")
        original = await self.fetch_thread(original_thread_id)
        if not archive_thread(original) or original.guild.id != guild_id:
            raise ArchiveError(f"Crosspost target {original_thread_id} is not a live main archive post.")
        if await self.db("pending_replacement", original_thread_id):
            raise ArchiveError("The original post is being moved or restored.")
        identity = await self.db("identity_for_thread", original_thread_id)
        document = await self.db("design", identity["_id"]) if identity else None
        if document and ("source_tags" in document or not index):
            return identity["_id"]
        candidate = await self.prepare(
            parsed_text(await self.history(original)), identity["_id"] if identity else None,
        )
        if candidate.original_thread_id:
            raise ArchiveError("Crossposts must link directly to an original archive post.")
        if not index:
            return None
        post_id, _ = await self.commit(original, candidate, post_id=identity["_id"] if identity else None)
        return post_id

    async def commit(self, thread, candidate, *, post_id=None, operation=None, move_from=None, replace_id=None,
                     restore_from=None):
        thread_id = str(thread.id)
        forum_id = str(thread.parent_id)
        guild_id = str(thread.guild.id)
        tags = post_tags(thread.applied_tags)
        if candidate.original_thread_id:
            original_id = await self.original_post_id(candidate.original_thread_id, thread.guild.id, excluded=thread_id)
            result = await self.db(
                "save_crosspost",
                {"_id": thread_id, "post_id": original_id, "channel_id": forum_id, "guild_id": guild_id,
                 "tags": tags, "title": thread.name},
                operation=operation, move_from=move_from,
            )
            return original_id, result
        if post_id is None:
            post_id = await self.db("next_id")
        data = candidate.data
        await apply_dimensions(self.dimension_resolver, data)
        apply_thumbnails(data)
        resolver = DiscordLinkResolver(self.bot, fresh_thread_id=thread.id if move_from else None)
        await apply_discord_links(resolver, data)
        result = await self.db(
            "save_design", post_id, {
                "thread_id": thread_id, "guild_id": guild_id,
                "source_channel_id": forum_id, "category_name": thread.parent.category.name,
                "source_tags": tags, "slug": slugify(thread.name), "title": thread.name, "post_data": data,
                "parsed_at": discord.utils.utcnow().isoformat(), "file_origin": f"{thread_id}.json",
            },
            source_messages=candidate.source_messages, operation=operation, move_from=move_from,
            replace_id=replace_id, restore_from=restore_from,
        )
        return post_id, result

    async def check_crosspost(self, thread, candidate, *, thread_id=None):
        if candidate.original_thread_id:
            current = await self.db("identity_for_thread", thread_id) if thread_id else None
            if current and await self.db("crossposts", current["_id"]):
                raise ArchiveError("This original still has crossposts pointing to it.")
            await self.original_post_id(candidate.original_thread_id, thread.guild.id, excluded=thread_id, index=False)

    async def check_current(self, thread_id):
        if await self.db("pending_write", thread_id):
            raise ArchiveError("An archive change for this thread is still being checked. Try again once it finishes.")

    async def write_committed(self, operation, error):
        # These writes consume their journal entry in the same MongoDB
        # transaction. Its absence confirms the write even if the reply was lost.
        try:
            if await self.db("operation", operation) is None:
                return True
        except PyMongoError as lookup_error:
            logger.warning("Could not check archive write %s: %s", operation, lookup_error)
            raise ArchiveError("The Discord change was kept while the bot checks its database update.") from error
        if isinstance(error, PyMongoError) and (
            isinstance(error, ConnectionFailure) or error.timeout or error.has_error_label("UnknownTransactionCommitResult")
        ):
            logger.warning("Archive write %s has an uncertain commit result: %s", operation, error)
            raise ArchiveError("The Discord change was kept while the bot checks its database update.") from error
        return False

    async def change_message(self, channel, action, *, target=None, **kwargs):
        if not archive_thread(channel):
            if action == "send":
                return await channel.send(**kwargs)
            if action == "edit":
                return await target.edit(**kwargs)
            return await target.delete()

        await self.ensure_database()
        async with self.write_lock:
            thread = await self.fetch_thread(channel.id)
            if not archive_thread(thread):
                raise ArchiveError("The archive thread is no longer available.")
            await self.check_current(str(thread.id))
            messages = await self.history(thread)
            current = next((message for message in messages if target and message.id == target.id), None)
            if target and current is None:
                raise ArchiveError("The message is no longer in this post.")
            if current and action == "edit" and current.edited_at != target.edited_at:
                raise ArchiveError("The message changed while the editor was open. Open it again to use the latest text.")
            if current and action == "delete" and current.id == thread.id:
                raise ArchiveError("Use /delete_post to delete the starter message and its archive post.")

            texts = []
            for message in messages:
                if message.type != discord.MessageType.default:
                    continue
                if current and message.id == current.id:
                    if action == "edit" and kwargs.get("content"):
                        texts.append(kwargs["content"])
                elif message.content:
                    texts.append(message.content)
            if action == "send" and kwargs.get("content"):
                texts.append(kwargs["content"])
            post_id = await self.post_id_for(thread.id)
            candidate = await self.prepare(texts, post_id)
            await self.check_crosspost(thread, candidate, thread_id=str(thread.id))
            operation = await self.db("begin_operation", "resync", str(thread.id))
            result = None
            commit_started = False
            try:
                if action == "send":
                    result = await thread.send(**kwargs)
                elif action == "edit":
                    result = await current.edit(**kwargs)
                else:
                    await current.delete()
                actual = parsed_text(await self.history(thread))
                if actual != texts:
                    candidate = await self.prepare(actual, post_id)
                commit_started = True
                await self.commit(thread, candidate, post_id=post_id, operation=operation)
            except Exception as error:
                if commit_started and await self.write_committed(operation, error):
                    return result
                if result is not None:
                    try:
                        if action == "send":
                            await result.delete()
                        else:
                            await result.edit(
                                content=current.content, embeds=[embed for embed in current.embeds if embed.type == "rich"],
                                attachments=current.attachments, allowed_mentions=discord.AllowedMentions.none(),
                            )
                    except discord.HTTPException:
                        logger.exception("Could not restore archive message %s", result.id)
                raise
            return result

    async def change_metadata(self, thread, **changes):
        if not archive_thread(thread):
            return await thread.edit(**changes)
        await self.ensure_database()
        async with self.write_lock:
            current = await self.fetch_thread(thread.id)
            if not archive_thread(current):
                raise ArchiveError("The archive thread is no longer available.")
            await self.check_current(str(current.id))
            operation = await self.db("begin_operation", "metadata", str(current.id))
            updated = None
            try:
                updated = await current.edit(**changes)
                synced = await self.sync_metadata(updated, changes, operation=operation)
                if not synced:
                    await self.sync_thread(updated, operation=operation)
            except Exception as error:
                if updated:
                    if await self.write_committed(operation, error):
                        return updated
                    try:
                        await updated.edit(**{key: getattr(current, key) for key in changes})
                    except discord.HTTPException:
                        logger.exception("Could not restore metadata for thread %s", current.id)
                raise
            return updated

    async def sync_metadata(self, thread, fields, *, operation=None):
        patch = {}
        if "name" in fields:
            patch.update(title=thread.name, slug=slugify(thread.name))
        if "applied_tags" in fields:
            patch["tags"] = post_tags(thread.applied_tags)
        return await self.db("update_metadata", str(thread.id), operation=operation, **patch)

    async def delete_thread(self, thread):
        if not archive_thread(thread):
            await thread.delete()
            return None, []
        await self.ensure_database()
        async with self.write_lock:
            thread_id = str(thread.id)
            await self.check_current(thread_id)
            identity = await self.db("identity_for_thread", thread_id)
            post_id = identity["_id"] if identity else None
            design = await self.db("design", post_id) if post_id is not None else None
            aliases = await self.db("crossposts", post_id) if design else []
            if design and "source_messages" not in identity:
                messages = parsed_text(await self.history(thread))
                if messages:
                    await self.db("save_source_messages", post_id, thread_id, messages)
            operation = await self.db("begin_operation", "delete", thread_id)
            await self.complete_delete(thread_id, operation)
            return post_id if design else None, [alias["_id"] for alias in aliases]

    async def complete_delete(self, thread_id, operation):
        thread = await self.fetch_thread(thread_id)
        if thread:
            try:
                await thread.delete()
            except discord.NotFound as error:
                if error.code != 10003:
                    raise
        await self.db("remove_thread", thread_id, operation=operation)

    @commands.Cog.listener()
    async def on_raw_thread_update(self, event):
        if "applied_tags" not in event.data or not archive_forum(self.bot.get_channel(event.parent_id)):
            return
        await self.sync_gateway_event(str(event.thread_id), tags=set(event.data["applied_tags"]))

    async def sync_gateway_event(self, thread_id, *, tags=None, deleted=False):
        try:
            await self.ensure_database()
            async with self.write_lock:
                await self.apply_gateway_event(thread_id, tags, deleted)
        except Exception:
            self.gateway_retries[thread_id] = (tags, deleted)
            logger.exception("Could not sync Discord thread update for %s", thread_id)

    async def apply_gateway_event(self, thread_id, tags, deleted):
        if deleted:
            await self.db("remove_thread", thread_id)
            return
        if await self.db("pending_replacement", thread_id):
            return
        identity = await self.db("identity_for_thread", thread_id)
        if identity and identity["status"] == "active":
            document = await self.db("design", identity["_id"])
            stored_tags = document.get("source_tags") if document else None
        else:
            crosspost = await self.db("alias", thread_id)
            stored_tags = crosspost["tags"] if crosspost else None
        if tags is not None and stored_tags is not None and tags == {tag["id"] for tag in stored_tags}:
            return
        # Read Discord after taking the lock, so queued events use the latest tags.
        thread = await self.fetch_thread(thread_id)
        if not archive_thread(thread):
            return
        if not await self.sync_metadata(thread, {"applied_tags"}):
            try:
                await self.sync_thread(thread)
            except ValueError as error:
                logger.warning("Could not sync tags until post %s is repaired: %s", thread_id, error)

    async def publish(self, forum, title, texts, tags=()):
        if not archive_forum(forum):
            created = await forum.create_thread(
                name=title, content=texts[0], applied_tags=tags, allowed_mentions=discord.AllowedMentions.none(),
            )
            for text in texts[1:]:
                await created.thread.send(text, allowed_mentions=discord.AllowedMentions.none())
            return created.thread, None
        await self.ensure_database()
        async with self.write_lock:
            candidate = await self.prepare(texts)
            await self.check_crosspost(forum, candidate)
            return await self.create_post(forum, title, texts, tags, candidate)

    async def create_post(self, forum, title, texts, tags, candidate):
        operation = await self.db(
            "begin_operation", "create", channel_id=str(forum.id), guild_id=str(forum.guild.id), title=title,
        )
        thread = None
        commit_started = False
        try:
            created = await forum.create_thread(
                name=title, content=texts[0], applied_tags=tags, allowed_mentions=discord.AllowedMentions.none(),
                reason=f"Archive publish {operation}",
            )
            thread = created.thread
            await self.db("update_operation", operation, thread_id=str(thread.id))
            for text in texts[1:]:
                await thread.send(text, allowed_mentions=discord.AllowedMentions.none())
            actual = parsed_text(await self.history(thread))
            if actual != texts:
                candidate = await self.prepare(actual)
            await self.db("update_operation", operation, stage="ready")
            commit_started = True
            post_id, _ = await self.commit(thread, candidate, operation=operation)
            return thread, post_id
        except Exception as error:
            if thread:
                if commit_started:
                    if await self.write_committed(operation, error) or not await self.db("claim_rollback", operation):
                        identity = await self.db("identity_for_thread", thread.id)
                        if identity:
                            return thread, identity["_id"]
                        alias = await self.db("alias", thread.id)
                        if alias:
                            return thread, alias["post_id"]
                        raise ArchiveError(f"The Discord thread was kept at {thread.jump_url}. Verify its archive index before retrying.") from error
                try:
                    await self.complete_delete(str(thread.id), operation)
                except Exception:
                    logger.exception("Could not clean up archive draft %s", thread.id)
            elif isinstance(error, discord.HTTPException) and 400 <= error.status < 500:
                await self.db("finish_operation", operation)
            else:
                logger.error("Discord did not confirm archive create operation %s in forum %s", operation, forum.id)
            raise

    async def crosslink_source(self, source):
        source = await self.fetch_thread(source.id)
        if not archive_thread(source):
            raise ArchiveError("Choose a live main archive post.")
        await self.check_current(str(source.id))
        source_id = await self.post_id_for(source.id)
        original = await self.prepare(parsed_text(await self.history(source)), source_id)
        if original.original_thread_id:
            raise ArchiveError("Crosslink must be run on the original archive post.")
        return source, source_id, original.data

    async def inspect_crosslink(self, source):
        await self.ensure_database()
        async with self.write_lock:
            await self.crosslink_source(source)

    async def crosslink(self, source, destination, tags=()):
        await self.ensure_database()
        async with self.write_lock:
            source, source_id, original = await self.crosslink_source(source)
            if destination.guild.id != source.guild.id or not archive_forum(destination):
                raise ArchiveError("Choose a main archive destination in this server.")
            if source.parent_id == destination.id:
                raise ArchiveError("The original post is already in that forum.")
            if source_id and any(alias["channel_id"] == str(destination.id) for alias in await self.db("crossposts", source_id)):
                raise ArchiveError("This post already has a crosspost in that forum.")
            images = walk_archive_files(original["files"]["images"])
            image = next((url for url in images if url_extension(url) not in VIDEO_EXTENSIONS - {"gif"}), None)
            if not image:
                raise ArchiveError("The original post has no image to use for the crosspost.")
            text = f"## Original Post\n- {source.jump_url}\n\n## Image\n- <{image}>"
            candidate = await self.prepare([text])
            await self.check_crosspost(destination, candidate)
            return await self.create_post(destination, source.name, [text], tags, candidate)

    async def starter(self, thread):
        try:
            return await thread.fetch_message(thread.id)
        except discord.NotFound as error:
            if error.code == 10008:
                return None
            raise

    async def crosspost_edits(self, post_id, old_thread_id, replacement, *, manual=None):
        edits = []
        for alias in await self.db("crossposts", post_id):
            thread = await self.fetch_thread(alias["_id"])
            if thread is None:
                await self.db("remove_thread", alias["_id"])
                continue
            starter = await self.starter(thread)
            if starter is None:
                if manual is not None:
                    manual.append(thread.id)
                    continue
                raise ArchiveError(f"The starter of crosspost {thread.jump_url} could not be read.")
            try:
                target = parse_crosspost(starter.content.splitlines())
            except ValueError:
                if manual is None:
                    raise
                manual.append(thread.id)
                continue
            if target == str(replacement.id):
                continue
            if target != old_thread_id or starter.author.id != self.bot.user.id:
                if manual is not None:
                    manual.append(thread.id)
                    continue
                raise ArchiveError(
                    f"Crosspost {thread.jump_url} must have its link updated by its original author before this change can finish."
                )
            changed = replace_thread_links(starter.content, thread.guild.id, int(old_thread_id), replacement.id, None)
            parse_crosspost(changed.splitlines())
            edits.append({
                "thread_id": str(thread.id), "message_id": str(starter.id), "before": starter.content, "after": changed,
            })
        return edits

    async def apply_crosspost_edits(self, edits, *, restore=False):
        before, after = ("after", "before") if restore else ("before", "after")
        for edit in reversed(edits) if restore else edits:
            thread = await self.fetch_thread(edit["thread_id"])
            if thread is None:
                continue
            try:
                message = await thread.fetch_message(int(edit["message_id"]))
            except discord.NotFound as error:
                if restore and error.code in {10003, 10008}:
                    continue
                raise
            if message.content == edit[before]:
                await message.edit(content=edit[after], allowed_mentions=discord.AllowedMentions.none())
            elif message.content != edit[after] and not restore:
                raise ArchiveError(f"Crosspost {thread.jump_url} was edited during this operation.")

    async def copy_thread(self, source, destination, messages, tags, operation):
        allowed = discord.AllowedMentions.none()
        new_thread = None
        copied = {}
        recorded = False
        try:
            for message in messages:
                fields = {
                    "content": message.content or None,
                    "embeds": [embed for embed in message.embeds if embed.type == "rich"],
                    "allowed_mentions": allowed,
                }
                files = []
                try:
                    for attachment in message.attachments:
                        files.append(await attachment.to_file())
                    if files:
                        fields["files"] = files
                    if new_thread is None:
                        created = await destination.create_thread(
                            name=source.name, applied_tags=tags,
                            reason=f"Archive move {operation}" if operation else "Archive move", **fields,
                        )
                        new_thread = created.thread
                        if operation is not None:
                            await self.db("update_operation", operation, replacement_id=str(new_thread.id))
                            recorded = True
                        copy = created.message
                    else:
                        if message.type == discord.MessageType.reply:
                            referenced_id = message.reference.message_id if message.reference else None
                            reference = copied.get(referenced_id, copied[source.id])
                            fields["reference"] = reference.to_reference(fail_if_not_exists=False)
                        copy = await new_thread.send(**fields)
                    copied[message.id] = copy
                finally:
                    for file in files:
                        file.close()
        except Exception:
            if new_thread and not recorded:
                try:
                    await new_thread.delete()
                except discord.HTTPException:
                    logger.exception("Could not clean up the replacement thread %s", new_thread.id)
            raise
        return new_thread, copied

    async def move_post(self, source, destination, tags):
        if not isinstance(source, discord.Thread) or not archive_forum(source.parent, ARCHIVE_CATEGORIES):
            raise ArchiveError("Choose a thread in an archive forum.")
        if not archive_forum(destination, ARCHIVE_CATEGORIES) or source.guild.id != destination.guild.id:
            raise ArchiveError("Choose a destination archive forum in the same server.")
        if source.parent_id == destination.id:
            raise ArchiveError("The post is already in that forum.")
        indexed = archive_thread(source) or archive_forum(destination)
        if indexed or os.getenv("MONGO_URI"):
            await self.ensure_database()
        async with self.write_lock:
            source = await self.fetch_thread(source.id)
            if not source or not archive_forum(source.parent, ARCHIVE_CATEGORIES):
                raise ArchiveError("The source thread is no longer available.")
            is_main_destination = archive_forum(destination)
            if not indexed and self.initialized:
                indexed = bool(await self.db("identity_for_thread", source.id))
            if indexed:
                await self.check_current(str(source.id))
            messages = copyable_messages(await self.history(source))
            original_snapshot = message_snapshot(messages)
            if not messages or messages[0].id != source.id:
                raise ArchiveError("Discord did not return the original starter message.")
            message_ids = {message.id: message.id for message in messages}
            for message in messages:
                check_moved_attachments(message.content, source.id)
                links = (source.guild.id, source.id, source.id, message_ids)
                for embed in message.embeds:
                    if embed.type == "rich":
                        check_moved_attachments(str(embed.to_dict()), source.id)
                        replace_embed_links(embed.to_dict(), links)
                replace_thread_links(message.content, *links)

            post_id = await self.post_id_for(source.id) if indexed else None
            alias = await self.db("alias", source.id) if indexed else None
            candidate = await self.prepare(parsed_text(messages), post_id) if is_main_destination else None
            if candidate:
                await self.check_crosspost(source, candidate, thread_id=str(source.id))
                check_moved_attachments(str(candidate.data), source.id)
            # A niche-only move has no website data to save. Keep its copy and
            # deletion ordering the same, without requiring MongoDB.
            if not indexed:
                replacement, copied = await self.copy_thread(source, destination, messages, tags, None)
                try:
                    await self.rewrite_copied_links(source, replacement, messages, copied)
                    await self.check_move_snapshot(source, original_snapshot)
                except Exception:
                    await replacement.delete()
                    raise
                await self.require_move_replacement(source, str(replacement.id), str(destination.id))
                try:
                    await source.delete()
                except discord.HTTPException as error:
                    if error.status < 500 and not isinstance(error, discord.NotFound):
                        await replacement.delete()
                        raise
                    if await self.fetch_thread(source.id):
                        raise ArchiveError(f"The replacement is at {replacement.jump_url}. The old thread could not be deleted.") from error
                return replacement, None

            operation = await self.db(
                "begin_operation", "move", str(source.id), stage="copying",
                destination_id=str(destination.id), guild_id=str(source.guild.id), source_snapshot=original_snapshot,
            )
            try:
                replacement, copied = await self.copy_thread(source, destination, messages, tags, operation)
                await self.rewrite_copied_links(source, replacement, messages, copied)
                if post_id:
                    edits = await self.crosspost_edits(post_id, str(source.id), replacement)
                    await self.db("update_operation", operation, edits=edits)
                    await self.apply_crosspost_edits(edits)
                if is_main_destination:
                    fresh = await self.prepare(parsed_text(await self.history(replacement)), post_id)
                    if not fresh.original_thread_id and alias:
                        post_id = alias.get("own_post_id")
                await self.check_move_snapshot(source, original_snapshot)
                if is_main_destination:
                    post_id, _ = await self.commit(
                        replacement, fresh, post_id=post_id, operation=operation, move_from=str(source.id),
                    )
                else:
                    await self.db("remove_thread", str(source.id), operation=operation, park={
                        "thread_id": str(replacement.id), "channel_id": str(destination.id), "guild_id": str(source.guild.id),
                    })
                await self.complete_move_cleanup(
                    str(source.id), str(replacement.id), operation, str(destination.id), original_snapshot,
                )
            except Exception:
                if not await self.try_restore_operation(operation):
                    raise
            return replacement, post_id if is_main_destination else None

    async def check_move_snapshot(
        self, source, original_snapshot, *,
        error_message="The original thread changed while it was being copied. Run /move_post again.",
    ):
        if message_snapshot(copyable_messages(await self.history(source))) != original_snapshot:
            raise ArchiveError(error_message)

    async def rewrite_copied_links(self, source, replacement, messages, copied):
        new_ids = {old_id: message.id for old_id, message in copied.items()}
        links = (source.guild.id, source.id, replacement.id, new_ids)
        for message in messages:
            fields = {}
            updated = replace_thread_links(message.content, *links)
            if updated != message.content:
                fields["content"] = updated
            embeds = [embed.to_dict() for embed in message.embeds if embed.type == "rich"]
            rewritten = [replace_embed_links(embed, links) for embed in embeds]
            if rewritten != embeds:
                fields["embeds"] = [discord.Embed.from_dict(embed) for embed in rewritten]
            if fields:
                await copied[message.id].edit(**fields, allowed_mentions=discord.AllowedMentions.none())

    async def require_move_replacement(self, source, replacement_id, destination_id):
        replacement = await self.fetch_thread(replacement_id) if replacement_id else None
        if (
            not replacement or replacement.id == source.id or replacement.guild.id != source.guild.id
            or (destination_id is not None and str(replacement.parent_id) != destination_id)
            or await self.starter(replacement) is None
        ):
            raise ArchiveError("The replacement thread or its starter could not be verified. The original was kept.")

    async def complete_move_cleanup(self, old_thread_id, replacement_id, operation, destination_id, source_snapshot):
        source = await self.fetch_thread(old_thread_id)
        if source:
            if source_snapshot is not None:
                await self.check_move_snapshot(
                    source, source_snapshot,
                    error_message="The original thread changed after the copy. It was kept for review.",
                )
            await self.require_move_replacement(source, replacement_id, destination_id)
            await source.delete()
        await self.db("finish_operation", operation)

    async def restore_operation(self, operation):
        if operation.get("stage") != "committed" and not await self.db("claim_rollback", operation["_id"]):
            operation = await self.db("operation", operation["_id"])
            if not operation or operation.get("stage") != "committed":
                return False
        if operation.get("stage") == "committed":
            await self.complete_move_cleanup(
                operation["thread_id"], operation.get("replacement_id"), operation["_id"],
                operation.get("destination_id"), operation.get("source_snapshot"),
            )
            return True
        await self.apply_crosspost_edits(operation.get("edits", []), restore=True)
        if operation.get("replacement_id") and operation["kind"] in {"move", "restore"}:
            thread = await self.fetch_thread(operation["replacement_id"])
            if thread:
                await thread.delete()
        await self.db("finish_operation", operation["_id"])
        return False

    async def try_restore_operation(self, operation_id):
        try:
            operation = await self.db("operation", operation_id)
            if operation:
                return await self.restore_operation(operation)
        except ArchiveError:
            raise
        except Exception as error:
            logger.exception("Archive operation %s needs recovery", operation_id)
            raise ArchiveError("The archive change is still being checked. Check the bot logs before retrying.") from error
        return False

    async def restore_details(self, post_id, guild_id, forum=None):
        await self.ensure_database()
        identity = await self.db("identity", post_id)
        design = await self.db("design", post_id)
        if (not identity or not design or identity["status"] != "deleted"
                or not identity.get("former_thread_id") or not design.get("is_deleted")):
            raise ArchiveError(f"Post #{encode_post_id(post_id)} has no deleted design to restore.")

        channel_ids = design.get("channel_ids") or [design.get("channel_id")]
        source_channel_id = design.get("source_channel_id") or channel_ids[0]
        guild = self.bot.get_guild(guild_id)
        source = guild.get_channel(int(source_channel_id)) if guild and source_channel_id else None
        owner = identity.get("guild_id") or design.get("guild_id")
        if owner != str(guild_id) and (owner is not None or source is None):
            raise ArchiveError(f"Post #{encode_post_id(post_id)} was not found in this server.")
        if not identity.get("source_messages"):
            raise ArchiveError(
                f"Post #{encode_post_id(post_id)} has no saved Discord text. Use /link_post with a replacement thread."
            )

        forum = forum or source
        if not archive_forum(forum) or forum.guild.id != guild_id:
            raise ArchiveError("Choose a destination forum in this server's main archive.")
        saved_tags = design.get("source_tags", design.get("tags", []))
        tag_ids = {tag["id"] for tag in saved_tags}
        tag_names = {tag["name"] for tag in saved_tags}
        tags = [tag for tag in forum.available_tags if str(tag.id) in tag_ids or tag.name in tag_names][:5]
        return identity, design, forum, tags

    async def restore_post(self, post_id, guild_id, forum, *, tags=None, expected_former_thread_id=None):
        async with self.write_lock:
            forum = await self.bot.fetch_channel(forum.id)
            identity, design, forum, saved_tags = await self.restore_details(post_id, guild_id, forum)
            old_thread_id = identity["former_thread_id"]
            if expected_former_thread_id is not None and old_thread_id != expected_former_thread_id:
                raise ArchiveError("This request is for an earlier deletion. Run /restore_post again.")
            await self.check_current(old_thread_id)
            if tags is None:
                tags = saved_tags
            elif any(forum.get_tag(tag.id) is None for tag in tags):
                raise ArchiveError("The destination forum's tags changed. Run /restore_post again to select tags.")
            if forum.flags.require_tag and not tags:
                raise ArchiveError("This forum requires at least one tag.")

            messages = list(identity["source_messages"])
            try:
                candidate = await self.prepare(messages, post_id)
            except ValueError as error:
                raise ArchiveError(
                    f"The saved Discord text could not be parsed. Use /link_post with a replacement thread.\n{error}"
                ) from error
            if candidate.original_thread_id:
                raise ArchiveError("The saved Discord text is a crosspost. Use /link_post with a replacement thread.")
            operation = await self.db("begin_operation", "restore", old_thread_id, stage="copying")
            thread = None
            recorded = False
            commit_started = False
            manual = []
            try:
                allowed = discord.AllowedMentions.none()
                created = await forum.create_thread(
                    name=design["title"], content=messages[0], applied_tags=tags, allowed_mentions=allowed,
                    reason=f"Archive restore {operation}",
                )
                thread = created.thread
                await self.db("update_operation", operation, replacement_id=str(thread.id))
                recorded = True
                for message in messages[1:]:
                    await thread.send(message, allowed_mentions=allowed)
                actual = parsed_text(await self.history(thread))
                if actual != messages:
                    raise ArchiveError("Discord did not return all of the restored post text.")
                edits = await self.crosspost_edits(post_id, old_thread_id, thread, manual=manual)
                await self.db("update_operation", operation, edits=edits)
                await self.apply_crosspost_edits(edits)
                commit_started = True
                await self.commit(thread, candidate, post_id=post_id, operation=operation, restore_from=old_thread_id)
            except Exception as error:
                if commit_started and await self.write_committed(operation, error):
                    return thread, manual
                if thread and not recorded:
                    await self.complete_delete(str(thread.id), operation)
                else:
                    await self.try_restore_operation(operation)
                raise
            return thread, manual

    async def relink(self, post_id, target, replace_id):
        if not archive_thread(target):
            raise ArchiveError("Select a replacement thread in a main archive forum.")
        await self.ensure_database()
        async with self.write_lock:
            target = await self.fetch_thread(target.id)
            if not archive_thread(target):
                raise ArchiveError("The replacement thread is no longer available.")
            await self.check_current(str(target.id))
            identity = await self.db("identity", post_id)
            if not identity:
                raise ArchiveError(f"Post #{encode_post_id(post_id)} does not exist.")
            old_id = identity.get("thread_id") or identity.get("former_thread_id")
            if identity.get("guild_id") not in (None, str(target.guild.id)):
                raise ArchiveError(f"Post #{encode_post_id(post_id)} belongs to a different server.")
            if old_id and old_id != str(target.id):
                await self.check_current(old_id)
                if await self.fetch_thread(old_id):
                    raise ArchiveError("The original thread still exists. Use /move_post to move it.")
            existing = await self.db("identity_for_thread", target.id)
            if existing and existing["_id"] not in {post_id, replace_id}:
                existing_id = encode_post_id(existing["_id"])
                raise ArchiveError(
                    f"The replacement already belongs to post #{existing_id}. "
                    f"Specify replace_id {existing_id} to confirm that it is the same design."
                )
            if replace_id is not None and (not existing or existing["_id"] != replace_id or replace_id == post_id):
                raise ArchiveError("replace_id must match the replacement thread's current post ID.")
            candidate = await self.prepare(parsed_text(await self.history(target)), post_id)
            if candidate.original_thread_id:
                raise ArchiveError("A replacement must contain the original post content.")
            operation = await self.db("begin_operation", "link", old_id, stage="copying")
            commit_started = False
            try:
                if old_id and old_id != str(target.id):
                    edits = await self.crosspost_edits(post_id, old_id, target)
                    await self.db("update_operation", operation, edits=edits)
                    await self.apply_crosspost_edits(edits)
                commit_started = True
                await self.commit(target, candidate, post_id=post_id, operation=operation, replace_id=replace_id)
            except Exception as error:
                if commit_started and await self.write_committed(operation, error):
                    return
                await self.try_restore_operation(operation)
                raise

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, event):
        if archive_forum(self.bot.get_channel(event.parent_id)):
            await self.sync_gateway_event(str(event.thread_id), deleted=True)

    async def sync_thread(self, thread, *, manual=None, operation=None):
        if await self.db("pending_replacement", thread.id):
            return None, "unchanged"
        post_id = await self.post_id_for(thread.id)
        candidate = await self.prepare(parsed_text(await self.history(thread)), post_id, manual=manual)
        return await self.commit(thread, candidate, post_id=post_id, operation=operation)

    async def iter_threads(self, forum):
        seen = set()
        for thread in forum.threads:
            seen.add(thread.id)
            yield thread
        async for thread in forum.archived_threads(limit=None):
            if thread.id not in seen:
                seen.add(thread.id)
                yield thread

    async def reconcile_thread(self, thread_id, *, manual=None, guild_id=None):
        async with self.write_lock:
            if await self.db("pending_replacement", thread_id):
                return "unchanged"
            thread = await self.fetch_thread(thread_id)
            if thread is None:
                removed = await self.db("remove_thread", str(thread_id))
                return "deleted" if removed else "unchanged"
            if guild_id is not None and thread.guild.id != guild_id:
                raise ArchiveError("This post belongs to a different server.")
            if not archive_thread(thread):
                identity = await self.db("identity_for_thread", thread_id)
                if (identity and identity["status"] == "active") or await self.db("alias", thread_id):
                    removed = await self.db("remove_thread", str(thread_id), park={
                        "thread_id": str(thread.id), "channel_id": str(thread.parent_id), "guild_id": str(thread.guild.id),
                    })
                    return "deleted" if removed else "skipped"
                return "skipped"
            _, result = await self.sync_thread(thread, manual=manual)
            return result

    async def report_parse_error(self, interaction, thread, error):
        if isinstance(error, ValueError) and thread is not None:
            messages = []
            try:
                messages = parsed_text_for_edit(await self.history(thread), self.bot.user.id)
            except (discord.HTTPException, TimeoutError):
                pass
            view = discord.ui.LayoutView(timeout=900)
            view.add_item(ParserErrorItem(thread, error, messages))
            message = {"view": view}
        else:
            message = {"embed": discord.Embed(title="Archive parse error", description=parse_error_text(error)[:3900])}
        try:
            await interaction.channel.send(**message, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            logger.exception("Could not post archive parse error for thread %s: %s", thread.id if thread else None, error)
            return False
        return True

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

    @find.autocomplete("design")
    async def find_autocomplete(self, interaction: discord.Interaction, current: str):
        query = " ".join(current.casefold().split())
        if not query:
            return []

        terms = query.split()
        matches = []
        for post_id, title, title_key in self.post_titles:
            if post_id == query:
                rank = 0
            elif post_id.startswith(query):
                rank = 1
            elif title_key == query:
                rank = 2
            elif all(term in title_key for term in terms):
                rank = 3
            else:
                continue
            matches.append((rank, title_key, post_id, title))

        return [
            app_commands.Choice(name=f"{post_id} | {title}"[:100], value=post_id)
            for _, _, post_id, title in sorted(matches)[:25]
        ]

    @app_commands.command(name="render_from_db", description="Post a Components V2 preview from the archive database")
    @app_commands.describe(post_id="The base-36 archive post ID")
    @app_commands.guild_only()
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def render_from_db(self, interaction: discord.Interaction, post_id: str):
        await interaction.response.defer(ephemeral=True)
        posted = []
        try:
            archive_id = decode_post_id(post_id)
            display_id = encode_post_id(archive_id)
            channel = interaction.channel
            if not isinstance(channel, discord.abc.Messageable):
                raise ArchiveError("Run this command in a channel or thread that can receive messages.")
            await self.ensure_database()
            design = await self.db("design", archive_id)
            if not design or design.get("guild_id") not in (None, str(interaction.guild_id)):
                raise ArchiveError(f"Post #{display_id} was not found in this server.")
            if not isinstance(design.get("post_data"), dict) or not design["post_data"]:
                raise ArchiveError(f"Post #{display_id} has no design data to render.")

            manual_measurements = load_manual_measurements()
            views = rendered_post_views(design, manual_measurements=manual_measurements)
            allowed_mentions = discord.AllowedMentions.none()
            top_message = await channel.send(view=views[0], allowed_mentions=allowed_mentions)
            posted.append(top_message)
            footer_view = rendered_post_views(
                design, top_message_url=top_message.jump_url, manual_measurements=manual_measurements,
            )[-1]
            if len(views) == 1:
                await top_message.edit(view=footer_view, allowed_mentions=allowed_mentions)
            else:
                for view in [*views[1:-1], footer_view]:
                    posted.append(await channel.send(view=view, allowed_mentions=allowed_mentions))
        except Exception as error:
            remaining = []
            for message in reversed(posted):
                try:
                    await message.delete()
                except discord.NotFound:
                    pass
                except Exception:
                    remaining.append(message.jump_url)
                    logger.exception("Could not remove partial archive preview message %s", message.id)
            if remaining:
                logger.error("Could not finish rendering post #%s", display_id, exc_info=error)
                error = ArchiveError(f"Rendering post #{display_id} failed. A partial preview remains at {remaining[-1]}.")
            await archive_error(interaction, error)
            return
        await interaction.followup.send(f"Rendered post #{display_id}. {posted[0].jump_url}", ephemeral=True)

    @app_commands.command(name="parse_post", description="Resync an archive post with the database")
    @app_commands.describe(thread="A live archive thread", post_id="An existing base-36 archive post ID", thread_id="A Discord thread ID, including deleted crossposts")
    @app_commands.checks.has_any_role(*PARSE_ROLES)
    async def parse_post(self, interaction: discord.Interaction, thread: discord.Thread | None = None,
                         post_id: str | None = None, thread_id: str | None = None):
        await interaction.response.defer(ephemeral=True)
        try:
            if sum(argument is not None for argument in (thread, post_id, thread_id)) != 1:
                raise ArchiveError("Provide one thread, post ID, or Discord thread ID.")
            archive_id = decode_post_id(post_id) if post_id is not None else None
            if thread is not None and (not archive_thread(thread) or thread.guild.id != interaction.guild_id):
                raise ArchiveError("This thread is outside this server's main archive.")
            if thread_id is not None and not re.fullmatch(r"[0-9]{15,21}", thread_id):
                raise ArchiveError("Enter a Discord thread ID.")
            await self.ensure_database()
            if archive_id is not None:
                identity = await self.db("identity", archive_id)
                display_id = encode_post_id(archive_id)
                if not identity or identity.get("guild_id") not in (None, str(interaction.guild_id)):
                    raise ArchiveError(f"Post #{display_id} was not found in this server.")
                if identity["status"] in {"deleted", "niche"}:
                    raise ArchiveError(f"Post #{display_id} is outside the live archive.")
                thread_id = identity.get("thread_id")
            if thread is not None:
                thread_id = str(thread.id)
            if thread_id is None:
                raise ArchiveError("No Discord thread is associated with this post.")
            if thread is None:
                thread = await self.fetch_thread(thread_id)
                if thread is None:
                    entry = await self.db("identity_for_thread", thread_id) or await self.db("alias", thread_id)
                    if not entry:
                        raise ArchiveError("This Discord thread is not in the archive index.")
                    if entry.get("guild_id") not in (None, str(interaction.guild_id)):
                        raise ArchiveError("This thread is not in this server's archive.")
                    if entry.get("guild_id") is None and not interaction.guild.get_channel(int(entry.get("channel_id", 0))):
                        raise ArchiveError("The thread's archive forum could not be verified.")
                elif thread.guild.id != interaction.guild_id or not archive_thread(thread):
                    raise ArchiveError("This thread is outside this server's main archive.")
        except Exception as error:
            await archive_error(interaction, error)
            return
        try:
            result = await self.reconcile_thread(thread_id, guild_id=interaction.guild_id)
        except Exception as error:
            posted = await self.report_parse_error(interaction, thread, error)
            if not interaction.is_expired():
                if posted:
                    await interaction.edit_original_response(content="Parsing failed. The error is posted in this channel.")
                else:
                    await archive_error(interaction, error)
            return
        await interaction.followup.send(f"Archive sync: {result}.", ephemeral=True)

    async def reconcile_forums(self, interaction, forums, *, update_progress, whole_archive=False):
        counts = Counter()
        checked = 0
        self.active_resyncs += 1
        try:
            await self.ensure_database()
            manual = self.load_manual()
            known = await self.db(
                "known_threads", str(interaction.guild_id), {str(forum.id) for forum in forums}, whole_archive=whole_archive,
            )
            for index, forum in enumerate(forums, 1):
                status = f"Parsing {forum.mention} (forum {index}/{len(forums)})."
                await update_progress(f"{status} Checked {checked} threads.", force=index == 1)
                try:
                    async for thread in self.iter_threads(forum):
                        known.discard(str(thread.id))
                        try:
                            result = await self.reconcile_thread(thread.id, manual=manual, guild_id=interaction.guild_id)
                        except Exception as error:
                            counts["failed"] += 1
                            if counts["failed"] <= 10:
                                await self.report_parse_error(interaction, thread, error)
                        else:
                            counts[result] += 1
                        checked += 1
                        await update_progress(f"{status} Checked {checked} threads.")
                except (discord.HTTPException, discord.InvalidData, TimeoutError) as error:
                    counts["failed"] += 1
                    await self.report_parse_error(interaction, None, error)
            # Missing from the listing is insufficient evidence of deletion.
            missing = len(known)
            for index, thread_id in enumerate(sorted(known), 1):
                await update_progress(
                    f"Verifying thread {index}/{missing} missing from the forum listings. Checked {checked} threads.",
                    force=index == 1,
                )
                try:
                    result = await self.reconcile_thread(thread_id, manual=manual, guild_id=interaction.guild_id)
                except Exception as error:
                    counts["failed"] += 1
                    logger.warning("Could not verify archive thread %s: %s", thread_id, error)
                else:
                    counts[result] += 1
                checked += 1
        finally:
            self.active_resyncs -= 1
        return counts

    async def run_resync(self, interaction, forums, *, whole_archive=False):
        mentions = discord.AllowedMentions.none()
        response = await interaction.response.send_message(
            embed=discord.Embed(title="Parsing status", description="Beginning archive parsing…"),
            ephemeral=False, allowed_mentions=mentions,
        )
        status_message = None
        try:
            message_id = response.message_id or (await interaction.original_response()).id
            channel = interaction.client.get_partial_messageable(interaction.channel_id)
            # The channel message can still be edited after the interaction expires.
            status_message = channel.get_partial_message(message_id)
        except discord.HTTPException as error:
            logger.warning("Could not look up the archive parsing status message: %s", error)

        clock = asyncio.get_running_loop().time
        last_update = clock()

        async def update_progress(content, *, force=False):
            nonlocal last_update
            if status_message is None and interaction.is_expired():
                return False
            now = clock()
            if not force and now - last_update < 5:
                return True
            last_update = now
            embed = discord.Embed(title="Parsing status", description=content)
            try:
                if status_message is None:
                    await interaction.edit_original_response(embed=embed, allowed_mentions=mentions)
                else:
                    await status_message.edit(embed=embed, allowed_mentions=mentions)
            except discord.HTTPException as error:
                logger.warning("Could not update archive sync progress: %s", error)
                return False
            return True

        try:
            counts = await self.reconcile_forums(
                interaction, forums, update_progress=update_progress, whole_archive=whole_archive,
            )
        except Exception as error:
            failure = f"Archive parsing stopped before completion.\n{parse_error_text(error)[:3900]}"
            if not await update_progress(failure, force=True):
                logger.error("Archive parsing stopped before completion", exc_info=error)
            return
        summary = ", ".join(f"{counts[key]} {key}" for key in ("created", "updated", "deleted", "unchanged", "failed", "skipped"))
        if counts["failed"] > 10:
            summary += ". Use /parse_post for individual errors"
        summary = f"Archive sync complete. {summary}."
        if not await update_progress(summary, force=True):
            await interaction.client.get_cog("Utility").log(
                title="Archive sync finished",
                message=f"{summary}\nRequested by {interaction.user.mention}",
            )

    @app_commands.command(name="parse_channel", description="Resync an archive forum with the database")
    @app_commands.checks.has_any_role(*PARSE_ROLES)
    async def parse_channel(self, interaction: discord.Interaction, channel: discord.ForumChannel):
        if not archive_forum(channel):
            await interaction.response.send_message("This forum is outside the main archive sync.", ephemeral=True)
            return
        await self.run_resync(interaction, [channel])

    @app_commands.command(name="parse_archive", description="Resync the main archive with the database")
    @app_commands.checks.has_any_role(*PARSE_ROLES)
    async def parse_archive(self, interaction: discord.Interaction):
        forums = [forum for forum in interaction.guild.forums if archive_forum(forum)]
        await self.run_resync(interaction, forums, whole_archive=True)

    @app_commands.command(name="rebuild_site", description="Request a rebuild of the archive website")
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def rebuild_site(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        status = await self.dispatch_rebuild(force=True)
        await interaction.followup.send(status, ephemeral=True)

    async def dispatch_rebuild(self, *, force=False):
        async with self.rebuild_lock:
            if self.active_resyncs and not force:
                return None
            batch = []
            if self.initialized:
                try:
                    batch = await self.db("rebuild_batch")
                except Exception:
                    if not force:
                        raise
                    logger.exception("Could not read queued rebuilds")
            if not force and not batch:
                return None
            status, success = await self.request_rebuild()
            if success and batch:
                await self.db("acknowledge_rebuild", batch)
            return status

    async def request_rebuild(self):
        hook_url = os.getenv("WEBSITE_DEPLOY_HOOK_URL", "").strip()
        if not hook_url:
            return "Website rebuild is pending because WEBSITE_DEPLOY_HOOK_URL is unset.", False
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(hook_url, allow_redirects=False) as response:
                    if not 200 <= response.status < 300:
                        return f"Website rebuild request failed (HTTP {response.status}).", False
                    result = await response.json()
        except TimeoutError:
            return "Website rebuild request could not be confirmed (timed out).", False
        except (aiohttp.ClientError, ValueError):
            return "Website rebuild request failed.", False
        if isinstance(result, dict) and result.get("success") is True:
            return "Website rebuild requested.", True
        return "Website rebuild request failed.", False

    async def run_pending_work(self):
        await self.bot.wait_until_ready()
        last_status = None
        while not self.bot.is_closed():
            try:
                await self.ensure_database()
                async with self.write_lock:
                    for thread_id, (tags, deleted) in tuple(self.gateway_retries.items()):
                        try:
                            await self.apply_gateway_event(thread_id, tags, deleted)
                        except Exception as error:
                            logger.warning("Discord archive update for %s is still pending: %s", thread_id, error)
                        else:
                            self.gateway_retries.pop(thread_id, None)
                    for operation in await self.db("pending_operations"):
                        try:
                            await self.recover(operation)
                        except Exception as error:
                            logger.warning("Archive operation %s is still pending: %s", operation["_id"], error)
                status = await self.dispatch_rebuild()
                if status and status != last_status:
                    logger.info("%s", status)
                last_status = status
            except Exception:
                logger.exception("Archive background work could not run")
            await asyncio.sleep(30)

    async def recover(self, operation):
        kind = operation["kind"]
        thread_id = operation.get("thread_id")
        if kind in {"move", "link", "restore"}:
            await self.restore_operation(operation)
        elif thread_id and (kind == "delete" or (kind == "create" and operation.get("stage") != "ready")):
            await self.complete_delete(thread_id, operation["_id"])
        elif thread_id and kind in {"resync", "metadata", "create"}:
            thread = await self.fetch_thread(thread_id)
            if thread is None:
                await self.db("remove_thread", thread_id, operation=operation["_id"])
            elif not archive_thread(thread):
                await self.db("finish_operation", operation["_id"])
            elif kind == "metadata" and await self.sync_metadata(thread, {"name", "applied_tags"}, operation=operation["_id"]):
                return
            else:
                try:
                    await self.sync_thread(thread, operation=operation["_id"])
                except ValueError as error:
                    logger.warning("Archive thread %s needs a parser repair: %s", thread_id, error)
                    await self.db("finish_operation", operation["_id"])


def parsed_text_for_edit(messages, author_id):
    return [
        message for message in messages
        if message.author.id == author_id and message.type == discord.MessageType.default
    ]


def walk_archive_files(nodes):
    for node in nodes:
        if node["type"] == "folder":
            yield from walk_archive_files(node["children"])
        else:
            yield link_url(node["url"])


def copyable_messages(messages):
    return [
        message for message in messages
        if message.type in (discord.MessageType.default, discord.MessageType.reply)
        and (message.content or message.attachments or any(embed.type == "rich" for embed in message.embeds))
    ]


def message_snapshot(messages):
    snapshot = [(message.id, message.content, str(message.edited_at)) for message in messages]
    return hashlib.sha256(json.dumps(snapshot).encode()).hexdigest()


def check_moved_attachments(text, thread_id):
    if re.search(rf"(?:cdn\.discordapp\.com|media\.discordapp\.net|cdn\.tmcc\.dev)/attachments/{thread_id}/", text):
        raise ArchiveError("This post links to an attachment stored in its own thread. Move that file to File Link Dump first.")


def replace_thread_links(text, guild_id, old_thread, new_thread, message_ids):
    def replace(match):
        matched = match[0].rstrip(".,;:!?")
        target = discord_target(matched)
        if not target or target.server_id != guild_id or target.channel_id != old_thread:
            return match[0]
        suffix = match[0][len(matched):]
        url = f"https://discord.com/channels/{guild_id}/{new_thread}"
        if target.message_id:
            if message_ids is None or target.message_id not in message_ids:
                raise ArchiveError(f"The link {matched} points to a message that could not be moved.")
            url += f"/{message_ids[target.message_id]}"
        return url + suffix

    return DISCORD_URL_RE.sub(replace, text)


def replace_embed_links(value, links):
    if isinstance(value, str):
        return replace_thread_links(value, *links)
    if isinstance(value, list):
        return [replace_embed_links(item, links) for item in value]
    if isinstance(value, dict):
        return {key: replace_embed_links(item, links) for key, item in value.items()}
    return value


async def setup(bot):
    await bot.add_cog(Parser(bot))
