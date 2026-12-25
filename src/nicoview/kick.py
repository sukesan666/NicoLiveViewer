"""Kick live playback support: channel/popular/search/followed reads,
MPC-BE launch arguments, ASS comment subtitles and realtime chat.

Kick has no desktop WebPush like Niconico's: the official API delivers
livestream.status.updated only as a webhook to a public URL configured
per registered app, which a desktop app cannot terminate. Live-start
detection therefore rides Kick's realtime (Pusher) channel events for
the followed channels the user enabled; that is a push-style socket,
not polling. Playback uses the public HLS playback_url at the highest
quality (the master playlist); subscriber-only streams are not
attempted. Recording is intentionally not implemented.
"""
import json
from collections import deque
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from urllib.parse import quote, unquote, urlsplit
import uuid

import requests
import websocket

from .credentials import protect, unprotect

SLUG_RE = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_-]{0,63}')
HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
           'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36',
           'Accept': 'application/json'}

# Kick's web player reports watch time over this websocket; the client
# token is the public one shipped in kick.com's own scripts.
VIEWER_CLIENT_TOKEN = 'e1393935a959b4020a4491574f6490129f678acdaa92760471263db43487f823'
VIEWER_TOKEN_URL = 'https://websockets.kick.com/viewer/v1/token'
VIEWER_WS_URL = 'wss://websockets.kick.com/viewer/v1/connect'
DEFAULT_WATCH_INTERVAL = 120

# Language tags Kick attaches to livestreams (ISO codes); the UI offers
# these plus "all". Filtering also matches a free-text language value.
LANGUAGES = ('ja', 'en', 'ko', 'zh', 'es', 'pt', 'tr', 'ru', 'de', 'fr',
             'ar', 'id', 'th', 'vi', 'hi', 'it', 'pl', 'nl', 'sv', 'fi')


class KickError(ValueError):
    """Safe, user-facing message."""


class KickLoginRequired(KickError):
    """The saved Kick session is missing or no longer accepted."""


def parse_slug(value):
    """Accept a slug or a kick.com channel URL; return the slug or ''."""
    text = str(value or '').strip()
    if SLUG_RE.fullmatch(text):
        return text.lower()
    try:
        url = urlsplit(text if '://' in text else 'https://' + text)
    except ValueError:
        return ''
    if url.hostname not in ('kick.com', 'www.kick.com'):
        return ''
    parts = [p for p in url.path.split('/') if p]
    if len(parts) == 1 and SLUG_RE.fullmatch(parts[0]):
        return parts[0].lower()
    return ''


def _text(value, limit=1000):
    return str(value or '').strip()[:limit]


def _int(value):
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, number)


def _https_url(value, hosts=None):
    text = _text(value, 4000)
    try:
        url = urlsplit(text)
    except ValueError:
        return ''
    try:
        port = url.port
    except ValueError:
        return ''
    if url.scheme != 'https' or url.username or url.password or port not in (None, 443):
        return ''
    host = url.hostname or ''
    if hosts and not any(host == d or host.endswith('.' + d) for d in hosts):
        return ''
    return text


def _tags(value):
    result = []
    if isinstance(value, list):
        for item in value[:32]:
            if isinstance(item, dict):
                name = _text(item.get('name') or item.get('slug'), 100)
            else:
                name = _text(item, 100)
            if name and name not in result:
                result.append(name)
    return result


def normalize_stream(item, channel=None):
    """One live stream dict from the several Kick payload shapes."""
    if not isinstance(item, dict):
        return None
    channel = channel if isinstance(channel, dict) else {}
    chan = item.get('channel') if isinstance(item.get('channel'), dict) else channel
    user = chan.get('user') if isinstance(chan.get('user'), dict) else {}
    slug = parse_slug(chan.get('slug') or item.get('slug') or user.get('username'))
    if not slug:
        return None
    live = item.get('livestream') if isinstance(item.get('livestream'), dict) else item
    categories = (live.get('categories') or chan.get('categories')
                  or chan.get('recentCategories') or [])
    if isinstance(live.get('category'), dict):
        categories = [live['category']]
    category = ''
    if isinstance(categories, list) and categories and isinstance(categories[0], dict):
        category = _text(categories[0].get('name'), 200)
    thumbnail = live.get('thumbnail')
    if isinstance(thumbnail, dict):
        thumbnail = thumbnail.get('url') or thumbnail.get('src')
    tags = _tags(live.get('tags') or live.get('custom_tags') or chan.get('tags'))
    language = _text(live.get('language') or chan.get('language'), 32).lower()
    if language and language not in tags:
        tags.append(language)
    is_live_val = live.get('is_live')
    if is_live_val is None:
        is_live_val = live.get('isLive')
    if is_live_val is None:
        is_live_val = chan.get('is_live')
    if is_live_val is None:
        is_live_val = chan.get('isLive', True)
    img_hosts = ('kick.com', 'amazonaws.com', 'cloudfront.net')
    return {
        'platform': 'kick', 'slug': slug,
        'channel_id': _int(chan.get('id') or item.get('channel_id')),
        'chatroom_id': _int((chan.get('chatroom') or {}).get('id')
                            if isinstance(chan.get('chatroom'), dict) else 0),
        'author': _text(user.get('username') or chan.get('username') or slug, 200),
        'title': _text(live.get('session_title') or live.get('title')
                       or chan.get('session_title') or slug),
        'viewers': _int(live.get('viewer_count') or live.get('viewers')),
        'language': language, 'category': category, 'tags': tags,
        'thumbnail': _https_url(thumbnail, img_hosts),
        'icon': _https_url(user.get('profile_pic') or user.get('profile_picture')
                           or user.get('profilePic') or chan.get('profile_pic')
                           or chan.get('profilePic'), img_hosts),
        'url': 'https://kick.com/' + slug,
        'is_live': bool(is_live_val) and live is not None,
        'playback_url': _https_url(chan.get('playback_url') or live.get('playback_url')),
        'subscriber_only': bool(live.get('is_subscriber_only')
                                or chan.get('subscriber_only')),
    }


def normalize_followed(item):
    """One followed channel: the flat followed-page entry or a nested channel."""
    if not isinstance(item, dict):
        return None
    if 'channel_slug' not in item:
        stream = normalize_stream(item.get('livestream') or {}, item)
        if stream:
            stream['is_live'] = isinstance(item.get('livestream'), dict) \
                or bool(item.get('is_live'))
        return stream
    slug = parse_slug(item.get('channel_slug'))
    if not slug:
        return None
    category = _text(item.get('category_name'), 200)
    return {
        'platform': 'kick', 'slug': slug,
        'channel_id': _int(item.get('channel_id')), 'chatroom_id': 0,
        'author': _text(item.get('user_username') or slug, 200),
        'title': _text(item.get('session_title') or slug),
        'viewers': _int(item.get('viewer_count')),
        'language': '', 'category': category, 'tags': [],
        'thumbnail': '',
        'icon': _https_url(item.get('profile_picture') or item.get('profilePic'),
                           ('kick.com', 'amazonaws.com', 'cloudfront.net')),
        'url': 'https://kick.com/' + slug,
        'is_live': bool(item.get('is_live')),
        'playback_url': '', 'subscriber_only': False,
    }


def normalize_gamification_level(data):
    """Normalized global user level & XP progress from web.kick.com."""
    d = data.get('data') if isinstance(data, dict) and isinstance(data.get('data'), dict) else (
        data if isinstance(data, dict) else {})
    badge = d.get('badge') if isinstance(d.get('badge'), dict) else {}
    prog = _int(d.get('progress_xp'))
    rem = _int(d.get('xp_to_next_level'))
    span = prog + rem
    img_hosts = ('kick.com', 'amazonaws.com', 'cloudfront.net')
    return {
        'level': _int(d.get('level')),
        'progress_xp': prog,
        'xp_to_next_level': rem,
        'total_xp': _int(d.get('total_xp')),
        'level_percent': int(prog * 100 // span) if span > 0 else 0,
        'badge_url': _https_url(badge.get('image_url') or badge.get('animated_image_url'), img_hosts),
    }


def normalize_gamification_streak(data):
    """Normalized daily watch-streak info from web.kick.com."""
    d = data.get('data') if isinstance(data, dict) and isinstance(data.get('data'), dict) else (
        data if isinstance(data, dict) else {})
    recharge = d.get('recharge') if isinstance(d.get('recharge'), dict) else {}
    return {
        'current_streak': _int(d.get('current_streak')),
        'recharge_balance': _int(recharge.get('balance')),
    }


def normalize_challenge(item):
    """Normalized daily / weekly / event reward challenge from web.kick.com."""
    if not isinstance(item, dict):
        return None
    cid = _text(item.get('id'), 80)
    if not re.fullmatch(r'[A-Za-z0-9_-]{4,80}', cid):
        return None
    cond = item.get('condition') if isinstance(item.get('condition'), dict) else {}
    win = item.get('winner') if isinstance(item.get('winner'), dict) else {}
    cons = item.get('consolation') if isinstance(item.get('consolation'), dict) else {}
    wt_obj = win.get('watch_time') if isinstance(win.get('watch_time'), dict) else {}
    active = item.get('active_period') if isinstance(item.get('active_period'), dict) else {}
    window = item.get('window') if isinstance(item.get('window'), dict) else {}
    img_hosts = ('kick.com', 'amazonaws.com', 'cloudfront.net')
    bonus = _int(wt_obj.get('watch_time_minutes')) or _int(cons.get('watch_time_minutes'))
    return {
        'id': cid,
        'name': _text(item.get('name'), 120) or cid,
        'description': _text(item.get('description'), 300),
        'recurrence': _text(item.get('recurrence'), 32).lower(),
        'featured': bool(item.get('featured')) or bool(active),
        'contributes_to_streak': bool(item.get('contributes_to_streak')),
        'status': _text(item.get('status'), 32).lower(),
        'progress': _int(cond.get('progress')),
        'threshold': max(1, _int(cond.get('threshold')) or 1),
        'condition_type': _text(cond.get('type'), 40),
        'window_starts_at': _text(window.get('starts_at'), 64),
        'window_ends_at': _text(window.get('ends_at'), 64),
        'event_ends_at': _text(active.get('ends_at'), 64),
        'winner_thumbnail': _https_url(
            win.get('thumbnail_url') or win.get('card_url') or win.get('image_url'), img_hosts),
        'winner_rarity': _text(win.get('rarity'), 32).lower(),
        'bonus_minutes': bonus,
        'is_duplicate': bool(_int(cons.get('watch_time_minutes'))),
    }


def filter_streams(streams, query='', language='', gender='', tag=''):
    """Client-side filter for name/language/gender/tag search.

    Kick exposes no gender metadata, so gender is matched against tags
    and category text (the agreed fallback)."""
    query = str(query or '').strip().casefold()
    language = str(language or '').strip().casefold()
    gender = str(gender or '').strip().casefold()
    tag = str(tag or '').strip().casefold()
    gender_words = {'female': ('female', 'girl', 'woman', 'women', '女性', '女子'),
                    'male': ('male', 'boy', 'man', 'men', '男性', '男子')}
    result = []
    for stream in streams:
        haystack = ' '.join([stream.get('author', ''), stream.get('slug', ''),
                             stream.get('title', ''), stream.get('category', ''),
                             ' '.join(stream.get('tags', []))]).casefold()
        if query and query not in haystack:
            continue
        if language and language not in (stream.get('language', ''),
                                         *[t.casefold() for t in stream.get('tags', [])]):
            continue
        if tag and tag not in haystack:
            continue
        if gender in gender_words:
            words = set(re.findall(r'[a-z]+', haystack))
            if not (words & set(gender_words[gender])
                    or any(w in haystack for w in gender_words[gender]
                           if not w.isascii())):
                continue
        result.append(stream)
    return result


class KickClient:
    def __init__(self, cookies=None, session=None):
        self.http = session or requests.Session()
        self.http.trust_env = False
        self.cookies = list(cookies or [])

    def close(self):
        try:
            self.http.close()
        except Exception:
            pass

    def _cookie(self, name):
        for c in self.cookies:
            if isinstance(c, dict) and c.get('name') == name and c.get('value'):
                return c['value']
        return ''

    def auth_headers(self):
        """Headers the kick.com web app sends to its own API.

        The API authenticates with the session_token cookie value
        (URL-decoded) as a Bearer token; cookies alone are answered with
        401. The XSRF token and kick.com origin satisfy the web session
        checks for the same request."""
        headers = {'Origin': 'https://kick.com', 'Referer': 'https://kick.com/'}
        cookie = '; '.join(f"{c['name']}={c['value']}" for c in self.cookies
                           if isinstance(c, dict) and c.get('name') and c.get('value'))
        if cookie:
            headers['Cookie'] = cookie
        token = unquote(self._cookie('session_token'))
        if token:
            headers['Authorization'] = 'Bearer ' + token
        xsrf = unquote(self._cookie('XSRF-TOKEN'))
        if xsrf:
            headers['X-XSRF-TOKEN'] = xsrf
        return headers

    def _get(self, url, params=None, auth=False, extra_headers=None):
        headers = dict(HEADERS)
        if auth:
            headers.update(self.auth_headers())
        if extra_headers:
            headers.update(extra_headers)
        try:
            response = self.http.get(url, params=params, headers=headers,
                                     timeout=(5, 15), allow_redirects=False)
        except requests.RequestException:
            raise KickError('Kickに接続できませんでした。') from None
        if auth and response.status_code in (401, 419):
            raise KickLoginRequired('Kickのログインが切れています。Kickタブからログインし直してください。')
        if response.status_code in (401, 403):
            raise KickError('Kickからアクセスが拒否されました。時間をおいて再試行してください。')
        if response.status_code == 429:
            raise KickError('Kickからアクセス制限されました。時間をおいて再試行してください。')
        if response.status_code != 200:
            raise KickError(f'Kickの情報を取得できませんでした。(HTTP {response.status_code})')
        try:
            return response.json()
        except ValueError:
            raise KickError('Kickの応答を読み取れませんでした。') from None

    def emotes(self, slug):
        """Stamp groups usable in a channel's chat, in Kick's own order:
        [{'name': 'xqc' | 'Global' | 'Emojis', 'emotes': [{'id', 'name',
        'subscribers_only'}]}]."""
        slug = parse_slug(slug)
        if not slug:
            raise KickError('Kickの配信者名またはURLを確認してください。')
        url = f'https://kick.com/emotes/{slug}'
        # A logged-in session also returns the viewer's own Collectibles
        # (daily / event stamps); fall back to the public list on any refusal.
        if has_kick_session(self.cookies):
            try:
                data = self._get(url, auth=True)
            except KickError:
                data = self._get(url)
        else:
            data = self._get(url)
        groups = []
        for group in data if isinstance(data, list) else []:
            if not isinstance(group, dict):
                continue
            items = []
            for emote in group.get('emotes') or []:
                if not isinstance(emote, dict):
                    continue
                emote_id, name = _int(emote.get('id')), _text(emote.get('name'), 60)
                if emote_id and re.fullmatch(r'[A-Za-z0-9_-]{1,60}', name or ''):
                    items.append({'id': str(emote_id), 'name': name,
                                  'subscribers_only': bool(emote.get('subscribers_only'))})
            label = _text(group.get('name') or group.get('slug'), 60)
            if items and label:
                groups.append({'name': label, 'emotes': items})
        return groups

    def send_message(self, chatroom_id, content):
        """Post one chat line as the logged-in user (stamps as [emote:id:name])."""
        content = str(content or '').replace('\r', ' ').replace('\n', ' ').strip()
        if not content:
            raise KickError('コメントを入力してください。')
        if len(content) > MESSAGE_LIMIT:
            raise KickError(f'コメントは{MESSAGE_LIMIT}文字以内にしてください。')
        if not _int(chatroom_id):
            raise KickError('この配信のチャット欄が見つかりません。')
        if not has_kick_session(self.cookies):
            raise KickLoginRequired('コメント投稿にはKickへのログインが必要です。')
        headers = dict(HEADERS, **self.auth_headers())
        headers.update({'Content-Type': 'application/json', 'Accept': 'application/json'})
        try:
            response = self.http.post(
                f'https://kick.com/api/v2/messages/send/{_int(chatroom_id)}',
                json={'content': content, 'type': 'message', 'message_ref': str(uuid.uuid4())},
                headers=headers, timeout=(5, 15), allow_redirects=False)
        except requests.RequestException:
            raise KickError('Kickに接続できませんでした。投稿されたか分からないため、チャット欄を確認してください。') from None
        if response.status_code in (200, 201):
            return True
        try:
            body = response.json()
        except ValueError:
            body = {}
        detail = kick_error_text(body)
        if response.status_code in (401, 419) or 'not authenticated' in detail.lower():
            raise KickLoginRequired('Kickのログインが切れています。Kickタブからログインし直してください。')
        if response.status_code == 429:
            raise KickError('投稿が速すぎます。少し待ってから送ってください。')
        raise KickError(f'Kickが投稿を受け付けませんでした: {detail}' if detail
                        else f'Kickが投稿を受け付けませんでした。(HTTP {response.status_code})')

    def channel(self, slug):
        slug = parse_slug(slug)
        if not slug:
            raise KickError('Kickの配信者名またはURLを確認してください。')
        data = self._get('https://kick.com/api/v2/channels/' + quote(slug))
        if not isinstance(data, dict):
            raise KickError('Kickのチャンネル情報を読み取れませんでした。')
        stream = normalize_stream(data.get('livestream') or {}, data)
        if stream is None:
            stream = normalize_stream({}, data)
        if stream is None:
            raise KickError('Kickのチャンネル情報を読み取れませんでした。')
        stream['is_live'] = isinstance(data.get('livestream'), dict)
        if not stream['playback_url']:
            stream['playback_url'] = _https_url(data.get('playback_url'))
        return stream

    def channel_watch_info(self, slug):
        """{'channel_id', 'livestream_id', 'vod_id'} Kick's watch tracking
        needs, or None when the channel is not live."""
        slug = parse_slug(slug)
        if not slug:
            return None
        data = self._get('https://kick.com/api/v2/channels/' + quote(slug) + '/info')
        if not isinstance(data, dict):
            return None
        live = data.get('livestream') if isinstance(data.get('livestream'), dict) else {}
        info = {'channel_id': _int(data.get('id')), 'livestream_id': _int(live.get('id')),
                'vod_id': _text(live.get('vod_id'), 120)}
        return info if all(info.values()) else None

    def watch_tracking_interval(self):
        """Seconds between watch-time events, as Kick's own settings say."""
        try:
            data = self._get('https://kick.com/api/internal/settings/global')
        except KickError:
            return DEFAULT_WATCH_INTERVAL
        body = data.get('data') if isinstance(data, dict) and isinstance(data.get('data'), dict) else data
        events = body.get('events') if isinstance(body, dict) else None
        entry = events.get('tracking.user.watch.livestream') if isinstance(events, dict) else None
        interval = _int(entry.get('interval')) if isinstance(entry, dict) else 0
        return max(30, min(600, interval)) if interval else DEFAULT_WATCH_INTERVAL

    def viewer_token(self):
        """Short-lived token for Kick's viewer websocket (never logged)."""
        if not has_kick_session(self.cookies):
            raise KickLoginRequired('視聴時間の記録にはKickへのログインが必要です。')
        data = self._get(VIEWER_TOKEN_URL, auth=True,
                         extra_headers={'X-CLIENT-TOKEN': VIEWER_CLIENT_TOKEN})
        body = data.get('data') if isinstance(data, dict) and isinstance(data.get('data'), dict) else data
        return _text(body.get('token'), 256) if isinstance(body, dict) else ''

    def _web_api(self, method, path, body=None):
        """Authenticated request to https://web.kick.com/api{path}."""
        if not has_kick_session(self.cookies):
            raise KickLoginRequired('Kickへのログインが必要です。')
        url = 'https://web.kick.com/api' + path
        headers = dict(HEADERS, **self.auth_headers())
        headers.update({'Accept': 'application/json', 'x-app-platform': 'web'})
        try:
            if method == 'GET':
                response = self.http.get(url, headers=headers, timeout=(5, 15), allow_redirects=False)
            else:
                kwargs = {'headers': headers, 'timeout': (5, 15), 'allow_redirects': False}
                if body is not None:
                    kwargs['json'] = body
                response = self.http.post(url, **kwargs)
        except requests.RequestException:
            raise KickError('Kickに接続できませんでした。') from None
        if response.status_code in (401, 419):
            raise KickLoginRequired('Kickのログインが切れています。Kickタブからログインし直してください。')
        if response.status_code == 429:
            raise KickError('Kickからアクセス制限されました。時間をおいて再試行してください。')
        if response.status_code not in (200, 201):
            try:
                detail = kick_error_text(response.json())
            except ValueError:
                detail = ''
            raise KickError(detail or f'Kickの情報を取得できませんでした。(HTTP {response.status_code})')
        try:
            return response.json()
        except ValueError:
            return {}

    def gamification_overview(self):
        """Logged-in user's global level, daily streak, and active stamp rewards."""
        level_data = self._web_api('GET', '/v1/gamification/user/level')
        chal_data = self._web_api('GET', '/v1/gamification/challenges')
        try:
            streak_data = self._web_api('GET', '/v1/gamification/streak')
            streak = normalize_gamification_streak(streak_data)
        except KickLoginRequired:
            raise
        except KickError:
            streak = {'current_streak': 0, 'recharge_balance': 0}
        raw_list = chal_data.get('data') if isinstance(chal_data, dict) else chal_data
        challenges = []
        for item in raw_list if isinstance(raw_list, list) else []:
            norm = normalize_challenge(item)
            if norm:
                challenges.append(norm)
        order = {'claimable': 0, 'in_progress': 1, 'claimed': 2}
        challenges.sort(key=lambda c: (
            order.get(c['status'], 3),
            0 if c['featured'] else 1,
            0 if c['recurrence'] == 'daily' else 1,
        ))
        return {
            'level': normalize_gamification_level(level_data),
            'streak': streak,
            'challenges': challenges,
        }

    def claim_challenge(self, challenge_id):
        """Claim a completed daily / weekly / event reward challenge."""
        cid = _text(challenge_id, 80)
        if not re.fullmatch(r'[A-Za-z0-9_-]{4,80}', cid):
            raise KickError('報酬IDを確認できませんでした。')
        res = self._web_api('POST', f'/v1/gamification/challenges/{quote(cid, safe="")}/claim')
        try:
            boxed = self._web_api('GET', '/v1/rewards/boxed')
            bdata = boxed.get('data') if isinstance(boxed, dict) and isinstance(boxed.get('data'), dict) else boxed
            rewards = bdata.get('rewards') if isinstance(bdata, dict) else []
            ids = [str(r['id']) for r in (rewards or []) if isinstance(r, dict) and r.get('id')]
            if ids:
                self._web_api('POST', '/v1/rewards/mark-unboxed', body={'ids': ids})
        except KickError:
            pass
        payload = res.get('data') if isinstance(res, dict) and isinstance(res.get('data'), dict) else (
            res if isinstance(res, dict) else {})
        return normalize_challenge({
            'id': cid,
            'name': payload.get('name') or cid,
            'status': 'claimed',
            'condition': payload.get('condition') or {},
            'winner': payload.get('winner') or {},
            'consolation': payload.get('consolation') or {},
        })

    def popular(self, limit=100, language=''):
        """Live streams by viewer count, optionally filtered server-side by language.

        web.kick.com/api/v1/livestreams needs an explicit sort (a missing
        or old 'desc' sort is answered 400) and nests the list under
        data.livestreams."""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 100
        params = {'limit': max(1, min(100, limit)), 'sort': 'viewer_count_desc'}
        lang = _text(language, 16).lower()
        if lang and lang.isalpha():
            params['language'] = lang
        data = self._get('https://web.kick.com/api/v1/livestreams', params=params)
        items = data.get('data') if isinstance(data, dict) else data
        if isinstance(items, dict):
            items = items.get('livestreams')
        if not isinstance(items, list):
            raise KickError('Kickの人気配信を取得できませんでした。')
        streams = [normalize_stream(item) for item in items]
        streams = [s for s in streams if s]
        streams.sort(key=lambda s: -s['viewers'])
        return streams

    def search(self, query):
        query = _text(query, 200)
        if not query:
            return []
        data = self._get('https://kick.com/api/search',
                         params={'searched_word': query})
        channels = []
        if isinstance(data, dict):
            nested = data.get('data')
            channels = data.get('channels') or \
                (nested.get('channels') if isinstance(nested, dict) else None) or []
        streams = []
        seen = set()
        for item in channels if isinstance(channels, list) else []:
            if not isinstance(item, dict) or item.get('is_banned'):
                continue
            stream = normalize_stream(item.get('livestream') or {}, item)
            if stream and stream['slug'] not in seen:
                seen.add(stream['slug'])
                stream['is_live'] = (isinstance(item.get('livestream'), dict)
                                     or bool(item.get('is_live'))
                                     or bool(item.get('isLive')))
                streams.append(stream)
        streams.sort(key=lambda s: (not s['is_live'], -s['viewers']))
        return streams

    def current_user(self):
        """The signed-in Kick user, or None when the session is not logged in.

        /api/v1/user answers an anonymous request with 200 and an empty
        object, so the body (not the status) decides."""
        if not self._cookie('session_token'):
            return None
        try:
            data = self._get('https://kick.com/api/v1/user', auth=True)
        except KickLoginRequired:
            return None
        if isinstance(data, dict) and (data.get('id') or data.get('username')):
            return {'id': data.get('id'), 'username': _text(data.get('username'), 100)}
        return None

    def followed(self, max_pages=100):
        """Followed channels, live ones first.

        /api/v2/channels/followed pages five flat entries at a time
        ({nextCursor, channels:[{channel_slug, user_username, ...}]});
        older nested channel/livestream shapes are still accepted."""
        if not self._cookie('session_token'):
            raise KickLoginRequired('Kickのログインが必要です。')
        result = []
        seen = set()
        cursor = None
        for _ in range(max_pages):
            params = {'cursor': cursor} if cursor is not None else None
            data = self._get('https://kick.com/api/v2/channels/followed',
                             params=params, auth=True)
            items = data if isinstance(data, list) else \
                (data.get('channels') or data.get('data') or []) if isinstance(data, dict) else []
            for item in items if isinstance(items, list) else []:
                stream = normalize_followed(item)
                if stream and stream['slug'] not in seen:
                    seen.add(stream['slug'])
                    result.append(stream)
            following = data.get('nextCursor') if isinstance(data, dict) else None
            if isinstance(following, str) and following.strip().isdigit():
                following = int(following.strip())
            if not items or not isinstance(following, int) \
                    or isinstance(following, bool) or following <= (cursor or 0):
                break
            cursor = following
        result.sort(key=lambda s: (not s['is_live'], -s['viewers'],
                                   s['author'].casefold()))
        return result


# --- Kick browser-login session (same method as Niconico: app-owned
# browser profile, harvest cookies, DPAPI at rest) -----------------------

KICK_COOKIE_NAMES = ('session_token', 'kick_session', 'laravel_session',
                     'auth_token', 'remember_web', 'XSRF-TOKEN')
_MAGIC = b'NICOVIEW-KICK-SESSION-1\0'


MESSAGE_LIMIT = 500


def kick_error_text(body):
    """Kick's own error message from a JSON error response, shortened."""
    if not isinstance(body, dict):
        return ''
    status = body.get('status') if isinstance(body.get('status'), dict) else {}
    text = body.get('message') or status.get('message') or ''
    errors = body.get('errors')
    if isinstance(errors, dict):
        for value in errors.values():
            if isinstance(value, list) and value:
                text = value[0]
                break
    return _text(text, 200)


def expand_emote_names(text, emotes):
    """Turn :name: into Kick's [emote:id:name] for stamps in emotes
    ({name: id}); unknown names stay as typed."""
    def replace(match):
        emote_id = emotes.get(match.group(1))
        return f'[emote:{emote_id}:{match.group(1)}]' if emote_id else match.group(0)
    return re.sub(r':([A-Za-z0-9_-]{1,60}):', replace, str(text or ''))


def clean_kick_cookies(cookies):
    result = []
    if not isinstance(cookies, list):
        return result
    for cookie in cookies[:64]:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get('name')
        if name not in KICK_COOKIE_NAMES and not (
                isinstance(name, str) and name.startswith('remember_web')):
            continue
        if cookie.get('domain') not in ('.kick.com', 'kick.com'):
            continue
        value = cookie.get('value')
        if not isinstance(value, str) or not value or len(value) > 8192 \
                or any(ord(ch) < 33 or ord(ch) > 126 for ch in value):
            continue
        try:
            expires = float(cookie.get('expires')
                            if cookie.get('expires') is not None else -1)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(expires) or (0 <= expires <= time.time()):
            continue
        if any(old['name'] == name for old in result):
            continue
        result.append(dict(name=name, value=value, domain=cookie['domain'],
                           path='/', secure=True,
                           expires=int(expires) if expires > 0 else None))
    return result


def has_kick_session(cookies):
    # Only session_token is issued by a completed login; kick_session and
    # XSRF-TOKEN are also given to anonymous visitors.
    return any(c['name'] == 'session_token' for c in clean_kick_cookies(cookies))


class KickSessionStore:
    def __init__(self, path):
        self.path = Path(path)

    def save(self, cookies):
        cookies = clean_kick_cookies(cookies)
        if not has_kick_session(cookies):
            raise ValueError('有効なKickログインセッションがありません。')
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        try:
            tmp.write_bytes(_MAGIC + protect(json.dumps(cookies).encode()))
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def load(self):
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return []
        try:
            if not raw.startswith(_MAGIC) or len(raw) > 131072:
                raise ValueError()
            data = json.loads(unprotect(raw[len(_MAGIC):]))
            if isinstance(data, list):
                for cookie in data:
                    if isinstance(cookie, dict) and cookie.get('expires') is None:
                        cookie['expires'] = -1
            cookies = clean_kick_cookies(data)
            return cookies if has_kick_session(cookies) else []
        except (ValueError, OSError, UnicodeError):
            return []

    def delete(self):
        self.path.unlink(missing_ok=True)


# --- MPC-BE / madVR / SVP integration & playback ---------------------

MADVR_CLSID = '{E1A8B82A-32CE-4B0D-BE0D-AA68C772E423}'
AVISYNTH_FILTER_CLSID = '{E5E2C1A6-C90F-4247-8BF5-604FB180A932}'
VAPOURSYNTH_FILTER_CLSID = '{3AB7506B-FC4A-4144-8EE3-A97FAB4F9CB3}'
SVP_FILTERS = {
    'avisynth': ('AviSynth Filter', AVISYNTH_FILTER_CLSID,
                 'avisynth_filter_64.ax', 'avisynth_filter_32.ax'),
    'vapoursynth': ('VapourSynth Filter', VAPOURSYNTH_FILTER_CLSID,
                    'vapoursynth_filter_64.ax', ''),
}
SVP_FILTER_CLSIDS = {AVISYNTH_FILTER_CLSID.upper(), VAPOURSYNTH_FILTER_CLSID.upper()}
SVP_FILTER_NAMES = {'avisynth filter', 'vapoursynth filter'}
VIDEO_MEDIA_TYPE = ('{73646976-0000-0010-8000-00AA00389B71}'
                    '{00000000-0000-0000-0000-000000000000}')
MPC_RENDERER_MPCVR = 5
MPC_RENDERER_MADVR = 7
MPC_EXTERNAL_MERIT = 0x00200001


def _bundled_roots():
    """Folders next to the app: the packaged exe's folder, or the source checkout."""
    import sys
    if getattr(sys, 'frozen', False):
        base = Path(sys.executable).resolve().parent
        return [base, base.parent]
    return [Path(__file__).resolve().parents[2]]


def find_mpc_be():
    """MPC-BE only (madVR/SVP are configured there); MPC-HC is not used.

    A copy placed in an MPC-BE folder beside the app wins over an install."""
    candidates = []
    for root in _bundled_roots():
        candidates += [root / 'MPC-BE' / 'mpc-be64.exe', root / 'MPC-BE' / 'mpc-be.exe']
    for root in (os.environ.get('ProgramFiles', 'C:/Program Files'),
                 os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)')):
        candidates += [Path(root) / 'MPC-BE x64' / 'mpc-be64.exe',
                       Path(root) / 'MPC-BE' / 'mpc-be64.exe',
                       Path(root) / 'MPC-BE' / 'mpc-be.exe']
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return ''


def running_process_names():
    """Lowercase executable names currently running on Windows (read-only)."""
    if os.name != 'nt':
        return set()
    try:
        import ctypes
        from ctypes import wintypes as W
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [('dwSize', W.DWORD), ('cntUsage', W.DWORD),
                        ('th32ProcessID', W.DWORD),
                        ('th32DefaultHeapID', ctypes.c_size_t),
                        ('th32ModuleID', W.DWORD), ('cntThreads', W.DWORD),
                        ('th32ParentProcessID', W.DWORD),
                        ('pcPriClassBase', W.LONG), ('dwFlags', W.DWORD),
                        ('szExeFile', W.WCHAR * 260)]

        snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)
        invalid = ctypes.c_void_p(-1).value
        if snap in (None, -1, invalid):
            return set()
        names = set()
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
                while True:
                    names.add(entry.szExeFile.lower())
                    if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                        break
        finally:
            kernel32.CloseHandle(snap)
        return names
    except Exception:
        return set()


def is_mpc_be_running(names=None):
    active = running_process_names() if names is None else names
    return bool({'mpc-be64.exe', 'mpc-be.exe'} & active)


def is_svp_running(names=None):
    active = running_process_names() if names is None else names
    return 'svpmanager.exe' in active


def _registered_clsid_path(clsid):
    """Registered COM InprocServer32 path if the file exists on disk, else ''."""
    if os.name != 'nt':
        return ''
    try:
        import winreg
    except ImportError:
        return ''
    subkeys = [
        (winreg.HKEY_CLASSES_ROOT, rf'CLSID\{clsid}\InprocServer32'),
        (winreg.HKEY_LOCAL_MACHINE, rf'SOFTWARE\Classes\CLSID\{clsid}\InprocServer32'),
        (winreg.HKEY_CURRENT_USER, rf'SOFTWARE\Classes\CLSID\{clsid}\InprocServer32'),
    ]
    access_flags = [winreg.KEY_READ]
    key64 = getattr(winreg, 'KEY_WOW64_64KEY', 0)
    if key64:
        access_flags.insert(0, winreg.KEY_READ | key64)
    for hive, subkey in subkeys:
        for access in access_flags:
            try:
                with winreg.OpenKey(hive, subkey, 0, access) as key:
                    value, _ = winreg.QueryValueEx(key, None)
            except OSError:
                continue
            text = str(value or '').strip().strip('"')
            if text and Path(text).is_file():
                return str(Path(text))
    return ''


def is_madvr_registered():
    return bool(_registered_clsid_path(MADVR_CLSID))


def find_svp_dir(configured_manager=''):
    """Locate the SVP 4 installation directory, or None."""
    if configured_manager and Path(configured_manager).is_file():
        return Path(configured_manager).resolve().parent
    if os.name == 'nt':
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\SVP-Team\SVP4') as key:
                raw, _ = winreg.QueryValueEx(key, 'path')
                if raw and Path(raw).is_dir():
                    return Path(raw)
        except OSError:
            pass
    for root in (os.environ.get('ProgramFiles', 'C:/Program Files'),
                 os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)')):
        candidate = Path(root) / 'SVP 4'
        if (candidate / 'SVPManager.exe').is_file():
            return candidate
    return None


def find_svp_manager(configured=''):
    if configured and Path(configured).is_file():
        return str(Path(configured))
    svp_dir = find_svp_dir(configured)
    if svp_dir and (svp_dir / 'SVPManager.exe').is_file():
        return str(svp_dir / 'SVPManager.exe')
    return ''


def find_madvr_ax(prefer_64=True, configured_svp_manager=''):
    """Find madVR64.ax (or madVR.ax) from COM registration, repo folder, or SVP 4."""
    registered = _registered_clsid_path(MADVR_CLSID)
    if registered:
        reg_path = Path(registered)
        wanted = 'madVR64.ax' if prefer_64 else 'madVR.ax'
        sibling = reg_path.parent / wanted
        return str(sibling if sibling.is_file() else reg_path)
    names = ('madVR64.ax', 'madVR.ax') if prefer_64 else ('madVR.ax', 'madVR64.ax')
    folders = [root / 'madVR' for root in _bundled_roots()]
    svp_dir = find_svp_dir(configured_svp_manager)
    if svp_dir:
        folders.append(svp_dir / 'madVR')
    for root in (os.environ.get('ProgramFiles', 'C:/Program Files'),
                 os.environ.get('ProgramFiles(x86)', 'C:/Program Files (x86)'),
                 'C:/'):
        folders.append(Path(root) / 'madVR')
    for folder in folders:
        for name in names:
            candidate = folder / name
            if candidate.is_file():
                return str(candidate)
    return ''


def register_madvr_admin(ax_path='', prefer_64=True):
    """Run regsvr32 with UAC elevation to register madVR."""
    if os.name != 'nt':
        return False, 'Windows専用です。'
    target = ax_path if ax_path and Path(ax_path).is_file() else find_madvr_ax(prefer_64=prefer_64)
    if not target or not Path(target).is_file():
        return False, 'madVR（madVR64.ax）が見つかりません。madVRまたはSVP 4を導入してください。'
    try:
        import ctypes
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, 'runas', 'regsvr32.exe', f'"{target}"', str(Path(target).parent), 1)
    except OSError:
        return False, '管理者権限での登録を起動できませんでした。'
    if rc <= 32:
        return False, '管理者権限の確認がキャンセルされたか、登録を起動できませんでした。'
    return True, target


def find_svp_filter_ax(kind='avisynth', is_64=True, configured_manager=''):
    """Find AviSynth Filter or VapourSynth Filter .ax file."""
    kind = 'vapoursynth' if kind == 'vapoursynth' else 'avisynth'
    _, clsid, file64, file32 = SVP_FILTERS[kind]
    filename = file64 if is_64 else file32
    svp_dir = find_svp_dir(configured_manager)
    if filename and svp_dir:
        candidate = svp_dir / 'avsf' / filename
        if candidate.is_file():
            return str(candidate)
    if is_64 or kind == 'avisynth':
        registered = _registered_clsid_path(clsid)
        if registered:
            reg_path = Path(registered)
            if filename and (reg_path.parent / filename).is_file():
                return str(reg_path.parent / filename)
            if is_64 or '64' not in reg_path.name:
                return str(reg_path)
    return ''


def svp_clean_environment(configured_manager=''):
    """Clean Python vars and expose SVP's mpv64 folder so VapourSynth loads."""
    env = os.environ.copy()
    env.pop('PYTHONPATH', None)
    env.pop('PYTHONHOME', None)
    svp_dir = find_svp_dir(configured_manager)
    mpv64 = svp_dir / 'mpv64' if svp_dir else None
    if mpv64 and mpv64.is_dir():
        mpv_str = str(mpv64)
        current = env.get('PATH', '')
        parts = [p.strip() for p in current.split(os.pathsep) if p.strip()]
        if not any(p.casefold() == mpv_str.casefold() for p in parts):
            env['PATH'] = mpv_str + (os.pathsep + current if current else '')
    return env


def start_svp_manager(configured=''):
    """Start SVPManager.exe if not already running. Returns True when newly started."""
    manager = find_svp_manager(configured)
    if not manager:
        raise KickError('SVP Managerが見つかりません。SVP 4をインストールするか、設定で場所を指定してください。')
    if is_svp_running():
        return False
    try:
        subprocess.Popen([manager], cwd=str(Path(manager).parent),
                         env=svp_clean_environment(manager),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        raise KickError('SVP Managerを起動できませんでした。設定のパスを確認してください。') from None
    return True


def _is_player_64bit(player_path=''):
    if player_path:
        stem = Path(player_path).stem.lower()
        if '64' in stem:
            return True
        if stem == 'mpc-be':
            return False
    return True


def mpc_be_ini_path(player_path=''):
    """Match MPC-BE CProfile::CProfile(): program-dir .ini, then %APPDATA%\\MPC-BE\\.ini."""
    names = []
    if player_path:
        exe = Path(player_path)
        local_ini = exe.with_suffix('.ini')
        if local_ini.is_file():
            return local_ini
        names.append(local_ini.name)
    else:
        names.extend(('mpc-be64.ini', 'mpc-be.ini'))
    appdata = os.environ.get('APPDATA', '')
    if appdata:
        for name in names:
            roaming_ini = Path(appdata) / 'MPC-BE' / name
            if roaming_ini.is_file():
                return roaming_ini
    return None


def _ini_get_str(ini_path, section, key, default=''):
    if os.name != 'nt':
        return default
    import ctypes
    buf = ctypes.create_unicode_buffer(2048)
    ctypes.windll.kernel32.GetPrivateProfileStringW(
        str(section), str(key), str(default), buf, len(buf), str(ini_path))
    return buf.value


def _ini_get_int(ini_path, section, key):
    raw = _ini_get_str(ini_path, section, key, '')
    try:
        return int(raw)
    except ValueError:
        return None


def _ini_set(ini_path, section, key, value):
    if os.name != 'nt':
        return
    import ctypes
    ctypes.windll.kernel32.WritePrivateProfileStringW(
        str(section), str(key) if key is not None else None,
        str(value) if value is not None else None, str(ini_path))


def _ensure_avsf_remote_control():
    """SVP communicates with AviSynth/VapourSynth Filter via RemoteControl=1."""
    if os.name != 'nt':
        return
    try:
        import winreg
        for sub in ('AviSynth Filter', 'VapourSynth Filter'):
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                                  rf'Software\AviSynthFilter\{sub}') as key:
                winreg.SetValueEx(key, 'RemoteControl', 0, winreg.REG_DWORD, 1)
    except OSError:
        pass


SVP_OVERRIDE_BEGIN = '// >>> NicoLiveViewer: hidden consoles (auto-generated)'
SVP_OVERRIDE_END = '// <<< NicoLiveViewer'
# SVP's RIFE (TensorRT) builds an engine with trtexec.exe the first time it
# sees a new video size.  vsmlrt starts it with plain subprocess.run, and
# inside MPC-BE (a GUI program with no console) that opens a console window.
# SVP lets the user hook script generation in %APPDATA%\SVP4\override.js, so
# wrap gen_vs() and prepend Python that starts child programs with
# CREATE_NO_WINDOW.
SVP_OVERRIDE_BLOCK = r"""// >>> NicoLiveViewer: hidden consoles (auto-generated)
if (typeof gen_vs === 'function' && !gen_vs.nlvNoConsole) {
    var nlvGenVs = gen_vs;
    gen_vs = function() {
        return [
            'import os as _nlv_os, subprocess as _nlv_sp',
            "if _nlv_os.name == 'nt' and not getattr(_nlv_sp.Popen, '_nlv_no_window', False):",
            '    class _NlvPopen(_nlv_sp.Popen):',
            '        _nlv_no_window = True',
            '        def __init__(self, *args, **kwargs):',
            "            if not kwargs.get('creationflags'):",
            "                kwargs['creationflags'] = 0x08000000",
            '            super().__init__(*args, **kwargs)',
            '    _nlv_sp.Popen = _NlvPopen',
            ''
        ].join('\r\n') + nlvGenVs.apply(this, arguments);
    };
    gen_vs.nlvNoConsole = true;
}
// <<< NicoLiveViewer"""
SVP_OVERRIDE_TEMPLATE = ('override = function()\n{\n'
                         '/***** INSERT BELOW THIS LINE *****/\n\n'
                         '/***** INSERT ABOVE THIS LINE *****/\n}\n')


def svp_override_with_hidden_consoles(text):
    """Return override.js text with our block inserted or refreshed."""
    text = text or ''
    newline = '\r\n' if '\r\n' in text else '\n'
    block = SVP_OVERRIDE_BLOCK.replace('\n', newline)
    begin = text.find(SVP_OVERRIDE_BEGIN)
    if begin >= 0:
        end = text.find(SVP_OVERRIDE_END, begin)
        if end >= 0:
            return text[:begin] + block + text[end + len(SVP_OVERRIDE_END):]
    if not re.search(r'override\s*=\s*function\s*\(\s*\)\s*\{', text):
        text = (text.rstrip() + newline + newline if text.strip() else '') \
            + SVP_OVERRIDE_TEMPLATE.replace('\n', newline)
    marker = '/***** INSERT BELOW THIS LINE *****/'
    at = text.find(marker)
    if at >= 0:
        at += len(marker)
    else:
        at = re.search(r'override\s*=\s*function\s*\(\s*\)\s*\{', text).end()
    return text[:at] + newline + block + newline + text[at:]


def ensure_svp_hidden_consoles():
    """Install the override.js hook that hides SVP's trtexec console. Best effort."""
    if os.name != 'nt':
        return False
    appdata = os.environ.get('APPDATA')
    if not appdata:
        return False
    path = Path(appdata) / 'SVP4' / 'override.js'
    if not path.parent.is_dir():
        return False
    try:
        raw = path.read_bytes() if path.is_file() else b''
        text = raw.decode('utf-8-sig')
        updated = svp_override_with_hidden_consoles(text)
        if updated != text:
            path.write_bytes(updated.encode('utf-8'))
        return True
    except (OSError, UnicodeDecodeError):
        return False


def _is_svp_filter_entry(name, clsid):
    return (str(clsid or '').strip().upper() in SVP_FILTER_CLSIDS
            or str(name or '').strip().casefold() in SVP_FILTER_NAMES)


def read_mpc_be_state(player_path=''):
    """Read current MPC-BE VideoRenderer, AutoReloadExtSubtitles, and SVP filter state."""
    state = {'storage': 'registry', 'ini_path': '', 'video_renderer': None,
             'auto_reload_subtitles': None, 'svp_filters': []}
    ini = mpc_be_ini_path(player_path)
    if ini:
        state['storage'] = 'ini'
        state['ini_path'] = str(ini)
        state['video_renderer'] = _ini_get_int(ini, 'Video', 'VideoRenderer')
        reload_val = _ini_get_int(ini, 'Settings', 'AutoReloadExtSubtitles')
        if reload_val is not None:
            state['auto_reload_subtitles'] = bool(reload_val)
        for index in range(64):
            section = rf'ExternalFilters\{index:03d}'
            name = _ini_get_str(ini, section, 'Name', '')
            clsid = _ini_get_str(ini, section, 'CLSID', '')
            if not name and not clsid:
                if index >= 8:
                    break
                continue
            if _is_svp_filter_entry(name, clsid):
                enabled = bool(_ini_get_int(ini, section, 'Enabled') or 0)
                state['svp_filters'].append({'name': name or clsid, 'enabled': enabled,
                                             'clsid': clsid.upper()})
        return state
    if os.name != 'nt':
        return state
    try:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\MPC-BE\Video') as key:
                val, _ = winreg.QueryValueEx(key, 'VideoRenderer')
                state['video_renderer'] = int(val)
        except (OSError, ValueError, TypeError):
            pass
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\MPC-BE\Settings') as key:
                val, _ = winreg.QueryValueEx(key, 'AutoReloadExtSubtitles')
                state['auto_reload_subtitles'] = bool(val)
        except (OSError, ValueError, TypeError):
            pass
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\MPC-BE\ExternalFilters') as ext:
                index = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(ext, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(ext, sub_name) as sub:
                            name = _reg_query(sub, 'Name', '')
                            clsid = _reg_query(sub, 'CLSID', '')
                            if _is_svp_filter_entry(name, clsid):
                                enabled = bool(_reg_query(sub, 'Enabled', 0))
                                state['svp_filters'].append({
                                    'name': str(name or clsid),
                                    'enabled': enabled,
                                    'clsid': str(clsid).upper()})
                    except OSError:
                        continue
        except OSError:
            pass
    except ImportError:
        pass
    return state


def _reg_query(key, name, default=None):
    import winreg
    try:
        val, _ = winreg.QueryValueEx(key, name)
        return val
    except OSError:
        return default


def _resolve_svp_filter_choice(settings, player_path=''):
    """Return (name, clsid, ax_path) for the requested SVP filter, or None."""
    is_64 = _is_player_64bit(player_path)
    wanted = (settings or {}).get('kick_svp_filter', 'vapoursynth')
    mgr = (settings or {}).get('kick_svp_manager_path', '')
    order = ('vapoursynth', 'avisynth') if wanted == 'vapoursynth' else ('avisynth', 'vapoursynth')
    for kind in order:
        ax = find_svp_filter_ax(kind, is_64=is_64, configured_manager=mgr)
        if ax:
            name, clsid, _, _ = SVP_FILTERS[kind]
            return name, clsid, ax
    return None


def configure_mpc_be(settings, player_path='', is_first_stream=True):
    """Apply Kick MPC-BE settings (AutoReloadExtSubtitles, VideoRenderer, SVP ExternalFilters).

    Returns a list of non-fatal warning messages (empty when everything applied cleanly)."""
    warnings = []
    if not isinstance(settings, dict) or os.name != 'nt':
        return warnings
    player = player_path or settings.get('kick_mpc_be_path') or find_mpc_be()
    ini = mpc_be_ini_path(player)

    auto_reload = bool(settings.get('kick_auto_reload_subtitles', True))
    renderer = settings.get('kick_video_renderer', 'madvr')
    renderer_dword = None
    if renderer == 'madvr':
        if is_madvr_registered():
            renderer_dword = MPC_RENDERER_MADVR
        else:
            warnings.append('madVRがWindowsに登録されていないため、描画エンジンは変更しませんでした。')
    elif renderer == 'mpcvr':
        renderer_dword = MPC_RENDERER_MPCVR

    svp_mode = settings.get('kick_svp_mode', 'keep')
    want_svp = None
    svp_target = None
    if svp_mode in ('first', 'all'):
        want_svp = True if svp_mode == 'all' else bool(is_first_stream)
        if want_svp:
            svp_target = _resolve_svp_filter_choice(settings, player)
            if svp_target:
                _ensure_avsf_remote_control()
                if svp_target[1] == VAPOURSYNTH_FILTER_CLSID:
                    ensure_svp_hidden_consoles()
            else:
                warnings.append('SVPのDirectShowフィルタが見つからないため、SVP連携を有効化できませんでした。')
                want_svp = False
    elif svp_mode == 'off':
        want_svp = False

    if ini:
        if auto_reload:
            _ini_set(ini, 'Settings', 'AutoReloadExtSubtitles', 1)
        if renderer_dword is not None:
            _ini_set(ini, 'Video', 'VideoRenderer', renderer_dword)
        if want_svp is not None:
            _configure_svp_ini(ini, want_svp, svp_target)
        return warnings

    try:
        import winreg
        if auto_reload:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\MPC-BE\Settings') as key:
                winreg.SetValueEx(key, 'AutoReloadExtSubtitles', 0, winreg.REG_DWORD, 1)
        if renderer_dword is not None:
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\MPC-BE\Video') as key:
                winreg.SetValueEx(key, 'VideoRenderer', 0, winreg.REG_DWORD, renderer_dword)
        if want_svp is not None:
            _configure_svp_registry(want_svp, svp_target)
    except OSError:
        warnings.append('MPC-BEの設定をレジストリに書き込めませんでした。')
    return warnings


def _configure_svp_ini(ini, want_svp, svp_target):
    target_name, target_clsid, target_ax = svp_target or ('', '', '')
    found_target = False
    max_idx = -1
    for index in range(64):
        section = rf'ExternalFilters\{index:03d}'
        name = _ini_get_str(ini, section, 'Name', '')
        clsid = _ini_get_str(ini, section, 'CLSID', '')
        if not name and not clsid:
            continue
        max_idx = index
        if _is_svp_filter_entry(name, clsid):
            is_target = bool(want_svp and target_clsid
                             and (clsid.upper() == target_clsid.upper()
                                  or name.casefold() == target_name.casefold()))
            if is_target:
                found_target = True
                _ini_set(ini, section, 'Enabled', 1)
                _ini_set(ini, section, 'LoadType', 0)
                if _ini_get_int(ini, section, 'SourceType') == 1 and target_ax:
                    _ini_set(ini, section, 'Path', target_ax)
            else:
                _ini_set(ini, section, 'Enabled', 0)
    if want_svp and svp_target and not found_target:
        section = rf'ExternalFilters\{max_idx + 1:03d}'
        _ini_set(ini, section, 'SourceType', 1)
        _ini_set(ini, section, 'Enabled', 1)
        _ini_set(ini, section, 'Name', target_name)
        _ini_set(ini, section, 'Path', target_ax)
        _ini_set(ini, section, 'CLSID', target_clsid)
        _ini_set(ini, section, 'LoadType', 0)
        _ini_set(ini, section, 'Merit', MPC_EXTERNAL_MERIT)
        _ini_set(ini, section, 'MT_000', VIDEO_MEDIA_TYPE)


def _configure_svp_registry(want_svp, svp_target):
    import winreg
    target_name, target_clsid, target_ax = svp_target or ('', '', '')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\MPC-BE\ExternalFilters') as ext:
        sub_names = []
        index = 0
        while True:
            try:
                sub_names.append(winreg.EnumKey(ext, index))
                index += 1
            except OSError:
                break
        found_target = False
        max_idx = -1
        for sub_name in sub_names:
            if sub_name.isdigit():
                max_idx = max(max_idx, int(sub_name))
            try:
                with winreg.OpenKey(ext, sub_name, 0, winreg.KEY_READ | winreg.KEY_WRITE) as sub:
                    name = str(_reg_query(sub, 'Name', '') or '')
                    clsid = str(_reg_query(sub, 'CLSID', '') or '')
                    if _is_svp_filter_entry(name, clsid):
                        is_target = bool(want_svp and target_clsid
                                         and (clsid.upper() == target_clsid.upper()
                                              or name.casefold() == target_name.casefold()))
                        if is_target:
                            found_target = True
                            winreg.SetValueEx(sub, 'Enabled', 0, winreg.REG_DWORD, 1)
                            winreg.SetValueEx(sub, 'LoadType', 0, winreg.REG_DWORD, 0)
                            if _reg_query(sub, 'SourceType', 0) == 1 and target_ax:
                                winreg.SetValueEx(sub, 'Path', 0, winreg.REG_SZ, target_ax)
                        else:
                            winreg.SetValueEx(sub, 'Enabled', 0, winreg.REG_DWORD, 0)
            except OSError:
                continue
        if want_svp and svp_target and not found_target:
            with winreg.CreateKey(ext, f'{max_idx + 1:03d}') as sub:
                winreg.SetValueEx(sub, 'SourceType', 0, winreg.REG_DWORD, 1)
                winreg.SetValueEx(sub, 'Enabled', 0, winreg.REG_DWORD, 1)
                winreg.SetValueEx(sub, 'Name', 0, winreg.REG_SZ, target_name)
                winreg.SetValueEx(sub, 'Path', 0, winreg.REG_SZ, target_ax)
                winreg.SetValueEx(sub, 'CLSID', 0, winreg.REG_SZ, target_clsid)
                winreg.SetValueEx(sub, 'LoadType', 0, winreg.REG_DWORD, 0)
                winreg.SetValueEx(sub, 'Merit', 0, winreg.REG_DWORD, MPC_EXTERNAL_MERIT)
                winreg.SetValueEx(sub, 'MT_000', 0, winreg.REG_SZ, VIDEO_MEDIA_TYPE)


def renderer_label(code):
    if code == MPC_RENDERER_MADVR:
        return 'madVR'
    if code == MPC_RENDERER_MPCVR:
        return 'MPC Video Renderer'
    if code is None:
        return '未設定'
    return f'EVR / その他 ({code})'


def inspect_kick_environment(settings=None):
    """Collect detection and live state of MPC-BE, madVR, and SVP 4 for Settings UI."""
    settings = settings if isinstance(settings, dict) else {}
    configured_mpc = settings.get('kick_mpc_be_path', '')
    mpc_path = configured_mpc if configured_mpc and Path(configured_mpc).is_file() else find_mpc_be()
    is_64 = _is_player_64bit(mpc_path)
    procs = running_process_names()
    configured_svp = settings.get('kick_svp_manager_path', '')
    svp_mgr = find_svp_manager(configured_svp)
    madvr_reg_path = _registered_clsid_path(MADVR_CLSID)
    madvr_ax = madvr_reg_path or find_madvr_ax(prefer_64=is_64, configured_svp_manager=configured_svp)
    mpc_state = read_mpc_be_state(mpc_path)
    return {
        'mpc_path': mpc_path,
        'mpc_found': bool(mpc_path and Path(mpc_path).is_file()),
        'mpc_is_64': is_64,
        'mpc_running': is_mpc_be_running(procs),
        'mpc_storage': mpc_state['storage'],
        'mpc_video_renderer': mpc_state['video_renderer'],
        'mpc_video_renderer_name': renderer_label(mpc_state['video_renderer']),
        'mpc_auto_reload': mpc_state['auto_reload_subtitles'],
        'mpc_svp_filters': mpc_state['svp_filters'],
        'madvr_registered': bool(madvr_reg_path),
        'madvr_ax': madvr_ax,
        'svp_manager': svp_mgr,
        'svp_found': bool(svp_mgr),
        'svp_running': is_svp_running(procs),
        'avisynth_ax': find_svp_filter_ax('avisynth', is_64=is_64, configured_manager=configured_svp),
        'vapoursynth_ax': find_svp_filter_ax('vapoursynth', is_64=is_64, configured_manager=configured_svp),
    }


def best_variant_url(master_url, session=None):
    """Highest-bandwidth variant of an HLS master playlist (the spec fixes
    playback at the best quality); the master URL itself if unreadable."""
    from urllib.parse import urljoin
    http = session or requests
    base_url = master_url
    try:
        response = http.get(master_url, headers={'User-Agent': HEADERS['User-Agent']},
                            timeout=(5, 10), allow_redirects=True)
        resolved = getattr(response, 'url', '')
        if resolved:
            safe_resolved = _https_url(resolved)
            if not safe_resolved:
                return master_url
            base_url = safe_resolved
        text = response.text if response.status_code == 200 else ''
    except requests.RequestException:
        return master_url
    best, best_rate = master_url, -1
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith('#EXT-X-STREAM-INF'):
            continue
        match = re.search(r'(?:^|[:,])BANDWIDTH=(\d+)', line)
        rate = int(match.group(1)) if match else 0
        uri = ''
        for following in lines[index + 1:]:
            following = following.strip()
            if following and not following.startswith('#'):
                uri = following
                break
            if following.startswith('#EXT-X-STREAM-INF'):
                break
        if uri and rate > best_rate:
            candidate = _https_url(urljoin(base_url, uri))
            if candidate:
                best, best_rate = candidate, rate
    return best


def mpc_be_args(player, playback_url, subtitle_path=None, title='',
                fullscreen=False, monitor=0):
    """MPC-BE opens a new instance per launch (/new) so several Kick
    streams can play at once; madVR/SVP follow MPC-BE's own settings.
    The HLS master playlist gives the highest quality."""
    args = [str(player), playback_url, '/new', '/play']
    if fullscreen:
        args.append('/fullscreen')
    try:
        mon = int(monitor or 0)
    except (TypeError, ValueError):
        mon = 0
    if 1 <= mon <= 8:
        args.extend(('/monitor', str(mon)))
    if subtitle_path:
        args.append('/sub')
        args.append(str(subtitle_path))
    return args


PLAYER_STATES = ('playing', 'reconnecting', 'ended')

_MPC_PAUSED = ('paused', '一時停止')
_MPC_STOPPED = ('stopped', '停止', 'failed to render', 'cannot render',
                'レンダリングに失敗', '再生できません')
_MPC_PLAYING = ('playing', '再生中', 'buffering', 'バッファ', 'opening', '開いています',
                'connecting', '接続')
_MPC_TIME = re.compile(r'\b(\d{1,2}:\d{2}:\d{2}|\d{1,2}:\d{2})\b')


def parse_mpc_be_status(texts):
    """(state, time_text) from MPC-BE's window texts.

    state is 'paused', 'stopped', 'playing' or 'unknown'; time_text is the
    first position/duration stamp found ('' when none)."""
    state, time_text = 'unknown', ''
    for text in texts or ():
        low = str(text or '').casefold()
        if not low:
            continue
        if not time_text:
            match = _MPC_TIME.search(low)
            if match:
                time_text = match.group(1)
        if any(word in low for word in _MPC_PAUSED):
            state = 'paused'
        elif state != 'paused' and any(word in low for word in _MPC_STOPPED):
            state = 'stopped'
        elif state == 'unknown' and any(word in low for word in _MPC_PLAYING):
            state = 'playing'
    if state == 'unknown' and time_text:
        state = 'playing'
    return state, time_text


def mpc_be_status(pid):
    """Read the state of the MPC-BE window of pid; ('unknown', '') if unreadable."""
    if os.name != 'nt' or not pid:
        return 'unknown', ''
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.EnumChildWindows.argtypes = [wintypes.HWND, enum_proc, wintypes.LPARAM]
        user32.EnumChildWindows.restype = wintypes.BOOL
        user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        texts = []

        def collect(hwnd, _):
            buf = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buf, 512)
            if buf.value:
                texts.append(buf.value)
            return True

        child_cb = enum_proc(collect)

        def top(hwnd, _):
            owner = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
            if owner.value == int(pid):
                user32.EnumChildWindows(hwnd, child_cb, 0)
            return True

        top_cb = enum_proc(top)
        user32.EnumWindows(top_cb, 0)
        return parse_mpc_be_status(texts)
    except Exception:
        return 'unknown', ''


def playlist_status(url, session=None):
    """(HTTP status, #EXT-X-MEDIA-SEQUENCE) of a live media playlist.

    Status 0 means the request itself failed (network trouble)."""
    http = session or requests
    try:
        response = http.get(url, headers={'User-Agent': HEADERS['User-Agent']},
                            timeout=(5, 10), allow_redirects=False)
    except requests.RequestException:
        return 0, None
    if response.status_code != 200:
        return response.status_code, None
    for line in response.text.splitlines():
        if line.startswith('#EXT-X-MEDIA-SEQUENCE:'):
            return 200, line.split(':', 1)[1].strip()
    return 200, None


class KickPlayer:
    """One MPC-BE instance plus its comment renderer (Win32 overlay or ASS).

    A guard thread keeps the stream going and notices its end:
    - the best-quality playlist URL carries a signed token and the stream
      can stall, so the playlist is re-read every CHECK_SECONDS; when it
      fails or stops advancing the channel is read again, and MPC-BE is
      reopened with a fresh URL while the stream is live (auto recover);
    - a crash of MPC-BE (non-zero exit) is recovered the same way, while a
      normal exit means the user closed it and nothing is reopened;
    - an offline push from the chat socket, or a channel read that says
      offline, ends playback ('ended'), optionally closing MPC-BE.
    Events go to on_event(kind): 'reconnecting', 'recovered', 'failed',
    'ended', plus 'live' (True/False) from the chat socket."""

    CHECK_SECONDS = 10
    STALL_CHECKS = 3
    OFFLINE_GRACE = 20
    MAX_RESTARTS = 5
    RESTART_WINDOW = 600

    def __init__(self, stream, player_path, subtitle_dir, on_event=None,
                 settings=None, is_first_stream=True, cookies=None):
        self.stream = stream
        self.cookies = cookies
        self.state = 'playing'
        self._lock = threading.RLock()
        self._stopping = threading.Event()
        self._wake = threading.Event()
        self._offline_hint = threading.Event()
        self._guard = None
        self._http = None
        self._restarts = []
        self.player_path = player_path
        self.on_event = on_event or (lambda kind, data=None: None)
        self.settings = dict(settings) if isinstance(settings, dict) else None
        self.is_first_stream = bool(is_first_stream)
        self.comments_enabled = True if self.settings is None else bool(
            self.settings.get('kick_comments_enabled', True))
        self.comment_renderer = ('overlay' if os.name == 'nt' else 'ass') if self.settings is None else (
            self.settings.get('kick_comment_renderer', 'overlay') if os.name == 'nt' else 'ass')
        self.proc = None
        self.chat = None
        self.overlay = None
        self.viewer = None
        self.comments_visible = True  # quick per-playback toggle; never saved
        self.warnings = []
        self.subtitle = AssSubtitleWriter(
            Path(subtitle_dir) / f"kick-{stream['slug']}-{uuid.uuid4().hex[:8]}.ass",
            **self._subtitle_kwargs(self.settings))

    @staticmethod
    def _subtitle_kwargs(settings):
        if not isinstance(settings, dict):
            return {}
        return {
            'flow': settings.get('kick_comment_mode', 'flow') != 'bottom',
            'duration': settings.get('kick_comment_duration', 7.0),
            'lanes': settings.get('kick_comment_lanes', 12),
            'font': settings.get('kick_comment_font', 'Meiryo'),
            'size': settings.get('kick_comment_size', 44),
            'opacity': settings.get('kick_comment_opacity', 100),
            'outline': settings.get('kick_comment_outline', 3),
        }

    def apply_settings(self, settings):
        """Update live comment appearance/mode for an already-playing Kick stream."""
        if not isinstance(settings, dict):
            return
        self.settings = dict(settings)
        self._sync_viewer()
        self.subtitle.configure(**self._subtitle_kwargs(settings))
        if self.overlay:
            self.overlay.configure(settings)
        enabled = bool(settings.get('kick_comments_enabled', True))
        renderer = (settings.get('kick_comment_renderer', 'overlay')
                    if os.name == 'nt' else 'ass')
        if renderer not in ('overlay', 'ass'):
            renderer = 'overlay' if os.name == 'nt' else 'ass'
        renderer_changed = renderer != self.comment_renderer
        self.comment_renderer = renderer
        if not enabled:
            self.comments_enabled = False
            if self.chat:
                self.chat.stop()
                self.chat = None
            if self.overlay:
                self.overlay.clear()
            self.subtitle.write([])
            return
        was_enabled = self.comments_enabled
        self.comments_enabled = True
        if renderer_changed and self.running:
            if renderer == 'ass':
                if self.overlay:
                    self.overlay.stop()
                    self.overlay = None
                self.subtitle.write([])
            elif not self.overlay and os.name == 'nt':
                self.overlay = self._new_overlay(getattr(self.proc, 'pid', 0))
                self.subtitle.write([])
        if (not was_enabled or renderer_changed) and self.running \
                and not self.chat and self.stream.get('chatroom_id'):
            if self.comment_renderer == 'overlay' and not self.overlay and os.name == 'nt':
                self.overlay = self._new_overlay(getattr(self.proc, 'pid', 0))
            self.chat = self._new_chat()
            self.chat.start()

    def _new_chat(self):
        return KickChat(self.stream, self._on_comment, on_live=self._on_live,
                        on_delete=self._on_delete, on_clear=self._on_clear,
                        on_update=self._on_update)

    def _on_delete(self, comment_id):
        if self.overlay:
            self.overlay.remove(comment_id)
        self.subtitle.remove(comment_id)

    def _on_clear(self):
        if self.overlay:
            self.overlay.clear()
        self.subtitle.write([])

    def _on_update(self, info):
        self.stream = dict(self.stream, **info)
        self.on_event('updated', dict(info))

    def set_comments_visible(self, visible):
        """Hide or show comments for this playback only (chat stays connected)."""
        self.comments_visible = bool(visible)
        if not self.comments_visible:
            if self.overlay:
                self.overlay.clear()
            self.subtitle.write([])
            return
        if self.comments_enabled and self.running:
            if self.comment_renderer == 'overlay' and not self.overlay and os.name == 'nt':
                self.overlay = self._new_overlay(getattr(self.proc, 'pid', 0))
            if not self.chat and self.stream.get('chatroom_id'):
                self.chat = self._new_chat()
                self.chat.start()

    @property
    def running(self):
        """True while MPC-BE is open, and during a reconnect."""
        if self.state == 'reconnecting' and not self._stopping.is_set():
            return True
        return bool(self.proc and self.proc.poll() is None)

    @property
    def auto_recover(self):
        return bool((self.settings or {}).get('kick_auto_recover', True))

    @property
    def close_on_end(self):
        return bool((self.settings or {}).get('kick_close_on_end', True))

    def start(self):
        if self.running:
            return self
        if not Path(self.player_path).is_file():
            raise KickError('MPC-BEが見つかりません。設定からMPC-BEの場所を指定してください。'
                            '未導入の場合はMPC-BEをインストールしてください。')
        url = self.stream.get('playback_url')
        if not url:
            raise KickError('この配信は再生できません（オフライン、またはログイン必須の配信）。')
        if self.settings is not None:
            self.warnings = configure_mpc_be(
                self.settings, self.player_path, is_first_stream=self.is_first_stream)
        # Always attach the (initially empty) ASS file so switching the
        # comment renderer to ASS, or enabling comments, mid-playback
        # works without restarting MPC-BE.
        self.subtitle.write([])
        self._launch(url)
        try:
            if self.comments_enabled and self.stream.get('chatroom_id'):
                self.chat = self._new_chat()
                self.chat.start()
        except Exception:
            self.stop()
            raise
        self._guard = threading.Thread(target=self._guard_loop, daemon=True,
                                       name='kick-player-guard')
        self._guard.start()
        self._sync_viewer()
        return self

    def _is_watching(self):
        return bool(self.running and self.state == 'playing' and not self._stopping.is_set())

    def _sync_viewer(self):
        """Run the watch-time session while logged in, playing and enabled."""
        want = bool(self.running and not self._stopping.is_set()
                    and has_kick_session(self.cookies)
                    and (self.settings or {}).get('kick_watch_tracking', True))
        if want and self.viewer is None:
            self.viewer = KickViewerSession(self.stream['slug'], self.cookies, self._is_watching)
            self.viewer.start()
        elif not want:
            self._stop_viewer()

    def _stop_viewer(self):
        viewer, self.viewer = self.viewer, None
        if viewer:
            viewer.stop()

    def _launch(self, url):
        """Open MPC-BE on url and attach the comment overlay to it."""
        s = self.settings or {}
        try:
            proc = subprocess.Popen(
                mpc_be_args(self.player_path, url, self.subtitle.path,
                            fullscreen=bool(s.get('kick_fullscreen', False)),
                            monitor=s.get('kick_monitor', 0)),
                env=svp_clean_environment(s.get('kick_svp_manager_path', '')),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            raise KickError('MPC-BEを起動できませんでした。設定のパスを確認してください。') from None
        with self._lock:
            self.proc = proc
            if self._stopping.is_set():
                self._terminate(proc)
                return
            try:
                if self.comments_enabled and self.comment_renderer == 'overlay' and os.name == 'nt':
                    self.overlay = self._new_overlay(getattr(proc, 'pid', 0))
            except Exception:
                self._terminate(proc)
                raise

    def _new_overlay(self, pid):
        from .kick_overlay import EmoteStore, Win32CommentOverlay
        emotes = EmoteStore.shared(self.subtitle.path.parent.parent / 'kick-emotes')
        return Win32CommentOverlay(pid, self.settings, is_alive=lambda: self.running,
                                   emotes=emotes).start()

    @staticmethod
    def _terminate(proc):
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def _on_live(self, live):
        if not live:
            self._offline_hint.set()
            self._wake.set()
        self.on_event('live', live)

    # --- guard: auto recover and end-of-stream detection ---------------

    def _channel(self):
        """Fresh channel info, or None when Kick could not be read."""
        client = KickClient(self.cookies)
        try:
            return client.channel(self.stream['slug'])
        except Exception:
            return None
        finally:
            client.close()

    def _session(self):
        if self._http is None:
            self._http = requests.Session()
        return self._http

    def _guard_loop(self):
        stalled, last_seq = 0, None
        player_stalled, last_pos = 0, ''
        try:
            while not self._stopping.is_set():
                self._wake.wait(self.CHECK_SECONDS)
                self._wake.clear()
                if self._stopping.is_set() or self.state == 'ended':
                    return
                proc = self.proc
                code = proc.poll() if proc else 0
                if code is not None:
                    # 0: the user closed MPC-BE. Otherwise it crashed.
                    if code == 0 or not self.auto_recover or not self._recover():
                        return
                    stalled, last_seq = 0, None
                    player_stalled, last_pos = 0, ''
                    continue
                if self._offline_hint.is_set():
                    self._offline_hint.clear()
                    # Kick also sends offline on short encoder drops.
                    if self._stopping.wait(self.OFFLINE_GRACE):
                        return
                    info = self._channel()
                    if info is not None and not info.get('is_live'):
                        self._end()
                        return
                # MPC-BE itself can freeze while the playlist keeps advancing.
                p_state, p_time = mpc_be_status(getattr(proc, 'pid', 0))
                if p_state == 'paused':
                    player_stalled, last_pos, stalled = 0, p_time, 0
                    continue  # the user paused: never reopen
                if p_state == 'stopped':
                    player_stalled = self.STALL_CHECKS
                elif p_state == 'playing' and p_time:
                    if p_time != last_pos:
                        player_stalled, last_pos = 0, p_time
                    else:
                        player_stalled += 1
                else:
                    player_stalled = 0
                status, seq = playlist_status(self.stream.get('playback_url', ''),
                                              self._session())
                player_frozen = player_stalled >= self.STALL_CHECKS
                if status == 200 and seq is not None and seq != last_seq:
                    stalled, last_seq = 0, seq
                    if not player_frozen:
                        continue
                elif status == 0:
                    if not player_frozen:
                        continue  # our own network trouble: try again later
                else:
                    stalled += 1 if status == 200 else self.STALL_CHECKS
                    if stalled < self.STALL_CHECKS and not player_frozen:
                        continue
                stalled, last_seq = 0, None
                player_stalled, last_pos = 0, ''
                info = self._channel()
                if info is None:
                    continue
                if not info.get('is_live') or not info.get('playback_url'):
                    self._end()
                    return
                if self.auto_recover and not self._recover(info):
                    return
        except Exception:
            return

    def _recover(self, info=None):
        """Reopen MPC-BE on a fresh best-quality URL; False when given up."""
        now = time.monotonic()
        self._restarts = [t for t in self._restarts if now - t < self.RESTART_WINDOW]
        if len(self._restarts) >= self.MAX_RESTARTS:
            self.on_event('failed')
            return False
        self._restarts.append(now)
        info = info or self._channel()
        if info is None:
            return True  # Kick unreachable right now: retry on the next check
        if not info.get('is_live') or not info.get('playback_url'):
            self._end()
            return False
        url = best_variant_url(info['playback_url'], self._session())
        with self._lock:
            if self._stopping.is_set():
                return False
            self.state = 'reconnecting'
            old, overlay = self.proc, self.overlay
            self.overlay = None
        self.on_event('reconnecting')
        if overlay:
            overlay.stop()
        self._terminate(old)
        self.stream = dict(self.stream, playback_url=url,
                           title=info.get('title') or self.stream.get('title', ''))
        try:
            self._launch(url)
        except KickError:
            self.state = 'playing'
            self.on_event('failed')
            return False
        self.state = 'playing'
        if self._stopping.is_set():
            return False
        self.on_event('recovered')
        return True

    def _end(self):
        self.state = 'ended'
        self._stop_viewer()
        self.on_event('ended')
        if self.close_on_end:
            self.stop()

    def _format_comment(self, comment, keep_emotes=False):
        """Display text after NG filtering; '' when the comment is hidden.

        keep_emotes returns the [emote:id:name] tokens (for the overlay,
        which draws stamp images) instead of :name: placeholders."""
        raw = ''
        special = False
        if isinstance(comment, dict):
            special = bool(comment.get('special'))
            author = str(comment.get('author') or '').strip()
            text = str(comment.get('text') or '').strip()
            raw = str(comment.get('raw') or '').strip()
        else:
            author, text = '', str(comment or '').strip()
        if not text:
            return ''
        s = self.settings or {}
        ng_users = {u.casefold() for u in (s.get('kick_ng_users') or []) if isinstance(u, str) and u.strip()}
        if author and author.casefold() in ng_users:
            return ''
        ng_words = [w.casefold() for w in (s.get('kick_ng_words') or []) if isinstance(w, str) and w.strip()]
        if s.get('kick_use_shared_ng_words', True):
            ng_words += [w.casefold() for w in (s.get('ng_words') or []) if isinstance(w, str) and w.strip()]
        folded = text.casefold()
        if any(w in folded for w in ng_words):
            return ''
        if not s.get('kick_comment_show_emotes', True):
            text = re.sub(r':[A-Za-z0-9_+-]{1,40}:', '', text).strip()
            if not text:
                return ''
        elif keep_emotes and raw:
            text = raw
        if s.get('kick_comment_show_author', False) and author and not special:
            text = f'{author}: {text}'
        return text

    def _on_comment(self, comment):
        if not self.comments_enabled or not self.comments_visible:
            return
        color = comment_id = ''
        if isinstance(comment, dict):
            if comment.get('special') and not (self.settings or {}).get('kick_show_special', True):
                return
            color = str(comment.get('color') or '')
            comment_id = str(comment.get('id') or '')
        text = self._format_comment(comment, keep_emotes=bool(self.overlay))
        if not text:
            return
        if self.overlay:
            self.overlay.add(text, color=color, comment_id=comment_id)
        else:
            try:
                delay = float((self.settings or {}).get('kick_comment_delay', 0.0) or 0.0)
            except (TypeError, ValueError):
                delay = 0.0
            if not math.isfinite(delay):
                delay = 0.0
            delay = max(0.0, min(30.0, delay))
            if delay > 0.0:
                self.subtitle.add(text, now=time.monotonic() + delay,
                                  color=color, comment_id=comment_id)
            else:
                self.subtitle.add(text, color=color, comment_id=comment_id)

    def stop(self):
        self._stopping.set()
        self._wake.set()
        self._stop_viewer()
        if self.chat:
            self.chat.stop()
            self.chat = None
        with self._lock:
            overlay, self.overlay = self.overlay, None
            proc = self.proc
        if overlay:
            overlay.stop()
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        if self._http is not None:
            try:
                self._http.close()
            except Exception:
                pass
        self.subtitle.cleanup()


class AssSubtitleWriter:
    """Rolling ASS file MPC-BE shows as subtitles.

    Comments use ASS \\move for the niconico-style horizontal flow;
    if MPC-BE does not reload the external subtitle file live (or when
    configured for bottom mode), the file renders as bottom subtitles.
    Times are relative to playback start."""

    HEADER = ("[Script Info]\nTitle: Kick comments\nScriptType: v4.00+\n"
              "PlayResX: 1920\nPlayResY: 1080\nWrapStyle: 2\n\n"
              "[V4+ Styles]\n"
              "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
              "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
              "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
              "Alignment, MarginL, MarginR, MarginV, Encoding\n"
              "Style: Flow,Meiryo,44,&H00FFFFFF,&H000000FF,&H00000000,"
              "&H64000000,-1,0,0,0,100,100,0,0,1,3,0,7,0,0,0,1\n"
              "Style: Bottom,Meiryo,40,&H00FFFFFF,&H000000FF,&H00000000,"
              "&H64000000,-1,0,0,0,100,100,0,0,1,3,0,2,20,20,30,1\n\n"
              "[Events]\n"
              "Format: Layer, Start, End, Style, Name, MarginL, MarginR, "
              "MarginV, Effect, Text\n")

    def __init__(self, path, flow=True, duration=7.0, lanes=12,
                 font='Meiryo', size=44, opacity=100, outline=3):
        self.path = Path(path)
        self.started = time.monotonic()
        self.comments = []
        self._lock = threading.Lock()
        self._lane = 0
        self.flow = True
        self.duration = 7.0
        self.lanes = 12
        self.font = 'Meiryo'
        self.size = 44
        self.opacity = 100
        self.outline = 3
        self.configure(flow=flow, duration=duration, lanes=lanes,
                       font=font, size=size, opacity=opacity, outline=outline)

    def configure(self, flow=None, duration=None, lanes=None,
                  font=None, size=None, opacity=None, outline=None):
        with self._lock:
            if flow is not None:
                self.flow = bool(flow)
            if duration is not None:
                try:
                    val = float(duration)
                    if math.isfinite(val):
                        self.duration = max(2.0, min(20.0, val))
                except (TypeError, ValueError):
                    pass
            if lanes is not None:
                try:
                    self.lanes = max(4, min(24, int(float(lanes))))
                except (TypeError, ValueError):
                    pass
            if font is not None:
                clean = ''.join(ch for ch in str(font).strip()
                                if ch not in '{},\\\r\n')[:99]
                if clean:
                    self.font = clean
            if size is not None:
                try:
                    self.size = max(16, min(120, int(float(size))))
                except (TypeError, ValueError):
                    pass
            if opacity is not None:
                try:
                    self.opacity = max(10, min(100, int(float(opacity))))
                except (TypeError, ValueError):
                    pass
            if outline is not None:
                try:
                    self.outline = max(0, min(8, int(float(outline))))
                except (TypeError, ValueError):
                    pass

    def _header(self):
        alpha = max(0, min(255, round((100 - self.opacity) * 255 / 100)))
        outline_alpha = max(0, min(255, round(alpha * 0.85)))
        primary = f'&H{alpha:02X}FFFFFF'
        outline_col = f'&H{outline_alpha:02X}000000'
        bottom_size = max(14, round(self.size * 0.9))
        return (
            "[Script Info]\nTitle: Kick comments\nScriptType: v4.00+\n"
            "PlayResX: 1920\nPlayResY: 1080\nWrapStyle: 2\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"Style: Flow,{self.font},{self.size},{primary},&H000000FF,{outline_col},"
            f"&H64000000,-1,0,0,0,100,100,0,0,1,{self.outline},0,7,0,0,0,1\n"
            f"Style: Bottom,{self.font},{bottom_size},{primary},&H000000FF,{outline_col},"
            f"&H64000000,-1,0,0,0,100,100,0,0,1,{self.outline},0,2,20,20,30,1\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, "
            "MarginV, Effect, Text\n"
        )

    @staticmethod
    def _stamp(seconds):
        centiseconds = int(round(max(0.0, seconds) * 100))
        hours, centiseconds = divmod(centiseconds, 360000)
        minutes, centiseconds = divmod(centiseconds, 6000)
        return f'{hours}:{minutes:02}:{centiseconds // 100:02}.{centiseconds % 100:02}'

    @staticmethod
    def escape(text):
        return str(text or '').replace('\\', '＼').replace('{', '｛') \
            .replace('}', '｝').replace('\r', ' ').replace('\n', ' ')[:300]

    def add(self, comment, now=None, color='', comment_id=''):
        now = time.monotonic() if now is None else now
        if isinstance(comment, dict):
            color = color or comment.get('color') or ''
            comment_id = comment_id or comment.get('id') or ''
        text = self.escape(comment.get('text') if isinstance(comment, dict) else comment)
        if not text:
            return
        color = str(color or '').strip().lstrip('#').upper()
        if not re.fullmatch(r'[0-9A-F]{6}', color):
            color = ''
        with self._lock:
            self._lane = (self._lane + 1) % self.lanes
            self.comments.append((now, self._lane, text, color, str(comment_id or '')))
            self.comments = [c for c in self.comments
                             if now - c[0] < self.duration + 5][-200:]
            self._write_locked()

    def remove(self, comment_id):
        comment_id = str(comment_id or '')
        if not comment_id:
            return
        with self._lock:
            kept = [c for c in self.comments if not (len(c) > 4 and c[4] == comment_id)]
            if len(kept) != len(self.comments):
                self.comments = kept
                self._write_locked()

    @staticmethod
    def _color_tag(color):
        if not color or color == 'FFFFFF':
            return ''
        return f'\\c&H{color[4:6]}{color[2:4]}{color[0:2]}&'

    def write(self, comments):
        with self._lock:
            self.comments = list(comments)
            self._write_locked()

    def _write_locked(self):
        lines = [self._header()]
        natural_step = max(28, round(self.size * 1.27))
        max_step = max(24, (1020 - self.size) // max(1, self.lanes - 1))
        step = min(natural_step, max_step)
        top_y = 48 if step < 56 else 60
        for entry in self.comments:
            at, lane, text = entry[:3]
            tag = self._color_tag(entry[3] if len(entry) > 3 else '')
            start = at - self.started
            end = start + self.duration
            if self.flow:
                y = top_y + (lane % self.lanes) * step
                end_x = -max(300, min(3200, int(len(text) * self.size * 0.95)))
                effect = f'{{\\move(2050,{y},{end_x},{y}){tag}}}'
                lines.append(f'Dialogue: 0,{self._stamp(start)},{self._stamp(end)},'
                             f'Flow,,0,0,0,,{effect}{text}\n')
            else:
                prefix = f'{{{tag}}}' if tag else ''
                lines.append(f'Dialogue: 0,{self._stamp(start)},{self._stamp(end)},'
                             f'Bottom,,0,0,0,,{prefix}{text}\n')
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix('.tmp')
            tmp.write_text(''.join(lines), encoding='utf-8-sig')
            tmp.replace(self.path)
        except OSError:
            pass

    def cleanup(self):
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


# --- Realtime chat / live-start events (Pusher) ----------------------

SPECIAL_COLORS = {'gift': 'FFC000', 'reward': '00E5FF', 'sub': '53FC18', 'raid': 'FF8A65'}


def _special_comment(text, color, author='', raw=None, ident=''):
    return {'author': _text(author, 100), 'text': text, 'raw': raw or text,
            'id': _text(ident, 100), 'color': color, 'special': True}


def _plain_emotes(raw):
    return re.sub(r'\[emote:\d+:([^\]]+)\]', r':\1:', raw)


def parse_chat_message(payload):
    if not isinstance(payload, dict):
        return None
    sender = payload.get('sender') if isinstance(payload.get('sender'), dict) else {}
    raw = _text(payload.get('content'), 500)
    # 'text' names stamps as :name: (subtitles, NG words); 'raw' keeps the
    # [emote:id:name] tokens so the overlay can draw the stamp images.
    content = _plain_emotes(raw)
    if payload.get('type') == 'celebration':
        metadata = payload.get('metadata') if isinstance(payload.get('metadata'), dict) else {}
        celebration = metadata.get('celebration') if isinstance(metadata.get('celebration'), dict) else {}
        months = _int(celebration.get('total_months'))
        user = _text(sender.get('username'), 100)
        head = f'【継続サブ】{user}（{months}か月）' if months else f'【継続サブ】{user}'
        return _special_comment(head + (' ' + content if content else ''), SPECIAL_COLORS['sub'],
                                user, head + (' ' + raw if raw else ''), payload.get('id'))
    if not content:
        return None
    return {'author': _text(sender.get('username'), 100), 'text': content,
            'raw': raw, 'id': _text(payload.get('id'), 100)}


def parse_deleted_message_id(payload):
    """Kick message id carried by a MessageDeletedEvent, or ''."""
    if not isinstance(payload, dict):
        return ''
    message = payload.get('message')
    return _text(message.get('id') if isinstance(message, dict) else payload.get('id'), 100)


def parse_livestream_update(payload):
    """Changed title / category / language / mature flag of a LivestreamUpdated
    event as a dict of only the fields present, or None."""
    if not isinstance(payload, dict):
        return None
    live = payload.get('livestream') if isinstance(payload.get('livestream'), dict) else payload
    info = {}
    title = _text(live.get('session_title') or live.get('title'), 1000)
    if title:
        info['title'] = title
    categories = live.get('categories')
    if isinstance(categories, list):
        first = categories[0] if categories and isinstance(categories[0], dict) else {}
        info['category'] = _text(first.get('name'), 200)
    language = _text(live.get('language'), 32).lower()
    if language:
        info['language'] = language
    if 'is_mature' in live:
        info['is_mature'] = bool(live.get('is_mature'))
    return info or None


def parse_special_event(event, payload):
    """A comment-shaped dict (special=True, with a colour) for gifts, point
    redemptions, subscriptions and raids; None for anything else."""
    if not isinstance(payload, dict):
        return None
    event = str(event or '')
    if event.endswith('KicksGifted'):
        sender = payload.get('sender') if isinstance(payload.get('sender'), dict) else {}
        gift = payload.get('gift') if isinstance(payload.get('gift'), dict) else {}
        user = _text(sender.get('username'), 100)
        name = _text(gift.get('name') or gift.get('gift_id'), 100)
        amount = _int(gift.get('amount'))
        raw_msg = _text(payload.get('message'), 300)
        head = f'【ギフト】{user}: {name}（{amount} KICKs）'
        return _special_comment(head + (' ' + _plain_emotes(raw_msg) if raw_msg else ''),
                                SPECIAL_COLORS['gift'], user,
                                head + (' ' + raw_msg if raw_msg else ''))
    if event.endswith('RewardRedeemedEvent'):
        user = _text(payload.get('username'), 100)
        title = _text(payload.get('reward_title'), 200)
        note = _text(payload.get('user_input'), 200)
        text = f'【ポイント交換】{user}: {title}' + (f' — {note}' if note else '')
        return _special_comment(text, SPECIAL_COLORS['reward'], user)
    if event.endswith('GiftedSubscriptionsEvent'):
        chunk = payload.get('chunk_details')
        if isinstance(chunk, dict) and _int(chunk.get('chunk_index')) > 0:
            return None  # one banner per multi-gift, not one per chunk
        gifter = _text(payload.get('gifter_username'), 100) or '匿名'
        names = payload.get('gifted_usernames')
        count = _int(payload.get('gifted_total')) or (len(names) if isinstance(names, list) else 0) or 1
        return _special_comment(f'【ギフトサブ】{gifter} が {count}件のサブスクをギフトしました',
                                SPECIAL_COLORS['sub'], gifter)
    if event.endswith('SubscriptionEvent'):
        user = _text(payload.get('username'), 100)
        months = _int(payload.get('months')) or 1
        note = _text(payload.get('custom_message'), 200)
        head = f'【サブスク】{user}（{months}か月）' if months > 1 \
            else f'【サブスク】{user} がサブスク登録しました'
        return _special_comment(head + (f' — {note}' if note else ''), SPECIAL_COLORS['sub'], user)
    if event.endswith(('StreamHostedEvent', 'StreamHostEvent')):
        user = payload.get('user') if isinstance(payload.get('user'), dict) else {}
        message = payload.get('message') if isinstance(payload.get('message'), dict) else {}
        host = _text(user.get('username') or payload.get('host_username'), 100)
        viewers = _int(message.get('numberOfViewers') or payload.get('number_viewers'))
        text = (f'【レイド】{host} から {viewers}人でホストされました' if viewers
                else f'【レイド】{host} からホストされました')
        return _special_comment(text, SPECIAL_COLORS['raid'], host)
    return None


def pusher_connection(client, channel_id=None):
    """Ask Kick which realtime app to use, as kick.com itself does.

    The web app posts its client id plus the providers it accepts and
    gets {data: {connections: [{provider, credentials: {app_key,
    cluster}}]}}; without 'capabilities' the endpoint answers 400."""
    body = {'client': {'id': str(uuid.uuid4()), 'type': 'web'},
            'capabilities': {'accepted_providers': [{'provider': 'pusher'}]}}
    url = (f'https://web.kick.com/api/v1/realtime/channels/{int(channel_id)}/chat/connection'
           if channel_id else 'https://web.kick.com/api/v1/realtime/connection')
    try:
        response = client.http.post(url, json=body,
                                    headers=dict(HEADERS, Origin='https://kick.com'),
                                    timeout=(5, 15))
        data = response.json() if response.status_code == 200 else {}
    except (requests.RequestException, ValueError, TypeError):
        return None
    return parse_pusher_connection(data)


def parse_pusher_connection(data):
    data = data.get('data', data) if isinstance(data, dict) else {}
    connections = data.get('connections') if isinstance(data, dict) else None
    if isinstance(data, dict) and connections is None:
        connections = [data]
    for item in connections if isinstance(connections, list) else []:
        if not isinstance(item, dict) or item.get('provider', 'pusher') != 'pusher':
            continue
        credentials = item.get('credentials') if isinstance(item.get('credentials'), dict) else item
        key = _text(credentials.get('app_key') or credentials.get('key'), 100)
        cluster = _text(credentials.get('cluster'), 32)
        if re.fullmatch(r'[0-9a-f]{8,64}', key) and re.fullmatch(r'[a-z0-9-]{1,32}', cluster):
            return {'key': key, 'cluster': cluster}
    return None


class KickChat(threading.Thread):
    """Chat comments for one channel; reconnects with backoff."""

    def __init__(self, stream, on_comment, on_live=None, client=None,
                 on_delete=None, on_clear=None, on_update=None):
        super().__init__(daemon=True, name='kick-chat')
        self.stream = stream
        self.on_comment = on_comment
        self.on_live = on_live
        self.on_delete = on_delete
        self.on_clear = on_clear
        self.on_update = on_update
        self._owns_client = client is None
        self.client = client or KickClient()
        self.stop_event = threading.Event()
        self._socket = None
        self._seen = deque(maxlen=128)

    def stop(self):
        self.stop_event.set()
        sock = self._socket
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def run(self):
        delay = 2
        try:
            while not self.stop_event.is_set():
                try:
                    if self._session():
                        delay = 2
                except Exception:
                    pass
                if self.stop_event.wait(delay):
                    return
                delay = min(60, delay * 2)
        finally:
            if self._owns_client:
                self.client.close()

    def _session(self):
        connection = pusher_connection(self.client, self.stream.get('channel_id') or 0)
        if not connection or not connection['key']:
            return False
        url = (f"wss://ws-{connection['cluster']}.pusher.com/app/{connection['key']}"
               '?protocol=7&client=js&version=8.4.0&flash=false')
        socket = websocket.create_connection(
            url, timeout=15, origin='https://kick.com',
            header=['User-Agent: ' + HEADERS['User-Agent']])
        self._socket = socket
        try:
            socket.settimeout(35)
            channels = []
            chatroom = self.stream.get('chatroom_id')
            if chatroom:
                # Kick spreads chat events over these channels: messages and
                # deletions (.v2), raids, and gifted subs / point redemptions.
                channels += [f'chatrooms.{chatroom}.v2', f'chatrooms.{chatroom}',
                             f'chatroom_{chatroom}']
            if self.stream.get('channel_id'):
                channels += [f"channel.{self.stream['channel_id']}",
                             f"channel_{self.stream['channel_id']}"]
            for name in channels:
                socket.send(json.dumps({'event': 'pusher:subscribe',
                                        'data': {'channel': name}}))
            while not self.stop_event.is_set():
                try:
                    raw_msg = socket.recv()
                    if not raw_msg:
                        break
                    packet = json.loads(raw_msg)
                    if not isinstance(packet, dict):
                        continue
                except websocket.WebSocketTimeoutException:
                    socket.send(json.dumps({'event': 'pusher:ping', 'data': {}}))
                    continue
                event = str(packet.get('event', '') or '')
                data = packet.get('data')
                if event == 'pusher:ping':
                    socket.send(json.dumps({'event': 'pusher:pong', 'data': {}}))
                    continue
                key = (event, data if isinstance(data, str) else json.dumps(data, sort_keys=True))
                if key in self._seen:
                    continue  # the same event reached us on two channels
                self._seen.append(key)
                if isinstance(data, str):
                    try:
                        data = json.loads(data)
                    except ValueError:
                        data = {}
                self._dispatch(event, data)
            return True
        finally:
            self._socket = None
            try:
                socket.close()
            except Exception:
                pass

    def _dispatch(self, event, data):
        if not isinstance(data, dict):
            data = {}
        if event.endswith('ChatMessageEvent'):
            comment = parse_chat_message(data)
            if comment:
                self.on_comment(comment)
        elif event.endswith('MessageDeletedEvent'):
            comment_id = parse_deleted_message_id(data)
            if comment_id and self.on_delete:
                self.on_delete(comment_id)
        elif event.endswith('ChatroomClearEvent'):
            if self.on_clear:
                self.on_clear()
        elif event.endswith('LivestreamUpdated'):
            info = parse_livestream_update(data)
            if info and self.on_update:
                self.on_update(info)
        elif event.endswith(('StreamerIsLive', 'LivestreamCreated')):
            if self.on_live:
                self.on_live(True)
        elif event.endswith(('StreamerIsOffline', 'LivestreamDeleted', 'StopStreamBroadcast')):
            if self.on_live:
                self.on_live(False)
        else:
            special = parse_special_event(event, data)
            if special:
                self.on_comment(special)


class KickViewerSession(threading.Thread):
    """Reports watch time to Kick while a stream is really playing.

    Kick counts level / daily-reward watch time from the viewer websocket
    the web player keeps open. MPC-BE plays the stream outside that page,
    so this session sends the same few messages (channel handshake every
    15 s, a watch event every `interval` s, a ping every 30 s) but only
    while is_watching() is true, and leaves the channel as soon as it
    turns false. Nothing is sent without a Kick login."""

    HANDSHAKE_SECONDS = 15
    PING_SECONDS = 30
    # Failures in a row (each retried 5 s, 10 s, ... 60 s apart) before the
    # session gives up for this playback. A connection that stayed up for
    # HEALTHY_SECONDS was working, so its drop does not count.
    MAX_FAILURES = 5
    HEALTHY_SECONDS = 120

    def __init__(self, slug, cookies, is_watching, client_factory=None,
                 ws_factory=None, clock=time.monotonic):
        super().__init__(daemon=True, name='kick-viewer')
        self.slug = slug
        self.cookies = cookies
        self.is_watching = is_watching
        self.client_factory = client_factory or KickClient
        self.ws_factory = ws_factory or websocket.create_connection
        self.clock = clock
        self.stop_event = threading.Event()
        self._socket = None

    def stop(self):
        self.stop_event.set()
        sock = self._socket
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def run(self):
        delay, failures = 5, 0
        while not self.stop_event.is_set():
            if not has_kick_session(self.cookies):
                return
            if not self.is_watching():
                if self.stop_event.wait(1.0):
                    return
                continue
            started = self.clock()
            try:
                if self._session():
                    delay, failures = 5, 0
                    continue
            except KickLoginRequired:
                return
            except Exception:
                pass
            if self.clock() - started >= self.HEALTHY_SECONDS:
                delay, failures = 5, 0  # it worked for a while: not a failure
            else:
                failures += 1
            if failures >= self.MAX_FAILURES:
                return  # Kick keeps refusing: stop asking until the next playback
            if self.stop_event.wait(delay):
                return
            delay = min(60, delay * 2)

    def _send(self, socket, kind, message=None):
        frame = {'type': kind}
        if message is not None:
            frame['data'] = {'message': message}
        socket.send(json.dumps(frame))

    def _session(self):
        """True when it ended because playback stopped, False on a failure."""
        client = self.client_factory(self.cookies)
        try:
            info = client.channel_watch_info(self.slug)
            if not info:
                return False
            interval = client.watch_tracking_interval()
            token = client.viewer_token()
        finally:
            client.close()
        if not token:
            return False
        socket = self.ws_factory(f'{VIEWER_WS_URL}?token={quote(token, safe="")}',
                                 timeout=15, origin='https://kick.com',
                                 header=['User-Agent: ' + HEADERS['User-Agent']])
        self._socket = socket
        channel = str(info['channel_id'])
        last_hand = last_event = None
        last_ping = self.clock()
        try:
            socket.settimeout(1.0)
            while not self.stop_event.is_set():
                if not self.is_watching():
                    return True
                now = self.clock()
                if last_hand is None or now - last_hand >= self.HANDSHAKE_SECONDS:
                    self._send(socket, 'channel_handshake', {'channelId': channel})
                    last_hand = now
                if last_event is None or now - last_event >= interval:
                    self._send(socket, 'user_event', {
                        'name': 'tracking.user.watch.livestream',
                        'channel_id': info['channel_id'],
                        'livestream_id': info['livestream_id'],
                        'vod_id': info['vod_id']})
                    last_event = now
                if now - last_ping >= self.PING_SECONDS:
                    self._send(socket, 'ping')
                    last_ping = now
                try:
                    if not socket.recv():
                        return False
                except websocket.WebSocketTimeoutException:
                    pass
            return True
        finally:
            self._socket = None
            try:
                self._send(socket, 'channel_disconnect', {'channelId': channel})
            except Exception:
                pass
            try:
                socket.close()
            except Exception:
                pass


def kick_watch_targets(streams, notify_enabled, notify_disabled, auto_start):
    """Followed channels to watch for live-start push events.

    Notification and auto-start are independent per-streamer choices:
    a channel is watched when its notification is on (and the global
    Kick notification switch is on) or when auto-start is on.
    """
    disabled = {str(s).lower() for s in (notify_disabled or [])}
    auto = {str(s).lower() for s in (auto_start or [])}
    result = []
    for s in streams or []:
        slug = str(s.get('slug') or '').lower()
        if slug and (slug in auto or (notify_enabled and slug not in disabled)):
            result.append(s)
    return result


def kick_live_actions(slug, notify_enabled, notify_disabled, auto_start):
    """(notify, auto_start) for a live-start event, decided independently."""
    slug = str(slug or '').lower()
    auto = slug in {str(s).lower() for s in (auto_start or [])}
    notify = bool(notify_enabled) and slug not in {
        str(s).lower() for s in (notify_disabled or [])}
    return notify, auto


class KickLiveWatcher(threading.Thread):
    """Live-start push for watched followed channels.

    One realtime socket subscribes to each watched channel; a
    StreamerIsLive event fires once per live session (notification
    and/or auto-start, decided by the caller). This replaces
    polling, which Kick's terms and rate limits make risky."""

    def __init__(self, streams, on_live, client=None, on_offline=None, on_update=None,
                 on_reconnect=None):
        super().__init__(daemon=True, name='kick-live-watch')
        seen = set()
        self.streams = []
        for stream in streams:
            key = stream.get('channel_id')
            if key and key not in seen:
                seen.add(key)
                self.streams.append(stream)
        self.on_live = on_live
        self.on_offline = on_offline
        self.on_update = on_update
        # Pusher does not replay events missed while disconnected: tell the
        # caller when a later connection is up so it can catch up once.
        self.on_reconnect = on_reconnect
        self._connections = 0
        self._owns_client = client is None
        self.client = client or KickClient()
        self.stop_event = threading.Event()
        self._socket = None
        self._live = {s['slug'] for s in self.streams if s.get('is_live')}

    def stop(self):
        self.stop_event.set()
        sock = self._socket
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def run(self):
        delay = 5
        try:
            while not self.stop_event.is_set() and self.streams:
                try:
                    if self._session():
                        delay = 5
                except Exception:
                    pass
                if self.stop_event.wait(delay):
                    return
                delay = min(300, delay * 2)
        finally:
            if self._owns_client:
                self.client.close()

    def _session(self):
        connection = pusher_connection(self.client)
        if not connection or not connection['key']:
            return False
        url = (f"wss://ws-{connection['cluster']}.pusher.com/app/{connection['key']}"
               '?protocol=7&client=js&version=8.4.0&flash=false')
        socket = websocket.create_connection(
            url, timeout=15, origin='https://kick.com',
            header=['User-Agent: ' + HEADERS['User-Agent']])
        self._socket = socket
        by_channel = {}
        try:
            socket.settimeout(35)
            for stream in self.streams:
                for name in (f"channel.{stream['channel_id']}", f"channel_{stream['channel_id']}"):
                    by_channel[name] = stream
                    socket.send(json.dumps({'event': 'pusher:subscribe',
                                            'data': {'channel': name}}))
            self._connections += 1
            if self._connections > 1 and self.on_reconnect and not self.stop_event.is_set():
                self.on_reconnect()
            awaiting_pong = False
            while not self.stop_event.is_set():
                try:
                    raw_msg = socket.recv()
                    if not raw_msg:
                        break
                    awaiting_pong = False
                    packet = json.loads(raw_msg)
                    if not isinstance(packet, dict):
                        continue
                except websocket.WebSocketTimeoutException:
                    if awaiting_pong:
                        # Nothing came back to our ping: the socket is dead.
                        # Leave so run() reconnects and catches up.
                        break
                    awaiting_pong = True
                    socket.send(json.dumps({'event': 'pusher:ping', 'data': {}}))
                    continue
                event = str(packet.get('event', '') or '')
                event_l = event.lower()
                stream = by_channel.get(packet.get('channel', ''))
                if not stream:
                    if event == 'pusher:ping':
                        socket.send(json.dumps({'event': 'pusher:pong', 'data': {}}))
                    continue
                if event_l.endswith(('streamerislive', 'livestreamcreated')):
                    if stream['slug'] not in self._live:
                        self._live.add(stream['slug'])
                        payload = packet.get('data')
                        if isinstance(payload, str):
                            try:
                                payload = json.loads(payload)
                            except ValueError:
                                payload = {}
                        live_obj = (payload.get('livestream')
                                    if isinstance(payload, dict) and isinstance(payload.get('livestream'), dict)
                                    else payload if isinstance(payload, dict) else {})
                        info = dict(stream, is_live=True)
                        if live_obj.get('id'):
                            info['live_id'] = str(live_obj['id'])
                        title = _text(live_obj.get('session_title') or live_obj.get('title'), 1000)
                        if title:
                            info['title'] = title
                        self.on_live(info)
                elif event_l.endswith('livestreamupdated'):
                    payload = packet.get('data')
                    if isinstance(payload, str):
                        try:
                            payload = json.loads(payload)
                        except ValueError:
                            payload = {}
                    info = parse_livestream_update(payload)
                    if info and self.on_update:
                        self.on_update(stream['slug'], info)
                elif event_l.endswith(('streamerisoffline', 'livestreamdeleted', 'stopstreambroadcast')):
                    was_live = stream['slug'] in self._live
                    self._live.discard(stream['slug'])
                    if was_live and self.on_offline:
                        self.on_offline(stream['slug'])
                elif event == 'pusher:ping':
                    socket.send(json.dumps({'event': 'pusher:pong', 'data': {}}))
            return True
        finally:
            self._socket = None
            try:
                socket.close()
            except Exception:
                pass
