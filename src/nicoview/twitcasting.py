"""TwitCasting playback, comments, gifts, discovery, login and
live-start notifications (stages 1-5).

Playback uses the same endpoints as the watch page (no login): the HLS
playlist URL comes from ``streamserver.php`` and comments arrive over the
WebSocket whose URL ``eventpubsuburl.php`` returns.  This is one stream and
one comment connection per playing program, the same load as the watch page.
No recording and no list polling.  Comment posting (stage 4) happens only
from the tab after the user confirms the destination and text.

The HLS segments answer 401 without the ``lvhls_ssid_<movie id>`` cookie set
when the playlist is read, so the playlist is fetched once here and the
cookie is handed to mpv as an HTTP header.  The cookie value is never logged
or included in errors.
"""
import hashlib
import hmac
import json
import os
import random
import re
import struct
import subprocess
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlparse, urlunparse

from . import svp
from .kick_overlay import Win32CommentOverlay, mpv_overlay_settings, use_win32_overlay
from .playback import asset_path, build_player_args
from .player_ipc import PlayerIPC

# Plain ids, plus prefixed ones such as c:name (TwitCasting accounts) and
# g:12345 (Google sign-in); about a third of live broadcasters use these.
USER_RE = re.compile(r'(?:[a-z]{1,3}:)?[A-Za-z0-9_][A-Za-z0-9_-]{0,63}')
USER_ID_RE = re.compile(r'(?:\d{1,32}|[a-z]{1,4}:[A-Za-z0-9_-]{1,40})')
MOVIE_PATH_RE = re.compile(r'/movie/(\d+)')
WS_URL_RE = re.compile(r'wss://[^\s"\'<>]+')
QUALITY_ORDER = ('high', 'medium', 'low')
# How often a playing stream re-checks that it is still live.  The handoff
# caps playback checks at about one light request per 30 seconds.
LIVE_CHECK_SECONDS = 30.0
# mpv sits idle (black, no file) when the stream cannot be opened; give it
# this long to start before treating the idle player as stalled.
IDLE_GRACE_SECONDS = 20.0
COMMENT_MAX_CHARS = 500
GIFT_LANES = 9
GIFT_MAX_ACTIVE = 32
GIFT_IMAGE_MAX_BYTES = 4 * 1024 * 1024
FLOWITEM_RE = re.compile(
    r'flowitem\(\s*"([^"]+)"\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)')


class TwitCastingError(ValueError):
    pass


def parse_user(value):
    """Broadcaster name from a bare name or a twitcasting.tv URL ('' if bad)."""
    text = str(value or '').strip()
    if not text:
        return ''
    if '://' in text or text.startswith('twitcasting.tv/') or text.startswith('www.twitcasting.tv/'):
        url = text if '://' in text else 'https://' + text
        parsed = urlparse(url)
        if parsed.hostname not in ('twitcasting.tv', 'www.twitcasting.tv'):
            return ''
        parts = [part for part in parsed.path.split('/') if part]
        if not parts:
            return ''
        text = unquote(parts[0])
    text = text.lstrip('@').strip()
    return text if USER_RE.fullmatch(text) else ''


def _text(value, limit=1000):
    return str(value).strip()[:limit] if isinstance(value, (str, int)) else ''


def clean_user_id(value):
    """TwitCasting user id (digits or prefixed like g:123 / c:name), or ''."""
    text = _text(value, 48)
    return text if USER_ID_RE.fullmatch(text) else ''


def _stream_url(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ('url', 'src', 'href'):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key].strip()
    return ''


def _https_twitcasting_url(url):
    parsed = urlparse(str(url or ''))
    host = parsed.hostname or ''
    return parsed.scheme == 'https' and (host == 'twitcasting.tv' or host.endswith('.twitcasting.tv'))


def parse_stream_payload(user, payload, preferred_quality='high'):
    """Normalize a streamserver.php reply into a stream dict.

    Raises TwitCastingError with a user-facing Japanese message when the
    broadcaster is offline or no playable HLS URL is present.  The dict never
    carries cookie values; those are attached separately by the client.
    """
    if not isinstance(payload, dict):
        raise TwitCastingError('ツイキャスの配信情報を読み取れませんでした。')
    movie = payload.get('movie') if isinstance(payload.get('movie'), dict) else {}
    movie_id = _text(movie.get('id'), 32)
    if not movie.get('live'):
        raise TwitCastingError('このツイキャス配信は現在配信していません。')
    hls = payload.get('tc-hls') if isinstance(payload.get('tc-hls'), dict) else {}
    streams = hls.get('streams') if isinstance(hls.get('streams'), dict) else {}
    quality = ''
    hls_url = ''
    order = ((preferred_quality,) + tuple(q for q in QUALITY_ORDER if q != preferred_quality)
             if preferred_quality in QUALITY_ORDER else QUALITY_ORDER)
    for name in order:
        candidate = _stream_url(streams.get(name))
        if candidate and _https_twitcasting_url(candidate):
            quality, hls_url = name, candidate
            break
    if not hls_url:
        raise TwitCastingError('ツイキャスの再生用URLを取得できませんでした。合言葉付き・メンバー限定の配信は対象外です。')
    author = ''
    for holder in (movie, payload):
        for key in ('author', 'name', 'screen_name', 'screenName', 'user_name'):
            author = _text(holder.get(key), 200)
            if author:
                break
        if author:
            break
    title = _text(movie.get('title') or movie.get('subtitle') or payload.get('title'), 500)
    stream = {'platform': 'twitcasting', 'user': user, 'author': author or user,
              'title': title, 'movie_id': movie_id, 'quality': quality,
              'hls_url': hls_url, 'state': 'playing', 'comments_visible': True}
    thumb = (_image_url(movie.get('small_thumbnail'))
             or _image_url(movie.get('large_thumbnail'))
             or _image_url(movie.get('thumbnail')))
    caster = payload.get('broadcaster') if isinstance(payload.get('broadcaster'), dict) else {}
    icon = _image_url(caster.get('image')) or _image_url(movie.get('author_image'))
    if thumb:
        stream['thumbnail'] = thumb
    if icon:
        stream['icon'] = icon
    return stream


def parse_comment_payload(payload):
    """Comment dicts from one WebSocket message ([] for gifts and others).

    Only the text and the author identifiers needed for NG filtering are
    kept; nothing is recorded to disk.
    """
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (ValueError, UnicodeError):
            return []
    if isinstance(payload, list):
        comments = []
        for item in payload:
            comments.extend(parse_comment_payload(item))
        return comments
    if not isinstance(payload, dict) or payload.get('type') != 'comment':
        return []
    text = _text(payload.get('message'), COMMENT_MAX_CHARS)
    text = ' '.join(text.split())
    if not text:
        return []
    author = payload.get('author') if isinstance(payload.get('author'), dict) else {}
    return [{'id': _text(payload.get('id'), 64), 'text': text,
             'author_id': _text(author.get('id'), 64),
             'author_name': _text(author.get('screenName') or author.get('name'), 200)}]


def comment_allowed(comment, settings):
    text = comment.get('text', '')
    for word in settings.get('ng_words') or []:
        if word and word in text:
            return False
    blocked = {str(user).casefold() for user in settings.get('ng_users') or []}
    return not ({comment.get('author_id', '').casefold(),
                 comment.get('author_name', '').casefold()} & blocked - {''})


def extract_websocket_url(body):
    """WebSocket URL from an eventpubsuburl.php reply (JSON or plain text)."""
    candidates = []
    if isinstance(body, dict):
        stack = [body]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                stack.extend(item.values())
            elif isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, str):
                candidates.append(item)
    elif isinstance(body, str):
        try:
            return extract_websocket_url(json.loads(body))
        except ValueError:
            candidates = WS_URL_RE.findall(body)
    for candidate in candidates:
        match = WS_URL_RE.search(candidate.strip())
        if not match:
            continue
        url = match.group(0)
        parsed = urlparse(url)
        host = parsed.hostname or ''
        if host == 'twitcasting.tv' or host.endswith('.twitcasting.tv'):
            query = dict(parse_qsl(parsed.query, keep_blank_values=True))
            query.setdefault('gift', '1')
            return urlunparse(parsed._replace(query=urlencode(query)))
    return ''


def parse_flowitem(command):
    """flowitem(...) effect dict, or None for other effects.

    Only the plain ``flowitem`` effect is reproduced; variants such as
    ``flowitemwithsteam`` and frame items fall back to the icon display
    (or are skipped for frames, see parse_gift_payload).
    """
    match = FLOWITEM_RE.search(str(command or ''))
    if not match:
        return None
    base = match.group(1).strip()
    if not _https_twitcasting_url(base):
        return None
    duration_ms, count, start, frames = (int(match.group(i)) for i in range(2, 6))
    return {'base_url': base,
            'duration_ms': max(500, min(15000, duration_ms)),
            'count': max(1, min(20, count)),
            'start': start,
            'frames': max(0, min(20, frames))}


def flowitem_image_urls(flow):
    """Image URL for each flowing item of a flowitem dict, in order.

    The official effect (ItemEffect.js) shows one still image per item:
    item ``i`` uses ``<base>_<(start + i) % frames + 1>.png``, or the base
    name itself when frames is 0.  The images are alternatives, not
    animation frames, so they are never cycled.
    """
    if not flow:
        return []
    if flow['frames'] <= 0:
        return [flow['base_url']] * flow['count']
    return [f"{flow['base_url']}_{(flow['start'] + index) % flow['frames'] + 1}.png"
            for index in range(flow['count'])]


def parse_gift_payload(payload):
    """Gift dicts from one WebSocket message ([] for comments and others).

    Gifts can arrive batched in a list.  Gifts with an empty item name
    (coin seeds, effect-only notices) and frame items are skipped, and
    sender information is deliberately not kept.
    """
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except (ValueError, UnicodeError):
            return []
    if isinstance(payload, list):
        gifts = []
        for item in payload:
            gifts.extend(parse_gift_payload(item))
        return gifts
    if not isinstance(payload, dict) or payload.get('type') != 'gift':
        return []
    item = payload.get('item') if isinstance(payload.get('item'), dict) else {}
    name = _text(item.get('name'), 200)
    if not name:
        return []
    command = _text(item.get('effectCommand'), 1000)
    if command.startswith('frameitem') or command.startswith('embeddeditem'):
        return []
    image = _text(item.get('image'), 1000)
    if image and not _https_twitcasting_url(image):
        image = ''
    flow = parse_flowitem(command)
    if not flow and not image:
        return []
    return [{'id': _text(payload.get('id'), 64), 'name': name,
             'image': image, 'effect_command': command, 'flow': flow}]


def png_dimensions(data):
    """(width, height) from PNG bytes, or None when not a sane PNG."""
    if not data or len(data) < 24 or data[:8] != b'\x89PNG\r\n\x1a\n':
        return None
    if data[12:16] != b'IHDR':
        return None
    width, height = struct.unpack('>II', data[16:24])
    if not (0 < width <= 4096 and 0 < height <= 1024):
        return None
    return width, height


def default_item_cache_dir():
    appdata = os.getenv('APPDATA')
    base = Path(appdata) if appdata else Path.home() / '.cache'
    return base / 'NicoLiveViewer' / 'twitcasting-item-cache'


class GiftImageCache:
    """Downloaded gift images, cached on disk as premultiplied BGRA.

    mpv's overlay-add wants premultiplied BGRA raw data, so each PNG is
    converted once with ffmpeg and reused from the cache afterwards;
    the same image is never downloaded or converted twice.
    """

    def __init__(self, session=None, cache_dir=None, ffmpeg_path='', runner=None):
        self.session = session
        self.cache_dir = Path(cache_dir) if cache_dir else default_item_cache_dir()
        self.ffmpeg_path = ffmpeg_path or 'ffmpeg'
        self.runner = runner or subprocess.run
        self._memory = {}
        self.last_error = ''
        self._lock = threading.Lock()

    def _session(self):
        if self.session is None:
            import requests
            self.session = requests.Session()
            self.session.headers.update(
                {'User-Agent': 'NicoLiveStudio (TwitCasting viewer)'})
        return self.session

    def get(self, url):
        """{'path','width','height','stride'} for overlay-add, or None."""
        if not _https_twitcasting_url(url):
            return None
        with self._lock:
            if url in self._memory:
                return self._memory[url]
            result = self._load(url)
            if result is not None:
                self._memory[url] = result
            return result

    def _load(self, url):
        digest = hashlib.sha256(url.encode('utf-8')).hexdigest()
        png_path = self.cache_dir / f'{digest}.png'
        bgra_path = self.cache_dir / f'{digest}.bgra'
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            if png_path.is_file():
                data = png_path.read_bytes()
            else:
                response = self._session().get(url, timeout=10)
                if getattr(response, 'status_code', 0) != 200:
                    return None
                data = response.content
                if not data or len(data) > GIFT_IMAGE_MAX_BYTES:
                    return None
                if not png_dimensions(data):
                    return None
                png_path.write_bytes(data)
            dimensions = png_dimensions(data)
            if not dimensions:
                return None
            width, height = dimensions
            expected = width * height * 4
            if not (bgra_path.is_file() and bgra_path.stat().st_size == expected):
                tmp_path = bgra_path.with_suffix('.tmp')
                completed = self.runner(
                    [str(self.ffmpeg_path), '-v', 'error', '-y', '-i', str(png_path),
                     '-vf', 'format=bgra,premultiply=inplace=1',
                     '-f', 'rawvideo', '-pix_fmt', 'bgra', str(tmp_path)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=30,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                if getattr(completed, 'returncode', 1) != 0 or not tmp_path.is_file() \
                        or tmp_path.stat().st_size != expected:
                    tmp_path.unlink(missing_ok=True)
                    return None
                os.replace(tmp_path, bgra_path)
            return {'path': str(bgra_path), 'width': width, 'height': height,
                    'stride': width * 4}
        except Exception as exc:  # display only; never stop playback
            self.last_error = type(exc).__name__
            return None


def flow_lane_y(lane, osd_height, image_height):
    """Top y for one of the 9 flow lanes."""
    lane_height = osd_height / GIFT_LANES
    return int(lane * lane_height + max(0.0, (lane_height - image_height) / 2))


def flow_x(progress, osd_width, image_width):
    """x while flowing right to left; progress 0..1 crosses the screen."""
    return int(osd_width - progress * (osd_width + image_width))


def float_position(progress, osd_width, osd_height, image_width, image_height, x_ratio):
    """(x, y) for an icon rising from the bottom."""
    x = int(max(0, min(osd_width - image_width,
                       x_ratio * osd_width - image_width / 2)))
    start_y = osd_height - image_height - int(osd_height * 0.04)
    y = int(start_y - progress * osd_height * 0.38)
    return x, max(0, y)


class GiftOverlay:
    """Animates gift images on mpv via overlay-add (ids 0..63).

    flowitem gifts flow right to left in one of 9 lanes with the duration
    varied by 0.5-2x, like the official effect; other gifts float their
    icon up from the bottom.  ``tick()`` is called about 30 times a second.
    """

    def __init__(self, send_ipc, osd_size, image_cache, rng=None, clock=None):
        self.send_ipc = send_ipc
        self.osd_size = osd_size
        self.image_cache = image_cache
        self.rng = rng or random.Random()
        self.clock = clock or time.monotonic
        self._active = []
        self._lock = threading.Lock()

    @property
    def active_count(self):
        with self._lock:
            return len(self._active)

    def add_gift(self, gift):
        """Fetch images (blocking; call from a worker thread) and queue."""
        flow = gift.get('flow')
        if flow:
            added = 0
            delay = 0.0
            for url in flowitem_image_urls(flow):
                image = self.image_cache.get(url)
                if not image:
                    continue
                duration = flow['duration_ms'] / 1000.0 * self.rng.uniform(0.5, 2.0)
                if self._queue('flow', [image], duration, delay=delay):
                    added += 1
                delay += duration * self.rng.random() / 5
            return added
        image = self.image_cache.get(gift.get('image', ''))
        if not image:
            return 0
        return 1 if self._queue('float', [image], 4.0) else 0

    def _queue(self, kind, images, duration, delay=0.0):
        with self._lock:
            if len(self._active) >= GIFT_MAX_ACTIVE:
                return False
            used = {entry['overlay_id'] for entry in self._active}
            overlay_id = next((i for i in range(64) if i not in used), None)
            if overlay_id is None:
                return False
            lane = self._free_lane() if kind == 'flow' else 0
            self._active.append({
                'kind': kind, 'images': images, 'duration': max(0.5, duration),
                'start': self.clock() + delay, 'overlay_id': overlay_id,
                'lane': lane, 'x_ratio': self.rng.uniform(0.08, 0.92),
                'shown': False})
            return True

    def _free_lane(self):
        busy = {entry['lane'] for entry in self._active if entry['kind'] == 'flow'}
        free = [lane for lane in range(GIFT_LANES) if lane not in busy]
        return self.rng.choice(free) if free else self.rng.randrange(GIFT_LANES)

    def clear(self):
        with self._lock:
            active, self._active = self._active, []
        for entry in active:
            if entry['shown']:
                self.send_ipc(['overlay-remove', entry['overlay_id']])

    def tick(self):
        now = self.clock()
        osd_width, osd_height = self.osd_size()
        if not osd_width or not osd_height:
            osd_width, osd_height = 1280, 720
        with self._lock:
            entries = list(self._active)
        finished = []
        for entry in entries:
            progress = (now - entry['start']) / entry['duration']
            if progress < 0:
                continue
            if progress >= 1:
                finished.append(entry)
                continue
            image = entry['images'][0]
            scale = osd_height / 720.0
            draw_w = max(1, int(image['width'] * scale))
            draw_h = max(1, int(image['height'] * scale))
            if entry['kind'] == 'flow':
                x = flow_x(progress, osd_width, draw_w)
                y = flow_lane_y(entry['lane'], osd_height, draw_h)
            else:
                x, y = float_position(progress, osd_width, osd_height,
                                      draw_w, draw_h, entry['x_ratio'])
            if self.send_ipc(['overlay-add', entry['overlay_id'], x, y,
                              image['path'], 0, 'bgra', image['width'],
                              image['height'], image['stride'], draw_w, draw_h]):
                entry['shown'] = True
        if finished:
            with self._lock:
                self._active = [e for e in self._active if e not in finished]
            for entry in finished:
                if entry['shown']:
                    self.send_ipc(['overlay-remove', entry['overlay_id']])


class TwitCastingClient:
    """Login-free reads for one broadcaster: stream info and comment socket."""

    def __init__(self, session=None):
        if session is None:
            import requests
            session = requests.Session()
            session.headers.update({'User-Agent': 'NicoLiveStudio (TwitCasting viewer)'})
        self.session = session

    def _get_json(self, url, params):
        try:
            response = self.session.get(url, params=params, timeout=10)
        except Exception as exc:  # requests errors carry no secrets here
            raise TwitCastingError('ツイキャスに接続できませんでした。') from exc
        if response.status_code != 200:
            raise TwitCastingError(
                f'ツイキャスの配信情報を取得できませんでした（HTTP {response.status_code}）。')
        try:
            return response.json()
        except ValueError as exc:
            raise TwitCastingError('ツイキャスの配信情報を読み取れませんでした。') from exc

    def stream_payload(self, user):
        return self._get_json(
            'https://twitcasting.tv/streamserver.php',
            {'target': user, 'mode': 'client', 'player': 'pc_web'})

    def fetch_stream(self, user, preferred_quality='high'):
        """Live stream dict plus the playlist cookie (name, value) for mpv."""
        stream = parse_stream_payload(
            user, self.stream_payload(user), preferred_quality=preferred_quality)
        stream['cookie'] = self.playlist_cookie(stream['hls_url'], stream['movie_id'])
        return stream

    def is_live(self, user, movie_id=''):
        try:
            payload = self.stream_payload(user)
        except TwitCastingError:
            return None  # unknown; a failed check must not end playback
        movie = payload.get('movie') if isinstance(payload.get('movie'), dict) else {}
        if not movie.get('live'):
            return False
        return not movie_id or _text(movie.get('id'), 32) == str(movie_id)

    def playlist_cookie(self, hls_url, movie_id=''):
        """Read the playlist once and return its lvhls cookie (name, value)."""
        wanted = f'lvhls_ssid_{movie_id}' if movie_id else ''
        try:
            response = self.session.get(hls_url, timeout=10, stream=True)
            try:
                cookies = list(response.cookies)
            finally:
                response.close()
        except Exception:
            cookies = []
        if not cookies:
            try:
                cookies = list(self.session.cookies)
            except Exception:
                cookies = []
        fallback = ('', '')
        for cookie in cookies:
            name = getattr(cookie, 'name', '')
            value = getattr(cookie, 'value', '')
            if not name.startswith('lvhls_ssid_') or not value:
                continue
            if name == wanted:
                return name, value
            fallback = (name, value)
        return fallback

    def comment_websocket_url(self, movie_id):
        try:
            response = self.session.post(
                'https://twitcasting.tv/eventpubsuburl.php',
                data={'movie_id': str(movie_id)}, timeout=10)
        except Exception as exc:
            raise TwitCastingError('ツイキャスのコメントに接続できませんでした。') from exc
        if response.status_code != 200:
            raise TwitCastingError(
                f'ツイキャスのコメントに接続できませんでした（HTTP {response.status_code}）。')
        try:
            body = response.json()
        except ValueError:
            body = response.text
        url = extract_websocket_url(body)
        if not url:
            raise TwitCastingError('ツイキャスのコメント接続先を取得できませんでした。')
        return url


def mpv_args(player_path, pipe, stream, svp_enabled=False):
    """mpv arguments for one TwitCasting stream (cookie value not logged)."""
    args = build_player_args(player_path, pipe, asset_path('comments.lua'),
                             svp_enabled=svp_enabled)
    # build_player_args ends with '-' (stdin); the HLS URL replaces it below.
    args = [arg for arg in args if arg != '-' and not arg.startswith('--title=')]
    title = stream.get('title') or stream.get('author') or stream.get('user', '')
    args += ['--cache-secs=10', f'--title=ツイキャス: {title}',
             f"--referrer=https://twitcasting.tv/{stream.get('user', '')}"]
    name, value = stream.get('cookie') or ('', '')
    if name and value:
        args.append(f'--http-header-fields=Cookie: {name}={value}')
    return args + [stream['hls_url']]


class TwitCastingPlayer:
    """One mpv process plus its comment WebSocket, with gentle recovery.

    If mpv exits while the stream is still live (for example the playlist
    cookie expired), the stream info is re-read and playback relaunches with
    widening waits.  A 30-second live check ends playback cleanly when the
    broadcast finishes.  ``on_event(kind, data)`` reports 'reconnecting',
    'recovered', 'ended' and 'failed'.
    """

    def __init__(self, stream, player_path, settings, on_event=None, client=None, use_svp=False):
        self.stream = dict(stream)
        self.player_path = player_path
        self.settings = dict(settings)
        self.on_event = on_event or (lambda kind, data=None: None)
        self.client = client or TwitCastingClient()
        self.use_svp = bool(use_svp)
        self.state = 'playing'
        self.comments_visible = bool(settings.get('twitcasting_comments_enabled', True)
                                     and settings.get('enabled', True))
        self.stream['comments_visible'] = self.comments_visible
        self.items_visible = bool(settings.get('twitcasting_items_enabled', True))
        self.stream['items_visible'] = self.items_visible
        # Per-player volume and mute, starting from the app settings.
        self.volume = int(settings.get('volume', 100))
        self.muted = bool(settings.get('muted', False))
        self._seen_gift_ids = []
        self._gift_overlay = GiftOverlay(
            self._send_ipc, self._osd_size,
            GiftImageCache(session=getattr(self.client, 'session', None),
                           ffmpeg_path=settings.get('ffmpeg_path', '')))
        self.process = None
        self.ipc = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._seen_comment_ids = []
        self._comment_generation = 0
        self._comment_socket = None
        self._win_overlay = None
        self._pipe_path = None
        self._threads = []

    @property
    def running(self):
        return not self._stop.is_set() and self.state != 'ended'

    def start(self):
        thread = threading.Thread(target=self._run, daemon=True,
                                  name='twitcasting-player')
        thread.start()
        self._threads.append(thread)
        overlay_thread = threading.Thread(target=self._overlay_loop, daemon=True,
                                          name='twitcasting-gifts')
        overlay_thread.start()
        self._threads.append(overlay_thread)
        return self

    def stop(self):
        self._stop.set()
        self._gift_overlay.clear()
        self._close_player()

    def apply_settings(self, settings):
        old_allowed = bool(self.settings.get('twitcasting_comments_enabled', True)
                           and self.settings.get('enabled', True))
        self.settings = dict(settings)
        new_allowed = bool(settings.get('twitcasting_comments_enabled', True)
                           and settings.get('enabled', True))
        if not new_allowed:
            self.set_comments_visible(False)
        elif not old_allowed and new_allowed:
            self.set_comments_visible(True)
        self.items_visible = bool(settings.get('twitcasting_items_enabled', True))
        self.stream['items_visible'] = self.items_visible
        if not self.items_visible:
            self._gift_overlay.clear()
        self._sync_win_overlay()
        self._send_config()

    def set_comments_visible(self, visible):
        self.comments_visible = bool(visible)
        self.stream['comments_visible'] = self.comments_visible
        self._send_config()
        if not self.comments_visible:
            if self._win_overlay is not None:
                self._win_overlay.clear()
            self._send_ipc(['script-message', 'nico-clear'])

    def toggle_comments(self):
        self.set_comments_visible(not self.comments_visible)
        return self.comments_visible

    def set_volume(self, volume):
        self.volume = max(0, min(100, int(round(float(volume)))))
        self._send_ipc(['set_property', 'volume', self.volume])

    def set_mute(self, muted):
        self.muted = bool(muted)
        self._send_ipc(['set_property', 'mute', self.muted])

    # -- internals -----------------------------------------------------
    def _emit(self, kind, data=None):
        try:
            self.on_event(kind, data)
        except Exception:
            pass

    def _send_ipc(self, command):
        ipc = self.ipc
        if not ipc:
            return False
        try:
            ipc.send(command)
            return True
        except (OSError, ValueError):
            return False

    def _sync_win_overlay(self):
        want = (use_win32_overlay(self.settings)
                and self.process is not None
                and self.process.poll() is None)
        if want:
            ov_cfg = mpv_overlay_settings(self.settings)
            if self._win_overlay is None:
                self._win_overlay = Win32CommentOverlay(
                    self.process.pid, ov_cfg,
                    is_alive=lambda: self.process is not None and self.process.poll() is None)
                self._win_overlay.start()
            else:
                self._win_overlay.configure(ov_cfg)
            if not self.comments_visible:
                self._win_overlay.clear()
        elif self._win_overlay is not None:
            self._win_overlay.stop()
            self._win_overlay = None

    def _send_config(self):
        config = {'font': self.settings.get('font', 'Meiryo'),
                  'size': self.settings.get('size', 28),
                  'enabled': self.comments_visible and self._win_overlay is None,
                  'fps': self.settings.get('fps', 120)}
        self._send_ipc(['script-message', 'nico-config',
                        json.dumps(config, ensure_ascii=False)])
        self._send_ipc(['set_property', 'volume', self.volume])
        self._send_ipc(['set_property', 'mute', self.muted])

    def _launch_mpv(self):
        use_svp = self.use_svp
        if use_svp:
            try:
                path = svp.player_path(self.settings.get('svp_player_path', ''))
                svp.check_pipe_available()
            except ValueError as exc:
                raise TwitCastingError(str(exc)) from exc
            pipe = svp.PIPE
            self._pipe_path = None
            env = svp.player_environment()
        else:
            path = self.player_path
            if os.name == 'nt':
                pipe = r'\\.\pipe\nicoview-twitcasting-' + uuid.uuid4().hex
                self._pipe_path = None
            else:
                pipe = str(Path(tempfile.gettempdir()) / f'nicoview-twitcasting-{uuid.uuid4().hex}.sock')
                self._pipe_path = Path(pipe)
            env = None
        args = mpv_args(path, pipe, self.stream, svp_enabled=use_svp)
        self.process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, env=env,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.ipc = PlayerIPC(pipe)
        self.ipc.connect(self._stop)
        if use_svp:
            try:
                svp.verify_server(self.ipc, self.process.pid)
            except ValueError as exc:
                raise TwitCastingError(str(exc)) from exc
        self.ipc.observe()
        self._send_ipc(['observe_property', 101, 'osd-width'])
        self._send_ipc(['observe_property', 102, 'osd-height'])
        self._send_ipc(['observe_property', 103, 'idle-active'])
        # Script registration completes asynchronously after player startup.
        self._stop.wait(0.3)
        self._sync_win_overlay()
        self._send_config()

    def _osd_size(self):
        snapshot = self.ipc.snapshot() if self.ipc else {}
        try:
            return int(snapshot.get('osd-width') or 0), int(snapshot.get('osd-height') or 0)
        except (TypeError, ValueError):
            return 0, 0

    def _overlay_loop(self):
        while not self._stop.wait(1 / 30):
            if self.items_visible and self.ipc:
                try:
                    self._gift_overlay.tick()
                except Exception:
                    pass  # gift display must never stop playback

    def _close_player(self):
        self._gift_overlay.clear()
        ov, self._win_overlay = self._win_overlay, None
        if ov is not None:
            ov.stop()
        sock, self._comment_socket = self._comment_socket, None
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        ipc, self.ipc = self.ipc, None
        if ipc:
            ipc.close()
        process = self.process
        if process and process.poll() is None:
            try:
                process.terminate()
                try:
                    process.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=1.0)
                    except subprocess.TimeoutExpired:
                        pass
            except OSError:
                pass
        if self._pipe_path:
            try:
                self._pipe_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._pipe_path = None

    def _run(self):
        backoff = 2.0
        first = True
        while not self._stop.is_set():
            try:
                if not first:
                    fresh = self.client.fetch_stream(
                        self.stream['user'],
                        preferred_quality=self.settings.get('twitcasting_quality', 'high'))
                    fresh['comments_visible'] = self.comments_visible
                    fresh['items_visible'] = self.items_visible
                    self.stream = fresh
                self._launch_mpv()
            except TwitCastingError as exc:
                if '配信していません' in str(exc):
                    self._finish('ended')
                else:
                    self._finish('failed', str(exc))
                return
            except (OSError, TimeoutError):
                self.state = 'reconnecting'
                self.stream['state'] = 'reconnecting'
                self._close_player()
                if self._stop.is_set():
                    return
                if not self._wait_backoff(backoff):
                    return
                backoff = min(60.0, backoff * 2)
                continue
            if not first:
                self.state = 'playing'
                self.stream['state'] = 'playing'
                self._emit('recovered')
            first = False
            self._comment_generation += 1
            comment_thread = threading.Thread(
                target=self._comment_loop, args=(self._comment_generation,),
                daemon=True, name='twitcasting-comments')
            comment_thread.start()
            session_started = time.monotonic()
            result = self._wait_player()
            self._close_player()
            if self._stop.is_set():
                return
            if result == 'ended':
                self._finish('ended')
                return
            if result == 'closed':
                # The user closed the mpv window (or quit it): stop, do
                # not reopen the player.
                self._finish('closed')
                return
            if time.monotonic() - session_started >= 30.0:
                backoff = 2.0
            # mpv exited on its own: relaunch only while still live.
            self.state = 'reconnecting'
            self.stream['state'] = 'reconnecting'
            self._emit('reconnecting')
            if not self._wait_backoff(backoff):
                return
            backoff = min(60.0, backoff * 2)

    def _wait_backoff(self, seconds):
        return not self._stop.wait(seconds)

    def _finish(self, state, message=''):
        self.state = state
        self.stream['state'] = state
        self._stop.set()
        self._close_player()
        self._emit(state, message)

    def _wait_player(self):
        """'ended' (broadcast over), 'closed' (user quit mpv) or 'stalled'.

        'stalled' means playback stopped by itself and the caller should
        check liveness and relaunch.
        """
        started = time.monotonic()
        next_check = started + LIVE_CHECK_SECONDS
        saw_playing = False
        while not self._stop.is_set():
            process = self.process
            if process is None:
                return 'stalled'
            code = process.poll()
            if code is not None:
                # mpv exits with 0 when the user closes its window or quits;
                # anything else is a crash worth a relaunch.
                return 'closed' if code == 0 else 'stalled'
            snapshot = self.ipc.snapshot() if self.ipc else {}
            if self._win_overlay is not None and isinstance(snapshot, dict):
                self._win_overlay.set_playback_state(
                    paused=snapshot.get('pause') is True,
                    speed=snapshot.get('speed') or 1.0)
            # With --idle=yes mpv stays open at EOF or after a failed open
            # (for example an expired playlist cookie) instead of exiting.
            if snapshot.get('eof-reached'):
                return 'stalled'
            idle = snapshot.get('idle-active')
            if idle is False:
                saw_playing = True
            elif idle is True and (saw_playing or
                                   time.monotonic() - started >= IDLE_GRACE_SECONDS):
                return 'stalled'
            if time.monotonic() >= next_check:
                next_check = time.monotonic() + LIVE_CHECK_SECONDS
                if self.client.is_live(self.stream['user'], self.stream.get('movie_id')) is False:
                    return 'ended'
            self._stop.wait(0.5)
        return 'stalled'

    def _comment_loop(self, generation):
        backoff = 2.0
        while (not self._stop.is_set() and self.state != 'ended'
               and generation == self._comment_generation):
            try:
                url = self.client.comment_websocket_url(self.stream.get('movie_id', ''))
                self._receive_comments(url, generation)
                backoff = 2.0
            except Exception:
                pass  # comment failures never stop playback; retry below
            if self._stop.wait(backoff):
                return
            backoff = min(60.0, backoff * 2)

    def _receive_comments(self, url, generation):
        import websocket
        socket = websocket.create_connection(url, timeout=15)
        self._comment_socket = socket
        try:
            socket.settimeout(5)
            while not self._stop.is_set() and generation == self._comment_generation:
                try:
                    payload = socket.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if payload in ('', None):
                    return
                for comment in parse_comment_payload(payload):
                    self._deliver_comment(comment)
                for gift in parse_gift_payload(payload):
                    self._deliver_gift(gift)
        finally:
            if self._comment_socket is socket:
                self._comment_socket = None
            try:
                socket.close()
            except Exception:
                pass

    def _deliver_comment(self, comment):
        if not self.comments_visible or not comment_allowed(comment, self.settings):
            return
        ident = comment.get('id')
        if ident:
            if ident in self._seen_comment_ids:
                return
            self._seen_comment_ids.append(ident)
            del self._seen_comment_ids[:-500]
        delay = float(self.settings.get('delay') or 0)
        if delay > 0:
            timer = threading.Timer(delay, self._send_comment, args=(comment['text'],))
            timer.daemon = True
            timer.start()
        else:
            self._send_comment(comment['text'])

    def _deliver_gift(self, gift):
        if not self.items_visible:
            return
        ident = gift.get('id')
        if ident:
            if ident in self._seen_gift_ids:
                return
            self._seen_gift_ids.append(ident)
            del self._seen_gift_ids[:-500]
        # Image download/conversion happens off the WebSocket thread.
        thread = threading.Thread(target=self._show_gift, args=(gift,),
                                  daemon=True, name='twitcasting-gift')
        thread.start()

    def _show_gift(self, gift):
        if self._stop.is_set() or not self.items_visible:
            return
        try:
            self._gift_overlay.add_gift(gift)
        except Exception:
            pass

    def _send_comment(self, text):
        if not self._stop.is_set() and self.comments_visible:
            if self._win_overlay is not None:
                self._win_overlay.add(text, color='FFFFFF')
            else:
                self._send_ipc(['script-message', 'nico-comment', text, 'FFFFFF'])


# --- Stage 3: discovery via the official API v2 ---------------------------
# GET /search/lives needs Authorization: either a user Bearer token (stage 4
# login) or Basic base64(ClientID:ClientSecret) for app-level calls.  The
# secret is never bundled with the app; the user registers their own app and
# enters the values locally, where they are stored encrypted (DPAPI on
# Windows, see credentials.py) and never logged or shown.
API_BASE = 'https://apiv2.twitcasting.tv'
SEARCH_TYPES = ('recommend', 'new', 'word')
_API_CREDENTIAL_RE = re.compile(r'[A-Za-z0-9._~+/=-]{8,256}')
_API_MAGIC = b'NICOVIEW-TWITCASTING-API-1\0'


def clean_api_credentials(client_id, client_secret):
    """(client_id, client_secret) if both look usable, else ('', '')."""
    client_id = str(client_id or '').strip()
    client_secret = str(client_secret or '').strip()
    if (_API_CREDENTIAL_RE.fullmatch(client_id)
            and _API_CREDENTIAL_RE.fullmatch(client_secret)):
        return client_id, client_secret
    return '', ''


class TwitCastingCredentialStore:
    """Encrypted local store for the user's own ClientID/ClientSecret."""

    def __init__(self, path):
        self.path = Path(path)

    def save(self, client_id, client_secret):
        client_id, client_secret = clean_api_credentials(client_id, client_secret)
        if not client_id:
            raise TwitCastingError(
                'ClientIDとClientSecretを確認してください。')
        from .credentials import protect
        payload = json.dumps(
            {'client_id': client_id, 'client_secret': client_secret}).encode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        try:
            tmp.write_bytes(_API_MAGIC + protect(payload))
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def load(self):
        """(client_id, client_secret), or ('', '') when unset/unreadable."""
        try:
            raw = self.path.read_bytes()
        except OSError:
            return '', ''
        try:
            if not raw.startswith(_API_MAGIC) or len(raw) > 65536:
                return '', ''
            from .credentials import unprotect
            data = json.loads(unprotect(raw[len(_API_MAGIC):]))
            if not isinstance(data, dict):
                return '', ''
            return clean_api_credentials(
                data.get('client_id'), data.get('client_secret'))
        except (ValueError, OSError, UnicodeError):
            return '', ''

    def delete(self):
        self.path.unlink(missing_ok=True)


# --- Stage 4: OAuth login (Implicit) and comment posting ------------------
# The token returns in the URL fragment (#access_token=...), which browsers
# never send to a server.  So the loopback callback page below reads its own
# fragment in JavaScript and posts it to this app on 127.0.0.1 only, then
# clears the fragment from the address bar.  The user registers exactly
# OAUTH_CALLBACK_URL as the Callback URL of their own app; no ClientSecret
# is used or bundled for login.  Tokens live 180 days with no refresh.
OAUTH_CALLBACK_HOST = '127.0.0.1'
OAUTH_CALLBACK_PORT = 49321
OAUTH_CALLBACK_PATH = '/twitcasting/callback'
OAUTH_CALLBACK_URL = (f'http://{OAUTH_CALLBACK_HOST}:{OAUTH_CALLBACK_PORT}'
                      f'{OAUTH_CALLBACK_PATH}')
OAUTH_TOKEN_PATH = OAUTH_CALLBACK_PATH + '/token'
OAUTH_MAX_EXPIRES_IN = 15552000  # 180 days
_ACCESS_TOKEN_RE = re.compile(r'[\x21-\x7e]{8,2048}')
_TOKEN_MAGIC = b'NICOVIEW-TWITCASTING-TOKEN-1\0'
COMMENT_POST_MAX_CHARS = 140


def clean_access_token(value):
    """The token if it looks usable, else ''.  Never logged anywhere."""
    token = str(value or '').strip()
    return token if _ACCESS_TOKEN_RE.fullmatch(token) else ''


def oauth_authorize_url(client_id, state):
    """Implicit authorize URL for the user's own registered app."""
    client_id = str(client_id or '').strip()
    state = str(state or '').strip()
    if not _API_CREDENTIAL_RE.fullmatch(client_id) or not state:
        raise TwitCastingError(
            'ツイキャスのログインには、開発者ページでアプリを登録して'
            'ClientIDを設定する必要があります。')
    query = urlencode({'client_id': client_id, 'response_type': 'token',
                       'state': state})
    return API_BASE + '/oauth2/authorize?' + query


def parse_oauth_params(params, expected_state):
    """(access_token, expires_in) from callback fragment parameters.

    Raises TwitCastingError when the user canceled, the state does not
    match this login attempt, or no usable token arrived.  Error messages
    never contain the token or state values.
    """
    params = params if isinstance(params, dict) else {}
    # TwitCasting reports a cancel as ?result=denied without a state.
    if str(params.get('result') or '') == 'denied':
        raise TwitCastingError('ツイキャスのログインがキャンセルされました。')
    keys = ','.join(sorted(str(k)[:32] for k in params.keys())) or 'なし'
    state = str(params.get('state') or '')
    if not state:
        raise TwitCastingError(
            f'ツイキャスのログイン結果を確認できませんでした（stateなし / 受信キー: {keys}）。'
            'もう一度ログインしてください。')
    if not hmac.compare_digest(state, str(expected_state or '')):
        raise TwitCastingError(
            f'ツイキャスのログイン結果を確認できませんでした（state不一致 / 受信キー: {keys}）。'
            'もう一度ログインしてください。')
    token_type = str(params.get('token_type') or 'bearer').lower()
    token = clean_access_token(params.get('access_token'))
    if token_type != 'bearer':
        raise TwitCastingError(
            f'ツイキャスのログイン結果を確認できませんでした（token_type不正 / 受信キー: {keys}）。'
            'もう一度ログインしてください。')
    if not token:
        raw_len = len(str(params.get('access_token') or ''))
        raise TwitCastingError(
            f'ツイキャスのログイン結果を確認できませんでした（token形式エラー: 長さ{raw_len} / 受信キー: {keys}）。'
            'もう一度ログインしてください。')
    try:
        expires_in = int(params.get('expires_in') or OAUTH_MAX_EXPIRES_IN)
    except (TypeError, ValueError):
        expires_in = OAUTH_MAX_EXPIRES_IN
    return token, max(60, min(OAUTH_MAX_EXPIRES_IN, expires_in))


class TwitCastingTokenStore:
    """Encrypted local store for the login token (DPAPI on Windows)."""

    def __init__(self, path):
        self.path = Path(path)

    def save(self, access_token, expires_at, user_id='', screen_id='',
             name=''):
        token = clean_access_token(access_token)
        if not token:
            raise TwitCastingError(
                'ツイキャスのログイン結果を確認できませんでした。'
                'もう一度ログインしてください。')
        from .credentials import protect
        payload = json.dumps({
            'access_token': token,
            'expires_at': float(expires_at or 0),
            'user_id': clean_user_id(user_id),
            'screen_id': parse_user(screen_id),
            'name': _text(name, 200),
        }).encode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        try:
            tmp.write_bytes(_TOKEN_MAGIC + protect(payload))
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def load(self):
        """Saved login dict, or {} when unset/unreadable/expired shape."""
        try:
            raw = self.path.read_bytes()
        except OSError:
            return {}
        try:
            if not raw.startswith(_TOKEN_MAGIC) or len(raw) > 65536:
                return {}
            from .credentials import unprotect
            data = json.loads(unprotect(raw[len(_TOKEN_MAGIC):]))
            if not isinstance(data, dict):
                return {}
            token = clean_access_token(data.get('access_token'))
            if not token:
                return {}
            return {
                'access_token': token,
                'expires_at': float(data.get('expires_at') or 0),
                'user_id': clean_user_id(data.get('user_id')),
                'screen_id': parse_user(data.get('screen_id')),
                'name': _text(data.get('name'), 200),
            }
        except (ValueError, OSError, UnicodeError):
            return {}

    def delete(self):
        self.path.unlink(missing_ok=True)


_CALLBACK_PAGE = """<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<title>NicoLive Studio</title></head>
<body><p id="msg">ログイン結果をアプリへ渡しています…</p>
<script>
(function () {
  var body = {};
  [location.search.replace(/^\\?/, ''), location.hash.replace(/^#/, '')].forEach(function (part) {
    new URLSearchParams(part).forEach(function (value, key) { body[key] = value; });
  });
  history.replaceState(null, '', location.pathname);
  fetch(location.pathname.replace(/\\/$/, '') + '/token', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(body)
  }).then(function (response) {
    if (response.ok) {
      document.getElementById('msg').textContent =
        'ログイン結果をアプリへ渡しました。このタブを閉じてください。';
      return;
    }
    return response.text().then(function (text) {
      document.getElementById('msg').textContent =
        text || 'ログイン結果を渡せませんでした。アプリでもう一度ログインしてください。';
    });
  }).catch(function () {
    document.getElementById('msg').textContent =
      'ログイン結果を渡せませんでした。アプリでもう一度ログインしてください。';
  });
})();
</script></body></html>
"""


class OAuthCallbackReceiver:
    """One-shot loopback receiver for the Implicit callback fragment."""

    def __init__(self, expected_state, host=OAUTH_CALLBACK_HOST,
                 port=OAUTH_CALLBACK_PORT):
        self.expected_state = str(expected_state or '')
        self.host = host
        self.port = int(port)
        self._server = None
        self._done = threading.Event()
        self._closed = threading.Event()
        self._result = None
        self._error = ''

    @property
    def callback_url(self):
        port = self._server.server_address[1] if self._server else self.port
        return f'http://{self.host}:{port}{OAUTH_CALLBACK_PATH}'

    def start(self):
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # never log paths or values
                pass

            def _send(self, status, body, content_type):
                data = body.encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Referrer-Policy', 'no-referrer')
                self.send_header(
                    'Content-Security-Policy',
                    "default-src 'none'; script-src 'unsafe-inline'; "
                    "connect-src 'self'")
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if urlparse(self.path).path.rstrip('/') != OAUTH_CALLBACK_PATH:
                    self._send(404, 'not found', 'text/plain; charset=utf-8')
                    return
                self._send(200, _CALLBACK_PAGE, 'text/html; charset=utf-8')

            def do_POST(self):
                if urlparse(self.path).path != OAUTH_TOKEN_PATH:
                    self._send(404, 'not found', 'text/plain; charset=utf-8')
                    return
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > 8192:
                    self._send(400, 'bad request',
                               'text/plain; charset=utf-8')
                    return
                try:
                    params = json.loads(
                        self.rfile.read(length).decode('utf-8'))
                    if not isinstance(params, dict):
                        raise ValueError('not an object')
                    receiver._result = parse_oauth_params(
                        params, receiver.expected_state)
                except TwitCastingError as exc:
                    receiver._error = str(exc)
                    receiver._done.set()
                    self._send(400, receiver._error,
                               'text/plain; charset=utf-8')
                    return
                except (ValueError, UnicodeError):
                    receiver._error = (
                        'ツイキャスのログイン結果を確認できませんでした。'
                        'もう一度ログインしてください。')
                    receiver._done.set()
                    self._send(400, 'login failed',
                               'text/plain; charset=utf-8')
                    return
                receiver._done.set()
                self._send(200, 'ok', 'text/plain; charset=utf-8')

        try:
            self._server = HTTPServer((self.host, self.port), Handler)
        except OSError as exc:
            raise TwitCastingError(
                'ツイキャスのログイン受付を開始できませんでした。'
                'ポート49321が使われていないか確認してください。') from exc
        self._server.timeout = 0.5
        return self

    def wait(self, timeout=300):
        """(access_token, expires_in); raises on cancel/timeout/close."""
        if self._server is None:
            self.start()
        deadline = time.monotonic() + max(1, float(timeout))
        try:
            while not self._done.is_set():
                if self._closed.is_set():
                    raise TwitCastingError(
                        'ツイキャスのログインがキャンセルされました。')
                if time.monotonic() >= deadline:
                    raise TwitCastingError(
                        'ツイキャスのログインが時間切れになりました。'
                        'もう一度ログインしてください。')
                self._server.handle_request()
        finally:
            self._server.server_close()
            self._server = None
        if self._error:
            raise TwitCastingError(self._error)
        return self._result

    def close(self):
        self._closed.set()



def _image_url(value):
    """HTTPS image URL on a TwitCasting host, else ''.

    The official API returns plain-http thumbnail/icon URLs on
    *.twitcasting.tv / *.moi.st hosts; upgrade those to https and drop
    anything else so the list never fetches arbitrary hosts.
    """
    parsed = urlparse(_text(value, 1000))
    host = parsed.hostname or ''
    if parsed.scheme not in ('http', 'https') or parsed.username or parsed.password:
        return ''
    if not (host == 'twitcasting.tv' or host.endswith('.twitcasting.tv')
            or host == 'moi.st' or host.endswith('.moi.st')):
        return ''
    return urlunparse(parsed._replace(scheme='https'))


def _count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def parse_search_payload(payload):
    """Discovery rows from a search/lives reply ([] when malformed).

    Only what the list shows is kept (title/subtitle, author, counts,
    category/tags, elapsed time and the thumbnail/icon URLs); profile
    text and owner comments are not retained.  Password-protected and
    members-only streams are flagged so the UI can mark them unsupported
    instead of trying to play them.
    """
    rows = []
    movies = payload.get('movies') if isinstance(payload, dict) else None
    if not isinstance(movies, list):
        return rows
    for item in movies[:100]:
        if not isinstance(item, dict):
            continue
        movie = item.get('movie') if isinstance(item.get('movie'), dict) else {}
        caster = (item.get('broadcaster')
                  if isinstance(item.get('broadcaster'), dict) else {})
        user = parse_user(_text(caster.get('screen_id'), 64))
        if not user or not movie.get('is_live', True):
            continue
        tags = item.get('tags') if isinstance(item.get('tags'), list) else []
        rows.append({
            'movie_id': (_text(movie.get('id'), 32)
                         if str(movie.get('id') or '').isdigit() else ''),
            'user_id': clean_user_id(caster.get('id')),
            'user': user,
            'author': _text(caster.get('name'), 200) or user,
            'title': _text(movie.get('title') or movie.get('subtitle'), 500),
            'subtitle': _text(movie.get('subtitle'), 200),
            'viewers': _count(movie.get('current_view_count')),
            'comments': _count(movie.get('comment_count')),
            'category': _text(movie.get('category'), 100),
            'tags': [_text(tag, 50) for tag in tags[:8] if _text(tag, 50)],
            'duration': _count(movie.get('duration')),
            'created': _count(movie.get('created')),
            'thumbnail': (_image_url(movie.get('small_thumbnail'))
                          or _image_url(movie.get('large_thumbnail'))),
            'icon': _image_url(caster.get('image')),
            'protected': bool(movie.get('is_protected')),
            'membership': bool(movie.get('is_membership')),
            'collabo': bool(movie.get('is_collabo')),
        })
    return rows


DISCOVERY_SORTS = ('recommend', 'viewers', 'comments', 'newest')


def filter_discovery_rows(rows, query='', sort='recommend'):
    """Local filter/sort for the discovery list (no extra API calls).

    Like the Kick list filters: narrowing and reordering happen on the
    rows already fetched, so typing never hits the server.
    """
    words = [word.casefold() for word in str(query or '').split() if word]
    shown = []
    for row in rows or []:
        if words:
            haystack = ' '.join([
                str(row.get('author', '')), str(row.get('user', '')),
                str(row.get('title', '')), str(row.get('subtitle', '')),
                str(row.get('category', '')),
                ' '.join(row.get('tags') or [])]).casefold()
            if not all(word in haystack for word in words):
                continue
        shown.append(row)
    if sort == 'viewers':
        shown.sort(key=lambda row: -_count(row.get('viewers')))
    elif sort == 'comments':
        shown.sort(key=lambda row: -_count(row.get('comments')))
    elif sort == 'newest':
        shown.sort(key=lambda row: -_count(row.get('created')))
    return shown


class TwitCastingApiClient:
    """Official API v2 client (discovery, login check, comment posting)."""

    def __init__(self, session=None, client_id='', client_secret='',
                 access_token=''):
        if session is None:
            import requests
            session = requests.Session()
            session.headers.update(
                {'User-Agent': 'NicoLiveStudio (TwitCasting viewer)'})
        self.session = session
        self.client_id, self.client_secret = clean_api_credentials(
            client_id, client_secret)
        self.access_token = clean_access_token(access_token)

    @property
    def configured(self):
        return bool(self.access_token or self.client_id)

    def _authorization(self):
        if self.access_token:
            return 'Bearer ' + self.access_token
        if self.client_id:
            import base64
            raw = f'{self.client_id}:{self.client_secret}'.encode()
            return 'Basic ' + base64.b64encode(raw).decode('ascii')
        return ''

    def search_lives(self, search_type='recommend', context='', limit=50):
        """(rows, rate_remaining) for one manual search/lives request."""
        if search_type not in SEARCH_TYPES:
            raise TwitCastingError('ツイキャスの検索種別を確認してください。')
        context = ' '.join(str(context or '').split())[:200]
        if search_type == 'word' and not context:
            raise TwitCastingError('ツイキャスの検索ワードを入力してください。')
        authorization = self._authorization()
        if not authorization:
            raise TwitCastingError(
                'ツイキャスの番組探しには、開発者ページでアプリを登録して'
                'ClientIDとClientSecretを設定する必要があります。')
        params = {'type': search_type, 'lang': 'ja',
                  'limit': max(1, min(100, int(limit)))}
        if search_type == 'word':
            params['context'] = context
        try:
            response = self.session.get(
                API_BASE + '/search/lives', params=params, timeout=10,
                headers={'X-Api-Version': '2.0',
                         'Authorization': authorization,
                         'Accept': 'application/json'})
        except Exception as exc:  # never surface headers/credentials
            raise TwitCastingError('ツイキャスに接続できませんでした。') from exc
        remaining = None
        headers = getattr(response, 'headers', None) or {}
        try:
            remaining = int(headers.get('X-RateLimit-Remaining'))
        except (TypeError, ValueError):
            remaining = None
        if response.status_code == 403 and remaining == 0:
            raise TwitCastingError(
                'ツイキャスのAPI利用回数の上限に達しました。'
                '少し待ってから更新してください。')
        if response.status_code in (401, 403):
            raise TwitCastingError(
                'ツイキャスのClientIDとClientSecretを確認してください。')
        if response.status_code != 200:
            raise TwitCastingError(
                f'ツイキャスの番組一覧を取得できませんでした'
                f'（HTTP {response.status_code}）。')
        try:
            payload = response.json()
        except ValueError as exc:
            raise TwitCastingError(
                'ツイキャスの番組一覧を読み取れませんでした。') from exc
        return parse_search_payload(payload), remaining

    @staticmethod
    def _rate_remaining(response):
        headers = getattr(response, 'headers', None) or {}
        try:
            return int(headers.get('X-RateLimit-Remaining'))
        except (TypeError, ValueError):
            return None

    def verify_credentials(self):
        """(user dict, rate_remaining) for the logged-in user.

        Only id/screen_id/name are kept.  Called once right after login,
        never on a timer.
        """
        if not self.access_token:
            raise TwitCastingError('ツイキャスにログインしてください。')
        try:
            response = self.session.get(
                API_BASE + '/verify_credentials', timeout=10,
                headers={'X-Api-Version': '2.0',
                         'Authorization': 'Bearer ' + self.access_token,
                         'Accept': 'application/json'})
        except Exception as exc:  # never surface headers/credentials
            raise TwitCastingError('ツイキャスに接続できませんでした。') from exc
        remaining = self._rate_remaining(response)
        if response.status_code == 403 and remaining == 0:
            raise TwitCastingError(
                'ツイキャスのAPI利用回数の上限に達しました。'
                '少し待ってから更新してください。')
        if response.status_code in (401, 403):
            raise TwitCastingError(
                'ツイキャスのログインを確認できませんでした。'
                'もう一度ログインしてください。')
        if response.status_code != 200:
            raise TwitCastingError(
                f'ツイキャスのログインを確認できませんでした'
                f'（HTTP {response.status_code}）。')
        try:
            payload = response.json()
        except ValueError as exc:
            raise TwitCastingError(
                'ツイキャスのログインを確認できませんでした。') from exc
        user = payload.get('user') if isinstance(payload, dict) else None
        if not isinstance(user, dict):
            raise TwitCastingError(
                'ツイキャスのログインを確認できませんでした。')
        return {
            'user_id': clean_user_id(user.get('id')),
            'screen_id': parse_user(user.get('screen_id')),
            'name': _text(user.get('name'), 200),
        }, remaining

    def supporting(self, user_id):
        """(supporting broadcasters, rate_remaining), paged 20 at a time.

        Read only at startup/login/manual refresh -- never on a timer.
        Stops early when the rate-limit remainder runs low.
        """
        if not self.access_token:
            raise TwitCastingError('ツイキャスにログインしてください。')
        user_id = clean_user_id(user_id)
        if not user_id:
            raise TwitCastingError(
                'ツイキャスのログインを確認できませんでした。'
                'もう一度ログインしてください。')
        users, seen, remaining = [], set(), None
        for page in range(SUPPORTING_MAX_PAGES):
            try:
                response = self.session.get(
                    f'{API_BASE}/users/{quote(user_id, safe=":")}/supporting',
                    params={'offset': page * SUPPORTING_PAGE_SIZE,
                            'limit': SUPPORTING_PAGE_SIZE},
                    timeout=10,
                    headers={'X-Api-Version': '2.0',
                             'Authorization': 'Bearer ' + self.access_token,
                             'Accept': 'application/json'})
            except Exception as exc:  # never surface headers/credentials
                raise TwitCastingError(
                    'ツイキャスに接続できませんでした。') from exc
            remaining = self._rate_remaining(response)
            if response.status_code == 403 and remaining == 0:
                raise TwitCastingError(
                    'ツイキャスのAPI利用回数の上限に達しました。'
                    '少し待ってから更新してください。')
            if response.status_code in (401, 403):
                raise TwitCastingError(
                    'ツイキャスのログインを確認できませんでした。'
                    'もう一度ログインしてください。')
            if response.status_code != 200:
                raise TwitCastingError(
                    'サポート中の一覧を取得できませんでした'
                    f'（HTTP {response.status_code}）。')
            try:
                payload = response.json()
            except ValueError as exc:
                raise TwitCastingError(
                    'サポート中の一覧を読み取れませんでした。') from exc
            batch = parse_supporting_payload(payload)
            for entry in batch:
                key = entry.get('user_id') or entry.get('user')
                if key and key not in seen:
                    seen.add(key)
                    users.append(entry)
            if len(batch) < SUPPORTING_PAGE_SIZE:
                break
            if remaining is not None and remaining <= 2:
                break
        return users, remaining

    def post_comment(self, movie_id, comment):
        """Post one comment; returns (comment_id, rate_remaining).

        The caller (the tab) must already have shown the destination and
        text to the user and received an explicit confirmation.  Errors
        never contain the token or the comment text.
        """
        if not self.access_token:
            raise TwitCastingError('ツイキャスにログインしてください。')
        movie_id = str(movie_id or '').strip()
        if not movie_id.isdigit() or len(movie_id) > 20:
            raise TwitCastingError(
                'コメントを投稿する配信を確認できませんでした。')
        comment = str(comment or '').strip()
        if not comment or len(comment) > COMMENT_POST_MAX_CHARS:
            raise TwitCastingError(
                'コメントは1〜140文字で入力してください。')
        try:
            response = self.session.post(
                f'{API_BASE}/movies/{movie_id}/comments', timeout=10,
                json={'comment': comment, 'sns': 'none'},
                headers={'X-Api-Version': '2.0',
                         'Authorization': 'Bearer ' + self.access_token,
                         'Accept': 'application/json',
                         'Content-Type': 'application/json'})
        except Exception as exc:  # never surface headers/credentials
            raise TwitCastingError('ツイキャスに接続できませんでした。') from exc
        remaining = self._rate_remaining(response)
        if response.status_code == 403 and remaining == 0:
            raise TwitCastingError(
                'ツイキャスのAPI利用回数の上限に達しました。'
                '少し待ってから更新してください。')
        if response.status_code in (401, 403):
            raise TwitCastingError(
                'ツイキャスのログインを確認してください。'
                'コメント投稿には書き込み許可（Write）が必要です。')
        if response.status_code == 404:
            raise TwitCastingError(
                'コメントを投稿する配信が見つかりませんでした。'
                '配信が終わっていないか確認してください。')
        if response.status_code in (400, 422):
            raise TwitCastingError(
                'コメントを投稿できませんでした。'
                '同じ文の連投や送りすぎでないか確認してください。')
        if response.status_code not in (200, 201):
            raise TwitCastingError(
                f'ツイキャスへコメントを投稿できませんでした'
                f'（HTTP {response.status_code}）。')
        comment_id = ''
        try:
            payload = response.json()
            posted = payload.get('comment') if isinstance(payload, dict) else None
            if isinstance(posted, dict):
                comment_id = _text(posted.get('id'), 32)
        except ValueError:
            pass  # a 201 with an unreadable body still posted
        return comment_id, remaining


# --- Stage 5: live-start notifications for supported broadcasters -------
# One Realtime WebSocket (wss://realtime.twitcasting.tv/lives) carries
# every new live movie; only broadcasters in the supporting list are
# notified.  No WebHook/FCM/latest-movie imitation and no polling: the
# supporting list is read at startup/login/manual refresh, and after a
# reconnect (at most once per 5 minutes, enforced by the caller) one
# search/lives?type=new&limit=100 read picks up starts missed meanwhile.
REALTIME_URL = 'wss://realtime.twitcasting.tv/lives'
SUPPORTING_PAGE_SIZE = 20
SUPPORTING_MAX_PAGES = 50


def parse_supporting_payload(payload):
    """Supporting broadcasters from one /users/:id/supporting reply.

    Only id/screen_id/name are kept; profile text is not retained.
    """
    users = []
    items = None
    if isinstance(payload, dict):
        for key in ('users', 'supporting', 'supporters'):
            if isinstance(payload.get(key), list):
                items = payload[key]
                break
    if not isinstance(items, list):
        return users
    for item in items[:100]:
        if not isinstance(item, dict):
            continue
        user = item.get('user') if isinstance(item.get('user'), dict) else item
        screen_id = parse_user(_text(user.get('screen_id'), 64))
        user_id = clean_user_id(user.get('id'))
        if not screen_id and not user_id:
            continue
        entry = {'user_id': user_id, 'user': screen_id,
                 'author': _text(user.get('name'), 200) or screen_id}
        if bool(user.get('is_live')):
            entry['is_live'] = True
        icon = _image_url(user.get('image'))
        if icon:
            entry['icon'] = icon
        users.append(entry)
    return users


def parse_realtime_payload(payload):
    """Live-start rows from one Realtime message ([] when malformed).

    The stream carries the same shape as search/lives items
    ({"movie": ..., "broadcaster": ...}); a bare movie object and a
    list of items are accepted too, so a shape change degrades to
    "no notification" instead of crashing the watcher.
    """
    if isinstance(payload, (str, bytes)):
        try:
            payload = json.loads(payload)
        except ValueError:
            return []
    if isinstance(payload, list):
        rows = []
        for item in payload[:100]:
            rows.extend(parse_realtime_payload(item))
        return rows
    if not isinstance(payload, dict):
        return []
    if isinstance(payload.get('movies'), list):
        return parse_search_payload(payload)
    if isinstance(payload.get('movie'), dict):
        return parse_search_payload({'movies': [payload]})
    if payload.get('id') is not None and (
            payload.get('is_live') is not None
            or payload.get('user_id') is not None):
        # Bare movie: no broadcaster block, match by movie.user_id.
        rows = parse_search_payload({'movies': [{
            'movie': payload,
            'broadcaster': {'id': payload.get('user_id'),
                            'screen_id': payload.get('screen_id', '')},
            'tags': payload.get('tags') or []}]})
        if rows:
            return rows
        # No screen_id: keep an id-only row so supporting matching by
        # user_id still works; the toast needs a screen_id to play, so
        # the caller drops rows without one.
        if not payload.get('is_live', True):
            return []
        return [{
            'movie_id': (_text(payload.get('id'), 32)
                         if str(payload.get('id') or '').isdigit() else ''),
            'user_id': clean_user_id(payload.get('user_id')),
            'user': '', 'author': '',
            'title': _text(payload.get('title')
                           or payload.get('subtitle'), 500),
            'subtitle': _text(payload.get('subtitle'), 200),
            'viewers': _count(payload.get('current_view_count')),
            'comments': _count(payload.get('comment_count')),
            'category': _text(payload.get('category'), 100),
            'tags': [], 'duration': _count(payload.get('duration')),
            'created': _count(payload.get('created')),
            'thumbnail': (_image_url(payload.get('small_thumbnail'))
                          or _image_url(payload.get('large_thumbnail'))),
            'icon': '',
            'protected': bool(payload.get('is_protected')),
            'membership': bool(payload.get('is_membership')),
            'collabo': bool(payload.get('is_collabo')),
        }]
    return []


def supporting_keys(supporting):
    """(user_ids, screen_ids) sets for matching Realtime rows."""
    user_ids, screen_ids = set(), set()
    for entry in supporting or []:
        if not isinstance(entry, dict):
            continue
        if entry.get('user_id'):
            user_ids.add(str(entry['user_id']))
        if entry.get('user'):
            screen_ids.add(str(entry['user']).casefold())
    return user_ids, screen_ids


def is_supported_row(row, user_ids, screen_ids):
    if row.get('user_id') and str(row['user_id']) in user_ids:
        return True
    return bool(row.get('user')
                and str(row['user']).casefold() in screen_ids)


def catchup_rows(rows, supporting, seen_movie_ids=(), since=0):
    """Supported starts from a reconnect catch-up read.

    Only rows created at/after ``since`` (the disconnect time, with a
    minute of slack) that were not already notified; password-protected
    and members-only streams are skipped like everywhere else.
    """
    user_ids, screen_ids = supporting_keys(supporting)
    seen = {str(item) for item in seen_movie_ids or ()}
    picked = []
    for row in rows or []:
        if row.get('protected') or row.get('membership'):
            continue
        if not is_supported_row(row, user_ids, screen_ids):
            continue
        movie_id = str(row.get('movie_id') or '')
        if movie_id and movie_id in seen:
            continue
        created = _count(row.get('created'))
        if since and created and created < since - 60:
            continue
        picked.append(row)
    return picked


class TwitCastingLiveWatcher(threading.Thread):
    """Realtime live-start push filtered to supported broadcasters.

    One socket, reconnecting with widening backoff (2s to 60s).  The
    token travels in the Authorization header, never in the URL, and
    is never logged.  ``received`` counts every row seen (for the
    volume check the handoff asks for) without recording who sent it.
    """

    def __init__(self, access_token, supporting, on_live,
                 on_reconnect=None, ws_factory=None):
        super().__init__(daemon=True, name='twitcasting-live-watch')
        self._token = clean_access_token(access_token)
        self.user_ids, self.screen_ids = supporting_keys(supporting)
        self.on_live = on_live
        self.on_reconnect = on_reconnect
        self._ws_factory = ws_factory
        self.stop_event = threading.Event()
        self._socket = None
        self._seen_movie_ids = []
        self.received = 0
        self.matched = 0

    def stop(self):
        self.stop_event.set()
        sock = self._socket
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def run(self):
        if not self._token or not (self.user_ids or self.screen_ids):
            return
        backoff = 2.0
        connections = 0
        disconnected_at = 0.0
        while not self.stop_event.is_set():
            try:
                self._session(connections, disconnected_at)
                backoff = 2.0
            except Exception:
                pass  # reconnect below; details may carry the token
            connections += 1
            disconnected_at = time.time()
            if self.stop_event.wait(backoff):
                return
            backoff = min(60.0, backoff * 2)

    def _session(self, connections, disconnected_at):
        factory = self._ws_factory
        if factory is None:
            import websocket
            factory = websocket.create_connection
        socket = factory(
            REALTIME_URL, timeout=15,
            header=['Authorization: Bearer ' + self._token,
                    'User-Agent: NicoLiveStudio (TwitCasting viewer)'])
        self._socket = socket
        try:
            socket.settimeout(35)
            if connections and self.on_reconnect \
                    and not self.stop_event.is_set():
                self.on_reconnect(disconnected_at)
            while not self.stop_event.is_set():
                try:
                    payload = socket.recv()
                except Exception as exc:
                    if exc.__class__.__name__ == 'WebSocketTimeoutException':
                        continue
                    raise
                if payload in ('', None):
                    return
                for row in parse_realtime_payload(payload):
                    self.received += 1
                    self._deliver(row)
        finally:
            self._socket = None
            try:
                socket.close()
            except Exception:
                pass

    def _deliver(self, row):
        if row.get('protected') or row.get('membership'):
            return
        if not is_supported_row(row, self.user_ids, self.screen_ids):
            return
        movie_id = str(row.get('movie_id') or '')
        if movie_id:
            if movie_id in self._seen_movie_ids:
                return
            self._seen_movie_ids.append(movie_id)
            del self._seen_movie_ids[:-2000]
        self.matched += 1
        self.on_live(row)
