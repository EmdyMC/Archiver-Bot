"""Durable coordination for site-managed Discord posts."""

from datetime import datetime, timedelta, timezone
from itertools import batched

from bson import ObjectId
from pymongo import ReturnDocument, UpdateOne


POLL_SECONDS = 30
JOB_SECONDS = 90
LEASE_SECONDS = 150


class SyncClaimLost(RuntimeError):
    pass


class DiscordSyncQueue:
    def __init__(self, collection):
        self.collection = collection

    def watch(self):
        return self.collection.watch([
            {"$match": {"operationType": {"$in": ["insert", "update", "invalidate"]}}},
        ], max_await_time_ms=1000)

    def contains(self, post_id, session=None):
        return self.collection.find_one({"_id": post_id}, {"_id": 1}, session=session) is not None

    def request_render(self, post_ids):
        update = {
            "$set": {"pending": True, "force_render_id": ObjectId()},
            "$unset": {"retry_at": "", "error": "", "status": ""},
        }
        queued = 0
        for batch in batched(post_ids, 500):
            result = self.collection.bulk_write(
                [UpdateOne({"_id": post_id}, update, upsert=True) for post_id in batch], ordered=False,
            )
            queued += result.matched_count + result.upserted_count
        return queued

    def claim(self):
        now = datetime.now(timezone.utc)
        expired = {"lease.until": {"$lte": now}}
        return self.collection.find_one_and_update(
            {"$and": [
                {"$or": [{"pending": True, "lease": {"$exists": False}}, expired]},
                {"$or": [{"retry_at": {"$exists": False}}, {"retry_at": {"$lte": now}}]},
            ]},
            {"$set": {"pending": False, "lease": {"token": ObjectId(), "until": now + timedelta(seconds=LEASE_SECONDS)}},
             "$unset": {"retry_at": "", "error": "", "status": ""}},
            sort=[("_id", 1)], return_document=ReturnDocument.AFTER,
        )

    @staticmethod
    def claimed(job):
        return {"_id": job["_id"], "lease.token": job["lease"]["token"],
                "lease.until": {"$gt": datetime.now(timezone.utc)}}

    def touch(self, job, *, current=False, session=None):
        criteria = self.claimed(job)
        if current:
            criteria["pending"] = False
        if not self.collection.update_one(criteria, {"$inc": {"lease.writes": 1}}, session=session).matched_count:
            raise SyncClaimLost()

    def release(self, job, status, *, error=None, retry_after=None):
        claim = self.claimed(job)
        consumed = {**claim, "pending": False}
        if status == "synced":
            if self.collection.delete_one(consumed).deleted_count:
                return True
        elif status != "superseded":
            fields = {"status": status, "error": str(error)[:500], "pending": retry_after is not None}
            unset = {"lease": ""}
            if retry_after is not None:
                fields["retry_at"] = datetime.now(timezone.utc) + timedelta(seconds=retry_after)
            elif "force_render_id" in job:
                unset["force_render_id"] = ""
            if self.collection.update_one(consumed, {"$set": fields, "$unset": unset}).matched_count:
                return True
        # The site queued another edit during delivery. Leave its pending flag set.
        self.collection.update_one(claim, {"$unset": {"lease": ""}})
        return False
