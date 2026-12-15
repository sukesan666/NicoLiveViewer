import queue
import threading
import tkinter as tk
from tkinter import ttk
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from nicoview import kick_ui

POPULAR = [{'slug': 'p', 'author': 'P', 'title': 'T', 'viewers': 5, 'language': 'ja',
            'category': 'IRL', 'tags': []}]


def stub_app():
    played = []
    stopped = []
    app = SimpleNamespace(
        events=queue.Queue(), settings={'kick_follow_disabled': ['bb'], 'kick_follow_auto_start': ['aa']}, kick_panel=None,
        kick_followed=[{'slug': 'aa', 'author': 'AA', 'is_live': True, 'title': 'live!'},
                       {'slug': 'bb', 'author': 'BB', 'is_live': False, 'title': ''}],
        kick_login=lambda: None, kick_refresh_followed=lambda: None,
        kick_play=played.append, kick_play_slug=played.append,
        kick_toggle_notify=lambda slug: None, kick_toggle_auto_start=lambda slug: None, played=played, stopped=stopped,
        playing=[])
    app.kick_running = lambda: list(app.playing)
    app.kick_stop = lambda slug: (stopped.append(slug),
                                  app.playing.__setitem__(slice(None), [p for p in app.playing if p[0] != slug]))
    app.open_kick_discovery = lambda: setattr(app, 'window', kick_ui.KickDiscoveryWindow(app.root, app))
    return app


class KickUiTestCase(unittest.TestCase):
    def setUp(self):
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk unavailable: {exc}')
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        loader = patch.object(kick_ui.KickPopularView, 'load_popular',
                              lambda self, force=False: self._popular_loaded(POPULAR))
        loader.start()
        self.addCleanup(loader.stop)
        self.app = stub_app()
        self.app.root = self.root
        self.app.status = tk.StringVar(self.root)
        self.panel = kick_ui.KickPanel(self.root, self.app)
        self.app.kick_panel = self.panel
        self.addCleanup(self.panel.close)
        self.root.update()

    def open_window(self):
        self.app.open_kick_discovery()
        self.root.update()
        self.addCleanup(self.app.window.close)
        return self.app.window


class KickPanelTests(KickUiTestCase):
    def test_tab_has_url_box_and_playing_list_but_no_stream_lists(self):
        self.assertFalse(hasattr(self.panel, 'popular_view'))
        self.assertEqual(kick_ui.follow_views(self.app), set())
        self.assertEqual(self.panel.tree['columns'], ('badge', 'title', 'state'))
        self.panel.url.set('https://kick.com/Someone')
        self.panel.play_url()
        self.assertEqual(self.app.played, ['someone'])
        self.panel.url.set('https://example.com/x')
        self.panel.play_url()
        self.assertEqual(self.app.played, ['someone'])
        self.assertIn('確認', self.app.status.get())

    def test_playing_list_follows_players_and_stop_uses_selection(self):
        self.app.playing = [('aa', {'author': 'AA', 'title': 'live!', 'icon': ''})]
        self.panel.refresh()
        rows = [(self.panel.tree.item(i, 'text'),) + tuple(self.panel.tree.item(i, 'values'))
                for i in self.panel.tree.get_children()]
        self.assertEqual(rows, [('  AA', 'Kick', 'live!', '再生中')])
        self.panel.stop_selected()
        self.assertEqual(self.app.stopped, [])
        self.panel.tree.selection_set('aa')
        self.panel.stop_selected()
        self.assertEqual(self.app.stopped, ['aa'])
        self.assertEqual(self.panel.tree.get_children(), ())


class KickDiscoveryWindowTests(KickUiTestCase):
    def test_window_has_follow_and_popular_tabs(self):
        window = self.open_window()
        self.assertEqual([window.book.tab(t, 'text') for t in window.book.tabs()],
                         ['フォロー中の配信者', 'Kickの人気配信'])
        self.assertEqual(window.popular_view.tree['columns'],
                         tuple(key for key, _, _ in kick_ui.POPULAR_COLUMNS))
        window.popular_view.load_popular()
        tree = window.popular_view.tree
        first = tree.get_children()[0]
        self.assertEqual((tree.item(first, 'text'),) + tuple(tree.item(first, 'values')[:2]),
                         ('  P', 'Kick', 'T'))
        tree = window.followed_view.tree
        follow = [(tree.item(i, 'text'),) + tuple(tree.item(i, 'values')) for i in tree.get_children()]
        self.assertEqual(follow, [('  AA', '☑', '☑', 'Kick', '配信中', 'live!'),
                                  ('  BB', '☐', '☐', 'Kick', 'オフライン', '')])
        self.assertEqual(tree.heading('auto_start', 'text'), '自動起動')
        self.assertEqual(tree.heading('#0', 'text'), '配信者')
        self.assertEqual(window.followed_view.status.get(), 'フォロー中 2件（配信中 1件）')

    def test_one_refresh_button_outside_tabs_reloads_the_current_tab(self):
        refreshed = []
        self.app.kick_refresh_followed = lambda: refreshed.append('followed')
        window = self.open_window()

        def buttons(widget):
            found = []
            for child in widget.winfo_children():
                if child.winfo_class() == 'TButton':
                    found.append(child)
                found += buttons(child)
            return found
        labels = [b.cget('text') for b in buttons(window.window)]
        self.assertNotIn('Kickにログイン', labels)
        self.assertNotIn('フォロー中を更新', labels)
        self.assertNotIn('人気配信を更新', labels)
        refresh = [b for b in buttons(window.window) if b.cget('text') == '更新']
        self.assertEqual(len(refresh), 1)
        self.assertNotIn(str(window.book), str(refresh[0]))
        refresh[0].invoke()
        self.assertEqual(refreshed, ['followed'])
        window.book.select(1)
        with patch.object(window.popular_view, 'load_popular') as load:
            refresh[0].invoke()
        load.assert_called_once_with(force=True)
        self.assertEqual(refreshed, ['followed'])

    def test_refresh_and_tabs_stay_visible_on_the_popular_tab(self):
        window = self.open_window()
        window.window.geometry('1100x500')
        window.book.select(1)
        window.popular_view.load_popular()
        window.popular_view.focus_set()
        self.root.update()
        top = window.window.winfo_rooty()
        for widget in (window.book, window.popular_view.tree):
            self.assertGreaterEqual(widget.winfo_rooty(), top)
        refresh = window.book.master.winfo_children()[0]
        self.assertGreaterEqual(refresh.winfo_rooty(), top)
        self.assertLess(window.popular_view.tree.winfo_rooty() + 40,
                        top + window.window.winfo_height())

    def test_followed_updates_reach_the_window_and_close_unregisters(self):
        window = self.open_window()
        self.app.kick_followed = self.app.kick_followed[:1]
        kick_ui.render_followed(self.app)
        self.assertEqual(len(window.followed_view.tree.get_children()), 1)
        window.followed_view.tree.selection_set('0')
        window.followed_view.play_selected()
        self.assertEqual([s['slug'] for s in self.app.played], ['aa'])
        window.close()
        self.root.update()
        self.assertFalse(window.alive)
        self.assertEqual(kick_ui.follow_views(self.app), set())

    def test_window_opens_wider_and_drops_narrow_saved_placement(self):
        self.root._window_memory = SimpleNamespace(
            records={'Kick — 番組を探す': {'width': 1000, 'height': 680, 'x': 0, 'y': 0}},
            track=lambda window: None)
        self.addCleanup(delattr, self.root, '_window_memory')
        window = self.open_window().window
        self.assertNotIn('Kick — 番組を探す', self.root._window_memory.records)
        self.assertGreaterEqual(window.minsize()[0], kick_ui.WINDOW_MIN_WIDTH)
        expected = min(kick_ui.WINDOW_SIZE[0], window.winfo_screenwidth() - 100)
        self.assertGreaterEqual(window.winfo_width(), expected)

    def test_results_are_delivered_to_the_requesting_view(self):
        view = self.open_window().popular_view
        view.deliver(view._generation, view._popular_loaded, [], '')
        self.assertEqual(view.tree.get_children(), ())
        view.deliver(view._generation - 1, view._popular_loaded, POPULAR, '')
        self.assertEqual(view.tree.get_children(), ())

    def test_search_results_preserve_empty_language_and_the_list_never_refreshes_itself(self):
        view = self.open_window().popular_view
        view.language.set('ja')
        view.query.set('someone')
        view._search_loaded([{'slug': 'someone', 'author': 'Someone', 'title': 'someone',
                              'viewers': 0, 'language': '', 'category': 'IRL',
                              'tags': [], 'is_live': True, 'icon': ''}])
        self.assertEqual(len(view.tree.get_children()), 1)
        self.assertIn('検索結果 1件', view.status.get())
        self.assertFalse(hasattr(view, '_auto_refresh'))
        with patch.object(view, 'load_popular') as load:
            view.after(50)  # a timed refresh would have been due at once with a 0 interval
            view.update()
        load.assert_not_called()
        self.assertEqual(len(view.tree.get_children()), 1)


def _png():
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data))
    header = struct.pack('>IIBBBBB', 1, 1, 8, 6, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(b'\x00\x00\x00\x00\x00')) + chunk(b'IEND', b''))


PNG = _png()


class KickIconTests(unittest.TestCase):
    def setUp(self):
        kick_ui._ICON_PNGS.clear()
        self.addCleanup(kick_ui._ICON_PNGS.clear)

    def test_cached_files_first_then_downloads_and_conversions_are_shared(self):
        calls = []

        def fake_bytes(url, cache_only=False, cancel=None):
            calls.append((url, cache_only))
            return b'disk' if url == 'https://files.kick.com/a.webp' or not cache_only else None
        delivered = []
        with patch.object(kick_ui, 'thumbnail_bytes', fake_bytes), \
             patch.object(kick_ui, 'icon_png', return_value=PNG) as convert:
            urls = ['https://files.kick.com/b.webp', 'https://files.kick.com/a.webp']
            kick_ui.load_icons(urls, 'ffmpeg.exe', 28, lambda u, p: delivered.append(u), threading.Event())
            self.assertEqual(delivered, ['https://files.kick.com/a.webp', 'https://files.kick.com/b.webp'])
            self.assertEqual(calls[-1], ('https://files.kick.com/b.webp', False))
            kick_ui.load_icons(urls, 'ffmpeg.exe', 28, lambda u, p: delivered.append(u), threading.Event())
            self.assertEqual(convert.call_count, 2)

    def test_icons_are_applied_to_rows_with_the_same_user(self):
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f'Tk unavailable: {exc}')
        root.withdraw()
        self.addCleanup(root.destroy)
        tree = ttk.Treeview(root, columns=('a',), show='tree headings')
        for iid in ('0', '1', '2'):
            tree.insert('', 'end', iid=iid, text=iid)
        icons = kick_ui.IconColumn(root, tree, SimpleNamespace(settings={'ffmpeg_path': ''}))
        self.addCleanup(icons.close)
        icons.show([('0', 'u1'), ('1', 'u2'), ('2', 'u1')])
        icons.results.put(('u1', PNG))
        icons._deliver()
        self.assertTrue(tree.item('0', 'image'))
        self.assertTrue(tree.item('2', 'image'))
        self.assertFalse(tree.item('1', 'image'))


if __name__ == '__main__':
    unittest.main()


class FakeKickClient:
    groups = [{'name': 'Global', 'emotes': [{'id': '37226', 'name': 'KEKW', 'subscribers_only': False}]}]
    sent = []
    error = None

    def __init__(self, cookies=None):
        pass

    def emotes(self, slug):
        return self.groups

    def send_message(self, chatroom_id, content):
        if FakeKickClient.error:
            raise kick_ui.KickError(FakeKickClient.error)
        FakeKickClient.sent.append((chatroom_id, content))
        return True

    def close(self):
        pass


class KickPostWindowTests(KickUiTestCase):
    def setUp(self):
        super().setUp()
        import tempfile
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app.store = SimpleNamespace(directory=temp.name)
        self.app.kick_session_store = SimpleNamespace(load=lambda: [])
        FakeKickClient.sent = []
        FakeKickClient.error = None
        self.window = kick_ui.KickPostWindow(
            self.root, self.app, {'slug': 'aa', 'author': 'AA', 'chatroom_id': 668},
            client_factory=FakeKickClient)
        self.addCleanup(self.window.close)

    def pump(self, condition):
        import time
        deadline = time.time() + 5
        while not condition() and time.time() < deadline:
            self.window._poll()
            self.root.update()
            time.sleep(0.02)
        self.assertTrue(condition())

    def test_stamps_load_into_tabs_and_click_inserts_the_name(self):
        self.pump(lambda: self.window.names)
        self.assertEqual(self.window.book.tab(0, 'text'), 'Global')
        self.window.insert(FakeKickClient.groups[0]['emotes'][0])
        self.assertEqual(self.window.text.get(), ':KEKW: ')

    def test_submit_sends_names_as_stamps_and_clears_the_line(self):
        self.pump(lambda: self.window.names)
        self.window.text.set('hello :KEKW:')
        self.window.submit()
        self.assertFalse(self.window.send('again'))  # one post at a time
        self.pump(lambda: FakeKickClient.sent and not self.window.text.get())
        self.assertEqual(FakeKickClient.sent, [(668, 'hello [emote:37226:KEKW]')])
        self.assertIn('投稿しました', self.window.status.get())

    def test_double_click_sends_the_stamp_alone_and_keeps_typed_text(self):
        self.pump(lambda: self.window.names)
        emote = FakeKickClient.groups[0]['emotes'][0]
        self.window.text.set('typing')
        self.window.insert(emote)
        self.window.send_stamp(emote)
        self.pump(lambda: FakeKickClient.sent)
        self.assertEqual(FakeKickClient.sent, [(668, '[emote:37226:KEKW]')])
        self.assertEqual(self.window.text.get(), 'typing')

    def test_errors_are_shown_and_text_is_kept(self):
        FakeKickClient.error = 'Slow mode is on.'
        self.window.text.set('hi')
        self.window.submit()
        self.pump(lambda: 'Slow mode' in self.window.status.get())
        self.assertEqual(self.window.text.get(), 'hi')
        self.window.text.set('   ')
        self.window.sending = False
        self.assertFalse(self.window.send('   '))

    def test_panel_opens_one_window_per_playing_stream(self):
        self.app.playing = [('aa', {'slug': 'aa', 'author': 'AA', 'chatroom_id': 668})]
        self.panel.refresh()
        with patch.object(kick_ui, 'KickPostWindow') as post:
            self.panel.post_selected()
            self.assertIn('選んで', self.app.status.get())
            self.panel.tree.selection_set('aa')
            self.panel.post_selected()
            post.assert_called_once()


class KickPanelToggleTests(KickUiTestCase):
    def test_hidden_state_is_shown_and_toggle_goes_to_app(self):
        toggled = []
        self.app.kick_toggle_stream_comments = toggled.append
        self.app.playing = [('aa', {'author': 'AA', 'title': 't', 'icon': '', 'comments_visible': False})]
        self.panel.refresh()
        values = self.panel.tree.item('aa', 'values')
        self.assertEqual(values[2], '再生中（コメント非表示）')
        self.panel.toggle_comments_selected()
        self.assertEqual(toggled, [])
        self.panel.tree.selection_set('aa')
        self.panel.toggle_comments_selected()
        self.assertEqual(toggled, ['aa'])


class KickTitleTests(unittest.TestCase):
    def test_title_with_category(self):
        self.assertEqual(kick_ui.kick_stream_title({'title': 'T', 'category': 'IRL'}), 'T ｜ IRL')
        self.assertEqual(kick_ui.kick_stream_title({'title': 'T'}), 'T')
        self.assertEqual(kick_ui.kick_stream_title({'category': 'IRL'}), 'IRL')


class KickPostReloadTests(KickUiTestCase):
    def test_reload_emotes_replaces_tabs_and_keeps_typed_text(self):
        import tempfile
        import time
        from nicoview.kick_overlay import EmoteStore
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app.store = SimpleNamespace(directory=temp.name)
        self.app.kick_session_store = SimpleNamespace(load=lambda: [])
        old_groups = FakeKickClient.groups
        with patch.object(EmoteStore, '_fetch', staticmethod(lambda _id: None)):
            window = kick_ui.KickPostWindow(
                self.root, self.app, {'slug': 'aa', 'author': 'AA', 'chatroom_id': 668},
                client_factory=FakeKickClient)
            self.addCleanup(window.close)
            try:
                deadline = time.time() + 5
                while not window.names and time.time() < deadline:
                    window._poll(); self.root.update(); time.sleep(0.02)
                window.text.set('keep me')
                FakeKickClient.groups = [
                    {'name': 'Global', 'emotes': [{'id': '37226', 'name': 'KEKW', 'subscribers_only': False}]},
                    {'name': 'Collectibles', 'emotes': [{'id': '5747848', 'name': 'collectibles4HEad', 'subscribers_only': False}]},
                ]
                window.reload_emotes()
                deadline = time.time() + 5
                while 'collectibles4HEad' not in window.names and time.time() < deadline:
                    window._poll(); self.root.update(); time.sleep(0.02)
                self.assertEqual([window.book.tab(t, 'text') for t in window.book.tabs()],
                                 ['Global', 'Collectibles'])
                self.assertEqual(window.text.get(), 'keep me')
            finally:
                FakeKickClient.groups = old_groups


class KickRewardsWindowTests(KickUiTestCase):
    def test_summary_and_rewards_window_claim_action(self):
        ov = {
            'level': {'level': 65, 'progress_xp': 4146, 'xp_to_next_level': 11767,
                      'level_percent': 26, 'badge_url': ''},
            'streak': {'current_streak': 120, 'recharge_balance': 2},
            'challenges': [
                {'id': 'xmas-1', 'name': 'Christmas Reward Case', 'recurrence': 'daily', 'featured': True,
                 'status': 'claimable', 'progress': 180, 'threshold': 180,
                 'winner_thumbnail': '', 'winner_rarity': '', 'bonus_minutes': 0, 'is_duplicate': False},
                {'id': 'daily-1', 'name': 'Daily Reward', 'recurrence': 'daily', 'featured': False,
                 'status': 'claimed', 'progress': 60, 'threshold': 60,
                 'winner_thumbnail': '', 'winner_rarity': 'common', 'bonus_minutes': 25, 'is_duplicate': True},
            ],
        }
        self.assertIn('Lv.65（26%）', kick_ui.format_gamification_summary(ov))
        self.assertIn('1件', kick_ui.format_gamification_summary(ov))
        self.panel.set_gamification(ov)
        self.assertIn('連続 120日', self.panel.gamification_var.get())

        claimed = []
        auto_flags = []
        self.app.kick_claim_reward = lambda cid, challenge=None, auto=False: claimed.append((cid, auto))
        self.app.kick_set_auto_claim = auto_flags.append
        win = kick_ui.KickRewardsWindow(self.root, self.app)
        self.addCleanup(win.close)
        win.set_overview(ov)
        self.root.update()
        self.assertIn('Lv.65', win.level_var.get())
        self.assertIn('4146 / 15913 XP', win.xp_var.get())
        win.auto_claim_var.set(False)
        win._toggle_auto_claim()
        self.assertEqual(auto_flags, [False])
        win._claim('xmas-1', ov['challenges'][0])
        self.assertEqual(claimed, [('xmas-1', False)])
