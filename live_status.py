#!/usr/bin/env python3
"""One live-updating Telegram message per Seerr request.

Reads Seerr, Radarr and Sonarr (and optionally SABnzbd and Plex), never writes to
them, and edits a Telegram card as a request moves from approved to ready.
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
RESERVED_FOR_STAGE_CHANGES = 5  # progress ticks may not use the whole allowance
PROBLEM_SECONDS = 180           # import warnings are often transient
NO_RELEASE_SECONDS = 600
GRAB_LOOKUP_SECONDS = 1800      # before Radarr/Sonarr list a new download
SLOW_LIBRARY_SECONDS = 900
REPOST_SECONDS = 6 * 3600       # an old card is far up the channel: post a new one

WAITING = {'searching', 'no_release', 'unreleased', 'held'}
HOME_RELEASES = (4, 5, 6)       # TMDB release types: digital, physical, TV
ACTIVE = {'queued', 'paused', 'stalled', 'downloading', 'unpacking', 'importing', 'library', 'retrying'}
CLOSED = {'ready', 'declined', 'removed'}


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
    for phase in ('downloading', 'unpacking', 'importing', 'queued', 'paused', 'stalled', 'blocked', 'retrying'):
        # A finished file whose duplicate is stuck should not hide that it is ready.
        if phase in phases and not (phase in ('blocked', 'retrying') and total and have >= total):
            return phase
    if total and have >= total:
        return 'ready' if facts.get('in_library') or facts.get('seerr_available') else 'library'
    if facts.get('seerr_available') and not total:
        return 'ready'
    if not facts.get('released', True):
        return 'held' if facts.get('out_now') else 'unreleased'
    return 'no_release' if facts.get('waiting_seconds', 0) >= NO_RELEASE_SECONDS else 'searching'


def duration(seconds):
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f'{minutes} min'
    if minutes >= 2880:
        return f'{round(minutes / 1440)} days'
    return f'{minutes // 60} hr {minutes % 60} min' if minutes % 60 else f'{minutes // 60} hr'


def size_text(mb):
    return f'{mb / 1024:.1f} GB' if mb >= 1024 else f'{mb:.0f} MB'


def progress(downloads):
    total = sum(d['mb'] for d in downloads)
    left = sum(d['mbleft'] for d in downloads)
    return max(0, min(100, int(100 * (total - left) / total))) if total else 0


def when(epoch, with_date):
    """Telegram shows this in each reader's own time zone; old apps show the UTC text."""
    moment = datetime.fromtimestamp(epoch, timezone.utc)
    text = f"{moment:%b} {moment.day}, {moment:%H:%M} UTC" if with_date else f'{moment:%H:%M} UTC'
    return f'<tg-time unix="{int(epoch)}" format="{"dt" if with_date else "t"}">{text}</tg-time>'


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
    note('requested', f'🙋 Requested by {who}' if who else '🙋 Requested', facts.get('requested_at') or now)
    attempt = sum(key.startswith('failed') for key in done)
    downloads = [d for d in facts.get('downloads') or [] if d['phase'] not in ('blocked', 'retrying')]
    if downloads:
        size = sum(d['mb'] for d in downloads)
        key = f'found{attempt}'
        facts['found_mb'] = size
        if key not in done or size > facts.get('previous_mb', 0):   # a season's episodes arrive one by one
            quality = next((d['quality'] for d in downloads if d['quality']), '')
            what = (f"{'more ' if facts.get('have') else ''}episodes{f' in {quality}' if quality else ''}" if facts.get('kind') == 'tv'
                    else ' '.join(x for x in ('another' if attempt else 'a', quality, 'version') if x))
            note(key, f"🔎 Found {what}{f' ({size_text(size)})' if size else ''}")
    if stage == 'downloading':
        if f'downloaded{attempt}' in done:   # more episodes started
            history.remove(done.pop(f'downloaded{attempt}'))
        facts['download_started'] = True
    elif stage in ('unpacking', 'importing', 'library', 'ready') and f'found{attempt}' in done and f'downloaded{attempt}' not in done:
        started = facts.get('started_at')
        note(f'downloaded{attempt}', f'⬇️ Downloaded in {duration(now - started)}' if started else '⬇️ Downloaded')
    elif stage == 'retrying' and f'found{attempt}' in done:
        note(f'failed{attempt}', '🔁 That download failed')
    elif stage == 'not_sent':
        note('not_sent', '⚠️ Seerr could not send it to the downloader')
    if stage == 'ready':
        text = f"🍿 Ready on {facts.get('server', 'Plex')}"
        note('ready', text, now)


def render(stage, facts):
    server = facts.get('server', 'Plex')
    esc = lambda v: html.escape(str(v), quote=False)
    title = f"<b>{esc(facts['title'])}</b>"
    if facts.get('year'):
        title += f" ({esc(facts['year'])})"
    lines = [title]
    context = []
    if facts.get('seasons'):
        seasons = facts['seasons']
        context.append(('Season ' if len(seasons) == 1 else 'Seasons ') + ', '.join(map(str, seasons)))
    if facts.get('is4k'):
        context.append('4K')
    if context:
        lines.append(' · '.join(context))
    lines.append('')

    history = facts.get('history') or []
    if history:
        times = [entry[1] for entry in history]
        spread = max(times) - min(times) > 72000   # several days: a time alone would mislead
        lines += [f'{esc(text)} · {when(at, spread)}' for _, at, text in history]
        lines.append('')

    live = [d for d in facts.get('downloads') or [] if d['phase'] not in ('blocked', 'retrying')]
    if stage == 'downloading':
        percent = progress(live)
        filled = percent // 10
        lines.append(f"{'▰' * filled}{'▱' * (10 - filled)} {percent}%")
        eta = max((d['eta'] for d in live), default=0)
        speed = f"{facts['speed_kb'] / 1024:.0f} MB/s" if facts.get('speed_kb', 0) >= 1024 else ''
        detail = ', '.join(x for x in (f'about {duration(eta)} left' if eta else '', speed) if x)
        lines.append(f'Downloading now{f", {detail}" if detail else ""}')
    elif stage == 'ready':
        if len(history) > 1:
            lines.append(f"Enjoy! It took {duration(history[-1][1] - history[0][1])} from request to ready.")
        else:
            lines.append(f'Ready on {server}. Enjoy!')
    else:
        problem = next((d['problem'] for d in facts.get('downloads') or [] if d['problem']), '')
        lines.append({
            'searching': '🔎 Looking for a good version',
            'no_release': '🔎 Nothing to download yet. I\'ll keep looking',
            'unreleased': f"🗓 Not out yet{esc(facts.get('release_note') or '')}. I'll grab it when it is",
            'held': f"⏸ It's out, but Radarr {esc(facts.get('held_reason') or 'has not started looking for it')}.\n"
                    "To get it sooner, pick a version by hand in Radarr's interactive search",
            'queued': '⏳ Next in line to download',
            'paused': '⏸ The download is paused',
            'stalled': '🐢 The download is stuck waiting for someone to share it',
            'unpacking': '📦 Unpacking the files',
            'importing': f'📥 Adding it to the {server} library',
            'retrying': '🔎 Looking for another version',
            'library': (f'📺 It\'s downloaded, but {server} is taking a while to notice it' if facts.get('library_seconds', 0) >= SLOW_LIBRARY_SECONDS
                        else f'📺 Almost there, waiting for {server} to notice it'),
            'blocked': f"⚠️ It's downloaded, but someone needs to add it to the library by hand.\n{esc(problem[:200])}",
            'not_sent': '⚠️ Someone needs to retry this request in Seerr',
            'declined': '🚫 This request was declined',
            'removed': '🗑 This request was removed',
        }[stage])
    if facts.get('kind') == 'tv' and facts.get('total') and stage not in ('declined', 'removed'):
        plural = 's' if facts['total'] != 1 else ''
        lines.append(f"{facts['have']} of {facts['total']} aired episode{plural} ready" if stage != 'ready' else f"{facts['total']} episode{plural} to watch")
        if stage == 'ready' and facts.get('upcoming'):
            lines.append('New episodes will be added as they air')
    if stage not in CLOSED:
        lines += ['', '<i>This message updates live</i>']
    return '\n'.join(lines)


def announcement(stage, facts):
    title = html.escape(facts['title'], quote=False)
    return {'ready': f'🍿 <b>{title}</b> is ready on {facts.get("server", "Plex")}',
            'blocked': f'⚠️ <b>{title}</b> is downloaded, but someone needs to add it to the library by hand',
            'not_sent': f'⚠️ <b>{title}</b> could not be sent to the downloader. Someone needs to retry it in Seerr'}.get(stage)


# ---------------------------------------------------------------- services

class ApiError(Exception):
    """Carries no URL or body, so keys can never reach the log."""

    def __init__(self, service, code=0, text='', retry_after=0):
        super().__init__(f'{service} {code or "unreachable"}')
        self.code, self.text, self.retry_after = code, text, retry_after


class SettingsError(ApiError):
    def __init__(self, message):
        Exception.__init__(self, message)
        self.code, self.text, self.retry_after = 0, '', 0


def http_json(service, url, headers=None, body=None, timeout=15):
    request = urllib.request.Request(url, headers={'Accept': 'application/json', **(headers or {})})
    if body is not None:
        request.data = json.dumps(body).encode()
        request.add_header('Content-Type', 'application/json')
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            payload = json.loads(error.read())
        except (ValueError, OSError):
            payload = {}
        payload = payload if isinstance(payload, dict) else {}
        raise ApiError(service, error.code, str(payload.get('description', '')),
                       (payload.get('parameters') or {}).get('retry_after', 0)) from None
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
        telegram = self.seerr('settings/notifications/telegram').get('options') or {}
        token = self.env.get('TELEGRAM_BOT_TOKEN') or telegram.get('botAPI')
        chat = self.env.get('TELEGRAM_CHAT_ID') or telegram.get('chatId')
        if not token or not chat:
            raise SettingsError('no Telegram bot token or chat ID: set them in Seerr or the environment')
        thread = self.env.get('TELEGRAM_THREAD_ID') or telegram.get('messageThreadId')
        self.telegram = {'token': token, 'chat': str(chat), 'thread': int(thread) if thread else None}
        self.servers = {kind: self.arr_servers(name) for kind, name in (('movie', 'radarr'), ('tv', 'sonarr'))}
        kind = self.seerr('settings/public').get('mediaServerType')
        self.media_server = {1: 'Plex', 2: 'Jellyfin', 3: 'Emby'}.get(kind, 'your media server')
        self.plex_token, self.machine_id = '', None
        if kind == 1:
            plex = self.seerr('settings/plex')
            self.plex_token, self.machine_id = self.env.get('PLEX_TOKEN', ''), plex.get('machineId')
            self.plex_url = (self.env.get('PLEX_URL') or
                             f"{'https' if plex.get('useSsl') else 'http'}://{plex.get('ip')}:{plex.get('port')}").rstrip('/')
        self.loaded = self.clock()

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

    def send(self, method, **body):
        body = {k: v for k, v in body.items() if v is not None}
        return http_json('telegram', f"https://api.telegram.org/bot{self.telegram['token']}/{method}", body=body, timeout=30)['result']


# ---------------------------------------------------------------- engine

class Engine:
    def __init__(self, services, state_path, clock=time.time, log=print, show_requester=True):
        self.show_requester = show_requester
        self.api, self.path, self.clock, self.log = services, Path(state_path), clock, log
        self.calls, self.blocked_until = deque(), 0
        try:
            self.state = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            self.state = {'first_id': None, 'cards': {}, 'closed': []}

    def save(self):
        temp = self.path.with_suffix('.tmp')
        temp.write_text(json.dumps(self.state), encoding='utf-8')
        os.replace(temp, self.path)

    # -- finding requests

    def discover(self):
        first_run = self.state['first_id'] is None
        requests = self.api.seerr(f"request?take={1000 if first_run else 40}&sort=added")['results']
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
            found[key] = download_state(record, snap['slots'].get(key), snap['history'].get(key), now - since)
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
        facts = {'server': self.api.media_server, 'is4k': bool(suffix), 'title': card['title'], 'year': card['year'], 'kind': kind, 'request_status': request['status'],
                 'requested_by': (request.get('requestedBy') or {}).get('displayName') if self.show_requester else None, 'speed_kb': snap['speed_kb'],
                 'requested_at': parse_time(request.get('createdAt')), 'waiting_seconds': now - card['since'], 'have': 0, 'total': 0, 'downloads': [],
                 'seerr_available': request['status'] == 5 or (kind == 'movie' and media.get('status' + suffix) == 5)}
        if request['status'] in (3, 4):
            return facts
        card['media_url'] = media.get('mediaUrl' + suffix)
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
                if not radarr:
                    facts['held_reason'] = "doesn't have its details yet, so it can't look for it"
            elif upcoming:
                day = datetime.fromtimestamp(upcoming[0], timezone.utc)
                facts['release_note'] = f": home release {day:%b} {day.day}"
            elif movie.get('status') == 'inCinemas':
                facts['release_note'] = ': still in theaters'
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
        future = [t for t in (parse_time(e.get('airDateUtc')) for e in episodes) if t and t > now]
        records = [r for r in snap['queues']['tv', card['server']] if r.get('episodeId') in ids]
        missing = {e['id'] for e in episodes if not e.get('hasFile')}
        grabs = [g for g in self.recent_grabs(card, records, 'tv', 'history/series', seriesId=show['id']) if g.get('episodeId') in missing]
        ready = {(e['seasonNumber'], e['episodeNumber']) for e in aired if e.get('hasFile')}
        facts.update(total=len(aired), have=len(ready), upcoming=bool(future),
                     downloads=self.downloads('tv', records, grabs, snap))
        if not aired and future:
            day = datetime.fromtimestamp(min(future), timezone.utc)
            facts.update(released=False, release_note=f": first episode {day:%b} {day.day}")
        if aired and len(ready) == len(aired) and not facts['seerr_available']:
            if self.api.plex_token:
                facts['in_library'] = self.show_on_plex(card, tvdb, request['media']['tmdbId'], ready)
            else:
                facts['in_library'] = self.seasons_available(request, seasons, bool(future))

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

    # -- Telegram

    def allowance(self):
        now = self.clock()
        while self.calls and now - self.calls[0] > 60:
            self.calls.popleft()
        return 0 if now < self.blocked_until else TELEGRAM_PER_MINUTE - len(self.calls)

    def telegram(self, method, **body):
        self.calls.append(self.clock())
        try:
            return self.api.send(method, **body)
        except ApiError as error:
            if error.code == 429:
                self.blocked_until = self.clock() + max(5, error.retry_after)
            raise

    def target(self):
        return {'chat_id': self.api.telegram['chat'], 'message_thread_id': self.api.telegram['thread'] or None, 'parse_mode': 'HTML'}

    def post_card(self, card, text):
        message = None
        if card.get('poster'):
            try:
                message = self.telegram('sendPhoto', **self.target(), caption=text,
                                        photo=f"https://image.tmdb.org/t/p/w500{card['poster']}")
            except ApiError as error:
                if error.code != 400:
                    raise
        photo = message is not None
        if not message:
            message = self.telegram('sendMessage', **self.target(), text=text)
        card.update(message=message['message_id'], chat=self.api.telegram['chat'], photo=photo, posted=self.clock())

    def edit_card(self, card, text):
        body = {'chat_id': card['chat'], 'message_id': card['message'], 'parse_mode': 'HTML'}
        try:
            if card['photo']:
                self.telegram('editMessageCaption', **body, caption=text)
            else:
                self.telegram('editMessageText', **body, text=text)
        except ApiError as error:
            if error.code != 400 or 'not modified' in error.text:
                if error.code != 400:
                    raise
            else:
                card['gone'] = True   # someone deleted the card: leave it deleted

    def announce(self, card, stage, facts):
        url = card.get('media_url')
        if card.get('plex_key') and self.api.machine_id:
            path = urllib.parse.quote(f"/library/metadata/{card['plex_key']}", safe='')
            url = f'https://app.plex.tv/desktop/#!/server/{self.api.machine_id}/details?key={path}'
        body = {**self.target(), 'text': announcement(stage, facts),
                'reply_parameters': {'message_id': card['message'], 'allow_sending_without_reply': True}}
        if stage == 'ready' and url:
            button = {'inline_keyboard': [[{'text': f'Watch on {self.api.media_server}', 'url': url}]]}
            try:
                self.telegram('sendMessage', **body, reply_markup=button)
                return
            except ApiError as error:   # Telegram refuses links to local addresses
                if error.code != 400:
                    raise
        self.telegram('sendMessage', **body)

    def publish(self, key, card, stage, facts):
        now, previous = self.clock(), card.get('stage')
        history = card.setdefault('history', [])
        if stage not in ('declined', 'removed'):
            facts.update(previous_mb=card.get('found_mb', 0), started_at=card.get('started_at'))
            update_history(history, stage, facts, now)
            card['found_mb'] = max(card.get('found_mb', 0), facts.get('found_mb', 0)) if stage != 'retrying' else 0
            if facts.get('download_started'):
                card.setdefault('started_at', now)
            elif stage in ('retrying', 'ready'):
                card.pop('started_at', None)
        facts['history'] = history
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
        changed = stage != card.get('shown')
        if not changed and (text == card.get('text') or now - card.get('edited', 0) < EDIT_SECONDS):
            pass
        elif self.allowance() <= (0 if changed else RESERVED_FOR_STAGE_CHANGES):
            return
        else:
            stale = (card.get('message') and card.get('shown') in WAITING and stage not in WAITING | CLOSED
                     and now - card['posted'] > REPOST_SECONDS)
            if stale and not card.get('gone'):
                self.edit_card(card, f"{text.splitlines()[0]}\n\nIt started downloading! Follow along in the newer message below")
            fresh = not card.get('message') or stale
            if fresh:
                self.post_card(card, text)
                card.pop('gone', None)
            elif not card.get('gone'):
                self.edit_card(card, text)
            card.update(text=text, edited=now, shown=stage)
            if stage == 'ready' and fresh:
                card['announced'] = 'ready'   # the new card already said so
            self.save()
        card['stage'] = stage
        if stage != previous and stage in ACTIVE:
            card.pop('announced', None)
        if announcement(stage, facts) and card.get('announced') != stage:
            if self.allowance() <= 0:
                return
            self.announce(card, stage, facts)
            card['announced'] = stage
            self.save()
        if stage in CLOSED:
            self.close(key, stage)

    def close(self, key, stage):
        del self.state['cards'][key]
        if stage != 'declined':       # a declined request can still be approved later
            self.state['closed'].append(int(key))
        self.save()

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
            idle = stage in WAITING | {'blocked', 'not_sent'} or slow_library or (card.get('quiet') and stage is not None)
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
        self.discover()
        snap = self.snapshot()
        clean = not snap['down']
        for problem in snap['down']:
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
                clean = clean and error.code in (400, 404, 500)
                self.log(f'request {key}: {error}')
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
    card = {'poster': '/wuMc08IPKEatf9rnMNXvIDxqP4W.jpg'}
    steps = [('searching', []), ('downloading', [job('downloading', 6500)]), ('downloading', [job('downloading', 2100)]),
             ('unpacking', [job('unpacking', 0)]), ('importing', [job('importing', 0)]), ('ready', [])]
    history, now = [], time.time() - 600
    for stage, downloads in steps:
        facts = {**base, 'downloads': downloads, 'started_at': now - 120, 'requested_at': now}
        update_history(history, stage, facts, now)
        text = render(stage, {**facts, 'history': history})
        now += 120
        engine.edit_card(card, text) if card.get('message') else engine.post_card(card, text)
        print(f"{stage}: message {card['message']} photo={card['photo']} gone={bool(card.get('gone'))}", flush=True)
        time.sleep(pause)
    engine.telegram('deleteMessage', chat_id=card['chat'], message_id=card['message'])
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
