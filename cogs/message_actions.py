import asyncio
import json
import logging
import random
from collections.abc import Iterator

import aiofiles
import discord
from discord import app_commands
from discord.ext import commands
from pymongo.errors import PyMongoError

from archive_ids import post_website_url
from archive_store import ArchiveError
from constants import (
    ARCHIVE_CATEGORIES, BLACKLIST, BOT_DM_THREAD, DISCORD_CHAR_LIMIT, HELP_CHANNEL,
    HELP_FORUM, HELP_FORUM_PROMPT, HOW_TO_PIN, LOG_CHANNEL, NO_CHAT, NO_CHAT_IMAGE,
    RANDOM_REPLIES, SNAPSHOT_CHANNEL, STAFF_ROLES, SUBMISSIONS_CHANNEL,
    SUBMISSION_PROMPT, TIMEOUT_MESSAGE,
)
from links import DISCORD_URL_RE, discord_target

logger = logging.getLogger(__name__)


def discord_post_links(content: str, guild_id: int) -> Iterator[tuple[int, int, int]]:
    for match in DISCORD_URL_RE.finditer(content):
        start = match.start()
        if start and not (content[start - 1].isspace() or content[start - 1] in "<([{\"'"):
            continue
        url = match[0].rstrip(".,;:!?")
        target = discord_target(url)
        if target is None or target.server_id != guild_id or target.channel_id is None:
            continue
        end = start + len(url)
        if start and content[start - 1] == "<" and content[end:end + 1] == ">":
            start -= 1
            end += 1
        yield start, end, target.channel_id


# Reply modal
class ReplyBox(discord.ui.Modal, title="Reply to DM"):
    def __init__(self, DM: discord.Message):
        super().__init__()
        self.message = discord.ui.TextInput(
            label="Message content:",
            style=discord.TextStyle.long,
            required=True
        )
        self.add_item(self.message)
        self.DM = DM
    async def on_submit(self, interaction: discord.Interaction):
        await self.DM.channel.send(self.message.value)
        await interaction.response.send_message(embed=discord.Embed(title="DM Sent", description=f"**{interaction.user.mention} sent the following message to {self.DM.author.name} {self.DM.author.mention} in DMs:**\n{self.message.value}"))

class ReplyButton(discord.ui.View):
    def __init__(self, DM: discord.Message):
        super().__init__(timeout=None)
        self.DM = DM
        self.reply_button = discord.ui.Button(label="Reply", style=discord.ButtonStyle.blurple, custom_id="reply")
        self.reply_button.callback = self.reply
        self.add_item(self.reply_button)
        self.delete_button = discord.ui.Button(label="Delete", style=discord.ButtonStyle.red, custom_id="delete")
        self.delete_button.callback = self.delete
        self.add_item(self.delete_button)
        self.block_button = discord.ui.Button(label="Block", style=discord.ButtonStyle.red, custom_id="block")
        self.block_button.callback = self.block
        self.add_item(self.block_button)
    async def reply(self, interaction:discord.Interaction):
        await interaction.response.send_modal(ReplyBox(DM=self.DM))
    async def delete(self, interaction:discord.Interaction):
        await interaction.message.delete()
    async def block(self, interaction:discord.Interaction):
        async with aiofiles.open(BLACKLIST, mode='r+') as f:
            content = await f.read()
            users = json.loads(content) if content else []
            if self.DM.author.id not in users:
                users.append(self.DM.author.id)
                # Rewrite the file
                await f.seek(0)
                await f.truncate()
                await f.write(json.dumps(users, indent=4))
                await interaction.response.send_message(embed=discord.Embed(title="User Blocked", description=f"{self.DM.author.name} {self.DM.author.mention} added to blacklist"))
            else:
                await interaction.response.send_message(embed=discord.Embed(title="User Already Blocked", description=f"{self.DM.author.name} {self.DM.author.mention} already in blacklist"))

class MessageActions(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        
    # DM forwarding
    async def forwardDM(self, message: discord.Message):
        async with aiofiles.open(BLACKLIST, mode='r') as f:
                content = await f.read()
                users = json.loads(content) if content else []
                # Blacklist check
                if message.author.id not in users:
                    try:
                        helper_thread = await self.bot.fetch_channel(BOT_DM_THREAD)
                        reply_view = ReplyButton(DM=message)
                        forward = discord.Embed(title="DM received", description=f"From user: {message.author.name} {message.author.mention}\nContent: {message.content}", color=discord.Color.dark_gold())
                        forward.set_thumbnail(url=message.author.display_avatar.url)
                        attachments = []
                        for attachment in message.attachments:
                            attachments.append(await attachment.to_file())
                        if message.attachments:
                            forward.description = f"From user: {message.author.name} {message.author.mention}\nContent: {message.content}\nAttachment:"
                        await helper_thread.send(embed=forward, files=attachments, view=reply_view)
                    except Exception as e:
                        utility_cog = self.bot.get_cog("Utility")
                        await utility_cog.log(title="Error forwarding DM", message=f"{e}")

    # Pin snapshot messages
    async def pin_snapshot_messages(self, message: discord.Message):
        utility_cog = self.bot.get_cog("Utility")
        try:
            pinned_messages = await message.channel.pins(limit=5)
            if pinned_messages:
                await pinned_messages[-1].unpin()
                await utility_cog.log(title="Old pinned message removed", message=f"In: {message.channel.name}")
            await message.pin()
            await utility_cog.log(title="Snapshot update message pinned", message=f"In: {message.channel.name}")
        except Exception as e:
            await utility_cog.log(title="An error occurred", message=f"{e}")

    # No chat notifier
    async def handle_no_chat_users(self, message: discord.Message):
        attachments = []
        utility_cog = self.bot.get_cog("Utility")
        try:
            for attachment in message.attachments:
                attachments.append(await attachment.to_file())
            message_content = message.content
            jump_url = message.channel.jump_url
            author = message.author
            await message.delete()
            await utility_cog.timeout_user(seconds=20, user=author)
            warn_embed=discord.Embed(
                title="Message blocked", 
                description=f"{TIMEOUT_MESSAGE}"
            )
            warn_embed.set_image(url=NO_CHAT_IMAGE)
            try:
                await message.author.send(content=f"{author.mention}", embed=warn_embed)
                await message.channel.send(content=f"{author.mention}", embed=warn_embed, delete_after=20)
                dm_status = "Notified via DM and in channel"
            except discord.Forbidden:
                await message.channel.send(content=f"{author.mention}", embed=warn_embed, delete_after=20)
                dm_status = "DMs closed, notified in-channel"
            log_embed = discord.Embed(title="No chat user caught", 
            description=f"User {author.mention} tried to send a message in {jump_url} but has the no chat role. {dm_status}.\nContent: {message_content}", colour=discord.Color.red())
            logs = self.bot.get_channel(LOG_CHANNEL)
            await logs.send(embed=log_embed, files=attachments)
        except Exception as e:
            await utility_cog.log(title="Error in no-chat filter", message=f"{e}", colour=discord.Color.red())

    # First submission post message handling
    async def submission_post_prompt(self, message: discord.Message):
        utility_cog = self.bot.get_cog("Utility")
        try:
            await message.pin()
            embed = discord.Embed(
                title="Thank you for your submission!",
                description=SUBMISSION_PROMPT
            )
            embed.set_image(url=HOW_TO_PIN)
            await message.channel.send(embed=embed)
            await utility_cog.log(title=f"Message pinned", message=f"In: {message.channel.jump_url}")
        except Exception as e:
            await utility_cog.log(title=f"An error occurred", message=f"{e}")

    # Help forum prompt handling
    async def help_forum_prompt(self, message: discord.Message):
        utility_cog = self.bot.get_cog("Utility")
        try:
            await message.pin()
            embed = discord.Embed(
                title="Thank you for submitting your question!",
                description=HELP_FORUM_PROMPT
            )
            await message.channel.send(embed=embed)
            await utility_cog.log(title=f"Message pinned", message=f"In: {message.channel.jump_url}")
        except Exception as e:
            await utility_cog.log(title=f"An error occurred", message=f"{e}")

    async def archive_share_thread(self, guild_id: int, thread_id: int, log_context: str) -> discord.Thread | None:
        # Archived threads may need to be fetched from Discord.
        try:
            source = self.bot.get_channel(thread_id) or await self.bot.fetch_channel(thread_id)
            if not isinstance(source, discord.Thread) or source.guild.id != guild_id:
                return None
            parent = source.parent
            if parent is None:
                raise ArchiveError("Source thread's parent channel is unavailable")
        except (discord.HTTPException, discord.InvalidData, ArchiveError) as error:
            utility_cog = self.bot.get_cog("Utility")
            source_link = f"https://discord.com/channels/{guild_id}/{thread_id}"
            await utility_cog.log(title="Error resolving archive share", message=f"{log_context}\n**Source:** {source_link}\n**Error:** {error}", colour=discord.Color.red())
            return None
        if isinstance(parent, discord.ForumChannel) and parent.category_id in ARCHIVE_CATEGORIES:
            return source
        return None

    async def highlight_archive_reply(
        self, replacement: discord.Message, original: discord.Message, links_text: str,
    ) -> None:
        reference = original.reference
        if reference is None or reference.message_id is None or not original.mentions:
            return
        target = reference.resolved or reference.cached_message
        if isinstance(target, discord.DeletedReferencedMessage):
            return
        try:
            if target is None:
                target = await replacement.channel.fetch_message(reference.message_id)
            # Discord includes automatic reply mentions in the original message's mentions.
            if not any(user.id == target.author.id for user in original.mentions):
                return
            mention = target.author.mention
            content = f"{links_text}\n{mention}"
            fields = {"content": content}
            if len(content) > DISCORD_CHAR_LIMIT:
                fields = {"content": mention, "embed": discord.Embed(description=links_text)}
            # Add the mention after sending so Discord applies the highlight on edit.
            await replacement.edit(
                **fields,
                allowed_mentions=discord.AllowedMentions(
                    everyone=False, roles=False, users=[target.author], replied_user=False,
                ),
            )
        except discord.NotFound:
            return
        except discord.HTTPException:
            logger.warning("Could not highlight archive reply %s", replacement.id, exc_info=True)

    async def replace_archive_share(self, message: discord.Message) -> bool:
        guild_id = message.guild.id
        reference = message.reference
        is_forward = reference is not None and reference.type == discord.MessageReferenceType.forward
        has_other_payload = any((message.attachments, message.stickers, message.poll, message.components))
        if is_forward:
            if reference.guild_id not in (None, guild_id):
                return False
            thread_ids = [reference.channel_id]
            delete_original = not (has_other_payload or message.content.strip())
        else:
            if has_other_payload:
                return False
            thread_ids = []
            position = 0
            for start, end, thread_id in discord_post_links(message.content, guild_id):
                if message.content[position:start].strip():
                    return False
                thread_ids.append(thread_id)
                position = end
            if not thread_ids or message.content[position:].strip():
                return False
            delete_original = True

        thread_ids = list(dict.fromkeys(thread_ids))

        post_ids = {}
        parser = self.bot.get_cog("Parser")
        if parser is not None:
            try:
                async with asyncio.timeout(2):
                    await parser.ensure_database()
                    post_ids = await parser.db("website_post_ids_for_threads", thread_ids)
            except (ArchiveError, PyMongoError, TimeoutError):
                logger.warning("Could not look up website links for message %s", message.id, exc_info=True)

        log_context = (
            f"**By:** {message.author.mention}\n"
            f"**In:** {message.channel.jump_url}\n"
            f"**Message:** {message.jump_url}"
        )
        urls = {}
        for thread_id in thread_ids:
            post_id = post_ids.get(thread_id)
            if post_id is None and not is_forward:
                return False
            source = await self.archive_share_thread(guild_id, thread_id, log_context)
            if source is None:
                return False
            url = post_website_url(post_id) if post_id is not None else source.jump_url
            urls[url] = None

        reply = None
        if (
            not is_forward and message.type == discord.MessageType.reply
            and reference is not None and reference.message_id is not None
        ):
            reply = discord.MessageReference(
                message_id=reference.message_id, channel_id=reference.channel_id,
                guild_id=reference.guild_id, fail_if_not_exists=False,
            )
        utility_cog = self.bot.get_cog("Utility")
        links_text = "\n".join(urls)
        content = links_text
        embed = None
        if len(content) > DISCORD_CHAR_LIMIT:
            embed = discord.Embed(description=links_text)
            content = None

        replacement = None
        try:
            replacement = await message.channel.send(
                content, embed=embed, reference=reply,
                allowed_mentions=discord.AllowedMentions.none(), silent=reply is not None,
            )
            if delete_original:
                await message.delete()
            if reply is not None:
                await self.highlight_archive_reply(replacement, message, links_text)
        except discord.HTTPException as error:
            action = "delete the original message" if replacement is not None else "send the archive links"
            if replacement is not None:
                log_context += f"\n**Replacement:** {replacement.jump_url}"
            await utility_cog.log(title="Error handling archive share", message=f"{log_context}\n**Error:** Failed to {action}: {error}", colour=discord.Color.red())
        else:
            title = "Archive share replaced" if delete_original else "Archive links sent"
            await utility_cog.log(title=title, message=f"{log_context}\n**Bot message:** {replacement.jump_url}", colour=discord.Color.green())
        return True

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Ignore own messages
        if message.author == self.bot.user:
            return
        # Forward DMs
        if isinstance(message.channel, discord.DMChannel):
            await self.forwardDM(message)
        # Pin snapshot updates
        if message.flags.is_crossposted and message.channel.id == SNAPSHOT_CHANNEL:
            if message.reference and message.reference.channel_id == 666349583227682819:
                return
            await self.pin_snapshot_messages(message)
        # Handle archive shares in #help and help forum replies.
        no_chat = message.author.get_role(NO_CHAT) and not any(role.id in STAFF_ROLES for role in message.author.roles)
        if not no_chat and (
            (isinstance(message.channel, discord.TextChannel) and message.channel.id == HELP_CHANNEL)
            or (isinstance(message.channel, discord.Thread) and message.channel.parent_id == HELP_FORUM and message.id != message.channel.id)
        ):
            if await self.replace_archive_share(message):
                return
        # Discord includes automatic reply pings in message.mentions.
        if self.bot.user in message.mentions and self.bot.user.id in message.raw_mentions:
            random_message = random.choice(RANDOM_REPLIES)
            await message.reply(content=random_message, mention_author=False)
        # Catch images sent by no chat users
        if no_chat:
            await self.handle_no_chat_users(message)
        # Pin first message in submission posts and send info message
        if isinstance(message.channel, discord.Thread) and message.channel.parent_id == SUBMISSIONS_CHANNEL:
            if message.id == message.channel.id:
                await self.submission_post_prompt(message)
        # Pin first message in help forum and send info message
        if isinstance(message.channel, discord.Thread) and message.channel.parent_id == HELP_FORUM:
            if message.id == message.channel.id:
                await self.help_forum_prompt(message)
        await self.bot.process_commands(message)

async def setup(bot: commands.Bot):
    await bot.add_cog(MessageActions(bot))
