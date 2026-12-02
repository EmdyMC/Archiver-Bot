"""MongoDB persistence for archive identities, designs, and pending work."""

import json
from pathlib import Path

from bson import ObjectId
from pymongo import MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError, OperationFailure
from pymongo.read_concern import ReadConcern
from pymongo.read_preferences import ReadPreference
from pymongo.write_concern import WriteConcern

from constants import COLLECTION_NAME, DATABASE_NAME


class ArchiveError(ValueError):
    """A problem that can be reported to the archiver."""


def combined_metadata(document, crossposts):
    channels = [document["source_channel_id"]]
    tags = {tag["name"]: tag for tag in document["source_tags"]}
    for crosspost in crossposts:
        if crosspost["channel_id"] not in channels:
            channels.append(crosspost["channel_id"])
        for tag in crosspost["tags"]:
            tags.setdefault(tag["name"], tag)
    return {"channel_ids": channels, "tags": list(tags.values())}


class ArchiveStore:
    def __init__(self, uri):
        self.client = MongoClient(uri, serverSelectionTimeoutMS=5000, timeoutMS=15000)
        db = self.client.get_database(DATABASE_NAME, write_concern=WriteConcern("majority"))
        self.designs = db[COLLECTION_NAME]
        self.identities = db.archive_identities
        self.aliases = db.archive_crossposts
        self.state = db.archive_state
        self.operations = db.archive_operations
        self.rebuilds = db.archive_rebuilds

    def close(self):
        self.client.close()

    def transaction(self, callback):
        with self.client.start_session() as session:
            return session.with_transaction(callback, write_concern=WriteConcern("majority"))

    def initialize(self):
        # The manifest reserves IDs for tracked overrides, including posts with no
        # legacy design document. Other legacy posts are backfilled oldest first.
        reservations = json.loads(Path(__file__).with_name("archive_legacy_ids.json").read_text(encoding="utf-8"))
        state_key = "post_id"
        self.identities.create_index("thread_id", unique=True, sparse=True)
        self.aliases.create_index("post_id")
        self.aliases.create_index([("guild_id", 1), ("channel_id", 1)])
        self.operations.create_index([("kind", 1), ("thread_id", 1)])
        self.designs.create_index("thread_id", unique=True)
        # A partial index permits the existing ObjectId documents to be backfilled
        # in place. All subsequent writes supply a numeric application ID.
        self.designs.create_index(
            "post_id", unique=True, partialFilterExpression={"post_id": {"$exists": True}},
        )

        def validate_topology(session):
            self.state.update_one({"_id": "schema"}, {"$setOnInsert": {"version": 0}}, upsert=True, session=session)

        if self.state.find_one({"_id": "schema", "version": 1}):
            return
        try:
            self.transaction(validate_topology)
        except OperationFailure as error:
            if error.code != 20:
                raise
            raise ArchiveError("Archive sync requires a MongoDB replica set or sharded cluster.") from error

        highest = self.designs.find_one({"post_id": {"$exists": True}}, sort=[("post_id", -1)])
        existing_max = highest["post_id"] if highest else 0
        self.state.update_one(
            {"_id": state_key}, {"$max": {"value": max(existing_max, *reservations.values())}}, upsert=True,
        )
        for thread_id, post_id in reservations.items():
            identity = self.identities.find_one({"_id": post_id})
            if identity and identity.get("thread_id") != thread_id:
                raise ArchiveError(f"Migration conflict for reserved post #{post_id}.")
            self.identities.update_one(
                {"_id": post_id}, {"$setOnInsert": {"thread_id": thread_id, "status": "unindexed"}}, upsert=True,
            )

        legacy = list(self.designs.find({}, {"post_id": 1, "thread_id": 1, "channel_ids": 1, "channel_id": 1}))
        if any(not isinstance(row.get("thread_id"), str) or not row["thread_id"].isdigit() for row in legacy):
            raise ArchiveError("A legacy design has an invalid Discord thread ID. Correct it before migrating.")
        for row in sorted(legacy, key=lambda item: int(item["thread_id"])):
            thread_id = row["thread_id"]
            identity = self.identity_for_thread(thread_id)
            post_id = row.get("post_id") or (identity["_id"] if identity else self.next_id())
            if identity and identity["_id"] != post_id:
                raise ArchiveError(f"Migration conflict for thread {thread_id}.")
            channels = row.get("channel_ids") or [row.get("channel_id")]
            if not channels[0]:
                raise ArchiveError(f"Legacy design {thread_id} has no source forum.")

            def backfill(session):
                self.identities.update_one(
                    {"_id": post_id},
                    {"$set": {"thread_id": thread_id, "channel_id": str(channels[0]), "status": "active"}},
                    upsert=True, session=session,
                )
                if self.designs.update_one(
                    {"_id": row["_id"], "post_id": {"$exists": False}}, {"$set": {"post_id": post_id}}, session=session,
                ).modified_count:
                    self.mark_dirty(post_id, session)

            self.transaction(backfill)
        self.state.update_one({"_id": "schema"}, {"$set": {"version": 1}})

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

    def alias(self, thread_id, session=None):
        return self.aliases.find_one({"_id": str(thread_id)}, session=session)

    def crossposts(self, post_id, session=None):
        return list(self.aliases.find({"post_id": post_id}, session=session).sort("_id", 1))

    def known_threads(self, guild_id, channel_ids, *, whole_archive=False):
        scope = {"channel_id": {"$in": list(channel_ids)}}
        if whole_archive:
            scope = {"$or": [scope, {"guild_id": guild_id, "channel_id": {"$exists": True}}]}
        identities = self.identities.find(
            {"status": {"$in": ["active", "unindexed"]}, "thread_id": {"$exists": True}, **scope},
            {"thread_id": True},
        )
        aliases = self.aliases.find(scope, {"_id": True})
        return {row["thread_id"] for row in identities} | {row["_id"] for row in aliases}

    def mark_dirty(self, post_id, session):
        self.rebuilds.update_one(
            {"_id": post_id}, {"$set": {"revision": ObjectId()}}, upsert=True, session=session,
        )

    def rebuild_batch(self):
        return list(self.rebuilds.find({}))

    def acknowledge_rebuild(self, batch):
        for entry in batch:
            self.rebuilds.delete_one(entry)

    def begin_operation(self, kind, thread_id=None, **fields):
        return self.operations.insert_one({"kind": kind, "thread_id": thread_id, **fields}).inserted_id

    def update_operation(self, operation, **fields):
        self.operations.update_one({"_id": operation}, {"$set": fields})

    def finish_operation(self, operation, session=None):
        if operation is not None:
            self.operations.delete_one({"_id": operation}, session=session)

    def operation(self, operation):
        journal = self.operations.with_options(read_concern=ReadConcern("majority"), read_preference=ReadPreference.PRIMARY)
        return journal.find_one({"_id": operation})

    def claim_rollback(self, operation):
        result = self.operations.update_one(
            {"_id": operation, "stage": {"$ne": "committed"}},
            {"$set": {"stage": "rolling_back"}},
        )
        return bool(result.matched_count)

    def finish_write(self, operation, session):
        if operation is not None and not self.operations.delete_one(
            {"_id": operation, "stage": {"$ne": "rolling_back"}}, session=session,
        ).deleted_count:
            raise ArchiveError("This archive write is already being rolled back or has finished.")

    def commit_move(self, operation, session):
        result = self.operations.update_one(
            {"_id": operation, "stage": "copying"}, {"$set": {"stage": "committed"}}, session=session,
        )
        if not result.matched_count:
            raise ArchiveError("This move is already being rolled back or has finished.")

    def pending_operations(self):
        return list(self.operations.find({}))

    def pending_write(self, thread_id):
        thread_id = str(thread_id)
        return self.operations.find_one({"$or": [
            {"thread_id": thread_id}, {"replacement_id": thread_id, "stage": {"$ne": "committed"}},
        ]})

    def pending_move(self, thread_id):
        thread_id = str(thread_id)
        return self.operations.find_one({
            "kind": "move", "$or": [
                {"thread_id": thread_id}, {"replacement_id": thread_id, "stage": {"$ne": "committed"}},
            ],
        })

    def _recompute(self, post_id, session):
        document = self.design(post_id, session)
        if not document:
            return False
        # Old documents lack per-thread tags. A full resync fills those fields
        # from Discord before recalculating the aggregate.
        if "source_tags" not in document:
            return False
        aggregate = combined_metadata(document, self.crossposts(post_id, session))
        if all(document.get(key) == value for key, value in aggregate.items()):
            return False
        self.designs.update_one({"post_id": post_id}, {"$set": aggregate}, session=session)
        self.mark_dirty(post_id, session)
        return True

    def _retire(self, post_id, session, *, former_thread_id=None):
        metadata = {"status": "deleted"}
        removed = {"thread_id": "", "channel_id": ""}
        if former_thread_id:
            metadata["former_thread_id"] = former_thread_id
        else:
            removed["former_thread_id"] = ""
        self.identities.update_one(
            {"_id": post_id}, {"$set": metadata, "$unset": removed},
            session=session,
        )
        deleted = self.designs.delete_one({"post_id": post_id}, session=session).deleted_count
        if deleted:
            self.mark_dirty(post_id, session)
        return bool(deleted)

    def save_design(self, post_id, document, *, operation=None, move_from=None, replace_id=None):
        def save(session):
            current = self.identity_for_thread(document["thread_id"], session)
            if current and current["_id"] != post_id:
                if current["_id"] != replace_id:
                    raise ArchiveError(f"This thread already belongs to post #{current['_id']}.")
                self.aliases.update_many({"post_id": replace_id}, {"$set": {"post_id": post_id}}, session=session)
                self._retire(replace_id, session)

            for thread_id in {document["thread_id"], move_from} - {None}:
                old_alias = self.alias(thread_id, session)
                if old_alias:
                    self.aliases.delete_one({"_id": thread_id}, session=session)
                    if old_alias["post_id"] != post_id and not self._recompute(old_alias["post_id"], session):
                        self.mark_dirty(old_alias["post_id"], session)

            old = self.design(post_id, session)
            new = {
                **document, "post_id": post_id,
                **combined_metadata(document, self.crossposts(post_id, session)),
            }
            private_fields = {"_id", "parsed_at", "source_tags", "source_channel_id", "guild_id"}
            old_visible = {key: value for key, value in (old or {}).items() if key not in private_fields}
            new_visible = {key: value for key, value in new.items() if key not in private_fields}
            changed = old_visible != new_visible
            if old and not changed and "parsed_at" in old:
                new["parsed_at"] = old["parsed_at"]
            self.designs.replace_one({"post_id": post_id}, new, upsert=True, session=session)
            self.identities.update_one(
                {"_id": post_id},
                {"$set": {
                    "status": "active", "thread_id": document["thread_id"],
                    "guild_id": document["guild_id"], "channel_id": document["source_channel_id"],
                }, "$unset": {"former_thread_id": ""}},
                upsert=True, session=session,
            )
            if changed:
                self.mark_dirty(post_id, session)
            if move_from:
                self.commit_move(operation, session)
            else:
                self.finish_write(operation, session)
            return "created" if old is None else "updated" if changed else "unchanged"

        try:
            return self.transaction(save)
        except DuplicateKeyError as error:
            raise ArchiveError("This thread or post ID was indexed by another operation. Please retry.") from error

    def save_crosspost(self, alias, *, operation=None, move_from=None):
        def save(session):
            new_alias = alias.copy()
            post_id = new_alias["post_id"]
            if not self.design(post_id, session):
                raise ArchiveError(f"Original post #{post_id} is missing from the archive index.")
            current = self.identity_for_thread(move_from or new_alias["_id"], session)
            if current:
                if current["_id"] == post_id or self.crossposts(current["_id"], session):
                    raise ArchiveError("This original still has crossposts pointing to it.")
                self._retire(current["_id"], session)
            old = self.alias(move_from or new_alias["_id"], session)
            if move_from:
                self.aliases.delete_one({"_id": move_from}, session=session)
            if current or (old and old.get("own_post_id")):
                new_alias["own_post_id"] = current["_id"] if current else old["own_post_id"]
            self.aliases.replace_one({"_id": new_alias["_id"]}, new_alias, upsert=True, session=session)
            if old and old["post_id"] != post_id:
                self._recompute(old["post_id"], session)
            visible = self._recompute(post_id, session)
            if old != new_alias and not visible:
                self.mark_dirty(post_id, session)
            if move_from:
                self.commit_move(operation, session)
            else:
                self.finish_write(operation, session)
            return "unchanged" if old == new_alias else ("updated" if old else "created")

        return self.transaction(save)

    def update_metadata(self, thread_id, *, title=None, slug=None, tags=None, operation=None):
        def save(session):
            alias = self.alias(thread_id, session)
            if alias:
                document = self.design(alias["post_id"], session)
                if document is not None and "source_tags" not in document:
                    return False
                changes = {}
                if tags is not None and tags != alias.get("tags"):
                    changes["tags"] = tags
                if title is not None and title != alias.get("title"):
                    changes["title"] = title
                if changes:
                    self.aliases.update_one({"_id": thread_id}, {"$set": changes}, session=session)
                    if not self._recompute(alias["post_id"], session):
                        self.mark_dirty(alias["post_id"], session)
                self.finish_write(operation, session)
                return True
            identity = self.identity_for_thread(thread_id, session)
            if not identity or identity["status"] != "active":
                return False
            post_id = identity["_id"]
            document = self.design(post_id, session)
            if not document:
                return False
            changed = {}
            if title is not None:
                changed.update(title=title, slug=slug)
            if tags is not None:
                changed["source_tags"] = tags
                if "source_channel_id" not in document:
                    return False
                changed.update(combined_metadata({**document, **changed}, self.crossposts(post_id, session)))
            changed = {key: value for key, value in changed.items() if document.get(key) != value}
            if changed:
                self.designs.update_one({"post_id": post_id}, {"$set": changed}, session=session)
                if changed.keys() - {"source_tags", "source_channel_id"}:
                    self.mark_dirty(post_id, session)
            self.finish_write(operation, session)
            return True

        return self.transaction(save)

    def remove_thread(self, thread_id, *, park=None, operation=None):
        def remove(session):
            identity = self.identity_for_thread(thread_id, session)
            alias = self.alias(thread_id, session)
            removed = False
            if identity:
                removed = self._retire(identity["_id"], session, former_thread_id=None if park else thread_id)
                if park:
                    self.identities.update_one(
                        {"_id": identity["_id"]}, {"$set": {**park, "status": "niche"}}, session=session,
                    )
            if alias:
                self.aliases.delete_one({"_id": thread_id}, session=session)
                if not self._recompute(alias["post_id"], session):
                    self.mark_dirty(alias["post_id"], session)
                removed = True
            if park and operation is not None:
                self.commit_move(operation, session)
            else:
                self.finish_operation(operation, session)
            return removed

        return self.transaction(remove)
