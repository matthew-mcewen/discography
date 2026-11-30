from __future__ import annotations

import logging
from typing import Awaitable, Callable

from twitchAPI.eventsub.websocket import EventSubWebsocket
from twitchAPI.oauth import refresh_access_token
from twitchAPI.twitch import Twitch
from twitchAPI.type import AuthScope

logger = logging.getLogger(__name__)

WATCH_STREAK_NOTICE_TYPE = "watch_streak"

WatchStreakCallback = Callable[[dict], Awaitable[None]]


class TwitchClient:
    """
    Thin wrapper around pyTwitchAPI for the one thing this bot needs: resolve
    a Twitch login to a user id (for /link-twitch), and listen for "watch
    streak" chat notifications on one broadcaster's channel via the EventSub
    WebSocket transport (no public webhook endpoint required).

    NOTE: this module was written against pyTwitchAPI's documented API
    surface (Twitch, EventSubWebsocket, listen_channel_chat_notification,
    refresh_access_token) but the exact shape of the "watch_streak" chat
    notification payload was NOT confirmed against a live event at the time
    this was written — see the getattr-based defensive access in
    ``_handle_notification`` below. Verify field access against a real or
    Twitch CLI-simulated event before relying on this in production, per the
    plan's open verification items.
    """

    def __init__(self, client_id: str, client_secret: str, chat_refresh_token: str) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._chat_refresh_token = chat_refresh_token
        self.twitch: Twitch | None = None
        self.eventsub: EventSubWebsocket | None = None
        self._chat_user_id: str | None = None

    async def start(self) -> None:
        """Authenticate the app + chat-reader user, and open the EventSub
        WebSocket connection. Call once before subscribe_watch_streak()."""
        self.twitch = await Twitch(self._client_id, self._client_secret)

        access_token, refresh_token = await refresh_access_token(
            self._chat_refresh_token, self._client_id, self._client_secret
        )
        if refresh_token != self._chat_refresh_token:
            logger.warning(
                "Twitch rotated the chat refresh token on use. Update "
                "TWITCH_CHAT_REFRESH_TOKEN in .env with the new value (or "
                "re-run scripts/twitch_auth.py) before the next restart, or "
                "the connection will fail to re-authenticate."
            )
        await self.twitch.set_user_authentication(
            access_token, [AuthScope.USER_READ_CHAT], refresh_token
        )

        # With a user access token and no ids/logins, Twitch's Get Users
        # endpoint returns the token's own account — this is the user we
        # read chat as (the broadcaster or a moderator of the channel).
        me = None
        async for user in self.twitch.get_users():
            me = user
            break
        if me is None:
            raise RuntimeError(
                "Could not resolve the Twitch account behind TWITCH_CHAT_REFRESH_TOKEN."
            )
        self._chat_user_id = me.id

        self.eventsub = EventSubWebsocket(self.twitch)
        self.eventsub.start()

    async def stop(self) -> None:
        if self.eventsub is not None:
            await self.eventsub.stop()
        if self.twitch is not None:
            await self.twitch.close()

    async def get_user_id_by_login(self, login: str) -> tuple[str, str] | None:
        """Resolve a Twitch login to (user_id, canonical_login) via Helix
        Get Users (app access token — no user auth required)."""
        if self.twitch is None:
            raise RuntimeError("TwitchClient.start() must be called first.")
        async for user in self.twitch.get_users(logins=[login]):
            return user.id, user.login
        return None

    async def subscribe_watch_streak(
        self,
        broadcaster_login: str,
        on_watch_streak: WatchStreakCallback,
    ) -> None:
        """Subscribe to channel.chat.notification for broadcaster_login and
        invoke on_watch_streak(event_dict) for every watch_streak notice.

        event_dict = {
            "event_message_id": str,  # dedupe key, from the EventSub envelope
            "twitch_user_id": str,    # the viewer who hit the streak milestone
            "twitch_login": str,
            "streak_count": int,
        }
        """
        if self.twitch is None or self.eventsub is None or self._chat_user_id is None:
            raise RuntimeError("TwitchClient.start() must be called first.")

        broadcaster = await self.get_user_id_by_login(broadcaster_login)
        if broadcaster is None:
            raise ValueError(f"Twitch channel '{broadcaster_login}' not found.")
        broadcaster_id, _ = broadcaster

        await self.eventsub.listen_channel_chat_notification(
            broadcaster_id, self._chat_user_id, self._wrap_handler(on_watch_streak)
        )

    def _wrap_handler(self, on_watch_streak: WatchStreakCallback):
        async def _handle(notification) -> None:
            data = notification.event
            if getattr(data, "notice_type", None) != WATCH_STREAK_NOTICE_TYPE:
                return

            watch_streak = getattr(data, "watch_streak", None)
            streak_count = getattr(watch_streak, "streak_count", None) if watch_streak else None
            if streak_count is None:
                logger.warning(
                    "watch_streak notification missing streak_count; skipping: %r", data
                )
                return

            try:
                event_message_id = notification.metadata.message_id
            except AttributeError:
                logger.warning("watch_streak notification missing envelope message_id; skipping.")
                return

            await on_watch_streak(
                {
                    "event_message_id": event_message_id,
                    "twitch_user_id": data.chatter_user_id,
                    "twitch_login": data.chatter_user_login,
                    "streak_count": streak_count,
                }
            )

        return _handle
