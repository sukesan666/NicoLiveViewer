"""The TwitCasting tab and its discovery window.

Discovery (stage 3) is a separate window opened from the tab's
「番組を探す」 button, like Niconico/Kick.  It reads the official API only
when the window is opened or the user presses refresh/search -- never on
a timer, and without credentials it only shows the setup guidance.  Login (stage 4)
uses OAuth Implicit with a loopback callback; comment posting always asks
for confirmation showing the destination and text first.
"""
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk
import queue
import secrets
import time
import threading
import webbrowser

from .catalog import thumbnail_bytes
from .discovery_ui import thumbnail_png
from .i18n import tr
from .layout import ScrollableTree, zoom_factor
from .twitcasting import (COMMENT_POST_MAX_CHARS, OAUTH_CALLBACK_URL,
                          OAuthCallbackReceiver, TwitCastingApiClient,
                          TwitCastingCredentialStore, TwitCastingError,
                          TwitCastingTokenStore, filter_discovery_rows,
                          oauth_authorize_url, parse_user)

DEVELOPER_URL = 'https://twitcasting.tv/developer.php'

STATE_LABELS = {'playing': '再生中', 'reconnecting': '再接続中', 'ended': '配信終了'}


def twitcasting_state_label(state):
    """Japanese source text for a TwitCastingPlayer state (pass through tr())."""
    return STATE_LABELS.get(state, '再生中')


def _attach_entry_menu(entry):
    menu = tk.Menu(entry, tearoff=False)
    menu.add_command(label=tr('切り取り'), command=lambda: entry.event_generate('<<Cut>>'))
    menu.add_command(label=tr('コピー'), command=lambda: entry.event_generate('<<Copy>>'))
    menu.add_command(label=tr('貼り付け'), command=lambda: entry.event_generate('<<Paste>>'))

    def show(event):
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    entry.bind('<Button-3>', show)
    entry.bind('<Shift-F10>', show)


class TwitCastingPanel(ttk.Frame):
    """Laid out like the Kick tab."""

    REFRESH_MS = 2000

    def __init__(self, parent, app):
        super().__init__(parent, padding=24)
        self.app = app
        family = tkfont.nametofont('TkDefaultFont').actual('family')
        self.url = tk.StringVar(self)
        row = ttk.Frame(self)
        row.pack(fill='x')
        self.url_entry = ttk.Entry(row, textvariable=self.url, font=(family, 12))
        self.url_entry.pack(side='left', fill='x', expand=True, padx=(0, 10))
        self.url_entry.bind('<Return>', lambda e: self.play_url())
        _attach_entry_menu(self.url_entry)
        ttk.Button(row, text=tr('▶ 再生'), style='Accent.TButton',
                   command=self.play_url).pack(side='left')
        ttk.Label(self, text=tr('ツイキャスの配信者名またはURLを入力して再生できます。'),
                  style='Muted.TLabel', wraplength=920).pack(anchor='w', pady=(12, 0))
        # Like the Niconico/Kick tabs, discovery is a separate window
        # opened from this button, not a section squeezed into the tab.
        nav = ttk.Frame(self)
        nav.pack(fill='x', pady=(12, 4))
        ttk.Button(nav, text=tr('番組を探す'),
                   command=self.open_discovery).pack(side='left', padx=(0, 8))
        ttk.Button(nav, text=tr('サポート中を更新'),
                   command=self.refresh_supporting).pack(side='left', padx=(0, 8))
        self.notify_status = tk.StringVar(self)
        ttk.Label(nav, textvariable=self.notify_status,
                  style='Muted.TLabel', wraplength=640).pack(
                      side='left', fill='x', expand=True)
        self._build_login(family)
        ttk.Label(self, text=tr('再生中'), font=(family, 13, 'bold')).pack(anchor='w', pady=(16, 8))
        footer = ttk.Frame(self)
        footer.pack(side='bottom', fill='x')
        frame = ScrollableTree(self, columns=('badge', 'title', 'state'),
                               show='tree headings', selectmode='browse', height=5)
        frame.pack(fill='both', expand=True)
        self.tree = frame.tree
        self.tree.heading('#0', text=tr('配信者'), anchor='w')
        self.tree.column('#0', width=210, minwidth=120, stretch=False)
        for key, label, width in [('badge', '種別', 80), ('title', '番組', 470),
                                  ('state', '状態', 160)]:
            self.tree.heading(key, text=tr(label))
            self.tree.column(key, width=width, minwidth=50, stretch=key == 'title')
        self.tree.bind('<Button-3>', self._context)
        controls = ttk.Frame(footer)
        controls.pack(fill='x', pady=(12, 10))
        ttk.Button(controls, text=tr('停止'), command=self.stop_selected).pack(side='left', padx=(0, 7))
        ttk.Button(controls, text=tr('既定のブラウザで表示する'),
                   command=self.open_selected).pack(side='left', padx=(0, 7))
        ttk.Button(controls, text=tr('コメント表示切替'),
                   command=self.toggle_comments_selected).pack(side='left', padx=(0, 7))
        ttk.Label(footer, textvariable=app.status, style='Muted.TLabel',
                  wraplength=950).pack(anchor='w', pady=(6, 0))
        self._shown = None
        self._closed = False
        self.discovery_window = None
        self._login_busy = False
        self._login_receiver = None
        self._login_queue = queue.Queue()
        self._post_busy = False
        self._post_queue = queue.Queue()
        self._update_login_status()
        self.notify_status.set(tr(
            '配信開始通知: ログインすると、サポート中の配信開始を通知します。'))
        self.bind('<Destroy>', lambda e: self.close() if e.widget is self else None, add='+')
        self._timer = self.after(0, self._tick)

    def open_discovery(self):
        if self.discovery_window is not None and self.discovery_window.alive:
            self.discovery_window.show()
            return self.discovery_window
        self.discovery_window = TwitCastingDiscoveryWindow(
            self.winfo_toplevel(), self)
        return self.discovery_window

    # --- login and comment posting (stage 4) ---------------------------
    def _token_store(self):
        store = getattr(self.app, 'store', None)
        directory = getattr(store, 'directory', None)
        if directory is None:
            return None
        return TwitCastingTokenStore(directory / 'twitcasting-token.dat')

    def _login(self):
        """Saved login dict when present and unexpired, else {}."""
        store = self._token_store()
        if store is None:
            return {}
        login = store.load()
        if login and login.get('expires_at', 0) <= time.time():
            store.delete()
            return {}
        return login

    def _build_login(self, family):
        ttk.Label(self, text=tr('ログインとコメント投稿'),
                  font=(family, 13, 'bold')).pack(anchor='w', pady=(16, 8))
        row = ttk.Frame(self)
        row.pack(fill='x')
        self.login_button = ttk.Button(
            row, text=tr('ツイキャスにログイン'), command=self.start_login)
        self.login_button.pack(side='left', padx=(0, 7))
        self.logout_button = ttk.Button(
            row, text=tr('ログアウト'), command=self.logout)
        self.logout_button.pack(side='left', padx=(0, 10))
        self.login_status = tk.StringVar(self)
        ttk.Label(row, textvariable=self.login_status,
                  style='Muted.TLabel', wraplength=640).pack(
                      side='left', fill='x', expand=True)
        callback = ttk.Frame(self)
        callback.pack(fill='x', pady=(8, 0))
        ttk.Label(callback, text=tr('Callback URL（アプリ登録時）')).pack(
            side='left', padx=(0, 6))
        callback_entry = ttk.Entry(callback, width=52)
        callback_entry.insert(0, OAUTH_CALLBACK_URL)
        callback_entry.configure(state='readonly')
        callback_entry.pack(side='left')
        post = ttk.Frame(self)
        post.pack(fill='x', pady=(10, 0))
        self.comment = tk.StringVar(self)
        self.comment_entry = ttk.Entry(
            post, textvariable=self.comment, font=(family, 12))
        self.comment_entry.pack(side='left', fill='x', expand=True,
                                padx=(0, 10))
        self.comment_entry.bind('<Return>', lambda e: self.post_comment())
        _attach_entry_menu(self.comment_entry)
        self.post_button = ttk.Button(
            post, text=tr('コメントを投稿'), style='Accent.TButton',
            command=self.post_comment)
        self.post_button.pack(side='left')
        ttk.Label(self, text=tr(
            '「再生中」で選んだ配信へ投稿します。送る前に、送り先と中身を'
            '確認する画面が出ます（1〜140文字）。'),
            style='Muted.TLabel', wraplength=920).pack(anchor='w', pady=(6, 0))

    def _update_login_status(self):
        login = self._login()
        if login:
            who = login.get('screen_id') or login.get('name') or ''
            expires = time.strftime(
                '%Y-%m-%d', time.localtime(login.get('expires_at', 0)))
            self.login_status.set(tr(
                'ログイン済み: {0}（有効期限 {1}）').format(who, expires))
        else:
            self.login_status.set(tr(
                '未ログインです。コメント投稿にはログインが必要です。'
                'アプリ登録のScopeは書き込み可（Write）にしてください。'))
        busy = getattr(self, '_login_busy', False)
        self.login_button.configure(
            state='disabled' if busy or login else 'normal')
        self.logout_button.configure(
            state='normal' if login and not busy else 'disabled')

    def start_login(self):
        if self._login_busy:
            return
        store = self._credential_store()
        client_id, _secret = store.load() if store is not None else ('', '')
        if not client_id:
            self.app.status.set(tr(
                'ツイキャスのログインには、開発者ページでアプリを登録して'
                'ClientIDを設定する必要があります。'))
            return
        state = secrets.token_urlsafe(32)
        try:
            url = oauth_authorize_url(client_id, state)
            receiver = OAuthCallbackReceiver(state).start()
        except TwitCastingError as exc:
            self.app.status.set(tr(str(exc)))
            return
        self._login_busy = True
        self._login_receiver = receiver
        self._update_login_status()
        self.login_status.set(tr(
            'ブラウザでツイキャスの許可画面を開きました。'
            '許可するとこのアプリに戻ります。'))
        token_store = self._token_store()

        def work():
            try:
                token, expires_in = receiver.wait(timeout=300)
                client = TwitCastingApiClient(access_token=token)
                user, _remaining = client.verify_credentials()
                if token_store is None:
                    raise TwitCastingError(
                        'ツイキャスのログインを保存できませんでした。')
                token_store.save(token, time.time() + expires_in,
                                 user_id=user.get('user_id', ''),
                                 screen_id=user.get('screen_id', ''),
                                 name=user.get('name', ''))
                self._login_queue.put(('', user.get('screen_id', '')))
            except TwitCastingError as exc:
                self._login_queue.put((str(exc), ''))
            except Exception:
                self._login_queue.put(
                    ('ツイキャスのログインに失敗しました。', ''))

        threading.Thread(target=work, daemon=True,
                         name='twitcasting-login').start()
        webbrowser.open(url)
        self.after(200, self._poll_login)

    def _poll_login(self):
        if self._closed:
            return
        try:
            error, _screen_id = self._login_queue.get_nowait()
        except queue.Empty:
            self.after(200, self._poll_login)
            return
        self._login_busy = False
        self._login_receiver = None
        self._update_login_status()
        if self.discovery_window is not None and self.discovery_window.alive:
            self.discovery_window._update_discovery_hint()
        if error:
            self.app.status.set(tr(error))
        else:
            self.app.status.set(tr('ツイキャスにログインしました。'))
            self.refresh_supporting()

    def logout(self):
        store = self._token_store()
        if store is not None:
            store.delete()
        self._update_login_status()
        if self.discovery_window is not None and self.discovery_window.alive:
            self.discovery_window._update_discovery_hint()
        self.app.status.set(tr(
            'ツイキャスからログアウトしました（このPCのトークンを削除）。'))
        stop = getattr(self.app, 'twitcasting_stop_notifications', None)
        if stop is not None:
            stop()

    def post_comment(self):
        if self._post_busy:
            return
        login = self._login()
        if not login:
            self.app.status.set(tr('ツイキャスにログインしてください。'))
            self._update_login_status()
            return
        user = self.selected_user()
        stream = dict(self.app.twitcasting_running()).get(user, {})
        if not user or not stream:
            self.app.status.set(tr(
                'コメントを投稿する配信を「再生中」から選んでください。'))
            return
        movie_id = str(stream.get('movie_id') or '')
        if not movie_id.isdigit():
            self.app.status.set(tr(
                'コメントを投稿する配信を確認できませんでした。'))
            return
        comment = self.comment.get().strip()
        if not comment or len(comment) > COMMENT_POST_MAX_CHARS:
            self.app.status.set(tr('コメントは1〜140文字で入力してください。'))
            return
        destination = stream.get('author') or user
        title = stream.get('title') or ''
        # Always confirm destination and text before writing as the user.
        confirmed = messagebox.askyesno(
            tr('ツイキャスへコメント投稿'),
            tr('次の内容で投稿しますか？\n\n送り先: {0}（{1}）\n'
               '番組: {2}\n\n{3}').format(destination, user, title, comment),
            parent=self)
        if not confirmed:
            return
        self._post_busy = True
        self.post_button.configure(state='disabled')
        token = login['access_token']

        def work():
            try:
                client = TwitCastingApiClient(access_token=token)
                _comment_id, remaining = client.post_comment(
                    movie_id, comment)
                self._post_queue.put(('', remaining))
            except TwitCastingError as exc:
                self._post_queue.put((str(exc), None))
            except Exception:
                self._post_queue.put(
                    ('ツイキャスへコメントを投稿できませんでした。', None))

        threading.Thread(target=work, daemon=True,
                         name='twitcasting-post').start()
        self.after(100, self._poll_post)

    def _poll_post(self):
        if self._closed:
            return
        try:
            error, remaining = self._post_queue.get_nowait()
        except queue.Empty:
            self.after(100, self._poll_post)
            return
        self._post_busy = False
        self.post_button.configure(state='normal')
        if error:
            self.app.status.set(tr(error))
            return
        self.comment.set('')
        message = tr('ツイキャスへコメントを投稿しました。')
        if remaining is not None:
            message += ' ' + tr('APIの残り回数: {0}').format(remaining)
        self.app.status.set(message)


    def refresh_supporting(self):
        # Manual refresh only: the supporting list is never polled.
        refresh = getattr(self.app, 'twitcasting_refresh_notifications', None)
        if refresh is not None:
            refresh(manual=True)

    def play_url(self):
        user = parse_user(self.url.get())
        if not user:
            self.app.status.set(tr('ツイキャスの配信者名またはURLを確認してください。'))
            return
        self.app.twitcasting_play_user(user)

    def _tick(self):
        if self._closed:
            return
        try:
            self.refresh()
            self._timer = self.after(self.REFRESH_MS, self._tick)
        except tk.TclError:
            self._closed = True

    def refresh(self):
        playing = self.app.twitcasting_running()
        key = tuple((user, stream.get('title', ''), stream.get('state', 'playing'),
                     bool(stream.get('comments_visible', True)))
                    for user, stream in playing)
        if key == self._shown:
            return
        self._shown = key
        selected = self.selected_user()
        self.tree.delete(*self.tree.get_children())
        for user, stream in playing:
            state = tr(twitcasting_state_label(stream.get('state')))
            if not stream.get('comments_visible', True):
                state += '（' + tr('コメント非表示') + '）'
            self.tree.insert('', 'end', iid=user, text=stream.get('author', user),
                             values=(tr('ツイキャス'), stream.get('title', ''), state))
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)

    def selected_user(self):
        selection = self.tree.selection()
        return selection[0] if selection else ''

    def stop_selected(self):
        user = self.selected_user()
        if user:
            self.app.twitcasting_stop(user)
            self.refresh()

    def open_selected(self):
        user = self.selected_user()
        if user:
            webbrowser.open('https://twitcasting.tv/' + user)

    def toggle_comments_selected(self):
        user = self.selected_user()
        if not user:
            self.app.status.set(tr('コメントを切り替える配信を「再生中」から選んでください。'))
            return
        self.app.twitcasting_toggle_comments(user)
        self.refresh()

    def _context(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        self.tree.selection_set(row)
        self.tree.focus(row)
        menu = tk.Menu(self.tree, tearoff=False)
        visible = dict(self.app.twitcasting_running()).get(row, {}).get('comments_visible', True)
        menu.add_command(label=tr('コメントを隠す') if visible else tr('コメントを表示'),
                         command=self.toggle_comments_selected)
        menu.add_command(label=tr('既定のブラウザで表示する'), command=self.open_selected)
        menu.add_command(label=tr('コメントを投稿'),
                         command=lambda: self.comment_entry.focus_set())
        menu.add_separator()
        menu.add_command(label=tr('停止'), command=self.stop_selected)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.discovery_window is not None:
            self.discovery_window.close()
            self.discovery_window = None
        if self._login_receiver is not None:
            self._login_receiver.close()
        try:
            self.after_cancel(self._timer)
        except tk.TclError:
            pass


class TwitCastingDiscoveryWindow(ttk.Frame):
    """Separate discovery window, like the Niconico/Kick ones.

    The tab itself only has the 「番組を探す」 button; embedding this
    whole screen in the tab squeezed it out of view.  Without API
    credentials the tabs/list/filter/sort still show, with the setup
    guidance, and nothing is fetched.
    """

    def __init__(self, root, panel):
        self.window = tk.Toplevel(root)
        self.window.title(tr('ツイキャス — 番組を探す'))
        self.window.geometry('1000x680')
        self.window.minsize(740, 480)
        super().__init__(self.window, padding=16)
        self.pack(fill='both', expand=True)
        self.panel = panel
        self.app = panel.app
        self._closed = False
        self._discovery_rows = []
        self._discovery_shown = []
        self._discovery_remaining = None
        self._discovery_images = {}
        self._thumb_queue = queue.Queue()
        self._thumb_cancel = threading.Event()
        self._discovery_busy = False
        self._discovery_opened = False
        self._discovery_queue = queue.Queue()
        family = tkfont.nametofont('TkDefaultFont').actual('family')
        self._build_discovery(family)
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.window.bind('<Destroy>',
                         lambda e: self._destroyed()
                         if e.widget is self.window else None, add='+')
        # Opening the window is the fetch trigger (never a timer);
        # without credentials only the guidance shows.
        self._discovery_opened = True
        if self._has_credentials():
            self.refresh_discovery()

    @property
    def alive(self):
        try:
            return bool(self.window.winfo_exists())
        except tk.TclError:
            return False

    def show(self):
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()

    def _destroyed(self):
        self._closed = True
        self._thumb_cancel.set()

    def close(self):
        self._destroyed()
        try:
            self.window.destroy()
        except tk.TclError:
            pass

    def _credential_store(self):
        store = getattr(self.app, 'store', None)
        directory = getattr(store, 'directory', None)
        if directory is None:
            return None
        return TwitCastingCredentialStore(directory / 'twitcasting-api.dat')

    def _build_discovery(self, family):
        # Laid out like the Niconico/Kick discovery screens: category
        # tabs, a search bar with load/refresh, local filters and sort,
        # then a tall list whose first column carries the thumbnail.
        ttk.Label(self, text=tr('番組を探す'), font=(family, 13, 'bold')).pack(anchor='w', pady=(0, 8))
        self.discovery_book = ttk.Notebook(self)
        self.discovery_book.pack(fill='x')
        self._discovery_tabs = [('recommend', 'おすすめ'), ('new', '新着'),
                                ('word', '検索')]
        for _value, label in self._discovery_tabs:
            self.discovery_book.add(ttk.Frame(self.discovery_book),
                                    text=tr(label))
        self.discovery_type = tk.StringVar(self, value='recommend')
        self._discovery_tab_guard = False
        self.discovery_book.bind('<<NotebookTabChanged>>',
                                 self._on_discovery_tab)
        controls = ttk.Frame(self)
        controls.pack(fill='x', pady=(8, 0))
        self.search_word = tk.StringVar(self)
        word_entry = ttk.Entry(controls, textvariable=self.search_word)
        word_entry.pack(side='left', fill='x', expand=True)
        word_entry.bind('<Return>', lambda e: self.search_discovery())
        _attach_entry_menu(word_entry)
        ttk.Button(controls, text=tr('検索'),
                   command=self.search_discovery).pack(side='left', padx=(8, 0))
        ttk.Button(controls, text=tr('読み込み / 更新'),
                   command=self.refresh_discovery).pack(side='left', padx=(6, 0))
        ttk.Button(controls, text=tr('ブラウザで表示'),
                   command=lambda: webbrowser.open(
                       'https://twitcasting.tv/')).pack(side='left', padx=(6, 0))
        filters = ttk.Frame(self)
        filters.pack(fill='x', pady=(8, 4))
        ttk.Label(filters, text=tr('絞り込み')).pack(side='left')
        self.discovery_filter = tk.StringVar(self)
        filter_entry = ttk.Entry(filters, textvariable=self.discovery_filter,
                                 width=20)
        filter_entry.pack(side='left', padx=4)
        filter_entry.bind('<Return>', lambda e: self._render_discovery())
        _attach_entry_menu(filter_entry)
        ttk.Button(filters, text=tr('絞り込み'),
                   command=self._render_discovery).pack(side='left')
        ttk.Label(filters, text=tr('並び替え')).pack(side='left', padx=(12, 0))
        self._discovery_sorts = [('recommend', 'おすすめ順'),
                                 ('viewers', '視聴者数順'),
                                 ('comments', 'コメント数順'),
                                 ('newest', '新着順')]
        self.discovery_sort_label = tk.StringVar(
            self, value=tr(self._discovery_sorts[0][1]))
        sort_box = ttk.Combobox(
            filters, textvariable=self.discovery_sort_label, width=14,
            values=[tr(label) for _value, label in self._discovery_sorts],
            state='readonly')
        sort_box.pack(side='left', padx=4)
        sort_box.bind('<<ComboboxSelected>>',
                      lambda e: self._render_discovery())
        self.discovery_status = tk.StringVar(self)
        ttk.Label(self, textvariable=self.discovery_status,
                  style='Muted.TLabel', wraplength=920).pack(
                      anchor='w', pady=(2, 0))
        ttk.Label(self, text=tr('おすすめ・新着・検索結果（ダブルクリックで再生）')).pack(anchor='w', pady=(4, 4))
        style = ttk.Style(self)
        style.configure('TwitCastingDiscovery.Treeview',
                        rowheight=int(62 * zoom_factor(self)))
        frame = ScrollableTree(
            self,
            columns=('author', 'viewers', 'comments', 'elapsed',
                     'category', 'state'),
            show='tree headings', selectmode='browse', height=6,
            style='TwitCastingDiscovery.Treeview')
        frame.pack(fill='both', expand=True)
        self.discovery_tree = frame.tree
        self.discovery_tree.heading('#0', text=tr('番組 / ユーザー'), anchor='w')
        self.discovery_tree.column('#0', width=380, minwidth=220, stretch=True)
        for key, label, width in [('author', '配信者', 160),
                                  ('viewers', '視聴者', 70),
                                  ('comments', 'コメント数', 80),
                                  ('elapsed', '経過', 70),
                                  ('category', 'カテゴリ／タグ', 200),
                                  ('state', '状態', 130)]:
            self.discovery_tree.heading(key, text=tr(label))
            self.discovery_tree.column(key, width=width, minwidth=50,
                                       stretch=key == 'category')
        self.discovery_tree.bind('<Double-1>',
                                 lambda e: self.play_discovery_selected())
        self.discovery_tree.bind('<Return>',
                                 lambda e: self.play_discovery_selected())
        self.discovery_tree.bind('<Button-3>', self._discovery_context)
        api = ttk.Frame(self)
        api.pack(fill='x', pady=(10, 0))
        ttk.Label(api, text='ClientID').pack(side='left', padx=(0, 6))
        self.client_id = tk.StringVar(self)
        ttk.Entry(api, textvariable=self.client_id, width=24, show='*').pack(side='left', padx=(0, 10))
        ttk.Label(api, text='ClientSecret').pack(side='left', padx=(0, 6))
        self.client_secret = tk.StringVar(self)
        ttk.Entry(api, textvariable=self.client_secret, width=24, show='*').pack(side='left', padx=(0, 10))
        ttk.Button(api, text=tr('API設定を保存'), command=self.save_api_credentials).pack(side='left', padx=(0, 7))
        ttk.Button(api, text=tr('API設定を削除'), command=self.delete_api_credentials).pack(side='left', padx=(0, 7))
        ttk.Button(api, text=tr('開発者ページを開く'),
                   command=lambda: webbrowser.open(DEVELOPER_URL)).pack(side='left')
        self._update_discovery_hint()

    def _on_discovery_tab(self, _event=None):
        # Tab switches are user actions, like pressing refresh; the list
        # is never fetched on a timer.
        if self._discovery_tab_guard or not getattr(self, '_discovery_opened', False):
            return
        value = self._discovery_tabs[
            self.discovery_book.index('current')][0]
        self.discovery_type.set(value)
        if value == 'word' and not self.search_word.get().strip():
            self.discovery_status.set(tr('検索語を入力してください。'))
            return
        self.refresh_discovery()

    def _has_credentials(self):
        if self.panel._login():
            return True
        store = self._credential_store()
        if store is None:
            return False
        client_id, _secret = store.load()
        return bool(client_id)

    def _update_discovery_hint(self):
        if self._has_credentials():
            self.discovery_status.set(tr(
                'ダブルクリックで再生できます。一覧は開いた時と更新・検索の時だけ取得します。'))
        else:
            self.discovery_status.set(tr(
                '番組探しには公式APIの設定が必要です。開発者ページでアプリを登録し、'
                'ClientIDとClientSecretを入力して保存してください。'
                '値はこのPCに暗号化して保存され、画面には表示されません。'))

    def save_api_credentials(self):
        store = self._credential_store()
        if store is None:
            self.app.status.set(tr('API設定を保存できませんでした。'))
            return
        try:
            store.save(self.client_id.get(), self.client_secret.get())
        except (TwitCastingError, OSError) as exc:
            self.app.status.set(tr(str(exc)))
            return
        finally:
            self.client_id.set('')
            self.client_secret.set('')
        self.app.status.set(tr('ツイキャスのAPI設定を保存しました。'))
        self.refresh_discovery()

    def delete_api_credentials(self):
        store = self._credential_store()
        if store is not None:
            store.delete()
        self.client_id.set('')
        self.client_secret.set('')
        self._discovery_rows = []
        self._discovery_shown = []
        self._discovery_remaining = None
        self._discovery_images = {}
        self._thumb_cancel.set()
        self.discovery_tree.delete(*self.discovery_tree.get_children())
        self._update_discovery_hint()
        self.app.status.set(tr('ツイキャスのAPI設定を削除しました。'))

    def refresh_discovery(self):
        value = self.discovery_type.get()
        if value == 'word':
            self.search_discovery()
            return
        self._start_discovery(value, '')

    def search_discovery(self):
        word = self.search_word.get().strip()
        if not word:
            self.app.status.set(tr('ツイキャスの検索ワードを入力してください。'))
            return
        self.discovery_type.set('word')
        self._discovery_tab_guard = True
        try:
            self.discovery_book.select(2)
        finally:
            self._discovery_tab_guard = False
        self._start_discovery('word', word)

    def _start_discovery(self, search_type, context):
        if self._discovery_busy:
            return
        login = self.panel._login()
        store = self._credential_store()
        client_id, client_secret = store.load() if store else ('', '')
        if not client_id and not login:
            self._update_discovery_hint()
            self.app.status.set(tr(
                'ツイキャスの番組探しには、開発者ページでアプリを登録して'
                'ClientIDとClientSecretを設定する必要があります。'))
            return
        self._discovery_busy = True
        self.discovery_status.set(tr('ツイキャスの番組一覧を取得しています…'))

        def work():
            try:
                client = TwitCastingApiClient(
                    client_id=client_id, client_secret=client_secret,
                    access_token=login.get('access_token', ''))
                rows, remaining = client.search_lives(search_type, context)
                self._discovery_queue.put((rows, remaining, ''))
            except TwitCastingError as exc:
                self._discovery_queue.put((None, None, str(exc)))
            except Exception:
                self._discovery_queue.put(
                    (None, None, 'ツイキャスの番組一覧を取得できませんでした。'))

        threading.Thread(target=work, daemon=True).start()
        self.after(100, self._poll_discovery)

    def _poll_discovery(self):
        if self._closed:
            return
        try:
            rows, remaining, error = self._discovery_queue.get_nowait()
        except queue.Empty:
            self.after(100, self._poll_discovery)
            return
        self._discovery_busy = False
        if error:
            self.discovery_status.set(tr(error))
            self.app.status.set(tr(error))
            return
        self._discovery_rows = rows
        self._discovery_remaining = remaining
        self._render_discovery()

    def _discovery_sort(self):
        label = self.discovery_sort_label.get()
        for value, text in self._discovery_sorts:
            if label == tr(text):
                return value
        return 'recommend'

    @staticmethod
    def _elapsed_label(row):
        seconds = int(row.get('duration') or 0)
        if seconds <= 0 and row.get('created'):
            seconds = max(0, int(time.time()) - int(row['created']))
        if seconds <= 0:
            return ''
        hours, rest = divmod(seconds, 3600)
        minutes = rest // 60
        return f'{hours}:{minutes:02d}' if hours else tr('{0}分').format(minutes)

    def _render_discovery(self):
        """Redraw from fetched rows; filtering/sorting stays local."""
        shown = filter_discovery_rows(
            self._discovery_rows, self.discovery_filter.get(),
            self._discovery_sort())
        self._discovery_shown = shown
        self._thumb_cancel.set()
        self._thumb_cancel = cancel = threading.Event()
        self.discovery_tree.delete(*self.discovery_tree.get_children())
        for index, row in enumerate(shown):
            if row.get('protected'):
                state = tr('合言葉付き（対象外）')
            elif row.get('membership'):
                state = tr('メンバー限定（対象外）')
            else:
                state = tr('配信中')
                if row.get('collabo'):
                    state += '・' + tr('コラボ')
            title = row.get('title', '')
            subtitle = row.get('subtitle', '')
            if subtitle and subtitle != title:
                title = f'{title} ｜ {subtitle}' if title else subtitle
            category = row.get('category', '')
            tags = ' '.join(row.get('tags') or [])
            self.discovery_tree.insert(
                '', 'end', iid=str(index), text=title,
                values=(row.get('author', row.get('user', '')),
                        row.get('viewers', 0), row.get('comments', 0),
                        self._elapsed_label(row),
                        ' '.join(part for part in (category, tags) if part),
                        state))
            image = self._discovery_images.get(row.get('thumbnail', ''))
            if image is not None:
                self.discovery_tree.item(str(index), image=image)
        self._load_discovery_thumbnails(shown, cancel)
        remaining = getattr(self, '_discovery_remaining', None)
        if not self._discovery_rows:
            message = tr('該当するライブ配信が見つかりませんでした。')
        elif len(shown) != len(self._discovery_rows):
            message = tr('ツイキャスの番組一覧 {0}件中 {1}件を表示しています。').format(
                len(self._discovery_rows), len(shown))
        else:
            message = tr('ツイキャスの番組一覧を取得しました（{0}件）。').format(
                len(shown))
        ffmpeg = (getattr(self.app, 'settings', {}) or {}).get(
            'ffmpeg_path', '')
        if shown and not ffmpeg:
            message += tr('  サムネイル表示には設定でFFmpegを指定してください。')
        if remaining is not None:
            message += ' ' + tr('APIの残り回数: {0}').format(remaining)
        self.discovery_status.set(message)

    def _load_discovery_thumbnails(self, shown, cancel):
        # Same pattern as the Niconico list: disk cache first, then
        # downloads, converted to 96x54 PNGs off the Tk thread.
        ffmpeg = (getattr(self.app, 'settings', {}) or {}).get(
            'ffmpeg_path', '')
        wanted = []
        for index, row in enumerate(shown[:50]):
            url = row.get('thumbnail', '')
            if url and url not in self._discovery_images:
                wanted.append((str(index), url))
        if not wanted or not ffmpeg:
            return

        def work():
            missing = []
            for iid, url in wanted:
                if cancel.is_set():
                    return
                try:
                    raw = thumbnail_bytes(url, cache_only=True)
                except Exception:
                    raw = None
                if raw:
                    png = thumbnail_png(raw, ffmpeg)
                    if png:
                        self._thumb_queue.put((iid, url, png))
                        continue
                missing.append((iid, url))
            for iid, url in missing:
                if cancel.is_set():
                    return
                try:
                    raw = thumbnail_bytes(url, cancel=cancel)
                except Exception:
                    raw = None
                if raw:
                    png = thumbnail_png(raw, ffmpeg)
                    if png and not cancel.is_set():
                        self._thumb_queue.put((iid, url, png))

        threading.Thread(target=work, daemon=True,
                         name='twitcasting-thumbnails').start()
        self.after(100, self._poll_thumbnails)

    def _poll_thumbnails(self):
        if self._closed:
            return
        try:
            while True:
                iid, url, png = self._thumb_queue.get_nowait()
                try:
                    image = tk.PhotoImage(data=png, master=self)
                except tk.TclError:
                    continue
                self._discovery_images[url] = image
                try:
                    current = self._discovery_shown[int(iid)]
                except (ValueError, IndexError):
                    current = {}
                if (current.get('thumbnail') == url
                        and self.discovery_tree.exists(iid)):
                    self.discovery_tree.item(iid, image=image)
        except queue.Empty:
            pass
        if not self._thumb_cancel.is_set():
            self.after(200, self._poll_thumbnails)

    def _discovery_context(self, event):
        row = self.discovery_tree.identify_row(event.y)
        if not row:
            return
        self.discovery_tree.selection_set(row)
        self.discovery_tree.focus(row)
        selected = self._selected_discovery_row()
        if not selected:
            return
        menu = tk.Menu(self.discovery_tree, tearoff=False)
        menu.add_command(label=tr('▶ 再生'),
                         command=self.play_discovery_selected)
        menu.add_command(
            label=tr('既定のブラウザで表示する'),
            command=lambda user=selected['user']: webbrowser.open(
                'https://twitcasting.tv/' + user))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _selected_discovery_row(self):
        selection = self.discovery_tree.selection()
        if not selection:
            return None
        try:
            index = int(selection[0])
        except ValueError:
            return None
        rows = self._discovery_shown or self._discovery_rows
        return rows[index] if 0 <= index < len(rows) else None

    def play_discovery_selected(self):
        row = self._selected_discovery_row()
        if not row:
            return
        if row.get('protected') or row.get('membership'):
            self.app.status.set(tr(
                '合言葉付き・メンバー限定の配信は対象外です。'))
            return
        self.app.twitcasting_play_user(row['user'])

