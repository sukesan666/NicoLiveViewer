"""Timeshift reservations for anime screenings (design 3.4, stage 4).

The client talks to the unofficial endpoints confirmed on 2026-12-21:
POST / PATCH / DELETE https://live2.nicovideo.jp/api/v2/programs/{lv}/timeshift/reservation
(reserve / use the viewing ticket / delete) and the reservation list page.
The planner is pure: it never talks to the network.
"""
import json
import math
import re
import threading
import time

import requests
from lxml import html

from .sessions import clean_cookies

API = 'https://live2.nicovideo.jp/api/v2/programs/{}/timeshift/reservation'
LIST_URL = 'https://live.nicovideo.jp/embed/timeshift-reservations'
WATCH_URL = 'https://live.nicovideo.jp/watch/{}'
STATES = ('candidate', 'reserved', 'ready', 'fetching', 'done', 'skipped', 'failed')
FINAL = ('done', 'skipped', 'failed')
CHECK_SECONDS = 300
FETCH_DELAY = 180
RETRY_SECONDS = 1800
MAX_ATTEMPTS = 3
FREE_LIMIT = 10


class TimeshiftError(ValueError):
    pass


def _lv(value):
    text = str(value or '')
    if not re.fullmatch(r'lv[0-9]{1,20}', text):
        raise TimeshiftError('番組IDを確認してください。')
    return text


def _epoch(value):
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)) and math.isfinite(value) and 0 < value < 4102444800:
        return float(value)
    if isinstance(value, str):
        from datetime import datetime
        try:
            return datetime.fromisoformat(value.replace('+0900', '+09:00')).timestamp()
        except ValueError:
            return 0
    return 0


def _props(text):
    try:
        nodes = html.fromstring(text).xpath('//*[@id="embedded-data"]/@data-props')
        value = json.loads(nodes[0])
        if isinstance(value, dict):
            return value
    except (ValueError, IndexError, TypeError):
        pass
    raise TimeshiftError('ページの情報を読み取れません。ログイン状態を確認してください。')


class TimeshiftClient:
    """Reserve, use and delete timeshift tickets with the app's session."""

    def __init__(self, cookies, session=None):
        self.session = session or requests.Session()
        if session is None:
            self.session.headers.update({'User-Agent': 'Mozilla/5.0 NicoLiveStudio/1.0'})
        for c in clean_cookies(cookies):
            self.session.cookies.set(c['name'], c['value'], domain=c['domain'], path='/',
                                     secure=True, expires=c['expires'])

    def close(self):
        self.session.cookies.clear()
        self.session.close()

    def _get(self, url):
        r = self.session.get(url, timeout=15, allow_redirects=False)
        if r.status_code != 200:
            raise TimeshiftError('ページを取得できません。ログイン状態を確認してください。')
        return _props(r.text)

    def _call(self, method, lv):
        lv = _lv(lv)
        headers = {'Accept': 'application/json', 'Origin': 'https://live.nicovideo.jp',
                   'Referer': WATCH_URL.format(lv)}
        if method == 'POST':
            headers['X-Frontend-Id'] = '9'
        r = self.session.request(method, API.format(lv), headers=headers, timeout=15, allow_redirects=False)
        if r.status_code == 200:
            return
        try:
            code = str(((r.json() or {}).get('meta') or {}).get('errorCode') or '')
        except ValueError:
            code = ''
        raise TimeshiftError(self.message(r.status_code, code))

    @staticmethod
    def message(status, code=''):
        if status == 401:
            return 'ログインが必要です。'
        if code == 'TICKET_NOT_FOUND':
            return 'タイムシフト予約がありません。'
        if code in ('OVER_LIMIT', 'RESERVATION_LIMIT', 'LIMIT_EXCEEDED') or 'LIMIT' in code:
            return 'タイムシフト予約数の上限です。'
        if code == 'PROGRAM_NOT_FOUND' or status == 404:
            return '番組が見つかりません。'
        if status == 403:
            return 'タイムシフト予約できる時期を過ぎているか、予約できない番組です。'
        return f'タイムシフト予約の操作に失敗しました（HTTP {status}）。'

    def reserve(self, lv):
        self._call('POST', lv)

    def use_ticket(self, lv):
        self._call('PATCH', lv)

    def delete(self, lv):
        self._call('DELETE', lv)

    def reservations(self):
        """{lv: {'status', 'expire'}} for every reservation of the account."""
        d = self._get(LIST_URL)
        if not (d.get('user') or {}).get('isLoggedIn', True):
            raise TimeshiftError('ログインが必要です。')
        items = (d.get('reservations') or {}).get('reservations')
        if not isinstance(items, list):
            raise TimeshiftError('タイムシフト予約リストを読み取れません。')
        result = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            lv = str(item.get('nicoliveProgramId') or '')
            if not re.fullmatch(r'lv[0-9]{1,20}', lv):
                continue
            setting = item.get('timeshiftSetting') or {}
            ticket = item.get('timeshiftTicket') or {}
            expire = ticket.get('expireTimeMs')
            result[lv] = {'status': str(setting.get('status') or ''),
                          'expire': expire / 1000 if isinstance(expire, (int, float)) and not isinstance(expire, bool) else 0}
        return result

    def program(self, lv):
        """Times and state of one program from its watch page."""
        d = self._get(WATCH_URL.format(_lv(lv)))
        program = d.get('program') or {}
        timeshift = d.get('programTimeshift') or {}
        return {'status': str(program.get('status') or ''),
                'begin': _epoch(program.get('beginTime')),
                'end': _epoch(program.get('endTime')),
                'open': _epoch(program.get('openTime')),
                'deadline': _epoch((timeshift.get('reservation') or {}).get('expireTime')),
                'publication_end': _epoch((timeshift.get('publication') or {}).get('expireTime')),
                'reserved': bool((d.get('userProgramReservation') or {}).get('isReserved')),
                'premium': str((d.get('user') or {}).get('accountType') or '') == 'premium'}


def is_retrospective(entry):
    title = str(entry.get('title') or '')
    episode = str(entry.get('episode') or '')
    return '振り返り' in title or '~' in episode or '～' in episode


class TimeshiftPlan:
    """Timeshift candidates and their state, saved in the app state."""

    def __init__(self, records=None):
        self.lock = threading.RLock()
        self.entries = {}
        # Newest last (insertion order): keep the latest 500.
        for r in (records if isinstance(records, list) else [])[-500:]:
            try:
                self._restore(r)
            except (TimeshiftError, TypeError, ValueError, AttributeError):
                pass

    def _restore(self, r):
        lv = _lv(r.get('id'))
        state = r.get('state') if r.get('state') in STATES else 'candidate'
        if state == 'fetching':
            state = 'ready'  # the job died with the app; fetch again
        entry = self._clean(r, lv)
        entry['state'] = state
        self.entries[lv] = entry

    @staticmethod
    def _clean(r, lv):
        entry = {'id': lv, 'url': WATCH_URL.format(lv),
                 'title': str(r.get('title') or lv)[:300],
                 'start': _epoch(r.get('start')),
                 'work_title': str(r.get('work_title') or '')[:300],
                 'episode': str(r.get('episode') or '')[:300],
                 'channel_id': str(r.get('channel_id') or '')[:100],
                 'thumbnail': str(r.get('thumbnail') or '')[:1000],
                 'reserved_by_app': bool(r.get('reserved_by_app')),
                 # 'full' records video and comments, 'comments' saves comments only.
                 'record_scope': 'full' if r.get('record_scope') == 'full' else 'comments',
                 # Explicit: the user asked for this timeshift (a timeshift rule or
                 # reservation); handled even while anime auto-reservation is off.
                 'explicit': bool(r.get('explicit')),
                 'source': str(r.get('source') or '')[:300],
                 'deleted': bool(r.get('deleted')),
                 'attempts': int(r.get('attempts') or 0) if str(r.get('attempts') or 0).isdecimal() else 0,
                 'message': str(r.get('message') or '')[:300]}
        for key in ('deadline', 'end', 'publication_end', 'next_at'):
            entry[key] = _epoch(r.get(key))
        entry['path'] = r.get('path')[:4096] if isinstance(r.get('path'), str) else ''
        return entry

    def add(self, program):
        """Record a screening found by the anime rule; returns True if new."""
        url = str(program.get('url') or '')
        lv = _lv(url.rsplit('/', 1)[-1] if url else program.get('id'))
        with self.lock:
            old = self.entries.get(lv)
            if old:
                if program.get('explicit') and old['state'] in ('skipped', 'failed'):
                    # The user asks again for a cancelled or failed one: plan
                    # it anew. A reservation the app still holds is reused.
                    holding = old['reserved_by_app'] and not old['deleted']
                    old.update(state='reserved' if holding else 'candidate', explicit=True, attempts=0, next_at=0,
                               record_scope='full' if program.get('record_scope') == 'full' else old['record_scope'],
                               message='タイムシフト予約済み（アプリ）' if holding else '予約候補')
                    return True
                # A video rule finding an anime candidate widens it (the
                # recording carries the comments too).
                if program.get('record_scope') == 'full' and old['state'] not in FINAL + ('fetching',):
                    old['record_scope'] = 'full'
                if program.get('explicit'):
                    old['explicit'] = True
                return False
            entry = self._clean(program, lv)
            entry.update(state='candidate', message='予約候補', reserved_by_app=False, deleted=False, attempts=0)
            self.entries[lv] = entry
            return True

    def snapshot(self):
        with self.lock:
            return [dict(e) for e in self.entries.values()]

    def get(self, lv):
        with self.lock:
            entry = self.entries.get(lv)
            return dict(entry) if entry else None

    def update(self, lv, **values):
        with self.lock:
            entry = self.entries.get(lv)
            if entry:
                entry.update(values)

    def prune(self, now):
        """Forget finished entries a week after the program."""
        with self.lock:
            for lv, e in list(self.entries.items()):
                if e['state'] in FINAL and (e['deleted'] or not e['reserved_by_app']) and e['start'] and e['start'] < now - 7 * 86400:
                    del self.entries[lv]

    def has_explicit_work(self):
        with self.lock:
            return any(e['explicit'] and e['state'] not in FINAL or e['reserved_by_app'] and not e['deleted']
                       for e in self.entries.values())

    def app_reserved(self):
        with self.lock:
            return {lv for lv, e in self.entries.items() if e['reserved_by_app'] and not e['deleted']}


def plan(entries, reservations, budget, now, lead=7200, limit=FREE_LIMIT):
    """Decide what to do now. Pure; returns a list of (action, lv).

    actions: 'inspect' (read the watch page for times/state), 'reserve',
    'adopt' (the user reserved a candidate by hand: fetch it, never delete
    it), 'skip', 'fetch', 'delete', 'forget' (the user deleted our
    reservation).
    Only reservations the app made are ever deleted.
    """
    actions = []
    reserved_ids = set(reservations)
    app_ids = {e['id'] for e in entries if e['reserved_by_app'] and not e['deleted']} & reserved_ids
    for e in entries:
        lv = e['id']
        if e['reserved_by_app'] and not e['deleted'] and lv not in reserved_ids and e['state'] not in FINAL:
            actions.append(('forget', lv))
            app_ids.discard(lv)
    forgotten = {lv for a, lv in actions if a == 'forget'}
    app_used = len(app_ids)
    free = max(0, min(budget - app_used, limit - len(reserved_ids)))
    wanted = []
    for e in entries:
        lv = e['id']
        if lv in forgotten:
            continue
        state = e['state']
        if state == 'candidate':
            if lv in reserved_ids:
                actions.append(('adopt', lv))
                continue
            if e['deadline'] and now >= e['deadline']:
                actions.append(('skip', lv))
            elif not e['start']:
                # Unknown start time: read it from the watch page first.
                if e['next_at'] <= now:
                    actions.append(('inspect', lv))
            elif now >= e['start'] - lead:
                if not e['deadline']:
                    if e['next_at'] <= now:
                        actions.append(('inspect', lv))
                else:
                    wanted.append(e)
        elif state == 'reserved':
            if (not e['start'] or now >= e['start']) and e['next_at'] <= now:
                actions.append(('inspect', lv))
        elif state == 'ready':
            if e['next_at'] <= now:
                actions.append(('fetch', lv))
        elif state in FINAL and e['reserved_by_app'] and not e['deleted']:
            # Already gone from the list (expired or deleted by hand): just
            # note it; deleting it again would fail every five minutes.
            actions.append(('delete' if lv in reserved_ids else 'forget', lv))
        if state in ('reserved', 'ready') and e['reserved_by_app'] and not e['deleted'] \
                and e['publication_end'] and now >= e['publication_end'] - 86400:
            actions.append(('delete', lv))
    wanted.sort(key=lambda e: (is_retrospective(e), e['start'], e['id']))
    for e in wanted[:free]:
        actions.append(('reserve', e['id']))
    return actions
