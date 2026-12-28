# seerr-live-status

**One Telegram or Discord message per [Seerr](https://github.com/seerr-team/seerr) request that updates itself, from "Requested" to "Ready on Plex", Jellyfin or Emby.**

![Three Telegram chats: a TV season at 58%, a movie that is ready on Plex, and a movie that is not out yet](docs/cards.png)

The same cards on Discord:

![A Discord channel with a TV season at 58% and a movie that is ready on Plex, followed by a message linking to its card](docs/discord.png)

Seerr's own notifications tell you a request was approved, then nothing until it is available. This fills the gap with a live card: what was found, how far along it is, and when it will be done.

<img src="docs/live.gif" alt="A card updating from looking for a version, through downloading, to ready on Plex" width="330" align="right">

## What you get

- **Live progress.** Percent, time left, size and speed, updated about every 12 seconds.
- **A timeline.** When it was requested, found, downloaded and ready.
- **Plain language.** "Found a 1080p version", not "WEBDL-1080p".
- **Quiet by design.** New cards arrive silently and edits never notify anyone. You get one short message when a title is ready, or when it needs help. A season that is still airing gets one when it starts and one when it is complete, not one per episode.
- **Honest about waiting.** It says when a title is not out yet, when nothing has been found, and when Radarr or Sonarr is waiting for higher quality, with about when the download will start.
- **Problems go to you.** Give it an [admin chat](#admin-chat) and your friends never see a failed import or its error text.
- **One card per TV request**, with a count such as "4 of 8 aired episodes ready".
- **Fits a phone.** Everyday lines are kept short enough not to wrap.

This is an independent project, not affiliated with Seerr.

<br clear="right">

## What the card can say

| | |
|---|---|
| 🔎 Looking for a good version | Approved, and Radarr or Sonarr is searching |
| 🔎 Nothing to download yet | No release after 10 minutes. It keeps watching |
| 🚧 Not out yet | With the home release date, or "Still in theaters" |
| ⏸️ It's out, but Radarr isn't looking for it yet | Radarr's data can lag a day or more on new titles, and it does not search until it has a release date. Pick a version with Radarr's interactive search to get it sooner |
| ⏳ Waiting for higher quality | A release was found, but a delay profile in Radarr or Sonarr holds it back. Shows about when the download starts |
| ⏳ Next in line to download | Waiting in the download queue |
| ⬇️ ▰▰▰▰▰▱▱▱▱▱ 58% | Downloading |
| 🐢 The download is stuck | No sources, usually a torrent |
| ❌ That download failed | Stays on the timeline while another version is found |
| 📦 Unpacking, 📥 Adding it to Plex, 📺 Waiting for Plex | The last steps |
| ⚠️ Someone needs to add it by hand | The import is blocked. The reason is shown, and a reply is sent |
| ⚠️ Someone needs to retry this request in Seerr | It could not be sent to Radarr or Sonarr. A reply is sent |
| 🔧 Waiting on the server owner | Shown in place of those two when an [admin chat](#admin-chat) is set up |
| 🍿 Ready on Plex | With how long it took, unless it was requested before its release |
| 🍿 First 2 episodes on Plex | The season is still airing. With the next air date, and the finale's once Sonarr knows it. A new message says when the season is complete |
| 🚫 Declined, 🗑️ Removed | The request was declined, or it or its title was deleted |

## What works

| | |
|---|---|
| Chat | Telegram, and Discord through a webhook. Both tested |
| Request manager | Seerr. Overseerr and Jellyseerr have a similar API but are untested |
| Media server | Plex, tested. Jellyfin, confirmed by a user. Emby has only been tested with simulated data. Both use Seerr's own availability check, so "ready" can come up to about 5 minutes after the import |
| Usenet | SABnzbd, with live percent, speed and unpacking |
| Everything else | Any download client in Radarr or Sonarr, torrents included. Progress comes from their queue, which refreshes about once a minute. qBittorrent with Radarr is confirmed by a user, the rest tested with simulated data |
| 4K servers | Separate 4K Radarr and Sonarr servers, tested with simulated data |

If you run one of the simulated setups, an issue saying whether it worked is very welcome.

## Install

You need Docker, and Telegram or Discord already set up in Seerr (Settings > Notifications).

1. Download `compose.yaml` and `.env.example`, and rename the second one to `.env`.
2. Fill in `SEERR_URL` and `SEERR_API_KEY`. The Telegram, Discord, Radarr and Sonarr settings are read from Seerr. If both chat apps are set up there, only Telegram is used until you set `CHANNELS=telegram,discord`.
3. See what it would show. This prints a card for each open request and sends nothing:

   ```sh
   docker compose run --rm seerr-live-status --dry-run
   ```

4. Post a test card in your channel. It walks through every step, then deletes itself:

   ```sh
   docker compose run --rm seerr-live-status --demo 5
   ```

5. Start it:

   ```sh
   docker compose up -d
   ```

6. In Seerr's settings for that chat app, untick these types so nothing is announced twice: Request Approved, Request Automatically Approved, Request Available and Request Processing Failed. Tick them again if you ever stop using this.

Requests that were already open when you install it stay quiet until something happens to them.

To update later, run `docker compose pull` and then `docker compose up -d`. The [release notes](https://github.com/arashvakil/seerr-live-status/releases) say what changed.

## Settings

| Variable | |
|---|---|
| `SEERR_URL`, `SEERR_API_KEY` | Required |
| `SABNZBD_URL`, `SABNZBD_API_KEY` | Live progress from SABnzbd |
| `PLEX_TOKEN` | Check Plex directly instead of waiting for Seerr's next scan, usually up to 5 minutes. [How to find it](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/) |
| `RADARR_URL`, `SONARR_URL`, `PLEX_URL` | Use these when the address saved in Seerr cannot be reached from this container, such as `localhost`. The Radarr and Sonarr ones apply to the default non-4K server |
| `CHANNELS` | `telegram`, `discord` or `telegram,discord`. If not set: Telegram when it is set up, otherwise Discord |
| `DISCORD_WEBHOOK_URL`, `DISCORD_THREAD_ID` | Use a different webhook or thread from Seerr's. Setting the URL turns Discord on, unless `CHANNELS` leaves it out |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_THREAD_ID` | Use a different bot, chat or topic from Seerr's |
| `ADMIN_TELEGRAM_CHAT_ID`, `ADMIN_TELEGRAM_THREAD_ID`, `ADMIN_DISCORD_WEBHOOK_URL`, `ADMIN_DISCORD_THREAD_ID` | Send problems to a separate [admin chat](#admin-chat) |
| `TZ`, `CLOCK` | Time zone for the times on each card, such as `Europe/London`. UTC if not set. `CLOCK=24` shows 24-hour times |
| `SHOW_REQUESTER` | Set to `false` to leave names off the cards |

## Admin chat

<img src="docs/admin.png" alt="Two Telegram chats: the shared one says it is waiting on the server owner, and the admin's own chat has the reason" width="560">

Some problems can only be fixed by whoever runs the server: a download that has to be added by hand, or a request that could not be sent to Radarr or Sonarr. To keep those out of a shared chat, give them their own place:

- **Telegram:** set `ADMIN_TELEGRAM_CHAT_ID`. For a private chat, send your bot a message first, because Telegram does not let a bot write to you before that. To use a topic in the shared group instead, set only `ADMIN_TELEGRAM_THREAD_ID`.
- **Discord:** set `ADMIN_DISCORD_WEBHOOK_URL` to a webhook in a private channel.

The admin chat then gets the message with the details, and the shared card only says "Waiting on the server owner". Everything else stays the same. If one of these settings is wrong, the bot stops and the log says why, so that a typo cannot send those problems to everyone. The `--demo` command also posts a test message to the admin chat.

## Good to know

- **Read-only.** It never changes anything in Seerr, Radarr, Sonarr, SABnzbd or Plex, and opens no ports.
- **Your keys.** A Seerr API key gives full admin access, so treat `.env` like a password. Keys are never logged.
- **Telegram limits.** Telegram allows about 20 messages or edits a minute in one chat. Progress edits slow down when many downloads run at once, so stage changes still get through.
- **Discord limits.** Discord restricts edits to messages more than an hour old. When a long download reaches that limit, the card is replaced by a new one, without a notification.
- **Both at once.** If one app is down, the other carries on. The one that was down catches up when it returns.
- **State.** The `/data` volume remembers which message belongs to which request. Without it, open requests go back to staying quiet until they move.
- **Health.** The container reports unhealthy when nothing has succeeded for 5 minutes. `docker logs seerr-live-status` names the service it cannot reach.

## Development

One file, Python standard library only.

```sh
python3 -m unittest discover -s tests
```

The images above use the bot's real card text with invented films. After changing the wording, rebuild them with `python3 docs/make_screenshots.py` (needs Google Chrome and ffmpeg).

## License

MIT
