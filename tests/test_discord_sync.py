import asyncio
from contextlib import nullcontext
from datetime import datetime, timezone
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from discord_sync import DiscordSyncWorker, NeedsReview
from discord_sync_queue import DiscordSyncQueue


class DiscordSyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        guild = SimpleNamespace(id=456, active_threads=AsyncMock())
        self.forums = {
            forum_id: SimpleNamespace(id=forum_id, guild=guild, flags=SimpleNamespace(require_tag=False))
            for forum_id in (123, 124, 125)
        }
        self.threads = {
            str(thread_id): SimpleNamespace(id=thread_id, parent=forum, parent_id=forum.id,
                                            owner_id=42, created_at=datetime.now(timezone.utc), delete=AsyncMock())
            for thread_id, forum in zip((555, 556, 557), self.forums.values())
        }
        guild.active_threads.return_value = list(self.threads.values())
        self.design = {"post_id": 17, "title": "Test", "channel_ids": ["123"], "tags": [],
                       "post_data": {"description": "Example"}}
        self.copies = {}
        self.store = SimpleNamespace(discord_sync=SimpleNamespace(touch=Mock()))
        self.primary = Mock()
        self.parser = SimpleNamespace(
            bot=SimpleNamespace(user=SimpleNamespace(id=42), fetch_channel=AsyncMock(side_effect=self.forums.get)),
            fetch_thread=AsyncMock(side_effect=self.threads.get), starter=AsyncMock(), db=self.db, store=self.store,
        )
        self.worker = DiscordSyncWorker(self.parser, Mock(return_value=[SimpleNamespace(to_components=lambda: [])]))
        self.worker.check_forum = Mock()
        self.worker.render_thread = AsyncMock()
        self.worker.post_once = AsyncMock(side_effect=lambda job, http, path, payload, forum_id, copy, field: {
            "id": {"123": "555", "124": "556", "125": "557"}[forum_id],
        })
        self.job = {"_id": 17}

    async def db(self, name, *args, **kwargs):
        if name == "write_discord_copy":
            _, forum_id, copy = args
            if copy is None:
                self.copies.pop(forum_id)
            else:
                self.copies[forum_id] = dict(copy)
        elif name == "set_discord_primary":
            self.primary(args[1])
        else:
            return {"design": self.design, "identity": {"discord_sync": {
                key: dict(copy) for key, copy in self.copies.items()
            }}, "pending_write": None}[name]

    async def test_each_unique_channel_gets_a_copy_and_retry_edits_in_place(self):
        self.design["channel_ids"] = ["123", "124", "123"]

        await self.worker.reconcile(self.job, None)
        await self.worker.reconcile(self.job, None)

        self.assertEqual(self.copies, {"123": {"thread_id": "555"}, "124": {"thread_id": "556"}})
        self.assertEqual(self.worker.post_once.await_count, 2)
        self.assertEqual(self.worker.render_thread.await_count, 4)
        self.primary.assert_called_with(["123", "124"])

    async def test_move_renders_destination_before_deleting_removed_copy(self):
        self.copies.update({"123": {"thread_id": "555"}, "124": {"thread_id": "556"}})
        self.design["channel_ids"] = ["124", "125"]

        async def observe_render(job, thread, *args):
            self.threads["555"].delete.assert_not_awaited()

        self.worker.render_thread.side_effect = observe_render
        await self.worker.reconcile(self.job, None)

        self.threads["555"].delete.assert_awaited_once()
        self.threads["556"].delete.assert_not_awaited()
        self.assertEqual(self.copies, {"124": {"thread_id": "556"}, "125": {"thread_id": "557"}})
        self.primary.assert_called_once_with(["124", "125"])

    async def test_move_holds_when_design_uses_an_attachment_from_the_old_thread(self):
        self.copies["123"] = {"thread_id": "555"}
        self.design["channel_ids"] = ["124"]
        self.worker.render.return_value = [SimpleNamespace(to_components=lambda: [
            {"url": "https://cdn.discordapp.com/attachments/555/123/example.png"},
        ])]

        with self.assertRaises(NeedsReview):
            await self.worker.reconcile(self.job, None)

        self.worker.post_once.assert_not_awaited()
        self.threads["555"].delete.assert_not_awaited()

    async def test_deleted_design_removes_all_known_copies(self):
        self.copies.update({"123": {"thread_id": "555"}, "124": {"thread_id": "556"}})
        self.design = None

        await self.worker.reconcile(self.job, None)

        self.threads["555"].delete.assert_awaited_once()
        self.threads["556"].delete.assert_awaited_once()
        self.worker.post_once.assert_not_awaited()
        self.assertEqual(self.copies, {})
        self.primary.assert_called_once_with([])

    async def test_lost_create_response_recovers_thread_using_starter(self):
        async def lost_response(job, http, path, payload, *args):
            self.parser.starter.return_value = SimpleNamespace(
                author=SimpleNamespace(id=42), content=payload["message"]["content"],
            )
            raise TimeoutError()

        self.worker.post_once.side_effect = lost_response
        with self.assertRaises(TimeoutError):
            await self.worker.reconcile(self.job, None)
        self.assertIn("create_attempt", self.copies["123"])

        await self.worker.reconcile(self.job, None)

        self.worker.post_once.assert_awaited_once()
        self.assertEqual(self.copies, {"123": {"thread_id": "555"}})
        self.worker.render_thread.assert_awaited_once()

    async def test_unresolved_create_does_not_publish_again(self):
        async def archived_threads(**kwargs):
            for thread in ():
                yield thread

        self.forums[123].archived_threads = archived_threads
        self.parser.starter.return_value = None
        self.copies["123"] = {"create_attempt": {
            "forum_id": "123", "marker": "expected starter", "started_at": datetime.now(timezone.utc),
        }}

        with self.assertRaises(NeedsReview):
            await self.worker.reconcile(self.job, None)

        self.worker.post_once.assert_not_awaited()

    def test_stream_wakes_for_site_changes_and_ignores_bot_updates(self):
        stream = Mock()
        stream.try_next.side_effect = [
            {"operationType": "update", "updateDescription": {"updatedFields": {"pending": False}}},
            {"operationType": "update", "updateDescription": {"updatedFields": {"pending": True}}},
        ]
        type(stream).alive = property(lambda _: stream.try_next.call_count < 2)
        queue = Mock()
        queue.watch.return_value = nullcontext(stream)
        self.parser.store = SimpleNamespace(discord_sync=queue)
        loop = Mock()

        self.worker.watch_until_stopped(loop, Event())

        self.assertEqual(loop.call_soon_threadsafe.call_count, 2)

    async def test_startup_scan_poll_and_stream_wake(self):
        for poll in (True, False):
            with self.subTest(poll=poll):
                first = asyncio.Event()
                second = asyncio.Event()
                jobs = iter([self.job, None, self.job, None])

                async def apply(*args):
                    (second if first.is_set() else first).set()

                self.parser.ensure_database = AsyncMock()
                self.parser.bot.wait_until_ready = AsyncMock()
                self.parser.bot.is_closed = second.is_set
                queue = SimpleNamespace(claim=lambda: next(jobs, None))
                self.parser.store = SimpleNamespace(discord_sync=queue)
                self.worker.apply = apply
                self.worker.watch = AsyncMock()
                with patch("discord_sync.POLL_SECONDS", .01 if poll else 30):
                    task = asyncio.create_task(self.worker.run())
                    try:
                        await asyncio.wait_for(first.wait(), 2)
                        if not poll:
                            self.worker.wake.set()
                        await asyncio.wait_for(second.wait(), 2)
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)


class QueueTests(unittest.TestCase):
    def test_success_clears_queue_when_no_new_edit_arrived(self):
        collection = Mock()
        collection.delete_one.return_value.deleted_count = 1
        queue = DiscordSyncQueue(collection)
        job = {"_id": 17, "lease": {"token": "worker-claim"}}

        queue.release(job, "synced")

        criteria = collection.delete_one.call_args.args[0]
        self.assertEqual(criteria["_id"], 17)
        self.assertFalse(criteria["pending"])
        self.assertEqual(criteria["lease.token"], "worker-claim")
        collection.update_one.assert_not_called()

    def test_success_preserves_a_request_queued_while_applying(self):
        collection = Mock()
        collection.delete_one.return_value.deleted_count = 0
        queue = DiscordSyncQueue(collection)
        job = {"_id": 17, "lease": {"token": "worker-claim"}}

        queue.release(job, "synced")

        self.assertFalse(collection.delete_one.call_args.args[0]["pending"])
        criteria, update = collection.update_one.call_args.args
        self.assertEqual(criteria["lease.token"], "worker-claim")
        self.assertEqual(update, {"$unset": {"lease": ""}})


if __name__ == "__main__":
    unittest.main()
