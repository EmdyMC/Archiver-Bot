"""MongoDB persistence for archive identities, designs, and pending work."""

from bson import ObjectId
from pymongo import MongoClient, ReturnDocument, timeout
from pymongo.errors import ConnectionFailure, DuplicateKeyError, PyMongoError
from pymongo.read_concern import ReadConcern
from pymongo.read_preferences import ReadPreference
from pymongo.write_concern import WriteConcern

from archive_ids import MAX_ARCHIVE_ID, encode_post_id
from constants import COLLECTION_NAME, DATABASE_NAME


ARCHIVE_SCHEMA_VERSION = 1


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


def _searchable_title(document):
    if document and document.get("is_deleted") is not True:
        title = document.get("title")
        if isinstance(title, str) and title:
            return title
    return None


class ArchiveStore:
    def __init__(self, uri, *, on_post_titles_changed=None):
        self.client = MongoClient(uri, serverSelectionTimeoutMS=5000, timeoutMS=15000)
        db = self.client.get_database(DATABASE_NAME, write_concern=WriteConcern("majority"))
        self.designs = db[COLLECTION_NAME]
        self.identities = db.archive_identities
        self.aliases = db.archive_crossposts
        self.state = db.archive_state
        self.operations = db.archive_operations
        self.rebuilds = db.archive_rebuilds
        self.on_post_titles_changed = on_post_titles_changed

    def close(self):
        self.client.close()

    def transaction(self, callback):
        with self.client.start_session() as session:
            return session.with_transaction(callback, write_concern=WriteConcern("majority"))

    def _write_designs(self, callback):
        titles_changed = False
        try:
            result, titles_changed = self.transaction(callback)
            return result
        except PyMongoError as error:
            # A lost commit response can leave the search titles changed.
            titles_changed = (
                isinstance(error, ConnectionFailure) or error.timeout
                or error.has_error_label("UnknownTransactionCommitResult")
            )
            raise
        finally:
            if titles_changed and self.on_post_titles_changed is not None:
                self.on_post_titles_changed()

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

    def website_designs(self, post_id=None):
        with timeout(1.5):
            return self._find_website_designs(
                {"post_id": post_id if post_id is not None else {"$gt": 0}},
                {"_id": 0, "post_id": 1, "title": 1},
            )

    def _find_website_designs(self, match, projection):
        criteria = {
            **match,
            "is_deleted": {"$ne": True},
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
        direct = {
            row["thread_id"]: post_id for row in designs
            if isinstance(post_id := row.get("post_id"), int)
            and not isinstance(post_id, bool) and 1 <= post_id <= MAX_ARCHIVE_ID
        }
        published = set(direct.values())
        return {
            discord_id: post_id for thread_id, discord_id in discord_ids.items()
            if (post_id := aliases.get(thread_id, direct.get(thread_id))) in published
        }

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

    def pending_replacement(self, thread_id):
        thread_id = str(thread_id)
        return self.operations.find_one({
            "kind": {"$in": ["move", "restore"]}, "$or": [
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
            removed.update(former_thread_id="", source_messages="")
        self.identities.update_one(
            {"_id": post_id}, {"$set": metadata, "$unset": removed},
            session=session,
        )
        projection = {"title": 1, "is_deleted": 1}
        if former_thread_id:
            deleted = self.designs.find_one_and_update(
                {"post_id": post_id, "is_deleted": {"$ne": True}},
                {"$set": {"is_deleted": True}, "$currentDate": {"deleted_at": True}},
                projection=projection, return_document=ReturnDocument.BEFORE, session=session,
            )
        else:
            deleted = self.designs.find_one_and_delete({"post_id": post_id}, projection=projection, session=session)
        if deleted is not None:
            self.mark_dirty(post_id, session)
        return deleted is not None, _searchable_title(deleted) is not None

    def save_design(self, post_id, document, *, source_messages=None, operation=None, move_from=None, replace_id=None,
                    restore_from=None):
        def save(session):
            retired_title = False
            if restore_from is not None and not self.identities.find_one(
                {"_id": post_id, "status": "deleted", "former_thread_id": restore_from}, session=session,
            ):
                raise ArchiveError(f"Post #{encode_post_id(post_id)} has already been restored or relinked.")
            current = self.identity_for_thread(document["thread_id"], session)
            if current and current["_id"] != post_id:
                if current["_id"] != replace_id:
                    raise ArchiveError(f"This thread already belongs to post #{encode_post_id(current['_id'])}.")
                self.aliases.update_many({"post_id": replace_id}, {"$set": {"post_id": post_id}}, session=session)
                _, retired_title = self._retire(replace_id, session)

            for thread_id in {document["thread_id"], move_from} - {None}:
                old_alias = self.alias(thread_id, session)
                if old_alias:
                    self.aliases.delete_one({"_id": thread_id}, session=session)
                    if old_alias["post_id"] != post_id and not self._recompute(old_alias["post_id"], session):
                        self.mark_dirty(old_alias["post_id"], session)

            old = self.design(post_id, session)
            new = {
                **document, "post_id": post_id, "is_deleted": False,
                **combined_metadata(document, self.crossposts(post_id, session)),
            }
            private_fields = {"_id", "parsed_at", "source_tags", "source_channel_id", "guild_id"}
            old_visible = {key: value for key, value in (old or {}).items() if key not in private_fields}
            new_visible = {key: value for key, value in new.items() if key not in private_fields}
            changed = old_visible != new_visible
            if old and not changed and "parsed_at" in old:
                new["parsed_at"] = old["parsed_at"]
            self.designs.replace_one({"post_id": post_id}, new, upsert=True, session=session)
            identity = {
                "status": "active", "thread_id": document["thread_id"],
                "guild_id": document["guild_id"], "channel_id": document["source_channel_id"],
            }
            if source_messages is not None:
                identity["source_messages"] = source_messages
            self.identities.update_one(
                {"_id": post_id}, {"$set": identity, "$unset": {"former_thread_id": ""}},
                upsert=True, session=session,
            )
            if changed:
                self.mark_dirty(post_id, session)
            if move_from:
                self.commit_move(operation, session)
            else:
                self.finish_write(operation, session)
            status = "created" if old is None else "updated" if changed else "unchanged"
            return status, retired_title or _searchable_title(old) != _searchable_title(new)

        try:
            return self._write_designs(save)
        except DuplicateKeyError as error:
            raise ArchiveError("This thread or post ID was indexed by another operation. Please retry.") from error

    def save_crosspost(self, alias, *, operation=None, move_from=None):
        def save(session):
            retired_title = False
            new_alias = alias.copy()
            post_id = new_alias["post_id"]
            original = self.design(post_id, session)
            if not original or original.get("is_deleted"):
                raise ArchiveError(f"Original post #{encode_post_id(post_id)} is missing from the archive index.")
            current = self.identity_for_thread(move_from or new_alias["_id"], session)
            if current:
                if current["_id"] == post_id or self.crossposts(current["_id"], session):
                    raise ArchiveError("This original still has crossposts pointing to it.")
                _, retired_title = self._retire(current["_id"], session)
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
            status = "unchanged" if old == new_alias else ("updated" if old else "created")
            return status, retired_title

        return self._write_designs(save)

    def save_source_messages(self, post_id, thread_id, messages):
        self.identities.update_one(
            {"_id": post_id, "thread_id": thread_id, "source_messages": {"$exists": False}},
            {"$set": {"source_messages": messages}},
        )

    def update_metadata(self, thread_id, *, title=None, slug=None, tags=None, operation=None):
        def save(session):
            alias = self.alias(thread_id, session)
            if alias:
                document = self.design(alias["post_id"], session)
                if document is not None and "source_tags" not in document:
                    return False, False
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
                return True, False
            identity = self.identity_for_thread(thread_id, session)
            if not identity or identity["status"] != "active":
                return False, False
            post_id = identity["_id"]
            document = self.design(post_id, session)
            if not document:
                return False, False
            changed = {}
            if title is not None:
                changed.update(title=title, slug=slug)
            if tags is not None:
                changed["source_tags"] = tags
                if "source_channel_id" not in document:
                    return False, False
                changed.update(combined_metadata({**document, **changed}, self.crossposts(post_id, session)))
            changed = {key: value for key, value in changed.items() if document.get(key) != value}
            if changed:
                self.designs.update_one({"post_id": post_id}, {"$set": changed}, session=session)
                if changed.keys() - {"source_tags", "source_channel_id"}:
                    self.mark_dirty(post_id, session)
            self.finish_write(operation, session)
            title_changed = "title" in changed and _searchable_title(document) != _searchable_title({**document, **changed})
            return True, title_changed

        return self._write_designs(save)

    def remove_thread(self, thread_id, *, park=None, operation=None):
        def remove(session):
            identity = self.identity_for_thread(thread_id, session)
            alias = self.alias(thread_id, session)
            removed = False
            retired_title = False
            if identity:
                removed, retired_title = self._retire(identity["_id"], session, former_thread_id=None if park else thread_id)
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
            return removed, retired_title

        return self._write_designs(remove)
