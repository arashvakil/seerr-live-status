#!/usr/bin/env python3
"""One live-updating Telegram or Discord message per Seerr request.

Reads Seerr, Radarr and Sonarr (and optionally SABnzbd and Plex), never writes to
them, and edits a card as a request moves from approved to ready.
Standard library only.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

CYCLE_SECONDS = 10
IDLE_POLL_SECONDS = 60          # cards with nothing downloading
IDLE_PER_CYCLE = 4              # old open requests take turns instead of bursting
READ_TIMEOUT = 4                # local services answer in milliseconds
SETTINGS_SECONDS = 300          # how often Seerr's settings are read again
HEALTHY_SECONDS = 300
EDIT_SECONDS = 12               # minimum gap between progress edits of one card
TELEGRAM_PER_MINUTE = 15        # Telegram allows about 20 per chat
DISCORD_PER_MINUTE = 25         # Discord allows about 30 per webhook
RESERVED_FOR_STAGE_CHANGES = 5  # progress ticks may not use the whole allowance
PROBLEM_SECONDS = 180           # import warnings are often transient
NO_RELEASE_SECONDS = 600
GRAB_LOOKUP_SECONDS = 1800      # before Radarr/Sonarr list a new download
SLOW_LIBRARY_SECONDS = 900
REPOST_SECONDS = 6 * 3600       # an old card is far up the channel: post a new one
GIVE_UP_SECONDS = 3600          # a finished card stops waiting for a channel that is down
SEASON_POLL_SECONDS = 600       # a season on the air, waiting for its last episode
SEASONS_PER_CYCLE = 2
UNLISTED_SECONDS = 8 * 86400    # without a marked finale, a weekly show may still list another episode
SEASON_OVER_SECONDS = 90 * 86400   # nothing aired for this long: stop expecting more

WAITING = {'searching', 'no_release', 'unreleased', 'held', 'delayed'}
HOME_RELEASES = (4, 5, 6)       # TMDB release types: digital, physical, TV
ACTIVE = {'queued', 'paused', 'stalled', 'downloading', 'unpacking', 'importing', 'library', 'retrying'}
CLOSED = {'ready', 'airing', 'declined', 'removed'}   # 'airing' is ready so far, with episodes to come
NEEDS_ADMIN = ('blocked', 'not_sent')   # only whoever runs the server can fix these
FINALES = ('season', 'series')  # Sonarr also marks midseason finales

POSTER = 'https://image.tmdb.org/t/p/w500'
DISCORD_AGENT = 'DiscordBot (https://github.com/arashvakil/seerr-live-status, 1)'
OLD_MESSAGE_LIMIT = 30046       # Discord: too many edits to a message over an hour old
ONE_TITLE = (400, 404, 500)     # errors about one title, not lost access
SILENT = 1 << 12                # Discord: post without a notification


# ---------------------------------------------------------------- pure logic

def parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def home_release_dates(info):
    """Every digital, physical or TV release date TMDB lists, through Seerr's movie details."""
    countries = (info.get('releases') or {}).get('results') or []
    dates = [parse_time(d.get('release_date')) for c in countries for d in c.get('release_dates') or [] if d.get('type') in HOME_RELEASES]
    return sorted(d for d in dates if d)


def clock_seconds(value):
    """Time left: H:MM:SS, SABnzbd's D:HH:MM:SS or Radarr's D.HH:MM:SS."""
    try:
        total = 0
        parts = [int(p) for p in str(value).replace('.', ':', 1 if str(value).count(':') == 2 else 0).split(':')]
        for part, unit in zip(reversed(parts), (1, 60, 3600, 86400)):
            total += part * unit
        return total
    except ValueError:
        return 0


def resolution(quality):
    """'WEBDL-1080p' -> '1080p'. People care about the picture, not the source."""
    quality = (quality or {}).get('quality') or {}
    match = re.search(r'(\d{3,4})p', quality.get('name') or '')
    height = quality.get('resolution') or (int(match.group(1)) if match else 0)
    return '4K' if height == 2160 else f'{height}p' if height else ''


def download_state(record, slot, history, problem_seconds=0):
    """Combine one Radarr/Sonarr queue record with SABnzbd's view of the same job."""
    record = record or {}
    size_mb = number(record.get('size')) / 1048576
    out = {'phase': 'queued', 'mb': size_mb, 'mbleft': number(record.get('sizeleft')) / 1048576,
           'eta': clock_seconds(record.get('timeleft') or 0), 'problem': '', 'quality': resolution(record.get('quality'))}
    tracked = str(record.get('trackedDownloadState') or '')
    warned = tracked in ('importBlocked', 'importFailed') or (
        tracked == 'importPending' and record.get('trackedDownloadStatus') in ('warning', 'error'))
    if slot:
        status = slot.get('status')
        out.update(mb=number(slot.get('mb')), mbleft=number(slot.get('mbleft')), eta=clock_seconds(slot.get('timeleft')))
        out['phase'] = {'Downloading': 'downloading', 'Paused': 'paused'}.get(status, 'queued')
    elif history and history.get('status') == 'Failed' or tracked in ('failed', 'failedPending'):
        out['phase'] = 'retrying'
    elif history and history.get('status') != 'Completed':
        out.update(phase='unpacking', mbleft=0)
    elif history or record.get('status') == 'completed' or tracked.startswith('import'):
        out.update(phase='importing', mbleft=0)
        if warned and problem_seconds >= PROBLEM_SECONDS:
            messages = [m for s in record.get('statusMessages') or [] for m in s.get('messages') or []]
            out.update(phase='blocked', problem=(messages or [record.get('errorMessage') or 'Import needs a manual look'])[0])
    elif record.get('status') == 'paused':
        out['phase'] = 'paused'
    elif record.get('status') == 'downloading':
        out['phase'] = 'downloading'
    elif record.get('status') == 'warning':
        out['phase'] = 'stalled'
    elif record.get('status') == 'delay':   # found, but a delay profile holds it back for a better one
        out.update(phase='delayed', starts=parse_time(record.get('estimatedCompletionTime')))
    return out


def classify(facts):
    """Facts about a request -> the stage shown on its card."""
    downloads = facts.get('downloads') or []
    phases = {d['phase'] for d in downloads}
    have, total = facts.get('have', 0), facts.get('total', 0)
    status = facts['request_status']
    if status == 3:
        return 'declined'
    if status == 4:
        return 'not_sent'
    for phase in ('downloading', 'unpacking', 'importing', 'queued', 'paused', 'stalled', 'blocked', 'delayed', 'retrying'):
        # A finished file whose duplicate is stuck or delayed should not hide that it is ready.
        if phase in phases and not (phase in ('blocked', 'delayed', 'retrying') and total and have >= total):
            return phase
    if total and have >= total:
        if not (facts.get('in_library') or facts.get('seerr_available')):
            return 'library'
        return 'airing' if facts.get('upcoming') else 'ready'
    if facts.get('seerr_available') and not total:
        return 'ready'
    if facts.get('deleted') and not total:
        return 'removed'
    if not facts.get('released', True):
        return 'held' if facts.get('out_now') else 'unreleased'
    return 'no_release' if facts.get('waiting_seconds', 0) >= NO_RELEASE_SECONDS else 'searching'


def duration(seconds):
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f'{minutes} min'
    if minutes >= 2880:
        return f'{round(minutes / 1440)} days'
    return f'{minutes // 60}h {minutes % 60}m' if minutes % 60 else f'{minutes // 60}h'


def size_text(mb):
    return f'{mb / 1024:.1f} GB' if mb >= 1024 else f'{mb:.0f} MB'


def progress(downloads):
    total = sum(d['mb'] for d in downloads)
    left = sum(d['mbleft'] for d in downloads)
    return max(0, min(100, int(100 * (total - left) / total))) if total else 0


# Every line starts with an emoji so the status reads at a glance. A phone fits
# one emoji and about 32 characters, so the everyday lines stay within that.
ICONS = {'requested': '🙋', 'found': '🔎', 'downloaded': '✅', 'failed': '❌', 'not_sent': '⚠️', 'ready': '🍿'}

def when(epoch, with_date):
    """Plain text in the TZ time zone. Telegram's own time tag looks like a link."""
    moment = datetime.fromtimestamp(epoch).astimezone()
    if with_date:
        return f'{moment:%b} {moment.day}'
    if os.environ.get('CLOCK') == '24':
        text = f'{moment:%H:%M}'
    else:
        text = f"{moment.hour % 12 or 12}:{moment:%M} {'AM' if moment.hour < 12 else 'PM'}"
    if moment.tzname() == 'UTC':
        text += ' UTC'
    return text


def update_history(history, stage, facts, now):
    """Add what just happened to the card's timeline. Entries are [key, time, text]."""
    done = {entry[0]: entry for entry in history}

    def note(key, text, at=now):
        if key in done:
            done[key][2] = text
        else:
            done[key] = [key, at, text]
            history.append(done[key])

    who = facts.get('requested_by')
    note('requested', f'Requested by {who}' if who else 'Requested', facts.get('requested_at') or now)
    attempt = sum(key.startswith('failed') for key in done)
    # A delayed release may still be swapped for a better one, so it is not on the timeline yet.
    downloads = [d for d in facts.get('downloads') or [] if d['phase'] not in ('blocked', 'delayed', 'retrying')]
    if downloads:
        size = sum(d['mb'] for d in downloads)
        key = f'found{attempt}'
        facts['found_mb'] = size
        if key not in done or size > facts.get('previous_mb', 0):   # a season's episodes arrive one by one
            quality = next((d['quality'] for d in downloads if d['quality']), '')
            within = f' in {quality}' if quality else ''
            if facts.get('kind') == 'tv':
                text = f"Found {'more' if facts.get('have') else 'episodes'}{within}"
            elif attempt:
                text = f'Found another{within}'
            else:
                text = f"Found a {quality + ' ' if quality else ''}version"
            note(key, text)
    if stage == 'downloading':
        if f'downloaded{attempt}' in done:   # more episodes started
            history.remove(done.pop(f'downloaded{attempt}'))
        facts['download_started'] = True
    elif stage in ('unpacking', 'importing', 'library', 'ready', 'airing') and f'found{attempt}' in done and f'downloaded{attempt}' not in done:
        started = facts.get('started_at')
        note(f'downloaded{attempt}', f'Downloaded in {duration(now - started)}' if started else 'Downloaded')
    elif stage == 'retrying' and f'found{attempt}' in done:
        note(f'failed{attempt}', 'That download failed')
    elif stage == 'not_sent':
        note('not_sent', 'Could not be sent')
    if stage == 'ready':
        note('ready', f"Ready on {facts.get('server', 'Plex')}")
    elif stage == 'airing':
        note('ready', f"{episodes_so_far(facts)} on {facts.get('server', 'Plex')}")


def episodes_so_far(facts):
    count = facts['have']
    if facts.get('from_first'):
        return f'First {count} episodes' if count > 1 else 'First episode'
    return f"{count} episode{'s' if count != 1 else ''}"


def season_text(seasons):
    run = len(seasons) > 2 and seasons == list(range(seasons[0], seasons[-1] + 1))
    numbers = f'{seasons[0]}-{seasons[-1]}' if run else ', '.join(map(str, seasons))
    return ('Season ' if len(seasons) == 1 else 'Seasons ') + numbers


def render(stage, facts):
    server = facts.get('server', 'Plex')
    esc = lambda v: html.escape(str(v), quote=False)
    title = f"<b>{esc(facts['title'])}</b>"
    if facts.get('year'):
        title += f" ({esc(facts['year'])})"
    lines = [title]
    context = []
    if facts.get('seasons'):
        context.append(season_text(facts['seasons']))
    if facts.get('is4k'):
        context.append('4K')
    if context:
        lines.append(' · '.join(context))
    lines.append('')

    history, private = facts.get('history') or [], facts.get('admin_chat')
    if private:
        history = [entry for entry in history if entry[0] != 'not_sent']
    if history:
        times = [entry[1] for entry in history]
        spread = max(times) - min(times) > 72000   # several days: a time alone would mislead
        lines += [f"{ICONS[key.rstrip('0123456789')]} {when(at, spread)}  {esc(text)}" for key, at, text in history]
        lines.append('')

    live = [d for d in facts.get('downloads') or [] if d['phase'] not in ('blocked', 'delayed', 'retrying')]
    if stage == 'downloading':
        percent = progress(live)
        filled = percent // 10
        lines.append(f"⬇️ {'▰' * filled}{'▱' * (10 - filled)} {percent}%")
        eta = max((d['eta'] for d in live), default=0)
        if eta:
            lines.append(f'⏱️ About {duration(eta)} left')
        total = sum(d['mb'] for d in live)
        done = total - sum(d['mbleft'] for d in live)
        speed = f" at {facts['speed_kb'] / 1024:.0f} MB/s" if facts.get('speed_kb', 0) >= 1024 else ''
        amount = f'{done / 1024:.1f} of {total / 1024:.1f} GB' if total >= 1024 else f'{done:.0f} of {total:.0f} MB'
        lines.append(f'💾 {amount}{speed}')
    elif stage == 'delayed':
        delayed = [d for d in facts.get('downloads') or [] if d['phase'] == 'delayed']
        quality = next((d['quality'] for d in delayed if d['quality']), '')
        if facts.get('kind') == 'tv':
            lines.append(f"🔎 Found episodes{f' in {quality}' if quality else ''}")
        else:
            lines.append(f"🔎 Found a {quality + ' ' if quality else ''}version")
        lines.append('⏳ Waiting for higher quality')
        starts = min((d['starts'] for d in delayed if d.get('starts')), default=0)
        if starts:   # a clock time, because a countdown would edit the card every minute
            lines.append(f"⏱️ Downloads around {when(starts, starts - facts.get('now', starts) > 72000)}")
    elif stage == 'airing':   # nobody scrolls back to this card, so it says only what stays true
        following, finale = facts.get('next_episode'), facts.get('finale')
        if following and following != finale:
            season, number, airs = following
            name = f'Episode {number}' if len(facts['seasons']) == 1 else f'Season {season} episode {number}'
            lines.append(f'📅 {name} airs {when(airs, True)}')
        if finale:
            lines.append(f'🏁 Finale airs {when(finale[2], True)} (episode {finale[1]})')
        lines.append("🔔 I'll post when it's complete")
    elif stage == 'ready':
        if facts.get('waited'):   # most of that time was before its release
            lines.append('🎉 Enjoy!')
        elif len(history) > 1:
            lines.append(f"🎉 Enjoy! That took {duration(history[-1][1] - history[0][1])}.")
        else:
            lines.append(f'🎉 Ready on {server}. Enjoy!')
    elif private and stage in NEEDS_ADMIN:
        lines.append('🔧 Waiting on the server owner')
    else:
        problem = problem_text(facts)
        lines.append({
            'searching': '🔎 Looking for a good version',
            'no_release': "🔎 Nothing to download yet\n🔔 I'll keep looking",
            'unreleased': '\n'.join(x for x in ('🚧 Not out yet', f"📅 {esc(facts['release_note'])}" if facts.get('release_note') else '', "🔔 I'll get it when it's out") if x),
            'held': "⏸️ It's out, but Radarr isn't looking for it yet. To get it sooner, pick a version by hand in Radarr.",
            'queued': '⏳ Next in line to download',
            'paused': '⏸️ The download is paused',
            'stalled': '🐢 The download is stuck\n⏳ Waiting for someone to share it',
            'unpacking': '📦 Unpacking the files',
            'importing': f'📥 Adding it to {server}',
            'retrying': '🔎 Looking for another version',
            'library': (f"📺 {server} hasn't found it yet" if facts.get('library_seconds', 0) >= SLOW_LIBRARY_SECONDS
                        else f'📺 Waiting for {server} to find it'),
            'blocked': f"⚠️ It's downloaded, but someone needs to add it by hand.\n{esc(problem[:200])}",
            'not_sent': '⚠️ Someone needs to retry this request in Seerr.',
            'declined': '🚫 This request was declined',
            'removed': '🗑️ This request was removed',
        }[stage])
    if facts.get('kind') == 'tv' and facts.get('total') and stage not in ('airing', 'declined', 'removed'):
        plural = 's' if facts['total'] != 1 else ''
        lines.append(f"🎞️ {facts['have']} of {facts['total']} aired episode{plural} ready" if stage != 'ready' else f"🎞️ {facts['total']} episode{plural} to watch")
    if stage not in CLOSED:
        lines += ['', '🔄 <i>This message updates live</i>']
    return '\n'.join(lines)


def problem_text(facts):
    return next((d['problem'] for d in facts.get('downloads') or [] if d['problem']), '')


def admin_messages(stage, facts):
    """What an admin has to fix, as {id: message}. Each stuck download counts, even while others are moving."""
    if stage == 'not_sent':
        return {'not_sent': announcement('not_sent', facts)}
    if facts.get('total') and facts.get('have', 0) >= facts['total']:
        return {}   # only a duplicate is stuck
    clean = lambda text: html.escape(str(text or '')[:400], quote=False)
    return {d['id']: '\n'.join(line for line in (announcement('blocked', facts) + '\n', clean(d.get('release')), clean(d['problem'])) if line)
            for d in facts.get('downloads') or [] if d['phase'] == 'blocked'}


def announcement(stage, facts):
    title = html.escape(facts['title'], quote=False)
    if stage == 'airing':
        seasons, server = facts['seasons'], facts.get('server', 'Plex')
        name = f'<b>{title}</b>' + ('' if seasons == [1] else f' {season_text(seasons)}')
        so_far = episodes_so_far(facts)
        so_far = f"{so_far} {'is' if facts['have'] == 1 else 'are'} on {server}, with more to come"
        if facts.get('from_first'):
            so_far = f'The {so_far[0].lower()}{so_far[1:]}'
        return f'🍿 {name} has started! {so_far}' if facts.get('just_started') else f'🍿 {name} is still airing. {so_far}'
    if stage == 'complete':
        count = facts['have']
        verb = 'is' if len(facts['seasons']) == 1 else 'are'
        return (f"🎉 <b>{title}</b> {season_text(facts['seasons'])} {verb} complete! "
                f"{f'All {count} episodes are' if count > 1 else 'The episode is'} on {facts.get('server', 'Plex')}")
    return {'ready': f'🍿 <b>{title}</b> is ready on {facts.get("server", "Plex")}',
            'blocked': f'⚠️ <b>{title}</b> is downloaded, but someone needs to add it to the library by hand',
            'not_sent': f'⚠️ <b>{title}</b> could not be sent to the downloader. Someone needs to retry it in Seerr'}.get(stage)


def discord_text(text):
    """The card's simple HTML as Discord markdown."""
    marks = {'<b>': '**', '</b>': '**', '<i>': '*', '</i>': '*'}
    escape = lambda part: re.sub(r'([\\*_~`|<>\[\]])', r'\\\1', html.unescape(part))
    text = ''.join(marks.get(part) or escape(part) for part in re.split(r'(</?[bi]>)', text))
    return re.sub(r'^(\s*)([#-])', r'\1\\\2', text, flags=re.M)   # no accidental headings or lists


def discord_color(stage):
    if stage in ('ready', 'airing'):
        return 0x2ECC71
    if stage in ('blocked', 'not_sent', 'declined', 'removed'):
        return 0xE74C3C
    return 0xE67E22 if stage in WAITING | {'paused', 'stalled', 'retrying'} else 0x9B59B6


# ---------------------------------------------------------------- services

class ApiError(Exception):
    """Carries no URL or body, so keys can never reach the log."""

    def __init__(self, service, code=0, text='', retry_after=0, reason=0):
        super().__init__(f'{service} {code or "unreachable"}')
        self.code, self.text, self.retry_after = code, text, retry_after
        self.reason = reason   # Discord's own error number


class SettingsError(ApiError):
    def __init__(self, message):
        Exception.__init__(self, message)
        self.code, self.text, self.retry_after, self.reason = 0, '', 0, 0


def http_json(service, url, headers=None, body=None, timeout=15, method=None):
    request = urllib.request.Request(url, headers={'Accept': 'application/json', **(headers or {})}, method=method)
    if body is not None:
        request.data = json.dumps(body).encode()
        request.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            content = response.read()
            return None if response.status == 204 else json.loads(content)
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read())
        except (ValueError, OSError):
            payload = {}
        payload = payload if isinstance(payload, dict) else {}
        raise ApiError(service, error.code, str(payload.get('description', '')),
                       (payload.get('parameters') or {}).get('retry_after', 0) or number(payload.get('retry_after')),
                       payload.get('code', 0)) from None
    except (OSError, ValueError):
        raise ApiError(service) from None


def read_json(service, url, headers):
    """Local read. Docker's network now and then drops a connection, so try twice."""
    try:
        return http_json(service, url, headers, timeout=READ_TIMEOUT)
    except ApiError as error:
        if error.code:
            raise
        return http_json(service, url, headers, timeout=READ_TIMEOUT * 2)


class Services:
    """Everything except optional SABnzbd and Plex access comes from Seerr's own settings."""

    def __init__(self, env, clock=time.time):
        self.env, self.clock, self.loaded = env, clock, None
        self.seerr_url = env['SEERR_URL'].rstrip('/')
        self.seerr_key = env['SEERR_API_KEY']
        self.sab_url, self.sab_key = env.get('SABNZBD_URL', '').rstrip('/'), env.get('SABNZBD_API_KEY', '')
        self.has_sab = bool(self.sab_url and self.sab_key)

    def reload(self):
        if self.loaded is not None and self.clock() - self.loaded < SETTINGS_SECONDS:
            return
        self.load_channels()
        self.servers = {kind: self.arr_servers(name) for kind, name in (('movie', 'radarr'), ('tv', 'sonarr'))}
        kind = self.seerr('settings/public').get('mediaServerType')
        self.media_server = {1: 'Plex', 2: 'Jellyfin', 3: 'Emby'}.get(kind, 'your media server')
        self.plex_token = ''
        if kind == 1:
            plex = self.seerr('settings/plex')
            self.plex_token = self.env.get('PLEX_TOKEN', '')
            self.plex_url = (self.env.get('PLEX_URL') or
                             f"{'https' if plex.get('useSsl') else 'http'}://{plex.get('ip')}:{plex.get('port')}").rstrip('/')
        self.loaded = self.clock()

    def load_channels(self):
        """Telegram if it is set up, otherwise Discord. CHANNELS picks one or both."""
        wanted = [name.strip().lower() for name in self.env.get('CHANNELS', '').split(',') if name.strip()]
        unknown = set(wanted) - {'telegram', 'discord'}
        if unknown:
            raise SettingsError('CHANNELS can only list telegram and discord')
        telegram = discord = None
        problems = []
        if not wanted or 'telegram' in wanted:
            telegram = self.telegram_settings()
            if wanted and not telegram:
                problems.append('no Telegram bot token or chat ID: set them in Seerr or the environment')
        if 'discord' in wanted or not wanted and (self.env.get('DISCORD_WEBHOOK_URL') or not telegram):
            try:
                discord = self.discord_settings()
                if wanted and not discord:
                    problems.append('no Discord webhook URL: set it in Seerr or the environment')
            except SettingsError as error:
                problems.append(str(error))
        if not telegram and not discord:
            raise SettingsError('; '.join(problems) or 'neither Telegram nor Discord is set up: add one in Seerr or the environment')
        self.admin_telegram, self.admin_discord = self.admin_settings(telegram)
        self.telegram, self.discord, self.problems = telegram, discord, problems

    def admin_settings(self, telegram):
        """Where problems go when the shared chat should not see them. Uses the same Telegram bot.

        A mistake here stops the bot: carrying on would show those problems to everyone."""
        admin_telegram = admin_discord = None
        chat, thread = self.env.get('ADMIN_TELEGRAM_CHAT_ID'), self.env.get('ADMIN_TELEGRAM_THREAD_ID')
        if chat or thread:   # a thread alone means a topic in the shared chat
            chat = chat or telegram and telegram['chat']
            token = (telegram or {}).get('token') or self.env.get('TELEGRAM_BOT_TOKEN') or (
                self.seerr('settings/notifications/telegram').get('options') or {}).get('botAPI')
            if not token or not chat:
                raise SettingsError('the admin Telegram chat needs a bot token and ADMIN_TELEGRAM_CHAT_ID')
            if thread and not thread.isdigit():
                raise SettingsError('ADMIN_TELEGRAM_THREAD_ID should be a number')
            admin_telegram = {'token': token, 'chat': str(chat), 'thread': int(thread) if thread else None}
        if self.env.get('ADMIN_DISCORD_WEBHOOK_URL'):
            try:
                admin_discord = self.webhook(self.env['ADMIN_DISCORD_WEBHOOK_URL'], self.env.get('ADMIN_DISCORD_THREAD_ID'))
            except SettingsError as error:
                raise SettingsError(f'ADMIN_DISCORD_WEBHOOK_URL: {error}') from None
        elif self.env.get('ADMIN_DISCORD_THREAD_ID'):
            raise SettingsError('ADMIN_DISCORD_THREAD_ID also needs ADMIN_DISCORD_WEBHOOK_URL')
        return admin_telegram, admin_discord

    def telegram_settings(self):
        saved = self.seerr('settings/notifications/telegram').get('options') or {}
        token = self.env.get('TELEGRAM_BOT_TOKEN') or saved.get('botAPI')
        chat = self.env.get('TELEGRAM_CHAT_ID') or saved.get('chatId')
        if not token or not chat:
            return None
        thread = self.env.get('TELEGRAM_THREAD_ID') or saved.get('messageThreadId')
        return {'token': token, 'chat': str(chat), 'thread': int(thread) if thread else None}

    def discord_settings(self):
        own = self.env.get('DISCORD_WEBHOOK_URL')
        saved = {} if own else self.seerr('settings/notifications/discord').get('options') or {}
        url = own or saved.get('webhookUrl')
        if not url:
            return None
        return self.webhook(url, self.env.get('DISCORD_THREAD_ID') or saved.get('webhookThreadId'), saved)

    def webhook(self, url, thread, saved={}):
        parts = urllib.parse.urlsplit(url.strip())
        match = re.fullmatch(r'/api(?:/v\d+)?/webhooks/(\d+)/([\w-]+)/?', parts.path)
        if not match:
            raise SettingsError('the Discord webhook URL should look like https://discord.com/api/webhooks/<number>/<token>')
        thread = thread or urllib.parse.parse_qs(parts.query).get('thread_id', [None])[0]
        return {'url': f'{parts.scheme}://{parts.netloc}/api/v10/webhooks/{match[1]}/{match[2]}', 'id': match[1],
                'thread': str(thread) if thread else None, 'name': saved.get('botUsername') or None, 'avatar': saved.get('botAvatarUrl') or None}

    def arr_servers(self, name):
        servers = {}
        for item in self.seerr(f'settings/{name}'):
            url = f"{'https' if item.get('useSsl') else 'http'}://{item['hostname']}:{item['port']}{(item.get('baseUrl') or '').rstrip('/')}"
            override = self.env.get(f'{name.upper()}_URL') if item.get('isDefault') and not item.get('is4k') else None
            servers[item['id']] = {'name': name, 'url': (override or url).rstrip('/'), 'key': item['apiKey'],
                                   'is4k': bool(item.get('is4k')), 'default': bool(item.get('isDefault'))}
        return servers

    def seerr(self, path):
        return read_json('seerr', f'{self.seerr_url}/api/v1/{path}', {'X-Api-Key': self.seerr_key})

    def arr_get(self, kind, server, path, **query):
        target = self.servers[kind][server]
        return read_json(target['name'], f"{target['url']}/api/v3/{path}?{urllib.parse.urlencode(query)}", {'X-Api-Key': target['key']})

    def sab(self, mode, **query):
        query = urllib.parse.urlencode({'mode': mode, 'output': 'json', 'apikey': self.sab_key, **query})
        # SABnzbd rejects host names it does not know; localhost is always accepted.
        data = read_json('sabnzbd', f'{self.sab_url}/api?{query}', {'Host': 'localhost'})
        if mode not in data:
            raise ApiError('sabnzbd', 403)
        return data[mode]

    def plex(self, path, **query):
        return read_json('plex', f'{self.plex_url}{path}?{urllib.parse.urlencode(query)}',
                         {'X-Plex-Token': self.plex_token}).get('MediaContainer', {})

    def send(self, method, token, **body):
        body = {k: v for k, v in body.items() if v is not None}
        return http_json('telegram', f"https://api.telegram.org/bot{token}/{method}", body=body, timeout=30)['result']

    def send_discord(self, url, method, path='', query=None, body=None):
        query = urllib.parse.urlencode({k: v for k, v in (query or {}).items() if v is not None})
        # Discord refuses Python's default user agent.
        return http_json('discord', f"{url}{path}{'?' + query if query else ''}", {'User-Agent': DISCORD_AGENT},
                         body=body and {k: v for k, v in body.items() if v is not None}, timeout=30, method=method)


# ---------------------------------------------------------------- channels

class Channel:
    """Where cards go. A `post` is what one channel remembers about its copy of a card."""
    per_minute = 0

    def __init__(self, api, clock, setting):
        self.api, self.clock, self.setting = api, clock, setting
        self.calls, self.blocked_until = deque(), 0

    @property
    def settings(self):
        return getattr(self.api, self.setting)

    def address(self):
        return f"{self.settings.get('chat') or self.settings.get('id')}/{self.settings['thread'] or ''}"

    def allowance(self):
        now = self.clock()
        while self.calls and now - self.calls[0] > 60:
            self.calls.popleft()
        return 0 if now < self.blocked_until else self.per_minute - len(self.calls)

    def call(self, send, *args, **kwargs):
        self.calls.append(self.clock())
        try:
            return send(*args, **kwargs)
        except ApiError as error:
            if error.code == 429 and error.reason != OLD_MESSAGE_LIMIT:
                self.blocked_until = self.clock() + max(5, error.retry_after)
            raise


class Telegram(Channel):
    per_minute = TELEGRAM_PER_MINUTE

    def target(self):
        return {'chat_id': self.settings['chat'], 'message_thread_id': self.settings['thread'] or None, 'parse_mode': 'HTML'}

    def send(self, method, **body):
        try:
            return self.call(self.api.send, method, self.settings['token'], **body)
        except ApiError as error:
            if self.setting == 'admin_telegram' and method == 'sendMessage' and error.code in (400, 403):
                # Not about one title: every problem would be lost, so this must count as lost access.
                raise SettingsError('telegram cannot write to the admin chat: check ADMIN_TELEGRAM_CHAT_ID and '
                                    'ADMIN_TELEGRAM_THREAD_ID, and for a private chat send the bot a message first') from None
            raise

    def can_edit(self, post):
        return True

    def post(self, post, text, stage, poster, silent=False):
        message, quiet = None, {'disable_notification': True} if silent else {}
        if poster:
            try:
                message = self.send('sendPhoto', **self.target(), **quiet, caption=text, photo=POSTER + poster)
            except ApiError as error:
                if error.code != 400:
                    raise
        photo = message is not None
        if not message:
            message = self.send('sendMessage', **self.target(), **quiet, text=text)
        post.update(message=message['message_id'], chat=self.settings['chat'], photo=photo, posted=self.clock())

    def edit(self, post, text, stage, poster):
        body = {'chat_id': post['chat'], 'message_id': post['message'], 'parse_mode': 'HTML'}
        try:
            if post['photo']:
                self.send('editMessageCaption', **body, caption=text)
            else:
                self.send('editMessageText', **body, text=text)
        except ApiError as error:
            if error.code != 400:
                raise
            if 'not modified' not in error.text:
                post['gone'] = True   # someone deleted the card: leave it deleted

    def announce(self, post, text):
        reply = {'reply_parameters': {'message_id': post['message'], 'allow_sending_without_reply': True}} if post.get('message') else {}
        self.send('sendMessage', **self.target(), text=text, **reply)

    def delete(self, post):
        self.send('deleteMessage', chat_id=post['chat'], message_id=post['message'])


class Discord(Channel):
    per_minute = DISCORD_PER_MINUTE
    guild = None   # (webhook id, server id), needed to link to a card

    def request(self, method, path='', query=None, body=None):
        try:
            return self.call(self.api.send_discord, self.settings['url'], method, path, query, body)
        except ApiError as error:
            if error.reason in (10015, 50027):
                raise SettingsError('discord says this webhook does not exist: check its URL') from None
            if error.reason == 220001:
                raise SettingsError('that Discord channel is a forum: set DISCORD_THREAD_ID to one of its posts') from None
            if error.reason == 10003 and method == 'POST':
                raise SettingsError("discord cannot find that thread in the webhook's channel") from None
            raise

    def can_edit(self, post):
        return post['chat'] == self.settings['id']   # only the webhook that posted a message can edit it

    def embed(self, text, stage, poster):
        title, _, rest = text.partition('\n')
        title = re.sub('</?b>', '', title)
        return {'embeds': [{'title': discord_text(title)[:256], 'description': discord_text(rest.strip('\n'))[:4096],
                            'color': discord_color(stage), **({'thumbnail': {'url': POSTER + poster}} if poster else {})}],
                'allowed_mentions': {'parse': []}}

    def send(self, silent=False, **body):
        settings = self.settings
        return self.request('POST', '', {'wait': 'true', 'thread_id': settings['thread']},
                            {**body, 'username': settings['name'], 'avatar_url': settings['avatar'], 'flags': SILENT if silent else None})

    def post(self, post, text, stage, poster, silent=False):
        message = self.send(silent, **self.embed(text, stage, poster))
        post.update(message=message['id'], chat=self.settings['id'], channel=message['channel_id'],
                    thread=self.settings['thread'], posted=self.clock())

    def edit(self, post, text, stage, poster):
        try:
            self.request('PATCH', f"/messages/{post['message']}", {'thread_id': post['thread']}, self.embed(text, stage, poster))
        except ApiError as error:
            if error.reason in (10003, 10008):
                post['gone'] = True   # someone deleted the card or its thread: leave it deleted
            elif error.reason == OLD_MESSAGE_LIMIT:
                # Discord limits edits to messages over an hour old, so swap in a new one without a sound.
                self.delete(post)
                del post['message']
                self.post(post, text, stage, poster, silent=True)
            else:
                raise

    def announce(self, post, text):
        """Webhooks cannot reply, so this links to the card instead."""
        text = discord_text(text)
        if post.get('message') and not post.get('gone'):
            try:
                if not self.guild or self.guild[0] != self.settings['id']:
                    self.guild = (self.settings['id'], self.request('GET')['guild_id'])
                text += f"\nhttps://discord.com/channels/{self.guild[1]}/{post['channel']}/{post['message']}"
            except (ApiError, KeyError, TypeError):
                pass   # the link is a nicety
        self.send(content=text, allowed_mentions={'parse': []})

    def delete(self, post):
        try:
            self.request('DELETE', f"/messages/{post['message']}", {'thread_id': post['thread']})
        except ApiError as error:
            if error.reason != 10008:
                raise


# ---------------------------------------------------------------- engine

class Engine:
    def __init__(self, services, state_path, clock=time.time, log=print, show_requester=True):
        self.show_requester = show_requester
        self.api, self.path, self.clock, self.log = services, Path(state_path), clock, log
        self.all_channels = {'telegram': Telegram(services, clock, 'telegram'), 'discord': Discord(services, clock, 'discord')}
        self.admin_channels = {'telegram': Telegram(services, clock, 'admin_telegram'), 'discord': Discord(services, clock, 'admin_discord')}
        try:
            self.state = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            self.state = {'first_id': None, 'cards': {}, 'closed': [], 'channels': []}
        if 'channels' not in self.state:   # saved before Discord was added
            self.state['channels'] = ['telegram']
            for card in self.state['cards'].values():
                post = {k: card.pop(k) for k in ('message', 'chat', 'photo', 'posted', 'text', 'edited', 'shown', 'gone', 'announced') if k in card}
                card['posts'] = {'telegram': post} if post else {}

    def save(self):
        temp = self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(self.state), encoding='utf-8')
        os.replace(temp, self.path)

    # -- finding requests

    def discover(self):
        first_run, upgraded = self.state['first_id'] is None, 'seasons' not in self.state
        requests = self.api.seerr(f"request?take={1000 if first_run or upgraded else 40}&sort=added")['results']
        if upgraded:   # older versions stopped at a season's first episodes, so look again at those once
            self.state['seasons'] = {str(r['id']): {'since': self.clock(), 'unsure': True} for r in requests
                                     if r['id'] in self.state['closed'] and r['type'] == 'tv' and r['status'] == 2}
        if first_run:
            self.state['first_id'] = max((r['id'] for r in requests), default=0)
        for request in requests:
            key = str(request['id'])
            if key in self.state['cards'] or request['id'] in self.state['closed']:
                continue
            is_new = request['id'] > self.state['first_id']
            if request['status'] == 2 or (is_new and request['status'] in (4, 5)):
                # Requests that were already open at install stay quiet until they move.
                self.state['cards'][key] = {'since': self.clock(), 'quiet': not is_new and first_run}
        self.save()

    # -- gathering facts

    def snapshot(self):
        queues, down = {}, []
        for kind, servers in self.api.servers.items():
            for server in servers:
                try:
                    queues[kind, server] = self.api.arr_get(kind, server, 'queue', pageSize=1000)['records']
                except ApiError as error:   # one broken server must not stop the others
                    down.append(str(error))
        queue = self.api.sab('queue', limit=500) if self.api.has_sab else {}
        history = self.api.sab('history', limit=60) if self.api.has_sab else {}
        problems = self.state.setdefault('problems', {})
        seen = set()
        for record in (r for records in queues.values() for r in records):
            tracked = record.get('trackedDownloadState')
            if tracked in ('importBlocked', 'importFailed') or (
                    tracked == 'importPending' and record.get('trackedDownloadStatus') in ('warning', 'error')):
                seen.add(record.get('downloadId'))
                problems.setdefault(record.get('downloadId'), self.clock())
        for key in [k for k in problems if k not in seen]:
            del problems[key]
        return {'queues': queues, 'down': down, 'speed_kb': number(queue.get('kbpersec')),
                'slots': {s['nzo_id']: s for s in queue.get('slots') or []},
                'history': {s['nzo_id']: s for s in history.get('slots') or []}}

    def downloads(self, kind, records, grabs, snap):
        found, now = {}, self.clock()
        for record in records:
            key = record.get('downloadId') or f"record-{record.get('id')}"
            since = self.state.get('problems', {}).get(key, now)
            if key in found:   # a season pack is one download listed once per episode
                continue
            found[key] = {**download_state(record, snap['slots'].get(key), snap['history'].get(key), now - since), 'id': key, 'release': record.get('title')}
        for grab in grabs:
            key = grab.get('downloadId')
            slot, past = snap['slots'].get(key), snap['history'].get(key)
            if key in found or not (slot or past):
                continue
            found[key] = download_state({'quality': grab.get('quality'), 'size': (grab.get('data') or {}).get('size')}, slot, past)
        return list(found.values())

    def details(self, card, request):
        if card.get('title'):
            return
        kind, media = request['type'], request['media']
        info = self.api.seerr(f"{kind}/{media['tmdbId']}")
        card['kind'] = kind
        card['title'] = info.get('title') or info.get('name') or 'Unknown title'
        card['year'] = (info.get('releaseDate') or info.get('firstAirDate') or '')[:4]
        card['poster'] = info.get('posterPath')

    def facts(self, card, request, snap):
        self.details(card, request)
        now, kind, media = self.clock(), request['type'], request['media']
        suffix = '4k' if request.get('is4k') else ''
        facts = {'now': now, 'admin_chat': bool(self.admins()), 'server': self.api.media_server, 'is4k': bool(suffix), 'title': card['title'], 'year': card['year'], 'kind': kind, 'request_status': request['status'],
                 'requested_by': (request.get('requestedBy') or {}).get('displayName') if self.show_requester else None, 'speed_kb': snap['speed_kb'],
                 'requested_at': parse_time(request.get('createdAt')), 'waiting_seconds': now - card['since'], 'have': 0, 'total': 0, 'downloads': [],
                 'seerr_available': request['status'] == 5 or (kind == 'movie' and media.get('status' + suffix) == 5)}
        if request['status'] == 5 and media.get('status' + suffix) == 7:   # Seerr completes a request whose title was deleted
            facts.update(seerr_available=False, deleted=True)
        if request['status'] in (3, 4):
            return facts
        server = self.server_for(kind, media.get('serviceId' + suffix), bool(suffix))
        if server is None:
            return facts
        if (kind, server) not in snap['queues']:
            raise ApiError(self.api.servers[kind][server]['name'])
        card['server'] = server
        (self.movie_facts if kind == 'movie' else self.tv_facts)(facts, card, request, snap)
        if facts['total'] and facts['have'] >= facts['total']:
            card.setdefault('imported', now)
            facts['library_seconds'] = now - card['imported']
        else:
            card.pop('imported', None)
        return facts

    def server_for(self, kind, server, is4k):
        servers = self.api.servers[kind]
        if server in servers:
            return server
        matching = [i for i, s in servers.items() if s['is4k'] == is4k]
        return next((i for i in matching if servers[i]['default']), matching[0] if matching else None)

    def recent_grabs(self, card, records, kind, path, **query):
        if records or not self.api.has_sab or self.clock() - card['since'] > GRAB_LOOKUP_SECONDS:
            return []
        return self.api.arr_get(kind, card['server'], path, eventType='grabbed', **query)

    def movie_facts(self, facts, card, request, snap):
        movies = self.api.arr_get('movie', card['server'], 'movie', tmdbId=request['media']['tmdbId'])
        if not movies:
            return
        movie = movies[0]
        card['arr_id'] = movie['id']
        records = [r for r in snap['queues']['movie', card['server']] if r.get('movieId') == movie['id']]
        # Once the file is in, its finished grab must not hold the card at "importing".
        grabs = [] if movie.get('hasFile') else self.recent_grabs(card, records, 'movie', 'history/movie', movieId=movie['id'])
        facts.update(total=1, have=int(bool(movie.get('hasFile'))), released=movie.get('isAvailable', True),
                     downloads=self.downloads('movie', records, grabs, snap))
        if not facts['released']:
            # Radarr can lag TMDB by days on a new title, so its word alone is not enough.
            now = self.clock()
            radarr = [t for t in (parse_time(movie.get('digitalRelease')), parse_time(movie.get('physicalRelease'))) if t]
            tmdb = home_release_dates(self.api.seerr(f"movie/{request['media']['tmdbId']}"))
            upcoming = sorted(t for t in radarr if t > now) or [t for t in tmdb if t > now]
            if any(t <= now for t in radarr + tmdb):
                facts['out_now'] = True
            elif upcoming:
                day = datetime.fromtimestamp(upcoming[0], timezone.utc)
                facts['release_note'] = f'Home release {day:%b} {day.day}'
            elif movie.get('status') == 'inCinemas':
                facts['release_note'] = 'Still in theaters'
        if facts['have'] and not facts['seerr_available'] and self.api.plex_token:
            facts['in_library'] = self.movie_on_plex(card, request['media']['tmdbId'])

    def tv_facts(self, facts, card, request, snap):
        seasons = sorted(s['seasonNumber'] for s in request.get('seasons') or [])
        facts['seasons'] = seasons
        tvdb = request['media'].get('tvdbId')
        shows = self.api.arr_get('tv', card['server'], 'series', tvdbId=tvdb) if tvdb else []
        if not shows:
            return
        show, now = shows[0], self.clock()
        card['arr_id'] = show['id']
        episodes = [e for e in self.api.arr_get('tv', card['server'], 'episode', seriesId=show['id']) if e['seasonNumber'] in seasons]
        ids = {e['id'] for e in episodes}
        aired = [e for e in episodes if e.get('hasFile') or (e.get('monitored') and (parse_time(e.get('airDateUtc')) or now + 1) <= now)]
        dated = sorted((t, e['seasonNumber'], e['episodeNumber'], e.get('finaleType') or '', bool(e.get('hasFile')))
                       for e in episodes if (t := parse_time(e.get('airDateUtc'))))
        future = [d for d in dated if d[0] > now and not d[4]]   # an episode can arrive before its official air time
        last_date = dated[-1][0] if dated else 0
        undated = any(e.get('monitored') and not e.get('hasFile') and not parse_time(e.get('airDateUtc')) for e in episodes)
        upcoming = bool(future) or undated and now - last_date < SEASON_OVER_SECONDS
        records = [r for r in snap['queues']['tv', card['server']] if r.get('episodeId') in ids]
        missing = {e['id'] for e in episodes if not e.get('hasFile')}
        grabs = [g for g in self.recent_grabs(card, records, 'tv', 'history/series', seriesId=show['id']) if g.get('episodeId') in missing]
        ready = {(e['seasonNumber'], e['episodeNumber']) for e in aired if e.get('hasFile')}
        facts.update(total=len(aired), have=len(ready), upcoming=upcoming,
                     downloads=self.downloads('tv', records, grabs, snap))
        if not aired and future:
            facts.update(released=False, release_note=f'First episode {when(future[0][0], True)}')
        if future:
            airs, season, number, *_ = future[0]
            facts['next_episode'] = (season, number, airs)
            finales = [(season, number, airs) for airs, season, number, finale, _ in future if finale in FINALES]
            if finales:
                facts['finale'] = max(finales)
        if len(seasons) == 1 and dated:
            facts['from_first'] = sorted(n for _, n in ready) == list(range(1, len(ready) + 1))
            facts['just_started'] = facts['from_first'] and (facts['requested_at'] or now) < dated[0][0] or now - dated[0][0] < UNLISTED_SECONDS
        facts['over'] = not upcoming and now - last_date > SEASON_OVER_SECONDS
        # Sonarr may list a new season's episodes a few at a time, so having all it lists is not proof.
        last = max(episodes, key=lambda e: (e['seasonNumber'], e['episodeNumber']), default={})
        facts['complete'] = bool(episodes) and all(e.get('hasFile') for e in episodes) and (
            last.get('finaleType') in FINALES or now - last_date > UNLISTED_SECONDS)
        if aired and len(ready) == len(aired) and not facts['seerr_available']:
            if self.api.plex_token:
                facts['in_library'] = self.show_on_plex(card, tvdb, request['media']['tmdbId'], ready)
            else:
                facts['in_library'] = self.seasons_available(request, seasons, upcoming)

    def seasons_available(self, request, seasons, still_airing):
        """Seerr calls a season with unaired episodes partly available (4), never available (5)."""
        info = self.api.seerr(f"tv/{request['media']['tmdbId']}").get('mediaInfo') or {}
        field = 'status4k' if request.get('is4k') else 'status'
        status = {s.get('seasonNumber'): s.get(field) for s in info.get('seasons') or []}
        return all(status.get(n) in ((4, 5) if still_airing else (5,)) for n in seasons)

    # -- Plex

    def sections(self, kind):
        return [d['key'] for d in self.api.plex('/library/sections').get('Directory', []) if d.get('type') == kind]

    @staticmethod
    def match(items, *guids):
        for item in items:
            if any(g.get('id') in guids for g in item.get('Guid') or []):
                return item['ratingKey']
        return None

    def movie_on_plex(self, card, tmdb):
        for section in self.sections('movie'):
            base = {'type': 1, 'includeGuids': 1}
            for query in ({'sort': 'addedAt:desc', 'X-Plex-Container-Start': 0, 'X-Plex-Container-Size': 50}, {'title': card['title']}):
                key = self.match(self.api.plex(f'/library/sections/{section}/all', **base, **query).get('Metadata', []), f'tmdb://{tmdb}')
                if key:
                    card['plex_key'] = key
                    return True
        return False

    def show_on_plex(self, card, tvdb, tmdb, wanted):
        key = card.get('plex_key')
        if not key:
            for section in self.sections('show'):
                items = self.api.plex(f'/library/sections/{section}/all', type=2, includeGuids=1).get('Metadata', [])
                key = key or self.match(items, f'tvdb://{tvdb}', f'tmdb://{tmdb}')
        if not key:
            return False
        card['plex_key'] = key
        leaves = self.api.plex(f'/library/metadata/{key}/allLeaves').get('Metadata', [])
        return wanted <= {(e.get('parentIndex'), e.get('index')) for e in leaves}

    # -- publishing

    def channels(self):
        return {name: channel for name, channel in self.all_channels.items() if channel.settings}

    def admins(self):
        return {name: channel for name, channel in self.admin_channels.items() if channel.settings}

    def welcome_channels(self):
        """A channel added later stays quiet about open requests until they move."""
        active = self.channels()
        for name in set(active) - set(self.state['channels']):
            for card in self.state['cards'].values():
                if card.get('stage') and not card.get('quiet'):
                    card.setdefault('posts', {}).setdefault(name, {'hold': card['stage']})
        self.state['channels'] = list(active)

    def publish(self, key, card, stage, facts):
        now = self.clock()
        history = card.setdefault('history', [])
        if stage not in ('declined', 'removed'):
            facts.update(previous_mb=card.get('found_mb', 0), started_at=card.get('started_at'))
            update_history(history, stage, facts, now)
            card['found_mb'] = max(card.get('found_mb', 0), facts.get('found_mb', 0)) if stage != 'retrying' else 0
            if facts.get('download_started'):
                card.setdefault('started_at', now)
            elif stage in ('retrying', 'ready'):
                card.pop('started_at', None)
        if stage == 'unreleased':
            card['waited'] = True
        facts.update(history=history, waited=card.get('waited'), admin_chat=bool(self.admins()))
        text = render(stage, facts)
        if card.get('quiet'):
            card.setdefault('first_stage', stage)
            if stage in CLOSED and stage == card['first_stage'] or stage in ('declined', 'removed'):
                self.close(key, stage)
                return
            if stage in WAITING or stage == card['first_stage']:
                card['stage'] = stage
                return
            card['quiet'] = False
        card['stage'] = stage
        posts, behind, errors = card.setdefault('posts', {}), 0, []
        active = self.channels()
        for name, channel in active.items():
            try:
                behind += not self.deliver(channel, posts.setdefault(name, {}), card, stage, facts, text)
            except ApiError as error:   # one broken channel must not stop the other
                behind += 1
                errors.append(error)
        errors += self.tell_admins(card, stage, facts)
        if stage in CLOSED:
            card.setdefault('closing', now)
            if not behind or behind < len(active) and now - card['closing'] > GIVE_UP_SECONDS:
                self.close(key, stage)
        else:
            card.pop('closing', None)
        if errors:
            errors.sort(key=lambda error: error.code in ONE_TITLE)   # lost access matters most
            for error in errors[1:]:
                self.log(f'request {key}: {error}')
            raise errors[0]

    def tell_admins(self, card, stage, facts):
        """Send each problem once to each admin chat. Returns the errors; those chats are tried again."""
        errors, messages = [], admin_messages(stage, facts)
        for name, channel in self.admins().items():
            # Kept by chat, so a new admin chat hears what is still open. A stuck download is never
            # forgotten: a Radarr restart can make it look fine for a while.
            told = card.setdefault('admins_told', {}).setdefault(f'{name} {channel.address()}', [])
            if stage != 'not_sent' and 'not_sent' in told:
                told.remove('not_sent')   # it was retried, so failing again is news
            for key, message in messages.items():
                if key in told or channel.allowance() <= 0:
                    continue
                try:
                    channel.announce({}, message)
                    told.append(key)
                    self.save()
                except ApiError as error:   # one broken chat must not stop the other
                    if error.code == 400:   # not about one title: every problem would be lost
                        error = SettingsError(f'{name} refused a message to the admin chat: check its ADMIN settings')
                    errors.append(error)
                    break
        return errors

    def deliver(self, channel, post, card, stage, facts, text):
        """Bring one channel's copy of a card up to date. False means try again later."""
        now, poster = self.clock(), card.get('poster')
        if post.get('message') and not channel.can_edit(post):
            shown = post.get('shown')
            post.clear()
            post['hold'] = shown
        if 'hold' in post:
            if stage == post['hold'] or stage in WAITING | {'declined', 'removed'}:
                return True
            del post['hold']
        changed = stage != post.get('shown')
        if changed or text != post.get('text') and now - post.get('edited', 0) >= EDIT_SECONDS:
            if channel.allowance() <= (0 if changed else RESERVED_FOR_STAGE_CHANGES):
                return not changed
            stale = (post.get('message') and post.get('shown') in WAITING and stage not in WAITING | CLOSED
                     and now - post['posted'] > REPOST_SECONDS)
            if stale and not post.get('gone'):
                channel.edit(post, f"{text.splitlines()[0]}\n\nIt's downloading now!\nSee the newer message below", stage, poster)
            fresh = not post.get('message') or stale
            if fresh:
                # Only news makes a sound: a card that is already ready is the news, any other gets a message later.
                channel.post(post, text, stage, poster, silent=stage not in ('ready', 'airing'))
                post.pop('gone', None)
            elif not post.get('gone'):
                channel.edit(post, text, stage, poster)
            post.update(text=text, edited=now, shown=stage)
            if stage in ('ready', 'airing') and fresh:
                post['announced'] = stage   # the new card already said so
            self.save()
        if changed and stage in ACTIVE:
            post.pop('announced', None)
        news = None if facts.get('admin_chat') and stage in NEEDS_ADMIN else announcement(stage, facts)
        if news and post.get('announced') != stage:
            if channel.allowance() <= 0:
                return False
            channel.announce(post, news)
            post['announced'] = stage
            self.save()
        return True

    def close(self, key, stage):
        card = self.state['cards'].pop(key)
        if stage == 'airing':
            self.state['seasons'][key] = card
        if stage != 'declined':       # a declined request can still be approved later
            self.state['closed'].append(int(key))
        self.save()

    # -- seasons on the air

    def follow_seasons(self, snap):
        """The card is far up the chat by the finale, so a new message says the season is complete."""
        now, clean, seasons = self.clock(), True, self.state['seasons']
        due = sorted((k for k, c in seasons.items() if now - c.get('checked', 0) >= SEASON_POLL_SECONDS), key=lambda k: seasons[k].get('checked', 0))
        for key in due[:SEASONS_PER_CYCLE]:
            card = seasons[key]
            card['checked'] = now
            try:
                if self.season_done(card, self.api.seerr(f'request/{key}'), snap):
                    del seasons[key]
            except ApiError as error:
                if error.code == 404 and str(error).startswith('seerr'):   # the request was removed
                    del seasons[key]
                    continue
                clean = clean and error.code in ONE_TITLE
                self.log(f'request {key}: {error}')
        return clean

    def season_done(self, card, request, snap):
        """True once there is nothing left to say about this season."""
        facts = self.facts(card, request, snap)
        if request['status'] in (3, 4) or facts.get('over') and not facts['complete']:
            return True
        if card.get('unsure') and not facts.get('upcoming'):
            return True   # it finished before this version was installed
        card.pop('unsure', None)
        errors = self.tell_admins(card, classify(facts), facts)   # its card is closed, but a later episode can still get stuck
        if errors:
            raise errors[0]
        if not facts.get('complete') or not (facts.get('in_library') or facts['seerr_available']):
            return False
        card.setdefault('completed', self.clock())
        told, active, failed = card.setdefault('told', []), self.channels(), None
        for name, channel in active.items():
            post = card.get('posts', {}).get(name) or {}
            if name in told or channel.allowance() <= 0:
                continue
            try:
                channel.announce(post if post.get('message') and channel.can_edit(post) else {}, announcement('complete', facts))
                told.append(name)
                self.save()
            except ApiError as error:   # one broken channel must not stop the other
                failed = error
        if set(active) <= set(told) or told and self.clock() - card['completed'] > GIVE_UP_SECONDS:
            return True
        if failed:
            raise failed
        return False

    # -- one pass

    def due_cards(self, snap):
        """Moving cards every pass; idle ones when their title is queued, else in turns."""
        now = self.clock()
        queued = {(kind, server, r.get('movieId' if kind == 'movie' else 'seriesId'))
                  for (kind, server), records in snap['queues'].items() for r in records}
        # A blocked import stays queued for days; only a change in the queue is news.
        fresh = queued - {tuple(q) for q in self.state.get('queued', [])}
        self.state['queued'] = sorted(queued, key=str)
        due, waiting = [], []
        for key, card in self.state['cards'].items():
            stage = card.get('stage')
            slow_library = stage == 'library' and now - card.get('imported', now) > SLOW_LIBRARY_SECONDS
            idle = stage in (WAITING - {'delayed'}) | {'blocked', 'not_sent'} or slow_library or (card.get('quiet') and stage is not None)
            young = now - card['since'] < NO_RELEASE_SECONDS and not card.get('quiet')
            if not idle or young or (card.get('kind'), card.get('server'), card.get('arr_id')) in fresh:
                due.append(key)
            elif now - card.get('checked', 0) >= IDLE_POLL_SECONDS:
                waiting.append(key)
        waiting.sort(key=lambda k: self.state['cards'][k].get('checked', 0))
        return due + waiting[:IDLE_PER_CYCLE]

    def cycle(self):
        """Returns False when a service could not be reached or refused access."""
        self.api.reload()
        self.welcome_channels()
        self.discover()
        snap = self.snapshot()
        problems = snap['down'] + self.api.problems
        clean = not problems
        for problem in problems:
            self.log(problem)
        for key in self.due_cards(snap):
            card = self.state['cards'][key]
            card['checked'] = self.clock()
            try:
                try:
                    request = self.api.seerr(f'request/{key}')
                except ApiError as error:
                    if error.code != 404:
                        raise
                    if card.get('title'):
                        self.publish(key, card, 'removed', {'title': card['title'], 'year': card['year']})
                    else:
                        self.close(key, 'removed')
                    continue
                facts = self.facts(card, request, snap)
                self.publish(key, card, classify(facts), facts)
            except ApiError as error:
                # One odd title must not mark the whole service down; lost access must.
                clean = clean and error.code in ONE_TITLE
                self.log(f'request {key}: {error}')
        clean = self.follow_seasons(snap) and clean
        self.save()
        return clean


def write_health(path, ok, now):
    temp = path.with_suffix('.tmp')
    try:
        last = json.loads(path.read_text(encoding='utf-8')).get('last_ok_epoch', 0)
    except (OSError, ValueError):
        last = 0
    temp.write_text(json.dumps({'schema_version': 1, 'last_ok_epoch': int(now) if ok else last}), encoding='utf-8')
    os.replace(temp, path)


def demo(engine, pause):
    """Post one clearly labelled card, walk it through every step, then remove it."""
    base = {'title': 'TEST: live status card', 'year': '2026', 'kind': 'movie', 'requested_by': 'setup test',
            'server': engine.api.media_server, 'request_status': 2, 'total': 1, 'have': 0, 'speed_kb': 42000}
    job = lambda phase, left: {'phase': phase, 'mb': 8600, 'mbleft': left, 'eta': left / 41, 'problem': '', 'quality': '1080p'}
    poster = '/wuMc08IPKEatf9rnMNXvIDxqP4W.jpg'
    posts = {name: {} for name in engine.channels()}
    steps = [('searching', []), ('downloading', [job('downloading', 6500)]), ('downloading', [job('downloading', 2100)]),
             ('unpacking', [job('unpacking', 0)]), ('importing', [job('importing', 0)]), ('ready', [])]
    admin_posts = {}
    for name, channel in engine.admins().items():
        channel.post(admin_posts.setdefault(name, {}), '⚠️ <b>TEST: admin chat</b>\n\nProblems that need your help will arrive here.', 'blocked', None)
        print(f'admin chat: {name} test message posted', flush=True)
    history, now = [], time.time() - 600
    for stage, downloads in steps:
        facts = {**base, 'downloads': downloads, 'started_at': now - 120, 'requested_at': now}
        update_history(history, stage, facts, now)
        text = render(stage, {**facts, 'history': history})
        now += 120
        for name, channel in engine.channels().items():
            post = posts[name]
            (channel.edit if post.get('message') else channel.post)(post, text, stage, poster)
            print(f"{stage}: {name} message {post['message']} gone={bool(post.get('gone'))}", flush=True)
        time.sleep(pause)
    for name, channel in engine.channels().items():
        channel.delete(posts[name])
    for name, channel in engine.admins().items():
        channel.delete(admin_posts[name])
    print('test card removed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--demo', type=float, metavar='SECONDS', help='walk a test card through its steps, then delete it')
    parser.add_argument('--dry-run', action='store_true', help='print what every open request would show; send nothing')
    parser.add_argument('--healthcheck', action='store_true', help='exit 1 if no pass has succeeded recently')
    args = parser.parse_args()
    data = Path(os.environ.get('DATA_DIR', '/data'))
    if args.healthcheck:
        try:
            last = json.loads((data / 'health.json').read_text(encoding='utf-8'))['last_ok_epoch']
        except (OSError, ValueError, KeyError):
            last = 0
        return int(time.time() - last > HEALTHY_SECONDS)
    missing = [name for name in ('SEERR_URL', 'SEERR_API_KEY') if not os.environ.get(name)]
    if missing:
        return f"Set {' and '.join(missing)}. See the README."
    services = Services(os.environ)
    options = {'show_requester': os.environ.get('SHOW_REQUESTER', 'true').lower() not in ('false', '0', 'no')}
    if args.demo is not None or args.dry_run:
        engine = Engine(services, '/nonexistent/state.json', **options)
        services.reload()
        for problem in services.problems:
            print(problem, file=sys.stderr)
        if args.demo is not None:
            return demo(engine, args.demo)
        engine.save = lambda: None
        engine.discover()
        snap = engine.snapshot()
        for key, card in engine.state['cards'].items():
            try:
                facts = engine.facts(card, services.seerr(f'request/{key}'), snap)
                print(f'--- {key} {classify(facts)}\n{render(classify(facts), facts)}')
            except ApiError as error:
                print(f'--- {key} {error}')
        return None
    engine = Engine(services, data / 'state.json', **options)
    print('live status started', flush=True)
    while True:
        started = time.time()
        try:
            ok = engine.cycle()
        except Exception as error:   # keep running; the health check reports it
            ok = False
            print(f'{datetime.now():%Y-%m-%d %H:%M:%S} pass failed: {error if isinstance(error, ApiError) else type(error).__name__}', flush=True)
        write_health(data / 'health.json', ok, time.time())
        time.sleep(max(1, CYCLE_SECONDS - (time.time() - started)))


if __name__ == '__main__':
    try:
        sys.exit(main())
    except ApiError as error:   # --demo and --dry-run
        sys.exit(f'Could not continue: {error}')
