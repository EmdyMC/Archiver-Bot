"""Apply the site's archive publication requests to Discord."""

import asyncio
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import os
import re
from threading import Event

import aiohttp
from bson import ObjectId
import discord
from pymongo.errors import PyMongoError

from archive_ids import MAX_ARCHIVE_ID, encode_post_id, post_website_url
from archive_store import ArchiveError
from constants import ARCHIVE_CATEGORIES, ARCHIVE_GUILD_ID
from discord_sync_queue import JOB_SECONDS, POLL_SECONDS, SyncClaimLost


logger = logging.getLogger(__name__)
FORUM_TAG_LIMIT = 5
NO_MENTIONS = discord.AllowedMentions.none()
DISCORD_ATTACHMENT_THREAD = re.compile(
    r"https?://(?:cdn\.discordapp\.com|media\.discordapp\.net)/attachments/([0-9]+)/", re.IGNORECASE,
)
CHANGE_FIELDS = {
    "Primary forum": "Primary Forum Change",
    "Threads": "Thread Change",
    "Title": "Title Change",
    "Tags": "Tag Change",
    "Content": "Content Change",
    "Content refresh": "Content Refresh",
    "Archive state": "Archive State Change",
    "Sync record": "Sync Record Change",
}


class NeedsReview(ArchiveError):
    pass


class RetryLater(Exception):
    def __init__(self, message, seconds=POLL_SECONDS):
        super().__init__(message)
        self.seconds = seconds


class PostRejected(ArchiveError):
    """Discord confirmed that a one-shot POST did not create anything."""


@dataclass(frozen=True)
class SyncChange:
    category: str
    before: str = ""
    after: str = ""
    thread_id: str | None = None


@dataclass(frozen=True)
class SyncResult:
    action: str
    title: str | None
    thread_ids: tuple[str, ...]
    changes: tuple[SyncChange, ...]


def component_lines(components):
    for component in components:
        if content := component.get("content"):
            yield content
        if (url := component.get("url")) and component.get("label") != "Jump to Top":
            yield f"{component.get('label') or 'Link'} · {url}"
        for item in component.get("items", ()):
            if url := item.get("media", {}).get("url"):
                yield f"{item.get('description') or 'Image'} · {url}"
        yield from component_lines(component.get("components", ()))


def message_lines(message):
    if message.content and not re.search(r"\nDiscord publish [0-9a-f]{24}\Z", message.content):
        yield message.content
    for embed in message.embeds:
        if embed.type == "rich":
            yield from (text for text in (embed.title, embed.description) if text)
            yield from (f"{field.name}\n{field.value}" for field in embed.fields)
    yield from component_lines(component.to_dict() for component in message.components)


def diff_text(text):
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text)
    return re.sub(r"``(?=`)", "``\u200b", text)


class DiscordSyncWorker:
    def __init__(self, parser, render):
        self.parser = parser
        self.bot = parser.bot
        self.render = render
        self.wake = asyncio.Event()

    @property
    def queue(self):
        return self.parser.store.discord_sync

    async def run(self):
        await self.bot.wait_until_ready()
        watcher = asyncio.create_task(self.watch())
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                while not self.bot.is_closed():
                    self.wake.clear()
                    try:
                        await self.parser.ensure_database()
                        while not self.bot.is_closed():
                            job = await asyncio.to_thread(self.queue.claim)
                            if job is None:
                                break
                            await self.apply(job, http)
                    except Exception:
                        logger.exception("Could not process the Discord archive queue")
                    try:
                        await asyncio.wait_for(self.wake.wait(), POLL_SECONDS)
                    except TimeoutError:
                        pass
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    async def watch(self):
        loop = asyncio.get_running_loop()
        while not self.bot.is_closed():
            stop = Event()
            task = None
            try:
                await self.parser.ensure_database()
                task = asyncio.create_task(asyncio.to_thread(self.watch_until_stopped, loop, stop))
                await asyncio.shield(task)
            except asyncio.CancelledError:
                stop.set()
                if task is not None:
                    await asyncio.gather(task, return_exceptions=True)
                raise
            except (ArchiveError, PyMongoError):
                logger.warning("Discord archive change stream unavailable. Polling the queue.", exc_info=True)
            await asyncio.sleep(POLL_SECONDS)

    def watch_until_stopped(self, loop, stop):
        with self.queue.watch() as stream:
            # Scan after each subscription as well as on startup. The queue holds
            # every outstanding request, including changes between subscriptions.
            loop.call_soon_threadsafe(self.wake.set)
            while not stop.is_set() and stream.alive:
                change = stream.try_next()
                if change is None:
                    continue
                fields = change.get("updateDescription", {}).get("updatedFields", {})
                if change["operationType"] != "update" or fields.get("pending") is True:
                    loop.call_soon_threadsafe(self.wake.set)

    async def apply(self, job, http):
        status, error, retry_after = "synced", None, None
        result = None
        try:
            async with asyncio.timeout(JOB_SECONDS):
                result = await self.reconcile(job, http)
        except SyncClaimLost:
            status = "superseded"
        except NeedsReview as exc:
            status, error = "needs_review", exc
        except RetryLater as exc:
            status, error, retry_after = "retrying", exc, exc.seconds
        except (TimeoutError, PyMongoError, aiohttp.ClientError, discord.DiscordServerError) as exc:
            status, error, retry_after = "retrying", exc, POLL_SECONDS
        except (ArchiveError, ValueError, discord.HTTPException) as exc:
            status, error = "failed", exc
        except Exception as exc:
            logger.exception("Discord sync failed for post %s", job["_id"])
            status, error = "failed", f"Unexpected {type(exc).__name__}. Check the bot logs."
        released = await asyncio.to_thread(self.queue.release, job, status, error=error, retry_after=retry_after)
        self.parser.post_titles_changed.set()
        if error is not None:
            logger.warning("Discord sync for post %s is %s: %s", job["_id"], status, error)
        log_unchanged = released and job.get("force_render_id") is not None
        log_success = result is not None and (result.action != "unchanged" or log_unchanged)
        if log_success or (released and status in {"failed", "needs_review"}):
            await self.log_outcome(job["_id"], status, result, error)

    async def log_outcome(self, post_id, status, result, error):
        utility = self.bot.get_cog("Utility")
        if utility is None:
            return

        valid_id = isinstance(post_id, int) and not isinstance(post_id, bool) and 0 < post_id <= MAX_ARCHIVE_ID
        label = f"Post #{encode_post_id(post_id)}" if valid_id else f"Queue entry {str(post_id)[:100]}"
        lines = [label]
        if result is not None:
            title = f"Archive post {result.action}"
            observed = {change.category for change in result.changes}
            categories = [category for category in CHANGE_FIELDS if category in observed]
            if result.action == "updated" or len(categories) > 1:
                title += " · " + ", ".join(categories)
            colour = discord.Color.default() if result.action == "unchanged" else discord.Color.green()
            if result.title:
                lines[0] += " · " + discord.utils.escape_markdown(" ".join(result.title.splitlines()))
            links = ", ".join(f"<#{thread_id}>" for thread_id in result.thread_ids)
            lines.append(f"Threads: {links or 'None'}")
        else:
            title = "Archive sync needs review" if status == "needs_review" else "Archive sync failed"
            colour = discord.Color.orange() if status == "needs_review" else discord.Color.red()
            lines.append(discord.utils.escape_markdown(str(error)[:500]))
        embed = discord.Embed(title=title, description="\n".join(lines)[:4000], color=colour)
        if result is not None:
            thread_numbers = {thread_id: index for index, thread_id in enumerate(result.thread_ids, 1)}
            grouped = defaultdict(list)
            for change in result.changes:
                grouped[change.category, change.before, change.after].append(change.thread_id)
            fields = sorted(grouped.items(), key=lambda field: categories.index(field[0][0]))
            for (category, before, after), thread_ids in fields:
                if not (block := utility.get_diff_block(diff_text(before), diff_text(after))):
                    continue
                name = CHANGE_FIELDS[category]
                numbers = sorted({thread_numbers[key] for key in thread_ids if key in thread_numbers})
                if numbers and len(numbers) < len(thread_numbers):
                    label = "Thread" if len(numbers) == 1 else "Threads"
                    name += f" · {label} " + ", ".join(map(str, numbers))
                value = f"```ansi\n{block}\n```"
                if len(embed.fields) >= 25 or len(embed) + len(name) + len(value) > 5900:
                    embed.set_footer(text="Additional changes omitted for length")
                    break
                embed.add_field(name=name[:256], value=value, inline=False)
        try:
            async with asyncio.timeout(10):
                await utility.log_embed(embed=embed)
        except (discord.HTTPException, aiohttp.ClientError, TimeoutError):
            logger.warning("Could not send the Discord sync log for post %s", post_id, exc_info=True)

    async def save_copy(self, job, forum_id, copy, *, current=False, bind=False, remove=(), **fields):
        updated = {**copy, **fields}
        for name in remove:
            updated.pop(name, None)
        await self.parser.db("write_discord_copy", job, forum_id, updated, current=current, bind=bind)
        copy.clear()
        copy.update(updated)

    async def reconcile(self, job, http):
        post_id = job["_id"]
        if not isinstance(post_id, int) or isinstance(post_id, bool) or not 0 < post_id <= MAX_ARCHIVE_ID:
            raise ArchiveError("Expected a positive numeric archive post ID.")

        design = await self.parser.db("design", post_id)
        identity = await self.parser.db("identity", post_id) or {}
        copies = identity.get("discord_sync")
        previous = identity.get("discord_sync_applied")
        if copies is None:
            legacy_thread = await self.legacy_thread(identity, design)
            copies, previous = await self.parser.db("prepare_discord_copies", job, legacy_thread)

        if previous is not None:
            old_forums = previous["forum_ids"]
        else:
            # Existing deployments may have synced posts before we stored the applied state.
            old_forums = [forum_id for forum_id, copy in copies.items() if copy.get("thread_id")]
            primary = identity.get("channel_id")
            if not identity.get("thread_id"):
                old_forums = []
            elif primary:
                old_forums = [primary, *(forum_id for forum_id in old_forums if forum_id != primary)]

        destinations = {}
        views = []
        retained_design = design and design.get("is_deleted") is not True
        if retained_design and design.get("is_unpublished") is not True:
            destinations = await self.destinations(design, copies)
            views = self.render_design(design)

        prior_threads = {forum_id: copies.get(forum_id, {}).get("thread_id") for forum_id in old_forums}
        changes = []
        # Recover any thread creation that was interrupted before its ID was saved,
        # even if that forum has since been removed from the design.
        for forum_id, copy in copies.items():
            if attempt := copy.get("create_attempt"):
                thread = await self.recover_thread(attempt)
                await self.save_copy(job, forum_id, copy, bind=True, remove=("create_attempt",),
                                     thread_id=str(thread.id))
                changes.append(SyncChange("Threads", after=f"Recovered thread {thread.id}"))

        deletions = {forum_id for forum_id, copy in copies.items() if copy.get("delete_pending")}
        if retained_design:
            removing = (copies.keys() - destinations.keys()) | deletions
            removing_threads = {copies[forum_id].get("thread_id") for forum_id in removing} - {None}
            if removing_threads:
                payload = json.dumps([design.get("post_data"), *(view.to_components() for view in views)], default=str)
                linked_threads = removing_threads.intersection(DISCORD_ATTACHMENT_THREAD.findall(payload))
                if linked_threads:
                    thread_id = min(linked_threads)
                    raise NeedsReview(f"Replace direct Discord attachment links from thread {thread_id} before removing it.")

        # Finish any committed deletion before recreating a copy requested by a newer edit.
        for forum_id in sorted(deletions & destinations.keys()):
            await self.remove_copy(job, forum_id, copies[forum_id])
            del copies[forum_id]

        legacy_reply_texts = (identity.get("source_messages") or ())[1:]
        primary_forum = next(iter(destinations), None)
        crosspost_titles = await self.crosspost_titles(post_id, design, copies) if len(destinations) > 1 else {}
        for forum_id, (forum, tags) in destinations.items():
            copy = copies.setdefault(forum_id, {})
            title = design["title"]
            if forum_id != primary_forum:
                title = crosspost_titles.get(forum_id, title)
            if thread_id := copy.get("thread_id"):
                thread = await self.mapped_thread(thread_id, forum_id)
                if thread is None:
                    raise NeedsReview(f"Mapped Discord thread {thread_id} is missing. Verify the mapping before recreating it.")
            else:
                thread = await self.create_thread(job, forum, title, tags, copy, http)
            legacy_replies = legacy_reply_texts if str(thread.id) == identity.get("thread_id") else ()
            changes.extend(await self.render_thread(
                job, thread, design, tags, copy, http, legacy_replies, title=title,
            ))

        # A move creates and renders all destinations before removing former copies.
        removed_title = None
        for forum_id in sorted(copies.keys() - destinations.keys()):
            copy = copies[forum_id]
            if thread_id := copy.get("thread_id"):
                prior_threads[forum_id] = thread_id
            title = await self.remove_copy(job, forum_id, copy)
            if title and (removed_title is None or old_forums and old_forums[0] == forum_id):
                removed_title = title

        forum_ids = list(destinations)
        current_threads = {forum_id: copies[forum_id]["thread_id"] for forum_id in forum_ids}
        if prior_threads != current_threads:
            changes.insert(0, SyncChange("Threads", self.thread_summary(prior_threads),
                                         self.thread_summary(current_threads)))
        if old_forums and primary_forum and old_forums[0] != primary_forum:
            changes.insert(0, SyncChange("Primary forum", self.forum_label(old_forums[0]),
                                         self.forum_label(primary_forum)))
        render_hash = None
        if forum_ids:
            rendered = {forum_id: [copies[forum_id].get("render_hash"), sorted(tag.id for tag in tags)]
                        for forum_id, (_, tags) in destinations.items()}
            payload = json.dumps([design["title"], rendered], sort_keys=True)
            render_hash = hashlib.sha256(payload.encode()).hexdigest()
        await self.parser.db("set_discord_primary", job, forum_ids, copies, render_hash=render_hash)

        if not forum_ids:
            action = "deleted" if prior_threads else "unchanged"
        elif not old_forums:
            action = "created"
        elif old_forums[0] != primary_forum or prior_threads.keys() != current_threads.keys():
            action = "moved"
        elif changes:
            action = "refreshed" if all(change.category == "Content refresh" for change in changes) else "updated"
        elif previous is not None and previous.get("render_hash") != render_hash:
            changes.append(SyncChange("Sync record", after="Saved the current render state"))
            action = "updated"
        else:
            action = "unchanged"
        title = design.get("title") if design else None
        return SyncResult(action, title or removed_title, tuple(current_threads.values()), tuple(changes))

    def forum_label(self, forum_id):
        forum = self.bot.get_channel(int(forum_id))
        return f"#{forum.name}" if forum is not None else f"Forum {forum_id}"

    def thread_summary(self, threads):
        lines = []
        for forum_id, thread_id in sorted(threads.items()):
            forum = self.forum_label(forum_id)
            lines.append(f"{forum} · thread {thread_id}" if thread_id else forum)
        return "\n".join(lines)

    async def remove_copy(self, job, forum_id, copy):
        thread_id = copy.get("thread_id")
        title = None
        if thread_id and (thread := await self.mapped_thread(thread_id, forum_id)):
            title = thread.name
            if copy.get("delete_pending"):
                await asyncio.to_thread(self.queue.touch, job)
            else:
                await self.save_copy(job, forum_id, copy, current=True, delete_pending=True)
            try:
                await thread.delete(reason=f"Site archive sync removed post {job['_id']} from this forum")
            except discord.NotFound as exc:
                if exc.code != 10003:
                    raise
            except discord.HTTPException as exc:
                if exc.status in {400, 401, 403, 405}:
                    await self.save_copy(job, forum_id, copy, remove=("delete_pending",))
                raise
        await self.parser.db("write_discord_copy", job, forum_id, None)
        return title

    async def legacy_thread(self, identity, design):
        thread_id = identity.get("thread_id")
        if not thread_id and identity.get("status") != "deleted" and design:
            thread_id = design.get("thread_id")
        if not thread_id:
            return None
        forum_id = identity.get("channel_id")
        if not forum_id:
            thread = await self.parser.fetch_thread(thread_id)
            if thread is None:
                raise NeedsReview(f"Cannot determine the forum for legacy Discord thread {thread_id}.")
            forum_id = thread.parent_id
        return str(forum_id), str(thread_id)

    async def mapped_thread(self, thread_id, forum_id):
        if await self.parser.db("pending_write", thread_id):
            raise NeedsReview(f"Finish the legacy Discord archive operation for thread {thread_id} before syncing it.")
        thread = await self.parser.fetch_thread(thread_id)
        if thread is not None:
            self.check_forum(thread.parent)
            if str(thread.parent_id) != forum_id:
                raise NeedsReview(f"Discord thread {thread_id} belongs to a different forum.")
        return thread

    async def crosspost_titles(self, post_id, design, copies):
        titles = design.get("crosspost_titles")
        if titles is None:
            return {
                alias["channel_id"]: title for alias in await self.parser.db("crossposts", post_id)
                if alias["_id"] == copies.get(alias["channel_id"], {}).get("thread_id")
                and isinstance(title := alias.get("title"), str) and title.strip() and len(title) <= 100
            }
        if not isinstance(titles, dict) or any(
            not isinstance(title, str) or not title.strip() or len(title) > 100 for title in titles.values()
        ):
            raise ArchiveError("Each crosspost title must be between 1 and 100 characters.")
        return titles

    async def destinations(self, design, copies):
        title = design.get("title")
        if not isinstance(title, str) or not title.strip() or len(title) > 100:
            raise ArchiveError("The design title must be between 1 and 100 characters.")
        channel_ids = design.get("channel_ids")
        if (not isinstance(channel_ids, list) or not channel_ids
                or any(not isinstance(forum_id, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", forum_id)
                       or int(forum_id) >= 1 << 64
                       for forum_id in channel_ids)):
            raise ArchiveError("Set channel_ids to a non-empty list of archive forum ID strings.")
        raw_tags = design.get("tags", design.get("source_tags", []))
        if not isinstance(raw_tags, list):
            raise ArchiveError("The design tags must be an array.")
        destinations = {}
        for forum_id in dict.fromkeys(channel_ids):
            forum = await self.bot.fetch_channel(int(forum_id))
            self.check_forum(forum)
            forum_tags = raw_tags
            if "tags" not in design:
                forum_tags = [*raw_tags, *copies.get(forum_id, {}).get("legacy_tags", [])]
            tags = self.resolve_tags(forum, forum_tags)
            if forum.flags.require_tag and not tags:
                raise ArchiveError(f"The archive forum {forum_id} requires a tag from that forum.")
            destinations[forum_id] = (forum, tags)
        return destinations

    @staticmethod
    def check_forum(forum):
        if (not isinstance(forum, discord.ForumChannel) or forum.guild.id != ARCHIVE_GUILD_ID
                or forum.category_id not in ARCHIVE_CATEGORIES):
            raise ArchiveError("Choose a forum in the server's archive.")

    @staticmethod
    def resolve_tags(forum, raw_tags):
        tags = {}
        for raw in raw_tags:
            value = str(raw.get("id", "")) if isinstance(raw, dict) else ""
            tag = forum.get_tag(int(value)) if value.isdigit() else None
            if tag is not None:
                tags[tag.id] = tag
        return list(tags.values())[:FORUM_TAG_LIMIT]

    def render_design(self, design, top_url=None):
        if not isinstance(design.get("post_data"), dict) or not design["post_data"]:
            raise ArchiveError("The design has no post_data to render.")
        try:
            return self.render(design, top_message_url=top_url)
        except (KeyError, TypeError, ValueError) as exc:
            raise ArchiveError(f"Could not render post_data: {exc}") from exc

    async def create_thread(self, job, forum, title, tags, copy, http):
        forum_id = str(forum.id)
        marker = f"{post_website_url(job['_id'])}\nDiscord publish {ObjectId()}"
        attempt = {"forum_id": forum_id, "marker": marker, "started_at": datetime.now(timezone.utc)}
        await self.save_copy(job, forum_id, copy, current=True, create_attempt=attempt)
        result = await self.post_once(job, http, f"channels/{forum.id}/threads", {
            "name": title, "applied_tags": [str(tag.id) for tag in tags],
            "message": {"content": marker, "allowed_mentions": {"parse": []}},
        }, forum_id, copy, "create_attempt")
        thread_id = str(result["id"])
        # Record the new thread before editing its starter or sending replies.
        await self.save_copy(job, forum_id, copy, bind=True, remove=("create_attempt",), thread_id=thread_id)
        thread = await self.mapped_thread(thread_id, forum_id)
        if thread is None:
            raise NeedsReview(f"Discord returned thread {thread_id} but it could not be found.")
        return thread

    async def recover_thread(self, attempt):
        forum = await self.bot.fetch_channel(int(attempt["forum_id"]))
        self.check_forum(forum)
        cutoff = attempt["started_at"].replace(tzinfo=timezone.utc) - timedelta(minutes=5)
        active = await forum.guild.active_threads()
        for thread in active:
            if thread.parent_id == forum.id and await self.matches_starter(thread, attempt, cutoff):
                return thread
        async for thread in forum.archived_threads(limit=None):
            if thread.archive_timestamp and thread.archive_timestamp < cutoff:
                break
            if await self.matches_starter(thread, attempt, cutoff):
                return thread
        raise NeedsReview(f"Discord did not confirm thread creation in forum {forum.id}. Check the forum before retrying.")

    async def matches_starter(self, thread, attempt, cutoff):
        if thread.owner_id != self.bot.user.id or thread.created_at < cutoff:
            return False
        starter = await self.parser.starter(thread)
        return starter is not None and starter.author.id == self.bot.user.id and starter.content == attempt["marker"]

    async def render_thread(self, job, thread, design, tags, copy, http, legacy_replies=(), *, title):
        forum_id = str(thread.parent_id)
        thread_id = str(thread.id)
        starter = await self.parser.starter(thread)
        if starter is None or starter.author.id != self.bot.user.id:
            raise NeedsReview("The existing forum starter must be owned by this bot to update it in place.")
        if starter.attachments:
            raise NeedsReview("The existing starter has attachments. Migrate its assets before converting it to Components V2.")
        views = self.render_design(design, starter.jump_url)
        components = [view.to_components() for view in views]
        payload = json.dumps(components, sort_keys=True)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        if legacy_replies and not copy.get("legacy_replies_checked"):
            await self.adopt_legacy_replies(job, thread, copy, legacy_replies)
        changes = {}
        updates = []
        if thread.name != title:
            changes["name"] = title
            updates.append(SyncChange("Title", thread.name, title, thread_id))
        if {tag.id for tag in thread.applied_tags} != {tag.id for tag in tags}:
            changes["applied_tags"] = tags
            unique_tags = {tag.id: tag for tag in (*thread.applied_tags, *tags)}
            names = Counter(tag.name for tag in unique_tags.values())
            labels = {tag.id: tag.name if names[tag.name] == 1 else f"{tag.name} ({tag.id})"
                      for tag in unique_tags.values()}
            before = "\n".join(sorted(labels[tag.id] for tag in thread.applied_tags))
            after = "\n".join(sorted(labels[tag.id] for tag in tags))
            updates.append(SyncChange("Tags", before, after, thread_id))
        force_render_id = job.get("force_render_id")
        force_render = force_render_id is not None and copy.get("force_render_id") != force_render_id
        needs_render = copy.get("render_hash") != digest or bool(copy.get("reply_attempt"))
        rerender = force_render or needs_render
        if not changes and not rerender and not copy.get("rearchive"):
            return updates
        if rerender:
            # A partial render must be retried even if the site reverts to the previous design.
            await self.save_copy(job, forum_id, copy, current=True, remove=("render_hash",))
        else:
            await asyncio.to_thread(self.queue.touch, job, current=True)
        restore_archive_state = not thread.archived and copy.get("rearchive")
        rearchive = thread.archived or restore_archive_state
        if thread.archived and (changes or rerender):
            await self.save_copy(job, forum_id, copy, rearchive=True)
            thread = await thread.edit(archived=False)
        try:
            if changes:
                await thread.edit(**changes)
            if rerender:
                old_lines = list(message_lines(starter))
                await self.edit_message(starter, views[0])
                old_lines.extend(await self.render_replies(job, thread, views[1:], copy, http))
                fields = {"render_hash": digest}
                if force_render:
                    fields["force_render_id"] = force_render_id
                await self.save_copy(job, forum_id, copy, **fields)
                before = "\n".join(old_lines)
                after = "\n".join(line for message in components for line in component_lines(message))
                if before.splitlines() != after.splitlines():
                    updates.append(SyncChange("Content", before, after, thread_id))
                else:
                    category = "Content" if needs_render else "Content refresh"
                    updates.append(SyncChange(category, after="Render reapplied", thread_id=thread_id))
        finally:
            if rearchive:
                async with asyncio.timeout(10):
                    if not thread.archived:
                        await thread.edit(archived=True)
                        if restore_archive_state:
                            updates.append(SyncChange("Archive state", "Open", "Archived", thread_id))
                    await self.save_copy(job, forum_id, copy, remove=("rearchive",))
        return updates

    async def adopt_legacy_replies(self, job, thread, copy, legacy_replies):
        expected = Counter(legacy_replies)
        matches = defaultdict(list)
        async for message in thread.history(limit=None, after=discord.Object(id=thread.id)):
            if (message.content in expected and message.author.id == self.bot.user.id
                    and message.type == discord.MessageType.default and not message.attachments
                    and not message.components and not any(embed.type == "rich" for embed in message.embeds)):
                matches[message.content].append(str(message.id))

        # Extra identical messages make it unclear which copies belong to the post.
        legacy_ids = {
            message_id
            for content, ids in matches.items()
            if len(ids) <= expected[content]
            for message_id in ids
        }
        tracked_ids = set(copy.get("message_ids", []))
        forum_id = str(thread.parent_id)
        if legacy_ids <= tracked_ids:
            await self.save_copy(job, forum_id, copy, current=True, legacy_replies_checked=True)
            return

        # Journal the IDs before editing or deleting them, even when the render is unchanged.
        await self.save_copy(job, forum_id, copy, current=True, remove=("render_hash",),
                             legacy_replies_checked=True, message_ids=sorted(tracked_ids | legacy_ids, key=int))

    @staticmethod
    async def edit_message(message, view):
        await message.edit(view=view, content=None, embeds=[], attachments=[], allowed_mentions=NO_MENTIONS)

    async def render_replies(self, job, thread, views, copy, http):
        forum_id = str(thread.parent_id)
        message_ids = list(copy.get("message_ids", []))
        if attempt := copy.get("reply_attempt"):
            after = discord.Object(id=discord.utils.time_snowflake(
                attempt["started_at"].replace(tzinfo=timezone.utc) - timedelta(minutes=5),
            ))
            async for message in thread.history(limit=None, after=after):
                if message.author.id == self.bot.user.id and message.content == attempt["marker"]:
                    message_ids.append(str(message.id))
                    await self.save_copy(job, forum_id, copy, remove=("reply_attempt",), message_ids=message_ids)
                    break
            else:
                raise NeedsReview(f"Discord did not confirm a reply to thread {thread.id}. Check the thread before retrying.")

        replies = []
        for message_id in message_ids:
            message = await self.fetch_reply(thread, message_id)
            if message is not None:
                self.check_reply(message)
                replies.append(message)
        live_ids = [str(message.id) for message in replies]
        if live_ids != message_ids:
            message_ids = live_ids
            await self.save_copy(job, forum_id, copy, message_ids=message_ids)
        old_lines = [line for message in replies if not attempt or message.content != attempt["marker"]
                     for line in message_lines(message)]

        for position, view in enumerate(views):
            if position < len(replies):
                message = replies[position]
            else:
                marker = f"Rendering archive post… ({ObjectId()})"
                attempt = {"marker": marker, "started_at": datetime.now(timezone.utc)}
                await self.save_copy(job, forum_id, copy, current=True, reply_attempt=attempt)
                result = await self.post_once(job, http, f"channels/{thread.id}/messages", {
                    "content": marker, "allowed_mentions": {"parse": []},
                }, forum_id, copy, "reply_attempt")
                message_id = str(result["id"])
                message_ids.append(message_id)
                await self.save_copy(job, forum_id, copy, remove=("reply_attempt",), message_ids=message_ids)
                message = await self.fetch_reply(thread, message_id)
                if message is None:
                    raise RetryLater("The new Discord reply could not be fetched.")
            self.check_reply(message)
            await self.edit_message(message, view)

        for message in replies[len(views):]:
            try:
                await message.delete()
            except discord.NotFound as exc:
                if exc.code != 10008:
                    raise
        if len(message_ids) > len(views):
            await self.save_copy(job, forum_id, copy, message_ids=message_ids[:len(views)])
        return old_lines

    @staticmethod
    async def fetch_reply(thread, message_id):
        try:
            return await thread.fetch_message(int(message_id))
        except discord.NotFound as exc:
            if exc.code == 10008:
                return None
            raise

    def check_reply(self, message):
        if message.author.id != self.bot.user.id or message.id == message.channel.id or message.attachments:
            raise NeedsReview(f"Discord message {message.id} is unsafe to replace as an archive reply.")

    async def post_once(self, job, http, path, payload, forum_id, copy, journal_field):
        token = os.getenv("DISCORD_BOT_TOKEN")
        if not token:
            await self.save_copy(job, forum_id, copy, remove=(journal_field,))
            raise PostRejected("DISCORD_BOT_TOKEN is unset.")
        # discord.py retries some 5xx responses and connection resets by default.
        # An ambiguous POST must return to the journal recovery path instead.
        headers = {"Authorization": f"Bot {token}",
                   "User-Agent": "DiscordBot (https://github.com/EmdyMC/Archiver-Bot, 1.0)"}
        async with http.post(f"https://discord.com/api/v10/{path}", json=payload, headers=headers,
                             allow_redirects=False) as response:
            if 200 <= response.status < 300:
                try:
                    result = await response.json()
                except (ValueError, aiohttp.ClientError) as exc:
                    raise RetryLater("Discord returned an unreadable response to the archive write.") from exc
                if not isinstance(result, dict) or not str(result.get("id", "")).isdigit():
                    raise RetryLater("Discord did not return an ID for the archive write.")
                return result
            if response.status == 429 or response.status in {400, 401, 403, 404, 413}:
                await self.save_copy(job, forum_id, copy, remove=(journal_field,))
                if response.status == 429:
                    try:
                        seconds = float(response.headers.get("Retry-After", POLL_SECONDS))
                    except ValueError:
                        seconds = POLL_SECONDS
                    if not math.isfinite(seconds):
                        seconds = POLL_SECONDS
                    raise RetryLater("Discord rate limited the archive write.", max(1, seconds))
                raise PostRejected(f"Discord rejected the archive write (HTTP {response.status}).")
            raise RetryLater(f"Discord did not confirm the archive write (HTTP {response.status}).")
