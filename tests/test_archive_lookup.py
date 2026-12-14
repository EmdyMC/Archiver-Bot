from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock

import discord

from archive_store import ArchiveStore
from cogs.archive_functions import block_archive_message_action
from cogs.parser_functions import Parser
from constants import MAIN_ARCHIVE_CATEGORIES, NICHE_ARCHIVE_CATEGORIES
from post_title_search import PostTitleSearch


class ArchiveLookupTests(unittest.IsolatedAsyncioTestCase):
    async def test_generic_message_actions_are_blocked_in_both_archive_categories(self):
        for category in (next(iter(MAIN_ARCHIVE_CATEGORIES)), next(iter(NICHE_ARCHIVE_CATEGORIES)), None):
            with self.subTest(category=category):
                forum = MagicMock(spec=discord.ForumChannel, category_id=category)
                thread = MagicMock(spec=discord.Thread)
                thread.parent = forum
                response = SimpleNamespace(send_message=AsyncMock())

                blocked = await block_archive_message_action(SimpleNamespace(response=response), thread)

                self.assertEqual(blocked, category is not None)
                self.assertEqual(response.send_message.await_count, int(blocked))

    async def test_find_shares_a_published_design_and_autocompletes_titles(self):
        cog = Parser(Mock())
        design = {"post_id": 17, "title": "Item sorter"}
        cog.ensure_database = AsyncMock()
        cog.db = AsyncMock(return_value=[design])
        cog.post_titles = PostTitleSearch([design])
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))

        await cog.find.callback(cog, interaction, "h")
        options = await cog.find_autocomplete(interaction, "sorter")

        cog.db.assert_awaited_once_with("website_designs", 17)
        interaction.response.send_message.assert_awaited_once_with("https://tmcc.dev/designs/h/")
        self.assertEqual([(choice.value, choice.name) for choice in options], [("h", "h | Item sorter")])

    def test_thread_lookup_resolves_primary_and_crossposted_threads(self):
        store = ArchiveStore.__new__(ArchiveStore)
        store.aliases = Mock()
        store.aliases.find.return_value = [
            {"_id": "42", "post_id": 17}, {"_id": "43", "post_id": 18}, {"_id": "44", "post_id": 19},
        ]
        store.designs = Mock()
        store.designs.find.return_value = [{"post_id": 17, "thread_id": "41"}, {"post_id": 18}]

        result = store.website_post_ids_for_threads([41, 42, 43, 44])

        self.assertEqual(result, {41: 17, 42: 17, 43: 18})
        query = store.designs.find.call_args.args[0]
        self.assertEqual(query["is_deleted"], {"$ne": True})
