# seerr-live-status

One Telegram message per [Seerr](https://github.com/seerr-team/seerr) request, updated in place while it downloads.

Seerr's Telegram notifications tell you a request was approved, then nothing until it is available. This fills the gap:

```
Dune: Part Two (2024)

🙋 Requested by Sam · 7:42 PM
🔎 Found a 1080p version (8.4 GB) · 7:43 PM

▰▰▰▰▰▰▱▱▱▱ 62%
Downloading now, about 3 min left, 41 MB/s

This message updates live
```

The same message moves through unpacking and importing to **Ready on Plex** and keeps a short timeline of when each step happened. Telegram does not notify anyone about edits, so a short reply is sent when a title is ready, or when it needs your help.

It also covers the quieter cases:

- not released yet, with the home release date when one is known
- already out, but Radarr is not searching because it has no release date yet
- no release found
- a stalled or failed download
- an import that needs a manual look, with the reason
- TV requests as one card, with a count such as "4 of 8 aired episodes ready"

This is an independent project, not affiliated with Seerr.

## What works

| | |
|---|---|
| Request manager | Seerr. Overseerr and Jellyseerr have a similar API but are untested |
| Media server | Plex, tested. Jellyfin and Emby use Seerr's own availability check and have only been tested with simulated data |
| Usenet | SABnzbd, with live percent, speed and unpacking |
| Everything else | Any download client in Radarr or Sonarr, torrents included. Progress comes from their queue, which refreshes about once a minute. Tested with simulated data |
| 4K servers | Separate 4K Radarr and Sonarr servers, tested with simulated data |

If you run one of the simulated setups, an issue saying whether it worked is very welcome.

## Install

You need Docker, and Telegram already set up in Seerr (Settings > Notifications > Telegram).

1. Download `compose.yaml` and `.env.example`, and rename the second one to `.env`.
2. Fill in `SEERR_URL` and `SEERR_API_KEY`. The Telegram, Radarr and Sonarr settings are read from Seerr.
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

6. In Seerr's Telegram settings, untick these types so nothing is announced twice: Request Approved, Request Automatically Approved, Request Available and Request Processing Failed. Tick them again if you ever stop using this.

Requests that were already open when you install it stay quiet until something happens to them.

## Settings

| Variable | |
|---|---|
| `SEERR_URL`, `SEERR_API_KEY` | Required |
| `SABNZBD_URL`, `SABNZBD_API_KEY` | Live progress from SABnzbd |
| `PLEX_TOKEN` | Check Plex directly instead of waiting for Seerr's next scan, usually up to 5 minutes. [How to find it](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/) |
| `RADARR_URL`, `SONARR_URL`, `PLEX_URL` | Use these when the address saved in Seerr cannot be reached from this container, such as `localhost`. The Radarr and Sonarr ones apply to the default non-4K server |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_THREAD_ID` | Use a different bot, chat or topic from Seerr's |
| `TZ`, `CLOCK` | Time zone for the times on each card, such as `Europe/London`. UTC if not set. `CLOCK=24` shows 24-hour times |
| `SHOW_REQUESTER` | Set to `false` to leave names off the cards |

## Good to know

- **Read-only.** It never changes anything in Seerr, Radarr, Sonarr, SABnzbd or Plex, and opens no ports.
- **Your keys.** A Seerr API key gives full admin access, so treat `.env` like a password. Keys are never logged.
- **Telegram limits.** Telegram allows about 20 messages or edits a minute in one chat. Progress edits slow down when many downloads run at once, so stage changes still get through.
- **State.** The `/data` volume remembers which message belongs to which request. Without it, open requests go back to staying quiet until they move.
- **Health.** The container reports unhealthy when nothing has succeeded for 5 minutes. `docker logs seerr-live-status` names the service it cannot reach.

## Development

One file, Python standard library only.

```sh
python3 -m unittest discover -s tests
```

## License

MIT
