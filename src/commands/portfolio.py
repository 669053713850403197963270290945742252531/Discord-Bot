"""
Keeps the Discord profile on the portfolio website up to date (see
api/portfolio.py). A listener only, with no commands.

It needs PORTFOLIO_USER_ID in the environment, the Presence Intent in the
Developer Portal, and that user to be in the bot's server (GUILD_ID), since
Discord only sends a bot the presence of people it shares a server with.
"""

import discord
from discord.ext import commands, tasks

from api import config, portfolio


class Portfolio(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.user = None  # the raw user object, which has the parts a Member doesn't (the banner, for one)

    async def cog_load(self):
        self.refresh_profile.start()

    async def cog_unload(self):
        self.refresh_profile.cancel()
        portfolio.publish(None)

    def publish(self):
        guild = self.bot.get_guild(config.GUILD_ID)
        member = guild.get_member(config.PORTFOLIO_USER_ID) if guild else None
        if self.user is None or member is None:
            portfolio.publish(None)
            return
        portfolio.publish(portfolio.build(self.user, member))

    async def fetch_profile(self):
        try:
            self.user = await self.bot.http.get_user(config.PORTFOLIO_USER_ID)
        except discord.HTTPException as error:
            print(f"Portfolio status: couldn't load the profile: {error}")  # the last one stays
        self.publish()

    # A new banner doesn't always send an event, so it's also looked up now and then
    @tasks.loop(minutes=10)
    async def refresh_profile(self):
        await self.fetch_profile()

    @refresh_profile.before_loop
    async def before_refresh_profile(self):
        await self.bot.wait_until_ready()
        guild = self.bot.get_guild(config.GUILD_ID)
        if guild and guild.get_member(config.PORTFOLIO_USER_ID) is None:
            print(f"Portfolio status: user {config.PORTFOLIO_USER_ID} isn't in {guild.name}, so there's nothing to show.")

    @commands.Cog.listener()
    async def on_presence_update(self, before: discord.Member, after: discord.Member):
        if after.id == config.PORTFOLIO_USER_ID and after.guild.id == config.GUILD_ID:
            self.publish()

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.id == config.PORTFOLIO_USER_ID and before.premium_since != after.premium_since:
            self.publish()

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User):
        if after.id == config.PORTFOLIO_USER_ID:
            await self.fetch_profile()

    # After a reconnect Discord sends everyone's presence again, without an event for each
    @commands.Cog.listener()
    async def on_ready(self):
        self.publish()


async def setup(bot: commands.Bot):
    if not config.PORTFOLIO_USER_ID or not bot.intents.presences:
        return  # start.py has already said why
    await bot.add_cog(Portfolio(bot))
