from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class ChannelConfig:
    submissions: int
    announcements: int
    bot_commands: int
    leaderboard: int
    reaction_roles: int = 0
    guess_output: int = 0


@dataclass(frozen=True)
class RoleConfig:
    notification: int
    dry_run_admin: int
    point_awarder: int = 0
    predict_starter: int = 0
    reaction_role_admin: int = 0
    guess_judge: int = 0
    landing_rate_outcome: int = 0
    twitch_subscriber: int = 0


@dataclass(frozen=True)
class PointsConfig:
    name: str
    emoji: str


@dataclass(frozen=True)
class PointMultiplier:
    role: int
    multiplier: float


@dataclass(frozen=True)
class CoinflipConfig:
    max_daily_flips: int = 5


@dataclass(frozen=True)
class PredictionsConfig:
    # Virtual liquidity seeded on each outcome when computing dynamic odds.
    # Higher values make odds move more slowly as bets come in; with empty
    # pools both sides start at decimal odds of 2.0. Must be > 0.
    seed_liquidity: float = 100.0


@dataclass(frozen=True)
class TwitchConfig:
    # Broadcaster login whose chat "watch streak" notifications are tracked.
    # Empty string disables the feature entirely.
    channel_login: str = ""
    # Flat BasicMiles awarded each time a linked member's watch streak increases.
    streak_points: int = 25


@dataclass(frozen=True)
class GeonamesConfig:
    enabled: bool = False
    # Channel ID where the GeoNames place-chain game runs (0 = disabled).
    channel_id: int = 0
    # Base BasicMiles awarded for a valid place. Each player's rate compounds
    # by +growth_rate for every consecutive valid place *they* play, and
    # resets to this base the moment they submit an invalid one.
    base_points: int = 10
    growth_rate: float = 0.5
    # A place can't be reused until it has fallen out of the last N accepted plays.
    recent_window: int = 12
    # A player can't play twice in a row unless this many minutes have passed
    # since their own last valid play. Cleared instantly once anyone else plays.
    cooldown_minutes: int = 45
    # A player's escalating rate lazily resets to base once this long has
    # passed since their last valid play (checked on their next play).
    inactivity_reset_hours: int = 24
    # How often the recurring leaderboard summary posts to the game channel.
    leaderboard_interval_hours: int = 24


@dataclass(frozen=True)
class CompetitionConfig:
    # "dedicated" — full feature set: invalid posts are rejected, valid posts are
    #               deleted and reposted as a voting embed, only the vote emote
    #               is allowed to remain on it.
    # "basic"     — lightweight mode for smaller servers: the vote emote is added
    #               directly to single-image posts in the submissions channel.
    #               The original message and any other reactions are left alone.
    mode: str = "dedicated"


@dataclass(frozen=True)
class BotConfig:
    channels: ChannelConfig
    roles: RoleConfig
    points: PointsConfig
    multiply_points: tuple[PointMultiplier, ...] = ()
    coinflip: CoinflipConfig = field(default_factory=CoinflipConfig)
    predictions: PredictionsConfig = field(default_factory=PredictionsConfig)
    competition: CompetitionConfig = field(default_factory=CompetitionConfig)
    twitch: TwitchConfig = field(default_factory=TwitchConfig)
    geonames: GeonamesConfig = field(default_factory=GeonamesConfig)


def load_config(path: str = "config.yaml") -> BotConfig:
    with open(Path(path), "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    required = {
        "channels": ["submissions", "announcements", "bot_commands", "leaderboard"],
        "roles": ["notification", "dry_run_admin"],
        "points": ["name", "emoji"],
    }
    for section, keys in required.items():
        if section not in data:
            raise ValueError(f"config.yaml missing section: '{section}'")
        for key in keys:
            if key not in data[section]:
                raise ValueError(f"config.yaml missing '{section}.{key}'")

    multiply_points = tuple(
        PointMultiplier(role=int(m["role"]), multiplier=float(m["multiplier"]))
        for m in data.get("multiplyPoints", [])
    )

    coinflip_data = data.get("coinflip", {})
    coinflip = CoinflipConfig(
        max_daily_flips=int(coinflip_data.get("max_daily_flips", 5)),
    )

    predictions_data = data.get("predictions", {})
    seed_liquidity = float(predictions_data.get("seed_liquidity", 100.0))
    if seed_liquidity <= 0:
        raise ValueError("config.yaml 'predictions.seed_liquidity' must be > 0")
    predictions = PredictionsConfig(seed_liquidity=seed_liquidity)

    competition_data = data.get("competition", {})
    mode = str(competition_data.get("mode", "dedicated"))
    if mode not in ("dedicated", "basic"):
        raise ValueError("config.yaml 'competition.mode' must be 'dedicated' or 'basic'")
    competition = CompetitionConfig(mode=mode)

    twitch_data = data.get("twitch", {})
    twitch = TwitchConfig(
        channel_login=str(twitch_data.get("channel_login", "")),
        streak_points=int(twitch_data.get("streak_points", 25)),
    )

    geonames_data = data.get("geonames", {})
    geonames = GeonamesConfig(
        enabled=bool(geonames_data.get("enabled", False)),
        channel_id=int(geonames_data.get("channel_id", 0)),
        base_points=int(geonames_data.get("base_points", 10)),
        growth_rate=float(geonames_data.get("growth_rate", 0.5)),
        recent_window=int(geonames_data.get("recent_window", 12)),
        cooldown_minutes=int(geonames_data.get("cooldown_minutes", 45)),
        inactivity_reset_hours=int(geonames_data.get("inactivity_reset_hours", 24)),
        leaderboard_interval_hours=int(geonames_data.get("leaderboard_interval_hours", 24)),
    )

    roles_data = data["roles"]
    roles = RoleConfig(
        notification=roles_data["notification"],
        dry_run_admin=roles_data["dry_run_admin"],
        point_awarder=roles_data.get("point_awarder", 0),
        predict_starter=roles_data.get("predict_starter", 0),
        reaction_role_admin=roles_data.get("reaction_role_admin", 0),
        guess_judge=roles_data.get("guess_judge", 0),
        landing_rate_outcome=roles_data.get("landing_rate_outcome", 0),
        twitch_subscriber=roles_data.get("twitch_subscriber", 0),
    )

    return BotConfig(
        channels=ChannelConfig(**data["channels"]),
        roles=roles,
        points=PointsConfig(**data["points"]),
        multiply_points=multiply_points,
        coinflip=coinflip,
        predictions=predictions,
        competition=competition,
        twitch=twitch,
        geonames=geonames,
    )
