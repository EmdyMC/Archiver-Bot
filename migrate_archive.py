"""One-time database setup and backfill of legacy archive post IDs."""

import json
import os
from pathlib import Path

from dotenv import load_dotenv
from pymongo.errors import OperationFailure

from archive_store import ARCHIVE_SCHEMA_VERSION, ArchiveError, ArchiveStore


def migrate_archive(store):
    schema = store.state.find_one({"_id": "schema"}, {"version": 1})
    if schema is not None:
        version = schema.get("version")
        if version == ARCHIVE_SCHEMA_VERSION:
            return False
        if version != 0:
            raise ArchiveError(f"Unsupported archive schema version {version!r}.")

    # Reserve the original IDs so the Git-tracked manual overrides still match
    # their posts when rebuilding from older data.
    reservations = json.loads(Path(__file__).with_name("archive_legacy_ids.json").read_text(encoding="utf-8"))
    store.identities.create_index("thread_id", unique=True, sparse=True)
    store.aliases.create_index("post_id")
    store.aliases.create_index([("guild_id", 1), ("channel_id", 1)])
    store.operations.create_index([("kind", 1), ("thread_id", 1)])
    store.designs.create_index(
        "thread_id", name="thread_id_unique_string", unique=True,
        partialFilterExpression={"thread_id": {"$type": "string"}},
    )
    # Permit legacy documents without a post ID during backfill.
    store.designs.create_index(
        "post_id", unique=True, partialFilterExpression={"post_id": {"$exists": True}},
    )

    def validate_topology(session):
        store.state.update_one({"_id": "schema"}, {"$setOnInsert": {"version": 0}}, upsert=True, session=session)

    try:
        store.transaction(validate_topology)
    except OperationFailure as error:
        if error.code != 20:
            raise
        raise ArchiveError("Archive sync requires a MongoDB replica set or sharded cluster.") from error

    highest = store.designs.find_one({"post_id": {"$exists": True}}, sort=[("post_id", -1)])
    existing_max = highest["post_id"] if highest else 0
    store.state.update_one(
        {"_id": "post_id"}, {"$max": {"value": max(existing_max, *reservations.values())}}, upsert=True,
    )
    for thread_id, post_id in reservations.items():
        identity = store.identity(post_id)
        if identity and identity.get("thread_id") != thread_id:
            raise ArchiveError(f"Migration conflict for reserved post #{post_id}.")
        store.identities.update_one(
            {"_id": post_id}, {"$setOnInsert": {"thread_id": thread_id, "status": "unindexed"}}, upsert=True,
        )

    legacy = list(store.designs.find({}, {"post_id": 1, "thread_id": 1, "channel_ids": 1, "channel_id": 1}))
    if any(not isinstance(row.get("thread_id"), str) or not row["thread_id"].isdigit() for row in legacy):
        raise ArchiveError("A legacy design has an invalid Discord thread ID. Correct it before migrating.")
    for row in sorted(legacy, key=lambda item: int(item["thread_id"])):
        backfill_design(store, row)
    store.state.update_one({"_id": "schema"}, {"$set": {"version": ARCHIVE_SCHEMA_VERSION}})
    return True


def backfill_design(store, row):
    thread_id = row["thread_id"]
    identity = store.identity_for_thread(thread_id)
    post_id = row.get("post_id") or (identity["_id"] if identity else store.next_id())
    if identity and identity["_id"] != post_id:
        raise ArchiveError(f"Migration conflict for thread {thread_id}.")
    channels = row.get("channel_ids") or [row.get("channel_id")]
    if not channels[0]:
        raise ArchiveError(f"Legacy design {thread_id} has no source forum.")

    def backfill(session):
        store.identities.update_one(
            {"_id": post_id},
            {"$set": {"thread_id": thread_id, "channel_id": str(channels[0]), "status": "active"}},
            upsert=True, session=session,
        )
        store.designs.update_one(
            {"_id": row["_id"], "post_id": {"$exists": False}}, {"$set": {"post_id": post_id}}, session=session,
        )

    store.transaction(backfill)


def main():
    load_dotenv()
    uri = os.getenv("MONGO_URI", "").strip()
    if not uri:
        raise SystemExit("MONGO_URI is unset.")
    store = ArchiveStore(uri)
    try:
        if migrate_archive(store):
            print("Archive database setup complete. The site can queue Discord sync work.")
        else:
            print("The archive database schema is already current.")
    finally:
        store.close()


if __name__ == "__main__":
    main()
