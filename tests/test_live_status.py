import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import live_status as ls

GB = 1024 ** 3


class FakeApi:
    """Stands in for every service; tests change its data between cycles."""

    def __init__(self):
        self.telegram = {'token': 't', 'chat': '-1001', 'thread': None}
        self.discord, self.problems = None, []
        self.admin_telegram = self.admin_discord = None
        self.plex_token, self.media_server, self.has_sab = 'x', 'Plex', True
        self.servers = {'movie': {1: {'name': 'radarr', 'is4k': False, 'default': True}},
                        'tv': {1: {'name': 'sonarr', 'is4k': False, 'default': True}}}
        self.seasons, self.down, self.releases = [], set(), []
        self.requests, self.movie = {}, {'id': 7, 'hasFile': False, 'isAvailable': True}
        self.queue, self.slots, self.history, self.grabs = [], [], [], []
        self.episodes, self.on_plex, self.leaves = [], False, []
        self.sent, self.fail = [], None

    def reload(self):
        pass

    def add(self, id, status=2, kind='movie', **extra):
        self.requests[id] = {'id': id, 'status': status, 'type': kind, 'requestedBy': {'displayName': 'Sam <3'},
                             'media': {'tmdbId': 5, 'tvdbId': 6, 'status': 3}, **extra}

    def seerr(self, path):
        if path.startswith('request?'):
            return {'results': list(self.requests.values())}
        if path.startswith('request/'):
            if int(path.split('/')[1]) not in self.requests:
                raise ls.ApiError('seerr', 404)
            return self.requests[int(path.split('/')[1])]
        if path.startswith('tv/'):
            return {'name': 'A Show', 'firstAirDate': '2020-01-01', 'mediaInfo': {'seasons': self.seasons}}
        return {'title': 'Tom & Jerry', 'releaseDate': '2024-01-01', 'posterPath': '/p.jpg',
                'releases': {'results': [{'iso_3166_1': 'US', 'release_dates': self.releases}]}}

    def arr_get(self, kind, server, path, **query):
        if (kind, server) in self.down:
            raise ls.ApiError(self.servers[kind][server]['name'])
        self.last_server = server
        if path == 'queue':
            return {'records': self.queue if kind == ('tv' if self.episodes else 'movie') else []}
        if path.startswith('history'):
            return self.grabs
        return {'movie': [self.movie], 'series': [{'id': 9}], 'episode': self.episodes}[path]

    def sab(self, mode, **query):
        return {'slots': self.slots, 'kbpersec': '42000'} if mode == 'queue' else {'slots': self.history}

    def plex(self, path, **query):
        if path == '/library/sections':
            return {'Directory': [{'key': '2', 'type': 'movie'}, {'key': '1', 'type': 'show'}]}
        if path.endswith('allLeaves'):
            return {'Metadata': self.leaves}
        return {'Metadata': [{'ratingKey': '55', 'Guid': [{'id': 'tmdb://5'}]}] if self.on_plex else []}

    def send(self, method, token, **body):
        if self.fail:
            error, self.fail = self.fail, None
            raise error
        self.sent.append((method, body))
        return {'message_id': len(self.sent)}

    def texts(self):
        return [b.get('caption') or b.get('text') for _, b in self.sent]


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.use_zone('UTC0')
        self.now = 1_800_000_000.0
        self.api = FakeApi()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.engine = self.make()
        self.engine.cycle()   # first run on an empty Seerr

    def use_zone(self, zone, clock=''):
        os.environ.update(TZ=zone, CLOCK=clock)
        time.tzset()

    def make(self):
        return ls.Engine(self.api, Path(self.dir.name) / 'state.json', clock=lambda: self.now, log=lambda *_: None)

    def step(self, seconds=15):
        self.now += seconds
        return self.engine.cycle()

    def record(self, state='downloading', **extra):
        return {'id': 1, 'movieId': 7, 'downloadId': 'n1', 'size': 8 * GB, 'sizeleft': 4 * GB, 'status': 'downloading',
                'trackedDownloadState': state, 'quality': {'quality': {'name': 'WEBDL-1080p'}}, **extra}

    def test_full_movie_life_uses_one_card_and_one_ready_reply(self):
        self.api.add(1)
        self.step()
        # Grab is visible in history before Radarr's queue lists it.
        self.api.grabs = [{'downloadId': 'n1', 'quality': {'quality': {'name': 'WEBDL-1080p'}}, 'data': {'size': str(8 * GB)}}]
        self.api.slots = [{'nzo_id': 'n1', 'status': 'Downloading', 'mb': '8192', 'mbleft': '3112', 'timeleft': '0:03:00'}]
        self.step()
        self.assertIn('62%', self.api.texts()[-1])
        self.assertIn('About 3 min left', self.api.texts()[-1])
        self.api.queue, self.api.slots = [self.record()], []
        self.api.history = [{'nzo_id': 'n1', 'status': 'Extracting'}]
        self.step()
        self.assertIn('Unpacking the files', self.api.texts()[-1])
        self.assertIn('Downloaded in 1 min', self.api.texts()[-1])
        self.api.history = [{'nzo_id': 'n1', 'status': 'Completed'}]
        self.api.queue = [self.record('importPending', status='completed')]
        self.step()
        self.assertIn('Adding it to Plex', self.api.texts()[-1])
        self.api.queue, self.api.movie = [], {**self.api.movie, 'hasFile': True}
        self.step()
        self.assertIn('Waiting for Plex', self.api.texts()[-1])
        self.api.on_plex = True
        self.step()
        self.step()
        methods = [m for m, _ in self.api.sent]
        self.assertEqual(methods.count('sendPhoto'), 1)
        self.assertEqual(methods.count('sendMessage'), 1)
        self.assertIn('This message updates live', self.api.texts()[0])
        final = [b['caption'] for m, b in self.api.sent if m == 'editMessageCaption'][-1]
        steps = [final.index(s) for s in ('Requested by', 'Found a 1080p version', 'Downloaded in', 'Ready on Plex', 'Enjoy!')]
        self.assertEqual(steps, sorted(steps))
        self.assertNotIn('updates live', final)
        self.assertNotIn('WEBDL', ''.join(self.api.texts()))
        self.assertEqual(self.api.sent[-1][1]['reply_parameters']['message_id'], 1)
        self.assertNotIn('reply_markup', self.api.sent[-1][1])   # links open Telegram's own browser
        self.assertEqual(self.engine.state['cards'], {})

    def test_only_news_makes_a_sound(self):
        silent = lambda: [b.get('disable_notification', False) for m, b in self.api.sent if m.startswith('send')]
        self.api.add(1)
        self.step()
        self.assertEqual(silent(), [True])
        self.api.movie['hasFile'] = self.api.on_plex = True
        self.step()
        self.assertEqual(silent(), [True, False])   # the ready message
        self.api.add(2)
        self.step()
        self.assertIn('Ready on Plex', self.api.texts()[-1])
        self.assertEqual(silent(), [True, False, False])   # a card that starts out ready gets no separate message

    def test_card_without_a_poster_is_silent_too(self):
        self.api.add(1)
        self.api.fail = ls.ApiError('telegram', 400, 'Bad Request: wrong file identifier')
        self.step()
        self.assertEqual([(m, b['disable_notification']) for m, b in self.api.sent], [('sendMessage', True)])

    def test_requests_open_at_install_stay_quiet_until_they_move(self):
        self.api.add(1), self.api.add(2, status=5)
        (Path(self.dir.name) / 'state.json').unlink()
        self.engine = self.make()
        self.engine.cycle()
        self.step(3600)
        self.assertEqual(self.api.sent, [])
        self.api.queue = [self.record()]
        self.api.slots = [{'nzo_id': 'n1', 'status': 'Downloading', 'mb': '100', 'mbleft': '50', 'timeleft': '0:01:00'}]
        self.step()
        self.assertEqual([m for m, _ in self.api.sent], ['sendPhoto'])

    def test_restart_keeps_editing_the_same_card(self):
        self.api.add(1)
        self.step()
        self.engine = self.make()
        self.api.queue = [self.record()]
        self.step()
        self.assertEqual([m for m, _ in self.api.sent], ['sendPhoto', 'editMessageCaption'])

    def test_blocked_import_alerts_once_and_only_when_it_persists(self):
        self.api.add(1)
        self.step()
        self.api.queue = [self.record('importBlocked', status='completed', statusMessages=[{'messages': ['Matched by ID']}])]
        self.step()
        self.assertNotIn('⚠️', self.api.texts()[-1])
        for _ in range(30):
            self.step(60)
        alerts = [b for m, b in self.api.sent if m == 'sendMessage']
        self.assertEqual(len(alerts), 1)
        self.assertTrue(any('Matched by ID' in t for t in self.api.texts()))

    ADMIN = {'token': 't', 'chat': '900', 'thread': None}

    def to_admin(self):
        return [b['text'] for m, b in self.api.sent if b['chat_id'] == '900' and m == 'sendMessage']

    def to_group(self):
        return [b.get('caption') or b.get('text') for _, b in self.api.sent if b['chat_id'] != '900']

    def test_admin_chat_gets_a_blocked_import_and_the_group_does_not(self):
        self.api.admin_telegram = self.ADMIN
        self.api.add(1)
        self.step()
        self.api.queue = [self.record('importBlocked', status='completed', statusMessages=[{'messages': ['No files in /data/<x>']}], title='Tom.and.Jerry.1080p')]
        for _ in range(10):
            self.step(60)
        self.assertEqual(self.to_admin(), ['⚠️ <b>Tom &amp; Jerry</b> is downloaded, but someone needs to add it to the library by hand\n\nTom.and.Jerry.1080p\nNo files in /data/&lt;x&gt;'])
        self.assertIn('🔧 Waiting on the server owner', self.to_group()[-1])
        self.assertNotIn('/data', ''.join(self.to_group()))
        self.assertNotIn('⚠️', ''.join(self.to_group()))
        self.assertEqual([m for m, b in self.api.sent if m.startswith('send') and b['chat_id'] != '900'], ['sendPhoto'])
        self.api.queue, self.api.movie['hasFile'], self.api.on_plex = [], True, True
        self.step(60)
        self.assertIn('is ready on Plex', self.to_group()[-1])   # good news still goes to everyone
        self.assertEqual(len(self.to_admin()), 1)

    def test_admin_chat_gets_a_request_that_could_not_be_sent(self):
        self.api.admin_telegram = self.ADMIN
        self.api.add(1, status=4)
        self.step()
        self.step(60)
        self.assertEqual(len(self.to_admin()), 1)
        self.assertIn('could not be sent', self.to_admin()[0])
        self.assertEqual(len(self.to_group()), 1)
        self.assertIn('Waiting on the server owner', self.to_group()[0])
        self.assertNotIn('Could not be sent', self.to_group()[0])

    def test_admin_message_is_retried_after_a_failure_and_a_restart(self):
        self.api.admin_telegram = self.ADMIN
        self.api.add(1)
        self.step()
        self.api.requests[1]['status'] = 4
        real, self.api.send = self.api.send, lambda method, token, **body: (_ for _ in ()).throw(ls.ApiError('telegram', 403)) if body['chat_id'] == '900' else real(method, token, **body)
        self.assertFalse(self.step())
        self.assertIn('Waiting on the server owner', self.to_group()[-1])
        self.assertEqual(self.to_admin(), [])
        self.api.send = real
        self.engine = self.make()
        self.step(60)
        self.engine = self.make()
        self.step(60)
        self.assertEqual(len(self.to_admin()), 1)

    def test_unreachable_admin_chat_is_unhealthy_and_named_in_the_log(self):
        self.api.admin_telegram, logged = self.ADMIN, []
        self.engine.log = logged.append
        self.api.add(1, status=4)
        real = self.api.send
        def send(method, token, **body):
            if body['chat_id'] == '900':
                raise ls.ApiError('telegram', 400, 'Bad Request: chat not found')
            return real(method, token, **body)
        self.api.send = send
        self.assertFalse(self.step())
        self.assertIn('ADMIN_TELEGRAM_CHAT_ID', ''.join(logged))

    def test_removed_card_does_not_reveal_the_problem(self):
        self.api.admin_telegram = self.ADMIN
        self.api.add(1, status=4)
        self.step()
        self.api.requests.clear()
        self.step(60)
        self.assertIn('This request was removed', self.to_group()[-1])
        self.assertNotIn('Could not be sent', self.to_group()[-1])

    def test_admin_hears_when_a_retried_request_fails_again(self):
        self.api.admin_telegram = self.ADMIN
        self.api.add(1, status=4)
        self.step()
        self.api.requests[1]['status'] = 2
        self.step(60)
        self.assertIn('Looking for a good version', self.to_group()[-1])
        self.api.requests[1]['status'] = 4
        self.step(60)
        self.assertEqual(len(self.to_admin()), 2)

    def stuck(self, i, state='importBlocked', **extra):
        return {'id': i, 'episodeId': 100 + i, 'downloadId': f'n{i}', 'size': GB, 'sizeleft': 0, 'status': 'completed', 'title': f'A.Show.S01E0{i}',
                'trackedDownloadState': state, 'statusMessages': [{'messages': ['Same reason']}], **extra}

    def admin_season(self, *queue):
        self.api.admin_telegram, self.api.queue = self.ADMIN, list(queue)
        self.start_season([self.air(n, -3) for n in (1, 2, 3)])
        for _ in range(5):
            self.step(60)

    def test_admin_hears_about_each_stuck_episode_once(self):
        self.admin_season(self.stuck(1), self.stuck(2))
        self.assertEqual([t.splitlines()[2] for t in self.to_admin()], ['A.Show.S01E01', 'A.Show.S01E02'])
        self.api.queue.pop(0)
        for _ in range(5):
            self.step(60)
        self.assertEqual(len(self.to_admin()), 2)

    def test_admin_hears_about_a_stuck_episode_while_others_download(self):
        moving = self.stuck(2, 'downloading', status='downloading', sizeleft=GB // 2)
        self.admin_season(self.stuck(1), moving)
        self.assertEqual(len(self.to_admin()), 1)
        self.assertIn('50%', self.to_group()[-1])
        self.assertNotIn('Same reason', ''.join(self.to_group()))

    def test_a_radarr_restart_does_not_repeat_the_admin_message(self):
        self.admin_season(self.stuck(1))
        for _ in range(3):
            self.api.down = {('tv', 1)}
            self.step(60)
            self.api.down = set()
            queue, self.api.queue = self.api.queue, []
            self.step(60)
            self.api.queue = queue
            for _ in range(5):
                self.step(60)
        self.assertEqual(len(self.to_admin()), 1)

    def test_admin_hears_about_a_later_episode_after_the_card_closed(self):
        self.api.admin_telegram = self.ADMIN
        self.start_season([self.air(1, -1, True), self.air(2, 1), self.air(3, 8, finale='season')])
        self.assertEqual(self.engine.state['cards'], {})
        self.now += 2 * self.DAY
        self.api.queue, group = [self.stuck(2)], len(self.to_group())
        for _ in range(5):
            self.step(ls.SEASON_POLL_SECONDS)
        self.assertEqual([t.splitlines()[2] for t in self.to_admin()], ['A.Show.S01E02'])
        self.assertEqual(len(self.to_group()), group)

    def test_a_new_admin_chat_hears_what_is_still_open(self):
        self.admin_season(self.stuck(1))
        self.api.admin_telegram = {**self.ADMIN, 'chat': '901'}
        self.step(60)
        self.step(60)
        self.assertEqual([b['chat_id'] for _, b in self.api.sent if b['chat_id'] in ('900', '901')], ['900', '901'])

    def test_stuck_duplicate_of_a_finished_movie_is_not_reported(self):
        self.api.admin_telegram, self.api.movie['hasFile'] = self.ADMIN, True
        self.api.queue = [self.record('importBlocked', status='completed')]
        self.api.add(1)
        for _ in range(6):
            self.step(60)
        self.assertEqual(self.to_admin(), [])

    def test_admin_settings(self):
        original = ls.read_json
        self.addCleanup(setattr, ls, 'read_json', original)
        hook = 'https://discord.com/api/webhooks/42/tok-en'
        saved = {'telegram': {'options': {'botAPI': 't', 'chatId': '-1', 'messageThreadId': '9'}}, 'discord': {'options': {'webhookUrl': hook}}}
        ls.read_json = lambda service, url, headers: saved.get(url.rsplit('/', 1)[1], {})

        def load(**env):
            services = ls.Services({'SEERR_URL': 'http://s', 'SEERR_API_KEY': 'k', **env})
            services.load_channels()
            telegram, discord = services.admin_telegram, services.admin_discord
            return telegram and (telegram['token'], telegram['chat'], telegram['thread']), discord and (discord['id'], discord['thread']), len(services.problems)
        self.assertEqual(load(), (None, None, 0))
        self.assertEqual(load(ADMIN_TELEGRAM_CHAT_ID='5'), (('t', '5', None), None, 0))   # not the shared chat's topic
        self.assertEqual(load(ADMIN_TELEGRAM_THREAD_ID='3'), (('t', '-1', 3), None, 0))
        self.assertEqual(load(ADMIN_TELEGRAM_CHAT_ID='5', CHANNELS='discord'), (('t', '5', None), None, 0))
        self.assertEqual(load(ADMIN_DISCORD_WEBHOOK_URL=hook + '?thread_id=8', DISCORD_THREAD_ID='6'), (None, ('42', '8'), 0))
        for env in ({'ADMIN_TELEGRAM_THREAD_ID': '3', 'CHANNELS': 'discord'}, {'ADMIN_TELEGRAM_CHAT_ID': '5', 'ADMIN_TELEGRAM_THREAD_ID': 'x'},
                    {'ADMIN_DISCORD_WEBHOOK_URL': 'https://discord.com/nope'}, {'ADMIN_DISCORD_THREAD_ID': '7'}):
            with self.assertRaisesRegex(ls.SettingsError, 'ADMIN_'):   # never fall back to the shared chat
                load(**env)

    def test_season_card_counts_episodes_and_ignores_other_seasons(self):
        aired, future = '2020-01-01T00:00:00Z', '2099-01-01T00:00:00Z'
        ep = lambda i, s, n, has, air=aired: {'id': i, 'seasonNumber': s, 'episodeNumber': n, 'hasFile': has, 'monitored': True, 'airDateUtc': air}
        self.api.episodes = [ep(1, 1, 1, True), ep(2, 1, 2, False), ep(3, 2, 1, False), ep(4, 1, 3, False, future)]
        self.api.queue = [{'id': i, 'episodeId': i, 'downloadId': f'n{i}', 'size': GB, 'sizeleft': GB, 'status': 'downloading'} for i in (2, 3)]
        self.api.add(1, kind='tv', seasons=[{'seasonNumber': 1}])
        self.step()
        self.assertIn('1 of 2 aired episodes ready', self.api.texts()[-1])
        self.assertIn('1.0 GB', self.api.texts()[-1])
        self.api.queue, self.api.on_plex = [], True
        self.api.episodes[1]['hasFile'] = True
        self.api.leaves = [{'parentIndex': 1, 'index': 1}]
        self.step()
        self.assertIn('Waiting for Plex', self.api.texts()[-1])
        self.api.leaves.append({'parentIndex': 1, 'index': 2})
        self.step()
        self.assertTrue(any('First 2 episodes on Plex' in t and 'Episode 3 airs Jan 1' in t for t in self.api.texts()))
        self.assertIn('is still airing. The first 2 episodes are on Plex, with more to come', self.api.texts()[-1])

    DAY = 86400

    def air(self, number, days, has=False, finale=None, season=1):
        aired = ls.datetime.fromtimestamp(1_800_000_000 + days * self.DAY, ls.timezone.utc)   # Jan 15, 2027
        return {'id': season * 100 + number, 'seasonNumber': season, 'episodeNumber': number, 'hasFile': has, 'monitored': True,
                'airDateUtc': f'{aired:%Y-%m-%dT%H:%M:%SZ}', **({'finaleType': finale} if finale else {})}

    def start_season(self, episodes, seasons=(1,), status=2):
        self.api.episodes, self.api.on_plex = episodes, True
        self.on_plex()
        self.api.add(1, status=status, kind='tv', seasons=[{'seasonNumber': n} for n in seasons])
        self.step()

    def on_plex(self):
        self.api.leaves = [{'parentIndex': e['seasonNumber'], 'index': e['episodeNumber']} for e in self.api.episodes if e['hasFile']]

    def test_season_posts_when_it_starts_and_when_it_is_complete(self):
        self.start_season([self.air(1, -.1, True), self.air(2, -.1, True), self.air(3, 7), self.air(4, 14, finale='season')])
        card = self.api.texts()[-1]   # posted fresh, so it needs no separate alert
        for line in ('🍿 Jan 15', 'First 2 episodes on Plex', '📅 Episode 3 airs Jan 22', '🏁 Finale airs Jan 29 (episode 4)', "🔔 I'll post when it's complete"):
            self.assertIn(line, card.replace('🍿 8:00 AM UTC', '🍿 Jan 15'))
        self.assertNotIn('That took', card)
        self.assertEqual(self.engine.state['cards'], {})
        sent = len(self.api.sent)
        self.step(7.5 * self.DAY)
        self.api.episodes[2]['hasFile'] = True
        self.on_plex()
        self.step(self.DAY)
        self.assertEqual(len(self.api.sent), sent)   # quiet in between
        self.engine = self.make()
        self.step(6 * self.DAY)
        self.api.episodes[3]['hasFile'] = True   # imported, but Plex has not listed it
        self.step(self.DAY)
        self.assertEqual(len(self.api.sent), sent)
        self.on_plex()
        self.step(ls.SEASON_POLL_SECONDS)
        self.step(ls.SEASON_POLL_SECONDS)
        self.assertEqual(self.api.texts()[sent:], ['🎉 <b>A Show</b> Season 1 is complete! All 4 episodes are on Plex'])
        self.assertEqual(self.api.sent[-1][1]['reply_parameters']['message_id'], 1)
        self.assertEqual(self.engine.state['seasons'], {})

    def test_season_start_alert(self):
        self.start_season([self.air(1, 1), self.air(2, 8)])
        self.assertIn('First episode Jan 16', self.api.texts()[-1])
        self.now += 2 * self.DAY
        self.api.episodes[0]['hasFile'] = True
        self.on_plex()
        self.step()
        self.assertEqual(self.api.texts()[-1], '🍿 <b>A Show</b> has started! The first episode is on Plex, with more to come')

    def test_episodes_that_arrive_before_their_air_time(self):
        self.start_season([self.air(1, .5, True), self.air(2, .5, True), self.air(3, 7, finale='season')])
        self.assertIn('First 2 episodes on Plex', self.api.texts()[-1])
        self.assertNotIn('Episode 1 airs', self.api.texts()[-1])
        self.assertIn('Finale airs Jan 22 (episode 3)', self.api.texts()[-1])
        self.api.episodes[2]['hasFile'] = True
        self.on_plex()
        self.step(6.5 * self.DAY)
        self.assertIn('All 3 episodes', self.api.texts()[-1])

    def test_season_without_a_marked_finale_waits_for_more_episodes(self):
        self.start_season([self.air(1, -.1, True), self.air(2, 7)])
        sent = len(self.api.sent)
        self.api.episodes[1]['hasFile'] = True
        self.on_plex()
        self.step(8 * self.DAY)
        self.assertEqual(len(self.api.sent), sent)   # Sonarr may simply not list episode 3 yet
        self.step(8 * self.DAY)
        self.assertIn('All 2 episodes', self.api.texts()[-1])

    def test_season_with_a_missing_episode_is_never_called_complete(self):
        self.start_season([self.air(1, -.1, True), self.air(2, 7), self.air(3, 14, finale='season')])
        sent = len(self.api.sent)
        self.api.episodes[2]['hasFile'] = True
        self.api.episodes[1]['monitored'] = False
        self.on_plex()
        self.step(20 * self.DAY)
        self.assertIn('1', self.engine.state['seasons'])
        self.step(ls.SEASON_OVER_SECONDS)
        self.assertEqual((self.engine.state['seasons'], len(self.api.sent)), ({}, sent))

    def test_removed_request_stops_following_its_season(self):
        self.start_season([self.air(1, -.1, True), self.air(2, 7)])
        self.api.requests.clear()
        self.assertTrue(self.step(ls.SEASON_POLL_SECONDS))
        self.assertEqual(self.engine.state['seasons'], {})

    def test_upgrade_picks_up_seasons_still_airing(self):
        for has_more in (True, False):
            self.api.sent.clear()
            self.api.episodes, self.api.on_plex = [self.air(1, -.1, True)] + [self.air(2, 7, finale='season')] * has_more, True
            self.on_plex()
            self.api.add(1, kind='tv', seasons=[{'seasonNumber': 1}])
            self.engine.state.pop('seasons')
            self.engine.state.update(closed=[1], cards={})
            self.engine.save()
            self.engine = self.make()
            self.step()
            self.assertEqual((list(self.engine.state['seasons']), self.api.sent), (['1'] if has_more else [], []))
        self.engine.state['seasons'] = {'1': {'since': self.now}}
        self.api.episodes = [self.air(1, -.1, True), self.air(2, -.05, True, 'season')]
        self.on_plex()
        self.step()
        self.assertIn('All 2 episodes', self.api.texts()[-1])   # with no card to reply to
        self.assertNotIn('reply_parameters', self.api.sent[-1][1])

    def test_complete_message_is_retried_after_a_failure(self):
        self.start_season([self.air(1, -.1, True), self.air(2, 7, finale='season')])
        self.api.episodes[1]['hasFile'] = True
        self.on_plex()
        self.api.fail = ls.ApiError('telegram', 502)
        self.assertFalse(self.step(8 * self.DAY))
        self.step(ls.SEASON_POLL_SECONDS)
        self.assertEqual(sum('is complete' in t for t in self.api.texts()), 1)

    def test_title_requested_before_release_does_not_count_the_wait(self):
        self.api.movie['isAvailable'] = False
        self.api.add(1)
        self.step()
        self.api.movie.update(isAvailable=True, hasFile=True)
        self.api.on_plex = True
        self.step(60 * self.DAY)
        card = next(t for t in reversed(self.api.texts()) if '🎉' in t)
        self.assertIn('🎉 Enjoy!', card)
        self.assertNotIn('That took', card)

    def test_season_pack_is_counted_once(self):
        pack = [self.record(id=i) for i in range(8)]
        snap = {'slots': {}, 'history': {}}
        self.assertEqual(len(self.engine.downloads('movie', pack, [], snap)), 1)

    def test_rate_limit_pauses_and_then_recovers(self):
        self.api.add(1)
        self.api.fail = ls.ApiError('telegram', 429, retry_after=40)
        self.assertFalse(self.step())
        self.step(15)
        self.assertEqual(self.api.sent, [])
        self.step(30)
        self.assertEqual(len(self.api.sent), 1)

    def test_many_downloads_stay_under_the_telegram_limit(self):
        for i in range(1, 13):
            self.api.add(i)
        self.api.queue = [self.record()]
        for n in range(60):
            self.api.slots = [{'nzo_id': 'n1', 'status': 'Downloading', 'mb': '1000', 'mbleft': str(1000 - n), 'timeleft': '0:09:00'}]
            self.step(10)
            self.assertLessEqual(len([t for t in self.engine.all_channels['telegram'].calls if self.now - t < 60]), ls.TELEGRAM_PER_MINUTE + 1)

    def test_deleted_card_is_not_reposted(self):
        self.api.add(1)
        self.step()
        self.api.queue = [self.record()]
        self.api.fail = ls.ApiError('telegram', 400, 'Bad Request: message to edit not found')
        self.step()
        self.step(60)
        self.assertEqual(len(self.api.sent), 1)

    def test_long_wait_posts_a_new_card_when_the_download_starts(self):
        self.api.movie['isAvailable'] = False
        self.api.add(1)
        self.step()
        self.assertIn('Not out yet', self.api.texts()[-1])
        self.now += 5 * 86400
        self.api.queue = [self.record()]
        self.step()
        self.assertEqual([m for m, _ in self.api.sent], ['sendPhoto', 'editMessageCaption', 'sendPhoto'])

    def test_declined_then_approved_gets_a_card_again(self):
        self.api.add(1)
        self.step()
        self.api.requests[1]['status'] = 3
        self.step()
        self.assertIn('declined', self.api.texts()[-1])
        self.api.requests[1]['status'] = 2
        self.step()
        self.assertEqual(self.api.sent[-1][0], 'sendPhoto')

    def test_slow_plex_is_checked_once_a_minute(self):
        self.api.add(1)
        self.api.movie['hasFile'] = True
        self.step()
        self.step(ls.SLOW_LIBRARY_SECONDS + 1)
        checked = self.engine.state['cards']['1']['checked']
        self.step(15)
        self.assertEqual(self.engine.state['cards']['1']['checked'], checked)
        self.step(60)
        self.assertGreater(self.engine.state['cards']['1']['checked'], checked)

    def test_old_open_requests_take_turns_but_a_queued_title_goes_first(self):
        for i in range(1, 31):
            self.api.add(i)
        (Path(self.dir.name) / 'state.json').unlink()
        self.engine = self.make()
        self.engine.cycle()
        cards = self.engine.state['cards']
        self.step(120)
        self.assertEqual(sum(c['checked'] == self.now for c in cards.values()), ls.IDLE_PER_CYCLE)
        for _ in range(8):
            self.step(10)
        self.assertTrue(all(self.now - c['checked'] < 100 for c in cards.values()))
        cards['30'].update(arr_id=99, server=1, kind='movie')
        cards['30']['checked'] = self.now
        self.api.queue = [self.record(movieId=99)]
        self.step(10)
        self.assertEqual(cards['30']['checked'], self.now)

    def test_dropped_connection_is_retried_but_refusals_and_sends_are_not(self):
        calls, original = [], ls.http_json
        self.addCleanup(setattr, ls, 'http_json', original)

        def flaky(service, *args, **kwargs):
            calls.append(service)
            if len(calls) == 1:
                raise ls.ApiError(service)
            return {'ok': True}
        ls.http_json = flaky
        self.assertEqual(ls.read_json('radarr', 'u', {}), {'ok': True})
        self.assertEqual(len(calls), 2)

        def refused(service, *args, **kwargs):
            calls.append(service)
            raise ls.ApiError(service, 401)
        ls.http_json = refused
        with self.assertRaises(ls.ApiError):
            ls.read_json('radarr', 'u', {})
        self.assertEqual(len(calls), 3)

    def test_torrent_progress_comes_from_radarr_without_sabnzbd(self):
        self.api.has_sab = False
        self.api.add(1)
        self.api.queue = [self.record(timeleft='1.02:30:00')]
        self.step()
        self.assertIn('50%', self.api.texts()[-1])
        self.assertIn('About 26h 30m left', self.api.texts()[-1])
        self.api.queue = [self.record(status='warning')]
        self.step()
        self.assertIn('download is stuck', self.api.texts()[-1])

    def delayed(self, hours=12, **extra):
        starts = ls.datetime.fromtimestamp(self.now + hours * 3600, ls.timezone.utc)
        return self.record(None, status='delay', downloadId=None, sizeleft=8 * GB, estimatedCompletionTime=f'{starts:%Y-%m-%dT%H:%M:%SZ}', **extra)

    def test_delay_profile_says_when_the_download_starts(self):
        self.api.add(1)
        self.step()
        self.api.queue = [self.delayed()]   # 8:00 AM plus 12 hours
        self.step()
        card = self.api.texts()[-1]
        self.assertIn('🔎 Found a 1080p version\n⏳ Waiting for higher quality\n⏱️ Downloads around 8:00 PM UTC', card)
        self.assertNotIn('Next in line', card)
        sent = len(self.api.sent)
        for _ in range(10):
            self.step(60)
        self.assertEqual(len(self.api.sent), sent)   # no edits while nothing changes
        self.now += 12 * 3600
        self.api.queue = [self.record(quality={'quality': {'name': 'WEBDL-2160p', 'resolution': 2160}})]
        self.step()
        self.assertEqual(self.api.sent[-1][0], 'sendPhoto')   # the old card is far up the chat by now
        self.assertIn('Found a 4K version', self.api.texts()[-1])
        self.assertNotIn('1080p', self.api.texts()[-1])

    def test_long_delay_shows_a_date(self):
        self.api.add(1)
        self.api.queue = [self.delayed(72)]
        self.step()
        self.assertIn('Downloads around Jan 18', self.api.texts()[-1])

    def test_delayed_upgrade_does_not_hide_that_a_movie_is_ready(self):
        self.api.add(1)
        self.api.movie['hasFile'] = self.api.on_plex = True
        self.api.queue = [self.delayed()]
        self.step()
        self.assertIn('Ready on Plex', self.api.texts()[-1])

    def test_delayed_episode_does_not_count_towards_running_downloads(self):
        job = {'phase': 'downloading', 'mb': 1000, 'mbleft': 500, 'eta': 600, 'problem': '', 'quality': '1080p'}
        held = {'phase': 'delayed', 'mb': 9000, 'mbleft': 9000, 'eta': 43200, 'problem': '', 'quality': '1080p', 'starts': None}
        facts = {'title': 'A Show', 'kind': 'tv', 'request_status': 2, 'have': 0, 'total': 2, 'downloads': [job, held]}
        self.assertEqual(ls.classify(facts), 'downloading')
        text = ls.render('downloading', facts)
        self.assertIn('50%', text)
        self.assertIn('About 10 min left', text)

    def test_4k_request_uses_the_4k_server_and_status(self):
        self.api.servers['movie'][2] = {'name': 'radarr', 'is4k': True, 'default': True}
        self.api.add(1, is4k=True)
        self.api.requests[1]['media'].update(status=5, status4k=3)
        self.step()
        self.assertEqual(self.engine.state['cards']['1']['server'], 2)
        self.assertIn('4K', self.api.texts()[-1])
        self.assertNotIn('Ready', self.api.texts()[-1])

    def test_one_broken_server_does_not_stop_the_others(self):
        self.api.down = {('tv', 1)}
        self.api.add(1)
        self.assertFalse(self.step())
        self.assertEqual(len(self.api.sent), 1)

    def test_jellyfin_show_waits_for_seerr(self):
        self.api.media_server, self.api.plex_token = 'Jellyfin', ''
        self.api.episodes = [{'id': 1, 'seasonNumber': 1, 'episodeNumber': 1, 'hasFile': True, 'monitored': True, 'airDateUtc': '2020-01-01T00:00:00Z'}]
        self.api.add(1, kind='tv', seasons=[{'seasonNumber': 1}])
        self.step()
        self.assertIn('Waiting for Jellyfin', self.api.texts()[-1])
        self.api.seasons = [{'seasonNumber': 1, 'status': 5}]
        self.step()
        self.assertIn('is ready on Jellyfin', self.api.texts()[-1])
        self.assertEqual(self.engine.state['cards'], {})

    def test_settings_come_from_seerr(self):
        original = ls.read_json
        self.addCleanup(setattr, ls, 'read_json', original)
        radarr = {'id': 3, 'hostname': 'radarr', 'port': 7878, 'apiKey': 'k', 'useSsl': False, 'baseUrl': '/r', 'isDefault': True, 'is4k': False}
        replies = {'telegram': {'options': {'botAPI': 't', 'chatId': '-1', 'messageThreadId': '9'}}, 'radarr': [radarr], 'sonarr': [],
                   'public': {'mediaServerType': 2}}
        ls.read_json = lambda service, url, headers: replies[url.rsplit('/', 1)[1]]
        services = ls.Services({'SEERR_URL': 'http://seerr:5055/', 'SEERR_API_KEY': 'k'})
        services.reload()
        self.assertEqual(services.servers['movie'][3]['url'], 'http://radarr:7878/r')
        self.assertEqual(services.telegram, {'token': 't', 'chat': '-1', 'thread': 9})
        self.assertEqual((services.media_server, services.has_sab), ('Jellyfin', False))

    def test_released_title_is_not_called_unreleased_when_radarr_lags(self):
        day = lambda offset: ls.datetime.fromtimestamp(self.now + offset * 86400, ls.timezone.utc).strftime('%Y-%m-%dT00:00:00.000Z')
        self.api.movie.update(isAvailable=False, status='announced')
        self.api.releases = [{'type': 4, 'release_date': day(-1)}]
        self.api.add(1)
        self.step()
        self.assertNotIn('Not out yet', self.api.texts()[-1])
        self.assertIn("It's out, but Radarr isn't looking for it yet", self.api.texts()[-1])
        # Radarr catches up and searches.
        self.api.movie['isAvailable'] = True
        self.step()
        self.assertIn('Looking for a good version', self.api.texts()[-1])

    def test_theater_only_release_is_still_not_out(self):
        self.api.movie.update(isAvailable=False, status='inCinemas')
        self.api.releases = [{'type': 3, 'release_date': '2020-01-01T00:00:00.000Z'}]
        self.api.add(1)
        self.step()
        self.assertIn('Still in theaters', self.api.texts()[-1])

    def test_upcoming_date_comes_from_tmdb_when_radarr_has_none(self):
        self.api.movie.update(isAvailable=False)
        self.api.releases = [{'type': 4, 'release_date': '2099-03-05T00:00:00.000Z'}]
        self.api.add(1)
        self.step()
        self.assertIn('Not out yet\n📅 Home release Mar 5', self.api.texts()[-1])

    def test_timeline_keeps_a_failed_download_and_survives_a_restart(self):
        self.api.add(1, createdAt='2027-01-15T07:59:00.000Z')
        self.api.queue = [self.record()]
        self.step()
        self.engine = self.make()
        self.api.queue = [self.record('failed')]
        self.step()
        self.assertIn('That download failed', self.api.texts()[-1])
        self.api.queue = [self.record(downloadId='n2', quality={'quality': {'name': 'WEBDL-2160p', 'resolution': 2160}})]
        self.step()
        text = self.api.texts()[-1]
        self.assertIn('Found a 1080p version', text)
        self.assertIn('Found another in 4K', text)
        self.assertEqual(text.count('Requested by'), 1)
        self.assertIn('7:59 AM UTC  Requested by Sam &lt;3', text)

    def test_timeline_shows_dates_once_it_spans_days(self):
        self.api.add(1)
        self.step()
        self.assertNotIn('Jan 15', self.api.texts()[-1])
        self.now += 5 * 86400
        self.api.queue = [self.record()]
        self.step()
        self.assertIn('Jan 15  Requested by', self.api.texts()[-1])

    def test_times_are_plain_text_in_the_chosen_zone(self):
        evening = ls.parse_time('2026-12-23T18:05:00Z')
        self.use_zone('EST5EDT,M3.2.0,M11.1.0')
        self.assertEqual(ls.when(evening, False), '1:05 PM')
        self.assertEqual(ls.when(ls.parse_time('2026-07-01T04:05:00Z'), True), 'Jul 1')
        self.use_zone('CET-1', clock='24')
        self.assertEqual(ls.when(evening, False), '19:05')

    def test_symbols_ask_for_their_color_emoji(self):
        source = Path(ls.__file__).read_text(encoding='utf-8')
        self.assertEqual(ls.re.findall('[\u23f1\u23f8\u26a0\u2b07\U0001f39e\U0001f5d1](?!\ufe0f)', source), [])

    def test_resolution_wording(self):
        for name, expected in (('WEBDL-1080p', '1080p'), ('Bluray-2160p Remux', '4K'), ('DVD', ''), ('SDTV', '')):
            self.assertEqual(ls.resolution({'quality': {'name': name}}), expected)
        self.assertEqual(ls.resolution(None), '')

    def test_everyday_lines_fit_a_phone(self):
        self.use_zone('EST5EDT,M3.2.0,M11.1.0')
        job = {'phase': 'downloading', 'mb': 12800, 'mbleft': 2100, 'eta': 4500, 'problem': '', 'quality': '1080p'}
        prose = {'held', 'blocked', 'not_sent'}   # full sentences wrap on their own
        stages = (ls.WAITING | ls.ACTIVE | ls.CLOSED) - prose
        for kind in ('movie', 'tv'):
            for server in ('Plex', 'Jellyfin'):
                for stage in stages - ({'airing'} if kind == 'movie' else set()):
                    facts = {'title': 'Elf', 'kind': kind, 'requested_by': 'avakil', 'server': server, 'speed_kb': 115000, 'have': 12,
                             'total': 24, 'seasons': [1, 2, 3, 4, 5, 6] if kind == 'tv' else None, 'upcoming': True,
                             'downloads': [{**job, 'phase': 'delayed', 'starts': self.now} if stage == 'delayed' else job],
                             'next_episode': (6, 12, self.now), 'finale': (6, 24, self.now),
                             'release_note': 'Home release Dec 29', 'library_seconds': 9999, 'requested_at': self.now, 'started_at': self.now}
                    history = []
                    ls.update_history(history, 'downloading', facts, self.now)
                    ls.update_history(history, stage, facts, self.now + 5000)
                    for line in ls.render(stage, {**facts, 'history': history}).splitlines():
                        plain = ls.re.sub('<[^>]+>', '', line)
                        if plain and not plain.startswith(('Elf', 'Season')):
                            icon, text = plain.split(' ', 1)
                            self.assertFalse(icon.isascii(), (stage, plain))
                            self.assertLessEqual(len(text), 32, (stage, plain))

    def test_removed_request_closes_its_card(self):
        self.api.add(1)
        self.step()
        self.api.requests.clear()
        self.step()
        self.assertIn('removed', self.api.texts()[-1])
        self.assertEqual(self.engine.state['cards'], {})

    def test_title_deleted_in_radarr_is_removed_not_ready(self):
        self.api.add(1)
        self.step()
        real = self.api.arr_get
        self.api.arr_get = lambda kind, server, path, **query: [] if path == 'movie' else real(kind, server, path, **query)
        self.api.requests[1].update(status=5, media={**self.api.requests[1]['media'], 'status': 7})
        self.step()
        self.assertIn('This request was removed', self.api.texts()[-1])
        self.assertFalse(any('ready' in text.lower() for text in self.api.texts()))
        self.assertEqual(self.engine.state['cards'], {})

    def test_text_is_escaped_and_errors_hold_no_url(self):
        self.api.add(1)
        self.step()
        self.assertIn('Tom &amp; Jerry', self.api.texts()[0])
        self.assertIn('Sam &lt;3', self.api.texts()[0])
        with self.assertRaises(ls.ApiError) as caught:
            ls.http_json('sabnzbd', 'http://127.0.0.1:1/api?apikey=hunter2', timeout=1)
        self.assertNotIn('hunter2', str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)


class FakeDiscord(BaseHTTPRequestHandler):
    """The parts of Discord's webhook API the bot uses, with its refusals."""

    def log_message(self, *_):
        pass

    def handle_any(self):
        hub, url = self.server, urllib.parse.urlsplit(self.path)
        length = int(self.headers.get('Content-Length') or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        query = dict(urllib.parse.parse_qsl(url.query))
        hub.calls.append((self.command, url.path, query, body))
        if not self.headers['User-Agent'].startswith('DiscordBot ('):
            return self.reply(403, {})
        if hub.fail:
            return self.reply(*hub.fail.pop(0))
        if not url.path.startswith('/api/v10/webhooks/42/tok-en'):
            return self.reply(404, {'message': 'Unknown Webhook', 'code': 10015})
        if self.command == 'GET':
            return self.reply(200, {'guild_id': '77'})
        if self.command == 'POST':
            hub.count += 1
            hub.messages[str(hub.count)] = body
            return self.reply(200, {'id': str(hub.count), 'channel_id': '88'})
        id = url.path.rsplit('/', 1)[1]
        if id not in hub.messages:
            return self.reply(404, {'message': 'Unknown Message', 'code': 10008})
        if self.command == 'DELETE':
            del hub.messages[id]
            return self.reply(204)
        hub.messages[id] = body
        self.reply(200, {'id': id, 'channel_id': '88'})

    do_GET = do_POST = do_PATCH = do_DELETE = handle_any

    def reply(self, code, payload=None):
        content = b'' if payload is None else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)


class DiscordCase(EngineCase):
    """Inherits every Telegram test too: they must hold with Discord running beside it."""

    def setUp(self):
        self.hub = HTTPServer(('127.0.0.1', 0), FakeDiscord)
        self.hub.calls, self.hub.messages, self.hub.count, self.hub.fail = [], {}, 0, []
        threading.Thread(target=self.hub.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True).start()
        self.addCleanup(self.hub.server_close)
        self.addCleanup(self.hub.shutdown)
        super().setUp()
        self.connect()

    def connect(self, id='42', thread=None):
        self.api.discord = {'url': f'http://127.0.0.1:{self.hub.server_port}/api/v10/webhooks/{id}/tok-en', 'id': id,
                            'thread': thread, 'name': 'Seerr', 'avatar': None}
        self.api.send_discord = lambda *args: ls.Services.send_discord(self.api, *args)
        self.engine.cycle()

    def methods(self):
        return [call[0] for call in self.hub.calls]

    def card(self, id='1'):
        return self.hub.messages[id]['embeds'][0]

    def test_discord_only_movie_life(self):
        self.api.telegram = None
        self.connect(thread='99')
        self.api.add(1)
        self.step()
        self.assertEqual(self.card()['title'], 'Tom & Jerry (2024)')
        self.assertIn('Requested by Sam \\<3', self.card()['description'])
        self.assertTrue(self.card()['thumbnail']['url'].endswith('/p.jpg'))
        self.api.queue = [self.record()]
        self.api.slots = [{'nzo_id': 'n1', 'status': 'Downloading', 'mb': '8192', 'mbleft': '3112', 'timeleft': '0:03:00'}]
        self.step()
        self.assertIn('62%', self.card()['description'])
        self.api.queue, self.api.slots = [], []
        self.api.movie['hasFile'] = self.api.on_plex = True
        self.step()
        self.assertEqual(self.card()['color'], ls.discord_color('ready'))
        self.assertEqual(self.hub.messages['2']['content'],
                         '🍿 **Tom & Jerry** is ready on Plex\nhttps://discord.com/channels/77/88/1')
        self.assertEqual(self.hub.messages['2']['allowed_mentions'], {'parse': []})
        self.assertEqual({c[2].get('thread_id') for c in self.hub.calls if c[0] != 'GET'}, {'99'})
        self.assertEqual((self.engine.state['cards'], self.api.sent), ({}, []))

    def test_only_news_makes_a_sound_on_discord(self):
        self.api.add(1)
        self.step()
        self.api.movie['hasFile'] = self.api.on_plex = True
        self.step()
        self.api.add(2)
        self.step()
        flags = [body.get('flags') for method, _, _, body in self.hub.calls if method == 'POST']
        self.assertEqual(flags, [ls.SILENT, None, None])

    def test_admin_webhook_gets_the_problem_and_both_groups_do_not(self):
        self.api.admin_discord = {**self.api.discord, 'thread': '555'}
        self.api.add(1, status=4)
        self.step()
        self.step(60)
        posts = [(query.get('thread_id'), body) for method, _, query, body in self.hub.calls if method == 'POST']
        self.assertEqual([thread for thread, _ in posts], [None, '555'])
        self.assertIn('Waiting on the server owner', posts[0][1]['embeds'][0]['description'])
        self.assertIn('could not be sent', posts[1][1]['content'])
        self.assertEqual(len(self.api.sent), 1)

    def test_refused_admin_webhook_is_unhealthy(self):
        self.api.telegram, self.api.admin_discord = None, {**self.api.discord, 'thread': 'x'}
        real = self.api.send_discord
        def send(url, method, path='', query=None, body=None):
            if (query or {}).get('thread_id') == 'x':
                raise ls.ApiError('discord', 400, reason=50035)
            return real(url, method, path, query, body)
        self.api.send_discord = send
        self.api.add(1, status=4)
        self.assertFalse(self.step())

    def test_discord_failure_does_not_stop_telegram(self):
        self.api.add(1)
        self.connect(id='13')   # a webhook someone deleted
        self.assertFalse(self.step())
        self.api.queue = [self.record()]
        self.assertFalse(self.step())
        self.assertIn('%', self.api.texts()[-1])
        self.api.queue = []
        self.api.movie['hasFile'] = self.api.on_plex = True
        self.step()
        self.assertIn('is ready on Plex', self.api.texts()[-1])
        sent = len(self.api.sent)
        self.assertIn('1', self.engine.state['cards'])   # still hoping Discord returns
        self.step(ls.GIVE_UP_SECONDS + 1)
        self.assertEqual((self.engine.state['cards'], len(self.api.sent)), ({}, sent))

    def test_telegram_failure_does_not_stop_discord_and_is_caught_up(self):
        self.api.add(1)
        self.api.fail = ls.ApiError('telegram')
        self.assertFalse(self.step())
        self.assertEqual((len(self.hub.messages), len(self.api.sent)), (1, 0))
        self.assertTrue(self.step())
        self.assertEqual((len(self.hub.messages), len(self.api.sent)), (1, 1))

    def test_old_message_limit_swaps_in_a_silent_card(self):
        self.api.add(1)
        self.step()
        self.api.queue = [self.record()]
        self.hub.fail = [(429, {'message': 'Maximum number of edits', 'code': ls.OLD_MESSAGE_LIMIT, 'retry_after': 900})]
        self.assertTrue(self.step())
        self.assertEqual(list(self.hub.messages), ['2'])
        self.assertEqual(self.hub.messages['2']['flags'], ls.SILENT)
        self.api.queue = [self.record(sizeleft=1 * GB)]
        self.api.slots = []
        self.step()
        self.assertEqual(self.methods()[-1], 'PATCH')   # the channel was not paused

    def test_discord_rate_limit_pauses_only_discord(self):
        self.api.add(1)
        self.hub.fail = [(429, {'message': 'rate limited', 'retry_after': 40.5, 'global': False})]
        self.step()
        self.assertEqual((len(self.api.sent), len(self.hub.calls)), (1, 1))
        self.step(30)
        self.assertEqual(len(self.hub.calls), 1)
        self.step(15)
        self.assertEqual(len(self.hub.messages), 1)

    def test_deleted_discord_card_stays_deleted(self):
        self.api.add(1)
        self.step()
        self.hub.messages.clear()
        self.api.queue = [self.record()]
        self.assertTrue(self.step())
        self.step(60)
        self.assertEqual(self.hub.messages, {})

    def test_changed_webhook_waits_for_news_before_posting_again(self):
        self.api.add(1)
        self.step()
        self.engine.state['cards']['1']['posts']['discord']['chat'] = '41'
        self.step(60)
        self.assertEqual(self.methods(), ['POST'])
        self.api.queue = [self.record()]
        self.step()
        self.assertEqual(self.methods(), ['POST', 'POST'])

    def test_state_from_before_discord_keeps_its_card_and_discord_joins_on_news(self):
        card = {'since': self.now, 'quiet': False, 'title': 'Tom & Jerry', 'year': '2024', 'poster': '/p.jpg', 'kind': 'movie', 'tmdb': 5,
                'arr_id': 7, 'server': 1, 'stage': 'searching', 'shown': 'searching', 'message': 500, 'chat': '-1001', 'photo': True,
                'posted': self.now, 'edited': self.now, 'text': 'old'}
        (Path(self.dir.name) / 'state.json').write_text(json.dumps({'first_id': 0, 'cards': {'1': card}, 'closed': []}))
        self.api.add(1)
        self.engine = self.make()
        self.step()
        self.assertEqual([(m, b['message_id']) for m, b in self.api.sent], [('editMessageCaption', 500)])
        self.assertEqual(self.hub.messages, {})
        self.api.queue = [self.record()]
        self.step()
        self.assertEqual((self.api.sent[-1][1]['message_id'], len(self.hub.messages)), (500, 1))

    def test_channel_choice(self):
        original = ls.read_json
        self.addCleanup(setattr, ls, 'read_json', original)
        hook = 'https://discord.com/api/webhooks/42/tok-en'
        both = {'telegram': {'options': {'botAPI': 't', 'chatId': '-1'}}, 'discord': {'options': {'webhookUrl': hook, 'webhookThreadId': '9'}}}

        def load(replies, **env):
            ls.read_json = lambda service, url, headers: replies.get(url.rsplit('/', 1)[1], {})
            services = ls.Services({'SEERR_URL': 'http://s', 'SEERR_API_KEY': 'k', **env})
            services.load_channels()
            return bool(services.telegram), services.discord and services.discord['thread'], len(services.problems)
        self.assertEqual(load(both), (True, None, 0))   # an update must not start posting to Discord by itself
        self.assertEqual(load({'discord': both['discord']}), (False, '9', 0))
        self.assertEqual(load(both, CHANNELS='telegram, Discord'), (True, '9', 0))
        self.assertEqual(load(both, CHANNELS='discord'), (False, '9', 0))
        self.assertEqual(load(both, DISCORD_WEBHOOK_URL=hook + '?thread_id=5'), (True, '5', 0))
        self.assertEqual(load({'telegram': both['telegram']}, CHANNELS='telegram,discord'), (True, None, 1))
        self.assertEqual(load(both, DISCORD_WEBHOOK_URL='https://discord.com/nope'), (True, None, 1))
        for replies, env in (({}, {}), (both, {'CHANNELS': 'slack'})):
            with self.assertRaises(ls.SettingsError):
                load(replies, **env)

    def test_discord_markdown(self):
        self.assertEqual(ls.discord_text('<b>M*A*S*H &amp; &lt;b&gt;</b>\n<i>live</i>\n# no_heading'),
                         '**M\\*A\\*S\\*H & \\<b\\>**\n*live*\n\\# no\\_heading')

    def test_demo_cleans_up_both_channels(self):
        ls.demo(self.engine, 0)
        self.assertEqual((self.hub.messages, self.api.sent[-1][0]), ({}, 'deleteMessage'))

    def test_demo_checks_the_admin_chat_and_cleans_up(self):
        self.api.admin_telegram, self.api.admin_discord = self.ADMIN, {**self.api.discord, 'thread': '555'}
        ls.demo(self.engine, 0)
        self.assertIn('TEST: admin chat', self.to_admin()[0])
        self.assertEqual([b['chat_id'] for m, b in self.api.sent if m == 'deleteMessage'], ['-1001', '900'])
        self.assertEqual(self.hub.messages, {})


if __name__ == '__main__':
    unittest.main()
