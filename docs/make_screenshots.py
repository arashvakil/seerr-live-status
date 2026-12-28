#!/usr/bin/env python3
"""Rebuild docs/cards.png, docs/discord.png, docs/admin.png and docs/live.gif from the bot's real card text.

Needs Google Chrome (set CHROME if it is not in the macOS default place) and ffmpeg.
The films are invented and the posters are drawn here, so nothing is borrowed.
"""
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

os.environ.update(TZ='America/New_York', CLOCK='')
time.tzset()
DOCS = Path(__file__).resolve().parent
sys.path.insert(0, str(DOCS.parent))
import live_status as ls   # noqa: E402

CHROME = os.environ.get('CHROME', '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
START = datetime(2026, 12, 23, 19, 42).timestamp()

SEA = '''<svg viewBox="0 0 300 380" preserveAspectRatio="xMidYMid slice"><defs><linearGradient id="a" x1="0" y1="0" x2="0" y2="1">
<stop offset="0" stop-color="#14213d"/><stop offset=".45" stop-color="#5a4a78"/><stop offset=".62" stop-color="#f08a5d"/><stop offset=".7" stop-color="#ffd08a"/></linearGradient>
<linearGradient id="beam" x1="0" x2="1"><stop offset="0" stop-color="#fff3c4" stop-opacity=".85"/><stop offset="1" stop-color="#fff3c4" stop-opacity="0"/></linearGradient></defs>
<rect width="300" height="380" fill="url(#a)"/><g fill="#fff" opacity=".8"><circle cx="40" cy="40" r="1.2"/><circle cx="210" cy="28" r="1.5"/><circle cx="260" cy="80" r="1"/><circle cx="150" cy="60" r="1"/><circle cx="95" cy="95" r="1.3"/></g>
<circle cx="205" cy="252" r="34" fill="#ffe3a8"/><path d="M96 141 L300 92 L300 176 Z" fill="url(#beam)"/>
<path d="M0 262 H300 V380 H0Z" fill="#1c3557"/><g stroke="#ffd08a" stroke-width="2.5" opacity=".65"><path d="M170 272h70M182 284h48M176 297h60M192 311h30"/></g>
<path d="M0 300 Q50 244 118 262 Q150 276 168 312 L190 380 H0Z" fill="#0b1626"/>
<path d="M76 262 L83 158 H105 L112 262Z" fill="#f3efe6"/><path d="M79.500 212 L81.500 184 H106.500 L108.500 212Z" fill="#c8413b"/><rect x="80" y="150" width="28" height="8" fill="#0b1626"/><rect x="85" y="133" width="18" height="17" fill="#ffefb0"/><path d="M82 133 L94 119 L106 133Z" fill="#c8413b"/>
<text x="150" y="346" text-anchor="middle" font-family="Futura,Avenir Next" font-size="26" letter-spacing="3" fill="#fff" font-weight="600">HARBOR LIGHT</text></svg>'''
SPACE = '''<svg viewBox="0 0 300 380" preserveAspectRatio="xMidYMid slice"><defs><radialGradient id="p" cx=".32" cy=".28" r=".85"><stop offset="0" stop-color="#ffc48a"/><stop offset=".5" stop-color="#d4586a"/><stop offset="1" stop-color="#3b1c4e"/></radialGradient>
<linearGradient id="s" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#0c0b24"/><stop offset="1" stop-color="#26174a"/></linearGradient></defs><rect width="300" height="380" fill="url(#s)"/>
<g fill="#fff"><circle cx="30" cy="60" r="1.4"/><circle cx="70" cy="24" r="1"/><circle cx="250" cy="44" r="1.6"/><circle cx="278" cy="130" r="1"/><circle cx="22" cy="190" r="1.2"/><circle cx="260" cy="250" r="1.3"/><circle cx="54" cy="284" r="1"/><circle cx="190" cy="30" r="1"/><circle cx="118" cy="50" r=".9"/></g>
<g transform="rotate(-18 150 165)"><path d="M18 165a132 30 0 0 1 264 0" fill="none" stroke="#f6d9a8" stroke-width="7" opacity=".55"/><circle cx="150" cy="165" r="80" fill="url(#p)"/><path d="M18 165a132 30 0 0 0 264 0" fill="none" stroke="#f6d9a8" stroke-width="7"/></g>
<g transform="translate(226 82) rotate(38)"><path d="M0 -17 Q8 -6 7 11 H-7 Q-8 -6 0 -17Z" fill="#fff"/><path d="M-4 11 L0 27 L4 11Z" fill="#ffb347"/><circle cy="-3" r="2.800" fill="#3f6fb5"/></g>
<text x="150" y="318" text-anchor="middle" font-family="Futura,Avenir Next" font-size="34" letter-spacing="7" fill="#fff" font-weight="600">FAR ORBIT</text>
<text x="150" y="344" text-anchor="middle" font-family="Futura,Avenir Next" font-size="12" letter-spacing="5" fill="#f6d9a8">SEASON TWO</text></svg>'''
FOREST = '''<svg viewBox="0 0 300 380" preserveAspectRatio="xMidYMid slice"><defs><linearGradient id="f" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#0d3b3e"/><stop offset="1" stop-color="#b8d8b0"/></linearGradient></defs>
<rect width="300" height="380" fill="url(#f)"/><circle cx="150" cy="128" r="50" fill="#f7f3d6"/>
<path d="M0 235 L45 165 L85 215 L135 145 L190 220 L235 160 L300 230 V380 H0Z" fill="#4d8b7c"/>
<g fill="#1f5a52"><path d="M20 300l24-88 24 88zM74 300l20-72 20 72zM196 300l22-84 22 84zM244 300l24-94 24 94z"/></g><path d="M0 288 Q150 262 300 288 V380 H0Z" fill="#0f3532"/>
<g fill="#e8743b"><path d="M124 288 Q124 262 146 260 L166 260 Q178 262 176 288Z"/><path d="M160 264 L164 238 L173 249 L182 238 L187 262 L173 273Z"/><path d="M126 284 Q98 286 96 256 Q112 270 130 268Z"/></g><path d="M96 256 Q98 268 105 272 L108 263Z" fill="#fff"/><circle cx="169" cy="257" r="1.700"/><circle cx="178" cy="257" r="1.700"/>
<text x="150" y="342" text-anchor="middle" font-family="Futura,Avenir Next" font-size="29" letter-spacing="4" fill="#fff" font-weight="600">THE LAST FOX</text></svg>'''

CSS = '''*{box-sizing:border-box;margin:0}body{font-family:-apple-system,"SF Pro Text","Segoe UI",sans-serif;color:#fff;background:linear-gradient(135deg,#1d2b53,#5b3f8c 55%,#b8577a);height:100vh;display:flex;align-items:center;justify-content:center;gap:44px}
.phone{width:402px;height:846px;border-radius:56px;background:#0d0d14;border:9px solid #050507;box-shadow:0 0 0 2px #4b4b5c,0 30px 70px rgba(0,0,0,.45);overflow:hidden;position:relative;background-image:radial-gradient(circle at 20% 30%,#1b1a33 0 3px,transparent 4px),radial-gradient(circle at 70% 60%,#1b1a33 0 4px,transparent 5px);background-size:62px 62px,88px 88px}
.top{height:104px;padding:14px 26px 0;display:flex;justify-content:space-between;font-weight:600;font-size:15px}.isle{width:104px;height:30px;background:#000;border-radius:16px;margin-top:-3px}
.name{position:absolute;top:54px;left:50%;transform:translateX(-50%);background:#22222e;border-radius:22px;padding:5px 26px;text-align:center;font-weight:600;font-size:16px;white-space:nowrap}.name small{display:block;font-weight:400;font-size:12px;color:#9a9aad}
.card{width:330px;margin:10px 0 0 10px;border-radius:18px 18px 18px 5px;overflow:hidden;background:#262536}.card svg{display:block;width:100%;height:372px}.text{padding:10px 12px 8px;font-size:16.500px;line-height:1.34;white-space:pre-wrap}.text .gap{height:9px}
.meta{text-align:right;font-size:12px;color:#8d8da3;margin-top:2px}.reply{width:max-content;max-width:330px;margin:8px 0 0 10px;border-radius:18px 18px 18px 5px;background:#262536;padding:8px 12px;font-size:16.500px}.quote{border-left:3px solid #8b7bff;background:#34324a;border-radius:5px;padding:3px 9px;font-size:13.500px;color:#cfcbe6;margin-bottom:5px}
.discord{width:640px;zoom:1.36;border-radius:12px;background:#1a1a1e;box-shadow:0 0 0 1px #3a3a44,0 24px 60px rgba(0,0,0,.45);font-family:"gg sans","Helvetica Neue",Helvetica,sans-serif;font-size:14px;line-height:1.25;overflow:hidden;padding-bottom:18px}
.room{padding:13px 18px;border-bottom:1px solid #2c2c33;font-weight:600;font-size:15px}.room b{color:#8a8a94;font-weight:500;margin-right:7px}
.message{display:flex;gap:14px;padding:14px 18px 0}.face{flex:none;width:40px;height:40px;border-radius:50%;background:linear-gradient(135deg,#6a5af9,#b8577a);display:grid;place-items:center;font-size:21px}
.who{font-weight:600;font-size:15px;margin-bottom:4px}.who i{font-style:normal;font-size:10px;background:#5865f2;border-radius:4px;padding:1px 5px;margin:0 6px;vertical-align:1px}.who small{font-weight:400;font-size:11px;color:#8a8a94}
.embed{display:flex;gap:18px;width:400px;background:#242429;border:1px solid #303036;border-left:4px solid;border-radius:4px;padding:10px 14px 13px 11px}.embed .words{flex:1}.embed h4{font-size:15px;margin-bottom:7px}.embed .gap{height:14px}.embed svg{flex:none;width:62px;height:79px;border-radius:4px}
.edited{font-size:10px;color:#8a8a94;margin:4px 0}.link{display:inline-block;margin-top:2px;background:#2f3260;color:#c9cdfb;border-radius:3px;padding:1px 5px;font-weight:500}'''


def card(stage, facts, minutes, events=()):
    """Run the bot's own timeline and text code for one moment in a request's life."""
    facts = {'kind': 'movie', 'server': 'Plex', 'requested_at': START, 'have': 0, 'total': 1, **facts}
    history = []
    for name, at, extra in events:
        ls.update_history(history, name, {**facts, **extra}, START + at * 60)
    ls.update_history(history, stage, facts, START + minutes * 60)
    return ls.render(stage, {**facts, 'history': history})


def bubble(poster, text, minutes, edited=True):
    lines = ''.join(f'<div>{line}</div>' if line else '<div class="gap"></div>' for line in text.split('\n'))
    stamp = ('edited ' if edited else '') + ls.when(START + minutes * 60, False)
    return f'<div class="card">{poster}<div class="text">{lines}<div class="meta">{stamp}</div></div></div>'


def message(poster, stage, text, minutes, news=''):
    title, _, rest = text.partition('\n')
    lines = ''.join(f'<div>{line}</div>' if line else '<div class="gap"></div>' for line in rest.strip('\n').split('\n'))
    if news:
        news = f'<div class="edited">(edited)</div>{news}<br><span class="link"># movie-night › 💬</span>'
    return (f'<div class="message"><div class="face">🍿</div><div><div class="who">Seerr<i>APP</i><small>{ls.when(START + minutes * 60, False)}</small></div>'
            f'<div class="embed" style="border-left-color:#{ls.discord_color(stage):06x}"><div class="words"><h4>{title}</h4>{lines}</div>{poster}</div>{news}</div></div>')


def phone(content, minutes, name='Movie Night', about='6 subscribers'):
    clock = ls.when(START + minutes * 60, False).split(' ')[0]
    return (f'<div class="phone"><div class="top"><span>{clock}</span><div class="isle"></div><span>87%</span></div>'
            f'<div class="name">{name}<small>{about}</small></div>{content}</div>')


def shoot(body, target, width, height, scale=2):
    with tempfile.TemporaryDirectory() as folder:
        page = Path(folder) / 'page.html'
        page.write_text(f'<!doctype html><meta charset="utf-8"><style>{CSS}</style><body>{body}</body>', encoding='utf-8')
        subprocess.run([CHROME, '--headless=new', '--disable-gpu', '--hide-scrollbars', f'--user-data-dir={folder}/profile',
                        f'--window-size={width},{height}', f'--force-device-scale-factor={scale}', f'--screenshot={target}', page.as_uri()],
                       check=True, capture_output=True, timeout=60)


def job(phase, left, total=8600, speed=41):
    return {'phase': phase, 'mb': total, 'mbleft': left, 'eta': left / speed, 'problem': '', 'quality': '1080p'}


FILM = {'title': 'Harbor Light', 'year': '2025', 'requested_by': 'Sam', 'speed_kb': 42000, 'started_at': START + 60}


def film(stage, minutes, left=0):
    downloads = [] if stage in ('searching', 'ready') else [job(stage if stage != 'library' else 'importing', left)]
    before = [('downloading', 1, {'downloads': [job('downloading', 8000)]})] if stage not in ('searching', 'downloading') else []
    if stage in ('importing', 'library', 'ready'):
        before.append(('unpacking', 5, {'downloads': [job('unpacking', 0)]}))
    if stage == 'downloading':
        before = [('queued', 1, {'downloads': [job('queued', 8600)]})]
    return bubble(SEA, card(stage, {**FILM, 'downloads': downloads}, minutes, before), minutes, stage != 'searching')


def main():
    show = {'title': 'Far Orbit', 'year': '2024', 'kind': 'tv', 'seasons': [2], 'requested_by': 'Priya', 'have': 4, 'total': 8, 'speed_kb': 54000}
    pack = [job('downloading', 3100, 7400, 53)]
    tv = card('downloading', {**show, 'downloads': pack}, 6, [('queued', 1, {'have': 0, 'downloads': pack})])
    fox = card('unreleased', {'title': 'The Last Fox', 'year': '2026', 'requested_by': 'Marcus', 'release_note': 'Home release Jan 12'}, 0)
    reply = f'<div class="reply"><div class="quote">Harbor Light (2025)</div>{ls.announcement("ready", FILM)}</div>'
    body = phone(bubble(SPACE, tv, 6), 6) + phone(film('ready', 7) + reply, 7) + phone(bubble(FOREST, fox, 0, False), 0)
    shoot(body, DOCS / 'cards.png', 1440, 960)

    ready = card('ready', {**FILM, 'downloads': []}, 7, [('downloading', 1, {'downloads': [job('downloading', 8000)]}), ('unpacking', 5, {'downloads': [job('unpacking', 0)]})])
    chat = message(SPACE, 'downloading', tv, 0) + message(SEA, 'ready', ready, 0, ls.announcement('ready', FILM))
    shoot(f'<div class="discord"><div class="room"><b>#</b>movie-night</div>{chat}</div>', DOCS / 'discord.png', 1040, 820)

    stuck = {**job('blocked', 0), 'id': '1', 'release': 'Harbor.Light.2025.1080p.WEB-DL', 'problem': 'Found matching movie via grab history, but release was matched to movie by ID. Manual Import required.'}
    before = [('downloading', 1, {'downloads': [job('downloading', 8000)]}), ('importing', 5, {'downloads': [job('importing', 0)]})]
    shared = card('blocked', {**FILM, 'admin_chat': True, 'downloads': [stuck]}, 9, before)
    private = ls.admin_messages('blocked', {**FILM, 'downloads': [stuck]})['1'].replace('\n', '<br>')
    shoot(phone(bubble(SEA, shared, 9), 9) + phone(f'<div class="reply">{private}</div>', 9, 'Seerr', 'bot'), DOCS / 'admin.png', 1000, 960)

    frames = [('searching', 0, 0, 1.4)] + [('downloading', 1 + i * .5, 8600 * (1 - p), .55) for i, p in enumerate((.03, .16, .29, .42, .55, .68, .81, .94))]
    frames += [('unpacking', 5, 0, 1.3), ('importing', 6, 0, 1.3), ('library', 6, 0, 1.3), ('ready', 7, 0, 3)]
    with tempfile.TemporaryDirectory() as folder:
        listing = []
        for index, (stage, minutes, left, hold) in enumerate(frames):
            target = Path(folder) / f'{index:02}.png'
            shoot(phone(film(stage, minutes, left) + (reply if stage == 'ready' else ''), minutes), target, 520, 900, 1.5)
            listing += [f"file '{target}'", f'duration {hold}']
        (Path(folder) / 'list.txt').write_text('\n'.join(listing + [f"file '{target}'"]))
        subprocess.run(['ffmpeg', '-y', '-loglevel', 'error', '-f', 'concat', '-safe', '0', '-i', f'{folder}/list.txt', '-vf',
                        'fps=10,scale=440:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=200[p];[b][p]paletteuse=dither=bayer:bayer_scale=4',
                        str(DOCS / 'live.gif')], check=True)


if __name__ == '__main__':
    main()
