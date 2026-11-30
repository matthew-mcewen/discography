from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

import db.database as db
from utils.config import BotConfig
from utils.twitch_client import TwitchClient

if TYPE_CHECKING:
    from main import DiscographyBot

logger = logging.getLogger(__name__)


class TwitchCog(commands.Cog, name="TwitchCog"):
    def __init__(self, bot: DiscographyBot, config: BotConfig) -> None:
        self.bot = bot
        self.config = config
        self.twitch_client: TwitchClient | None = None
        self._started_on_ready = False

    @property
    def _pool(self):
        return self.bot.db_pool

    # ------------------------------------------------------------------
    # /link-twitch
    # ------------------------------------------------------------------

    @app_commands.command(
        name="link-twitch",
        description="Link your Twitch username so watch-streak increases earn you BasicMiles.",
    )
    @app_commands.describe(username="Your Twitch username/login")
    async def link_twitch(self, interaction: discord.Interaction, username: str) -> None:
        if self.twitch_client is None:
            await interaction.response.send_message(
                "Twitch integration isn't configured yet. Ask an admin to set `twitch.channel_login`.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        resolved = await self.twitch_client.get_user_id_by_login(username.strip().lstrip("@"))
        if resolved is None:
            await interaction.followup.send(
                f"Couldn't find a Twitch account for `{username}`. Check the spelling and try again.",
                ephemeral=True,
            )
            return
        twitch_user_id, twitch_login = resolved

        await db.upsert_user(
            self._pool,
            interaction.user.id,
            str(interaction.user),
            interaction.user.display_name,
        )
        await db.link_twitch_account(self._pool, interaction.user.id, twitch_user_id, twitch_login)

        embed = discord.Embed(
            title="Twitch Account Linked",
            color=discord.Color.purple(),
        )
        embed.add_field(name="Discord Account", value=interaction.user.mention, inline=True)
        embed.add_field(name="Twitch Account", value=f"[{twitch_login}](https://twitch.tv/{twitch_login})", inline=True)
        embed.set_footer(
            text=f"Watch-streak increases on {self.config.twitch.channel_login} now earn you "
            f"{self.config.points.name}."
        )
        embed.timestamp = discord.utils.utcnow()
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ------------------------------------------------------------------
    # Start the EventSub WebSocket listener once the bot is ready
    # ------------------------------------------------------------------

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._started_on_ready:
            return
        self._started_on_ready = True

        if not self.config.twitch.channel_login:
            logger.info("twitch.channel_login not configured; watch-streak tracking disabled.")
            return

        client_id = os.environ.get("TWITCH_CLIENT_ID")
        client_secret = os.environ.get("TWITCH_CLIENT_SECRET")
        chat_refresh_token = os.environ.get("TWITCH_CHAT_REFRESH_TOKEN")
        if not (client_id and client_secret and chat_refresh_token):
            logger.warning(
                "twitch.channel_login is set but TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET / "
                "TWITCH_CHAT_REFRESH_TOKEN are missing from the environment — watch-streak "
                "tracking disabled. Run scripts/twitch_auth.py to obtain the chat refresh token."
            )
            return

        self.twitch_client = TwitchClient(client_id, client_secret, chat_refresh_token)
        try:
            await self.twitch_client.start()
            await self.twitch_client.subscribe_watch_streak(
                self.config.twitch.channel_login, self._on_watch_streak
            )
        except Exception:
            logger.exception(
                "Failed to start Twitch EventSub listener for channel '%s'.",
                self.config.twitch.channel_login,
            )
            return

        logger.info(
            "Listening for watch-streak notifications on Twitch channel '%s'.",
            self.config.twitch.channel_login,
        )

    async def _on_watch_streak(self, event: dict) -> None:
        twitch_user_id = event["twitch_user_id"]
        streak_count = event["streak_count"]
        discord_user_id = await db.get_discord_user_id_for_twitch(self._pool, twitch_user_id)
        points = self.config.twitch.streak_points if discord_user_id is not None else 0

        awarded_new = await db.record_streak_award_if_new(
            self._pool,
            event["event_message_id"],
            twitch_user_id,
            discord_user_id,
            streak_count,
            points,
        )
        if not awarded_new or discord_user_id is None:
            return

        ch = self.bot.get_channel(self.config.channels.bot_commands)
        if ch is None:
            logger.error("Failed to find bot_commands channel for watch-streak announcement.")
            return

        embed = discord.Embed(
            title="🔥 Watch Streak!",
            description=(
                f"<@{discord_user_id}> extended their watch streak to **{streak_count}** "
                f"and earned **+{points} {self.config.points.name}** {self.config.points.emoji}!"
            ),
            color=discord.Color.orange(),
        )
        embed.timestamp = discord.utils.utcnow()
        try:
            await ch.send(embed=embed, allowed_mentions=discord.AllowedMentions(users=True))
        except (discord.Forbidden, discord.HTTPException):
            logger.error("Failed to post watch-streak announcement to bot_commands channel.")

    # ------------------------------------------------------------------
    # Error handler
    # ------------------------------------------------------------------

    async def cog_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        if isinstance(error, app_commands.MissingRole):
            message = "You don't have permission to use this command."
            if not interaction.response.is_done():
                await interaction.response.send_message(message, ephemeral=True)
            else:
                await interaction.followup.send(message, ephemeral=True)
        else:
            logger.exception("Unhandled twitch command error: %s", error)
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "An error occurred. Check the bot logs.", ephemeral=True
                )


async def setup(bot: DiscographyBot) -> None:
    cog = TwitchCog(bot, bot.config)

    # Unlike the other role-gate checks in this codebase (dry_run_check,
    # point_awarder_check, guess_judge_check), which always require their
    # configured role, this one supports "0 = open to everyone" — matching
    # roles.twitch_subscriber's documented default in config.yaml.
    subscriber_role_id = bot.config.roles.twitch_subscriber

    async def twitch_subscriber_check(interaction: discord.Interaction) -> bool:
        if subscriber_role_id == 0 or any(r.id == subscriber_role_id for r in interaction.user.roles):
            return True
        raise app_commands.MissingRole(subscriber_role_id)

    for cmd in cog.__cog_app_commands__:
        if cmd.name == "link-twitch":
            cmd.add_check(twitch_subscriber_check)

    await bot.add_cog(cog)
