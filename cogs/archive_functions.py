import discord
from discord import app_commands
from discord.ext import commands
from constants import HIGHER_ROLES, ARCHIVER_CHAT, MODERATOR_ID, ARCHIVED_DESIGNER, SUBMITTER
from cogs.parser_functions import ArchiveError, archive_error, archive_thread


async def block_archive_message_action(interaction, channel):
    if archive_thread(channel):
        await interaction.response.send_message("Manage this archive post on the website.", ephemeral=True)
        return True
    return False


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
            if archive_thread(self.target_channel):
                raise ArchiveError("Manage this archive post on the website.")
            await self.target_channel.send(**kwargs)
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
            if archive_thread(self.target_message.channel):
                raise ArchiveError("Manage this archive post on the website.")
            await self.target_message.edit(
                content=new_content,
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
            if archive_thread(target_channel):
                raise ArchiveError("Manage this archive post on the website.")
            await target_message.delete()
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

class ArchiveFunctions(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.edit_ctx = app_commands.ContextMenu(name="Edit", callback=self.edit)
        self.delete_ctx = app_commands.ContextMenu(name="Delete", callback=self.delete)

        self.bot.tree.add_command(self.edit_ctx)
        self.bot.tree.add_command(self.delete_ctx)

    async def cog_unload(self):
        self.bot.tree.remove_command(self.edit_ctx.name, type=self.edit_ctx.type)
        self.bot.tree.remove_command(self.delete_ctx.name, type=self.delete_ctx.type)

    @app_commands.command(name="send", description="Send a bot message outside the archive")
    @app_commands.describe(has_embed="Enable the embed field")
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def send(self, interaction: discord.Interaction, has_embed:bool=False):
        if await block_archive_message_action(interaction, interaction.channel):
            return
        send_modal = SendBox(has_embed)
        send_modal.target_channel = interaction.channel
        await interaction.response.send_modal(send_modal)

    # Message edit
    @app_commands.checks.has_any_role(*HIGHER_ROLES)
    async def edit(self, interaction: discord.Interaction, message: discord.Message):
        if await block_archive_message_action(interaction, message.channel):
            return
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
        if await block_archive_message_action(interaction, message.channel):
            return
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
