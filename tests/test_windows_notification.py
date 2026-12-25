import sys
import unittest
from unittest.mock import patch

from nicoview.desktop import WindowsNotification, balloon_text, toast_xml
from nicoview.settings import clean_settings


class WindowsNotificationTests(unittest.TestCase):
    def test_setting_defaults_on_and_is_sanitized(self):
        self.assertTrue(clean_settings({})['windows_notifications'])
        self.assertFalse(clean_settings({'windows_notifications': False})['windows_notifications'])
        self.assertTrue(clean_settings({'windows_notifications': 'yes'})['windows_notifications'])

    def test_disabled_and_non_windows_never_notify(self):
        notice = WindowsNotification()
        with patch.object(sys, 'platform', 'win32'):
            self.assertFalse(notice.notify('title', 'body', {'windows_notifications': False}))
        with patch.object(sys, 'platform', 'linux'):
            self.assertFalse(notice.notify('title', 'body', {}))
        self.assertFalse(notice.notify('', '', {}))

    def test_identical_notifications_are_grouped(self):
        notice = WindowsNotification()
        settings = clean_settings({})
        with patch.object(sys, 'platform', 'win32'), \
                patch('nicoview.desktop.threading.Thread.start'):
            self.assertTrue(notice.notify('録画が完了しました', '番組名', settings))
            self.assertFalse(notice.notify('録画が完了しました', '番組名', settings))
            self.assertTrue(notice.notify('エラーが発生しました', '番組名', settings))

    def test_balloon_text_fits_notifyicon_fields(self):
        title, body = balloon_text('あ' * 100, 'い' * 400)
        self.assertEqual(len(title), 63)
        self.assertEqual(len(body), 255)
        self.assertEqual(balloon_text(None, None), ('', ''))


class BalloonTextUtf16Tests(unittest.TestCase):
    def test_astral_characters_fit_utf16_fields(self):
        title, body = balloon_text('𐮷' * 100, '𐮷' * 400)
        self.assertLessEqual(len(title.encode('utf-16-le')) // 2, 63)
        self.assertLessEqual(len(body.encode('utf-16-le')) // 2, 255)

    def test_invalid_group_seconds_still_notifies(self):
        notice = WindowsNotification()
        with patch.object(sys, 'platform', 'win32'), \
                patch('nicoview.desktop.threading.Thread.start'):
            self.assertTrue(notice.notify('t', 'b', {'notification_group_seconds': 'abc'}))


class StudioNotificationEventTests(unittest.TestCase):
    """handle_event must not toast recording results for playback/preview."""

    def make_app(self, mode='play', preview=False, manual_stop=False, error=False):
        from nicoview.studio_ui import StudioApp
        app = StudioApp.__new__(StudioApp)
        app.settings = {}
        app.sent = []
        app.windows_notification = type('N', (), {
            'notify': lambda self, title, body, settings=None, image_url=None:
                app.sent.append((title, body, image_url)) or True})()
        app.tree = type('T', (), {'exists': lambda self, ident: False})()
        app.execution = lambda *a, **k: None
        app.remember = lambda job: None
        app.refresh_selection = lambda: None
        app.jobs = {'job1': {'title': '番組', 'mode': mode, 'preview': preview,
                             'manual_stop': manual_stop, 'error': error, 'state': '',
                             'recording_path': '', 'completed': False, 'ready': False,
                             'ever_ready': False, 'schedule_id': None, 'retries': 0,
                             'disconnect_notified': False,
                             'program': {'thumbnail': 'https://secure-dcdn.cdn.nimg.jp/thumb.jpg'}}}
        return app

    def test_playback_completion_is_not_a_recording_toast(self):
        app = self.make_app(mode='play')
        app.handle_event('job1', {'type': 'completed', 'ok': True})
        self.assertEqual(app.sent, [])

    def test_preview_and_manual_stop_completion_do_not_toast(self):
        for kwargs in ({'mode': 'record', 'preview': True},
                       {'mode': 'record', 'manual_stop': True}):
            app = self.make_app(**kwargs)
            app.handle_event('job1', {'type': 'completed', 'ok': False})
            self.assertEqual(app.sent, [], kwargs)

    def test_recording_completion_toasts(self):
        app = self.make_app(mode='record')
        app.handle_event('job1', {'type': 'completed', 'ok': True, 'path': 'C:/rec/a.ts'})
        self.assertEqual(len(app.sent), 1)
        self.assertIn('a.ts', app.sent[0][1])

    def test_recording_interruption_after_error_does_not_double_toast(self):
        app = self.make_app(mode='record', error=True)
        app.handle_event('job1', {'type': 'completed', 'ok': False})
        self.assertEqual(app.sent, [])

    def test_transient_reconnect_error_does_not_toast(self):
        app = self.make_app(mode='record')
        app.handle_event('job1', {'type': 'error', 'text': '録画接続が終了しました。再接続を確認しています。'})
        self.assertEqual(app.sent, [])
        self.assertTrue(app.jobs['job1']['error'])

    def test_real_error_toasts_once(self):
        app = self.make_app(mode='record')
        app.handle_event('job1', {'type': 'error', 'text': '接続に失敗しました。'})
        self.assertEqual(len(app.sent), 1)


class ToastXmlTests(unittest.TestCase):
    def test_thumbnail_becomes_logo_and_hero(self):
        from pathlib import Path
        xml = toast_xml('録画を開始しました', '番組 <A>', Path.cwd() / 'thumb.jpg', hero=True)
        self.assertIn('placement="appLogoOverride"', xml)
        self.assertIn('placement="hero"', xml)
        self.assertIn('番組 &lt;A&gt;', xml)

    def test_no_image_no_image_element(self):
        self.assertNotIn('<image', toast_xml('t', 'b'))

    def test_notify_passes_image_url_to_delivery(self):
        notice = WindowsNotification()
        with patch.object(sys, 'platform', 'win32'), \
                patch('nicoview.desktop.threading.Thread') as thread:
            self.assertTrue(notice.notify('t', 'b', {}, image_url='https://secure-dcdn.cdn.nimg.jp/x.jpg'))
        args = thread.call_args.kwargs['args']
        self.assertEqual(args, ('t', 'b', 'https://secure-dcdn.cdn.nimg.jp/x.jpg'))


class ReservationToastTests(StudioNotificationEventTests):
    def _reserved(self, mode):
        app = self.make_app(mode=mode)
        app.jobs['job1']['schedule_id'] = 'res1'
        app.scheduler = type('S', (), {'ack': lambda self, *a, **k: None})()
        app.sound = type('S', (), {'notify': lambda self, *a, **k: None})()
        app.save_state = lambda: None
        app.refresh_reservations = lambda: None
        return app

    def test_playback_start_is_not_toasted(self):
        app = self._reserved('play')
        app.handle_event('job1', {'type': 'job_ready'})
        self.assertEqual(app.sent, [])

    def test_reservation_recording_start_toasts_with_thumbnail(self):
        app = self._reserved('record')
        app.handle_event('job1', {'type': 'job_ready'})
        self.assertEqual(len(app.sent), 1)
        self.assertEqual(app.sent[0][2], 'https://secure-dcdn.cdn.nimg.jp/thumb.jpg')

    def test_reconnect_toasts_with_thumbnail(self):
        # Since the notification image fallback, reconnects carry the
        # program thumbnail too.
        app = self.make_app(mode='record')
        app.jobs['job1']['ever_ready'] = True
        app.handle_event('job1', {'type': 'job_ready'})
        self.assertEqual(len(app.sent), 1)
        self.assertEqual(app.sent[0][2], 'https://secure-dcdn.cdn.nimg.jp/thumb.jpg')

    def test_recording_completion_toasts_with_thumbnail(self):
        app = self.make_app(mode='record')
        app.handle_event('job1', {'type': 'completed', 'ok': True, 'path': 'C:/rec/a.ts'})
        self.assertEqual(app.sent[0][2], 'https://secure-dcdn.cdn.nimg.jp/thumb.jpg')


class SchedulerThumbnailTests(unittest.TestCase):
    def test_thumbnail_stored_and_validated(self):
        from nicoview.scheduler import Scheduler
        scheduler = Scheduler()
        scheduler.add({'url': 'https://live.nicovideo.jp/watch/lv1', 'title': '番組',
                       'thumbnail': 'https://secure-dcdn.cdn.nimg.jp/thumb.jpg'}, 'play')
        self.assertEqual(scheduler.records[0]['thumbnail'],
                         'https://secure-dcdn.cdn.nimg.jp/thumb.jpg')
        scheduler.add({'url': 'https://live.nicovideo.jp/watch/lv2', 'title': '番組2',
                       'thumbnail': 'https://evil.example/thumb.jpg'}, 'play')
        self.assertEqual(scheduler.records[1]['thumbnail'], '')

    def test_notify_live_propagates_thumbnail(self):
        from nicoview.scheduler import Scheduler
        scheduler = Scheduler()
        scheduler.add({'url': 'https://live.nicovideo.jp/watch/lv1', 'title': '番組',
                       'thumbnail': 'https://secure-dcdn.cdn.nimg.jp/thumb.jpg'}, 'play')
        launched = []
        scheduler.notify_live({'id': 'lv1', 'url': 'https://live.nicovideo.jp/watch/lv1',
                               'title': '番組'},
                              lambda ident, program, mode: launched.append((program, mode)))
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0][0]['thumbnail'],
                         'https://secure-dcdn.cdn.nimg.jp/thumb.jpg')
        self.assertEqual(launched[0][1], 'play')

    def test_expand_rules_returns_added_reservations(self):
        import time
        from nicoview.scheduler import Scheduler
        scheduler = Scheduler()
        scheduler.add({'official_tag': '公式', 'title': '公式'}, 'record')
        scheduler.records[0]['search_next_at'] = 0
        program = {'id': 'lv9', 'url': 'https://live.nicovideo.jp/watch/lv9',
                   'title': '公式番組', 'provider': 'official', 'status': 'RESERVED',
                   'thumbnail': 'https://secure-dcdn.cdn.nimg.jp/thumb.jpg'}
        catalog = type('C', (), {'search': lambda self, *a, **k: [program]})()
        added = scheduler.expand_rules(catalog, time.time())
        self.assertEqual(len(added), 1)
        self.assertEqual(added[0]['title'], '公式番組')
        self.assertEqual(added[0]['mode'], 'record')
        self.assertEqual(added[0]['thumbnail'],
                         'https://secure-dcdn.cdn.nimg.jp/thumb.jpg')


class NotificationBugfixTests(StudioNotificationEventTests):
    def test_repeated_error_events_toast_once_until_reconnect(self):
        app = self.make_app(mode='record')
        app.handle_event('job1', {'type': 'error', 'text': '接続に失敗しました。'})
        app.handle_event('job1', {'type': 'error', 'text': '別のエラーです。'})
        self.assertEqual(len(app.sent), 1)
        # After a successful reconnect a new genuine error toasts again.
        app.jobs['job1']['ever_ready'] = True
        app.handle_event('job1', {'type': 'job_ready'})
        app.handle_event('job1', {'type': 'error', 'text': '再び失敗しました。'})
        self.assertEqual(len(app.sent), 3)

    def test_toast_xml_strips_xml_invalid_control_characters(self):
        import xml.etree.ElementTree as ET
        xml = toast_xml('番組\x0b\x00名', '本文\x1fです')
        ET.fromstring(xml)  # must be well-formed for LoadXml
        self.assertNotIn('\x0b', xml)
        self.assertIn('番組名', xml)

    def test_thumbnail_url_with_invalid_port_is_rejected_not_raised(self):
        from nicoview.scheduler import Scheduler
        scheduler = Scheduler()
        scheduler.add({'url': 'https://live.nicovideo.jp/watch/lv1', 'title': '番組',
                       'thumbnail': 'https://cdn.nimg.jp:abc/thumb.jpg'}, 'play')
        self.assertEqual(scheduler.records[0]['thumbnail'], '')
        scheduler.add({'url': 'https://live.nicovideo.jp/watch/lv2', 'title': '番組2',
                       'thumbnail': 'https://cdn.nimg.jp:99999/thumb.jpg'}, 'play')
        self.assertEqual(scheduler.records[1]['thumbnail'], '')

    def test_same_text_different_thumbnail_is_not_grouped(self):
        notice = WindowsNotification()
        settings = clean_settings({})
        with patch.object(sys, 'platform', 'win32'), \
                patch('nicoview.desktop.threading.Thread.start'):
            self.assertTrue(notice.notify('録画を開始しました', '番組', settings,
                                          image_url='https://cdn.nimg.jp/a.jpg'))
            self.assertTrue(notice.notify('録画を開始しました', '番組', settings,
                                          image_url='https://cdn.nimg.jp/b.jpg'))
            self.assertFalse(notice.notify('録画を開始しました', '番組', settings,
                                           image_url='https://cdn.nimg.jp/b.jpg'))


class ToastAppIconTests(unittest.TestCase):
    def test_toast_app_icon_is_the_png(self):
        from nicoview import desktop
        icon = desktop._toast_icon_path()
        self.assertEqual(icon.name, 'studio-toast.png')
        self.assertTrue(icon.read_bytes().startswith(b'\x89PNG'))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows WinRT COM only')
    def test_winrt_toast_reaches_show_with_valid_com_iids(self):
        import ctypes
        from nicoview import desktop
        real_com_method = desktop._com_method
        shown = []

        def fake_com_method(ptr, index, restype, argtypes):
            # IToastNotifier::Show is vtable slot 6 with a single pToast arg.
            if index == 6 and restype is ctypes.c_long and argtypes == [ctypes.c_void_p]:
                def maybe_show(self_ptr, arg_ptr):
                    if shown:
                        return real_com_method(self_ptr, index, restype, argtypes)(self_ptr, arg_ptr)
                    # First matching slot 6 is IXmlDocumentIO::LoadXml; let it run.
                    shown.append(('call', self_ptr))
                    return real_com_method(self_ptr, index, restype, argtypes)(self_ptr, arg_ptr)
                if len(shown) >= 1:
                    return lambda _self, _toast: (shown.append('show'), 0)[1]
                return maybe_show
            return real_com_method(ptr, index, restype, argtypes)

        with patch('nicoview.desktop._ensure_toast_shortcut', return_value=True), \
                patch('nicoview.desktop._com_method', side_effect=fake_com_method):
            ok = desktop._show_winrt_toast('テスト', '本文', desktop._toast_icon_path(),
                                           launch='nicoview://nico/lv123')
        self.assertTrue(ok)
        self.assertIn('show', shown)

    def test_nico_play_program_skips_when_already_playing_in_both_mode(self):
        from nicoview.studio_ui import StudioApp
        app = StudioApp.__new__(StudioApp)
        app.closed = False
        app.closing = False
        app.jobs = {'j1': {
            'url': 'https://live.nicovideo.jp/watch/lv123',
            'mode': 'both',
            'controller': type('C', (), {'busy': True})(),
        }}
        messages = []
        launched = []
        app.status = type('S', (), {'set': messages.append})()
        app.launch = lambda program, mode='play': launched.append((program, mode))
        app.nico_play_program('lv123')
        self.assertEqual(launched, [])
        self.assertTrue(messages)

    def test_live_start_toast_format_for_all_three_platforms(self):
        from nicoview.studio_ui import StudioApp
        from nicoview.live_watch import LiveStartTracker
        import queue
        import time
        sent = []
        app = StudioApp.__new__(StudioApp)
        app.closed = False
        app.closing = False
        app.settings = {'windows_notifications': True, 'kick_notify': True, 'twitcasting_notify': True,
                        'kick_follow_disabled': [], 'kick_follow_auto_start': [],
                        'twitcasting_follow_disabled': [], 'twitcasting_follow_auto_start': []}
        app.notify_windows = lambda title, body='', image_url=None, launch=None: sent.append((title, body, launch))
        app._notify_images = lambda *args: None

        # Niconico user
        app.toast_live_started({'id': 'lv10', 'provider': 'user', 'title': '雑談枠', 'author': '太郎'})
        # Kick
        app.events = queue.Queue()
        app.kick_followed = [{'slug': 'bob', 'author': 'Bob', 'title': 'old', 'is_live': False, 'viewers': 0}]
        app._kick_pushed_live = {}
        app.kick_panel = None
        app.all_tree = None
        app.events.put(('kick_live_toast', {'slug': 'bob', 'author': 'Bob', 'title': 'Game Night'}))
        app.background = False
        app.jobs = {}
        app.last_saved = time.monotonic()
        app.root = type('R', (), {'_instance_event': None, 'after': staticmethod(lambda *a, **k: None)})()
        app.poll()
        # TwitCasting
        app.twitcasting_supporting = []
        app.twitcasting_tracker = LiveStartTracker()
        app.twitcasting_panel = None
        app.twitcasting_handle_live_started({'user': 'carol', 'author': 'キャロル', 'title': '歌枠', 'movie_id': '99'})

        self.assertEqual(sent, [
            ('太郎が配信開始', '雑談枠\nニコ生', 'nicoview://nico/lv10'),
            ('Bobが配信開始', 'Game Night\nKick', 'nicoview://kick/bob'),
            ('キャロルが配信開始', '歌枠\nツイキャス', 'nicoview://twitcasting/carol'),
        ])
