import json
import ctypes
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

from nicoview.desktop import toast_xml
from nicoview import kick
from nicoview.kick import (AssSubtitleWriter, KickClient, KickError,
                           KickLoginRequired, clean_kick_cookies,
                           filter_streams, has_kick_session, mpc_be_args,
                           normalize_stream, parse_chat_message, parse_slug)
from nicoview.settings import clean_settings


def channel(**overrides):
    data = {'id': 123, 'slug': 'someone', 'playback_url': 'https://example.com/live.m3u8',
            'chatroom': {'id': 456},
            'user': {'username': 'Someone', 'profile_pic': 'https://files.kick.com/a.png'},
            'livestream': {'session_title': 'Hello', 'viewer_count': 42,
                           'language': 'ja', 'is_live': True,
                           'categories': [{'name': 'Just Chatting'}],
                           'tags': [{'name': 'female'}],
                           'thumbnail': {'url': 'https://images.kick.com/t.jpg'}}}
    data.update(overrides)
    return data


class KickParseTests(unittest.TestCase):
    def test_slug_from_name_and_url(self):
        self.assertEqual(parse_slug('Someone'), 'someone')
        self.assertEqual(parse_slug('https://kick.com/SomeOne'), 'someone')
        self.assertEqual(parse_slug('https://example.com/someone'), '')
        self.assertEqual(parse_slug('https://kick.com/a/b'), '')
        self.assertEqual(parse_slug(''), '')

    def test_normalize_channel_payload(self):
        data = channel()
        stream = normalize_stream(data['livestream'], data)
        self.assertEqual(stream['slug'], 'someone')
        self.assertEqual(stream['channel_id'], 123)
        self.assertEqual(stream['chatroom_id'], 456)
        self.assertEqual(stream['viewers'], 42)
        self.assertEqual(stream['language'], 'ja')
        self.assertIn('female', stream['tags'])
        self.assertEqual(stream['thumbnail'], 'https://images.kick.com/t.jpg')
        self.assertTrue(stream['playback_url'].endswith('.m3u8'))

    def test_normalize_rejects_bad_urls(self):
        data = channel(playback_url='http://example.com/x.m3u8')
        stream = normalize_stream(data['livestream'], data)
        self.assertEqual(stream['playback_url'], '')

    def test_filter_language_gender_tag(self):
        stream = normalize_stream(channel()['livestream'], channel())
        self.assertEqual(filter_streams([stream], language='ja'), [stream])
        self.assertEqual(filter_streams([stream], language='en'), [])
        self.assertEqual(filter_streams([stream], gender='female'), [stream])
        self.assertEqual(filter_streams([stream], gender='male'), [])
        self.assertEqual(filter_streams([stream], query='some'), [stream])
        self.assertEqual(filter_streams([stream], tag='chatting'), [stream])

    def test_chat_message_emote(self):
        comment = parse_chat_message(
            {'content': 'hi [emote:1:KEKW]', 'sender': {'username': 'a'}})
        self.assertEqual(comment['text'], 'hi :KEKW:')
        self.assertIsNone(parse_chat_message({'content': ''}))



class KickAutoStartTests(unittest.TestCase):
    STREAMS = [{'slug': 'aa'}, {'slug': 'bb'}, {'slug': 'cc'}]

    def test_watch_targets_notify_and_auto_start_are_independent(self):
        # bb: notify off but auto-start on -> still watched.
        # cc: notify on, auto-start off -> watched. aa: both off -> not.
        targets = kick.kick_watch_targets(self.STREAMS, True, ['aa', 'bb'], ['bb'])
        self.assertEqual([s['slug'] for s in targets], ['bb', 'cc'])
        # Global notification off: only auto-start channels are watched.
        targets = kick.kick_watch_targets(self.STREAMS, False, [], ['cc'])
        self.assertEqual([s['slug'] for s in targets], ['cc'])

    def test_live_actions_decided_independently(self):
        self.assertEqual(kick.kick_live_actions('bb', True, ['bb'], ['bb']),
                         (False, True))
        self.assertEqual(kick.kick_live_actions('cc', False, [], ['cc']),
                         (False, True))
        self.assertEqual(kick.kick_live_actions('aa', True, [], []),
                         (True, False))
        self.assertEqual(kick.kick_live_actions('aa', True, ['aa'], []),
                         (False, False))

class KickSettingsTests(unittest.TestCase):
    def test_kick_settings_round_trip(self):
        values = clean_settings({
            'kick_mpc_be_path': 'C:/MPC-BE/mpc-be64.exe',
            'kick_notify': False,
            'kick_follow_disabled': ['Someone', 'bad slug', 'someone'],
            'kick_follow_auto_start': ['Auto', 'bad slug', 'auto'],
            'kick_auto_reload_subtitles': False,
            'kick_video_renderer': 'madvr',
            'kick_svp_mode': 'first',
            'kick_svp_filter': 'vapoursynth',
            'kick_svp_auto_start': False,
            'kick_svp_manager_path': 'C:/Program Files/SVP 4/SVPManager.exe',
            'kick_comments_enabled': False,
            'kick_comment_mode': 'bottom',
            'kick_comment_font': 'Yu Gothic UI',
            'kick_comment_size': 64,
            'kick_comment_duration': 9.5,
            'kick_comment_lanes': 16,
            'kick_comment_opacity': 80,
        })
        self.assertEqual(values['kick_mpc_be_path'], 'C:/MPC-BE/mpc-be64.exe')
        self.assertFalse(values['kick_notify'])
        self.assertEqual(values['kick_follow_disabled'], ['someone'])
        self.assertEqual(values['kick_follow_auto_start'], ['auto'])
        self.assertFalse(values['kick_auto_reload_subtitles'])
        self.assertEqual(values['kick_video_renderer'], 'madvr')
        self.assertEqual(values['kick_svp_mode'], 'first')
        self.assertEqual(values['kick_svp_filter'], 'vapoursynth')
        self.assertFalse(values['kick_svp_auto_start'])
        self.assertFalse(values['kick_comments_enabled'])
        self.assertEqual(values['kick_comment_mode'], 'bottom')
        self.assertEqual(values['kick_comment_font'], 'Yu Gothic UI')
        self.assertEqual(values['kick_comment_size'], 64)
        self.assertEqual(values['kick_comment_duration'], 9.5)
        self.assertEqual(values['kick_comment_lanes'], 16)
        self.assertEqual(values['kick_comment_opacity'], 80)

    def test_kick_settings_reject_invalid_values_and_clamp_bounds(self):
        values = clean_settings({
            'kick_video_renderer': 'unknown',
            'kick_svp_mode': 'invalid',
            'kick_svp_filter': 'other',
            'kick_comment_mode': 'diagonal',
            'kick_comment_font': 'Bad,Font',
            'kick_comment_size': 999,
            'kick_comment_duration': 0.1,
            'kick_comment_lanes': 99,
            'kick_comment_opacity': -5,
        })
        self.assertEqual(values['kick_video_renderer'], 'madvr')
        self.assertEqual(values['kick_svp_mode'], 'keep')
        self.assertEqual(values['kick_svp_filter'], 'vapoursynth')
        self.assertEqual(values['kick_comment_mode'], 'flow')
        self.assertEqual(values['kick_comment_font'], 'Meiryo')
        self.assertEqual(values['kick_comment_size'], 120)
        self.assertEqual(values['kick_comment_duration'], 2.0)
        self.assertEqual(values['kick_comment_lanes'], 24)
        self.assertEqual(values['kick_comment_opacity'], 10)


class KickCookieTests(unittest.TestCase):
    def test_clean_cookies_whitelist(self):
        cookies = clean_kick_cookies([
            {'name': 'session_token', 'value': 'abc', 'domain': '.kick.com',
             'expires': -1},
            {'name': 'tracker', 'value': 'x', 'domain': '.kick.com', 'expires': -1},
            {'name': 'session_token', 'value': 'abc', 'domain': '.example.com',
             'expires': -1},
        ])
        self.assertEqual([c['name'] for c in cookies], ['session_token'])
        self.assertTrue(has_kick_session(cookies))
        self.assertFalse(has_kick_session([]))

    def test_anonymous_cookies_are_not_a_login(self):
        anonymous = [{'name': name, 'value': 'v', 'domain': 'kick.com', 'expires': -1}
                     for name in ('kick_session', 'XSRF-TOKEN')]
        self.assertFalse(has_kick_session(anonymous))


class FakeResponse:
    def __init__(self, status, data):
        self.status_code = status
        self.data = data

    def json(self):
        return self.data


class FakeHttp:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, headers=None, **_):
        self.calls.append((url + ('?' + '&'.join(f'{k}={v}' for k, v in params.items()) if params else ''), headers))
        return self.responses.pop(0)

    def close(self):
        pass


LOGGED_IN = [{'name': 'session_token', 'value': '123%7CAbC', 'domain': 'kick.com'},
             {'name': 'XSRF-TOKEN', 'value': 'x%3Dy', 'domain': 'kick.com'},
             {'name': 'kick_session', 'value': 's', 'domain': 'kick.com'}]


class KickAuthTests(unittest.TestCase):
    def test_authenticated_requests_use_bearer_session_token(self):
        http = FakeHttp(FakeResponse(200, [channel()]))
        KickClient(LOGGED_IN, session=http).followed()
        url, headers = http.calls[0]
        self.assertTrue(url.endswith('/api/v2/channels/followed'))
        self.assertEqual(headers['Authorization'], 'Bearer 123|AbC')
        self.assertEqual(headers['X-XSRF-TOKEN'], 'x=y')
        self.assertEqual(headers['Origin'], 'https://kick.com')
        self.assertIn('session_token=123%7CAbC', headers['Cookie'])

    def test_public_requests_send_no_credentials(self):
        http = FakeHttp(FakeResponse(200, channel()))
        KickClient(LOGGED_IN, session=http).channel('someone')
        headers = http.calls[0][1]
        self.assertNotIn('Authorization', headers)
        self.assertNotIn('Cookie', headers)

    def test_401_is_login_required_but_403_is_not(self):
        with self.assertRaises(KickLoginRequired):
            KickClient(LOGGED_IN, session=FakeHttp(FakeResponse(401, {}))).followed()
        with self.assertRaises(KickError) as caught:
            KickClient(LOGGED_IN, session=FakeHttp(FakeResponse(403, {}))).followed()
        self.assertNotIsInstance(caught.exception, KickLoginRequired)
        with self.assertRaises(KickLoginRequired):
            KickClient([], session=FakeHttp()).followed()

    def test_followed_reads_flat_pages_until_cursor_ends(self):
        def entry(slug, live, viewers):
            return {'channel_id': len(slug), 'is_live': live, 'channel_slug': slug,
                    'user_username': slug.title(), 'viewer_count': viewers,
                    'session_title': 't-' + slug, 'category_name': 'Just Chatting',
                    'profile_picture': 'https://files.kick.com/p.png'}
        http = FakeHttp(
            FakeResponse(200, {'nextCursor': 2, 'channels': [entry('aa', True, 5), entry('bbb', True, 50)]}),
            FakeResponse(200, {'nextCursor': 4, 'channels': [entry('cccc', False, 0), entry('aa', True, 5)]}),
            FakeResponse(200, {'nextCursor': None, 'channels': [entry('ddddd', False, 0)]}))
        streams = KickClient(LOGGED_IN, session=http).followed()
        self.assertEqual([s['slug'] for s in streams], ['bbb', 'aa', 'cccc', 'ddddd'])
        self.assertEqual(len(http.calls), 3)
        first = streams[0]
        self.assertEqual((first['author'], first['title'], first['viewers'], first['category'],
                          first['channel_id'], first['icon']),
                         ('Bbb', 't-bbb', 50, 'Just Chatting', 3, 'https://files.kick.com/p.png'))
        self.assertTrue(first['is_live'])
        self.assertFalse(streams[2]['is_live'])

    def test_followed_stops_on_non_advancing_cursor(self):
        page = {'nextCursor': 0, 'channels': [{'channel_slug': 'aa', 'is_live': False}]}
        http = FakeHttp(FakeResponse(200, page), FakeResponse(200, page))
        self.assertEqual(len(KickClient(LOGGED_IN, session=http).followed()), 1)
        self.assertEqual(len(http.calls), 1)

    def test_popular_reads_nested_livestreams_sorted_by_viewers(self):
        def live(slug, viewers):
            return {'id': 'x', 'title': 'T ' + slug, 'viewer_count': viewers,
                    'thumbnail': {'src': 'https://images.kick.com/t.jpg'},
                    'channel': {'id': 7, 'slug': slug, 'username': slug.upper(),
                                'profile_pic': 'https://files.kick.com/p.png'},
                    'category': {'name': 'Slots'}, 'language': 'en'}
        http = FakeHttp(FakeResponse(200, {'data': {'livestreams': [live('aa', 1), live('bb', 9)],
                                                    'pagination': {}}}))
        streams = KickClient(session=http).popular()
        url, _ = http.calls[0]
        self.assertTrue(url.startswith('https://web.kick.com/api/v1/livestreams'))
        self.assertEqual([s['slug'] for s in streams], ['bb', 'aa'])
        self.assertEqual((streams[0]['author'], streams[0]['category'], streams[0]['icon']),
                         ('BB', 'Slots', 'https://files.kick.com/p.png'))
        with self.assertRaises(KickError):
            KickClient(session=FakeHttp(FakeResponse(200, {'data': {}}))).popular()

    def test_current_user_reads_body_not_status(self):
        user = KickClient(LOGGED_IN, session=FakeHttp(
            FakeResponse(200, {'id': 9, 'username': 'me'}))).current_user()
        self.assertEqual(user, {'id': 9, 'username': 'me'})
        # Kick answers an anonymous /api/v1/user with 200 and {}.
        self.assertIsNone(KickClient(LOGGED_IN, session=FakeHttp(
            FakeResponse(200, {}))).current_user())
        self.assertIsNone(KickClient(LOGGED_IN, session=FakeHttp(
            FakeResponse(401, {}))).current_user())
        http = FakeHttp()
        self.assertIsNone(KickClient([], session=http).current_user())
        self.assertEqual(http.calls, [])
        with self.assertRaises(KickError):
            KickClient(LOGGED_IN, session=FakeHttp(FakeResponse(403, {}))).current_user()


class KickPlayerTests(unittest.TestCase):
    def test_mpc_args_new_instance_with_subtitle(self):
        args = mpc_be_args('mpc-be64.exe', 'https://example.com/live.m3u8', 'c.ass')
        self.assertEqual(args[:2], ['mpc-be64.exe', 'https://example.com/live.m3u8'])
        self.assertIn('/new', args)
        self.assertIn('/sub', args)

    def test_ass_flow_and_bottom(self):
        with tempfile.TemporaryDirectory() as directory:
            writer = AssSubtitleWriter(Path(directory) / 'c.ass')
            writer.add({'text': 'hello {x}'})
            text = writer.path.read_text(encoding='utf-8-sig')
            self.assertIn('\\move(', text)
            self.assertIn('hello ｛x｝', text)
            bottom = AssSubtitleWriter(Path(directory) / 'b.ass', flow=False)
            bottom.add({'text': 'hi'})
            self.assertIn('Bottom', bottom.path.read_text(encoding='utf-8-sig'))

    def test_toast_launch_protocol(self):
        xml = toast_xml('title', 'body', launch='nicoview://kick/someone')
        self.assertIn('launch="nicoview://kick/someone"', xml)
        self.assertIn('activationType="protocol"', xml)
        self.assertNotIn('launch=', toast_xml('title', 'body'))



class KickSpecTests(unittest.TestCase):
    def test_realtime_credentials_from_connection_response(self):
        data = {'data': {'connections': [{'credentials': {'app_key': '34bf7a0ff419a2a775b9',
                                                          'cluster': 'us2'},
                                          'provider': 'pusher'}], 'mode': 'websocket'},
                'message': 'success'}
        self.assertEqual(kick.parse_pusher_connection(data),
                         {'key': '34bf7a0ff419a2a775b9', 'cluster': 'us2'})
        other = {'data': {'connections': [{'provider': 'centrifugo', 'credentials': {'url': 'x'}}]}}
        self.assertIsNone(kick.parse_pusher_connection(other))
        bad = {'data': {'connections': [{'provider': 'pusher',
                                         'credentials': {'app_key': 'x"; rm', 'cluster': 'us2'}}]}}
        self.assertIsNone(kick.parse_pusher_connection(bad))

    def test_connection_request_declares_accepted_providers(self):
        sent = {}

        class Http:
            def post(self, url, json=None, headers=None, timeout=None):
                sent.update(url=url, body=json)
                return FakeResponse(200, {'data': {'connections': [
                    {'provider': 'pusher', 'credentials': {'app_key': 'abcdef0123', 'cluster': 'us2'}}]}})
        client = KickClient(session=Http())
        self.assertEqual(kick.pusher_connection(client, 668)['key'], 'abcdef0123')
        self.assertTrue(sent['url'].endswith('/realtime/channels/668/chat/connection'))
        self.assertEqual(sent['body']['capabilities'], {'accepted_providers': [{'provider': 'pusher'}]})
        kick.pusher_connection(client)
        self.assertTrue(sent['url'].endswith('/api/v1/realtime/connection'))

    def test_best_variant_is_highest_bandwidth(self):
        master = '\n'.join([
            '#EXTM3U',
            '#EXT-X-STREAM-INF:BANDWIDTH=3422999,RESOLUTION=1280x720',
            '720p/playlist.m3u8',
            '#EXT-X-STREAM-INF:BANDWIDTH=8227286,RESOLUTION=1920x1080',
            'https://cdn.example.com/1080/playlist.m3u8',
            '#EXT-X-STREAM-INF:BANDWIDTH=230000,RESOLUTION=284x160',
            '160p/playlist.m3u8'])

        class Http:
            def __init__(self, status, text):
                self.status, self.text = status, text

            def get(self, url, **_):
                return SimpleNamespace(status_code=self.status, text=self.text)
        url = 'https://stream.example.com/hls/master.m3u8'
        self.assertEqual(kick.best_variant_url(url, Http(200, master)),
                         'https://cdn.example.com/1080/playlist.m3u8')
        self.assertEqual(kick.best_variant_url(url, Http(200, master.replace(
            'https://cdn.example.com/1080/playlist.m3u8', 'hd/playlist.m3u8'))),
            'https://stream.example.com/hls/hd/playlist.m3u8')
        self.assertEqual(kick.best_variant_url(url, Http(403, '')), url)

    def test_mpc_be_beside_the_app_wins_and_mpc_hc_is_never_used(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hc = root / 'pf' / 'MPC-HC' / 'mpc-hc64.exe'
            hc.parent.mkdir(parents=True)
            hc.write_bytes(b'')
            env = {'ProgramFiles': str(root / 'pf'), 'ProgramFiles(x86)': str(root / 'pf86')}
            with patch.dict(os.environ, env), patch.object(kick, '_bundled_roots', return_value=[root]):
                self.assertEqual(kick.find_mpc_be(), '')
                bundled = root / 'MPC-BE' / 'mpc-be64.exe'
                bundled.parent.mkdir()
                bundled.write_bytes(b'')
                installed = root / 'pf' / 'MPC-BE x64' / 'mpc-be64.exe'
                installed.parent.mkdir(parents=True)
                installed.write_bytes(b'')
                self.assertEqual(kick.find_mpc_be(), str(bundled))


class KickMpcAndDialogTests(unittest.TestCase):
    def test_ass_custom_style_and_disabled_comments_skip_sub_and_chat(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            writer = AssSubtitleWriter(root / 'custom.ass', flow=True, duration=10.0,
                                       lanes=8, font='Yu Gothic,Bad', size=60, opacity=50)
            self.assertEqual(writer.font, 'Yu GothicBad')
            writer.add({'text': 'コメント'})
            text = writer.path.read_text(encoding='utf-8-sig')
            self.assertIn('Style: Flow,Yu GothicBad,60,&H80FFFFFF,', text)

            fake_mpc = root / 'mpc-be64.exe'
            fake_mpc.write_bytes(b'')
            stream = {'slug': 'someone', 'playback_url': 'https://example.com/live.m3u8',
                      'chatroom_id': 999, 'channel_id': 123}
            settings = clean_settings({'kick_comments_enabled': False,
                                       'kick_auto_reload_subtitles': False})
            launched = []

            class DummyProc:
                def poll(self):
                    return None

                def terminate(self):
                    pass

            def fake_popen(args, **kwargs):
                launched.append((args, kwargs))
                return DummyProc()

            with patch('nicoview.kick.subprocess.Popen', fake_popen), \
                 patch('nicoview.kick.configure_mpc_be', return_value=[]), \
                 patch('nicoview.kick.KickChat') as chat_cls:
                player = kick.KickPlayer(stream, str(fake_mpc), root, settings=settings)
                player.start()
                # The empty ASS file stays attached so comments can be
                # enabled / switched to ASS mid-playback; chat stays off.
                self.assertIn('/sub', launched[0][0])
                chat_cls.assert_not_called()
                player.stop()

    def test_svp_clean_environment_strips_python_vars_and_adds_mpv64(self):
        with tempfile.TemporaryDirectory() as directory:
            svp_dir = Path(directory) / 'SVP 4'
            mpv64 = svp_dir / 'mpv64'
            mpv64.mkdir(parents=True)
            mgr = svp_dir / 'SVPManager.exe'
            mgr.write_bytes(b'')
            with patch.dict(os.environ, {'PYTHONPATH': 'x', 'PYTHONHOME': 'y', 'PATH': 'C:\\Windows'}):
                env = kick.svp_clean_environment(str(mgr))
            self.assertNotIn('PYTHONPATH', env)
            self.assertNotIn('PYTHONHOME', env)
            self.assertTrue(env['PATH'].startswith(str(mpv64) + os.pathsep))

    @unittest.skipUnless(os.name == 'nt', 'Windows INI profile API required')
    def test_configure_mpc_be_ini_handles_madvr_and_first_stream_svp(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mpc = root / 'mpc-be64.exe'
            ini = root / 'mpc-be64.ini'
            mpc.write_bytes(b'')
            ini.write_text('[Settings]\r\n', encoding='utf-16')
            svp_dir = root / 'SVP 4'
            avsf = svp_dir / 'avsf'
            avsf.mkdir(parents=True)
            avs_ax = avsf / 'avisynth_filter_64.ax'
            vps_ax = avsf / 'vapoursynth_filter_64.ax'
            avs_ax.write_bytes(b'')
            vps_ax.write_bytes(b'')
            mgr = svp_dir / 'SVPManager.exe'
            mgr.write_bytes(b'')

            settings = clean_settings({
                'kick_mpc_be_path': str(mpc),
                'kick_svp_manager_path': str(mgr),
                'kick_auto_reload_subtitles': True,
                'kick_video_renderer': 'madvr',
                'kick_svp_mode': 'first',
                'kick_svp_filter': 'avisynth',
            })
            with patch.object(kick, 'is_madvr_registered', return_value=False), \
                 patch.object(kick, '_ensure_avsf_remote_control'):
                warnings = kick.configure_mpc_be(settings, str(mpc), is_first_stream=True)
            self.assertEqual(len(warnings), 1)
            state = kick.read_mpc_be_state(str(mpc))
            self.assertIsNone(state['video_renderer'])
            self.assertTrue(state['auto_reload_subtitles'])
            self.assertEqual(state['svp_filters'],
                             [{'name': 'AviSynth Filter', 'enabled': True,
                               'clsid': kick.AVISYNTH_FILTER_CLSID}])

            # Second concurrent stream disables the SVP filter; registered madVR sets VideoRenderer=7.
            with patch.object(kick, 'is_madvr_registered', return_value=True), \
                 patch.object(kick, '_ensure_avsf_remote_control'):
                warnings = kick.configure_mpc_be(settings, str(mpc), is_first_stream=False)
            self.assertEqual(warnings, [])
            state = kick.read_mpc_be_state(str(mpc))
            self.assertEqual(state['video_renderer'], kick.MPC_RENDERER_MADVR)
            self.assertEqual(state['svp_filters'],
                             [{'name': 'AviSynth Filter', 'enabled': False,
                               'clsid': kick.AVISYNTH_FILTER_CLSID}])

            # Switching to VapourSynth Filter enables VapourSynth and keeps AviSynth disabled.
            settings['kick_svp_filter'] = 'vapoursynth'
            with patch.object(kick, 'is_madvr_registered', return_value=True), \
                 patch.object(kick, '_ensure_avsf_remote_control'):
                kick.configure_mpc_be(settings, str(mpc), is_first_stream=True)
            state = kick.read_mpc_be_state(str(mpc))
            by_name = {f['name']: f['enabled'] for f in state['svp_filters']}
            self.assertEqual(by_name, {'AviSynth Filter': False, 'VapourSynth Filter': True})

    def test_settings_dialog_has_no_kick_tab_and_kick_dialog_saves_all(self):
        import tkinter as tk
        from nicoview.settings_ui import KickSettingsDialog, SettingsDialog
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk unavailable: {exc}')
        root.withdraw()
        self.addCleanup(root.destroy)

        general = SettingsDialog(root, {}, lambda v: None)
        general.withdraw()
        gen_nb = next(w for w in general.winfo_children() if w.winfo_class() == 'TNotebook')
        self.assertNotIn('Kick', [gen_nb.tab(t, 'text') for t in gen_nb.tabs()])
        general.destroy()

        saved = []
        dialog = KickSettingsDialog(root, {}, saved.append)
        dialog.withdraw()
        notebook = next(w for w in dialog.winfo_children() if w.winfo_class() == 'TNotebook')
        tabs = [notebook.tab(t, 'text') for t in notebook.tabs()]
        self.assertEqual(tabs, ['プレイヤー・madVR・SVP', 'コメント・NG', '通知・一覧'])
        dialog.variables['kick_video_renderer'].set('madVR（高画質レンダラー）')
        dialog.variables['kick_svp_mode'].set('最初の 1 本だけ SVP を使う（推奨）')
        dialog.variables['kick_svp_filter'].set('VapourSynth Filter（RIFE AI対応）')
        dialog.variables['kick_fullscreen'].set(True)
        dialog.variables['kick_monitor'].set(2)
        dialog.variables['kick_comment_mode'].set('画面下に表示')
        dialog.variables['kick_comment_size'].set(52)
        dialog.variables['kick_comment_outline'].set(5)
        dialog.variables['kick_comment_show_author'].set(True)
        dialog.variables['kick_comment_show_emotes'].set(False)
        dialog.variables['kick_default_language'].set('ja')
        dialog.texts['kick_ng_words'].insert('1.0', 'spam\nspam\n')
        dialog.texts['kick_ng_users'].insert('1.0', 'TrollUser\n')
        dialog.save()
        self.assertEqual(saved[0]['kick_video_renderer'], 'madvr')
        self.assertEqual(saved[0]['kick_svp_mode'], 'first')
        self.assertEqual(saved[0]['kick_svp_filter'], 'vapoursynth')
        self.assertTrue(saved[0]['kick_fullscreen'])
        self.assertEqual(saved[0]['kick_monitor'], 2)
        self.assertEqual(saved[0]['kick_comment_mode'], 'bottom')
        self.assertEqual(saved[0]['kick_comment_size'], 52)
        self.assertEqual(saved[0]['kick_comment_outline'], 5)
        self.assertTrue(saved[0]['kick_comment_show_author'])
        self.assertFalse(saved[0]['kick_comment_show_emotes'])
        self.assertNotIn('kick_popular_refresh_minutes', saved[0])
        self.assertEqual(saved[0]['kick_default_language'], 'ja')
        self.assertEqual(saved[0]['kick_ng_words'], ['spam'])
        self.assertEqual(saved[0]['kick_ng_users'], ['TrollUser'])

    def test_kick_player_args_and_comment_filters(self):
        args = mpc_be_args('mpc-be64.exe', 'https://example.com/live.m3u8', 'c.ass',
                           fullscreen=True, monitor=2)
        self.assertIn('/fullscreen', args)
        self.assertEqual(args[args.index('/monitor') + 1], '2')
        with tempfile.TemporaryDirectory() as directory:
            settings = clean_settings({
                'ng_words': ['sharedbad'],
                'kick_ng_words': ['kickbad'],
                'kick_ng_users': ['BadUser'],
                'kick_use_shared_ng_words': True,
                'kick_comment_show_author': True,
                'kick_comment_show_emotes': False,
                'kick_comment_outline': 5,
            })
            player = kick.KickPlayer({'slug': 'x', 'playback_url': 'https://example.com/a.m3u8'},
                                     'mpc-be64.exe', directory, settings=settings)
            self.assertEqual(player._format_comment({'author': 'baduser', 'text': 'hi'}), '')
            self.assertEqual(player._format_comment({'author': 'ok', 'text': 'say sharedbad'}), '')
            self.assertEqual(player._format_comment({'author': 'ok', 'text': 'say kickbad'}), '')
            self.assertEqual(player._format_comment({'author': 'ok', 'text': ':KEKW:'}), '')
            self.assertEqual(player._format_comment({'author': 'ok', 'text': 'hello :KEKW:'}), 'ok: hello')
            player.subtitle.add('test')
            self.assertIn(',1,5,0,7,', player.subtitle.path.read_text(encoding='utf-8-sig'))

    def test_overlay_engine_never_cuts_off_and_avoids_lane_collision(self):
        from nicoview.kick_overlay import CommentOverlayEngine
        engine = CommentOverlayEngine(flow=True, duration=8.0, lanes=10, size=44)
        self.assertTrue(engine.add('最初のコメント', 1920, 1080, now=10.0))
        self.assertTrue(engine.add('次のコメント', 1920, 1080, now=10.2))
        f1 = engine.frame(1920, 1080, now=10.5)
        self.assertEqual(len(f1), 2)
        # Second comment placed in a different lane so it does not overlap the first.
        self.assertNotEqual(round(f1[0]['y']), round(f1[1]['y']))
        # Adding many more comments speeds up smoothly without cutting off existing ones mid-screen.
        for i in range(15):
            engine.add(f'コメント{i}', 1920, 1080, now=11.0 + i * 0.05)
        f2 = engine.frame(1920, 1080, now=11.8)
        self.assertTrue(any(item['text'] == '最初のコメント' for item in f2))
        # After full duration, first comment exits off-screen cleanly.
        f3 = engine.frame(1920, 1080, now=25.0)
        self.assertEqual(f3, [])

        # Bottom mode centers comments from bottom upward.
        bottom = CommentOverlayEngine(flow=False, duration=5.0, lanes=6, size=40)
        bottom.add('下のコメント1', 1280, 720, now=1.0)
        bottom.add('下のコメント2', 1280, 720, now=1.1)
        bf = bottom.frame(1280, 720, now=1.5)
        self.assertEqual(len(bf), 2)
        self.assertTrue(all(item['center'] for item in bf))
        self.assertLess(bf[1]['y'], bf[0]['y'])

        # Comment receive delay holds comments until delay seconds have elapsed.
        delayed = CommentOverlayEngine(flow=True, duration=6.0, lanes=8, size=44, delay=3.5)
        delayed.add('遅延コメント', 1920, 1080, now=10.0)
        self.assertEqual(delayed.frame(1920, 1080, now=12.0), [])
        df = delayed.frame(1920, 1080, now=13.5)
        self.assertEqual([item['text'] for item in df], ['遅延コメント'])
        self.assertAlmostEqual(df[0]['size'], 44.0)

    def test_search_camelcase_live_icon_and_popular_language_param(self):
        search_payload = {'channels': [
            {'id': 10, 'slug': 'off', 'isLive': False, 'is_banned': False,
             'user': {'username': 'Off', 'profilePic': 'https://files.kick.com/off.webp'}},
            {'id': 20, 'slug': 'banned', 'isLive': True, 'is_banned': True,
             'user': {'username': 'Ban', 'profilePic': 'https://files.kick.com/ban.webp'}},
            {'id': 30, 'slug': 'liveone', 'isLive': True, 'is_banned': False,
             'recentCategories': [{'name': 'IRL'}],
             'user': {'username': 'LiveOne', 'profilePic': 'https://files.kick.com/live.webp'}},
        ], 'livestreams': {'tags': []}}
        http = FakeHttp(FakeResponse(200, search_payload),
                        FakeResponse(200, {'data': {'livestreams': []}}))
        client = KickClient(session=http)
        results = client.search('live')
        self.assertEqual([r['slug'] for r in results], ['liveone', 'off'])
        self.assertTrue(results[0]['is_live'])
        self.assertFalse(results[1]['is_live'])
        self.assertEqual(results[0]['icon'], 'https://files.kick.com/live.webp')
        self.assertEqual(results[0]['category'], 'IRL')

        client.popular(limit=50, language='ja')
        self.assertIn('language=ja', http.calls[1][0])

    def test_live_watcher_handles_stop_stream_broadcast_and_second_stream(self):
        packets = [
            json.dumps({'event': 'App\\Events\\StreamerIsLive', 'channel': 'channel.42',
                        'data': json.dumps({'livestream': {'id': 1001, 'session_title': '1枠目'}})}),
            json.dumps({'event': 'App\\Events\\StopStreamBroadcast', 'channel': 'channel.42',
                        'data': '{}'}),
            json.dumps({'event': 'App\\Events\\StreamerIsLive', 'channel': 'channel.42',
                        'data': json.dumps({'livestream': {'id': 1002, 'session_title': '2枠目'}})}),
        ]
        live_events = []
        offline_events = []
        watcher = kick.KickLiveWatcher(
            [{'slug': 'alice', 'channel_id': 42, 'is_live': False, 'title': 'alice'}],
            live_events.append, on_offline=offline_events.append)

        class FakeSocket:
            def __init__(self):
                self.sent = []

            def settimeout(self, _t):
                pass

            def send(self, msg):
                self.sent.append(msg)

            def recv(self):
                if packets:
                    return packets.pop(0)
                watcher.stop()
                return ''

            def close(self):
                pass

        with patch.object(kick, 'pusher_connection', return_value={'key': 'abcdef01', 'cluster': 'us2'}), \
             patch('nicoview.kick.websocket.create_connection', return_value=FakeSocket()):
            watcher._session()

        self.assertEqual([e['live_id'] for e in live_events], ['1001', '1002'])
        self.assertEqual([e['title'] for e in live_events], ['1枠目', '2枠目'])
        self.assertEqual(offline_events, ['alice'])

    def test_live_watcher_reports_reconnects_but_not_the_first_connection(self):
        reconnects = []
        watcher = kick.KickLiveWatcher(
            [{'slug': 'alice', 'channel_id': 42, 'is_live': False, 'title': 'alice'}],
            lambda _s: None, on_reconnect=lambda: reconnects.append(1))

        class FakeSocket:
            def settimeout(self, _t):
                pass

            def send(self, _msg):
                pass

            def recv(self):
                raise kick.websocket.WebSocketConnectionClosedException()

            def close(self):
                pass

        with patch.object(kick, 'pusher_connection', return_value={'key': 'abcdef01', 'cluster': 'us2'}), \
             patch('nicoview.kick.websocket.create_connection', side_effect=lambda *a, **k: FakeSocket()):
            for _ in range(3):
                try:
                    watcher._session()
                except Exception:
                    pass
        self.assertEqual(len(reconnects), 2)


    def test_malformed_payloads_do_not_crash(self):
        # Invalid port in a thumbnail/playback URL must be rejected, not raise.
        stream = normalize_stream({'slug': 'aa', 'thumbnail': 'https://kick.com:bad/t.jpg',
                                   'channel': {'slug': 'aa',
                                               'playback_url': 'https://kick.com:99999/x.m3u8'}})
        self.assertEqual(stream['thumbnail'], '')
        self.assertEqual(stream['playback_url'], '')
        # Search payload with a list under "data" must not raise.
        http = FakeHttp(FakeResponse(200, {'data': [{'slug': 'aa'}]}))
        self.assertEqual(KickClient(session=http).search('aa'), [])
        # ASS timestamps round across the minute boundary.
        self.assertEqual(AssSubtitleWriter._stamp(59.999), '0:01:00.00')
        self.assertEqual(AssSubtitleWriter._stamp(3599.999), '1:00:00.00')

    def test_followed_string_cursor_and_duplicate_page(self):
        def entry(slug):
            return {'channel_slug': slug, 'is_live': False}
        http = FakeHttp(
            FakeResponse(200, {'nextCursor': '2', 'channels': [entry('aa')]}),
            FakeResponse(200, {'nextCursor': 4, 'channels': [entry('aa')]}),
            FakeResponse(200, {'nextCursor': None, 'channels': [entry('bb')]}))
        streams = KickClient(LOGGED_IN, session=http).followed()
        self.assertEqual([s['slug'] for s in streams], ['aa', 'bb'])
        self.assertEqual(len(http.calls), 3)

    def test_best_variant_skips_comment_lines(self):
        master = '\n'.join([
            '#EXTM3U',
            '#EXT-X-STREAM-INF:BANDWIDTH=1000',
            '# a comment between the tag and its URI',
            '',
            'low/playlist.m3u8',
            '#EXT-X-STREAM-INF:RESOLUTION=1920x1080',
            'hd/playlist.m3u8'])

        class Http:
            def get(self, url, **_):
                return SimpleNamespace(status_code=200, text=master)
        self.assertEqual(
            kick.best_variant_url('https://stream.example.com/hls/master.m3u8', Http()),
            'https://stream.example.com/hls/low/playlist.m3u8')


if __name__ == '__main__':
    unittest.main()


class FakeProc:
    def __init__(self, code=None):
        self.code = code
        self.terminated = False

    def poll(self):
        return self.code

    def terminate(self):
        self.terminated = True
        self.code = 1 if self.code is None else self.code

    def wait(self, timeout=None):
        return self.code


class KickPlayerGuardTests(unittest.TestCase):
    """Auto recover and end-of-stream detection, driven without threads."""

    def make(self, playlist=(), channel=(), settings=None):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.events = []
        stream = {'slug': 'someone', 'author': 'Someone', 'playback_url': 'https://cdn/old.m3u8',
                  'title': 'old', 'chatroom_id': 0}
        player = kick.KickPlayer(stream, __file__, self.temp.name,
                            on_event=lambda kind, data=None: self.events.append(kind),
                            settings=dict({'kick_comments_enabled': False}, **(settings or {})))
        player.CHECK_SECONDS = 0
        player.OFFLINE_GRACE = 0
        player.proc = FakeProc()
        self.launched = []

        def launch(url):
            self.launched.append(url)
            player.proc = FakeProc()
        player._launch = launch
        script = list(playlist)

        def status(url, session=None):
            if not script:
                player._stopping.set()
                return 0, None
            return script.pop(0)
        channels = list(channel)
        player._channel = lambda: channels.pop(0) if channels else None
        patcher = patch.object(kick, 'playlist_status', side_effect=status)
        patcher.start()
        self.addCleanup(patcher.stop)
        variant = patch.object(kick, 'best_variant_url', side_effect=lambda url, *_: url + '#best')
        variant.start()
        self.addCleanup(variant.stop)
        return player

    LIVE = {'is_live': True, 'playback_url': 'https://cdn/new.m3u8', 'title': 'new'}
    OFFLINE = {'is_live': False, 'playback_url': ''}

    def test_stalled_playlist_reopens_mpc_be_on_a_fresh_url(self):
        player = self.make(playlist=[(200, '1'), (200, '1'), (200, '1'), (200, '1')],
                           channel=[self.LIVE])
        old = player.proc
        player._guard_loop()
        self.assertTrue(old.terminated)
        self.assertEqual(self.launched, ['https://cdn/new.m3u8#best'])
        self.assertEqual(self.events, ['reconnecting', 'recovered'])
        self.assertEqual(player.stream['title'], 'new')
        self.assertEqual(player.state, 'playing')

    def test_advancing_playlist_does_nothing(self):
        player = self.make(playlist=[(200, str(n)) for n in range(6)])
        player._guard_loop()
        self.assertEqual((self.launched, self.events), ([], []))

    def test_failed_playlist_and_offline_channel_ends_and_closes_mpc_be(self):
        player = self.make(playlist=[(404, None)], channel=[self.OFFLINE])
        proc = player.proc
        player._guard_loop()
        self.assertEqual(self.events, ['ended'])
        self.assertEqual(player.state, 'ended')
        self.assertTrue(proc.terminated)
        self.assertFalse(player.running)

    def test_end_can_leave_mpc_be_open(self):
        player = self.make(playlist=[(404, None)], channel=[self.OFFLINE],
                           settings={'kick_close_on_end': False})
        player._guard_loop()
        self.assertEqual(self.events, ['ended'])
        self.assertFalse(player.proc.terminated)

    def test_network_trouble_is_not_treated_as_a_stall(self):
        player = self.make(playlist=[(0, None)] * 5)
        player._guard_loop()
        self.assertEqual(self.events, [])

    def test_user_closing_mpc_be_is_not_reopened(self):
        player = self.make(playlist=[(200, '1')])
        player.proc = FakeProc(code=0)
        player._guard_loop()
        self.assertEqual((self.launched, self.events), ([], []))

    def test_crashed_mpc_be_is_reopened_while_live(self):
        player = self.make(playlist=[], channel=[self.LIVE])
        player.proc = FakeProc(code=3)
        player._guard_loop()
        self.assertEqual(self.launched, ['https://cdn/new.m3u8#best'])
        self.assertEqual(self.events, ['reconnecting', 'recovered'])

    def test_offline_push_is_confirmed_before_ending(self):
        player = self.make(playlist=[(200, '1'), (200, '2')], channel=[self.LIVE])
        player._on_live(False)  # a short encoder drop: channel still live
        player._guard_loop()
        self.assertEqual(self.events, ['live'])
        player = self.make(playlist=[(200, '1')], channel=[self.OFFLINE])
        player._on_live(False)
        player._guard_loop()
        self.assertEqual(self.events, ['live', 'ended'])

    def test_recovery_gives_up_after_too_many_restarts(self):
        player = self.make(playlist=[(404, None)] * 3, channel=[self.LIVE] * 3)
        player.MAX_RESTARTS = 2
        player._guard_loop()
        self.assertEqual(self.events, ['reconnecting', 'recovered',
                                       'reconnecting', 'recovered', 'failed'])

    def test_auto_recover_off_leaves_a_stalled_stream_alone(self):
        player = self.make(playlist=[(404, None), (404, None)], channel=[self.LIVE, self.LIVE],
                           settings={'kick_auto_recover': False})
        player._guard_loop()
        self.assertEqual((self.launched, self.events), ([], []))

    def test_running_stays_true_while_reconnecting(self):
        player = self.make()
        player.proc = FakeProc(code=1)
        player.state = 'reconnecting'
        self.assertTrue(player.running)
        player.stop()
        self.assertFalse(player.running)

    def test_frozen_mpc_be_is_reopened_even_while_the_playlist_advances(self):
        player = self.make(playlist=[(200, str(n)) for n in range(6)], channel=[self.LIVE])
        with patch.object(kick, 'mpc_be_status', return_value=('playing', '0:01')):
            player._guard_loop()
        self.assertEqual(self.launched, ['https://cdn/new.m3u8#best'])
        self.assertEqual(self.events, ['reconnecting', 'recovered'])

    def test_stopped_mpc_be_is_reopened_while_the_channel_is_live(self):
        player = self.make(playlist=[(200, '1')], channel=[self.LIVE])
        with patch.object(kick, 'mpc_be_status', return_value=('stopped', '')):
            player._guard_loop()
        self.assertEqual(self.launched, ['https://cdn/new.m3u8#best'])
        self.assertEqual(self.events[:2], ['reconnecting', 'recovered'])

    def test_progressing_mpc_be_is_left_alone(self):
        player = self.make(playlist=[(200, str(n)) for n in range(6)])
        stamps = iter(['0:0%d' % n for n in range(1, 7)])
        with patch.object(kick, 'mpc_be_status', side_effect=lambda pid: ('playing', next(stamps))):
            player._guard_loop()
        self.assertEqual((self.launched, self.events), ([], []))

    def test_paused_mpc_be_is_never_reopened(self):
        player = self.make(playlist=[(404, None)] * 3, channel=[self.LIVE] * 3)
        calls = []

        def paused(pid):
            calls.append(1)
            if len(calls) >= 5:
                player._stopping.set()
            return 'paused', '0:05'
        with patch.object(kick, 'mpc_be_status', side_effect=paused):
            player._guard_loop()
        self.assertEqual((self.launched, self.events), ([], []))

    def test_parse_mpc_be_status(self):
        self.assertEqual(kick.parse_mpc_be_status(['Playing', '00:12 / 01:00']), ('playing', '00:12'))
        self.assertEqual(kick.parse_mpc_be_status(['Paused', '0:12']), ('paused', '0:12'))
        self.assertEqual(kick.parse_mpc_be_status(['一時停止']), ('paused', ''))
        self.assertEqual(kick.parse_mpc_be_status(['Stopped']), ('stopped', ''))
        self.assertEqual(kick.parse_mpc_be_status(['1:23']), ('playing', '1:23'))
        self.assertEqual(kick.parse_mpc_be_status([]), ('unknown', ''))
        self.assertEqual(kick.mpc_be_status(0), ('unknown', ''))

    def test_watch_targets_ignore_slug_case(self):
        streams = [{'slug': 'MixedCase', 'channel_id': 1}, {'slug': 'other', 'channel_id': 2}]
        self.assertEqual([s['slug'] for s in kick.kick_watch_targets(streams, False, [], ['mixedcase'])],
                         ['MixedCase'])

    def test_live_watcher_reconnects_when_a_ping_goes_unanswered(self):
        watcher = kick.KickLiveWatcher(
            [{'slug': 'alice', 'channel_id': 42, 'is_live': False, 'title': 'alice'}], lambda _s: None)
        sent = []

        class DeadSocket:
            def settimeout(self, _t):
                pass

            def send(self, msg):
                sent.append(json.loads(msg)['event'])

            def recv(self):
                raise kick.websocket.WebSocketTimeoutException()

            def close(self):
                pass
        with patch.object(kick, 'pusher_connection', return_value={'key': 'abcdef01', 'cluster': 'us2'}), \
             patch('nicoview.kick.websocket.create_connection', return_value=DeadSocket()):
            self.assertTrue(watcher._session())
        self.assertEqual(sent.count('pusher:ping'), 1)

    def test_playlist_status_reads_media_sequence(self):
        class Http:
            def __init__(self, status, text):
                self.status, self.text = status, text

            def get(self, url, **_):
                return SimpleNamespace(status_code=self.status, text=self.text)
        patch.stopall()
        self.assertEqual(kick.playlist_status('u', Http(200, '#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:42\n')),
                         (200, '42'))
        self.assertEqual(kick.playlist_status('u', Http(403, '')), (403, None))


def solid_png(width, height, rgb):
    import struct
    import zlib
    raw = b''.join(b'\x00' + bytes(rgb) * width for _ in range(height))

    def chunk(kind, data):
        return (struct.pack('>I', len(data)) + kind + data
                + struct.pack('>I', zlib.crc32(kind + data) & 0xFFFFFFFF))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


class KickEmoteTests(unittest.TestCase):
    def test_split_emotes(self):
        from nicoview.kick_overlay import split_emotes
        self.assertEqual(split_emotes('hi [emote:37226:KEKW] lol [emote:1:x]'),
                         [('text', 'hi '), ('emote', '37226', 'KEKW'), ('text', ' lol '),
                          ('emote', '1', 'x')])
        self.assertEqual(split_emotes('plain'), [('text', 'plain')])
        self.assertEqual(split_emotes('[emote:abc:x]'), [('text', '[emote:abc:x]')])

    def test_chat_message_keeps_raw_tokens(self):
        comment = parse_chat_message({'content': 'hi [emote:1:KEKW]', 'sender': {'username': 'a'}})
        self.assertEqual(comment['raw'], 'hi [emote:1:KEKW]')

    def test_overlay_text_keeps_stamps_and_subtitles_get_names(self):
        with tempfile.TemporaryDirectory() as directory:
            player = kick.KickPlayer({'slug': 'x', 'playback_url': 'https://example.com/a.m3u8'},
                                     'mpc-be64.exe', directory, settings=clean_settings({}))
            comment = {'author': 'a', 'text': 'hi :KEKW:', 'raw': 'hi [emote:1:KEKW]'}
            self.assertEqual(player._format_comment(comment, keep_emotes=True), 'hi [emote:1:KEKW]')
            self.assertEqual(player._format_comment(comment), 'hi :KEKW:')
            player.settings['kick_comment_show_emotes'] = False
            self.assertEqual(player._format_comment(comment, keep_emotes=True), 'hi')
            player.settings['kick_ng_words'] = ['kekw']
            self.assertEqual(player._format_comment(comment, keep_emotes=True), '')

    def test_engine_gives_stamps_width_and_parts(self):
        from nicoview.kick_overlay import CommentOverlayEngine
        engine = CommentOverlayEngine(size=40)
        self.assertGreater(engine._estimate_width('a [emote:1:LONGNAMELONGNAME]', 40),
                           engine._estimate_width('a', 40))
        self.assertLess(engine._estimate_width('[emote:1:LONGNAMELONGNAME]', 40),
                        engine._estimate_width('LONGNAMELONGNAME', 40))
        engine.add('hi [emote:5:x]', now=1.0)
        engine.add('plain', now=1.0)
        frame = engine.frame(1920, 1080, now=1.1)
        self.assertEqual(frame[0]['parts'], [('text', 'hi '), ('emote', '5', 'x')])
        self.assertIsNone(frame[1]['parts'])

    def test_emote_store_downloads_once_and_remembers_failures(self):
        from nicoview.kick_overlay import EmoteStore
        calls = []

        def fetch(emote_id):
            calls.append(emote_id)
            return solid_png(2, 2, (255, 0, 0)) if emote_id == '7' else None
        with tempfile.TemporaryDirectory() as directory:
            store = EmoteStore(directory, fetch=fetch)
            for emote_id in ('7', '7', '8', 'bad'):
                store.request(emote_id)
            deadline = time.time() + 5
            while (store._pending or not store.path('7')) and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(store.path('7'))
            self.assertIsNone(store.path('8'))
            self.assertTrue(store.failed('8'))
            store.request('7')
            store.request('8')
            time.sleep(0.1)
            self.assertEqual(sorted(calls), ['7', '8'])

    @unittest.skipUnless(os.name == 'nt', 'GDI+ overlay is Windows only')
    def test_overlay_draws_stamp_image_beside_text(self):
        from nicoview import kick_overlay
        with tempfile.TemporaryDirectory() as directory:
            store = kick_overlay.EmoteStore(directory)
            (Path(directory) / '9.img').write_bytes(solid_png(32, 32, (255, 0, 0)))
            canvas = kick_overlay._GdipCanvas()
            try:
                item = {'text': 'ab [emote:9:x]', 'parts': kick_overlay.split_emotes('ab [emote:9:x]'),
                        'x': 10.0, 'y': 10.0, 'size': 40.0, 'font': 'Meiryo', 'opacity': 100,
                        'outline': 1.0, 'center': False}
                canvas.render(None, 0, 0, 400, 80, [item], emotes=store)
                pixels = ctypes.string_at(canvas.bits.value, 400 * 80 * 4)
                red = [(i // 4) % 400 for i in range(0, len(pixels), 4)
                       if pixels[i + 2] > 200 and pixels[i + 1] < 40 and pixels[i] < 40
                       and pixels[i + 3] > 200]
                self.assertTrue(red, 'stamp image was not drawn')
                self.assertGreater(min(red), 40, 'stamp should sit after the text')
            finally:
                canvas.close()


class KickEmoteFetchTests(unittest.TestCase):
    def test_fetch_trusts_image_signature_not_content_type(self):
        from nicoview import kick_overlay

        class Response:
            def __init__(self, data, status=200):
                self.status_code, self.data = status, data
                self.headers = {'content-type': 'binary/octet-stream'}

            def iter_content(self, size):
                yield self.data

            def close(self):
                pass
        png = solid_png(1, 1, (0, 0, 0))
        for data, status, expected in ((png, 200, png), (b'GIF89a...', 200, b'GIF89a...'),
                                       (b'RIFF....WEBP', 200, None), (b'<html>', 200, None),
                                       (png, 404, None)):
            with patch('requests.get', return_value=Response(data, status)):
                self.assertEqual(kick_overlay.EmoteStore._fetch('1'), expected)


class KickPostTests(unittest.TestCase):
    class Http:
        def __init__(self, response):
            self.response = response
            self.sent = None

        def post(self, url, json=None, headers=None, **_):
            self.sent = (url, json, headers)
            return self.response

        def close(self):
            pass

    def test_send_posts_as_the_logged_in_user(self):
        http = self.Http(FakeResponse(200, {}))
        self.assertTrue(KickClient(LOGGED_IN, session=http).send_message(668, ' hi [emote:1:KEKW] '))
        url, body, headers = http.sent
        self.assertEqual(url, 'https://kick.com/api/v2/messages/send/668')
        self.assertEqual((body['content'], body['type']), ('hi [emote:1:KEKW]', 'message'))
        self.assertTrue(body['message_ref'])
        self.assertEqual(headers['Authorization'], 'Bearer 123|AbC')

    def test_send_reports_kick_errors(self):
        rejected = FakeResponse(422, {'message': 'The given data was invalid.',
                                      'errors': {'content': ['Slow mode is on.']}})
        with self.assertRaises(KickError) as caught:
            KickClient(LOGGED_IN, session=self.Http(rejected)).send_message(1, 'x')
        self.assertIn('Slow mode is on.', str(caught.exception))
        for response in (FakeResponse(401, {}), FakeResponse(403, {'message': 'User is not authenticated.'})):
            with self.assertRaises(KickLoginRequired):
                KickClient(LOGGED_IN, session=self.Http(response)).send_message(1, 'x')
        with self.assertRaises(KickError):
            KickClient(LOGGED_IN, session=self.Http(FakeResponse(429, {}))).send_message(1, 'x')

    def test_send_checks_before_posting(self):
        http = self.Http(FakeResponse(200, {}))
        for chatroom, text, cookies in ((1, '  ', LOGGED_IN), (1, 'x' * 501, LOGGED_IN),
                                        (0, 'x', LOGGED_IN), (1, 'x', [])):
            with self.assertRaises(KickError):
                KickClient(cookies, session=http).send_message(chatroom, text)
        self.assertIsNone(http.sent)

    def test_stamp_groups_and_name_expansion(self):
        data = [{'slug': 'xqc', 'emotes': [{'id': 5, 'name': 'xqcL', 'subscribers_only': True},
                                           {'id': 6, 'name': 'bad name'}]},
                {'name': 'Global', 'emotes': [{'id': 37226, 'name': 'KEKW', 'subscribers_only': False}]},
                {'name': 'Empty', 'emotes': []}]
        groups = KickClient(session=FakeHttp(FakeResponse(200, data))).emotes('xqc')
        self.assertEqual(groups, [
            {'name': 'xqc', 'emotes': [{'id': '5', 'name': 'xqcL', 'subscribers_only': True}]},
            {'name': 'Global', 'emotes': [{'id': '37226', 'name': 'KEKW', 'subscribers_only': False}]}])
        self.assertEqual(kick.expand_emote_names('lol :KEKW: :nope: 12:30:00', {'KEKW': '37226'}),
                         'lol [emote:37226:KEKW] :nope: 12:30:00')


class KickEmoteWorkerTests(unittest.TestCase):
    def test_ids_requested_after_the_worker_idles_out_are_still_downloaded(self):
        import tempfile
        from nicoview import kick_overlay
        png = solid_png(1, 1, (0, 0, 0))
        with tempfile.TemporaryDirectory() as temp:
            store = kick_overlay.EmoteStore(temp, fetch=lambda emote_id: png)
            store.IDLE_SECONDS = 0.05
            for emote_id in ('1', '2'):
                store.request(emote_id)
                deadline = time.time() + 5
                while not store.path(emote_id) and time.time() < deadline:
                    time.sleep(0.01)
                self.assertTrue(store.path(emote_id))
                while store._thread is not None and time.time() < deadline:
                    time.sleep(0.01)
                self.assertIsNone(store._thread)  # the worker exited cleanly


class ProtocolCommandTests(unittest.TestCase):
    def test_frozen_and_source_commands(self):
        from nicoview.studio_ui import protocol_command
        self.assertEqual(protocol_command(True, 'C:/App/NicoLive.exe', 'C:/App'), '"C:/App/NicoLive.exe" "%1"')
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder) / 'app'
            base.mkdir()
            self.assertEqual(protocol_command(False, str(Path(folder) / 'python.exe'), base), '')
            (base / 'launch.py').write_text('', encoding='utf-8')
            py = Path(folder) / 'python.exe'
            command = protocol_command(False, str(py), base)
            self.assertTrue(command.endswith(' "%1"'))
            self.assertIn('launch.py', command)
            self.assertIn('python.exe', command)
            (Path(folder) / 'pythonw.exe').write_text('', encoding='utf-8')
            self.assertIn('pythonw.exe', protocol_command(False, str(py), base))


class KickCommentToggleTests(unittest.TestCase):
    def test_hidden_comments_are_dropped_and_shown_again(self):
        with tempfile.TemporaryDirectory() as folder:
            player = kick.KickPlayer({'slug': 'someone', 'chatroom_id': 0}, __file__, folder,
                                     settings={'kick_comments_enabled': True,
                                               'kick_comment_renderer': 'ass'})
            player.proc = FakeProc()
            player._on_comment({'author': 'a', 'text': 'one'})
            self.assertEqual(len(player.subtitle.comments), 1)
            player.set_comments_visible(False)
            self.assertFalse(player.comments_visible)
            self.assertEqual(player.subtitle.comments, [])
            player._on_comment({'author': 'a', 'text': 'two'})
            self.assertEqual(player.subtitle.comments, [])
            player.set_comments_visible(True)
            player._on_comment({'author': 'a', 'text': 'three'})
            self.assertEqual(len(player.subtitle.comments), 1)
            self.assertTrue(player.comments_enabled)
            player.stop()


class KickEventParseTests(unittest.TestCase):
    def test_special_events_become_coloured_comments(self):
        gift = kick.parse_special_event('KicksGifted', {
            'sender': {'username': 'Ann'}, 'gift': {'name': 'Rose', 'amount': 500},
            'message': 'hi [emote:1:KEKW]'})
        self.assertEqual(gift['color'], 'FFC000')
        self.assertTrue(gift['special'])
        self.assertEqual(gift['text'], '【ギフト】Ann: Rose（500 KICKs） hi :KEKW:')
        self.assertIn('[emote:1:KEKW]', gift['raw'])
        reward = kick.parse_special_event('RewardRedeemedEvent', {
            'username': 'Bob', 'reward_title': 'Hydrate', 'user_input': 'now'})
        self.assertEqual((reward['color'], reward['text']), ('00E5FF', '【ポイント交換】Bob: Hydrate — now'))
        sub = kick.parse_special_event('App\\Events\\SubscriptionEvent', {'username': 'Cy', 'months': 3})
        self.assertEqual(sub['text'], '【サブスク】Cy（3か月）')
        first = kick.parse_special_event('App\\Events\\SubscriptionEvent', {'username': 'Cy', 'months': 1})
        self.assertIn('登録しました', first['text'])
        gifted = kick.parse_special_event('GiftedSubscriptionsEvent', {
            'gifter_username': 'Di', 'gifted_total': 5, 'gifted_usernames': ['a']})
        self.assertEqual(gifted['text'], '【ギフトサブ】Di が 5件のサブスクをギフトしました')
        self.assertIsNone(kick.parse_special_event('GiftedSubscriptionsEvent', {
            'gifter_username': 'Di', 'chunk_details': {'chunk_index': 1}}))
        raid = kick.parse_special_event('App\\Events\\StreamHostedEvent', {
            'user': {'username': 'Ed'}, 'message': {'numberOfViewers': 42}})
        self.assertEqual(raid['text'], '【レイド】Ed から 42人でホストされました')
        self.assertIsNone(kick.parse_special_event('Other', {'x': 1}))

    def test_celebration_chat_message_is_special(self):
        comment = parse_chat_message({'type': 'celebration', 'content': '',
                                      'sender': {'username': 'Fay'},
                                      'metadata': {'celebration': {'total_months': 12}}})
        self.assertTrue(comment['special'])
        self.assertEqual(comment['text'], '【継続サブ】Fay（12か月）')

    def test_deleted_id_and_livestream_update(self):
        self.assertEqual(kick.parse_deleted_message_id({'message': {'id': 'abc'}}), 'abc')
        self.assertEqual(kick.parse_deleted_message_id({}), '')
        info = kick.parse_livestream_update({'livestream': {
            'session_title': 'New', 'categories': [{'name': 'IRL'}], 'language': 'JA', 'is_mature': True}})
        self.assertEqual(info, {'title': 'New', 'category': 'IRL', 'language': 'ja', 'is_mature': True})
        self.assertEqual(kick.parse_livestream_update({'livestream': {'categories': []}}), {'category': ''})
        self.assertIsNone(kick.parse_livestream_update({}))


class KickCommentColourTests(unittest.TestCase):
    def test_ass_colour_tag_and_removal(self):
        with tempfile.TemporaryDirectory() as folder:
            writer = AssSubtitleWriter(Path(folder) / 'c.ass')
            writer.add({'text': 'gift', 'color': 'FFC000', 'id': 'g1'})
            writer.add({'text': 'plain', 'id': 'p1'})
            text = writer.path.read_text(encoding='utf-8-sig')
            self.assertIn('\\c&H00C0FF&', text)
            self.assertEqual(text.count('\\c&H'), 1)
            writer.remove('g1')
            self.assertNotIn('gift', writer.path.read_text(encoding='utf-8-sig'))
            self.assertIn('plain', writer.path.read_text(encoding='utf-8-sig'))
            bottom = AssSubtitleWriter(Path(folder) / 'b.ass', flow=False)
            bottom.add('x', color='#00e5ff')
            self.assertIn('{\\c&HFFE500&}x', bottom.path.read_text(encoding='utf-8-sig'))
            writer.write([(1.0, 0, 'old')])  # legacy three-item entries still work
            self.assertIn('old', writer.path.read_text(encoding='utf-8-sig'))

    def test_overlay_engine_colour_and_removal(self):
        from nicoview.kick_overlay import CommentOverlayEngine, argb_color
        self.assertEqual(argb_color('FFC000'), 0xFFFFC000)
        self.assertEqual(argb_color('bad'), 0xFFFFFFFF)
        engine = CommentOverlayEngine(duration=8.0)
        engine.add('a', now=1.0, color='FFC000', comment_id='x1')
        engine.add('b', now=1.1, comment_id='x2')
        frame = engine.frame(1920, 1080, now=1.5)
        self.assertEqual({i['text']: i['color'] for i in frame}, {'a': 'FFC000', 'b': ''})
        engine.remove('x1')
        self.assertEqual([i['text'] for i in engine.frame(1920, 1080, now=1.6)], ['b'])
        delayed = CommentOverlayEngine(delay=3.0)
        delayed.add('late', now=1.0, comment_id='y1')
        delayed.remove('y1')
        self.assertEqual(delayed.frame(1920, 1080, now=5.0), [])


class KickChatDispatchTests(unittest.TestCase):
    def make(self):
        log = []
        chat = kick.KickChat({'chatroom_id': 5, 'channel_id': 9}, lambda c: log.append(('comment', c['text'])),
                             on_live=lambda live: log.append(('live', live)),
                             on_delete=lambda i: log.append(('delete', i)),
                             on_clear=lambda: log.append(('clear',)),
                             on_update=lambda info: log.append(('update', info)), client=object())
        return chat, log

    def test_events_are_routed(self):
        chat, log = self.make()
        chat._dispatch('App\\Events\\ChatMessageEvent', {'content': 'hi', 'sender': {'username': 'a'}})
        chat._dispatch('App\\Events\\MessageDeletedEvent', {'message': {'id': 'm1'}})
        chat._dispatch('App\\Events\\ChatroomClearEvent', {})
        chat._dispatch('App\\Events\\LivestreamUpdated', {'livestream': {'session_title': 'T'}})
        chat._dispatch('App\\Events\\StopStreamBroadcast', {})
        chat._dispatch('KicksGifted', {'sender': {'username': 'z'}, 'gift': {'name': 'R', 'amount': 1}})
        self.assertEqual(log, [('comment', 'hi'), ('delete', 'm1'), ('clear',),
                               ('update', {'title': 'T'}), ('live', False),
                               ('comment', '【ギフト】z: R（1 KICKs）')])

    def test_session_subscribes_to_every_channel_and_drops_duplicates(self):
        chat, log = self.make()
        gift = json.dumps({'event': 'KicksGifted', 'data': json.dumps(
            {'sender': {'username': 'z'}, 'gift': {'name': 'R', 'amount': 1}})})
        packets = [gift, gift]

        class FakeSocket:
            def __init__(self):
                self.sent = []

            def settimeout(self, _t):
                pass

            def send(self, msg):
                self.sent.append(json.loads(msg))

            def recv(self):
                if packets:
                    return packets.pop(0)
                chat.stop()
                return ''

            def close(self):
                pass
        sock = FakeSocket()
        with patch.object(kick, 'pusher_connection', return_value={'key': 'abcdef01', 'cluster': 'us2'}), \
             patch('nicoview.kick.websocket.create_connection', return_value=sock):
            chat._session()
        names = [m['data']['channel'] for m in sock.sent if m['event'] == 'pusher:subscribe']
        self.assertEqual(names, ['chatrooms.5.v2', 'chatrooms.5', 'chatroom_5', 'channel.9', 'channel_9'])
        self.assertEqual(len(log), 1)

    def test_player_hides_specials_when_disabled_and_deletes_by_id(self):
        with tempfile.TemporaryDirectory() as folder:
            player = kick.KickPlayer({'slug': 's', 'chatroom_id': 0}, __file__, folder,
                                     settings={'kick_comments_enabled': True,
                                               'kick_comment_renderer': 'ass',
                                               'kick_show_special': False})
            special = kick.parse_special_event('KicksGifted', {
                'sender': {'username': 'z'}, 'gift': {'name': 'R', 'amount': 1}})
            player._on_comment(special)
            self.assertEqual(player.subtitle.comments, [])
            player.apply_settings(dict(player.settings, kick_show_special=True))
            player._on_comment(special)
            player._on_comment({'author': 'a', 'text': 'bye', 'id': 'm9'})
            self.assertEqual(len(player.subtitle.comments), 2)
            player._on_delete('m9')
            self.assertEqual(len(player.subtitle.comments), 1)
            events = []
            player.on_event = lambda kind, data=None: events.append((kind, data))
            player._on_update({'title': 'N', 'category': 'IRL'})
            self.assertEqual(player.stream['title'], 'N')
            self.assertEqual(events, [('updated', {'title': 'N', 'category': 'IRL'})])
            player._on_clear()
            self.assertEqual(player.subtitle.comments, [])
            player.stop()

    def test_watcher_reports_livestream_updates(self):
        updates = []
        watcher = kick.KickLiveWatcher([{'slug': 'al', 'channel_id': 7, 'is_live': True}],
                                       lambda s: None, on_update=lambda slug, info: updates.append((slug, info)))
        packets = [json.dumps({'event': 'App\\Events\\LivestreamUpdated', 'channel': 'channel.7',
                               'data': json.dumps({'livestream': {'session_title': 'X',
                                                                  'categories': [{'name': 'Chat'}]}})})]

        class FakeSocket:
            def settimeout(self, _t):
                pass

            def send(self, msg):
                pass

            def recv(self):
                if packets:
                    return packets.pop(0)
                watcher.stop()
                return ''

            def close(self):
                pass
        with patch.object(kick, 'pusher_connection', return_value={'key': 'abcdef01', 'cluster': 'us2'}), \
             patch('nicoview.kick.websocket.create_connection', return_value=FakeSocket()):
            watcher._session()
        self.assertEqual(updates, [('al', {'title': 'X', 'category': 'Chat'})])


class KickCollectiblesAndViewerTests(unittest.TestCase):
    def test_emotes_uses_auth_when_logged_in_and_falls_back_on_401(self):
        col = [{'name': 'Collectibles', 'emotes': [{'id': 5747848, 'name': 'collectibles-4HEad', 'subscribers_only': False}]}]
        http = FakeHttp(FakeResponse(200, col))
        groups = KickClient(LOGGED_IN, session=http).emotes('xqc')
        self.assertEqual([g['name'] for g in groups], ['Collectibles'])
        self.assertEqual(http.calls[0][1]['Authorization'], 'Bearer 123|AbC')
        self.assertEqual(kick.expand_emote_names(':collectibles-4HEad:', {'collectibles-4HEad': '5747848'}),
                         '[emote:5747848:collectibles-4HEad]')

        # Expired session falls back cleanly to anonymous request.
        http2 = FakeHttp(FakeResponse(401, {}), FakeResponse(200, [{'name': 'Global', 'emotes': [{'id': 1, 'name': 'KEKW'}]}]))
        groups2 = KickClient(LOGGED_IN, session=http2).emotes('xqc')
        self.assertEqual([g['name'] for g in groups2], ['Global'])
        self.assertIn('Authorization', http2.calls[0][1])
        self.assertNotIn('Authorization', http2.calls[1][1])

    def test_watch_info_interval_and_viewer_token(self):
        http = FakeHttp(
            FakeResponse(200, {'id': 42, 'livestream': {'id': 99, 'vod_id': 'vod-uuid'}}),
            FakeResponse(200, {'events': {'tracking.user.watch.livestream': {'interval': 90}}}),
            FakeResponse(200, {'data': {'token': 'tok-abc'}}),
        )
        client = KickClient(LOGGED_IN, session=http)
        self.assertEqual(client.channel_watch_info('someone'),
                         {'channel_id': 42, 'livestream_id': 99, 'vod_id': 'vod-uuid'})
        self.assertEqual(client.watch_tracking_interval(), 90)
        self.assertEqual(client.viewer_token(), 'tok-abc')
        self.assertEqual(http.calls[2][1]['X-CLIENT-TOKEN'], kick.VIEWER_CLIENT_TOKEN)
        self.assertIn('Authorization', http.calls[2][1])
        with self.assertRaises(KickLoginRequired):
            KickClient([], session=FakeHttp()).viewer_token()

    def test_viewer_session_sends_handshake_watch_ping_and_disconnect(self):
        sent = []
        now = [0.0]
        watching = [True]

        class FakeClient:
            def __init__(self, cookies):
                pass

            def channel_watch_info(self, slug):
                return {'channel_id': 77, 'livestream_id': 88, 'vod_id': 'vod-1'}

            def watch_tracking_interval(self):
                return 60

            def viewer_token(self):
                return 'secret-token'

            def close(self):
                pass

        class FakeSocket:
            def __init__(self):
                self.step = 0
                self.closed = False

            def settimeout(self, _t):
                pass

            def send(self, msg):
                sent.append(json.loads(msg))

            def recv(self):
                self.step += 1
                if self.step == 1:
                    now[0] = 31.0  # trigger handshake + ping
                    raise kick.websocket.WebSocketTimeoutException()
                if self.step == 2:
                    now[0] = 62.0  # trigger second watch event
                    raise kick.websocket.WebSocketTimeoutException()
                watching[0] = False
                raise kick.websocket.WebSocketTimeoutException()

            def close(self):
                self.closed = True

        sock = FakeSocket()
        urls = []
        session = kick.KickViewerSession(
            'someone', LOGGED_IN, lambda: watching[0],
            client_factory=FakeClient,
            ws_factory=lambda url, **kw: (urls.append(url), sock)[1],
            clock=lambda: now[0])
        self.assertTrue(session._session())
        self.assertTrue(sock.closed)
        self.assertTrue(urls[0].endswith('?token=secret-token'))
        types = [m['type'] for m in sent]
        self.assertIn('channel_handshake', types)
        self.assertIn('ping', types)
        self.assertEqual(types.count('user_event'), 2)
        self.assertEqual(types[-1], 'channel_disconnect')
        ev = next(m for m in sent if m['type'] == 'user_event')['data']['message']
        self.assertEqual(ev, {'name': 'tracking.user.watch.livestream',
                              'channel_id': 77, 'livestream_id': 88, 'vod_id': 'vod-1'})


    def test_viewer_session_gives_up_after_failures_in_a_row(self):
        tries = []

        class FakeClient:
            def __init__(self, _cookies):
                pass

            def channel_watch_info(self, _slug):
                tries.append(1)
                raise RuntimeError('refused')

            def close(self):
                pass
        session = kick.KickViewerSession('someone', LOGGED_IN, lambda: True,
                                         client_factory=FakeClient, clock=lambda: 0.0)
        session.stop_event.wait = lambda _delay: False  # no real waiting
        session.run()
        self.assertEqual(len(tries), kick.KickViewerSession.MAX_FAILURES)

    def test_a_drop_after_a_long_healthy_connection_does_not_count(self):
        now = [0.0]
        results = iter([False, False, False, False, 'long', False, False, False, False, 'stop'])
        session = kick.KickViewerSession('someone', LOGGED_IN, lambda: True, clock=lambda: now[0])
        calls = []

        def fake_session():
            result = next(results)
            calls.append(result)
            if result == 'long':
                now[0] += 600  # connected ten minutes, then dropped
                return False
            if result == 'stop':
                session.stop_event.set()
            return False
        session._session = fake_session
        session.stop_event.wait = lambda _delay: session.stop_event.is_set()
        session.run()
        self.assertEqual(calls[-1], 'stop')  # still trying after 8 short failures split by a long session

class KickGamificationTests(unittest.TestCase):
    class Http:
        def __init__(self, *responses):
            self.responses = list(responses)
            self.calls = []

        def get(self, url, headers=None, **_):
            self.calls.append(('GET', url, None, headers))
            return self.responses.pop(0)

        def post(self, url, json=None, headers=None, **_):
            self.calls.append(('POST', url, json, headers))
            return self.responses.pop(0)

        def close(self):
            pass

    def test_level_streak_and_challenges_overview(self):
        http = self.Http(
            FakeResponse(200, {'data': {'level': 65, 'progress_xp': 4146, 'xp_to_next_level': 11767,
                                        'total_xp': 338554, 'badge': {'image_url': 'https://ext.cdn.kick.com/65.png'}}}),
            FakeResponse(200, {'data': [
                {'id': 'daily-1', 'name': 'Daily Reward', 'recurrence': 'daily', 'status': 'claimed',
                 'condition': {'progress': 60, 'threshold': 60, 'type': 'watch_time_minutes'},
                 'contributes_to_streak': True,
                 'winner': {'rarity': 'common', 'thumbnail_url': 'https://files.kick.com/emotes/1/fullsize'},
                 'consolation': {'watch_time_minutes': 25}},
                {'id': 'xmas-1', 'name': 'Christmas Reward Case', 'recurrence': 'daily', 'featured': True,
                 'status': 'claimable', 'condition': {'progress': 180, 'threshold': 180, 'type': 'watch_time_minutes'},
                 'active_period': {'ends_at': '2026-12-26T00:00:00Z'}},
            ]}),
            FakeResponse(200, {'data': {'current_streak': 120, 'recharge': {'balance': 2}}}),
        )
        ov = KickClient(LOGGED_IN, session=http).gamification_overview()
        self.assertEqual(ov['level']['level'], 65)
        self.assertEqual(ov['level']['level_percent'], 26)
        self.assertEqual(ov['streak']['current_streak'], 120)
        # Claimable event challenge sorts first before claimed daily challenge.
        self.assertEqual([c['id'] for c in ov['challenges']], ['xmas-1', 'daily-1'])
        self.assertTrue(ov['challenges'][1]['is_duplicate'])
        self.assertEqual(ov['challenges'][1]['bonus_minutes'], 25)
        self.assertEqual(http.calls[0][3]['x-app-platform'], 'web')

    def test_claim_challenge_posts_and_unboxes_boxed_rewards(self):
        http = self.Http(
            FakeResponse(200, {'data': {
                'winner': {'rarity': 'rare', 'thumbnail_url': 'https://files.kick.com/emotes/99/fullsize'},
                'consolation': {'watch_time_minutes': 45},
            }}),
            FakeResponse(200, {'data': {'rewards': [{'id': 'box-1'}]}}),
            FakeResponse(200, {'data': {}}),
        )
        claimed = KickClient(LOGGED_IN, session=http).claim_challenge('xmas-1')
        self.assertEqual(claimed['winner_rarity'], 'rare')
        self.assertEqual(claimed['bonus_minutes'], 45)
        self.assertTrue(claimed['is_duplicate'])
        self.assertEqual([c[:2] for c in http.calls], [
            ('POST', 'https://web.kick.com/api/v1/gamification/challenges/xmas-1/claim'),
            ('GET', 'https://web.kick.com/api/v1/rewards/boxed'),
            ('POST', 'https://web.kick.com/api/v1/rewards/mark-unboxed'),
        ])
        self.assertEqual(http.calls[2][2], {'ids': ['box-1']})
        with self.assertRaises(KickError):
            KickClient(LOGGED_IN, session=self.Http()).claim_challenge('../bad')
