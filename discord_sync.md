# Site-to-Discord archive sync

## Site queue contract

Save the design and enqueue its numeric `post_id` in the same MongoDB transaction with majority write concern. Use the existing shared `archive_state` counter to allocate new post IDs. The queue lives in `designs.discord_sync`, with one row per post.

```js
// Run with the same session used to save or delete the design.
await db.collection("discord_sync").updateOne(
  { _id: postId },
  { $set: { pending: true }, $unset: { retry_at: "", status: "", error: "" } },
  { upsert: true, session }
)
```

`postId` is the BSON integer stored as `designs.designs.post_id`. The site writes `pending: true` and removes any diagnostics or backoff from the previous attempt. The bot owns the lease and the diagnostics. The site can finish after the transaction commits.

| Site operation | Design write | Discord behavior |
| --- | --- | --- |
| Create | Save `post_id`, `title`, `post_data`, and `channel_ids`. | Publish the full rendered post to every listed archive forum. |
| Update | Save the revised design under the same `post_id`. | Update each existing thread in place. |
| Move | Change `channel_ids` under the same `post_id`. | Render in added forums first, then delete threads from removed forums, along with their discussion. Direct Discord attachment links from any of those threads hold the move for review. |
| Delete | Delete the design row or set `is_deleted: true`. | Delete all of its mapped Discord threads and clear the active mappings. |
| Unpublish or restore as draft | Set `is_unpublished: true`. | Hide the design from bot lookups, delete its mapped threads, and clear the active mappings. Direct Discord attachment links from any of those threads hold the deletion for review. |

Use a non-empty array of archive forum ID strings in `channel_ids`. The first forum is primary. Keep the same post ID through moves and updates. Save the full tag selection in `tags` as `{id, name}` objects with string IDs. Preserve each selected ID when tags share a name. Save `[]` to clear all tags when the forums allow it. The bot assigns the first five tags that belong to each forum, in saved order, and requires at least one matching tag for each forum that requires tags. To give a crosspost its own title, set `crosspost_titles` to an object that maps its forum ID to a title of up to 100 characters. Crossposts missing from the object use the design title. Without the field, the bot keeps the titles stored in `archive_crossposts`. For new designs, omit `thread_id`. The bot maintains the primary thread ID in MongoDB and maps the other copies for Discord link lookups.

Discord archive posts link to files. Use permanent file URLs such as `cdn.tmcc.dev` for links that need to survive a move or unpublish. Direct links to attachments hosted in Discord threads outside the removal are allowed.

The bot claims the queue row by clearing `pending` and setting a temporary lease. If another edit arrives during the run, the site's upsert sets `pending` again while retaining the lease. The current worker releases its claim without clearing the new pending work. The next pass reads the latest design, so multiple edits can collapse into one Discord update. A successful run deletes the queue row only when `pending` is still false.

### Rate visibility

Each row in `post_data.rates.drops` or `post_data.rates.consumption` can carry a boolean `hide_in_discord`. The Discord formatter skips the row when the value is `true`. Treat an omitted field as `false`. Preserve the field when saving a rate or sending it to the draft preview. In the site editor, the **Hide in Discord** checkbox defaults to unchecked. Render all rate rows on the website. Rate notes and figures render normally in Discord.

## HTTP API

Set `HTTP_PORT=8080` and set `HTTP_TOKEN` to a shared secret before starting the bot to enable the API on `127.0.0.1`. Configure the site backend to send `Authorization: Bearer <token>` with every request. Leave `HTTP_PORT` unset to disable the API. The bot exits at startup if the port is set and the token is missing.

### Discord preview

The site backend can call either endpoint from the same host.

- `GET /render?post_id=36` previews a saved design using the decimal `post_id` from the sync queue. Deleted and unpublished designs can be previewed as long as their `post_data` is still saved.
- `POST /render` previews an unsaved draft. Send a JSON design object containing nonempty `post_data` and an optional positive integer `post_id`.

Both endpoints return `plan_post` JSON. Use `messages` for the ordered Discord Components V2 payloads. Preview requests queue no work and make no Discord calls. The API returns `401` for a missing or invalid token, `400` for invalid input, and `500` if rendering fails. The saved preview also returns `404` when the design or its `post_data` is missing or empty and `503` if the database lookup is unavailable.

## Operations and recovery

Archivers and moderators can use `/sync_post` to queue a fresh Discord render by base-36 post ID or title. Use `/sync_archive` to queue every published design for Components V2 conversion or recovery after a major desync. Both commands force a render even when the saved render hash matches. They return once the queue is written, and the worker processes posts individually using the site as the source of truth. Verify the destination forums before a full conversion because a sync also applies any pending forum changes.

The worker scans on startup, wakes on queue inserts or newly set pending work, and polls every 30 seconds for missed notifications and due retries. Thread IDs, render message IDs, and in-flight Discord POSTs are recorded by forum in `archive_identities.discord_sync`. Keep those identity records after queue cleanup.

`#bot-logs` gets one summary per completed create, update, move, or delete, plus alerts for `failed` and `needs_review` jobs. The embed links to the current threads and shows before-and-after changes using the same ANSI diff format as manual post edits. Manual syncs also report content refreshes when the render matches and unchanged posts when no edits are needed. Routine retries go to the bot process logs. The bot records the last completed sync in `archive_identities.discord_sync_applied` so a retry can identify which operation finished.

If a create response is lost, the worker searches that forum for the bot-authored starter with the recorded marker. It adopts a match. An unresolved result leaves the job in `needs_review` with an error in the queue and bot logs. Verify the recorded forum and marker before repairing the journal. If the thread exists and becomes accessible, enqueuing again lets the bot adopt it. Clear the attempt only after confirming that no thread was created and no original request is still in flight. The same recovery rule applies to an unresolved reply.

The bot records a deletion in `delete_pending` before calling Discord. A later sync finishes any unconfirmed deletion or clears the mapping if the thread is already gone. If a newer edit requests the same forum, the bot creates a replacement thread after clearing the old mapping. When Discord explicitly rejects a deletion, the bot clears `delete_pending` so a later publish can reuse the existing thread.

Before deploying this version, let the old bot finish its pending `archive_operations` and check the existing primary and crosspost mappings. This version holds a sync for review if the thread still has a legacy operation. The bot reuses existing threads when their forums are still listed. It can convert a starter it authored with no attachments. Migrate starter assets first where necessary. On the next sync of a legacy primary post, the bot uses the saved `source_messages` to identify its old text replies and remove any that the new render no longer needs. For replies that cannot be matched to saved text, known bot-authored, attachment-free render replies can still be registered in that forum copy's `message_ids` in display order during a controlled migration. Exclude the starter and discussion.

The former Publish post action also offered an archive announcement and tagged the originating submission and pinned a link there. Those submission follow-ups were part of the removed Discord publish flow.

## MongoDB and bot setup

Set these optional values in the bot's environment or `.env` file before starting it. Unset or blank values use the built-in TMCC settings.

| Variable | Value |
| --- | --- |
| `ARCHIVE_GUILD_ID` | Discord server ID. Defaults to `1161803566265143306`. |
| `ARCHIVE_CATEGORIES` | Comma-separated Discord category IDs. A value replaces the full list of built-in archive categories. |
| `WEBSITE_URL` | Base URL for design links in `/find` and Discord previews. Defaults to `https://tmcc.dev`. |

1. Use a replica set or sharded cluster with archive schema version `1` and backfilled identities. Create the queue collection and indexes. The built-in `_id` index enforces one queue row per post.

   ```js
   use designs
   db.createCollection("discord_sync")
   db.discord_sync.createIndex({ pending: 1, _id: 1 })
   db.discord_sync.createIndex({ "lease.until": 1 })
   ```

2. On existing installations, replace the unconditional unique `designs.designs.thread_id` index with a partial unique index on strings. Inspect `db.designs.getIndexes()` to confirm the old index name. Build the replacement before dropping the unconditional index if the server permits both definitions. Otherwise pause writes during the swap. This lets multiple designs await their first Discord thread.

   ```js
   db.designs.createIndex(
     { thread_id: 1 },
     { name: "thread_id_unique_string", unique: true,
       partialFilterExpression: { thread_id: { $type: "string" } } }
   )
   ```

3. Grant the bot `find`, `changeStream`, `update`, `insert`, and `remove` on the queue. The sync commands use `insert` to create missing queue rows. The bot also needs its existing archive access to read designs, write thread mappings, and maintain aliases in `archive_crossposts`. Grant the site `update` and `insert` on the queue for its design transaction. Keep `MONGO_URI` and `DISCORD_BOT_TOKEN` set in the bot.
4. Give the bot permission to view the archive forums, read history, create forum posts, send thread messages, and manage threads.
