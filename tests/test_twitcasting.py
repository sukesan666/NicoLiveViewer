import json
import random
import struct
import tempfile
import unittest
from pathlib import Path

from nicoview.settings import clean_settings
from nicoview.twitcasting import (OAUTH_CALLBACK_URL, GiftImageCache,
                                  GiftOverlay, OAuthCallbackReceiver,
                                  TwitCastingApiClient, TwitCastingClient,
                                  TwitCastingCredentialStore, TwitCastingError,
                                  TwitCastingLiveWatcher,
                                  TwitCastingTokenStore, catchup_rows,
                                  clean_access_token,
                                  comment_allowed, extract_websocket_url,
                                  flow_lane_y, flow_x, flowitem_image_urls,
                                  clean_api_credentials, mpv_args,
                                  oauth_authorize_url,
                                  filter_discovery_rows, parse_comment_payload,
                                  parse_oauth_params, parse_realtime_payload,
                                  parse_search_payload, parse_supporting_payload,
                                  parse_flowitem, parse_gift_payload,
                                  parse_stream_payload, parse_user,
                                  png_dimensions)


def live_payload(**overrides):
    payload = {
        'movie': {'id': 12345, 'live': True, 'title': 'テスト配信'},
        'tc-hls': {'streams': {
            'high': 'https://twitcasting.tv/hls/high.m3u8',
            'medium': 'https://twitcasting.tv/hls/medium.m3u8',
            'low': 'https://twitcasting.tv/hls/low.m3u8'}}}
    payload.update(overrides)
    return payload


class FakeCookie:
    def __init__(self, name, value):
        self.name = name
        self.value = value


class FakeResponse:
    def __init__(self, payload=None, status_code=200, cookies=(), text=''):
        self._payload = payload
        self.status_code = status_code
        self.cookies = list(cookies)
        self.text = text
        self.closed = False

    def json(self):
        if self._payload is None:
            raise ValueError('no json')
        return self._payload

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self):
        self.cookies = []
        self.calls = []

    def get(self, url, params=None, timeout=None, stream=False):
        self.calls.append(('GET', url, params))
        if 'streamserver.php' in url:
            return FakeResponse(live_payload())
        return FakeResponse(cookies=[FakeCookie('other', 'x'),
                                     FakeCookie('lvhls_ssid_999', 'dummy-other'),
                                     FakeCookie('lvhls_ssid_12345', 'dummy-value')])

    def post(self, url, data=None, timeout=None):
        self.calls.append(('POST', url, data))
        return FakeResponse({'url': 'wss://twitcasting.tv/ws?movie=12345'})


class ParseUserTests(unittest.TestCase):
    def test_bare_name_and_urls(self):
        self.assertEqual(parse_user('some_user-1'), 'some_user-1')
        self.assertEqual(parse_user('@some_user'), 'some_user')
        self.assertEqual(parse_user('https://twitcasting.tv/some_user'), 'some_user')
        self.assertEqual(parse_user('https://twitcasting.tv/some_user/movie/123'), 'some_user')
        self.assertEqual(parse_user('twitcasting.tv/some_user'), 'some_user')
        # About a third of broadcasters have prefixed ids (c:..., g:...).
        self.assertEqual(parse_user('c:some_user'), 'c:some_user')
        self.assertEqual(parse_user('https://twitcasting.tv/c:some_user'), 'c:some_user')
        self.assertEqual(parse_user('https://twitcasting.tv/g:1234567890/movie/5'), 'g:1234567890')
        self.assertEqual(parse_user('https://twitcasting.tv/c%3Asome_user'), 'c:some_user')
        self.assertEqual(parse_user('c:'), '')
        self.assertEqual(parse_user('http://evil:x'), '')

    def test_rejects_other_hosts_and_junk(self):
        self.assertEqual(parse_user('https://example.com/some_user'), '')
        self.assertEqual(parse_user('https://twitcasting.tv/'), '')
        self.assertEqual(parse_user(''), '')
        self.assertEqual(parse_user('a b'), '')
        self.assertEqual(parse_user('../etc'), '')


class StreamPayloadTests(unittest.TestCase):
    def test_highest_quality_wins(self):
        stream = parse_stream_payload('some_user', live_payload())
        self.assertEqual(stream['quality'], 'high')
        self.assertEqual(stream['movie_id'], '12345')
        self.assertEqual(stream['title'], 'テスト配信')
        self.assertEqual(stream['author'], 'some_user')

    def test_falls_back_to_medium_and_dict_urls(self):
        payload = live_payload()
        payload['tc-hls']['streams'] = {
            'high': 'https://example.com/evil.m3u8',
            'medium': {'url': 'https://cdn.twitcasting.tv/medium.m3u8'}}
        stream = parse_stream_payload('some_user', payload)
        self.assertEqual(stream['quality'], 'medium')
        self.assertTrue(stream['hls_url'].endswith('medium.m3u8'))

    def test_offline_and_missing_hls_raise(self):
        payload = live_payload()
        payload['movie']['live'] = False
        with self.assertRaises(TwitCastingError):
            parse_stream_payload('some_user', payload)
        payload = live_payload()
        payload['tc-hls']['streams'] = {}
        with self.assertRaises(TwitCastingError):
            parse_stream_payload('some_user', payload)
        with self.assertRaises(TwitCastingError):
            parse_stream_payload('some_user', 'nope')


class ClientTests(unittest.TestCase):
    def test_fetch_stream_attaches_matching_playlist_cookie(self):
        session = FakeSession()
        stream = TwitCastingClient(session).fetch_stream('some_user')
        self.assertEqual(stream['cookie'], ('lvhls_ssid_12345', 'dummy-value'))
        self.assertEqual(session.calls[0][2],
                         {'target': 'some_user', 'mode': 'client', 'player': 'pc_web'})

    def test_comment_websocket_url_adds_gift_flag(self):
        session = FakeSession()
        url = TwitCastingClient(session).comment_websocket_url('12345')
        self.assertEqual(url, 'wss://twitcasting.tv/ws?movie=12345&gift=1')
        self.assertEqual(session.calls[0][2], {'movie_id': '12345'})

    def test_is_live_unknown_on_error(self):
        class BrokenSession(FakeSession):
            def get(self, url, params=None, timeout=None, stream=False):
                return FakeResponse(status_code=500)
        self.assertIsNone(TwitCastingClient(BrokenSession()).is_live('some_user', '12345'))


class CommentTests(unittest.TestCase):
    def test_parses_comment_and_ignores_gifts(self):
        payload = json.dumps({'type': 'comment', 'id': 'c1', 'message': 'こんにちは\n世界',
                              'author': {'id': 'u1', 'screenName': 'viewer'}})
        comments = parse_comment_payload(payload)
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0]['text'], 'こんにちは 世界')
        gift = json.dumps({'type': 'gift', 'item': {'name': 'お茶'}})
        self.assertEqual(parse_comment_payload(gift), [])
        self.assertEqual(parse_comment_payload('not json'), [])
        self.assertEqual(parse_comment_payload({'type': 'poll_status_update'}), [])

    def test_parses_batched_list(self):
        payload = [{'type': 'comment', 'id': '1', 'message': 'a'},
                   {'type': 'gift'},
                   {'type': 'comment', 'id': '2', 'message': 'b'}]
        self.assertEqual([c['text'] for c in parse_comment_payload(payload)], ['a', 'b'])

    def test_ng_words_and_users(self):
        comment = {'text': 'hello ngword', 'author_id': 'u1', 'author_name': 'Viewer'}
        self.assertFalse(comment_allowed(comment, {'ng_words': ['ngword'], 'ng_users': []}))
        self.assertFalse(comment_allowed(comment, {'ng_words': [], 'ng_users': ['viewer']}))
        self.assertFalse(comment_allowed(comment, {'ng_words': [], 'ng_users': ['u1']}))
        self.assertTrue(comment_allowed(comment, {'ng_words': [], 'ng_users': []}))


class WebSocketUrlTests(unittest.TestCase):
    def test_extracts_from_json_text_and_nested(self):
        self.assertEqual(extract_websocket_url({'a': {'b': 'wss://twitcasting.tv/ws?x=1'}}),
                         'wss://twitcasting.tv/ws?x=1&gift=1')
        self.assertEqual(extract_websocket_url('wss://twitcasting.tv/ws'),
                         'wss://twitcasting.tv/ws?gift=1')
        self.assertEqual(extract_websocket_url({'url': 'wss://example.com/ws'}), '')
        self.assertEqual(extract_websocket_url({'url': 'https://twitcasting.tv/ws'}), '')


def gift_payload(**item_overrides):
    item = {'name': 'お茶', 'image': 'https://twitcasting.tv/img/item_tea.png',
            'effectCommand': '', 'showsSenderInfo': True}
    item.update(item_overrides)
    return {'type': 'gift', 'id': 'g1', 'item': item,
            'sender': {'id': 'someone', 'name': 'Sender'}}


def png_bytes(width=4, height=2):
    return (b'\x89PNG\r\n\x1a\n' + struct.pack('>I', 13) + b'IHDR'
            + struct.pack('>II', width, height) + b'\x08\x06\x00\x00\x00'
            + b'\x00\x00\x00\x00')


class GiftTests(unittest.TestCase):
    def test_parses_gift_without_sender_info(self):
        gifts = parse_gift_payload(json.dumps(gift_payload()))
        self.assertEqual(len(gifts), 1)
        self.assertEqual(gifts[0]['name'], 'お茶')
        self.assertIsNone(gifts[0]['flow'])
        self.assertNotIn('sender', gifts[0])

    def test_skips_empty_name_frame_and_embedded(self):
        self.assertEqual(parse_gift_payload(gift_payload(name='')), [])
        self.assertEqual(parse_gift_payload(
            gift_payload(effectCommand='frameitem("x")')), [])
        self.assertEqual(parse_gift_payload(
            gift_payload(name='', effectCommand='embeddeditem("x")')), [])
        self.assertEqual(parse_gift_payload({'type': 'comment'}), [])

    def test_parses_batched_gifts(self):
        payload = [gift_payload(), {'type': 'comment'},
                   dict(gift_payload(), id='g2')]
        self.assertEqual([g['id'] for g in parse_gift_payload(payload)],
                         ['g1', 'g2'])

    def test_flowitem_parse_and_image_urls(self):
        flow = parse_flowitem(
            'flowitem("https://twitcasting.tv/img/anim/anim_tea_10.winter", 3000, 1, 5, 5)')
        self.assertEqual(flow['duration_ms'], 3000)
        self.assertEqual(flowitem_image_urls(flow)[0],
                         'https://twitcasting.tv/img/anim/anim_tea_10.winter_1.png')
        # One still image per flowing item: (start + i) % frames + 1.
        self.assertEqual(len(flowitem_image_urls(flow)), 1)
        coin = parse_flowitem(
            'flowitem("https://twitcasting.tv/img/anim/cp_coin", 3000, 2, 0, 2);')
        self.assertEqual(coin['count'], 2)
        self.assertEqual(flowitem_image_urls(coin),
                         ['https://twitcasting.tv/img/anim/cp_coin_1.png',
                          'https://twitcasting.tv/img/anim/cp_coin_2.png'])
        three = parse_flowitem(
            'flowitem("https://twitcasting.tv/img/anim/x", 3000, 3, 1, 2)')
        self.assertEqual([u[-6:] for u in flowitem_image_urls(three)],
                         ['_2.png', '_1.png', '_2.png'])
        plain = parse_flowitem('flowitem("https://twitcasting.tv/img/anim/y", 3000, 2, 0, 0)')
        self.assertEqual(flowitem_image_urls(plain),
                         ['https://twitcasting.tv/img/anim/y'] * 2)
        self.assertIsNone(parse_flowitem('flowitemwithsteam("x", 1, 1, 0, 1)'))
        self.assertIsNone(parse_flowitem(
            'flowitem("https://example.com/x", 3000, 1, 0, 2)'))
        gift = parse_gift_payload(gift_payload(
            effectCommand='flowitem("https://twitcasting.tv/img/anim/a", 3000, 1, 0, 2)'))
        self.assertIsNotNone(gift[0]['flow'])

    def test_png_dimensions(self):
        self.assertEqual(png_dimensions(png_bytes(114, 114)), (114, 114))
        self.assertIsNone(png_dimensions(b'not png'))
        self.assertIsNone(png_dimensions(png_bytes(99999, 2)))


class GiftImageCacheTests(unittest.TestCase):
    def test_downloads_converts_and_reuses_cache(self):
        calls = []

        class Session:
            def get(self, url, timeout=None):
                calls.append(url)
                return FakeResponse(status_code=200)

        class Response:
            status_code = 200
            content = png_bytes(4, 2)

        session = Session()
        session.get = lambda url, timeout=None: (calls.append(url), Response())[1]
        conversions = []

        def runner(args, **kwargs):
            conversions.append(args)
            Path(args[-1]).write_bytes(b'\x00' * (4 * 2 * 4))
            return type('Done', (), {'returncode': 0})()

        # Inside the project folder so the sandboxed test run can write.
        tmp = tempfile.mkdtemp(prefix='.test-item-cache-', dir='tests')
        self.addCleanup(lambda: __import__('shutil').rmtree(tmp, ignore_errors=True))
        try:  # the sandboxed test runner cannot write new files
            Path(tmp, 'probe').write_bytes(b'x')
        except OSError:
            self.skipTest('cache folder is not writable in this environment')
        if True:
            cache = GiftImageCache(session=session, cache_dir=tmp,
                                   ffmpeg_path='ffmpeg', runner=runner)
            url = 'https://twitcasting.tv/img/item_tea.png'
            image = cache.get(url)
            self.assertIsNotNone(image, cache.last_error)
            self.assertEqual((image['width'], image['height'], image['stride']),
                             (4, 2, 16))
            self.assertTrue(Path(image['path']).is_file())
            # Second lookup and a fresh cache over the same folder reuse
            # the disk cache without downloading or converting again.
            self.assertEqual(cache.get(url), image)
            fresh = GiftImageCache(session=session, cache_dir=tmp,
                                   ffmpeg_path='ffmpeg', runner=runner)
            self.assertEqual(fresh.get(url)['path'], image['path'])
            self.assertEqual(len(calls), 1)
            self.assertEqual(len(conversions), 1)
            self.assertIn('premultiply=inplace=1', ' '.join(conversions[0]))
            self.assertIsNone(cache.get('https://example.com/x.png'))


class GiftOverlayTests(unittest.TestCase):
    def make_overlay(self):
        sent = []
        now = [100.0]
        cache = type('Cache', (), {
            'get': lambda self, url: {'path': '/tmp/x.bgra', 'width': 100,
                                      'height': 50, 'stride': 400}})()
        overlay = GiftOverlay(lambda cmd: sent.append(cmd) or True,
                              lambda: (1280, 720), cache,
                              rng=random.Random(1), clock=lambda: now[0])
        return overlay, sent, now

    def test_flow_moves_right_to_left_in_a_lane_and_removes(self):
        overlay, sent, now = self.make_overlay()
        gift = parse_gift_payload(gift_payload(
            effectCommand='flowitem("https://twitcasting.tv/img/anim/a", 3000, 1, 0, 2)'))[0]
        self.assertEqual(overlay.add_gift(gift), 1)
        overlay.tick()
        first = [c for c in sent if c[0] == 'overlay-add'][-1]
        self.assertEqual(first[6], 'bgra')
        now[0] += 1.0
        overlay.tick()
        later = [c for c in sent if c[0] == 'overlay-add'][-1]
        self.assertLess(later[2], first[2])  # x moved left
        self.assertEqual(later[3], first[3])  # same lane
        now[0] += 10.0
        overlay.tick()
        self.assertEqual(overlay.active_count, 0)
        self.assertTrue(any(c[0] == 'overlay-remove' for c in sent))

    def test_icon_floats_up_and_clear_removes(self):
        overlay, sent, now = self.make_overlay()
        gift = parse_gift_payload(gift_payload())[0]
        self.assertEqual(overlay.add_gift(gift), 1)
        overlay.tick()
        first = [c for c in sent if c[0] == 'overlay-add'][-1]
        now[0] += 2.0
        overlay.tick()
        later = [c for c in sent if c[0] == 'overlay-add'][-1]
        self.assertLess(later[3], first[3])  # y moved up
        overlay.clear()
        self.assertEqual(overlay.active_count, 0)
        self.assertTrue(any(c[0] == 'overlay-remove' for c in sent))

    def test_lane_and_flow_geometry(self):
        self.assertLess(flow_lane_y(0, 720, 74), flow_lane_y(8, 720, 74))
        self.assertEqual(flow_x(0, 1280, 200), 1280)
        self.assertEqual(flow_x(1, 1280, 200), -200)


class PlayerArgsTests(unittest.TestCase):
    def test_mpv_args_carry_cookie_header_and_url_last(self):
        stream = parse_stream_payload('some_user', live_payload())
        stream['cookie'] = ('lvhls_ssid_12345', 'dummy-value')
        args = mpv_args('mpv.exe', r'\\.\pipe\test', stream)
        self.assertEqual(args[-1], stream['hls_url'])
        self.assertIn('--http-header-fields=Cookie: lvhls_ssid_12345=dummy-value', args)
        self.assertTrue(any(arg.startswith('--script=') and arg.endswith('comments.lua')
                            for arg in args))
        self.assertNotIn('-', args)

    def test_mpv_args_without_cookie(self):
        stream = parse_stream_payload('some_user', live_payload())
        args = mpv_args('mpv.exe', 'pipe', stream)
        self.assertFalse(any('Cookie:' in arg for arg in args))


class SettingsTests(unittest.TestCase):
    def test_items_enabled_default_and_validation(self):
        self.assertTrue(clean_settings({})['twitcasting_items_enabled'])
        self.assertFalse(clean_settings(
            {'twitcasting_items_enabled': False})['twitcasting_items_enabled'])
        self.assertTrue(clean_settings(
            {'twitcasting_items_enabled': 'no'})['twitcasting_items_enabled'])

    def test_notify_default_and_validation(self):
        self.assertTrue(clean_settings({})['twitcasting_notify'])
        self.assertFalse(clean_settings(
            {'twitcasting_notify': False})['twitcasting_notify'])
        self.assertTrue(clean_settings(
            {'twitcasting_notify': 'no'})['twitcasting_notify'])

    def test_comments_enabled_default_and_validation(self):
        self.assertTrue(clean_settings({})['twitcasting_comments_enabled'])
        self.assertFalse(clean_settings(
            {'twitcasting_comments_enabled': False})['twitcasting_comments_enabled'])
        self.assertTrue(clean_settings(
            {'twitcasting_comments_enabled': 'no'})['twitcasting_comments_enabled'])


if __name__ == '__main__':
    unittest.main()


class TwitCastingPanelTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from types import SimpleNamespace
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk unavailable: {exc}')
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        played, stopped, toggled = [], [], []
        app = SimpleNamespace(status=tk.StringVar(self.root), playing=[], show_page=self.show_page,
                              played=played, stopped=stopped, toggled=toggled)
        app.twitcasting_play_user = played.append
        app.twitcasting_running = lambda: list(app.playing)
        app.twitcasting_stop = lambda user: (
            stopped.append(user),
            app.playing.__setitem__(slice(None),
                                    [p for p in app.playing if p[0] != user]))
        app.twitcasting_toggle_comments = toggled.append
        self.app = app
        from nicoview.twitcasting_ui import TwitCastingPanel
        self.panel = TwitCastingPanel(self.root, app)
        self.addCleanup(self.panel.close)
        self.root.update()

    def test_tab_controls_follow_the_selected_stream_like_the_niconico_tab(self):
        volumes, mutes = [], []
        self.app.twitcasting_set_volume = lambda u, v: volumes.append((u, round(v)))
        self.app.twitcasting_set_mute = lambda u, m: mutes.append((u, m))
        self.app.playing = [('c:someone', {'author': '作者', 'title': '題', 'state': 'playing',
                                           'comments_visible': False, 'volume': 40, 'muted': True})]
        self.panel.refresh()
        # The only stream is selected, and the controls show its state.
        self.assertEqual(self.panel.selected_user(), 'c:someone')
        self.assertIn('題', self.panel.detail.get())
        self.assertFalse(self.panel.comments_on.get())
        self.assertEqual(self.panel.volume.get(), 40)
        self.assertTrue(self.panel.muted.get())
        self.panel._volume_changed('70')
        self.panel.muted.set(False)
        self.panel._mute_changed()
        self.assertEqual(volumes, [('c:someone', 70)])
        self.assertEqual(mutes, [('c:someone', False)])
        self.panel.comments_on.set(True)
        self.panel._comments_checked()
        self.assertEqual(self.app.toggled, ['c:someone'])

    def test_post_window_needs_a_stream_and_a_login(self):
        self.assertIsNone(self.panel.open_post())
        self.assertIn('選んで', self.app.status.get())
        self.app.playing = [('some_user', {'author': '作者', 'title': '題', 'state': 'playing',
                                           'movie_id': '1'})]
        self.panel.refresh()
        self.assertIsNone(self.panel.open_post())
        self.assertIn('ログイン', self.app.status.get())
        self.panel._login = lambda: {'access_token': 'dummy-token-value', 'expires_at': 9999999999}
        window = self.panel.open_post()
        self.assertIsNotNone(window)
        self.assertEqual(window.user, 'some_user')
        self.assertIsNotNone(self.panel.post_button)
        window.close()
        self.assertIsNone(self.panel.post_button)

    def test_login_window_opens_once_and_closes_cleanly(self):
        first = self.panel.open_login()
        self.assertIs(self.panel.open_login(), first)
        self.assertIsNotNone(self.panel.login_button)
        self.assertIn('disabled', self.panel.logout_button.state())  # not logged in
        first.close()
        self.assertIsNone(self.panel.login_button)
        self.panel._update_login_status()  # no window: must not fail

    def test_start_login_reads_saved_credentials_and_opens_browser(self):
        import tempfile
        import threading
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        import nicoview.twitcasting_ui as ui
        from nicoview.twitcasting import TwitCastingCredentialStore

        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            TwitCastingCredentialStore(directory / 'twitcasting-api.dat').save(
                'dummy-client-id', 'dummy-client-secret')
            self.app.store = SimpleNamespace(directory=directory)
            opened = []
            stopped = threading.Event()

            class FakeReceiver:
                def __init__(self, state):
                    self.state = state

                def start(self):
                    return self

                def wait(self, timeout=300):
                    stopped.wait(timeout=2)
                    raise ui.TwitCastingError('キャンセルしました。')

                def close(self):
                    stopped.set()

            window = self.panel.open_login()
            self.addCleanup(stopped.set)
            with patch.object(ui, 'OAuthCallbackReceiver', FakeReceiver), \
                 patch.object(ui.webbrowser, 'open', opened.append):
                self.panel.login_button.invoke()
            self.assertTrue(self.panel._login_busy)
            self.assertEqual(len(opened), 1)
            self.assertIn('client_id=dummy-client-id', opened[0])
            self.assertIn('response_type=token', opened[0])
            stopped.set()
            window.close()

    def test_url_box_plays_parsed_user_only(self):
        self.panel.url.set('https://twitcasting.tv/some_user')
        self.panel.play_url()
        self.assertEqual(self.app.played, ['some_user'])
        self.panel.url.set('https://example.com/x')
        self.panel.play_url()
        self.assertEqual(self.app.played, ['some_user'])
        self.assertIn('確認', self.app.status.get())

    def test_playing_list_and_stop(self):
        self.app.playing = [('some_user', {'author': '作者', 'title': '題',
                                           'state': 'playing',
                                           'comments_visible': False})]
        self.panel.refresh()
        rows = [(self.panel.tree.item(i, 'text'),) + tuple(self.panel.tree.item(i, 'values'))
                for i in self.panel.tree.get_children()]
        self.assertEqual(rows, [('作者', 'ツイキャス', '題', '再生中（コメント非表示）')])
        self.panel.tree.selection_set('some_user')
        self.panel.stop_selected()
        self.assertEqual(self.app.stopped, ['some_user'])
        self.assertEqual(self.panel.tree.get_children(), ())

    def test_post_comment_requires_login_and_confirmation(self):
        # No login saved: posting must stop before any confirmation/send.
        self.panel.comment.set('こんにちは')
        self.panel.post_comment()
        self.assertIn('ログイン', self.app.status.get())
        self.assertFalse(self.panel._post_busy)
        # Logged in with a selected stream, but the user answers No at the
        # confirmation: nothing is sent and the text stays in the box.
        self.panel._login = lambda: {'access_token': 'dummy-token-value',
                                     'expires_at': 9999999999}
        self.app.playing = [('some_user', {'author': '作者', 'title': '題',
                                           'state': 'playing',
                                           'movie_id': '12345',
                                           'comments_visible': True})]
        self.panel.refresh()
        self.panel.tree.selection_set('some_user')
        import nicoview.twitcasting_ui as ui
        original = ui.messagebox.askyesno
        seen = []
        ui.messagebox.askyesno = lambda title, message, parent=None: (
            seen.append((title, message)), False)[1]
        try:
            self.panel.post_comment()
        finally:
            ui.messagebox.askyesno = original
        self.assertEqual(len(seen), 1)
        self.assertIn('作者', seen[0][1])
        self.assertIn('こんにちは', seen[0][1])
        self.assertFalse(self.panel._post_busy)
        self.assertEqual(self.panel.comment.get(), 'こんにちは')

    def show_page(self, title, name):
        import tkinter as tk
        page = tk.Frame(self.root)
        page.pack(fill='both', expand=True)
        return page

    def test_discovery_is_a_button_opened_window(self):
        # Like Niconico/Kick: the tab only has the button; discovery is
        # a separate window, not a section squeezed into the tab.
        def texts(widget):
            found = []
            for child in widget.winfo_children():
                try:
                    found.append(child.cget('text'))
                except Exception:
                    pass
                found.extend(texts(child))
            return found
        self.assertIn('番組を探す', texts(self.panel))
        self.assertFalse(hasattr(self.panel, 'discovery_tree'))
        window = self.panel.open_discovery()
        self.root.update()
        self.assertTrue(window.alive)
        self.assertIn('番組を探す', window.window.title())
        self.assertEqual(
            [window.discovery_book.tab(i, 'text')
             for i in range(len(window._discovery_tabs))],
            ['フォロー中のユーザー', 'おすすめ', '新着', '検索'])
        # Pressing again reuses the same window.
        self.assertIs(self.panel.open_discovery(), window)

    def test_discovery_without_credentials_and_play_selected(self):
        # No app.store in this fake: discovery must explain, not crash/fetch,
        # but the tabs/list/filter/sort still show in the window.
        window = self.panel.open_discovery()
        self.assertIn('公式API', window.discovery_status.get())
        self.assertTrue(window.discovery_tree.winfo_exists())
        window.refresh_discovery()
        self.assertIn('ClientID', self.app.status.get())
        window._discovery_rows = [
            {'user': 'open_user', 'author': '作者', 'title': '題', 'viewers': 3,
             'protected': False, 'membership': False},
            {'user': 'locked_user', 'author': '作者2', 'title': '題2',
             'viewers': 1, 'protected': True, 'membership': False}]
        for index, row in enumerate(window._discovery_rows):
            window.discovery_tree.insert('', 'end', iid=str(index),
                                             text=row['author'])
        window.discovery_tree.selection_set('1')
        window.play_discovery_selected()
        self.assertEqual(self.app.played, [])
        self.assertIn('対象外', self.app.status.get())
        window.discovery_tree.selection_set('0')
        window.play_discovery_selected()
        self.assertEqual(self.app.played, ['open_user'])

    def test_discovery_render_filter_and_sort_like_other_lists(self):
        window = self.panel.open_discovery()
        window._discovery_rows = [
            {'user': 'user_one', 'author': '作者1', 'title': '雑談枠',
             'subtitle': 'テロップ', 'viewers': 3, 'comments': 10,
             'category': 'talk', 'tags': ['雑談'], 'duration': 3661,
             'created': 1000, 'thumbnail': '', 'protected': False,
             'membership': False, 'collabo': False},
            {'user': 'user_two', 'author': '作者2', 'title': '歌枠',
             'subtitle': '', 'viewers': 30, 'comments': 1,
             'category': 'music', 'tags': ['歌'], 'duration': 600,
             'created': 2000, 'thumbnail': '', 'protected': False,
             'membership': False, 'collabo': True}]
        window._render_discovery()
        rows = [(window.discovery_tree.item(i, 'text'),)
                + tuple(window.discovery_tree.item(i, 'values'))
                for i in window.discovery_tree.get_children()]
        self.assertEqual(rows[0], ('雑談枠 ｜ テロップ', '', '作者1', '3', '10',
                                   '1:01', 'talk 雑談', '配信中', ''))
        self.assertEqual(rows[1][-2], '配信中・コラボ')
        window.discovery_filter.set('歌')
        window._render_discovery()
        self.assertEqual(
            [row['user'] for row in window._discovery_shown],
            ['user_two'])
        self.assertIn('1件を表示', window.discovery_status.get())
        window.discovery_filter.set('')
        window.discovery_sort_label.set('視聴者数順')
        window._render_discovery()
        self.assertEqual(
            [row['user'] for row in window._discovery_shown],
            ['user_two', 'user_one'])
        window.discovery_tree.selection_set('0')
        window.play_discovery_selected()
        self.assertEqual(self.app.played, ['user_two'])


class FollowedUsersTabTests(unittest.TestCase):
    """The discovery window's first tab lists every followed user."""

    setUp = TwitCastingPanelTests.setUp
    show_page = TwitCastingPanelTests.show_page

    def test_followed_tab_lists_all_users_live_first(self):
        import nicoview.twitcasting_ui as ui
        window = self.panel.open_discovery()
        self.panel._login = lambda: {'access_token': 'dummy-token-value',
                                     'user_id': '1', 'expires_at': 9999999999}

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def supporting(self, uid):
                return ([{'user_id': '2', 'user': 'off_user', 'author': '休み中'},
                         {'user_id': '3', 'user': 'live_user', 'author': '配信者',
                          'is_live': True, 'icon': ''}], 55)

        original = ui.TwitCastingApiClient
        ui.TwitCastingApiClient = FakeClient
        self.addCleanup(setattr, ui, 'TwitCastingApiClient', original)
        window._credential_store = lambda: None
        window._start_discovery('supporting', '')
        for _ in range(100):
            self.root.update()
            if not window._discovery_busy:
                break
            import time
            time.sleep(0.02)
        rows = [(window.discovery_tree.item(i, 'text'),)
                + tuple(window.discovery_tree.item(i, 'values'))
                for i in window.discovery_tree.get_children()]
        self.assertEqual([(r[0], r[1], r[2], r[-1]) for r in rows],
                         [('配信者', '☐', '@live_user', '● 放送中'),
                          ('休み中', '☐', '@off_user', '－')])
        # Only the on-air column replaces the live stats on this tab.
        self.assertEqual(tuple(window.discovery_tree['displaycolumns']),
                         ('auto_start', 'onair', 'author'))
        # The 自動起動 cell (right after the name, like Kick) toggles.
        toggled = []
        self.app.settings = {'twitcasting_follow_auto_start': []}

        def toggle(user):
            toggled.append(user)
            self.app.settings = {'twitcasting_follow_auto_start': [user.casefold()]}
        self.app.twitcasting_toggle_auto_start = toggle
        self.root.geometry('1000x700')
        self.root.deiconify()
        self.root.update()
        x, y, w, h = window.discovery_tree.bbox('1', 'auto_start')
        event = type('E', (), {'x': x + w // 2, 'y': y + h // 2})()
        self.assertEqual(window._auto_start_click(event), 'break')
        self.assertEqual(toggled, ['off_user'])
        self.assertEqual(window.discovery_tree.set('1', 'auto_start'), '☑')
        self.assertIn('2人（配信中 1人）', window.discovery_status.get())
        # An offline user is not played; a live one is.
        window.discovery_tree.selection_set('1')
        window.play_discovery_selected()
        self.assertEqual(self.app.played, [])
        self.assertIn('配信していません', self.app.status.get())
        window.discovery_tree.selection_set('0')
        window.play_discovery_selected()
        self.assertEqual(self.app.played, ['live_user'])


class FakeApiResponse(FakeResponse):
    def __init__(self, payload=None, status_code=200, headers=None):
        super().__init__(payload, status_code)
        self.headers = headers or {}


class FakeApiSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, params=None, timeout=None, headers=None):
        self.calls.append((url, params, headers))
        return self.response

    def post(self, url, timeout=None, headers=None, json=None):
        self.calls.append((url, json, headers))
        return self.response


def search_payload():
    return {'movies': [
        {'movie': {'id': '1', 'title': '題1', 'subtitle': 'テロップ',
                   'category': 'talk', 'is_live': True,
                   'current_view_count': 12, 'comment_count': 34,
                   'duration': 3661, 'created': 1000,
                   'small_thumbnail': 'http://image.twitcasting.tv/a-s.jpg',
                   'large_thumbnail': 'http://image.twitcasting.tv/a.jpg',
                   'is_protected': False, 'is_membership': False,
                   'is_collabo': True},
         'broadcaster': {'screen_id': 'user_one', 'name': '作者1',
                         'image': 'http://x.moi.st/icon.png',
                         'profile': '記録しない'},
         'tags': ['雑談', '初見歓迎']},
        {'movie': {'id': '2', 'title': '題2', 'is_live': True,
                   'current_view_count': 'x', 'is_protected': True},
         'broadcaster': {'screen_id': 'user_two', 'name': ''}},
        {'movie': {'id': '3', 'is_live': False},
         'broadcaster': {'screen_id': 'user_three', 'name': '作者3'}},
        {'movie': {'id': '4', 'is_live': True},
         'broadcaster': {'screen_id': 'bad id!', 'name': '作者4'}},
        'junk']}


class DiscoveryTests(unittest.TestCase):
    def test_parse_search_payload_keeps_only_list_fields(self):
        rows = parse_search_payload(search_payload())
        self.assertEqual(rows, [
            {'movie_id': '1', 'user_id': '', 'user': 'user_one',
             'author': '作者1', 'title': '題1',
             'subtitle': 'テロップ', 'viewers': 12, 'comments': 34,
             'category': 'talk', 'tags': ['雑談', '初見歓迎'],
             'duration': 3661, 'created': 1000,
             'thumbnail': 'https://image.twitcasting.tv/a-s.jpg',
             'icon': 'https://x.moi.st/icon.png',
             'protected': False, 'membership': False, 'collabo': True},
            {'movie_id': '2', 'user_id': '', 'user': 'user_two',
             'author': 'user_two', 'title': '題2',
             'subtitle': '', 'viewers': 0, 'comments': 0, 'category': '',
             'tags': [], 'duration': 0, 'created': 0, 'thumbnail': '',
             'icon': '', 'protected': True, 'membership': False,
             'collabo': False}])
        self.assertNotIn('記録しない', repr(rows))
        self.assertEqual(parse_search_payload(None), [])
        self.assertEqual(parse_search_payload({'movies': 'x'}), [])

    def test_filter_discovery_rows_is_local_and_sorts(self):
        rows = parse_search_payload(search_payload())
        rows.append(dict(rows[0], user='user_zz', author='別人', title='歌枠',
                         viewers=99, comments=1, created=2000, tags=['歌']))
        self.assertEqual(
            [row['user'] for row in filter_discovery_rows(rows, '雑談')],
            ['user_one'])
        self.assertEqual(
            [row['user'] for row in filter_discovery_rows(rows, '題')],
            ['user_one', 'user_two'])
        self.assertEqual(
            [row['user'] for row in filter_discovery_rows(
                rows, sort='viewers')],
            ['user_zz', 'user_one', 'user_two'])
        self.assertEqual(
            [row['user'] for row in filter_discovery_rows(
                rows, sort='newest')][0], 'user_zz')
        self.assertEqual(filter_discovery_rows(rows, '無い言葉'), [])

    def test_search_lives_basic_auth_and_params(self):
        session = FakeApiSession(FakeApiResponse(
            search_payload(), headers={'X-RateLimit-Remaining': '59'}))
        client = TwitCastingApiClient(
            session=session, client_id='dummy-client-id',
            client_secret='dummy-client-secret')
        rows, remaining = client.search_lives('word', '  猫   犬 ')
        self.assertEqual((len(rows), remaining), (2, 59))
        url, params, headers = session.calls[0]
        self.assertEqual(url, 'https://apiv2.twitcasting.tv/search/lives')
        self.assertEqual(params, {'type': 'word', 'lang': 'ja', 'limit': 50,
                                  'context': '猫 犬'})
        self.assertEqual(headers['X-Api-Version'], '2.0')
        self.assertTrue(headers['Authorization'].startswith('Basic '))
        self.assertNotIn('dummy-client-secret', headers['Authorization'])

    def test_search_lives_bearer_and_recommend_params(self):
        session = FakeApiSession(FakeApiResponse({'movies': []}))
        client = TwitCastingApiClient(session=session, access_token='dummy-token')
        rows, remaining = client.search_lives('recommend')
        self.assertEqual((rows, remaining), ([], None))
        _url, params, headers = session.calls[0]
        self.assertNotIn('context', params)
        self.assertEqual(headers['Authorization'], 'Bearer dummy-token')

    def test_search_lives_requires_credentials_and_word(self):
        client = TwitCastingApiClient(session=FakeApiSession(FakeApiResponse({})))
        self.assertFalse(client.configured)
        with self.assertRaises(TwitCastingError):
            client.search_lives('new')
        configured = TwitCastingApiClient(
            session=FakeApiSession(FakeApiResponse({})),
            client_id='dummy-client-id', client_secret='dummy-client-secret')
        with self.assertRaises(TwitCastingError):
            configured.search_lives('word', '  ')
        with self.assertRaises(TwitCastingError):
            configured.search_lives('bogus')

    def test_search_lives_errors_do_not_leak_credentials(self):
        for status, headers in [(401, {}), (403, {'X-RateLimit-Remaining': '0'}),
                                (500, {})]:
            session = FakeApiSession(FakeApiResponse({}, status, headers))
            client = TwitCastingApiClient(
                session=session, client_id='dummy-client-id',
                client_secret='dummy-client-secret')
            with self.assertRaises(TwitCastingError) as caught:
                client.search_lives('new')
            self.assertNotIn('dummy', str(caught.exception))

    def test_credential_store_roundtrip_and_validation(self):
        self.assertEqual(clean_api_credentials(' short ', 'x'), ('', ''))
        folder = tempfile.mkdtemp(prefix='.test-api-store-', dir='tests')
        self.addCleanup(lambda: __import__('shutil').rmtree(folder, ignore_errors=True))
        try:  # the sandboxed test runner cannot write new files
            Path(folder, 'probe').write_bytes(b'x')
        except OSError:
            self.skipTest('store folder is not writable in this environment')
        if True:
            store = TwitCastingCredentialStore(Path(folder) / 'api.dat')
            self.assertEqual(store.load(), ('', ''))
            with self.assertRaises(TwitCastingError):
                store.save('bad id with spaces', 'dummy-client-secret')
            store.save('dummy-client-id', 'dummy-client-secret')
            raw = (Path(folder) / 'api.dat').read_bytes()
            self.assertNotIn(b'dummy-client-secret', raw)
            self.assertEqual(store.load(),
                             ('dummy-client-id', 'dummy-client-secret'))
            store.delete()
            self.assertEqual(store.load(), ('', ''))


class LoginTests(unittest.TestCase):
    def test_callback_url_is_loopback_fixed_port(self):
        self.assertEqual(
            OAUTH_CALLBACK_URL,
            'http://127.0.0.1:49321/twitcasting/callback')

    def test_authorize_url_is_implicit_without_secret(self):
        url = oauth_authorize_url('dummy-client-id', 'state-value')
        self.assertTrue(url.startswith(
            'https://apiv2.twitcasting.tv/oauth2/authorize?'))
        self.assertIn('client_id=dummy-client-id', url)
        self.assertIn('response_type=token', url)
        self.assertIn('state=state-value', url)
        self.assertNotIn('secret', url)
        with self.assertRaises(TwitCastingError):
            oauth_authorize_url('bad id!', 'state-value')

    def test_parse_oauth_params_checks_state_and_denied(self):
        token, expires = parse_oauth_params(
            {'access_token': 'dummy-token-value', 'token_type': 'bearer',
             'expires_in': '15552000', 'state': 'state-value'},
            'state-value')
        self.assertEqual((token, expires), ('dummy-token-value', 15552000))
        for params in (
                {'result': 'denied', 'state': 'state-value'},
                {'access_token': 'dummy-token-value', 'state': 'other'},
                {'access_token': 'bad token!', 'state': 'state-value'},
                {'state': 'state-value'}):
            with self.assertRaises(TwitCastingError) as caught:
                parse_oauth_params(params, 'state-value')
            self.assertNotIn('dummy', str(caught.exception))
        self.assertEqual(clean_access_token(' dummy-token-value '),
                         'dummy-token-value')
        self.assertEqual(clean_access_token('bad token!'), '')
        # Real TwitCasting access tokens can exceed 512 chars.
        long_token = 'a' * 900
        self.assertEqual(clean_access_token(long_token), long_token)

    def test_prefixed_user_id_is_kept_in_verify_and_supporting(self):
        from nicoview.twitcasting import clean_user_id, parse_supporting_payload, parse_realtime_payload
        self.assertEqual(clean_user_id('g:109876543210987654321'), 'g:109876543210987654321')
        self.assertEqual(clean_user_id('c:some_user'), 'c:some_user')
        self.assertEqual(clean_user_id('../evil'), '')
        user, _ = TwitCastingApiClient(
            session=FakeApiSession(FakeApiResponse({'user': {
                'id': 'g:109876543210987654321', 'screen_id': 'g:109876543210987654321', 'name': 'Me'}})),
            access_token='dummy-token-value').verify_credentials()
        self.assertEqual(user['user_id'], 'g:109876543210987654321')
        sup, _ = TwitCastingApiClient(
            session=FakeApiSession(FakeApiResponse({'supporting': [
                {'id': 'c:caster1', 'screen_id': 'c:caster1', 'name': 'Caster'}]})),
            access_token='dummy-token-value').supporting(user['user_id'])
        self.assertEqual(sup, [{'user_id': 'c:caster1', 'user': 'c:caster1', 'author': 'Caster'}])
        self.assertEqual(parse_supporting_payload({'supporting': [{'id': 'c:caster1', 'screen_id': 'c:caster1', 'name': 'C'}]})[0]['user_id'], 'c:caster1')
        rt = parse_realtime_payload({'id': '999', 'user_id': 'g:109876543210987654321', 'is_live': True, 'title': 'T'})
        self.assertEqual(rt[0]['user_id'], 'g:109876543210987654321')

    def test_callback_receiver_accepts_fragment_post_only(self):
        import http.client
        import threading as _threading
        try:
            receiver = OAuthCallbackReceiver('state-value', port=0).start()
        except TwitCastingError:
            self.skipTest('loopback bind is not available here')
        port = receiver._server.server_address[1]
        result = {}
        waiter = _threading.Thread(
            target=lambda: result.update(
                value=receiver.wait(timeout=10)), daemon=True)
        waiter.start()
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        conn.request('GET', '/twitcasting/callback')
        page = conn.getresponse()
        body = page.read().decode('utf-8')
        self.assertEqual(page.status, 200)
        self.assertIn('location.hash', body)
        self.assertNotIn('dummy-token-value', body)
        conn.request('POST', '/twitcasting/callback/token',
                     body=json.dumps(
                         {'access_token': 'dummy-token-value',
                          'token_type': 'bearer', 'expires_in': '3600',
                          'state': 'state-value'}),
                     headers={'Content-Type': 'application/json'})
        posted = conn.getresponse()
        posted.read()
        self.assertEqual(posted.status, 200)
        conn.close()
        waiter.join(timeout=10)
        self.assertEqual(result.get('value'), ('dummy-token-value', 3600))

    def test_token_store_roundtrip_and_validation(self):
        folder = tempfile.mkdtemp(prefix='.test-token-store-', dir='tests')
        self.addCleanup(
            lambda: __import__('shutil').rmtree(folder, ignore_errors=True))
        try:  # the sandboxed test runner cannot write new files
            Path(folder, 'probe').write_bytes(b'x')
        except OSError:
            self.skipTest('store folder is not writable in this environment')
        store = TwitCastingTokenStore(Path(folder) / 'token.dat')
        self.assertEqual(store.load(), {})
        with self.assertRaises(TwitCastingError):
            store.save('bad token!', 9999999999)
        store.save('dummy-token-value', 9999999999, user_id='123',
                   screen_id='some_user', name='名前')
        raw = (Path(folder) / 'token.dat').read_bytes()
        self.assertNotIn(b'dummy-token-value', raw)
        loaded = store.load()
        self.assertEqual(loaded['access_token'], 'dummy-token-value')
        self.assertEqual(loaded['screen_id'], 'some_user')
        store.delete()
        self.assertEqual(store.load(), {})


class PostCommentTests(unittest.TestCase):
    def test_verify_credentials_keeps_only_identity(self):
        session = FakeApiSession(FakeApiResponse(
            {'user': {'id': '123', 'screen_id': 'some_user', 'name': '名前',
                      'profile': '記録しない'}},
            headers={'X-RateLimit-Remaining': '59'}))
        client = TwitCastingApiClient(
            session=session, access_token='dummy-token-value')
        user, remaining = client.verify_credentials()
        self.assertEqual(user, {'user_id': '123', 'screen_id': 'some_user',
                                'name': '名前'})
        self.assertEqual(remaining, 59)
        url, _params, headers = session.calls[0]
        self.assertEqual(url, 'https://apiv2.twitcasting.tv/verify_credentials')
        self.assertTrue(headers['Authorization'].startswith('Bearer '))

    def test_post_comment_sends_json_with_bearer(self):
        session = FakeApiSession(FakeApiResponse(
            {'movie_id': '12345', 'comment': {'id': '777'}},
            status_code=201, headers={'X-RateLimit-Remaining': '58'}))
        client = TwitCastingApiClient(
            session=session, access_token='dummy-token-value')
        comment_id, remaining = client.post_comment('12345', ' こんにちは ')
        self.assertEqual((comment_id, remaining), ('777', 58))
        url, payload, headers = session.calls[0]
        self.assertEqual(
            url, 'https://apiv2.twitcasting.tv/movies/12345/comments')
        self.assertEqual(payload, {'comment': 'こんにちは', 'sns': 'none'})
        self.assertEqual(headers['Content-Type'], 'application/json')

    def test_post_comment_validates_before_sending(self):
        session = FakeApiSession(FakeApiResponse({}, status_code=201))
        client = TwitCastingApiClient(
            session=session, access_token='dummy-token-value')
        for movie_id, comment in (('', 'hi'), ('abc', 'hi'),
                                  ('12345', '  '),
                                  ('12345', 'あ' * 141)):
            with self.assertRaises(TwitCastingError):
                client.post_comment(movie_id, comment)
        self.assertEqual(session.calls, [])
        anonymous = TwitCastingApiClient(session=session)
        with self.assertRaises(TwitCastingError):
            anonymous.post_comment('12345', 'hi')
        with self.assertRaises(TwitCastingError):
            anonymous.verify_credentials()

    def test_post_comment_errors_do_not_leak_token_or_text(self):
        for status, headers in [(401, {}), (403, {}),
                                (403, {'X-RateLimit-Remaining': '0'}),
                                (404, {}), (400, {}), (500, {})]:
            session = FakeApiSession(FakeApiResponse({}, status, headers))
            client = TwitCastingApiClient(
                session=session, access_token='dummy-token-value')
            with self.assertRaises(TwitCastingError) as caught:
                client.post_comment('12345', '秘密のコメント')
            self.assertNotIn('dummy', str(caught.exception))
            self.assertNotIn('秘密', str(caught.exception))


class LiveNotificationTests(unittest.TestCase):
    SUPPORTING = [{'user_id': '111', 'user': 'user_one', 'author': '作者1'},
                  {'user_id': '222', 'user': 'user_two', 'author': '作者2'}]

    def realtime_item(self, movie_id='9001', user_id='111',
                      screen_id='user_one', **movie):
        base = {'id': movie_id, 'title': '開始した配信', 'is_live': True,
                'created': 5000, 'is_protected': False,
                'is_membership': False}
        base.update(movie)
        return {'movie': base,
                'broadcaster': {'id': user_id, 'screen_id': screen_id,
                                'name': '作者', 'profile': '記録しない'}}

    def test_parse_supporting_keeps_only_identity(self):
        payload = {'users': [
            {'id': '111', 'screen_id': 'user_one', 'name': '作者1',
             'profile': '記録しない'},
            {'user': {'id': 222, 'screen_id': 'user_two', 'name': '作者2'}},
            {'id': 'x', 'screen_id': 'bad id!'}, 'junk'],
            'total_count': 2}
        users = parse_supporting_payload(payload)
        self.assertEqual(users, self.SUPPORTING)
        self.assertNotIn('記録しない', repr(users))
        self.assertEqual(parse_supporting_payload(None), [])
        self.assertEqual(parse_supporting_payload({'users': 'x'}), [])

    def test_supporting_pages_until_short_page(self):
        class PagingSession:
            def __init__(self):
                self.calls = []

            def get(self, url, params=None, timeout=None, headers=None):
                self.calls.append((url, params, headers))
                offset = params['offset']
                count = 20 if offset == 0 else 2
                users = [{'id': str(offset + i + 1),
                          'screen_id': f'user_{offset + i}',
                          'name': '作者'} for i in range(count)]
                return FakeApiResponse(
                    {'users': users},
                    headers={'X-RateLimit-Remaining': '29'})

        session = PagingSession()
        client = TwitCastingApiClient(
            session=session, access_token='dummy-token-value')
        users, remaining = client.supporting('999')
        self.assertEqual((len(users), remaining), (22, 29))
        self.assertEqual([call[1]['offset'] for call in session.calls],
                         [0, 20])
        self.assertTrue(all(call[1]['limit'] == 20
                            for call in session.calls))
        self.assertTrue(all(
            call[0].endswith('/users/999/supporting')
            for call in session.calls))
        self.assertTrue(all(
            call[2]['Authorization'] == 'Bearer dummy-token-value'
            for call in session.calls))
        with self.assertRaises(TwitCastingError):
            client.supporting('bad')
        anonymous = TwitCastingApiClient(session=session)
        with self.assertRaises(TwitCastingError):
            anonymous.supporting('999')

    def test_parse_realtime_shapes(self):
        rows = parse_realtime_payload(self.realtime_item())
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['movie_id'], rows[0]['user_id'],
                          rows[0]['user']), ('9001', '111', 'user_one'))
        self.assertNotIn('記録しない', repr(rows))
        # JSON text, a list, search shape and a bare movie all parse.
        import json as _json
        self.assertEqual(len(parse_realtime_payload(
            _json.dumps(self.realtime_item()))), 1)
        self.assertEqual(len(parse_realtime_payload(
            [self.realtime_item(), self.realtime_item('9002')])), 2)
        self.assertEqual(len(parse_realtime_payload(
            {'movies': [self.realtime_item()]})), 1)
        bare = parse_realtime_payload(
            {'id': '9003', 'user_id': '111', 'is_live': True,
             'title': '題'})
        self.assertEqual((bare[0]['movie_id'], bare[0]['user_id']),
                         ('9003', '111'))
        self.assertEqual(parse_realtime_payload('not json'), [])
        self.assertEqual(parse_realtime_payload({'junk': 1}), [])
        self.assertEqual(parse_realtime_payload(None), [])

    def test_watcher_filters_dedupes_and_counts(self):
        messages = [
            self.realtime_item('9001'),                       # supported
            self.realtime_item('9001'),                       # duplicate
            self.realtime_item('9002', '333', 'user_three'),  # not supported
            self.realtime_item('9003', '222', 'renamed',
                               is_protected=True),            # protected
            self.realtime_item('9004', '999', 'user_two'),    # by screen id
            {'junk': True},
        ]
        import json as _json

        class FakeSocket:
            def __init__(self):
                self.messages = [_json.dumps(m) for m in messages]
                self.closed = False

            def settimeout(self, _seconds):
                pass

            def recv(self):
                if self.messages:
                    return self.messages.pop(0)
                raise RuntimeError('closed by server')

            def close(self):
                self.closed = True

        sockets, calls = [], []

        def factory(url, timeout=None, header=None):
            calls.append((url, header))
            sock = FakeSocket()
            sockets.append(sock)
            return sock

        delivered, reconnects = [], []
        watcher = TwitCastingLiveWatcher(
            'dummy-token-value', self.SUPPORTING, delivered.append,
            on_reconnect=reconnects.append, ws_factory=factory)
        # Drive one session directly: no thread timing in the test.
        with self.assertRaises(RuntimeError):
            watcher._session(0, 0.0)
        self.assertEqual([row['movie_id'] for row in delivered],
                         ['9001', '9004'])
        self.assertEqual((watcher.received, watcher.matched), (5, 2))
        self.assertEqual(reconnects, [])  # first connection: no catch-up
        url, header = calls[0]
        self.assertEqual(url, 'wss://realtime.twitcasting.tv/lives')
        self.assertIn('Authorization: Bearer dummy-token-value', header)
        self.assertNotIn('dummy-token-value', url)
        self.assertTrue(sockets[0].closed)
        # A later connection reports the disconnect time for catch-up.
        watcher.stop_event.set()
        watcher._session(1, 1234.0)
        self.assertEqual(reconnects, [])  # stopping: no catch-up either
        watcher.stop_event.clear()
        empty = TwitCastingLiveWatcher(
            'dummy-token-value', self.SUPPORTING, delivered.append,
            on_reconnect=reconnects.append,
            ws_factory=lambda url, timeout=None, header=None: FakeSocket())
        # FakeSocket still has messages; drain via stop after reconnect cb.
        orig = empty.on_reconnect
        empty.on_reconnect = lambda since: (orig(since),
                                            empty.stop_event.set())
        try:
            empty._session(1, 1234.0)
        except RuntimeError:
            pass
        self.assertEqual(reconnects, [1234.0])

    def test_catchup_rows_filter(self):
        rows = parse_realtime_payload([
            self.realtime_item('9001', created=5000),
            self.realtime_item('9002', created=1000),   # before disconnect
            self.realtime_item('9003', '333', 'user_three', created=5000),
            self.realtime_item('9004', '222', 'user_two', created=5000,
                               is_membership=True),
            self.realtime_item('9005', '222', 'user_two', created=5000),
        ])
        picked = catchup_rows(rows, self.SUPPORTING,
                              seen_movie_ids={'9001'}, since=4000)
        self.assertEqual([row['movie_id'] for row in picked], ['9005'])
        picked = catchup_rows(rows, self.SUPPORTING, since=4000)
        self.assertEqual([row['movie_id'] for row in picked],
                         ['9001', '9005'])

    def test_protocol_argv_parses_twitcasting_user(self):
        from nicoview.studio_ui import twitcasting_user_from_argv
        self.assertEqual(twitcasting_user_from_argv(
            ['app', 'nicoview://twitcasting/user_one/']), 'user_one')
        self.assertEqual(twitcasting_user_from_argv(
            ['app', 'nicoview://kick/user_one']), '')
        self.assertEqual(twitcasting_user_from_argv(
            ['app', 'nicoview://twitcasting/bad id!']), '')


class PlayerWaitTests(unittest.TestCase):
    """How the player tells a user-closed window from a stalled stream."""

    def make_player(self, poll=None, snapshots=()):
        import nicoview.twitcasting as tc

        class Client:
            def is_live(self, user, movie_id=''):
                return True

        class Process:
            def __init__(self, code):
                self.code = code

            def poll(self):
                return self.code

        class Ipc:
            def __init__(self, items):
                self.items = list(items)

            def snapshot(self):
                return self.items.pop(0) if len(self.items) > 1 else self.items[0]

        player = tc.TwitCastingPlayer(
            {'user': 'c:someone', 'movie_id': '1', 'hls_url': 'https://x.twitcasting.tv/a.m3u8'},
            'mpv.exe', clean_settings({}), client=Client())
        player.process = Process(poll)
        player.ipc = Ipc(snapshots or [{}])
        player._stop.wait = lambda seconds: False  # no real sleeping
        return player

    def test_closing_the_mpv_window_stops_instead_of_reopening(self):
        self.assertEqual(self.make_player(poll=0)._wait_player(), 'closed')

    def test_a_crashed_mpv_is_relaunched(self):
        self.assertEqual(self.make_player(poll=3)._wait_player(), 'stalled')

    def test_an_idle_player_after_playing_is_treated_as_stalled(self):
        player = self.make_player(snapshots=[{'idle-active': False},
                                             {'idle-active': False},
                                             {'idle-active': True}])
        self.assertEqual(player._wait_player(), 'stalled')

    def test_a_player_that_never_leaves_idle_is_stalled_after_the_grace_time(self):
        import nicoview.twitcasting as tc
        player = self.make_player(snapshots=[{'idle-active': True}])
        clock = iter([0.0, 1.0, tc.IDLE_GRACE_SECONDS + 1, tc.IDLE_GRACE_SECONDS + 2])
        original = tc.time.monotonic
        tc.time.monotonic = lambda: next(clock)
        try:
            self.assertEqual(player._wait_player(), 'stalled')
        finally:
            tc.time.monotonic = original

    def test_flowing_items_each_use_one_still_image(self):
        from nicoview.twitcasting import GiftOverlay

        class Cache:
            def get(self, url):
                return {'path': url, 'width': 10, 'height': 10, 'stride': 40}

        sent = []
        overlay = GiftOverlay(lambda c: sent.append(c) or True, lambda: (1280, 720),
                              Cache(), rng=random.Random(1), clock=lambda: 100.0)
        flow = parse_flowitem('flowitem("https://twitcasting.tv/img/anim/x", 3000, 2, 0, 2)')
        self.assertEqual(overlay.add_gift({'flow': flow}), 2)
        self.assertEqual([e['images'][0]['path'][-6:] for e in overlay._active],
                         ['_1.png', '_2.png'])


class QualityAndSettingsTests(unittest.TestCase):
    """Preferred quality selection, TwitCastingSettingsDialog, and All-tab live rows."""

    def test_preferred_quality_and_fallback(self):
        payload = live_payload()
        self.assertEqual(
            parse_stream_payload('some_user', payload, preferred_quality='medium')['quality'],
            'medium')
        self.assertEqual(
            parse_stream_payload('some_user', payload, preferred_quality='low')['quality'],
            'low')
        self.assertEqual(
            parse_stream_payload('some_user', payload, preferred_quality='bogus')['quality'],
            'high')
        del payload['tc-hls']['streams']['medium']
        self.assertEqual(
            parse_stream_payload('some_user', payload, preferred_quality='medium')['quality'],
            'high')

    def test_quality_setting_default_and_validation(self):
        self.assertEqual(clean_settings({})['twitcasting_quality'], 'high')
        self.assertEqual(clean_settings({'twitcasting_quality': 'medium'})['twitcasting_quality'], 'medium')
        self.assertEqual(clean_settings({'twitcasting_quality': 'low'})['twitcasting_quality'], 'low')
        self.assertEqual(clean_settings({'twitcasting_quality': '4k'})['twitcasting_quality'], 'high')

    def test_parse_supporting_keeps_is_live_flag_when_live(self):
        rows = parse_supporting_payload({'supporting': [
            {'id': '111', 'screen_id': 'live_user', 'name': '配信中さん', 'is_live': True},
            {'id': '222', 'screen_id': 'off_user', 'name': 'オフラインさん', 'is_live': False},
        ]})
        self.assertEqual(rows, [
            {'user_id': '111', 'user': 'live_user', 'author': '配信中さん', 'is_live': True},
            {'user_id': '222', 'user': 'off_user', 'author': 'オフラインさん'},
        ])

    def test_twitcasting_settings_dialog_round_trip_and_status(self):
        import tkinter as tk
        from nicoview.settings_ui import TwitCastingSettingsDialog
        root = tk.Tk()
        root.withdraw()
        saved = []
        opened = []
        try:
            dlg = TwitCastingSettingsDialog(
                root,
                clean_settings({'twitcasting_quality': 'medium',
                                'twitcasting_items_enabled': False}),
                on_save=saved.append,
                api_configured=lambda: True,
                logged_in=lambda: False,
                on_open_login=lambda: opened.append('login'),
                on_open_discovery=lambda: opened.append('discovery'))
            self.assertIn('登録済み', dlg.tc_api_status.get())
            self.assertIn('未ログイン', dlg.tc_login_status.get())
            dlg.variables['twitcasting_comments_enabled'].set(False)
            dlg.variables['twitcasting_notify'].set(False)
            dlg.variables['twitcasting_quality'].set(dlg.choice_maps['twitcasting_quality']['low'])
            dlg.save()
            self.assertEqual(len(saved), 1)
            self.assertFalse(saved[0]['twitcasting_comments_enabled'])
            self.assertFalse(saved[0]['twitcasting_items_enabled'])
            self.assertFalse(saved[0]['twitcasting_notify'])
            self.assertEqual(saved[0]['twitcasting_quality'], 'low')
        finally:
            root.destroy()

    def test_all_tab_shows_and_plays_live_supported_twitcasting_users(self):
        import tkinter as tk
        from nicoview.preferences import PreferenceStore
        from nicoview.studio_ui import StudioApp
        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                app = StudioApp(root, store=PreferenceStore(Path(tmp)), background=False)
                app.twitcasting_supporting = [
                    {'user_id': '111', 'user': 'live_one', 'author': '配信者1', 'is_live': True},
                    {'user_id': '222', 'user': 'off_two', 'author': '配信者2'},
                ]
                app.refresh_all_list()
                self.assertIn('twitcasting-live:live_one', app.all_tree.get_children())
                self.assertNotIn('twitcasting-live:off_two', app.all_tree.get_children())

                # Live start event promotes off_two into the All tab with title.
                app.twitcasting_handle_live_started({
                    'user_id': '222', 'user': 'off_two', 'author': '配信者2',
                    'title': '雑談枠', 'movie_id': '9999'})
                self.assertIn('twitcasting-live:off_two', app.all_tree.get_children())
                self.assertEqual(app.all_tree.item('twitcasting-live:off_two', 'values')[2], '雑談枠')

                # Double-clicking starts playback for that user.
                played = []
                app.twitcasting_play_user = played.append
                app.all_tree.selection_set('twitcasting-live:live_one')
                app._all_double_click(None)
                self.assertEqual(played, ['live_one'])

                # Marking offline removes the row.
                app._twitcasting_mark_offline('live_one')
                self.assertNotIn('twitcasting-live:live_one', app.all_tree.get_children())

                # Opening TwitCasting settings dialog populates status without error.
                app.open_twitcasting_settings()
                dlg = app.twitcasting_settings_dialog
                self.assertIn('未登録', dlg.tc_api_status.get())
                self.assertIn('未ログイン', dlg.tc_login_status.get())
                dlg.destroy()

                # Bare Realtime row without screen_id resolves via user_id in supporting list.
                app.twitcasting_supporting = [
                    {'user_id': 'g:777', 'user': 'bare_user', 'author': '配信者B'},
                ]
                app.twitcasting_handle_live_started({
                    'user_id': 'g:777', 'user': '', 'author': '',
                    'title': 'IDのみ通知', 'movie_id': '8888'})
                self.assertIn('twitcasting-live:bare_user', app.all_tree.get_children())
                self.assertEqual(app.all_tree.item('twitcasting-live:bare_user', 'values')[2], 'IDのみ通知')
            finally:
                app.closed = True
                root.destroy()

    def test_auto_start_users_play_on_live_start_even_with_notifications_off(self):
        import tkinter as tk
        from nicoview.preferences import PreferenceStore
        from nicoview.studio_ui import StudioApp
        self.assertEqual(clean_settings({'twitcasting_follow_auto_start': [
            'C:Someone', 'plain_user', 'bad user', 5]})['twitcasting_follow_auto_start'],
            ['c:someone', 'plain_user'])
        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                app = StudioApp(root, store=PreferenceStore(Path(tmp)), background=False)
                refreshed, played, toasts = [], [], []
                app.twitcasting_refresh_notifications = lambda manual=False: refreshed.append(1)
                app.twitcasting_play_user = played.append
                app.notify_windows = lambda *a, **k: toasts.append(a)
                app.settings = app.store.save_settings(dict(app.settings, twitcasting_notify=False))
                app.twitcasting_toggle_auto_start('Auto_User')
                self.assertEqual(app.settings['twitcasting_follow_auto_start'], ['auto_user'])
                self.assertEqual(refreshed, [1])  # the watcher is started for it
                app.twitcasting_handle_live_started({'user': 'auto_user', 'movie_id': '1'})
                app.twitcasting_handle_live_started({'user': 'other_user', 'movie_id': '2'})
                self.assertEqual(played, ['auto_user'])
                self.assertEqual(toasts, [])  # notifications are off
                app.twitcasting_watcher = object()  # pretend it is connected
                app.twitcasting_toggle_auto_start('auto_user')
                self.assertEqual(app.settings['twitcasting_follow_auto_start'], [])
                # Last auto-start user removed with notifications off: the
                # refresh runs again and closes the unneeded connection.
                self.assertEqual(refreshed, [1, 1])
                app.twitcasting_watcher = None
            finally:
                app.closed = True
                root.destroy()

    def test_player_apply_settings_restores_comments_when_reenabled(self):
        from nicoview.twitcasting import TwitCastingPlayer
        player = TwitCastingPlayer(
            {'user': 'some_user', 'movie_id': '1', 'hls_url': 'https://x.twitcasting.tv/a.m3u8'},
            'mpv.exe', clean_settings({'twitcasting_comments_enabled': True}))
        self.assertTrue(player.comments_visible)
        player.apply_settings(clean_settings({'twitcasting_comments_enabled': False}))
        self.assertFalse(player.comments_visible)
        player.apply_settings(clean_settings({'twitcasting_comments_enabled': True}))
        self.assertTrue(player.comments_visible)

    def test_gift_image_cache_does_not_permanently_cache_failures(self):
        from nicoview.twitcasting import GiftImageCache
        calls = [0]

        class FlakySession:
            def get(self, url, timeout=10):
                calls[0] += 1
                class Resp:
                    status_code = 500 if calls[0] == 1 else 200
                    content = b'\x89PNG\r\n\x1a\n' + b'\x00\x00\x00\x0dIHDR' + struct.pack('>II', 2, 2) + b'\x00' * 16
                return Resp()

        def fake_runner(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b'\x00' * (2 * 2 * 4))
            class Completed:
                returncode = 0
            return Completed()

        with tempfile.TemporaryDirectory() as tmp:
            cache = GiftImageCache(session=FlakySession(), cache_dir=tmp,
                                   ffmpeg_path='ffmpeg', runner=fake_runner)
            url = 'https://twitcasting.tv/img/gift_retry.png'
            self.assertIsNone(cache.get(url))
            res = cache.get(url)
            self.assertIsNotNone(res)
            self.assertEqual(calls[0], 2)

    def test_apply_settings_skips_twitcasting_refresh_when_notify_unchanged(self):
        import tkinter as tk
        from nicoview.preferences import PreferenceStore
        from nicoview.studio_ui import StudioApp
        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                app = StudioApp(root, store=PreferenceStore(Path(tmp)), background=False)
                refreshes = []
                app.twitcasting_refresh_notifications = lambda manual=False: refreshes.append(manual)
                v = dict(app.settings)
                v['volume'] = 50
                app.apply_settings(v)
                self.assertEqual(refreshes, [])
                v['twitcasting_notify'] = False
                app.apply_settings(v)
                self.assertEqual(len(refreshes), 1)
            finally:
                app.closed = True
                root.destroy()

    def test_notification_image_fallback_thumbnail_to_icon_to_app_icon(self):
        from unittest import mock
        from nicoview import desktop

        shown = []

        def fake_toast(title, body, image_path=None, hero=False, launch=None):
            shown.append((image_path, hero))
            return True

        # 1) thumbnail fails download -> falls back to broadcaster icon
        def fake_thumb(url, ffmpeg_path=''):
            if url == 'https://thumb.invalid/1.jpg':
                return None, None
            return Path('C:/fake/broadcaster.jpg'), b'img'

        with mock.patch.object(desktop, '_thumbnail_file', side_effect=fake_thumb), \
             mock.patch.object(desktop, '_show_winrt_toast', side_effect=fake_toast), \
             mock.patch.object(desktop, '_toast_icon_path', return_value=Path('C:/fake/studio-toast.png')):
            desktop.WindowsNotification._deliver(
                'T', 'B', ('https://thumb.invalid/1.jpg', 'https://icon.valid/u.jpg'))
            self.assertEqual(shown[-1], (Path('C:/fake/broadcaster.jpg'), True))

            # 2) both thumbnail and broadcaster icon fail -> falls back to app icon
            with mock.patch.object(desktop, '_thumbnail_file', return_value=(None, None)):
                desktop.WindowsNotification._deliver(
                    'T', 'B', ('https://thumb.invalid/1.jpg', 'https://icon.invalid/u.jpg'))
                self.assertEqual(shown[-1], (Path('C:/fake/studio-toast.png'), False))

    def test_enable_tree_sorting_numeric_elapsed_and_text(self):
        import tkinter as tk
        from tkinter import ttk
        from nicoview.layout import enable_tree_sorting

        root = tk.Tk()
        root.withdraw()
        try:
            tree = ttk.Treeview(root, columns=('viewers', 'elapsed'), show='tree headings')
            tree.heading('#0', text='番組')
            tree.heading('viewers', text='視聴者')
            tree.heading('elapsed', text='経過')
            tree.insert('', 'end', iid='a', text='beta', values=('90', '18分'))
            tree.insert('', 'end', iid='b', text='Alpha', values=('1200', '1:37'))
            tree.insert('', 'end', iid='c', text='gamma', values=('5', '3分'))
            sort_by = enable_tree_sorting(tree, numeric_cols=('viewers', 'elapsed'))

            # Numeric column defaults to descending
            sort_by('viewers')
            self.assertEqual(tree.get_children(''), ('b', 'a', 'c'))
            self.assertTrue(tree.heading('viewers', 'text').endswith('▼'))

            # Second click toggles ascending
            sort_by('viewers')
            self.assertEqual(tree.get_children(''), ('c', 'a', 'b'))
            self.assertTrue(tree.heading('viewers', 'text').endswith('▲'))

            # Elapsed sorts 1:37 (97m) > 18分 > 3分
            sort_by('elapsed')
            self.assertEqual(tree.get_children(''), ('b', 'a', 'c'))

            # Text column defaults to ascending (case-insensitive)
            sort_by('#0')
            self.assertEqual(tree.get_children(''), ('b', 'a', 'c'))
            self.assertEqual(tree.heading('elapsed', 'text'), '経過')
            self.assertTrue(tree.heading('#0', 'text').endswith('▲'))

            # Re-applying sort after inserting a new row keeps the active order
            from nicoview.layout import reapply_tree_sort
            tree.insert('', 'end', iid='d', text='000_top', values=('1', '1分'))
            reapply_tree_sort(tree)
            self.assertEqual(tree.get_children(''), ('d', 'b', 'a', 'c'))
        finally:
            root.destroy()

    def test_twitcasting_svp_setting_and_mpv_args(self):
        self.assertFalse(clean_settings({})['twitcasting_svp_enabled'])
        self.assertTrue(clean_settings({'twitcasting_svp_enabled': True})['twitcasting_svp_enabled'])
        self.assertFalse(clean_settings({'twitcasting_svp_enabled': 'yes'})['twitcasting_svp_enabled'])
        stream = parse_stream_payload('some_user', live_payload())
        args_svp = mpv_args('mpv.exe', r'\\.\pipe\mpvpipe', stream, svp_enabled=True)
        self.assertIn('--input-ipc-server=\\\\.\\pipe\\mpvpipe', args_svp)
        self.assertIn('--hr-seek-framedrop=no', args_svp)
