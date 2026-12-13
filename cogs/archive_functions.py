import discord
from discord import app_commands
from discord.ext import commands
import logging
from archive_ids import decode_post_id, encode_post_id
from constants import ARCHIVE_GUILD_ID, HIGHER_ROLES, ARCHIVER_CHAT, MODERATOR_ID, ILLEGAL_COMPONENTS, ARCHIVE_UPDATES, SUBMISSIONS_CHANNEL, ARCHIVED_TAG, ARCHIVE_CATEGORIES, ARCHIVED_DESIGNER, SUBMITTER
from cogs.utility import TagSelectView
from cogs.parser_functions import ArchiveError, archive_error, archive_forum, archive_thread, split_post_messages

logger = logging.getLogger(__name__)

class SendBox(discord.ui.Modal, title="Send Message"):
    def __init__(self, has_embed: bool):
        super().__init__()
        self.message_text = discord.ui.TextInput(
            label="Message content:", 
            style=discord.TextStyle.long,
            required=False
        )
        self.add_item(self.message_text)
        if has_embed:
            self.embed_title = discord.ui.TextInput(
                label="Embed title:",
                style=discord.TextStyle.short,
                required=False
            )
            self.embed_text = discord.ui.TextInput(
                label="Embed description:",
                style=discord.TextStyle.long,
                required=False
            )
            self.embed_colour = discord.ui.TextInput(
                label="Embed colour:",
                style=discord.TextStyle.short,
                default="#FFFFFF",
                required=False
            )
            self.add_item(self.embed_title)
            self.add_item(self.embed_text)
            self.add_item(self.embed_colour)
    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        utility_cog = interaction.client.get_cog("Utility")
        try:
            kwargs = {"content": self.message_text.value}
            if hasattr(self, "embed_title"):
                kwargs["embed"] = discord.Embed(
                    title=self.embed_title.value, description=self.embed_text.value,
                    colour=discord.Colour.from_str(self.embed_colour.value),
                )
            await interaction.client.get_cog("Parser").change_message(self.target_channel, "send", **kwargs)
        except Exception as error:
            await archive_error(interaction, error)
            return
        await interaction.followup.send("Message successfully sent!", ephemeral=True)
        await utility_cog.log(
            title="Message sent via bot",
            message=f"{self.target_channel.jump_url}\nBy: {interaction.user.mention}\n{self.message_text.value[:1400]}",
        )

# Edit box
class EditBox(discord.ui.Modal, title="Edit Message"):
    def __init__(self, original_content: str, target_message: discord.Message, original_embeds: list[discord.Embed] = None, original_attachments: list[discord.Attachment] = None):
        super().__init__()
        self.original_embeds = original_embeds or []
        self.original_content = original_content
        self.original_attachments = original_attachments or []
        self.target_message = target_message
        self.message_text = discord.ui.TextInput(
            label="Message content:", 
            default=original_content, 
            style=discord.TextStyle.long,
            required=False
        )
        self.add_item(self.message_text)
        self.rich_embeds = [embed for embed in self.original_embeds if embed.type == 'rich']
        if self.rich_embeds:
            first_embed = self.rich_embeds[0]
            self.embed_title = discord.ui.TextInput(
                label="Embed title:",
                default=first_embed.title,
                style=discord.TextStyle.short,
                required=False
            )
            self.embed_text = discord.ui.TextInput(
                label="Embed description:",
                default=first_embed.description,
                style=discord.TextStyle.long,
                required=False
            )
            self.add_item(self.embed_title)
            self.add_item(self.embed_text)
                
    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        new_content = self.message_text.value
        utility_cog = interaction.client.get_cog("Utility")
        new_embeds = []
        log_embed = discord.Embed(
            title="Bot Message Edited", 
            description=f"**Message:** {self.target_message.jump_url}\n**By:** {interaction.user.mention}",
            color=discord.Color.yellow()
        )
        content_diff = utility_cog.get_diff_block(self.original_content, new_content)
        if content_diff:
            log_embed.add_field(name="Content Change", value=f"```ansi\n{content_diff}\n```", inline=False)
        try:
            if self.rich_embeds:
                new_embeds = []
                for i, embed in enumerate(self.rich_embeds):
                    cloned = discord.Embed.from_dict(embed.to_dict())
                    if i == 0 and hasattr(self, 'embed_title'):
                        cloned.title = self.embed_title.value
                        cloned.description = self.embed_text.value
                    new_embeds.append(cloned)

                title_diff = utility_cog.get_diff_block(self.rich_embeds[0].title, new_embeds[0].title)
                desc_diff = utility_cog.get_diff_block(self.rich_embeds[0].description, new_embeds[0].description)

                if title_diff:
                    log_embed.add_field(name="Embed Title Change", value=f"```ansi\n{title_diff}\n```", inline=False)
                if desc_diff:
                    log_embed.add_field(name="Embed Description Change", value=f"```ansi\n{desc_diff}\n```", inline=False)
            await interaction.client.get_cog("Parser").change_message(
                self.target_message.channel, "edit", target=self.target_message, content=new_content,
                embeds=new_embeds, attachments=self.original_attachments,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as error:
            await archive_error(interaction, error)
            return
        await interaction.followup.send("Message successfully edited!", ephemeral=True)
        await utility_cog.log_embed(embed=log_embed)

class DeleteMessageApprovalView(discord.ui.View):
    def __init__(self, target_message_id: int, target_channel_id: int, requester: discord.Member, timeout=3600):
        super().__init__(timeout=timeout)
        self.target_message_id = target_message_id
        self.target_channel_id = target_channel_id
        self.requester = requester
        self.approval_message = None

        self.approve_button = discord.ui.Button(label="Approve", style=discord.ButtonStyle.green, custom_id="approve")
        self.reject_button = discord.ui.Button(label="Reject", style=discord.ButtonStyle.red, custom_id="reject")

        self.approve_button.callback = self.approve_callback
        self.reject_button.callback = self.reject_callback

        self.add_item(self.approve_button)
        self.add_item(self.reject_button)

    async def approve_callback(self, interaction: discord.Interaction):
        if interaction.user == self.requester:
            await interaction.response.send_message("You can't approve your own request silly", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            target_channel = await interaction.client.fetch_channel(self.target_channel_id)
            target_message = await target_channel.fetch_message(self.target_message_id)
            utility_cog = interaction.client.get_cog("Utility")
            message_content = target_message.content
            if target_message.embeds:
                message_embed_title = target_message.embeds[0].title or None
                message_embed_desc = target_message.embeds[0].description or None
                if message_embed_title:
                    message_content+=f"\n**Title:** {message_embed_title}"
                if message_embed_desc:
                    message_content+=f"\n**Description:** {message_embed_desc}"
            await interaction.client.get_cog("Parser").change_message(target_channel, "delete", target=target_message)
        except Exception as error:
            await archive_error(interaction, error)
            return
        self.stop()
        log_message = await utility_cog.log(
            title="Bot message deleted",
            message=f"Requested by: {self.requester.mention}\nApproved by: {interaction.user.mention}\nContent: {message_content[:1700]}",
        )
        log_link = f"\nLog message: {log_message.jump_url}" if log_message else ""
        await interaction.followup.edit_message(
            message_id=interaction.message.id,
            embed=discord.Embed(title="✅ Approved", description=f"Message deletion approved by {interaction.user.mention}{log_link}"),
            view=None,
        )
        await interaction.followup.send("Message deleted.", ephemeral=True)

    async def reject_callback(self, interaction: discord.Interaction):
        utility_cog = interaction.client.get_cog("Utility")
        try:
            await interaction.response.defer(ephemeral=True)
            await interaction.followup.edit_message(message_id=interaction.message.id, embed=discord.Embed(title="❌ Rejected", description=f"Message deletion request by {self.requester.mention} rejected by {interaction.user.mention}"), view=None)
            self.stop()
        except Exception as e:
            await interaction.followup.send(content=f"Error rejecting message deletion request: {e}", ephemeral=True)
            await utility_cog.log(title="Error rejecting message deletion request", message=f"{e}")
    async def on_timeout(self):
        if self.approval_message:
            await self.approval_message.edit(embed=discord.Embed(title="⌛ Timed Out",description=f"Message deletion request by {self.requester.mention}"), view=None)

# Publish Box
class PublishBox(discord.ui.Modal, title="Publish Post"):
    def __init__(self, draft: discord.Message):
        super().__init__()
        self.channel_select = discord.ui.ChannelSelect(
            placeholder="Choose the channel to publish to. . .",
            min_values=1,
            max_values=1,
            channel_types=[discord.ChannelType.forum]
        )
        self.channel = discord.ui.Label(text="Channel to publish to", component=self.channel_select)
        self.add_item(self.channel)
        self.post_title = discord.ui.TextInput(
            label="Post Title", 
            default=draft.channel.name,
            style=discord.TextStyle.short,
            required=True
        )
        self.add_item(self.post_title)
        self.post_content = discord.ui.TextInput(
            label="Post Content",
            default=draft.content,
            style=discord.TextStyle.long,
            required=True
        )
        self.add_item(self.post_content)
        self.continuation = discord.ui.TextInput(
            label="Additional post sections", style=discord.TextStyle.long, required=False, max_length=4000,
        )
        self.add_item(self.continuation)
        self.update = discord.ui.Select(
            placeholder="Announce Update?",
            options=[discord.SelectOption(label="Yes", value="true"), discord.SelectOption(label="No", value="false", default=True)],
            min_values=1,
            max_values=1,
            custom_id="announce_update"
        )
        self.update_selector = discord.ui.Label(text="Announce Updates?", component=self.update)
        self.add_item(self.update_selector)
    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            forum = await interaction.client.fetch_channel(self.channel_select.values[0].id)
            if not archive_forum(forum, ARCHIVE_CATEGORIES) or forum.guild.id != interaction.guild_id:
                raise ArchiveError("Choose an archive forum in this server.")
            texts = split_post_messages(self.post_content.value, self.continuation.value)
            if not texts:
                raise ArchiveError("Enter the post content.")
            if any(phrase in text for text in texts for phrase in ILLEGAL_COMPONENTS):
                raise ArchiveError("That message content is not allowed.")
            if forum.flags.require_tag:
                async def publish(selected_interaction, tags):
                    await self.complete_publish(selected_interaction, forum, texts, tags)

                await interaction.followup.send(
                    "Select tags for the new post.", ephemeral=True,
                    view=TagSelectView(tags=forum.available_tags, on_confirm=publish, require_tag=True),
                )
            else:
                await self.complete_publish(interaction, forum, texts)
        except Exception as error:
            await archive_error(interaction, error)

    async def complete_publish(self, interaction, forum, texts, tags=()):
        parser = interaction.client.get_cog("Parser")
        new_thread, post_id = await parser.publish(forum, self.post_title.value, texts, tags)
        interaction.client.last_archive_thread = new_thread
        message = f"Published {new_thread.jump_url}."
        if post_id is not None:
            message += f" Post #{encode_post_id(post_id)}."
        view = TagSelectView(tags=forum.available_tags, thread=new_thread) if forum.available_tags and not tags else discord.utils.MISSING
        await interaction.followup.send(message, view=view, ephemeral=True)
        utility = interaction.client.get_cog("Utility")
        try:
            await utility.log(title="Post made", message=f"{new_thread.jump_url}\nBy: {interaction.user.mention}")
            if self.update.values[0] == "true":
                archive_updates = interaction.client.get_channel(ARCHIVE_UPDATES)
                await archive_updates.send(
                    f"Archived {new_thread.jump_url} in {forum.jump_url}\n\n[Submission thread]({interaction.channel.jump_url})",
                )
            source = interaction.channel
            if isinstance(source, discord.Thread) and source.parent_id == SUBMISSIONS_CHANNEL:
                await source.edit(applied_tags=[source.parent.get_tag(ARCHIVED_TAG)])
                link = await source.send(f"Submission archived as {new_thread.jump_url} in {forum.jump_url}")
                await link.pin()
        except (discord.HTTPException, AttributeError):
            logger.exception("Publish follow-up failed for thread %s", new_thread.id)


# Append to last view
class AppendPrompt(discord.ui.View):
    def __init__(self, message: discord.Message, thread_id: int):
        super().__init__()
        self.message = message
        self.thread_id = thread_id
        self.yes = discord.ui.Button(
            label="Same thread",
            custom_id="yes",
            style=discord.ButtonStyle.green
        )
        self.yes.callback = self.append_to_last
        self.no = discord.ui.Button(
            label="Different thread",
            custom_id="no",
            style=discord.ButtonStyle.gray
        )
        self.no.callback = self.append_to_new
        self.add_item(self.yes)
        self.add_item(self.no)
    async def append_to_new(self, interaction: discord.Interaction):
        append_modal = AppendBox(draft=self.message)
        await interaction.response.send_modal(append_modal)
    async def append_to_last(self, interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            archive_thread = await interaction.client.fetch_channel(self.thread_id)
            await append_post(interaction, archive_thread, self.message.content)
        except Exception as error:
            await archive_error(interaction, error)

# Append Box
class AppendBox(discord.ui.Modal, title="Append to post"):
    def __init__(self, draft: discord.Message):
        super().__init__()
        self.thread_select = discord.ui.ChannelSelect(
            placeholder="Choose the thread to append post to. . .",
            min_values=1,
            max_values=1,
            channel_types=[discord.ChannelType.public_thread]
        )
        self.thread = discord.ui.Label(text="Select post to append to", component=self.thread_select)
        self.add_item(self.thread)
        self.post_content = discord.ui.TextInput(
            label="Post Content",
            default=draft.content,
            style=discord.TextStyle.long,
            required=True
        )
        self.add_item(self.post_content)
    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            thread = await interaction.client.fetch_channel(self.thread_select.values[0].id)
            await append_post(interaction, thread, self.post_content.value)
        except Exception as error:
            await archive_error(interaction, error)


async def append_post(interaction, thread, content):
    if not isinstance(thread, discord.Thread) or not archive_forum(thread.parent, ARCHIVE_CATEGORIES):
        raise ArchiveError("Choose a thread in an archive forum.")
    if any(phrase in content for phrase in ILLEGAL_COMPONENTS):
        raise ArchiveError("That message content is not allowed.")
    appended = await interaction.client.get_cog("Parser").change_message(
        thread, "send", content=content, allowed_mentions=discord.AllowedMentions.none(),
    )
    await interaction.followup.send("Post appended.", ephemeral=True)
    await interaction.client.get_cog("Utility").log(
        title="Post appended", message=f"{appended.jump_url}\nBy: {interaction.user.mention}\n{content[:900]}",
    )


# Edit Title Box
class EditTitleBox(discord.ui.Modal, title="Edit Post Title"):
    def __init__(self, post=discord.Thread):
        super().__init__()
        self.post = post
        self.new_title = discord.ui.TextInput(
            label="Title",
            default=post.name,
            style=discord.TextStyle.short,
            required=True
        )
        self.add_item(self.new_title)
    async def on_submit(self, interaction: discord.Interaction):
        try:
            archiver_chat = interaction.client.get_channel(ARCHIVER_CHAT)
            embed=discord.Embed(title="Thread title change request", description=f"{interaction.user.mention} wishes to edit the title of {self.post.jump_url}\nFrom: {self.post.name}\nTo: {self.new_title.value}")
            view = EditTitleApproval(post=self.post, requester=interaction.user, title=self.new_title.value)
            approval_message = await archiver_chat.send(embed=embed, view=view)
            view.approval_message = approval_message
            await interaction.response.send_message(content="Thread title change request sent", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"An error occured: {e}", ephemeral=True)

# Edit thread title approval
class EditTitleApproval(discord.ui.View):
    def __init__(self, post: discord.Thread, requester: discord.Member, title: str, timeout=3600):
        super().__init__(timeout=timeout)
        self.post = post
        self.requester = requester
        self.title = title
        self.approval_message = None

        self.approve_button = discord.ui.Button(label="Approve", style=discord.ButtonStyle.green, custom_id="approve")
        self.reject_button = discord.ui.Button(label="Reject", style=discord.ButtonStyle.red, custom_id="reject")

        self.approve_button.callback = self.approve_callback
        self.reject_button.callback = self.reject_callback

        self.add_item(self.approve_button)
        self.add_item(self.reject_button)
    async def approve_callback(self, interaction: discord.Interaction):
        if interaction.user == self.requester:
            await interaction.response.send_message("You can't approve your own request silly", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        utility_cog = interaction.client.get_cog("Utility")
        try:
            await interaction.client.get_cog("Parser").change_metadata(self.post, name=self.title, archived=False)
        except Exception as error:
            await archive_error(interaction, error)
            return
        self.stop()
        await interaction.followup.edit_message(
            message_id=interaction.message.id,
            embed=discord.Embed(title="✅ Approved", description=f"Renamed {self.post.jump_url} to {self.title}"),
            view=None,
        )
        await interaction.followup.send("Post renamed.", ephemeral=True)
        await utility_cog.log(
            title="Thread title updated",
            message=f"From: {self.post.name}\nTo: {self.title}\nRequested by: {self.requester.mention}\n"
                    f"Approved by: {interaction.user.mention}\nThread: {self.post.jump_url}",
        )

    async def reject_callback(self, interaction: discord.Interaction):
        utility_cog = interaction.client.get_cog("Utility")
        try:
            await interaction.response.defer(ephemeral=True)
            await interaction.followup.edit_message(message_id=interaction.message.id, embed=discord.Embed(title="❌ Rejected", description=f"Thread title change request by {self.requester.mention} rejected by {interaction.user.mention}"), view=None)
            self.stop()
        except Exception as e:
            await interaction.followup.send(content=f"Error rejecting thread title change request: {e}", ephemeral=True)
            await utility_cog.log(title="Error rejecting thread title change request", description=f"{e}")
    async def on_timeout(self):
        if self.approval_message and self.approval_message:
            await self.approval_message.edit(embed=discord.Embed(title="⌛ Timed Out",description=f"Thread title change request by {self.requester.mention}"), view=None)

class ThreadApprovalView(discord.ui.View):
    def __init__(self, requester: discord.Member, request_title: str, timeout=3600):
        super().__init__(timeout=timeout)
        self.requester = requester
        self.request_title = request_title
        self.approval_message = None
        self.processing = False

        self.approve_button = discord.ui.Button(label="Approve", style=discord.ButtonStyle.green, custom_id="approve")
        self.reject_button = discord.ui.Button(label="Reject", style=discord.ButtonStyle.red, custom_id="reject")

        self.approve_button.callback = self.approve_callback
        self.reject_button.callback = self.reject_callback

        self.add_item(self.approve_button)
        self.add_item(self.reject_button)

    async def approve_callback(self, interaction: discord.Interaction):
        if interaction.user.id == self.requester.id:
            await interaction.response.send_message("You can't approve your own request silly", ephemeral=True)
            return
        if self.processing or self.is_finished():
            await archive_error(interaction, ArchiveError("This request is already being handled."))
            return
        self.processing = True
        try:
            await interaction.response.defer(ephemeral=True)
            await self.apply_approval(interaction)
        except Exception as error:
            await archive_error(interaction, error)
        finally:
            self.processing = False

    async def apply_approval(self, interaction: discord.Interaction):
        raise NotImplementedError

    async def mark_approved(self, interaction: discord.Interaction, description: str):
        self.stop()
        await interaction.message.edit(embed=discord.Embed(title="✅ Approved", description=description), view=None)

    async def reject_callback(self, interaction: discord.Interaction):
        if self.processing or self.is_finished():
            await archive_error(interaction, ArchiveError("This request is already being handled."))
            return
        self.processing = True
        try:
            await interaction.response.edit_message(
                embed=discord.Embed(
                    title="❌ Rejected",
                    description=f"{self.request_title} by {self.requester.mention} rejected by {interaction.user.mention}",
                ),
                view=None,
            )
            self.stop()
        except Exception as error:
            await archive_error(interaction, error)
        finally:
            self.processing = False

    async def on_timeout(self):
        if self.approval_message and not self.processing:
            await self.approval_message.edit(
                embed=discord.Embed(
                    title="⌛ Timed Out", description=f"{self.request_title} by {self.requester.mention}",
                ),
                view=None,
            )


class DeleteThreadApprovalView(ThreadApprovalView):
    def __init__(self, target_post_id: int, requester: discord.Member, timeout=3600):
        super().__init__(requester, "Thread deletion request", timeout=timeout)
        self.target_post_id = target_post_id

    async def apply_approval(self, interaction: discord.Interaction):
        utility_cog = interaction.client.get_cog("Utility")
        target_post = await interaction.client.fetch_channel(self.target_post_id)
        post_id, aliases = await interaction.client.get_cog("Parser").delete_thread(target_post)
        await self.mark_approved(
            interaction, f"Deleted {target_post.name} from {target_post.parent.jump_url}",
        )
        summary = "Discord thread deleted."
        if post_id is not None:
            summary += f" The archive kept post #{encode_post_id(post_id)}. Use `/restore_post` to recreate its thread."
        if aliases:
            summary += f" {len(aliases)} crosspost(s) still point to the deleted thread."
        await interaction.followup.send(summary, ephemeral=True)
        links = "\n".join(f"https://discord.com/channels/{target_post.guild.id}/{alias}" for alias in aliases)
        await utility_cog.log(
            title="Thread deleted",
            message=f"{target_post.name}\n{summary}\nRequested by: {self.requester.mention}\n"
                    f"Approved by: {interaction.user.mention}\n{links[:1200]}",
        )


class RestoreThreadApprovalView(ThreadApprovalView):
    def __init__(self, post_id: int, former_thread_id: str, forum: discord.ForumChannel, tags, requester: discord.Member):
        super().__init__(requester, "Thread restoration request")
        self.post_id = post_id
        self.former_thread_id = former_thread_id
        self.forum = forum
        self.tags = list(tags)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if any(role.id in HIGHER_ROLES for role in getattr(interaction.user, "roles", ())):
            return True
        await archive_error(interaction, ArchiveError("Only archivers and moderators can review restore requests."))
        return False

    async def apply_approval(self, interaction: discord.Interaction):
        parser = interaction.client.get_cog("Parser")
        thread, manual = await parser.restore_post(
            self.post_id, interaction.guild_id, self.forum, tags=self.tags,
            expected_former_thread_id=self.former_thread_id,
        )
        summary = f"Restored post #{encode_post_id(self.post_id)} to {thread.jump_url}."
        if manual:
            summary += f" {len(manual)} crosspost(s) need a manual link update."
        await self.mark_approved(interaction, summary)
        await interaction.followup.send(summary, ephemeral=True)
        try:
            links = "\n".join(f"https://discord.com/channels/{interaction.guild_id}/{thread_id}" for thread_id in manual)
            await interaction.client.get_cog("Utility").log(
                title="Archive post restored",
                message=f"{summary}\nRequested by: {self.requester.mention}\n"
                        f"Approved by: {interaction.user.mention}\n{links[:1200]}",
            )
        except discord.HTTPException:
            logger.exception("Restore audit message failed for thread %s", thread.id)


class CrosslinkForumView(discord.ui.View):
    def __init__(self, source, forums):
        super().__init__(timeout=300)
        self.source = source
        self.forums = forums
        self.page = 0
        self.select = discord.ui.Select(placeholder="Choose an archive forum", row=0)
        self.select.callback = self.select_forum
        self.add_item(self.select)
        self.show_page()

    def show_page(self):
        first = self.page * 25
        self.select.options = [
            discord.SelectOption(label=forum.name[:100], value=str(forum.id), description=forum.category.name[:100])
            for forum in self.forums[first:first + 25]
        ]
        self.previous.disabled = first == 0
        self.next.disabled = first + 25 >= len(self.forums)

    @discord.ui.button(label="Previous", row=1)
    async def previous(self, interaction, button):
        self.page -= 1
        self.show_page()
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Next", row=1)
    async def next(self, interaction, button):
        self.page += 1
        self.show_page()
        await interaction.response.edit_message(view=self)

    async def select_forum(self, interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            forum = await interaction.client.fetch_channel(int(self.select.values[0]))
            if not archive_forum(forum):
                raise ArchiveError("Choose a main archive forum.")
            if forum.flags.require_tag:
                async def crosslink(selected_interaction, tags):
                    await self.complete_crosslink(selected_interaction, forum, tags)

                await interaction.followup.send(
                    "Select tags for the crosspost.", ephemeral=True,
                    view=TagSelectView(tags=forum.available_tags, on_confirm=crosslink, require_tag=True),
                )
            else:
                await self.complete_crosslink(interaction, forum)
        except Exception as error:
            await archive_error(interaction, error)
            return
        self.stop()
        await interaction.edit_original_response(content=f"Destination selected: {forum.mention}", view=None)

    async def complete_crosslink(self, interaction, forum, tags=()):
        parser = interaction.client.get_cog("Parser")
        thread, post_id = await parser.crosslink(self.source, forum, tags)
        options = {}
        if forum.available_tags and not tags:
            options["view"] = TagSelectView(tags=forum.available_tags, thread=thread)
        await interaction.followup.send(
            f"Crossposted #{encode_post_id(post_id)} to {thread.jump_url}.", ephemeral=True, **options,
        )


class ArchiveFunctions(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.edit_ctx = app_commands.ContextMenu(name="Edit", callback=self.edit)
        self.delete_ctx = app_commands.ContextMenu(name="Delete", callback=self.delete)
        self.publish_ctx = app_commands.ContextMenu(name="Publish post", callback=self.publish)
        self.append_ctx = app_commands.ContextMenu(name="Append post", callback=self.append)
        self.crosslink_ctx = app_commands.ContextMenu(name="Crosslink", callback=self.crosslink)
        self.archive_guild = discord.Object(id=ARCHIVE_GUILD_ID)

        self.bot.tree.add_command(self.edit_ctx)
        self.bot.tree.add_command(self.delete_ctx)
        self.bot.tree.add_command(self.publish_ctx)
        self.bot.tree.add_command(self.append_ctx)
        self.bot.tree.add_command(self.crosslink_ctx, guild=self.archive_guild)
    
    async def sync_crosslink(self):
        # discord.py currently limits each scope to five message commands.
        # Register just Crosslink so other guild commands are left in place.
        await self.bot.http.upsert_guild_command(
            self.bot.application_id, self.archive_guild.id,
            {"name": self.crosslink_ctx.name, "type": self.crosslink_ctx.type.value},
        )

    async def cog_unload(self):
        self.bot.tree.remove_command(self.edit_ctx.name, type=self.edit_ctx.type)
        self.bot.tree.remove_command(self.delete_ctx.name, type=self.delete_ctx.type)
        self.bot.tree.remove_command(self.publish_ctx.name, type=self.publish_ctx.type)
        self.bot.tree.remove_command(self.append_ctx.name, type=self.append_ctx.type)
        self.bot.tree.remove_command(self.crosslink_ctx.name, type=self.crosslink_ctx.type, guild=self.archive_guild)

    # Messsage send
    @app_commands.command(name="send", description="Send a message via the bot to the current channel")
    @app_commands.describe(has_embed="Enable the embed field")
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def send(self, interaction: discord.Interaction, has_embed:bool=False):
        send_modal = SendBox(has_embed)
        send_modal.target_channel = interaction.channel
        await interaction.response.send_modal(send_modal)

    # Message edit
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def edit(self, interaction: discord.Interaction, message: discord.Message):
        if message.author==interaction.client.user:
            existing_embeds = [embed for embed in message.embeds if embed.type != "link"] or None
            existing_attachments = message.attachments if message.attachments else None
            edit_modal = EditBox(original_content=message.content, original_embeds=existing_embeds, original_attachments=existing_attachments, target_message=message)
            await interaction.response.send_modal(edit_modal)
        else:
            await interaction.response.send_message(content="The given message is not one made by Archiver Bot, editing is not possible", ephemeral=True)

    # Message delete
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def delete(self, interaction: discord.Interaction, message: discord.Message):
        if message.author!=interaction.client.user:
            await interaction.response.send_message("You can only delete bot messages with this command", ephemeral=True)
        else:
            role_ids = [role.id for role in interaction.user.roles]
            archiver_chat = interaction.client.get_channel(ARCHIVER_CHAT)
            embed=discord.Embed(title="Message deletion request", description=f"{interaction.user.mention} wishes to delete {message.jump_url}")
            view = DeleteMessageApprovalView(target_message_id=message.id, target_channel_id=message.channel.id, requester=interaction.user)
            approval_message = await archiver_chat.send(embed=embed, view=view)
            view.approval_message = approval_message
            if MODERATOR_ID in role_ids:
                await interaction.response.send_message(content="Message deletion request sent. . . you know you don't need to use the bot to delete stuff right?", ephemeral=True)
            else:
                await interaction.response.send_message(content="Message deletion request sent", ephemeral=True)

    # Publish post
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def publish(self, interaction: discord.Interaction, message: discord.Message):
        publish_modal = PublishBox(draft=message)
        await interaction.response.send_modal(publish_modal)

    # Append post
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def append(self, interaction: discord.Interaction, message: discord.Message):
        last_thread = getattr(interaction.client, "last_archive_thread", None)
        if last_thread is None:
            append_modal = AppendBox(draft=message)
            await interaction.response.send_modal(append_modal)
        else:
            prompt = AppendPrompt(message=message, thread_id=last_thread.id)
            await interaction.response.send_message(content=f"Do you want to append to **{last_thread.name}** or a different thread?", view=prompt, ephemeral=True)

    # Delete post
    @app_commands.command(name="delete_post", description="Request Discord thread deletion and retain the indexed design")
    @app_commands.describe(thread="Post")
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def delete_post(self, interaction: discord.Interaction, thread: discord.Thread):
        archiver_chat = interaction.client.get_channel(ARCHIVER_CHAT)
        embed=discord.Embed(title="Thread deletion request", description=f"{interaction.user.mention} wishes to delete {thread.jump_url}")
        view = DeleteThreadApprovalView(target_post_id=thread.id, requester=interaction.user)
        approval_message = await archiver_chat.send(embed=embed, view=view)
        view.approval_message = approval_message
        await interaction.response.send_message(content="Thread deletion request sent", ephemeral=True)
        
    # Edit post title
    @app_commands.command(name="edit_post_title", description="Edit the title of an archive post")
    @app_commands.describe(thread="Post")
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def edit_post(self, interaction: discord.Interaction, thread: discord.Thread):
        edit_modal = EditTitleBox(post=thread)
        await interaction.response.send_modal(edit_modal)

    @app_commands.guild_only()
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def crosslink(self, interaction: discord.Interaction, message: discord.Message):
        await interaction.response.defer(ephemeral=True)
        try:
            if not archive_thread(message.channel) or message.id != message.channel.id:
                raise ArchiveError("Use Crosslink on the starter message of an original main archive post.")
            await interaction.client.get_cog("Parser").inspect_crosslink(message.channel)
            forums = sorted(
                (forum for forum in interaction.guild.forums
                 if archive_forum(forum) and forum.id != message.channel.parent_id
                 and forum.permissions_for(interaction.user).view_channel),
                key=lambda forum: (forum.category.position, forum.position, forum.id),
            )
            if not forums:
                raise ArchiveError("There are no other main archive forums available.")
        except Exception as error:
            await archive_error(interaction, error)
            return
        await interaction.followup.send(
            "Choose where to crosspost this design.", view=CrosslinkForumView(message.channel, forums), ephemeral=True,
        )

    @app_commands.command(name="move_post", description="Move an archive post to another forum")
    @app_commands.guild_only()
    @app_commands.describe(thread="The archive post to move", new_channel="The destination archive forum")
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def move_post(self, interaction: discord.Interaction, thread: discord.Thread, new_channel: discord.ForumChannel):
        await interaction.response.defer(ephemeral=True)
        try:
            if not archive_forum(thread.parent, ARCHIVE_CATEGORIES) or not archive_forum(new_channel, ARCHIVE_CATEGORIES):
                raise ArchiveError("Choose a source post and a destination in the archive.")
            if thread.parent_id == new_channel.id:
                raise ArchiveError("The post is already in that forum.")
            source = await interaction.client.fetch_channel(thread.id)
            destination = await interaction.client.fetch_channel(new_channel.id)
            names = {tag.name for tag in source.applied_tags}
            initial = [tag for tag in destination.available_tags if tag.name in names]

            async def confirm(selected_interaction, tags):
                new_thread, post_id = await selected_interaction.client.get_cog("Parser").move_post(source, destination, tags)
                prefix = f"Post #{encode_post_id(post_id)}" if post_id is not None else "Post"
                await selected_interaction.followup.send(f"{prefix} moved to {new_thread.jump_url}.", ephemeral=True)
                utility = selected_interaction.client.get_cog("Utility")
                try:
                    await utility.log(
                        title="Archive post moved",
                        message=f"{prefix} moved to {new_thread.jump_url} by {selected_interaction.user.mention}",
                    )
                except discord.HTTPException:
                    logger.exception("Move audit message failed for thread %s", new_thread.id)

            await interaction.followup.send(
                f"Confirm tags for the move to {destination.mention}. The source thread will be deleted after the move.",
                ephemeral=True, view=TagSelectView(
                    tags=destination.available_tags, initial=initial, on_confirm=confirm,
                    require_tag=destination.flags.require_tag,
                ),
            )
        except Exception as error:
            await archive_error(interaction, error)

    @app_commands.command(name="link_post", description="Restore an existing post ID to a replacement archive thread")
    @app_commands.guild_only()
    @app_commands.describe(post_id="The original base-36 archive post ID", thread="The replacement thread",
                           replace_id="The base-36 ID already assigned to the replacement, if any")
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def link_post(self, interaction: discord.Interaction, post_id: str,
                        thread: discord.Thread, replace_id: str | None = None):
        await interaction.response.defer(ephemeral=True)
        try:
            archive_id = decode_post_id(post_id)
            replacement_post_id = decode_post_id(replace_id) if replace_id is not None else None
            await interaction.client.get_cog("Parser").relink(archive_id, thread, replacement_post_id)
        except Exception as error:
            await archive_error(interaction, error)
            return
        display_id = encode_post_id(archive_id)
        await interaction.followup.send(f"Linked post #{display_id} to {thread.jump_url}.", ephemeral=True)
        await interaction.client.get_cog("Utility").log(
            title="Archive post linked", message=f"Post #{display_id}: {thread.jump_url} by {interaction.user.mention}",
        )

    @app_commands.command(name="restore_post", description="Request restoration of a deleted archive post from its saved Discord text")
    @app_commands.guild_only()
    @app_commands.describe(post_id="The original base-36 archive post ID", new_channel="Use a different archive forum")
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def restore_post(self, interaction: discord.Interaction, post_id: str,
                           new_channel: discord.ForumChannel | None = None):
        await interaction.response.defer(ephemeral=True)
        parser = interaction.client.get_cog("Parser")

        try:
            archive_id = decode_post_id(post_id)
            display_id = encode_post_id(archive_id)
            identity, design, forum, tags = await parser.restore_details(archive_id, interaction.guild_id, new_channel)

            async def request_approval(selected_interaction, selected_tags):
                archiver_chat = selected_interaction.client.get_channel(ARCHIVER_CHAT)
                if archiver_chat is None or archiver_chat.guild.id != selected_interaction.guild_id:
                    raise ArchiveError("Archiver chat is unavailable. The restore request could not be sent.")
                requester = selected_interaction.user
                view = RestoreThreadApprovalView(archive_id, identity["former_thread_id"], forum, selected_tags, requester)
                tag_names = ", ".join(tag.name for tag in selected_tags) or "None"
                embed = discord.Embed(
                    title=view.request_title,
                    description=f"{requester.mention} wishes to restore post #{display_id} ({design['title']}) "
                                f"to {forum.mention}.\n**Tags:** {tag_names}",
                )
                view.approval_message = await archiver_chat.send(embed=embed, view=view)
                await selected_interaction.followup.send("Thread restoration request sent", ephemeral=True)

            if forum.flags.require_tag and not tags:
                await interaction.followup.send(
                    f"Choose a tag for the request to restore post #{display_id} in {forum.mention}.", ephemeral=True,
                    view=TagSelectView(forum.available_tags, on_confirm=request_approval, require_tag=True),
                )
            else:
                await request_approval(interaction, tags)
        except Exception as error:
            await archive_error(interaction, error)

    # Grant role command
    @app_commands.command(name="grant_role", description="Bestow the archived designer or submitter role on someone")
    @app_commands.describe(member="The designer")
    @app_commands.choices(role=[app_commands.Choice(name="Archived Designer", value=1), app_commands.Choice(name="Submitter", value=2)])
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def archived_designer(self, interaction: discord.Interaction, member: discord.Member, role: app_commands.Choice[int]):
        try:
            if role.value == 1:
                designer_role = interaction.guild.get_role(ARCHIVED_DESIGNER)
                await member.add_roles(designer_role)
            else:
                submitter_role = interaction.guild.get_role(SUBMITTER)
                await member.add_roles(submitter_role)
            await interaction.response.send_message(content="Role granted successfully", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message(f"Error while trying to grant the role to {member.name}: {e}", ephemeral=True)

async def setup(bot: commands.Bot):
    await bot.add_cog(ArchiveFunctions(bot))
