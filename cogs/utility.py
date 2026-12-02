import discord
import asyncio
import os, sys
import difflib
from datetime import timedelta
from discord.ext import commands
from discord import app_commands
from constants import LOG_CHANNEL, MODERATOR_ID, OTHER_ARCHIVES1, OTHER_ARCHIVES2, BUILDING_SERVERS, HIGHER_ROLES, HELPER_ID, COMMANDS_LIST, DISCORD_CHAR_LIMIT, STAFF_ROLES, FILE_LINK_DUMP_THREAD, DEVELOPER_ID

class TagSelectView(discord.ui.View):
    def __init__(self, tags, thread=None, *, initial=(), on_confirm=None, require_tag=False):
        super().__init__()
        self.thread = thread
        self.all_tags = tags
        self.on_confirm = on_confirm
        self.require_tag = require_tag
        self.submitting = False
        selected = {tag.id for tag in initial}
        self.selected_tags = [tag for tag in tags[:25] if tag.id in selected][:5]
        defaults = {tag.id for tag in self.selected_tags}
        if tags:
            self.tag_select = discord.ui.Select(
                placeholder="Choose the post tags",
                min_values=int(require_tag),
                max_values=min(5, len(tags[:25])),
                options=[
                    discord.SelectOption(label=tag.name, emoji=tag.emoji, value=str(tag.id), default=tag.id in defaults)
                    for tag in tags[:25]
                ],
            )
            self.tag_select.callback = self.select_callback
            self.add_item(self.tag_select)
        if on_confirm:
            confirm = discord.ui.Button(label="Confirm tags", style=discord.ButtonStyle.green)
            confirm.callback = self.confirm_callback
            self.add_item(confirm)

    async def select_callback(self, interaction):
        selected = set(self.tag_select.values)
        self.selected_tags = [tag for tag in self.all_tags if str(tag.id) in selected]
        if self.on_confirm:
            for option in self.tag_select.options:
                option.default = option.value in selected
            await interaction.response.edit_message(view=self)
        else:
            await self.confirm_callback(interaction)

    async def confirm_callback(self, interaction):
        from cogs.parser_functions import ArchiveError, archive_error

        if self.submitting:
            await archive_error(interaction, ArchiveError("This tag selection is already being applied."))
            return
        self.submitting = True
        await interaction.response.defer(ephemeral=True)
        try:
            if self.require_tag and not self.selected_tags:
                raise ArchiveError("This forum requires at least one tag.")
            if self.on_confirm:
                await self.on_confirm(interaction, self.selected_tags)
            else:
                parser = interaction.client.get_cog("Parser")
                await parser.change_metadata(self.thread, applied_tags=self.selected_tags)
        except Exception as error:
            self.submitting = False
            await archive_error(interaction, error)
            return
        self.stop()
        await interaction.edit_original_response(content="Tags confirmed." if self.on_confirm else "Tags set!", view=None)
        if self.thread:
            utility = interaction.client.get_cog("Utility")
            names = ", ".join(tag.name for tag in self.selected_tags) or "No tags"
            await utility.log(title="Post tags updated", message=f"{self.thread.jump_url}\n{names}\nBy: {interaction.user.mention}")


class UploadModal(discord.ui.Modal, title="Upload Files"):
    def __init__(self, bot: commands.Bot):
        super().__init__()
        self.bot = bot

        self.file_upload = discord.ui.FileUpload(
            min_values=1,
            max_values=10,
            required=True
        )
        self.file_upload_label = discord.ui.Label(
            text="Upload files here:",
            component=self.file_upload
        )
        self.add_item(self.file_upload_label)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        file_thread = self.bot.get_channel(FILE_LINK_DUMP_THREAD)
        if not file_thread:
            await self.bot.fetch_channel(FILE_LINK_DUMP_THREAD)

        uploaded_files = [await attachment.to_file() for attachment in self.file_upload.values]
        files_message = await file_thread.send(files=uploaded_files)
        links = [f"<{attachment.url.split("?")[0]}>" for attachment in files_message.attachments]

        await interaction.followup.send(content=f"**The links for the given files:**\n{"\n".join(links)}", ephemeral=True)

class Utility(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # Log function
    async def log(self, title: str, message: str = "", colour: discord.Color = discord.Color.default(), description: str | None = None):
        log_channel = self.bot.get_channel(LOG_CHANNEL)
        if log_channel:
            if description is not None:
                message = description
            embed = discord.Embed(title=title, description=message, color=colour)
            sent_message = await log_channel.send(embed=embed)
            return sent_message
    
    async def log_embed(self, embed: discord.Embed):
        log_channel = self.bot.get_channel(LOG_CHANNEL)
        if log_channel:
            sent_message = await log_channel.send(embed=embed)
            return sent_message      

    # Timeout function
    async def timeout_user(self, seconds: int, user: discord.Member):
        try:
            until = discord.utils.utcnow() + timedelta(seconds=seconds)
            await user.timeout(until, reason="No chat user caught")
        except discord.Forbidden:
            await self.log(title="Timeout failed", message=f"Could not timeout user {user.mention}, no permission.", colour=discord.Color.orange())

    # Fetch thread ID given name
    async def get_thread_by_name(self, channel: discord.TextChannel, name: str):
        for thread in channel.threads:
            if thread.name == name:
                return thread
        async for thread in channel.archived_threads(limit=None):
            if thread.name == name:
                return thread
        await self.log(title=f"Could not find discussion thread", description=f"for post **{name}**")
        return None

    # Online notif
    @commands.Cog.listener()
    async def on_ready(self):
        print(f"Archiver Bot online as {self.bot.user}")
        await self.log(title="Archiver Bot Online", message="", colour=discord.Color.green())

    # Send chunked messages
    async def send_chunked_messages(self, channel: discord.TextChannel, header: str, items, id_list):
        if not items:
            return
        message_content = header + "\n"
        for item in items:
            if len(message_content) + len(item) + 2 > DISCORD_CHAR_LIMIT:
                sent_message  = await channel.send(message_content)
                id_list.append(sent_message.id)
                message_content = ""
            message_content += item + "\n"
        if len(message_content) > 2:
            sent_message = await channel.send(message_content)
            id_list.append(sent_message.id)

    # Generate difflib messages
    def get_diff_block(self, old_text, new_text):
        if old_text == new_text: return None

        diff = difflib.unified_diff(
            str(old_text or "").splitlines(), 
            str(new_text or "").splitlines(), 
            n=1, 
            lineterm=''
        )
        
        lines = list(diff)[2:]
        ansi_lines = []
        current_len = 0
        
        for line in lines:
            if line.startswith('+'):
                formatted = f"\u001b[0;32m{line}\u001b[0m"
            elif line.startswith('-'):
                formatted = f"\u001b[0;31m{line}\u001b[0m"
            elif line.startswith('@@'):
                formatted = f"\u001b[0;34m{line}\u001b[0m"
            else:
                formatted = line
                
            if current_len + len(formatted) > 950:
                ansi_lines.append("\u001b[0;33m... [Truncated for length]\u001b[0m")
                break
                
            ansi_lines.append(formatted)
            current_len += len(formatted) + 1

        return "\n".join(ansi_lines)
    
    # Guild list command
    @app_commands.command(name="guild_list", description="Lists the first 10 servers the bot is a member of")
    @app_commands.checks.has_role(MODERATOR_ID)
    async def guild_list(self, interaction: discord.Interaction):
        list = []
        count = 0
        for guild in self.bot.guilds:
            if count >= 10:
                break
            list.append(f"- **{guild.name}** (ID: `{guild.id}`) - *{guild.member_count} members*")
            count += 1
    
        servers_string = "\n".join(list)
        
        embed = discord.Embed(
            title=f"Installed Servers ({len(self.bot.guilds)})",
            description=servers_string if servers_string else "The bot is not in any servers.",
            color=discord.Color.blue()
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="leave", description="Leave the server with the given ID")
    @app_commands.describe(server_id="The ID of the server to leave")
    @app_commands.checks.has_role(MODERATOR_ID)
    async def leave(self, interaction: discord.Interaction, server_id: str):
        try:
            server = await self.bot.fetch_guild(int(server_id))
            if server is None:
                await interaction.response.send_message(content="Server not found. Make sure the ID is correct.", ephemeral=True)
                return
        
            guild_name = server.name
            await server.leave()
            
            await interaction.response.send_message(content=f"Successfully left **{guild_name}** (`{server_id}`).", ephemeral=True)
            await self.log(title="Bot Forcefully Left a Server", message=f"**Server:** {guild_name}\n**ID:** `{server_id}`\n**Actioned by:** {interaction.user.mention}")
            
        except Exception as e:
            await interaction.response.send_message(content=f"Error trying to leave server: {e}", ephemeral=True)

    # Restart command
    @app_commands.command(name="restart", description="Restarts and updates the bot")
    @app_commands.describe(do_update="If it should restart without updating (True = update, False = no update)")
    @app_commands.checks.has_any_role(MODERATOR_ID, DEVELOPER_ID)
    async def restart(self, interaction: discord.Interaction, do_update:bool=True):
        await interaction.response.defer()
        if do_update:
            await interaction.followup.send(embed = discord.Embed(title="Updating...", colour=discord.Colour.yellow()))

            process = await asyncio.create_subprocess_exec(
                "git", "pull", "origin", "main",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await process.communicate()

            if process.returncode != 0:
                return await interaction.followup.send(embed= discord.Embed(title=f"Update failed", description=f"{stderr.decode().strip()}", color=discord.Color.red()))
            await interaction.followup.send(embed= discord.Embed(title=f"Update successful", description=f"{stdout.decode().strip()}", color=discord.Color.green()))

        else:
            await interaction.followup.send(embed=discord.Embed(title="Restarting...", colour=discord.Colour.yellow()))
        executable = sys.executable
        args = [executable] + sys.argv
        os.execv(executable, args)
    
    # Other archives embed
    @app_commands.command(name="servers", description="Sends the list of other archive servers in a neat embed")
    @app_commands.checks.has_role(MODERATOR_ID)
    async def archives_embed(self, interaction: discord.Interaction):
        await interaction.channel.send(embed=discord.Embed(title="Other Archive Servers", color=discord.Color.light_embed(), description=OTHER_ARCHIVES1))
        await interaction.channel.send(embed=discord.Embed(color=discord.Color.light_embed(), description=OTHER_ARCHIVES2))
        await interaction.channel.send(embed=discord.Embed(title="Building Servers", color=discord.Color.light_embed(), description=BUILDING_SERVERS))
        await interaction.response.send_message("Embed sent!", ephemeral=True)

    # Help command
    @app_commands.command(name="help", description="sends a list of commands that Archiver Bot provides")
    @app_commands.checks.has_any_role(*HIGHER_ROLES, HELPER_ID)
    async def help(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=discord.Embed(description=COMMANDS_LIST), ephemeral=True)

    # File upload and link fetching
    @app_commands.command(name="upload", description="Upload files to the 'file link dump' thread and return the links")
    @app_commands.checks.has_any_role(*STAFF_ROLES)
    async def upload(self, interaction: discord.Interaction):
        await interaction.response.send_modal(UploadModal(self.bot))

async def setup(bot: commands.Bot):
    await bot.add_cog(Utility(bot))
