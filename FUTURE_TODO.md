# Future TODOs

## Cross-platform play (Twitch / YouTube / Discord)

Allow place submissions to flow between Twitch, YouTube, and Discord so a single game session isn't siloed to one platform's chat.

- A play made on any avenue (Twitch chat, YouTube chat, Discord `/place`, and any future avenue) gets queued and broadcast to the others.
- Each avenue announces the play in its own native style, attributing the source platform, e.g. on Discord:
  `Someone from Twitch played: **{place}**. Next place must start with **{capital_letter}**. Play with /place.`
- Twitch/YouTube chat equivalents would use a plain-text form of the same message (no markdown bold), attributing the source avenue similarly.
- The bot/server backing this needs a shared queue that accepts plays from any avenue and dispatches them to all others gracefully — i.e. one avenue being slow/down/rate-limited shouldn't block or drop plays from the others.
- Needs to interoperate with whatever place-name validation/state (current place, next required letter, leaderboard) already governs the game, so cross-posted plays are validated the same way as native ones.
