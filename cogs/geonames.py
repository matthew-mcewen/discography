from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands
from unidecode import unidecode

import db.database as db
from utils import wikidata_client
from utils.config import BotConfig
from utils.wikidata_client import WikidataLookupError

if TYPE_CHECKING:
    from main import DiscographyBot

logger = logging.getLogger(__name__)

POSITION_EMOJIS = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]

# How long a cached Wikidata lookup is trusted before we'd consider
# re-verifying it. Set generously since place facts rarely change.
CACHE_FRESHNESS_DAYS = 30

# bot_settings keys (generic key/value store already used elsewhere in the bot).
STICKY_MESSAGE_ID_KEY = "geonames_sticky_message_id"
LEADERBOARD_LAST_VIEW_KEY = "geonames_leaderboard_last_view_at"
LEADERBOARD_VIEW_COOLDOWN_MINUTES = 10


def compute_rate(base_points: int, growth_rate: float, consecutive_valid: int) -> int:
    """base_points * (1 + growth_rate) ** consecutive_valid, rounded for display.
    consecutive_valid=0 -> base_points; 1 -> base*1.5; 2 -> base*1.5^2; ..."""
    return round(base_points * (1 + growth_rate) ** consecutive_valid)


def compute_day_streak(last_play_date: date | None, today: date, current_streak: int) -> int:
    """Pure day-streak transition: same UTC day -> unchanged; the immediately
    preceding UTC day -> +1; any other gap (or no prior play) -> reset to 1."""
    if last_play_date == today:
        return current_streak
    if last_play_date == today - timedelta(days=1):
        return current_streak + 1
    return 1


def letters_match(previous_place: str, candidate_place: str) -> bool:
    """Case/accent-insensitive: candidate's first letter == previous's last letter."""
    if not previous_place or not candidate_place:
        return False
    prev_last = unidecode(previous_place).strip()[-1].lower()
    cand_first = unidecode(candidate_place).strip()[0].lower()
    return prev_last == cand_first


def same_first_and_last_letter(place: str) -> bool:
    folded = unidecode(place).strip().lower()
    if not folded:
        return False
    return folded[0] == folded[-1]


class PlaceModal(discord.ui.Modal, title="Play a place"):
    def __init__(self, cog: "GeonamesCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.place_name: discord.ui.TextInput = discord.ui.TextInput(
            label="Place name", placeholder="e.g. Perth", max_length=100,
        )
        self.add_item(self.place_name)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_submission(interaction, str(self.place_name.value))


class GeonamesStickyView(discord.ui.View):
    """Persistent view (static custom_ids, no timeout) re-registered on every
    cog load via bot.add_view so the buttons keep working across restarts."""

    def __init__(self, cog: "GeonamesCog") -> None:
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Play", style=discord.ButtonStyle.primary, custom_id="geonames_play")
    async def play_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        cfg = self.cog.config.geonames
        if not cfg.enabled or not cfg.channel_id:
            await interaction.response.send_message("GeoNames isn't enabled right now.", ephemeral=True)
            return
        if interaction.channel_id != cfg.channel_id:
            await interaction.response.send_message(
                f"This only works in <#{cfg.channel_id}>.", ephemeral=True
            )
            return
        await interaction.response.send_modal(PlaceModal(self.cog))

    @discord.ui.button(label="Leaderboard", style=discord.ButtonStyle.secondary, custom_id="geonames_leaderboard")
    async def leaderboard_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog.view_leaderboard(interaction)


class GeonamesCog(commands.Cog, name="GeonamesCog"):
    def __init__(self, bot: DiscographyBot, config: BotConfig) -> None:
        self.bot = bot
        self.config = config
        self._ready_once = False
        self.sticky_view = GeonamesStickyView(self)
        self._sticky_lock = asyncio.Lock()

    @property
    def _pool(self):
        return self.bot.db_pool

    # ------------------------------------------------------------------
    # Core game loop (shared by /place and the Play-button Modal)
    # ------------------------------------------------------------------

    async def handle_submission(self, interaction: discord.Interaction, raw_text: str) -> None:
        cfg = self.config.geonames
        if not cfg.enabled or not cfg.channel_id:
            await interaction.response.send_message("GeoNames isn't enabled right now.", ephemeral=True)
            return
        if interaction.channel_id != cfg.channel_id:
            await interaction.response.send_message(
                f"This only works in <#{cfg.channel_id}>.", ephemeral=True
            )
            return

        raw_text = raw_text.strip()
        if not raw_text:
            await interaction.response.send_message("Submit an actual place name.", ephemeral=True)
            return

        author = interaction.user

        # Immediate, permanent record of the attempt: "{name} played {text}".
        # No mention/ping — this fires on every attempt, including invalid
        # ones, and shouldn't notify the player each time.
        played_embed = discord.Embed(description=f"Played **{raw_text}**", color=discord.Color.greyple())
        played_embed.set_author(name=author.display_name, icon_url=author.display_avatar.url)
        await interaction.response.send_message(embed=played_embed)
        played_msg = await interaction.original_response()
        status_msg = await played_msg.reply("⏳ Validating...")

        last_entry = await db.get_last_chain_entry(self._pool)

        # 1. Cooldown check first — cheap, no network call, and NOT treated as
        # an invalid-place submission (no streak reset, no DB mutation, and no
        # sticky reposition — only a valid play moves the sticky).
        if last_entry and last_entry["played_by"] == author.id:
            player = await db.get_geonames_player(self._pool, author.id)
            last_play = player["last_valid_play_at"] if player else None
            cooldown = timedelta(minutes=cfg.cooldown_minutes)
            if last_play is None or (datetime.now(timezone.utc) - last_play) < cooldown:
                remaining = "a few"
                if last_play is not None:
                    remaining_td = cooldown - (datetime.now(timezone.utc) - last_play)
                    remaining = max(1, int(remaining_td.total_seconds() // 60))
                await status_msg.edit(
                    content=f"{author.mention} You need to wait for someone else to play "
                    f"(or {remaining} more min) before going again."
                )
                await status_msg.add_reaction("❌")
                return

        # 2. Resolve the submitted text: cache first, then Wikidata on a miss.
        normalized = wikidata_client.normalize(raw_text)
        cached = await db.get_cached_lookup(self._pool, normalized)
        if cached and self._cache_is_fresh(cached["last_verified_at"]):
            is_valid = cached["is_valid"]
            canonical = cached["canonical_name"]
            entity_type = cached["entity_type"]
        else:
            try:
                result = await wikidata_client.validate_place(raw_text)
            except WikidataLookupError:
                logger.warning("Wikidata lookup failed for '%s'", raw_text, exc_info=True)
                await status_msg.edit(
                    content="Place validation is temporarily unavailable — please try again shortly."
                )
                return
            await db.upsert_cached_lookup(
                self._pool, normalized, result.is_valid, result.canonical_name,
                result.entity_type, result.wikidata_qid,
            )
            is_valid = result.is_valid
            canonical = result.canonical_name
            entity_type = result.entity_type

        if not is_valid:
            await self._handle_invalid(status_msg, author)
            return

        # 3. First-letter-must-match-previous-last-letter.
        if last_entry and not letters_match(last_entry["place_name"], canonical):
            await self._handle_invalid(status_msg, author)
            return

        # 4. Same-first-and-last-letter self-ban (e.g. "Australia").
        if same_first_and_last_letter(canonical):
            await self._handle_invalid(status_msg, author)
            return

        # 5. Recent-N dedup.
        recent = await db.get_recent_chain_names(self._pool, cfg.recent_window)
        if wikidata_client.normalize(canonical) in recent:
            await self._handle_invalid(status_msg, author)
            return

        # 6. All checks passed.
        await self._handle_valid(status_msg, author, canonical, entity_type)

    @staticmethod
    def _cache_is_fresh(last_verified_at: datetime) -> bool:
        age = datetime.now(timezone.utc) - last_verified_at
        return age < timedelta(days=CACHE_FRESHNESS_DAYS)

    async def _handle_valid(
        self, status_msg: discord.Message, author, canonical: str, entity_type: str,
    ) -> None:
        cfg = self.config.geonames
        await db.upsert_user(self._pool, author.id, str(author), author.display_name)
        player = await db.get_geonames_player(self._pool, author.id)

        effective_consecutive = player["consecutive_valid"] if player else 0
        if player and player["last_valid_play_at"]:
            inactive_for = datetime.now(timezone.utc) - player["last_valid_play_at"]
            if inactive_for > timedelta(hours=cfg.inactivity_reset_hours):
                effective_consecutive = 0

        points = compute_rate(cfg.base_points, cfg.growth_rate, effective_consecutive)
        new_consecutive = effective_consecutive + 1

        today_utc = datetime.now(timezone.utc).date()
        prior_day = player["last_play_date"] if player else None
        prior_streak = player["day_streak"] if player else 0
        new_day_streak = compute_day_streak(prior_day, today_utc, prior_streak)

        await db.upsert_geonames_player_after_valid_play(
            self._pool, author.id, new_consecutive, points, new_day_streak, today_utc,
        )
        await db.award_points_bulk(self._pool, [(author.id, points)])
        await db.append_chain_entry(
            self._pool, canonical, wikidata_client.normalize(canonical), entity_type,
            author.id, None, points,
        )

        next_letter = unidecode(canonical).strip()[-1].upper()
        await status_msg.edit(
            content=f"Well done, you get {points}. The next place must start with **{next_letter}**"
        )
        await status_msg.add_reaction("✅")
        await self.repost_sticky()

    async def _handle_invalid(self, status_msg: discord.Message, author) -> None:
        player = await db.get_geonames_player(self._pool, author.id)
        was_above_base = bool(player and player["consecutive_valid"] > 0)
        if player:
            await db.reset_geonames_player_streak(self._pool, author.id)

        text = f"{author.mention} That's not an allowed place name."
        if was_above_base:
            text += f" Your reward reset to {self.config.geonames.base_points} points."
        text += " Try again."
        await status_msg.edit(content=text, allowed_mentions=discord.AllowedMentions(users=True))
        await status_msg.add_reaction("❌")

    # ------------------------------------------------------------------
    # Bot self-seeding when the chain is empty
    # ------------------------------------------------------------------

    async def _seed_chain_if_empty(self) -> None:
        if not self.config.geonames.enabled or not self.config.geonames.channel_id:
            return
        last_entry = await db.get_last_chain_entry(self._pool)
        if last_entry is not None:
            return

        name, entity_type = wikidata_client.pick_seed_place()
        await db.append_chain_entry(
            self._pool, name, wikidata_client.normalize(name), entity_type, None, None, 0,
        )

        channel = self.bot.get_channel(self.config.geonames.channel_id)
        if channel is None:
            logger.error("Could not find configured geonames channel %s to seed.", self.config.geonames.channel_id)
            return
        try:
            await channel.send(f"Let's begin! The first place is **{name}**.")
        except (discord.Forbidden, discord.HTTPException):
            logger.error("Failed to post GeoNames seed message to channel %s.", self.config.geonames.channel_id)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if self._ready_once:
            return
        self._ready_once = True
        await self._seed_chain_if_empty()
        await self.repost_sticky()

    # ------------------------------------------------------------------
    # Sticky message (always the channel's last message)
    # ------------------------------------------------------------------

    async def _build_sticky_embed(self) -> discord.Embed:
        last_entry = await db.get_last_chain_entry(self._pool)
        if last_entry:
            place = last_entry["place_name"]
            next_letter = unidecode(place).strip()[-1].upper()
            state = f"Current place: **{place}**. Next place must start with **{next_letter}**."
        else:
            state = "No plays yet — the bot will seed the first place shortly."

        embed = discord.Embed(
            title="🗺️ GeoNames",
            description=(
                "Chain real-world place names! Each place must **start** with the letter "
                "the previous one **ended** with. Use `/place-help` for the full rules.\n\n"
                + state
            ),
            color=discord.Color.teal(),
        )
        return embed

    async def repost_sticky(self) -> None:
        cfg = self.config.geonames
        if not cfg.enabled or not cfg.channel_id:
            return
        channel = self.bot.get_channel(cfg.channel_id)
        if channel is None:
            logger.error("Could not find configured geonames channel %s for the sticky message.", cfg.channel_id)
            return

        # Serialized: without this lock, two calls landing close together
        # (e.g. two plays resolving around the same time) would both read the
        # same old sticky id, both delete it, and both post a fresh one —
        # producing duplicate sticky messages.
        async with self._sticky_lock:
            old_id_str = await db.get_setting(self._pool, STICKY_MESSAGE_ID_KEY)
            if old_id_str:
                try:
                    old_msg = await channel.fetch_message(int(old_id_str))
                    await old_msg.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError):
                    pass

            embed = await self._build_sticky_embed()
            try:
                new_msg = await channel.send(embed=embed, view=self.sticky_view)
            except (discord.Forbidden, discord.HTTPException):
                logger.error("Failed to post GeoNames sticky message to channel %s.", cfg.channel_id)
                return
            await db.set_setting(self._pool, STICKY_MESSAGE_ID_KEY, str(new_msg.id))

    # ------------------------------------------------------------------
    # Leaderboard (button, slash command, and the 24h scheduled post)
    # ------------------------------------------------------------------

    def _build_leaderboard_embed(self, entries: list[dict]) -> discord.Embed:
        lines: list[str] = []
        for i, e in enumerate(entries[:10]):
            emoji = POSITION_EMOJIS[i]
            lines.append(
                f"{emoji} {e['display_name']}: {e['day_streak']} day streak, "
                f"won {e['points_won']} {self.config.points.name}"
            )
        if not lines:
            lines = ["*crickets* 🏏 — nobody has played yet"]

        embed = discord.Embed(
            title="🗺️ GeoNames Leaderboard",
            description="\n".join(lines),
            color=discord.Color.blue(),
        )
        embed.timestamp = discord.utils.utcnow()
        return embed

    async def view_leaderboard(self, interaction: discord.Interaction) -> None:
        """Shared by the Leaderboard button and /place-leaderboard. Posts
        publicly, subject to one server-wide 10-minute cooldown."""
        cfg = self.config.geonames
        if not cfg.enabled or not cfg.channel_id:
            await interaction.response.send_message("GeoNames isn't enabled right now.", ephemeral=True)
            return
        if interaction.channel_id != cfg.channel_id:
            await interaction.response.send_message(
                f"This only works in <#{cfg.channel_id}>.", ephemeral=True
            )
            return

        now = datetime.now(timezone.utc)
        last_view_str = await db.get_setting(self._pool, LEADERBOARD_LAST_VIEW_KEY)
        if last_view_str:
            last_view = datetime.fromisoformat(last_view_str)
            remaining = timedelta(minutes=LEADERBOARD_VIEW_COOLDOWN_MINUTES) - (now - last_view)
            if remaining > timedelta(0):
                minutes = max(1, int(remaining.total_seconds() // 60) + 1)
                await interaction.response.send_message(
                    f"The leaderboard was just posted — try again in about {minutes} min.",
                    ephemeral=True,
                )
                return

        await interaction.response.defer()
        entries = await db.get_geonames_leaderboard(self._pool, limit=10)
        embed = self._build_leaderboard_embed(entries)
        await interaction.followup.send(embed=embed)
        await db.set_setting(self._pool, LEADERBOARD_LAST_VIEW_KEY, now.isoformat())
        await self.repost_sticky()

    async def post_leaderboard_summary(self) -> None:
        """24h scheduled post — independent of the on-demand cooldown above."""
        cfg = self.config.geonames
        if not cfg.enabled or not cfg.channel_id:
            return
        channel = self.bot.get_channel(cfg.channel_id)
        if channel is None:
            logger.error("Could not find configured geonames channel %s for leaderboard.", cfg.channel_id)
            return

        entries = await db.get_geonames_leaderboard(self._pool, limit=10)
        embed = self._build_leaderboard_embed(entries)
        try:
            await channel.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            logger.error("Failed to post GeoNames leaderboard to channel %s.", cfg.channel_id)
            return
        await self.repost_sticky()

    # ------------------------------------------------------------------
    # Slash commands
    # ------------------------------------------------------------------

    @app_commands.command(name="place", description="Play a place in the GeoNames chain")
    @app_commands.describe(name="The place name")
    async def place(self, interaction: discord.Interaction, name: str) -> None:
        await self.handle_submission(interaction, name)

    @app_commands.command(name="place-leaderboard", description="Show the GeoNames leaderboard")
    async def place_leaderboard(self, interaction: discord.Interaction) -> None:
        await self.view_leaderboard(interaction)

    @app_commands.command(
        name="recent-places",
        description="Show the places that can't be reused yet (visible only to you)",
    )
    async def recent_places(self, interaction: discord.Interaction) -> None:
        cfg = self.config.geonames
        names = await db.get_recent_chain_place_names(self._pool, cfg.recent_window)
        if not names:
            await interaction.response.send_message("No places have been played yet.", ephemeral=True)
            return
        lines = [f"{i + 1}. {name}" for i, name in enumerate(names)]
        embed = discord.Embed(
            title="🚫 Recently played",
            description="These can't be reused until they fall off the bottom of this list:\n\n"
            + "\n".join(lines),
            color=discord.Color.orange(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="place-help", description="How the GeoNames place-chain game works")
    async def place_help(self, interaction: discord.Interaction) -> None:
        embed = self._build_help_embed()
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(name="tutorial", description="Step-by-step GeoNames tutorial with a worked example")
    async def tutorial(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="🗺️ GeoNames Tutorial",
            description=(
                "Say the last place was **Perth**. Perth ends in **h**, so the next place "
                "must *start* with **H** — e.g. **Hobart**.\n\n"
                "Hobart ends in **t**, so the next player needs a place starting with **T** — "
                "e.g. **Tokyo**. Tokyo ends in **o**, next needs **O** — e.g. **Oslo**. And so on!\n\n"
                "Use `/place <name>` or click **Play** on the pinned GeoNames message. Each "
                "valid place earns you points, and your own reward rate climbs 50% every time "
                "you play correctly in a row — but it drops straight back to base the moment "
                "you submit something that doesn't qualify. See `/place-help` for the full rules."
            ),
            color=discord.Color.teal(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    def _build_help_embed(self) -> discord.Embed:
        cfg = self.config.geonames
        embed = discord.Embed(
            title="🗺️ GeoNames — How to play",
            description=(
                "Chain real-world place names with `/place <name>`! Each place you submit "
                "must **start** with the letter the previous accepted place **ended** with."
            ),
            color=discord.Color.teal(),
        )
        embed.add_field(
            name="What counts as a place",
            value=(
                "Cities/towns/villages, municipalities/LGAs/counties, states/provinces/regions/"
                "departments/cantons/prefectures, countries, continents, and named macro-regions "
                "(Nordics, Horn of Africa, South East Asia, etc)."
            ),
            inline=False,
        )
        embed.add_field(
            name="What doesn't count",
            value=(
                "Official political name forms (\"Republic of ...\", \"Kingdom of ...\") — use the "
                "short/common name instead. Buildings, addresses, and street names (unless that "
                "name is *also* a real place, e.g. \"Perth Airport\"). Generic phrases (\"my house\")."
            ),
            inline=False,
        )
        embed.add_field(
            name="Banned places",
            value="A place whose first and last letter are the same (e.g. Australia, America).",
            inline=False,
        )
        embed.add_field(
            name="No repeats",
            value=(
                f"A place can't be reused until it's fallen out of the last {cfg.recent_window} plays. "
                "Use `/recent-places` to see that list (visible only to you)."
            ),
            inline=False,
        )
        embed.add_field(
            name="No solo bumping",
            value=(
                f"You can't play twice in a row unless {cfg.cooldown_minutes} minutes have passed "
                "since your own last valid play — but the moment anyone else plays, you're free again."
            ),
            inline=False,
        )
        embed.add_field(
            name="Points",
            value=(
                f"Base reward is {cfg.base_points}. Each consecutive valid place *you* play "
                f"increases your own rate by {int(cfg.growth_rate * 100)}% "
                f"({cfg.base_points} → {compute_rate(cfg.base_points, cfg.growth_rate, 1)} → "
                f"{compute_rate(cfg.base_points, cfg.growth_rate, 2)} → ...). Sending an invalid "
                f"place resets your rate back to {cfg.base_points}, as does "
                f"{cfg.inactivity_reset_hours}h without a valid play."
            ),
            inline=False,
        )
        return embed

    @app_commands.command(name="geonames-reset", description="[Admin] Reset the GeoNames chain.")
    async def geonames_reset(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        await db.reset_chain(self._pool)
        await self._seed_chain_if_empty()
        await self.repost_sticky()
        await interaction.followup.send("GeoNames chain reset.", ephemeral=True)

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
            logger.exception("Unhandled geonames command error: %s", error)
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "An error occurred. Check the bot logs.", ephemeral=True
                )


async def setup(bot: DiscographyBot) -> None:
    cog = GeonamesCog(bot, bot.config)

    admin_role_id = bot.config.roles.dry_run_admin

    async def geonames_admin_check(interaction: discord.Interaction) -> bool:
        if any(r.id == admin_role_id for r in interaction.user.roles):
            return True
        raise app_commands.MissingRole(admin_role_id)

    for cmd in cog.__cog_app_commands__:
        if cmd.name == "geonames-reset":
            cmd.add_check(geonames_admin_check)

    bot.add_view(cog.sticky_view)
    await bot.add_cog(cog)
