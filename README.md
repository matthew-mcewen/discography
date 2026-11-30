# Discography

Automated Discord bot for running a weekly screenshot competition. Community members post screenshots in a designated channel; the bot reposts them as voting embeds, counts 🏆 reactions, and announces winners every Monday with a points system.

---

## Requirements

- Python 3.11+
- PostgreSQL 14+

---

## Setup

### 1. Clone and install dependencies

```bash
pip install -r requirements.txt
```

### 2. Create a Discord application and bot

1. Go to [discord.com/developers/applications](https://discord.com/developers/applications) and create a new application.
2. Under **Bot**, click **Add Bot**. Copy the token.
3. Enable the following **Privileged Gateway Intents**: `SERVER MEMBERS INTENT` and `MESSAGE CONTENT INTENT`.
4. Under **OAuth2 → URL Generator**, select scopes `bot` and `applications.commands`. Under Bot Permissions, select at minimum:
   - Read Messages / View Channels
   - Send Messages
   - Manage Messages (to delete invalid posts and clear reactions)
   - Add Reactions
   - Embed Links
   - Manage Messages
   - Read Message History
   - Mention Everyone (for role pings)
   - Pin Messages
5. Use the generated URL to invite the bot to your server.

### 3. Configure environment variables

Copy `.env.example` to `.env` and fill in your values:

```
DISCORD_TOKEN=your_bot_token_here
DATABASE_URL=postgresql://user:password@localhost:5432/discography
```

To enable Twitch watch-streak tracking (see [Twitch watch-streak integration](#twitch-watch-streak-integration) below), also add:

```
TWITCH_CLIENT_ID=your_twitch_app_client_id
TWITCH_CLIENT_SECRET=your_twitch_app_client_secret
TWITCH_CHAT_REFRESH_TOKEN=printed_by_scripts/twitch_auth.py
```

### 4. Configure the bot

Edit `config.yaml` and replace the `0` placeholders with real IDs:

```yaml
channels:
  submissions: 123456789     # Channel where members post screenshots
  announcements: 123456789   # Channel where weekly results are posted
  bot_commands: 123456789    # Channel where users can run !points etc.
  leaderboard: 123456789     # Channel where the live leaderboard embed lives

roles:
  notification: 123456789    # Role pinged on winner announcements
  dry_run_admin: 123456789   # Role that can use /dryrun-* commands

points:
  name: "Points"             # What your community calls the currency
  emoji: "⭐"               # Unicode emoji or <:customname:ID> for a custom emote

competition:
  mode: dedicated             # "dedicated" or "basic" — see "Competition modes" below
```

To enable reaction roles, also set:

```yaml
channels:
  reaction_roles: 123456789      # Channel where the reaction-roles panel embed lives

roles:
  reaction_role_admin: 123456789 # Role that can use /reactionrole-* commands
```

To enable Twitch watch-streak tracking, also set:

```yaml
roles:
  twitch_subscriber: 123456789   # Role required to use /link-twitch (0 = open to everyone)

twitch:
  channel_login: "your_twitch_channel"   # Broadcaster whose watch-streak notifications are tracked
  streak_points: 25                      # BasicMiles awarded per watch-streak increase
```

To find IDs: enable Developer Mode in Discord settings, then right-click any channel/role and choose **Copy ID**.

### 5. Create the database

```bash
createdb discography
```

The bot runs schema migrations automatically on startup — no manual SQL needed.

### 6. Run the bot

```bash
python main.py
```

---

## How It Works

### Competition modes

Set `competition.mode` in `config.yaml` to control how the submissions channel behaves. Voting, counting, the leaderboard, weekly announcements, and points are identical in both modes — only how a post becomes a voting target changes.

- **`dedicated`** (default) — for servers with a channel used solely for submissions. Invalid posts are rejected, valid posts are deleted and reposted as a clean voting embed, and only 🏆 reactions are allowed to remain on it.
- **`basic`** — for smaller servers, or where the submissions channel is also used for general chat. The bot leaves the original message in place and simply adds a 🏆 reaction to it. Other reactions are left untouched, and messages with zero or multiple images are silently ignored (not deleted).

Changing `competition.mode` requires a bot restart.

### Submission channel

**Dedicated mode:**

- Any message posted in the submissions channel that does **not** contain exactly one image is automatically deleted. The author receives a temporary explanation.
- Valid posts are deleted and reposted as a clean embed by the bot with a 🏆 reaction. This embed is the voting target.
- Only 🏆 reactions are allowed; the bot removes any others in real time.

**Basic mode:**

- Messages with exactly one image get a 🏆 reaction added directly — the original message is the voting target.
- Messages with zero or multiple images are left alone (no reaction, no deletion, no entry).
- Other reactions on the message are left untouched.

### Voting

- Every 10 minutes the bot counts the 🏆 reactions on each active submission and updates the database.
- The live leaderboard embed in the leaderboard channel is updated after each count.

### Weekly cycle

| Time | Event |
|------|-------|
| Monday 00:00 UTC | New submission period opens |
| Ongoing | Members post screenshots; votes accumulate |
| Sunday 23:59 UTC | Submission period closes |
| Monday 07:00 UTC | Winners announced in the announcements channel; points awarded |

### Points

- 🥇 1st place: **1000** points
- 🥈 2nd place: **500** points
- 🥉 3rd place: **250** points
- All submitters also receive points equal to their net 🏆 count (total minus the bot's own reaction).

---

## Commands

### Member commands

| Command | Description |
|---------|-------------|
| `/points` | Check your own points balance (ephemeral — only you see the response) |
| `!points` | Same as above, as a prefix command |
| `/leaderboard` | View the current week's top 10 standings (ephemeral) |
| `/link-twitch [username]` | Link your Twitch account so watch-streak increases on the tracked channel earn you BasicMiles (ephemeral; may require a role — see [Twitch watch-streak integration](#twitch-watch-streak-integration)) |

### Admin commands

Require the role set as `dry_run_admin` in `config.yaml`.

| Command | Description |
|---------|-------------|
| `/dryrun-count` | Fetch live 🏆 counts for all active submissions and display a preview — no database writes |
| `/dryrun-announce` | Preview exactly what the winner announcement would say and who would receive how many points — nothing is posted and no points are awarded |
| `/dryrun-leaderboard` | Preview the leaderboard embed as it would appear right now — does not update the pinned message |
| `/force-announce` | Immediately run the winner announcement for the most recently ended period. Use this if the bot was offline at Monday 07:00 UTC and missed the scheduled window |

### Reaction roles admin commands

Require the role set as `reaction_role_admin` in `config.yaml`.

| Command | Description |
|---------|-------------|
| `/reactionrole-add [role] [emoji]` | Add a new reaction role pairing, or change the emoji for an existing one |
| `/reactionrole-remove [role]` | Remove a reaction role pairing |
| `/reactionrole-list` | List all configured reaction role pairings |

### Submission channel behaviour (automatic, not commands)

**`dedicated` mode:**

| Action | Bot response |
|--------|-------------|
| Post with exactly one image | Original deleted; image reposted as a voting embed with 🏆 |
| Post with no image | Deleted; author notified with a temporary message |
| Post with multiple images | Deleted; author notified with a temporary message |
| Add a non-🏆 reaction to an embed | Reaction removed immediately |

**`basic` mode:**

| Action | Bot response |
|--------|-------------|
| Post with exactly one image | 🏆 reaction added directly to the original message |
| Post with no image, or multiple images | Ignored — left as a normal message |
| Add a non-🏆 reaction to a submission | Left alone |

### Reaction roles

- Admins (the `reaction_role_admin` role) configure role↔emoji pairs with `/reactionrole-add`, `/reactionrole-remove`, and `/reactionrole-list`.
- As soon as at least one pair is configured, the bot posts (or updates) a panel embed in the `reaction_roles` channel listing every pair, and reacts to it with each configured emoji so members can just click.
- Reacting to the panel with a configured emoji grants the paired role; removing the reaction removes the role.
- Removing the last pair deletes the panel embed; it's reposted automatically the next time a pair is added.

### Twitch watch-streak integration

Members who watch the community's Twitch channel can earn BasicMiles automatically whenever Twitch reports their **watch streak** (Twitch's own "N reached a Y-broadcast watch streak!" chat notification) going up. This is entirely event-driven — the bot listens for Twitch's own notification rather than computing streaks itself.

**One-time setup (done once, by the broadcaster or a moderator of the tracked channel):**

1. Register a Twitch application at the [Twitch developer console](https://dev.twitch.tv/console/apps) and add `http://localhost:17563` as an OAuth Redirect URL. Put its client ID/secret in `.env` as `TWITCH_CLIENT_ID`/`TWITCH_CLIENT_SECRET`.
2. Run `python scripts/twitch_auth.py` locally. It opens a browser to Twitch's authorization page — sign in as the broadcaster or a moderator of the channel you want tracked and approve. The script prints a `TWITCH_CHAT_REFRESH_TOKEN` value; paste it into `.env`.
3. Set `twitch.channel_login` in `config.yaml` to that channel's login.
4. Restart the bot. On startup it opens a persistent EventSub WebSocket connection and subscribes to that channel's chat notifications — check the logs for confirmation.

**Member self-registration:** since Discord doesn't expose a member's linked Twitch account to bots, members link themselves with `/link-twitch <username>`. If `roles.twitch_subscriber` is set in `config.yaml`, only members with that role can use the command (0 = open to everyone).

**Awards:** every time a linked member's watch streak increases, they receive a flat `twitch.streak_points` BasicMiles and an announcement is posted in the `bot_commands` channel.

If `twitch.channel_login` is left blank, the whole integration is disabled — `/link-twitch` responds that it isn't configured, and no EventSub connection is opened.

---

## Stale period recovery

If the bot was offline at Monday 07:00 UTC and missed the announcement window, it will log a warning on startup. Use `/dryrun-announce` to preview what would be announced, then `/force-announce` to post results and open the next period.

---

## Development tips

- For faster slash command propagation during development, sync to a specific guild instead of globally. In `main.py`, change `await self.tree.sync()` to `await self.tree.sync(guild=discord.Object(id=YOUR_GUILD_ID))`.
- Logs are written to stdout in the format `timestamp [LEVEL] module: message`.
