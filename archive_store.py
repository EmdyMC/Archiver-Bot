"""MongoDB persistence for archive identities, designs, and pending work."""

from pymongo import MongoClient, ReturnDocument, timeout
from pymongo.write_concern import WriteConcern

from archive_ids import MAX_ARCHIVE_ID
from constants import ARCHIVE_GUILD_ID, COLLECTION_NAME, DATABASE_NAME
from discord_sync_queue import DiscordSyncQueue


ARCHIVE_SCHEMA_VERSION = 1


class ArchiveError(ValueError):
    """A problem that can be reported to the archiver."""


class ArchiveStore:
    def __init__(self, uri):
        self.client = MongoClient(uri, serverSelectionTimeoutMS=5000, timeoutMS=15000)
        db = self.client.get_database(DATABASE_NAME, write_concern=WriteConcern("majority"))
        self.designs = db[COLLECTION_NAME]
        self.identities = db.archive_identities
        self.aliases = db.archive_crossposts
        self.state = db.archive_state
        self.operations = db.archive_operations
        self.discord_sync = DiscordSyncQueue(db.discord_sync)

    def close(self):
        self.client.close()

    def transaction(self, callback):
        with self.client.start_session() as session:
            return session.with_transaction(callback, write_concern=WriteConcern("majority"))

    def check_schema(self):
        if not self.state.find_one({"_id": "schema", "version": ARCHIVE_SCHEMA_VERSION}, {"_id": 1}):
            raise ArchiveError("The archive database needs setup. Run migrate_archive.py before starting archive sync.")

    def next_id(self):
        return self.state.find_one_and_update(
            {"_id": "post_id"}, {"$inc": {"value": 1}}, upsert=True,
            return_document=ReturnDocument.AFTER,
        )["value"]

    def identity_for_thread(self, thread_id, session=None):
        return self.identities.find_one({"thread_id": str(thread_id)}, session=session)

    def identity(self, post_id):
        return self.identities.find_one({"_id": post_id})

    def design(self, post_id, session=None):
        return self.designs.find_one({"post_id": post_id}, session=session)

    def prepare_discord_copies(self, job, legacy_thread):
        post_id = job["_id"]

        def prepare(session):
            self.discord_sync.touch(job, current=True, session=session)
            identity = self.identities.find_one({"_id": post_id}, session=session) or {}
            if "discord_sync" in identity:
                return identity["discord_sync"], identity.get("discord_sync_applied")

            copies = {}
            for alias in self.crossposts(post_id, session):
                forum_id = str(alias["channel_id"])
                if forum_id in copies:
                    raise ArchiveError(f"Multiple existing Discord threads are indexed for forum {forum_id}.")
                copies[forum_id] = {"thread_id": alias["_id"], "legacy_tags": alias.get("tags", [])}
            if legacy_thread:
                forum_id, thread_id = legacy_thread
                if forum_id in copies and copies[forum_id]["thread_id"] != thread_id:
                    raise ArchiveError(f"Multiple existing Discord threads are indexed for forum {forum_id}.")
                copies.setdefault(forum_id, {"thread_id": thread_id})

            forum_ids = list(copies)
            if legacy_thread:
                forum_ids.remove(legacy_thread[0])
                forum_ids.insert(0, legacy_thread[0])
            applied = {"forum_ids": forum_ids}
            self.identities.update_one({"_id": post_id}, {
                "$set": {"discord_sync": copies, "discord_sync_applied": applied},
                "$setOnInsert": {"status": "unindexed"},
            }, upsert=True, session=session)
            return copies, applied

        return self.transaction(prepare)

    def write_discord_copy(self, job, forum_id, copy, *, current=False, bind=False):
        post_id = job["_id"]
        path = f"discord_sync.{forum_id}"

        def write(session):
            self.discord_sync.touch(job, current=current, session=session)
            if copy is None:
                identity = self.identities.find_one({"_id": post_id}, session=session)
                thread_id = identity["discord_sync"][forum_id].get("thread_id")
                self.identities.update_one({"_id": post_id}, {"$unset": {path: ""}}, session=session)
                if thread_id:
                    self.aliases.delete_one({"_id": thread_id, "post_id": post_id}, session=session)
                    self.identities.update_one(
                        {"_id": post_id, "thread_id": thread_id},
                        {"$unset": {"thread_id": "", "channel_id": ""}}, session=session,
                    )
                    self.designs.update_one(
                        {"post_id": post_id, "thread_id": thread_id},
                        {"$unset": {"thread_id": ""}}, session=session,
                    )
            else:
                self.identities.update_one({"_id": post_id}, {"$set": {path: copy}}, session=session)
                if bind:
                    self.record_discord_alias(post_id, forum_id, copy, session)

        self.transaction(write)

    def record_discord_alias(self, post_id, forum_id, copy, session):
        thread_id = copy["thread_id"]
        alias = self.alias(thread_id, session)
        identity = self.identity_for_thread(thread_id, session)
        if (alias and alias["post_id"] != post_id) or (identity and identity["_id"] != post_id):
            raise ArchiveError(f"Discord thread {thread_id} already belongs to another post.")
        self.aliases.update_one({"_id": thread_id}, {
            "$set": {"post_id": post_id, "channel_id": forum_id, "guild_id": str(ARCHIVE_GUILD_ID)},
            "$setOnInsert": {"tags": []},
        }, upsert=True, session=session)

    def set_discord_primary(self, job, forum_ids, copies, *, render_hash):
        post_id = job["_id"]
        applied = {"forum_ids": forum_ids, "render_hash": render_hash}

        def set_primary(session):
            self.discord_sync.touch(job, current=True, session=session)
            if forum_ids:
                forum_id = forum_ids[0]
                thread_id = copies[forum_id]["thread_id"]
                self.identities.update_one({"_id": post_id}, {
                    "$set": {"thread_id": thread_id, "channel_id": forum_id, "guild_id": str(ARCHIVE_GUILD_ID),
                             "status": "active", "discord_sync_applied": applied},
                    "$unset": {"former_thread_id": ""},
                }, session=session)
                self.designs.update_one({"post_id": post_id}, {"$set": {"thread_id": thread_id}}, session=session)
                self.aliases.delete_one({"_id": thread_id, "post_id": post_id}, session=session)
                for also_in in forum_ids[1:]:
                    self.record_discord_alias(post_id, also_in, copies[also_in], session)
            else:
                self.identities.update_one({"_id": post_id}, {
                    "$set": {"status": "deleted", "discord_sync_applied": applied},
                    "$unset": {"thread_id": "", "channel_id": "", "former_thread_id": ""},
                }, session=session)
                self.designs.update_one({"post_id": post_id}, {"$unset": {"thread_id": ""}}, session=session)

        self.transaction(set_primary)

    def request_discord_render(self, post_id=None):
        ids = {"$type": ["int", "long"]}
        if post_id is None:
            ids.update({"$gt": 0, "$lte": MAX_ARCHIVE_ID})
        else:
            ids["$eq"] = post_id
        published = self.designs.find({
            "post_id": ids, "is_deleted": {"$ne": True}, "is_unpublished": {"$ne": True},
        }, {"_id": 0, "post_id": 1})
        with published:
            return self.discord_sync.request_render(row["post_id"] for row in published)

    def website_designs(self, post_id=None):
        with timeout(1.5):
            return self._find_website_designs(
                {"post_id": post_id if post_id is not None else {"$gt": 0}},
                {"_id": 0, "post_id": 1, "title": 1},
            )

    def website_designs_for_ids(self, post_ids):
        with timeout(1.5):
            return self._find_website_designs(
                {"post_id": {"$in": post_ids}}, {"_id": 0, "post_id": 1, "title": 1},
            )

    def _find_website_designs(self, match, projection):
        criteria = {
            **match,
            "is_deleted": {"$ne": True},
            "is_unpublished": {"$ne": True},
            "title": {"$type": "string", "$ne": ""},
        }
        return list(self.designs.find(criteria, projection))

    def website_post_ids_for_threads(self, thread_ids):
        discord_ids = {str(thread_id): thread_id for thread_id in thread_ids}
        with timeout(1.5):
            aliases = {
                row["_id"]: row["post_id"]
                for row in self.aliases.find(
                    {"_id": {"$in": list(discord_ids)}, "post_id": {"$type": ["int", "long"], "$gt": 0}},
                    {"post_id": 1},
                )
            }
            designs = self._find_website_designs(
                {"$or": [
                    {"thread_id": {"$in": list(discord_ids)}},
                    {"post_id": {"$in": list(aliases.values())}},
                ]},
                {"_id": 0, "thread_id": 1, "post_id": 1},
            )
        published = {
            post_id for row in designs
            if isinstance(post_id := row.get("post_id"), int)
            and not isinstance(post_id, bool) and 1 <= post_id <= MAX_ARCHIVE_ID
        }
        direct = {row["thread_id"]: row["post_id"] for row in designs if row.get("thread_id")}
        return {
            discord_id: post_id for thread_id, discord_id in discord_ids.items()
            if (post_id := aliases.get(thread_id, direct.get(thread_id))) in published
        }

    def alias(self, thread_id, session=None):
        return self.aliases.find_one({"_id": str(thread_id)}, session=session)

    def crossposts(self, post_id, session=None):
        return list(self.aliases.find({"post_id": post_id}, session=session).sort("_id", 1))

    def pending_write(self, thread_id):
        thread_id = str(thread_id)
        return self.operations.find_one({"$or": [
            {"thread_id": thread_id}, {"replacement_id": thread_id, "stage": {"$ne": "committed"}},
        ]})
