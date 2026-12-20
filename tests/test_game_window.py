import io
import json
import queue
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from nicoview import game_window
from nicoview.game_window import (APP_TYPES, HELPER_TYPES, GameWindowHost, decode, encode,
                                  helper_main, login_url, program_id, watch_url)


class ProtocolTests(unittest.TestCase):
    def test_program_ids_come_only_from_live_watch_urls(self):
        self.assertEqual(program_id('https://live.nicovideo.jp/watch/lv352022986'), 'lv352022986')
        self.assertEqual(program_id(' https://live.nicovideo.jp/watch/lv1?ref=x '), 'lv1')
        for url in ('https://live.nicovideo.jp/watch/co123', 'http://live.nicovideo.jp/watch/lv1',
                    'https://evil.example/watch/lv1', '', None):
            self.assertEqual(program_id(url), '')
        self.assertEqual(watch_url('lv5'), 'https://live.nicovideo.jp/watch/lv5')
        self.assertTrue(login_url('lv5').startswith('https://account.nicovideo.jp/login?'))
        self.assertTrue(login_url('lv5').endswith('/watch/lv5'))

    def test_messages_round_trip_and_unknown_ones_are_dropped(self):
        line = encode({'type': 'game', 'running': True})
        self.assertTrue(line.endswith('\n'))
        self.assertEqual(decode(line, HELPER_TYPES), {'type': 'game', 'running': True})
        for bad in ('{"type":"eval","code":"x"}', 'not json', '[]', 'x' * (game_window.MAX_LINE + 1)):
            self.assertIsNone(decode(bad, HELPER_TYPES))
        self.assertIsNone(decode(encode({'type': 'game'}), APP_TYPES))

    def test_page_script_shows_only_the_game_layer_and_pauses_the_video(self):
        js = game_window.ISOLATE_JS
        self.assertIn('akashic-game-view-layer', js)
        self.assertIn('resource.akashic.coe.nicovideo.jp', js)
        self.assertIn('v.pause()', js)
        self.assertIn('visibility: hidden', js)
        self.assertNotIn('%(', js)

    def test_helper_refuses_pages_other_than_watch_and_login(self):
        for url in ('https://example.com/', 'https://live.nicovideo.jp/my'):
            out = io.StringIO()
            code = helper_main(io.StringIO(encode({'type': 'open', 'url': url})), out)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out.getvalue())['type'], 'error')


class KeptStringIO(io.StringIO):
    """stdin whose text stays readable after the host closes it."""
    was_closed = False

    def close(self):
        self.was_closed = True


class SessionCookieTests(unittest.TestCase):
    def test_only_niconico_login_cookies_are_handed_over(self):
        cookies = [{'name': 'user_session', 'value': 'v1', 'domain': '.nicovideo.jp', 'path': '/x'},
                   {'name': 'user_session_secure', 'value': 'v2', 'domain': '.nicovideo.jp'},
                   {'name': 'nicosid', 'value': 'n', 'domain': '.nicovideo.jp'},
                   {'name': 'user_session', 'value': 'evil', 'domain': '.example.com'},
                   {'name': 'user_session', 'value': '', 'domain': '.nicovideo.jp'}, 'junk']
        self.assertEqual(game_window.session_cookies(cookies), [
            {'name': 'user_session', 'value': 'v1', 'domain': '.nicovideo.jp', 'path': '/'},
            {'name': 'user_session_secure', 'value': 'v2', 'domain': '.nicovideo.jp', 'path': '/'}])
        self.assertEqual(game_window.session_cookies(None), [])

    def test_host_sends_cookies_only_on_windows(self):
        proc = FakeProc()
        cookies = [{'name': 'user_session', 'value': 'v', 'domain': '.nicovideo.jp'}]
        for windows, expected in ((True, 1), (False, 0)):
            proc = FakeProc()
            with patch.object(game_window, 'HANDOVER_COOKIES', windows):
                GameWindowHost(lambda m: None, popen=lambda *a, **k: proc).open(
                    watch_url('lv1'), 'T', '/p', cookies=cookies)
            sent = json.loads(proc.stdin.getvalue().splitlines()[0])
            self.assertEqual(len(sent['cookies']), expected)


class FakeProc:
    def __init__(self):
        self.stdin = KeptStringIO()
        self.lines = queue.Queue()
        self.stdout = iter(self.lines.get, None)
        self.code = None
        self.killed = False

    def poll(self):
        return self.code

    def wait(self, timeout=None):
        self.code = 0
        self.lines.put(None)
        return 0

    def kill(self):
        self.killed = True


class HostTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.proc = FakeProc()
        self.calls = []

        def popen(cmd, **kwargs):
            self.calls.append((cmd, kwargs))
            return self.proc
        self.host = GameWindowHost(self.events.append, popen=popen)

    def wait_for(self, condition):
        deadline = time.time() + 3
        while not condition() and time.time() < deadline:
            time.sleep(0.01)
        self.assertTrue(condition())

    def test_open_starts_the_helper_and_sends_the_page(self):
        self.host.open(watch_url('lv1'), 'T', '/profile', topmost=False)
        cmd, kwargs = self.calls[0]
        self.assertIn('--game-window', cmd)
        first = json.loads(self.proc.stdin.getvalue().splitlines()[0])
        self.assertEqual(first, {'type': 'open', 'url': 'https://live.nicovideo.jp/watch/lv1',
                                 'title': 'T', 'topmost': False, 'storage': '/profile', 'cookies': [],
                                 'overlay': False, 'follow_pid': 0})
        with self.assertRaises(ValueError):
            GameWindowHost(lambda m: None, popen=lambda *a, **k: FakeProc()).open('https://example.com', 'T', '/p')

    def test_a_player_process_asks_for_the_overlay_on_windows_only(self):
        self.host.open(watch_url('lv1'), 'T', '/profile', follow_pid=4321)
        first = json.loads(self.proc.stdin.getvalue().splitlines()[0])
        windows = game_window.os.name == 'nt'
        self.assertEqual((first['overlay'], first['follow_pid']), (windows, 4321 if windows else 0))

    def test_helper_events_are_passed_on_and_closed_is_sent_once(self):
        self.host.open(watch_url('lv1'), 'T', '/p')
        self.proc.lines.put(encode({'type': 'game', 'running': True}))
        self.proc.lines.put('{"type":"bogus"}\n')
        self.proc.lines.put(encode({'type': 'closed'}))
        self.proc.lines.put(None)
        self.wait_for(lambda: self.events and self.events[-1]['type'] == 'closed')
        time.sleep(0.05)
        self.assertEqual([e['type'] for e in self.events], ['game', 'closed'])

    def test_close_asks_the_helper_to_close(self):
        self.host.open(watch_url('lv1'), 'T', '/p')
        self.host.close()
        self.assertIn('"type":"close"', self.proc.stdin.getvalue())
        self.assertTrue(self.proc.stdin.was_closed)
        self.wait_for(lambda: self.events and self.events[-1]['type'] == 'closed')


class StudioGameTests(unittest.TestCase):
    def setUp(self):
        from nicoview.preferences import PreferenceStore
        from nicoview.studio_ui import StudioApp
        from test_studio_shell import FakeController
        self.temp = tempfile.TemporaryDirectory()
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk unavailable: {exc}')
        self.root.withdraw()
        self.app = StudioApp(self.root, PreferenceStore(self.temp.name), FakeController, background=False)
        self.opened = []

        class Host:
            def __init__(host, on_event):
                host.on_event, host.running, host.closed = on_event, False, False

            def open(host, url, title, storage, topmost=True, cookies=None, follow_pid=0):
                host.running = True
                host.cookies = cookies
                host.follow_pid = follow_pid
                self.opened.append((url, title, topmost, host))
                return host

            def close(host):
                host.running, host.closed = False, True

            def set_topmost(host, on):
                host.topmost = on
        self.Host = Host

    def tearDown(self):
        self.app.shutdown()
        self.temp.cleanup()

    def add_job(self, ident='j1', url='https://live.nicovideo.jp/watch/lv9', **extra):
        from test_studio_shell import FakeController
        job = {'url': url, 'title': 'Prog', 'local_path': '', 'preview': False, 'seekable': False,
               'controller': FakeController(), 'settings': {'volume': 50, 'muted': False},
               'duration': 0, 'position': 0, 'mode': 'play', 'state': '', 'schedule_id': ''}
        job.update(extra)
        self.app.jobs[ident] = job
        self.app.tree.insert('', 'end', iid=ident, values=('ニコ生', '再生', 'Prog', ''))
        self.app.tree.selection_set(ident)
        self.root.update()
        return job

    def test_opens_the_watch_page_in_the_game_window(self):
        self.add_job()
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.open_game()
            self.app.open_game()  # already open: no second window
        self.assertEqual(len(self.opened), 1)
        url, title, topmost, host = self.opened[0]
        self.assertEqual(url, 'https://live.nicovideo.jp/watch/lv9')
        self.assertIn('Prog', title)
        self.assertTrue(topmost)
        host.on_event({'type': 'game', 'running': True})
        self.app.game_event('j1', host, self.app.events.get_nowait()[1][2])
        self.assertIn('始まりました', self.app.status.get())
        self.app.game_event('j1', host, {'type': 'closed'})
        self.assertNotIn('j1', self.app.game_windows)

    def test_a_started_game_opens_the_window_only_when_set_to(self):
        job = self.add_job()
        self.app.settings['game_display'] = 'off'
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            self.assertEqual(self.opened, [])
            self.assertIn('ゲーム', self.app.status.get())
            self.assertTrue(job['game_running'])
            self.app.settings['game_display'] = 'window'
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'end'})
            self.assertFalse(job['game_running'])
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})  # already open
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(self.opened[0][0], 'https://live.nicovideo.jp/watch/lv9')
        self.assertEqual(self.opened[0][3].follow_pid, 0)

    def end_game(self, grace_ms=0):
        self.app.GAME_END_GRACE_MS = grace_ms
        self.app.handle_event('j1', {'type': 'game_state', 'state': 'end'})
        self.root.after(20)
        self.root.update()

    def test_a_window_opened_for_a_game_closes_when_the_game_ends(self):
        job = self.add_job()
        self.app.settings['game_display'] = 'window'
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            host = self.opened[-1][3]
            self.assertTrue(host.auto)
            self.end_game()
        self.assertTrue(host.closed)
        self.assertNotIn('j1', self.app.game_windows)
        self.assertFalse(job['game_running'])
        self.assertIn('終わった', self.app.status.get())

    def test_a_game_back_within_the_grace_keeps_its_screen(self):
        self.add_job()
        self.app.settings['game_display'] = 'window'
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            host = self.opened[-1][3]
            self.app.GAME_END_GRACE_MS = 0
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'end'})
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})  # next round
            self.root.after(20)
            self.root.update()
        self.assertFalse(host.closed)
        self.assertIs(self.app.game_windows['j1'], host)
        self.assertEqual(len(self.opened), 1)

    def test_a_game_screen_opened_by_hand_stays_after_the_game(self):
        self.add_job()
        self.app.settings['game_display'] = 'window'
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.open_game()
            host = self.opened[-1][3]
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            self.end_game()
        self.assertFalse(host.auto)
        self.assertFalse(host.closed)
        self.assertEqual(len(self.opened), 1)

    def test_a_started_game_does_not_open_a_browser_when_the_screen_cannot_run(self):
        self.add_job()
        self.app.settings['game_display'] = 'window'
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: 'missing'), \
                patch('nicoview.studio_ui.webbrowser.open') as browser:
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
        browser.assert_not_called()
        self.assertEqual(self.opened, [])
        self.assertNotIn('j1', self.app.game_windows)

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_a_started_game_is_laid_over_the_player_by_default(self):
        job = self.add_job(player_pid=4321)
        self.assertEqual(self.app.settings['game_display'], 'overlay')
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            host = self.opened[-1][3]
            self.assertEqual(host.follow_pid, 4321)
            self.assertTrue(host.overlay and host.auto)
            self.assertIn('重ね', self.app.status.get())
            self.end_game()
        self.assertTrue(host.closed)
        self.assertNotIn('j1', self.app.game_windows)
        self.assertFalse(job.get('game_reopen'))

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_a_game_that_starts_before_the_player_waits_for_it(self):
        job = self.add_job()
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            self.assertEqual(self.opened, [])  # no own window in place of the overlay
            self.assertTrue(job['game_reopen'])
            self.app.handle_event('j1', {'type': 'job_ready', 'mode': 'play', 'player_pid': 4321})
            self.root.update()
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(self.opened[0][3].follow_pid, 4321)
        self.assertTrue(self.opened[0][3].auto)

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_a_recording_without_a_player_gets_the_game_in_a_window(self):
        self.add_job(mode='record', ready=True, player_pid=0)
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(self.opened[0][3].follow_pid, 0)
        self.assertTrue(self.opened[0][3].auto)

    def test_a_reconnect_keeps_the_game_state_of_the_program(self):
        import sys
        self.app.settings.update(player_path=sys.executable, svp_enabled=False)
        program = {'url': 'https://live.nicovideo.jp/watch/lv9', 'title': 'Prog'}
        self.assertTrue(self.app.launch(program, 'play'), self.app.status.get())
        ident = next(iter(self.app.jobs))
        self.app.jobs[ident].update(game_running=True, game_auto=True, game_reopen=True)
        self.app.jobs[ident]['controller'].busy = False
        self.assertTrue(self.app.launch(program, 'play', replace_ident=ident))
        job = self.app.jobs[ident]
        self.assertTrue(job['game_running'] and job['game_auto'] and job['game_reopen'])
        self.assertTrue(job['game_state_stale'])  # the end may have been missed

    def reopen_after_reconnect(self, **settings):
        job = self.add_job(game_running=True, game_state_stale=True, game_auto=True, game_reopen=True)
        self.app.settings.update(game_display='window', **settings)
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'job_ready', 'mode': 'play', 'player_pid': 0})
            self.root.update()
        return job, self.opened[-1][3]

    def test_a_game_its_page_never_shows_after_a_reconnect_is_closed(self):
        self.app.GAME_STALE_CHECK_MS = 0
        job, host = self.reopen_after_reconnect()
        self.root.after(20)
        self.root.update()
        self.assertTrue(host.closed)
        self.assertFalse(job['game_running'])
        self.assertNotIn('game_state_stale', job)

    def test_a_game_its_page_loses_after_a_reconnect_is_closed(self):
        self.app.GAME_STALE_CHECK_MS = 60000
        self.app.GAME_END_GRACE_MS = 0
        job, host = self.reopen_after_reconnect()
        self.app.game_event('j1', host, {'type': 'game', 'running': False})  # still loading
        self.root.after(20)
        self.root.update()
        self.assertFalse(host.closed)
        self.app.game_event('j1', host, {'type': 'game', 'running': True})
        self.app.close_ended_game('j1', host)  # the page shows the game: kept
        self.assertFalse(host.closed)
        self.app.game_event('j1', host, {'type': 'game', 'running': False})
        self.root.after(20)
        self.root.update()
        self.assertTrue(host.closed)
        self.assertFalse(job['game_running'])

    def test_a_fresh_game_state_outranks_the_page(self):
        self.app.GAME_STALE_CHECK_MS = 60000
        job, host = self.reopen_after_reconnect()
        self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
        self.assertNotIn('game_state_stale', job)
        self.app.close_ended_game('j1', host)  # page never showed it, server says running
        self.assertFalse(host.closed)

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_an_overlay_opened_by_hand_does_not_come_back_as_a_window(self):
        job = self.add_job(player_pid=4321)
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.open_game()
            host = self.opened[-1][3]
            host.running = False
            self.app.game_event('j1', host, {'type': 'closed'})  # mpv went away
            self.app.settings['game_display'] = 'window'
            self.app.handle_event('j1', {'type': 'job_ready', 'mode': 'play', 'player_pid': 5555})
            self.root.update()
        self.assertEqual(len(self.opened), 1)
        self.assertNotIn('j1', self.app.game_windows)

    def launch_program(self):
        import sys
        self.app.settings.update(player_path=sys.executable, svp_enabled=False)
        program = {'url': 'https://live.nicovideo.jp/watch/lv9', 'title': 'Prog'}
        self.assertTrue(self.app.launch(program, 'play'), self.app.status.get())
        return program, next(iter(self.app.jobs))

    def test_a_window_open_across_a_reconnect_closes_when_its_page_lost_the_game(self):
        program, ident = self.launch_program()
        self.app.settings['game_display'] = 'window'
        self.app.GAME_END_GRACE_MS = 0
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event(ident, {'type': 'game_state', 'state': 'start'})
        host = self.opened[-1][3]
        self.app.game_event(ident, host, {'type': 'game', 'running': True})
        self.app.game_event(ident, host, {'type': 'game', 'running': False})  # ended while down
        self.app.jobs[ident]['controller'].busy = False
        self.assertTrue(self.app.launch(program, 'play', replace_ident=ident))
        self.root.after(20)
        self.root.update()
        self.assertTrue(host.closed)
        self.assertNotIn(ident, self.app.game_windows)

    def test_a_window_open_across_a_reconnect_gets_the_stale_check(self):
        program, ident = self.launch_program()
        self.app.settings['game_display'] = 'window'
        self.app.GAME_STALE_CHECK_MS = 0
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event(ident, {'type': 'game_state', 'state': 'start'})
        host = self.opened[-1][3]
        self.app.jobs[ident]['controller'].busy = False
        self.assertTrue(self.app.launch(program, 'play', replace_ident=ident))
        self.root.after(20)
        self.root.update()
        self.assertTrue(host.closed)  # its page never showed the game

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_an_overlay_comes_back_after_f5(self):
        job = self.add_job(player_pid=4321)
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            host = self.opened[-1][3]
            job.update(manual_stop=True, restart_pending=True)  # what stop_job(restarting=True) leaves
            host.running = False
            self.app.game_event('j1', host, {'type': 'closed'})
        self.assertTrue(job['game_reopen'])

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_an_overlay_stays_gone_after_the_program_is_stopped(self):
        job = self.add_job(player_pid=4321)
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            host = self.opened[-1][3]
            job.update(manual_stop=True, restart_pending=False)
            host.running = False
            self.app.game_event('j1', host, {'type': 'closed'})
        self.assertFalse(job.get('game_reopen'))

    def test_a_pending_game_is_dropped_when_set_to_off(self):
        job = self.add_job(game_running=True, game_auto=True, game_reopen=True)
        self.app.settings['game_display'] = 'off'
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'job_ready', 'mode': 'play', 'player_pid': 4321})
            self.root.update()
        self.assertEqual(self.opened, [])
        self.assertFalse(job.get('game_reopen'))

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_a_game_that_ends_before_the_player_is_ready_is_not_shown(self):
        job = self.add_job()
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'game_state', 'state': 'start'})
            self.end_game()
            self.app.handle_event('j1', {'type': 'job_ready', 'mode': 'play', 'player_pid': 4321})
            self.root.update()
        self.assertEqual(self.opened, [])
        self.assertFalse(job.get('game_reopen'))

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_the_overlay_setting_lays_the_game_over_the_player(self):
        job = self.add_job()
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.handle_event('j1', {'type': 'job_ready', 'mode': 'play', 'player_pid': 4321})
            self.assertEqual(job['player_pid'], 4321)
            self.app.settings['game_display'] = 'window'
            self.app.open_game()
            self.assertEqual(self.opened[-1][3].follow_pid, 0)  # own window
            self.app.close_game('j1')
            self.app.settings['game_display'] = 'overlay'
            self.app.open_game()
            self.assertEqual(self.opened[-1][3].follow_pid, 4321)
            self.assertIn('重ね', self.app.status.get())
            self.app.open_game_login()  # the login page always gets its own window
            self.assertEqual(self.opened[-1][3].follow_pid, 0)

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_the_game_button_closes_an_overlay_it_cannot_otherwise_close(self):
        self.add_job(player_pid=4321)
        self.app.settings['game_display'] = 'overlay'
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.open_game()
            host = self.opened[-1][3]
            self.app.open_game()
        self.assertTrue(host.closed)
        self.assertNotIn('j1', self.app.game_windows)
        self.assertEqual(len(self.opened), 1)
        self.assertIn('閉じました', self.app.status.get())

    @unittest.skipUnless(game_window.os.name == 'nt', 'overlay is Windows only')
    def test_an_overlay_lost_with_its_player_comes_back_on_the_new_player(self):
        job = self.add_job(player_pid=4321)
        self.app.settings['game_display'] = 'overlay'
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.open_game()
            host = self.opened[-1][3]
            host.running = False
            self.app.game_event('j1', host, {'type': 'closed'})  # mpv went away
            self.assertTrue(job['game_reopen'])
            self.app.handle_event('j1', {'type': 'job_ready', 'mode': 'play', 'player_pid': 5555})
            self.root.update()
        self.assertEqual(len(self.opened), 2)
        self.assertEqual(self.opened[-1][3].follow_pid, 5555)

    def test_a_topmost_change_reaches_open_game_windows(self):
        self.add_job(settings={'volume': 50, 'muted': False, 'svp_enabled': False})
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.open_game()
        host = self.opened[-1][3]
        values = dict(self.app.settings, game_topmost=False)
        self.app.apply_settings(values)
        self.assertIs(host.topmost, False)

    def test_login_reopens_on_the_login_page(self):
        self.add_job()
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.open_game()
            self.app.open_game_login()
        self.assertTrue(self.opened[0][3].closed)
        self.assertTrue(self.opened[1][0].startswith('https://account.nicovideo.jp/login?'))

    def test_falls_back_to_the_browser_without_the_component(self):
        self.add_job()
        with patch('nicoview.studio_ui.game_supported', lambda: 'ゲーム画面の部品（pywebview）が入っていません。'), \
                patch('nicoview.studio_ui.webbrowser.open') as browser:
            self.app.open_game()
        browser.assert_called_once_with('https://live.nicovideo.jp/watch/lv9')
        self.assertIn('ブラウザ', self.app.status.get())

    def test_timeshift_and_non_live_jobs_are_refused(self):
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.add_job('ts', seekable=True)
            self.app.open_game()
            self.assertIn('タイムシフト', self.app.status.get())
            self.add_job('local', url='', local_path='C:/rec.ts')
            self.app.open_game()
            self.assertIn('生放送', self.app.status.get())
        self.assertEqual(self.opened, [])

    def test_removing_the_job_closes_its_game_window(self):
        self.add_job()
        with patch('nicoview.studio_ui.GameWindowHost', self.Host), \
                patch('nicoview.studio_ui.game_supported', lambda: ''):
            self.app.open_game()
        host = self.opened[0][3]
        self.app.close_game('j1')
        self.assertTrue(host.closed)
        self.assertNotIn('j1', self.app.game_windows)


class FakeUser32:
    """Just enough of user32 for VideoFollower.step."""

    def __init__(self):
        self.visible = {1: True, 2: True}   # 1: player, 2: our window
        self.iconic = False
        self.client = (0, 0, 800, 450)
        self.origin = (100, 50)
        self.calls = []

    def __getattr__(self, name):
        return _Fn(self, name)


class _Fn:
    def __init__(self, user, name):
        self.user, self.name = user, name
        self.argtypes = self.restype = None

    def __call__(self, *args):
        u = self.user
        u.calls.append((self.name,) + args)
        if self.name == 'FindWindowW':
            return 2
        if self.name == 'IsWindow':
            return True
        if self.name == 'IsWindowVisible':
            return u.visible.get(args[0], False)
        if self.name == 'IsIconic':
            return u.iconic
        if self.name == 'GetClientRect':
            r = args[1]._obj
            r.left, r.top, r.right, r.bottom = u.client
            return True
        if self.name == 'ClientToScreen':
            p = args[1]._obj
            p.x, p.y = u.origin
            return True
        if self.name == 'ShowWindow':
            u.visible[args[0]] = args[1] != 0
        if self.name == 'SetWindowPos':
            u.visible[args[0]] = True
        return 0


@unittest.skipUnless(game_window.os.name == 'nt', 'Win32 only')
class VideoFollowerTests(unittest.TestCase):
    def make(self, running):
        user = FakeUser32()
        follower = game_window.VideoFollower(1234, 'T', lambda: running[0], lambda: None, user32=user)
        follower.alive = lambda: True
        follower.find_target = lambda: 1
        follower.empty_region = lambda: 'EMPTY'
        return user, follower

    def calls(self, user, name):
        return [c for c in user.calls if c[0] == name]

    def test_it_lies_over_the_player_and_lets_clicks_through_until_a_game_runs(self):
        running = [False]
        user, follower = self.make(running)
        self.assertTrue(follower.step())
        self.assertEqual(self.calls(user, 'SetWindowPos')[-1][3:7], (100, 50, 800, 450))
        self.assertIn(('SetWindowLongPtrW', 2, -8, 1), user.calls)  # owned by the player
        self.assertEqual(self.calls(user, 'SetWindowRgn')[-1][2], 'EMPTY')
        running[0] = True
        user.calls.clear()
        follower.step()
        self.assertEqual(self.calls(user, 'SetWindowRgn')[-1][2], None)  # whole window
        user.calls.clear()
        follower.step()
        self.assertEqual(self.calls(user, 'SetWindowPos') + self.calls(user, 'SetWindowRgn'), [])  # nothing moved

    def test_it_follows_moves_and_hides_with_a_minimized_player(self):
        running = [True]
        user, follower = self.make(running)
        follower.step()
        user.origin = (300, 200)
        follower.step()
        self.assertEqual(self.calls(user, 'SetWindowPos')[-1][3:5], (300, 200))
        user.iconic = True
        follower.step()
        self.assertFalse(user.visible[2])
        user.iconic = False
        follower.step()
        self.assertTrue(user.visible[2])

    def test_it_reports_a_closed_player(self):
        user, follower = self.make([True])
        follower.alive = lambda: False
        self.assertFalse(follower.step())


class GameDisplaySettingTests(unittest.TestCase):
    def test_game_display_is_one_of_three_and_overlay_by_default(self):
        from nicoview.settings import clean_settings
        self.assertEqual(clean_settings({})['game_display'], 'overlay')
        for value in ('overlay', 'window', 'off'):
            self.assertEqual(clean_settings({'game_display': value})['game_display'], value)
        for bad in ('', 'float', None, 1, []):
            self.assertEqual(clean_settings({'game_display': bad})['game_display'], 'overlay')

    def test_the_old_game_switches_carry_over(self):
        from nicoview.settings import clean_settings
        self.assertEqual(clean_settings({'game_overlay': True, 'game_auto_open': True})['game_display'], 'overlay')
        self.assertEqual(clean_settings({'game_overlay': False, 'game_auto_open': True})['game_display'], 'window')
        self.assertEqual(clean_settings({'game_display': 'off', 'game_overlay': True})['game_display'], 'off')
        cleaned = clean_settings({'game_overlay': True, 'game_auto_open': True})
        self.assertNotIn('game_overlay', cleaned)
        self.assertNotIn('game_auto_open', cleaned)
