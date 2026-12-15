import asyncio
import os
from contextlib import AsyncExitStack

import discord
from aiohttp import web
from discord import app_commands
from discord.ext import commands

from constants import ARCHIVE_GUILD_ID
from http_api import create_http_app


class MyBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.none()
        intents.guilds = True
        intents.members = True
        intents.messages = True
        intents.message_content = True
        super().__init__(command_prefix='!', intents=intents)

    async def setup_hook(self):
        for filename in os.listdir("./cogs"):
            if filename.endswith(".py"):
                await self.load_extension(f"cogs.{filename[:-3]}")

        print("Syncing application commands...")
        await self.tree.sync()
        await self.remove_legacy_crosslink()
        print("Commands synced!")

    async def remove_legacy_crosslink(self):
        # Crosslink was registered only in the archive guild. Global sync does not clear it.
        guild = discord.Object(id=ARCHIVE_GUILD_ID)
        try:
            for command in await self.tree.fetch_commands(guild=guild):
                if command.name == "Crosslink" and command.type == discord.AppCommandType.message:
                    await command.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as error:
            print(f"Could not remove the legacy Crosslink command: {error}")

bot = MyBot()

@bot.tree.error
async def global_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingRole) or isinstance(error, app_commands.MissingAnyRole):
        await interaction.response.send_message(content="Sorry, you don't have the required role to use this command", ephemeral=True)
    else:
        try:
            await interaction.response.send_message(content=f"An error occured: {error}", ephemeral=True)
        except:
            await interaction.followup.send(content=f"An error occured: {error}", ephemeral=True)
        utility_cog = interaction.client.get_cog("Utility")
        if utility_cog:
            command_name = interaction.command.name if interaction.command else (interaction.data or {}).get("name")
            await utility_cog.log(title="An error occured", message=f"for command {command_name} run by {interaction.user.mention}: {error}", colour=discord.Color.red())

async def main():
    async with bot, AsyncExitStack() as services:
        http_port = os.getenv("HTTP_PORT")
        if http_port:
            runner = web.AppRunner(create_http_app(bot))
            await runner.setup()
            services.push_async_callback(runner.cleanup)
            await web.TCPSite(runner, "127.0.0.1", int(http_port)).start()
        await bot.start(os.getenv('DISCORD_BOT_TOKEN'))

if __name__ == "__main__":
    asyncio.run(main())
