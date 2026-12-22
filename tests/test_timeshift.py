import unittest
from unittest.mock import MagicMock, patch

from nicoview.scheduler import Scheduler
from nicoview.settings import clean_settings
from nicoview.timeshift import (TimeshiftClient, TimeshiftError, TimeshiftPlan, is_retrospective, plan,
                                reconcile, ticket_expired)

NOW = 1_800_000_000


def entry(lv, start, state='candidate', **values):
    e = TimeshiftPlan._clean({'id': lv, 'title': values.pop('title', lv), 'start': start}, lv)
    e.update(state=state, **values)
    return e


class PlannerTests(unittest.TestCase):
    def test_reserves_only_inside_the_lead_window_and_before_deadline(self):
        entries = [entry('lv1', NOW + 3600, deadline=NOW + 1200),        # inside 2 h
                   entry('lv2', NOW + 3 * 3600, deadline=NOW + 9000),    # too early
                   entry('lv3', NOW + 1800, deadline=NOW - 1)]           # deadline passed
        actions = plan(entries, {}, budget=8, now=NOW)
        self.assertIn(('reserve', 'lv1'), actions)
        self.assertNotIn(('reserve', 'lv2'), actions)
        self.assertIn(('skip', 'lv3'), actions)

    def test_unknown_deadline_is_inspected_first(self):
        actions = plan([entry('lv1', NOW + 3600)], {}, budget=8, now=NOW)
        self.assertEqual(actions, [('inspect', 'lv1')])

    def test_unknown_start_time_is_inspected(self):
        self.assertEqual(plan([entry('lv1', 0)], {}, budget=8, now=NOW), [('inspect', 'lv1')])
        self.assertEqual(plan([entry('lv1', 0, next_at=NOW + 60)], {}, budget=8, now=NOW), [])
        self.assertEqual(plan([entry('lv2', 0, 'reserved', reserved_by_app=True)], {'lv2': {}}, budget=8, now=NOW),
                         [('inspect', 'lv2')])

    def test_budget_and_account_limit(self):
        entries = [entry(f'lv{i}', NOW + 3600 + i, deadline=NOW + 1000) for i in range(1, 6)]
        mine = [entry('lv90', NOW - 600, 'reserved', reserved_by_app=True)]
        reservations = {'lv90': {}, **{f'lv{100 + i}': {} for i in range(7)}}  # 8 of 10 used
        actions = plan(entries + mine, reservations, budget=8, now=NOW)
        self.assertEqual([lv for a, lv in actions if a == 'reserve'], ['lv1', 'lv2'])
        actions = plan(entries + mine, {'lv90': {}}, budget=3, now=NOW)
        self.assertEqual([lv for a, lv in actions if a == 'reserve'], ['lv1', 'lv2'])

    def test_single_episodes_before_retrospectives(self):
        entries = [entry('lv1', NOW + 600, deadline=NOW + 100, title='作品 1～11話振り返り上映会', episode='1~11話'),
                   entry('lv2', NOW + 3000, deadline=NOW + 100, title='作品 12話上映会', episode='12話')]
        self.assertTrue(is_retrospective(entries[0]))
        actions = plan(entries, {}, budget=1, now=NOW)
        self.assertEqual([lv for a, lv in actions if a == 'reserve'], ['lv2'])

    def test_user_reservations_are_adopted_and_never_deleted(self):
        entries = [entry('lv1', NOW + 3600, deadline=NOW + 1000),
                   entry('lv2', NOW - 7200, 'done', reserved_by_app=False)]
        actions = plan(entries, {'lv1': {}, 'lv2': {}}, budget=8, now=NOW)
        self.assertIn(('adopt', 'lv1'), actions)
        self.assertNotIn(('delete', 'lv2'), actions)
        self.assertNotIn(('reserve', 'lv1'), actions)

    def test_fetch_then_delete_ours(self):
        entries = [entry('lv1', NOW - 3600, 'reserved', reserved_by_app=True),
                   entry('lv2', NOW - 7200, 'ready', reserved_by_app=True, next_at=NOW - 1),
                   entry('lv3', NOW - 9000, 'done', reserved_by_app=True),
                   entry('lv4', NOW - 9000, 'failed', reserved_by_app=True),
                   entry('lv5', NOW - 9000, 'done', reserved_by_app=True, deleted=True)]
        actions = plan(entries, {f'lv{i}': {} for i in range(1, 5)}, budget=8, now=NOW)
        self.assertIn(('inspect', 'lv1'), actions)
        self.assertIn(('fetch', 'lv2'), actions)
        self.assertIn(('delete', 'lv3'), actions)
        self.assertNotIn(('delete', 'lv4'), actions)  # still watchable: kept for another try
        self.assertFalse([a for a in actions if a[1] == 'lv5'])

    def test_finished_reservation_already_gone_is_forgotten_not_deleted(self):
        done = entry('lv1', NOW - 9000, 'done', reserved_by_app=True)
        self.assertEqual(plan([done], {}, budget=8, now=NOW), [('forget', 'lv1')])
        # A held-but-gone entry does not use up the budget.
        cands = [entry('lv2', NOW + 3600, deadline=NOW + 1000)]
        self.assertIn(('reserve', 'lv2'), plan([done] + cands, {}, budget=1, now=NOW))

    def test_retry_waits_and_publication_end_frees_the_slot(self):
        waiting = entry('lv1', NOW - 7200, 'ready', reserved_by_app=True, next_at=NOW + 60)
        self.assertEqual(plan([waiting], {'lv1': {}}, 8, NOW), [])
        expiring = entry('lv2', NOW - 7200, 'reserved', reserved_by_app=True, publication_end=NOW + 3600, next_at=NOW + 60)
        # Its last day is still time enough to fetch it.
        self.assertEqual(plan([expiring], {'lv2': {}}, 8, NOW), [])
        expiring.update(state='ready', next_at=0)
        self.assertEqual(plan([expiring], {'lv2': {}}, 8, NOW), [('fetch', 'lv2')])
        self.assertEqual(plan([expiring], {'lv2': {}}, 8, NOW + 3600), [('expire', 'lv2'), ('delete', 'lv2')])

    def test_failed_fetch_can_be_retried(self):
        tp = TimeshiftPlan([{'id': 'lv1', 'start': NOW - 7200, 'state': 'failed', 'attempts': 3, 'reserved_by_app': True},
                            {'id': 'lv2', 'start': NOW - 7200, 'state': 'done'}])
        self.assertTrue(tp.retry('lv1'))
        self.assertFalse(tp.retry('lv2'))
        self.assertEqual(tp.get('lv1')['attempts'], 0)
        self.assertEqual(plan(tp.snapshot(), {'lv1': {}}, 8, NOW), [('fetch', 'lv1')])

    def test_reservation_removed_by_user_is_forgotten(self):
        actions = plan([entry('lv1', NOW + 600, 'reserved', reserved_by_app=True)], {}, 8, NOW)
        self.assertEqual(actions, [('forget', 'lv1')])


    def test_until_reserves_ahead_and_fetches_are_limited(self):
        ahead = entry('lv1', NOW + 15 * 3600, deadline=NOW + 14 * 3600)
        self.assertEqual(plan([ahead], {}, 8, NOW), [])
        self.assertEqual(plan([ahead], {}, 8, NOW, until=NOW + 24 * 3600), [('reserve', 'lv1')])
        ready = [entry(f'lv{i}', NOW - 7200, 'ready') for i in range(1, 6)]
        self.assertEqual(len(plan(ready, {}, 8, NOW)), 3)
        ready[0]['state'] = 'fetching'
        self.assertEqual(plan(ready, {}, 8, NOW), [('fetch', 'lv2'), ('fetch', 'lv3')])

    def test_program_without_a_reservation_deadline_is_not_inspected_forever(self):
        self.assertEqual(plan([entry('lv1', NOW - 60)], {}, 8, NOW), [('skip', 'lv1')])


class NightlyTests(unittest.TestCase):
    @staticmethod
    def rows(lv, *statuses, source='公式タグ：アニメ', at=NOW - 3600):
        return [{'time': at + i, 'url': f'https://live.nicovideo.jp/watch/{lv}', 'mode': 'record',
                 'title': lv, 'source': source, 'status': s} for i, s in enumerate(statuses)]

    def test_reconcile_finds_only_unrecorded_programs(self):
        rows = (self.rows('lv1', '開始', '完了') + self.rows('lv2', '予約期限切れ')
                + self.rows('lv3', '開始', 'エラー', '中断') + self.rows('lv4', '開始')  # the PC went down
                + self.rows('lv5', '開始', '中断')                       # stopped by the user
                + self.rows('lv6', '開始', 'エラー', '中断', source='手動')
                + self.rows('lv7', '開始') + self.rows('lv8', '予約期限切れ')
                + self.rows('lv9', '予約期限切れ', at=NOW - 8 * 86400)
                + self.rows('lv10', '開始', 'エラー', '中断', '開始', '完了'))
        recorded, missing = reconcile([], rows, {'lv7'}, {'lv8'}, NOW)
        self.assertEqual(recorded, 2)
        self.assertEqual([m['id'] for m in missing], ['lv2', 'lv3', 'lv4'])

    def test_reconcile_respects_the_plan(self):
        entries = [entry('lv1', NOW - 9000, 'failed', record_scope='full'),
                   entry('lv2', NOW - 9000, 'failed', record_scope='full', rescues=2),
                   entry('lv3', NOW - 9000, 'skipped', record_scope='full', cancelled=True),
                   entry('lv4', NOW - 9000, 'skipped', record_scope='full'),
                   entry('lv5', NOW - 9000, 'ready', record_scope='full'),
                   entry('lv6', NOW - 9000, 'done', record_scope='full'),
                   entry('lv7', NOW + 9000, 'skipped', record_scope='full')]
        missing = reconcile(entries, self.rows('lv4', '予約期限切れ'), set(), set(), NOW)[1]
        self.assertEqual(sorted(m['id'] for m in missing), ['lv1', 'lv4'])

    def test_rescue_plans_a_fetch(self):
        tp = TimeshiftPlan()
        tp.rescue({'id': 'lv1', 'title': 'a', 'start': NOW - 9000, 'source': '公式タグ：アニメ'}, no_ticket=True)
        e = TimeshiftPlan(tp.snapshot()).get('lv1')
        self.assertEqual((e['state'], e['record_scope'], e['no_ticket'], e['rescues'], e['reserved_by_app']),
                         ('ready', 'full', True, 1, False))
        # Its own reservation is gone, but it can be watched without one.
        tp = TimeshiftPlan([{'id': 'lv2', 'start': NOW - 9000, 'state': 'failed', 'reserved_by_app': True}])
        tp.rescue({'id': 'lv2'}, no_ticket=True)
        self.assertEqual(plan(tp.snapshot(), {}, 8, NOW), [('fetch', 'lv2')])

    def test_ticket_expired(self):
        info = {'status': 'ENDED', 'publication_end': NOW + 60}
        self.assertFalse(ticket_expired({'expire': 0}, info, NOW))
        self.assertFalse(ticket_expired({'expire': NOW + 60}, info, NOW))
        self.assertTrue(ticket_expired({'expire': NOW - 1}, info, NOW))
        self.assertTrue(ticket_expired({'expire': 0}, dict(info, publication_end=NOW - 1), NOW))
        self.assertFalse(ticket_expired({'expire': NOW - 1}, dict(info, status='RESERVED'), NOW))
        self.assertFalse(ticket_expired({'expire': 0}, dict(info, publication_end=0), NOW))  # no end date

    def test_check_rescues_and_deletes_only_what_is_safe(self):
        from types import SimpleNamespace
        from nicoview.studio_ui import StudioApp
        info = lambda **v: dict({'status': 'ENDED', 'begin': NOW - 5000, 'open': NOW - 5600, 'end': NOW - 3000,
                                 'publication_end': NOW + 86400, 'free': False}, **v)
        pages = {'lv1': info(), 'lv2': info(), 'lv3': info(publication_end=NOW - 1), 'lv4': info(status='RESERVED'),
                 'lv5': info(free=True), 'lv6': info(), 'lv7': info()}
        client = MagicMock()
        client.reservations.return_value = {lv: {'status': '', 'expire': 0} for lv in ('lv1', 'lv2', 'lv3', 'lv4', 'lv7')}
        client.program.side_effect = lambda lv: pages[lv]
        s = Scheduler()
        s.add({'url': 'https://live.nicovideo.jp/watch/lv8', 'start': NOW + 9000, 'source': '公式タグ：アニメ'}, 'record')
        s.add({'url': 'https://live.nicovideo.jp/watch/lv9', 'start': NOW + 9000}, 'record')  # by hand
        app = SimpleNamespace(scheduler=s, timeshift_plan=TimeshiftPlan(), jobs={}, events=MagicMock(), nightly_busy=False,
                              executions=self.rows('lv5', '予約期限切れ') + self.rows('lv6', '予約期限切れ') + self.rows('lv7', '予約期限切れ'),
                              settings={'recording_dir': 'x', 'ffmpeg_path': 'y'}, nightly_state=lambda: {},
                              cookies=lambda: [{'name': 'user_session'}])
        thread = lambda target, **k: SimpleNamespace(start=target)
        with patch('nicoview.timeshift.TimeshiftClient', return_value=client), \
             patch('nicoview.recording.whole_recording', side_effect=lambda root, lv, seconds, ffmpeg: 'f' if lv == 'lv1' and seconds == 2600 else ''), \
             patch('nicoview.studio_ui.threading.Thread', side_effect=thread):
            StudioApp.run_nightly_check(app, NOW)
        # lv1 is on disk, lv3 has expired; lv2 is unrecorded and lv4 to come.
        self.assertEqual([c.args[0] for c in client.delete.call_args_list], ['lv1', 'lv3'])
        kind, (_, _, rescued, lost, _, cleaned, error) = app.events.put.call_args.args[0]
        self.assertEqual((kind, error, cleaned), ('nightly_done', False, ['lv1', 'lv3']))
        self.assertEqual([p['id'] for p in rescued], ['lv5', 'lv7'])
        self.assertEqual([p['id'] for p in lost], ['lv6'])
        self.assertTrue(app.timeshift_plan.get('lv5')['no_ticket'])
        self.assertFalse(app.timeshift_plan.get('lv7')['no_ticket'])
        self.assertEqual(app.timeshift_plan.get('lv8')['state'], 'candidate')
        self.assertIsNone(app.timeshift_plan.get('lv9'))

    def test_check_is_due_once_a_day_after_the_search(self):
        from types import SimpleNamespace
        from nicoview.scheduler import next_official_search
        from nicoview.studio_ui import StudioApp
        three = next_official_search(NOW)
        at = [three - 86400]
        app = SimpleNamespace(settings={'timeshift_nightly': True}, nightly_busy=False, timeshift_busy=False, nightly_retry_at=0,
                              nightly_checked_at=lambda: at[0], scheduling=False, scheduler=MagicMock())
        app.scheduler.search_due.return_value = False
        self.assertFalse(StudioApp.nightly_due(app, three - 1))
        self.assertTrue(StudioApp.nightly_due(app, three + 1))
        app.scheduler.search_due.return_value = True
        self.assertFalse(StudioApp.nightly_due(app, three + 1))
        app.scheduler.search_due.return_value = False
        at[0] = three + 1
        self.assertFalse(StudioApp.nightly_due(app, three + 2))
        self.assertEqual(StudioApp.nightly_reserve_until(app), three + 86400 + 3 * 3600)
        app.settings['timeshift_nightly'] = False
        self.assertFalse(StudioApp.nightly_due(app, three + 86400 + 1))


class PlanStoreTests(unittest.TestCase):
    def test_round_trip_and_fetching_resumes(self):
        p = TimeshiftPlan()
        self.assertTrue(p.add({'url': 'https://live.nicovideo.jp/watch/lv7', 'title': 'T 3話上映会', 'start': NOW, 'episode': '3話'}))
        self.assertFalse(p.add({'url': 'https://live.nicovideo.jp/watch/lv7'}))
        p.update('lv7', state='fetching', reserved_by_app=True, path=None)
        restored = TimeshiftPlan(p.snapshot())
        e = restored.get('lv7')
        self.assertEqual(e['state'], 'ready')
        self.assertTrue(e['reserved_by_app'])
        self.assertEqual(e['episode'], '3話')
        self.assertEqual(TimeshiftPlan([{'id': 'javascript:1'}, 'x', None]).snapshot(), [])

    def test_prune_keeps_reservations_still_to_delete(self):
        p = TimeshiftPlan([{'id': 'lv1', 'start': NOW - 8 * 86400, 'state': 'done', 'reserved_by_app': True},
                           {'id': 'lv2', 'start': NOW - 8 * 86400, 'state': 'done', 'reserved_by_app': True, 'deleted': True}])
        p.prune(NOW)
        self.assertEqual([e['id'] for e in p.snapshot()], ['lv1'])


class ClientTests(unittest.TestCase):
    def response(self, status, body=None):
        r = MagicMock(status_code=status)
        r.json.return_value = body or {}
        return r

    def test_methods_paths_and_headers(self):
        session = MagicMock()
        session.request.return_value = self.response(200, {'meta': {'status': 200}})
        client = TimeshiftClient([], session=session)
        client.reserve('lv1'); client.use_ticket('lv1'); client.delete('lv1')
        calls = session.request.call_args_list
        self.assertEqual([c.args[0] for c in calls], ['POST', 'PATCH', 'DELETE'])
        for c in calls:
            self.assertEqual(c.args[1], 'https://live2.nicovideo.jp/api/v2/programs/lv1/timeshift/reservation')
            self.assertFalse(c.kwargs['allow_redirects'])
        self.assertEqual(calls[0].kwargs['headers']['X-Frontend-Id'], '9')
        self.assertNotIn('X-Frontend-Id', calls[1].kwargs['headers'])
        session.headers.update.assert_not_called()  # a shared session keeps its User-Agent

    def test_errors_become_app_messages(self):
        session = MagicMock()
        client = TimeshiftClient([], session=session)
        for status, code, text in [(403, '', '時期'), (404, 'PROGRAM_NOT_FOUND', '見つかりません'),
                                   (400, 'TICKET_NOT_FOUND', '予約がありません'), (401, '', 'ログイン'),
                                   (500, '', 'HTTP 500')]:
            session.request.return_value = self.response(status, {'meta': {'errorCode': code}})
            with self.assertRaises(TimeshiftError) as ctx:
                client.reserve('lv1')
            self.assertIn(text, str(ctx.exception))
        with self.assertRaises(TimeshiftError):
            client.reserve('https://evil.example/lv1')
        self.assertEqual(session.request.call_count, 5)

    def test_reservation_list(self):
        import html as h, json
        props = {'user': {'isLoggedIn': True}, 'reservations': {'reservations': [
            {'nicoliveProgramId': 'lv1', 'timeshiftSetting': {'status': 'OPENED'}, 'timeshiftTicket': {'expireTimeMs': 1797873793000}},
            {'nicoliveProgramId': 'bad'}]}}
        page = f'<div id="embedded-data" data-props="{h.escape(json.dumps(props))}"></div>'
        session = MagicMock()
        session.get.return_value = MagicMock(status_code=200, text=page)
        result = TimeshiftClient([], session=session).reservations()
        self.assertEqual(result, {'lv1': {'status': 'OPENED', 'expire': 1797873793.0}})
        session.get.return_value = MagicMock(status_code=302, text='')
        with self.assertRaises(TimeshiftError):
            TimeshiftClient([], session=session).reservations()


class IntegrationTests(unittest.TestCase):
    def test_anime_comments_rule_reports_candidates(self):
        s = Scheduler()
        s.add({'official_tag': 'アニメ', 'record_scope': 'comments', 'anime_filter': True}, 'record')
        rule = s.records[0]; rule['search_next_at'] = NOW - 1
        catalog = MagicMock()
        catalog.search.return_value = [
            {'url': 'https://live.nicovideo.jp/watch/lv5', 'title': '作品 5話上映会', 'provider': 'official',
             'status': 'RESERVED', 'channel_id': 'ch1', 'start': NOW + 9000, 'author': '作品'},
            {'url': 'https://live.nicovideo.jp/watch/lv6', 'title': '特番', 'provider': 'official',
             'status': 'RESERVED', 'channel_id': 'ch1', 'start': NOW + 9000}]
        s.expand_rules(catalog, NOW)
        found = s.take_timeshift_found()
        self.assertEqual([f['url'] for f in found], ['https://live.nicovideo.jp/watch/lv5'])
        self.assertEqual(found[0]['episode'], '5話')
        self.assertEqual(s.take_timeshift_found(), [])

    def test_timeshift_only_adds_no_live_reservations(self):
        s = Scheduler()
        s.add({'official_tag': 'アニメ', 'record_scope': 'comments', 'anime_filter': True}, 'record')
        s.add({'official_tag': 'アニメ'}, 'record')  # a plain recording rule is not affected
        for r in s.records: r['search_next_at'] = NOW - 1
        catalog = MagicMock()
        catalog.search.return_value = [
            {'url': 'https://live.nicovideo.jp/watch/lv5', 'title': '作品 5話上映会', 'provider': 'official',
             'status': 'RESERVED', 'channel_id': 'ch1', 'start': NOW + 9000}]
        s.anime_live_save = False
        s.expand_rules(catalog, NOW)
        self.assertEqual([f['url'] for f in s.take_timeshift_found()], ['https://live.nicovideo.jp/watch/lv5'])
        programs = [r for r in s.records if r.get('url')]
        self.assertEqual([(r['mode'], r['record_scope']) for r in programs], [('record', 'full')])
        comments_rule = next(r for r in s.records if r.get('record_scope') == 'comments' and r.get('official_tag'))
        self.assertNotIn('https://live.nicovideo.jp/watch/lv5', comments_rule['seen'])

    def test_timeshift_rule_records_full_candidates_only(self):
        s = Scheduler()
        s.add({'keyword': 'ライブ', 'via_timeshift': True}, 'record')
        s.add({'keyword': 'ライブ'}, 'record')  # the same keyword recorded live coexists
        with self.assertRaises(ValueError):
            s.add({'keyword': 'ライブ', 'via_timeshift': True}, 'record')
        with self.assertRaises(ValueError):
            s.add({'official_tag': '音楽', 'via_timeshift': True}, 'play')
        for r in s.records: r['search_next_at'] = NOW - 1
        catalog = MagicMock()
        # Keyword rules filter the official timetable.
        catalog.official_week.return_value = [{'url': 'https://live.nicovideo.jp/watch/lv8', 'title': '特番ライブ', 'provider': 'official',
                                               'status': 'RESERVED', 'start': NOW + 9000}]
        s.expand_rules(catalog, NOW)
        found = s.take_timeshift_found()
        self.assertEqual([(f['url'], f['record_scope'], f['explicit']) for f in found],
                         [('https://live.nicovideo.jp/watch/lv8', 'full', True)])
        self.assertTrue(found[0]['source'].endswith('（タイムシフト）'))
        self.assertEqual([(r['url'], r.get('via_timeshift', False)) for r in s.records if r.get('url')],
                         [('https://live.nicovideo.jp/watch/lv8', False)])  # only the live rule's reservation

    def test_plan_widens_anime_candidate_and_cancel_deletes_ours(self):
        p = TimeshiftPlan()
        p.add({'url': 'https://live.nicovideo.jp/watch/lv1', 'record_scope': 'comments', 'start': NOW + 9000})
        p.add({'url': 'https://live.nicovideo.jp/watch/lv1', 'record_scope': 'full', 'explicit': True})
        e = p.get('lv1')
        self.assertEqual((e['record_scope'], e['explicit']), ('full', True))
        self.assertTrue(p.has_explicit_work())
        p.update('lv1', state='skipped', reserved_by_app=True)
        self.assertEqual(plan(p.snapshot(), {'lv1': {}}, 8, NOW), [('delete', 'lv1')])
        p.update('lv1', reserved_by_app=False)
        self.assertEqual(plan(p.snapshot(), {'lv1': {}}, 8, NOW), [])

    def test_search_now_makes_only_chosen_rules_due(self):
        s = Scheduler()
        tag = s.add({'official_tag': 'アニメ'}, 'record')
        keyword = s.add({'keyword': 'ライブ'}, 'record')
        program = s.add({'url': 'https://live.nicovideo.jp/watch/lv3', 'start': NOW + 9000}, 'record')
        for r in s.records:
            if r.get('keyword') or r.get('official_tag'):r['search_next_at'] = NOW + 86400  # already searched today
        self.assertFalse(s.search_due(NOW))
        self.assertEqual(s.search_now({tag, program}, NOW), 1)  # a program is not a rule
        self.assertTrue(s.search_due(NOW))
        due = [r['id'] for r in s.records if r.get('search_next_at', NOW + 1) <= NOW]
        self.assertEqual(due, [tag])
        self.assertNotIn(keyword, due)

    def test_recording_replaces_pending_comments_only_save(self):
        url = 'https://live.nicovideo.jp/watch/lv7'
        s = Scheduler()
        s.add({'url': url, 'start': NOW + 9000, 'record_scope': 'comments'}, 'record')
        s.add({'url': url, 'start': NOW + 9000}, 'record')
        self.assertEqual([r.get('record_scope') for r in s.records], ['full'])
        with self.assertRaisesRegex(ValueError, '録画予約済み'):
            s.add({'url': url, 'start': NOW + 9000, 'record_scope': 'comments'}, 'record')
        self.assertTrue(s.records_program(url))
        # Playing only does not count as recording.
        s2 = Scheduler()
        s2.add({'url': url, 'start': NOW + 9000}, 'play')
        s2.add({'url': url, 'start': NOW + 9000, 'record_scope': 'comments'}, 'record')
        self.assertFalse(s2.records_program(url))

    def test_tag_recording_rule_takes_over_comments_reservation(self):
        url = 'https://live.nicovideo.jp/watch/lv8'
        s = Scheduler()
        s.add({'url': url, 'start': NOW + 9000, 'record_scope': 'comments'}, 'record')
        s.add({'official_tag': '音楽'}, 'record')
        catalog = MagicMock()
        catalog.search.return_value = [{'url': url, 'title': '番組', 'provider': 'official', 'status': 'RESERVED', 'start': NOW + 9000}]
        s.expand_rules(catalog, NOW + 86400 * 2)
        lives = [r for r in s.records if r.get('url') == url]
        self.assertEqual([(r['mode'], r['record_scope']) for r in lives], [('record', 'full')])

    def test_duplicate_comments_dropped_on_both_sides(self):
        from types import SimpleNamespace
        from nicoview.studio_ui import StudioApp
        s = Scheduler()
        live_url = 'https://live.nicovideo.jp/watch/lv11'
        ts_url = 'https://live.nicovideo.jp/watch/lv12'
        s.add({'url': live_url, 'start': NOW + 9000}, 'record')  # live recording
        s.add({'url': ts_url, 'start': NOW + 9000, 'record_scope': 'comments'}, 'record')
        tp = TimeshiftPlan([])
        tp.add({'url': live_url, 'title': 'a', 'start': NOW + 9000, 'record_scope': 'comments'})
        tp.add({'url': ts_url, 'title': 'b', 'start': NOW + 9000, 'record_scope': 'full', 'explicit': True})
        app = SimpleNamespace(scheduler=s, timeshift_plan=tp, timeshift_last_run=NOW)
        self.assertTrue(StudioApp.drop_duplicate_comments(app))
        self.assertEqual(tp.get('lv11')['state'], 'skipped')  # live recording covers it
        # Not reserved yet: the live comments save stays as the fallback.
        self.assertEqual(len([r for r in s.records if r['url'] == ts_url]), 1)
        tp.update('lv12', state='reserved', reserved_by_app=True)
        self.assertTrue(StudioApp.drop_duplicate_comments(app))
        self.assertEqual([r for r in s.records if r['url'] == ts_url], [])  # timeshift recording covers it
        self.assertFalse(StudioApp.drop_duplicate_comments(app))

    def test_reserved_timeshift_replaces_the_rules_live_recording(self):
        from types import SimpleNamespace
        from nicoview.studio_ui import StudioApp
        s = Scheduler()
        urls = [f'https://live.nicovideo.jp/watch/lv{i}' for i in (31, 32, 33)]
        s.add({'url': urls[0], 'start': NOW + 9000, 'source': '公式タグ：アニメ'}, 'record')
        s.add({'url': urls[1], 'start': NOW + 9000, 'source': '公式タグ：アニメ'}, 'both')
        s.add({'url': urls[2], 'start': NOW + 9000}, 'record')  # reserved by hand
        tp = TimeshiftPlan([])
        for url in urls:
            tp.add({'url': url, 'title': 'a', 'start': NOW + 9000, 'record_scope': 'full', 'explicit': True})
        app = SimpleNamespace(scheduler=s, timeshift_plan=tp, timeshift_last_run=NOW)
        # Not reserved yet: the live recordings stay as the fallback.
        self.assertFalse(StudioApp.drop_duplicate_comments(app))
        self.assertEqual(len(s.records), 3)
        for lv in ('lv31', 'lv32', 'lv33'):
            tp.update(lv, state='reserved', reserved_by_app=True)
        self.assertTrue(StudioApp.drop_duplicate_comments(app))
        self.assertEqual([(r['url'], r['mode']) for r in s.records], [(urls[1], 'play'), (urls[2], 'record')])
        self.assertFalse(StudioApp.drop_duplicate_comments(app))

    def test_explicit_request_revives_cancelled_plan(self):
        tp = TimeshiftPlan([])
        tp.add({'url': 'https://live.nicovideo.jp/watch/lv1', 'title': 'a', 'start': NOW + 9000, 'record_scope': 'full', 'explicit': True})
        tp.update('lv1', state='skipped', message='取り消しました')
        self.assertFalse(tp.add({'url': 'https://live.nicovideo.jp/watch/lv1', 'record_scope': 'comments'}))  # not by a rule
        self.assertEqual(tp.get('lv1')['state'], 'skipped')
        self.assertTrue(tp.add({'url': 'https://live.nicovideo.jp/watch/lv1', 'record_scope': 'full', 'explicit': True}))
        self.assertEqual(tp.get('lv1')['state'], 'candidate')
        # Still holding the app's reservation: reuse it.
        tp.update('lv1', state='failed', reserved_by_app=True, deleted=False, attempts=3)
        tp.add({'url': 'https://live.nicovideo.jp/watch/lv1', 'record_scope': 'full', 'explicit': True})
        self.assertEqual((tp.get('lv1')['state'], tp.get('lv1')['attempts']), ('reserved', 0))

    def test_restore_keeps_the_newest_entries(self):
        records = [{'id': f'lv{i}', 'start': NOW, 'state': 'done'} for i in range(1, 601)]
        tp = TimeshiftPlan(records)
        self.assertIsNone(tp.get('lv1'))
        self.assertIsNotNone(tp.get('lv600'))

    def test_programs_on_air_are_not_timeshift_candidates(self):
        s = Scheduler()
        s.add({'official_tag': '音楽', 'via_timeshift': True}, 'record')
        catalog = MagicMock()
        catalog.search.return_value = [
            {'url': 'https://live.nicovideo.jp/watch/lv21', 'title': 'a', 'provider': 'official', 'status': 'ON_AIR', 'start': NOW - 60},
            {'url': 'https://live.nicovideo.jp/watch/lv22', 'title': 'b', 'provider': 'official', 'status': 'RESERVED', 'start': NOW + 9000}]
        s.expand_rules(catalog, NOW + 86400 * 2)
        self.assertEqual([f['url'][-4:] for f in s.take_timeshift_found()], ['lv22'])
        self.assertEqual([r for r in s.records if r.get('url')], [])  # never recorded live

    def test_settings_defaults_and_bounds(self):
        d = clean_settings({})
        self.assertEqual((d['timeshift_auto'], d['reservation_budget'], d['reserve_lead_minutes']), (False, 8, 120))
        self.assertFalse(d['timeshift_only'])
        d = clean_settings({'timeshift_auto': 'yes', 'reservation_budget': 500, 'reserve_lead_minutes': 5})
        self.assertEqual((d['timeshift_auto'], d['reservation_budget'], d['reserve_lead_minutes']), (False, 100, 40))

    def test_worker_uses_ticket_before_connecting(self):
        from nicoview.worker import Worker
        events = []
        w = Worker(events.append)
        order = []
        with patch('nicoview.timeshift.TimeshiftClient.use_ticket', side_effect=lambda lv: order.append(('ticket', lv))), \
             patch('nicoview.worker.stream_plugin', side_effect=lambda *a, **k: order.append(('connect',)) or (_ for _ in ()).throw(ValueError('ログインの期限テスト'))):
            w.auth.restore = lambda cookies: True
            w.auth.session.http.cookies.set('user_session', 'x', domain='.nicovideo.jp')
            w.current = 'r'; w.settings = clean_settings({})
            w.run({'mode': 'record', 'record_scope': 'comments', 'url': 'https://live.nicovideo.jp/watch/lv9',
                   'player_path': '', 'credentials': {'session': []}, 'use_ticket': True})
        self.assertEqual(order[:2], [('ticket', 'lv9'), ('connect',)])
        w.close()

    def test_controller_refuses_ticket_without_url(self):
        from nicoview.controller import Controller
        c = Controller.__new__(Controller)
        c.busy = False
        with self.assertRaises(ValueError):
            c.start_job('', '', None, mode='play', preview=True, use_ticket=True)


if __name__ == '__main__':
    unittest.main()
