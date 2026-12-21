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
from .layout import ScrollableTree, enable_tree_sorting, reapply_tree_sort, zoom_factor, PageFrame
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
    """Laid out like the Niconico tab.

    URL box and play button on top; 番組を探す / サポート中を更新 with
    ログイン on the right; the 再生中 list; then details, playback controls
    (停止, コメント投稿, ブラウザ, コメント, 音量, 消音), the status line and
    the notification line.  Login and posting open small windows of their
    own, like the Niconico account and post windows.
    """

    REFRESH_MS = 2000

    def __init__(self, parent, app):
        super().__init__(parent, padding=24)
        self.app = app
        family = tkfont.nametofont('TkDefaultFont').actual('family')
        self.url = tk.StringVar(self)
        self.comment = tk.StringVar(self)
        self.login_status = tk.StringVar(self)
        self.notify_status = tk.StringVar(self)
        self.detail = tk.StringVar(self)
        self.comments_on = tk.BooleanVar(self, value=True)
        self.volume = tk.DoubleVar(self, value=100)
        self.muted = tk.BooleanVar(self, value=False)
        self.login_button = self.logout_button = None
        self.post_button = self.comment_entry = None
        self.login_window = self.post_window = None
        row = ttk.Frame(self)
        row.pack(fill='x')
        self.url_entry = ttk.Entry(row, textvariable=self.url, font=(family, 12))
        self.url_entry.pack(side='left', fill='x', expand=True, padx=(0, 10))
        self.url_entry.bind('<Return>', lambda e: self.play_url())
        _attach_entry_menu(self.url_entry)
        ttk.Button(row, text=tr('▶ 再生'), style='Accent.TButton',
                   command=self.play_url).pack(side='left')
        nav = ttk.Frame(self)
        nav.pack(fill='x', pady=(12, 20))
        ttk.Button(nav, text=tr('番組を探す'), command=self.open_discovery).pack(side='left', padx=(0, 8))
        self.login_button = ttk.Button(nav, text=tr('ログイン'), command=self.open_login)
        self.login_button.pack(side='right')
        ttk.Label(self, text=tr('再生中'), font=(family, 13, 'bold')).pack(anchor='w', pady=(0, 8))
        footer = ttk.Frame(self)
        footer.pack(side='bottom', fill='x')
        frame = ScrollableTree(self, columns=('badge', 'title', 'state'),
                               show='tree headings', selectmode='browse', height=4)
        frame.pack(fill='both', expand=True)
        self.tree = frame.tree
        self.tree.heading('#0', text=tr('配信者'), anchor='w')
        self.tree.column('#0', width=210, minwidth=120, stretch=False, anchor='w')
        for key, label, width in [('badge', '種別', 80), ('title', '番組', 470),
                                  ('state', '状態', 160)]:
            self.tree.heading(key, text=tr(label), anchor='w')
            self.tree.column(key, width=width, minwidth=50, stretch=key == 'title', anchor='w')
        enable_tree_sorting(self.tree)
        self.tree.bind('<<TreeviewSelect>>', lambda e: self.refresh_selection())
        self.tree.bind('<Button-3>', self._context)
        ttk.Label(footer, textvariable=self.detail, style='Muted.TLabel',
                  wraplength=940).pack(anchor='w', pady=(12, 5))
        controls = ttk.Frame(footer)
        controls.pack(fill='x', pady=10)
        for label, command in [(tr('停止'), self.stop_selected),
                               (tr('コメント投稿'), self.open_post),
                               (tr('既定のブラウザで表示する'), self.open_selected)]:
            ttk.Button(controls, text=label, command=command).pack(side='left', padx=(0, 7))
        ttk.Checkbutton(controls, text=tr('コメント'), variable=self.comments_on,
                        command=self._comments_checked).pack(side='left', padx=8)
        ttk.Checkbutton(controls, text=tr('消音'), variable=self.muted,
                        command=self._mute_changed).pack(side='right')
        ttk.Scale(controls, from_=0, to=100, variable=self.volume,
                  command=self._volume_changed, length=110).pack(side='right', padx=8)
        ttk.Label(controls, text=tr('音量')).pack(side='right')
        ttk.Label(footer, textvariable=app.status, style='Muted.TLabel',
                  wraplength=950).pack(anchor='w', pady=(6, 0))
        ttk.Label(footer, textvariable=self.notify_status, style='Muted.TLabel',
                  wraplength=950).pack(anchor='w', pady=(4, 0))
        self._shown = None
        self._closed = False
        self.discovery_window = None
        self._login_busy = False
        self._login_receiver = None
        self._login_queue = queue.Queue()
        self._post_busy = False
        self._post_queue = queue.Queue()
        self._update_login_status()
        self.refresh_selection()
        self.notify_status.set(tr(
            '配信開始通知: ログインすると、サポート中の配信開始を通知します。'))
        self.bind('<Destroy>', lambda e: self.close() if e.widget is self else None, add='+')
        self._timer = self.after(0, self._tick)

    def open_discovery(self):
        if self.discovery_window is not None and self.discovery_window.alive:
            self.discovery_window.show()
            return self.discovery_window
        body = self.app.show_page(tr('ツイキャス — 番組を探す'), 'twitcasting_discovery')
        self.discovery_window = TwitCastingDiscoveryWindow(
            body, self)
        return self.discovery_window

    # --- login and comment posting (stage 4) ---------------------------
    def _token_store(self):
        store = getattr(self.app, 'store', None)
        directory = getattr(store, 'directory', None)
        if directory is None:
            return None
        return TwitCastingTokenStore(directory / 'twitcasting-token.dat')

    def _credential_store(self):
        store = getattr(self.app, 'store', None)
        directory = getattr(store, 'directory', None)
        if directory is None:
            return None
        return TwitCastingCredentialStore(directory / 'twitcasting-api.dat')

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

    # --- small windows, like the Niconico account and post windows -------
    def open_login(self):
        if self.login_window is not None and self.login_window.alive:
            self.login_window.show()
            return self.login_window
        self.login_window = TwitCastingLoginWindow(self.winfo_toplevel(), self)
        self._update_login_status()
        return self.login_window

    def open_post(self):
        user = self.selected_user()
        stream = dict(self.app.twitcasting_running()).get(user, {})
        if not user or not stream:
            self.app.status.set(tr(
                'コメントを投稿する配信を「再生中」から選んでください。'))
            return None
        if not self._login():
            self.app.status.set(tr(
                'コメント投稿は、ツイキャスにログインすると使えます。「ログイン」から設定してください。'))
            return None
        if self.post_window is not None and self.post_window.alive:
            self.post_window.retarget(user, stream)
            return self.post_window
        self.post_window = TwitCastingPostWindow(self.winfo_toplevel(), self, user, stream)
        return self.post_window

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
        try:
            if self.login_button is not None:
                self.login_button.configure(
                    state='disabled' if busy or login else 'normal')
            if self.logout_button is not None:
                self.logout_button.configure(
                    state='normal' if login and not busy else 'disabled')
        except tk.TclError:  # the login window was just closed
            self.login_button = self.logout_button = None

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
        # The open post window keeps its own destination; otherwise use the
        # stream selected in 再生中.
        window = self.post_window
        user = window.user if window is not None and window.alive else self.selected_user()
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
        dialog_parent = window.window if window is not None and window.alive else self
        confirmed = messagebox.askyesno(
            tr('ツイキャスへコメント投稿'),
            tr('次の内容で投稿しますか？\n\n送り先: {0}（{1}）\n'
               '番組: {2}\n\n{3}').format(destination, user, title, comment),
            parent=dialog_parent)
        if not confirmed:
            return
        self._post_busy = True
        self._set_post_button('disabled')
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
        self._set_post_button('normal')
        if error:
            self.app.status.set(tr(error))
            return
        self.comment.set('')
        message = tr('ツイキャスへコメントを投稿しました。')
        if remaining is not None:
            message += ' ' + tr('APIの残り回数: {0}').format(remaining)
        self.app.status.set(message)


    def _set_post_button(self, state):
        try:
            if self.post_button is not None:
                self.post_button.configure(state=state)
        except tk.TclError:  # the post window was just closed
            self.post_button = None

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
        elif playing and not selected:
            self.tree.selection_set(playing[0][0])
        self.refresh_selection()

    def refresh_selection(self):
        user = self.selected_user()
        stream = dict(self.app.twitcasting_running()).get(user) if user else None
        if not stream:
            self.detail.set(tr('再生する配信がここに並びます。配信者名かURLを入れて「▶ 再生」を押してください。'))
            return
        state = tr(twitcasting_state_label(stream.get('state')))
        self.detail.set('  ·  '.join(part for part in (
            stream.get('title') or stream.get('author') or user, state) if part))
        self.comments_on.set(bool(stream.get('comments_visible', True)))
        if 'volume' in stream:
            self.volume.set(stream.get('volume'))
        if 'muted' in stream:
            self.muted.set(bool(stream.get('muted')))

    def _comments_checked(self):
        user = self.selected_user()
        if not user:
            self.comments_on.set(True)
            self.app.status.set(tr('コメントを切り替える配信を「再生中」から選んでください。'))
            return
        stream = dict(self.app.twitcasting_running()).get(user, {})
        if bool(stream.get('comments_visible', True)) != self.comments_on.get():
            self.app.twitcasting_toggle_comments(user)
        self._shown = None
        self.refresh()

    def _volume_changed(self, value):
        user = self.selected_user()
        control = getattr(self.app, 'twitcasting_set_volume', None)
        if user and control is not None:
            control(user, float(value))

    def _mute_changed(self):
        user = self.selected_user()
        control = getattr(self.app, 'twitcasting_set_mute', None)
        if user and control is not None:
            control(user, self.muted.get())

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
        menu.add_command(label=tr('コメント投稿'), command=self.open_post)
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
        for window in (self.login_window, self.post_window):
            if window is not None:
                window.close()
        self.login_window = self.post_window = None
        if self._login_receiver is not None:
            self._login_receiver.close()
        try:
            self.after_cancel(self._timer)
        except tk.TclError:
            pass


class TwitCastingLoginWindow:
    """Login, logout and the app-registration hints, like the Niconico login window."""

    def __init__(self, root, panel):
        self.panel = panel
        self.window = tk.Toplevel(root)
        self.window.title(tr('ツイキャスのログイン'))
        self.window.minsize(520, 230)
        self.window.transient(root)
        frame = ttk.Frame(self.window, padding=16)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, textvariable=panel.login_status, wraplength=520).pack(anchor='w')
        row = ttk.Frame(frame)
        row.pack(fill='x', pady=(12, 0))
        panel.login_button = ttk.Button(row, text=tr('ツイキャスにログイン'),
                                        style='Accent.TButton', command=panel.start_login)
        panel.login_button.pack(side='left', padx=(0, 7))
        panel.logout_button = ttk.Button(row, text=tr('ログアウト'), command=panel.logout)
        panel.logout_button.pack(side='left')
        ttk.Button(row, text=tr('開発者ページを開く'),
                   command=lambda: webbrowser.open(DEVELOPER_URL)).pack(side='right')
        callback = ttk.Frame(frame)
        callback.pack(fill='x', pady=(14, 0))
        ttk.Label(callback, text=tr('Callback URL（アプリ登録時）')).pack(side='left', padx=(0, 6))
        entry = ttk.Entry(callback, width=46)
        entry.insert(0, OAUTH_CALLBACK_URL)
        entry.configure(state='readonly')
        entry.pack(side='left', fill='x', expand=True)
        _attach_entry_menu(entry)
        ttk.Label(frame, style='Muted.TLabel', wraplength=520, text=tr(
            'ログインには、開発者ページで自分のアプリを登録し、「番組を探す」の画面で'
            'ClientIDを保存しておく必要があります。')).pack(anchor='w', pady=(10, 0))
        ttk.Button(frame, text=tr('閉じる'), command=self.close).pack(side='right', pady=(12, 0))
        self.window.protocol('WM_DELETE_WINDOW', self.close)

    @property
    def alive(self):
        try:
            return bool(self.window.winfo_exists())
        except tk.TclError:
            return False

    def show(self):
        self.window.deiconify()
        self.window.lift()

    def close(self):
        self.panel.login_button = self.panel.logout_button = None
        if self.panel.login_window is self:
            self.panel.login_window = None
        try:
            self.window.destroy()
        except tk.TclError:
            pass


class TwitCastingPostWindow:
    """Small posting window, like the Niconico one; posting always confirms first."""

    def __init__(self, root, panel, user, stream):
        self.panel = panel
        self.window = tk.Toplevel(root)
        self.window.title(tr('コメント投稿'))
        self.window.geometry('460x195')
        self.window.minsize(360, 185)
        self.top = tk.BooleanVar(self.window, value=True)
        self.window.attributes('-topmost', True)
        frame = ttk.Frame(self.window, padding=10)
        frame.pack(fill='both', expand=True)
        self.target = tk.StringVar(self.window)
        ttk.Label(frame, textvariable=self.target, wraplength=430).pack(anchor='w')
        family = tkfont.nametofont('TkDefaultFont').actual('family')
        panel.comment_entry = ttk.Entry(frame, textvariable=panel.comment, font=(family, 11))
        panel.comment_entry.pack(fill='x', pady=6)
        panel.comment_entry.bind('<Return>', lambda e: panel.post_comment())
        _attach_entry_menu(panel.comment_entry)
        row = ttk.Frame(frame)
        row.pack(fill='x')
        ttk.Checkbutton(row, text=tr('最前面'), variable=self.top,
                        command=lambda: self.window.attributes('-topmost', self.top.get())).pack(side='left')
        panel.post_button = ttk.Button(row, text=tr('投稿'), style='Accent.TButton',
                                       command=panel.post_comment)
        panel.post_button.pack(side='right')
        ttk.Label(frame, style='Muted.TLabel', wraplength=430, text=tr(
            'Enterで投稿 / 1〜140文字 / 送る前に送り先と中身の確認が出ます\n'
            '公式API仕様のためログイン中のアカウント名義で投稿されます（匿名非対応）')).pack(anchor='w', pady=(6, 0))
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.retarget(user, stream)
        panel.comment_entry.focus_set()

    def retarget(self, user, stream):
        self.user = user
        self.target.set(tr('投稿先: ') + (stream.get('author') or user) +
                        ('  ·  ' + stream['title'] if stream.get('title') else ''))
        self.window.deiconify()
        self.window.lift()

    @property
    def alive(self):
        try:
            return bool(self.window.winfo_exists())
        except tk.TclError:
            return False

    def close(self):
        self.panel.post_button = self.panel.comment_entry = None
        if self.panel.post_window is self:
            self.panel.post_window = None
        try:
            self.window.destroy()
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
        self.window = PageFrame(root)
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
        self._discovery_tabs = [('supporting', 'フォロー中のユーザー'),
                                ('recommend', 'おすすめ'), ('new', '新着'),
                                ('word', '検索')]
        for _value, label in self._discovery_tabs:
            self.discovery_book.add(ttk.Frame(self.discovery_book),
                                    text=tr(label))
        self.discovery_type = tk.StringVar(self, value='supporting')
        self._discovery_tab_guard = False
        self.discovery_book.bind('<<NotebookTabChanged>>',
                                 self._on_discovery_tab)
        self._controls = ttk.Frame(self)
        self.search_word = tk.StringVar(self)
        self._word_entry = ttk.Entry(self._controls, textvariable=self.search_word)
        self._word_entry.pack(side='left', fill='x', expand=True)
        self._word_entry.bind('<Return>', lambda e: self.search_discovery())
        _attach_entry_menu(self._word_entry)
        self._search_button = ttk.Button(self._controls, text=tr('検索'),
                                         command=self.search_discovery)
        self._search_button.pack(side='left', padx=(8, 0))
        self.discovery_filter = tk.StringVar(self)
        self._discovery_sorts = [('recommend', 'おすすめ順'),
                                 ('viewers', '視聴者数順'),
                                 ('comments', 'コメント数順'),
                                 ('newest', '新着順')]
        self.discovery_sort_label = tk.StringVar(
            self, value=tr(self._discovery_sorts[0][1]))
        self.discovery_status = tk.StringVar(self)
        self._status_label = ttk.Label(self, textvariable=self.discovery_status,
                                       style='Muted.TLabel', wraplength=920)
        self._status_label.pack(anchor='w', pady=(6, 0))
        self._sync_search_bar()
        self.window.bind('<F5>', lambda e: self.refresh_discovery())
        ttk.Label(self, text=tr('おすすめ・新着・検索結果（ダブルクリックで再生）')).pack(anchor='w', pady=(4, 4))
        style = ttk.Style(self)
        style.configure('TwitCastingDiscovery.Treeview',
                        rowheight=int(62 * zoom_factor(self)))
        frame = ScrollableTree(
            self,
            columns=('auto_start', 'author', 'viewers', 'comments', 'elapsed',
                     'category', 'state', 'onair'),
            show='tree headings', selectmode='browse', height=6,
            style='TwitCastingDiscovery.Treeview')
        frame.pack(fill='both', expand=True)
        self.discovery_tree = frame.tree
        self.discovery_tree.heading('#0', text=tr('番組 / ユーザー'), anchor='w')
        self.discovery_tree.column('#0', width=380, minwidth=220, stretch=True, anchor='w')
        for key, label, width in [('auto_start', '自動起動', 80),
                                  ('author', '配信者', 160),
                                  ('viewers', '視聴者', 70),
                                  ('comments', 'コメント数', 80),
                                  ('elapsed', '経過', 70),
                                  ('category', 'カテゴリ／タグ', 200),
                                  ('state', '状態', 130),
                                  ('onair', '放送', 90)]:
            align = ('e' if key in ('viewers', 'comments', 'elapsed')
                     else 'center' if key in ('auto_start', 'onair') else 'w')
            self.discovery_tree.heading(key, text=tr(label), anchor=align)
            self.discovery_tree.column(key, width=width, minwidth=50,
                                       stretch=key == 'category', anchor=align)
        # Opens on the followed-users tab; _render_discovery switches.
        self.discovery_tree.configure(
            displaycolumns=('auto_start', 'onair', 'author'))
        enable_tree_sorting(self.discovery_tree, numeric_cols=('viewers', 'comments', 'elapsed'))
        self.discovery_tree.bind('<Button-1>', self._auto_start_click)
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

    def _sync_search_bar(self):
        if self.discovery_type.get() == 'word':
            if not self._controls.winfo_manager():
                self._controls.pack(fill='x', pady=(8, 0), before=self._status_label)
        else:
            if self._controls.winfo_manager():
                self._controls.pack_forget()

    def _on_discovery_tab(self, _event=None):
        # Tab switches are user actions, like pressing refresh; the list
        # is never fetched on a timer.
        if self._discovery_tab_guard or not getattr(self, '_discovery_opened', False):
            return
        value = self._discovery_tabs[
            self.discovery_book.index('current')][0]
        self.discovery_type.set(value)
        self._sync_search_bar()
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
            self.discovery_book.select(3)
        finally:
            self._discovery_tab_guard = False
        self._sync_search_bar()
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
        if search_type == 'supporting' and not login:
            self._discovery_rows = []
            self._discovery_shown = []
            self._discovery_remaining = None
            self.discovery_tree.delete(*self.discovery_tree.get_children())
            msg = tr('フォロー中のユーザーを見るには、ツイキャスタブからログインしてください。')
            self.discovery_status.set(msg)
            self.app.status.set(msg)
            return
        self._discovery_busy = True
        self.discovery_status.set(tr('ツイキャスの番組一覧を取得しています…'))
        known_titles = {
            str(e.get('user', '')).casefold(): e.get('title', '')
            for e in (getattr(self.app, 'twitcasting_supporting', None) or [])
            if e.get('user') and e.get('title')
        }

        def work():
            try:
                client = TwitCastingApiClient(
                    client_id=client_id, client_secret=client_secret,
                    access_token=login.get('access_token', ''))
                if search_type == 'supporting':
                    uid = login.get('user_id', '')
                    if not uid:
                        verified, _ = client.verify_credentials()
                        uid = verified.get('user_id', '')
                    users, remaining = client.supporting(uid)
                    # Every followed user, live ones first; the list itself
                    # is the one API read (no per-user lookups).
                    rows = []
                    for entry in users:
                        if not entry.get('user'):
                            continue
                        u = entry['user']
                        author = entry.get('author') or u
                        live = bool(entry.get('is_live'))
                        title = author
                        known = known_titles.get(u.casefold(), '') if live else ''
                        if known and known != author:
                            title = f'{author} ｜ {known}'
                        icon = entry.get('icon', '')
                        rows.append({
                            'movie_id': '',
                            'user_id': entry.get('user_id', ''),
                            'user': u,
                            'author': '@' + u,
                            'title': title,
                            'is_user': True,
                            'is_live': live,
                            'subtitle': '',
                            'viewers': 0,
                            'comments': 0,
                            'category': '',
                            'tags': [],
                            'duration': 0,
                            'created': 0,
                            'thumbnail': icon,
                            'icon': icon,
                            'protected': False,
                            'membership': False,
                            'collabo': False,
                        })
                    rows.sort(key=lambda row: not row['is_live'])
                    self._discovery_queue.put((rows, remaining, ''))
                else:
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
        # The followed-users tab has no live stats to show (the list is a
        # single API read); it shows an on-air column instead. Other tabs
        # keep their usual columns.
        if self.discovery_type.get() == 'supporting':
            self.discovery_tree.configure(
                displaycolumns=('auto_start', 'onair', 'author'))
        else:
            self.discovery_tree.configure(
                displaycolumns=('auto_start', 'author', 'viewers', 'comments',
                                'elapsed', 'category', 'state'))
        for index, row in enumerate(shown):
            if row.get('protected'):
                state = tr('合言葉付き（対象外）')
            elif row.get('membership'):
                state = tr('メンバー限定（対象外）')
            elif row.get('is_user') and not row.get('is_live'):
                state = tr('オフライン')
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
            auto_start = ''
            onair = ''
            if row.get('is_user'):
                auto_start = '☑' if row['user'].casefold() in self._auto_start_users() else '☐'
                onair = tr('● 放送中') if row.get('is_live') else '－'
            self.discovery_tree.insert(
                '', 'end', iid=str(index), text=title,
                values=(auto_start, row.get('author', row.get('user', '')),
                        row.get('viewers', 0), row.get('comments', 0),
                        self._elapsed_label(row),
                        ' '.join(part for part in (category, tags) if part),
                        state, onair))
            image = self._discovery_images.get(row.get('thumbnail', ''))
            if image is not None:
                self.discovery_tree.item(str(index), image=image)
        reapply_tree_sort(self.discovery_tree)
        self._load_discovery_thumbnails(shown, cancel)
        remaining = getattr(self, '_discovery_remaining', None)
        if not self._discovery_rows:
            message = (tr('フォロー中のユーザーはいません。')
                       if self.discovery_type.get() == 'supporting'
                       else tr('該当するライブ配信が見つかりませんでした。'))
        elif any(row.get('is_user') for row in self._discovery_rows):
            live = sum(1 for row in shown if row.get('is_live'))
            message = tr('フォロー中のユーザー {0}人（配信中 {1}人）を表示しています。').format(
                len(shown), live)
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
            try:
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
                            self._thumb_queue.put((cancel, iid, url, png))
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
                            self._thumb_queue.put((cancel, iid, url, png))
            finally:
                self._thumb_queue.put((cancel, None, '', b''))

        threading.Thread(target=work, daemon=True,
                         name='twitcasting-thumbnails').start()
        self.after(100, lambda c=cancel: self._poll_thumbnails(c))

    def _poll_thumbnails(self, cancel=None):
        if self._closed or (cancel is not None and cancel.is_set()):
            return
        done = False
        try:
            while True:
                item_cancel, iid, url, png = self._thumb_queue.get_nowait()
                if cancel is not None and item_cancel is not cancel:
                    continue
                if iid is None:
                    done = True
                    continue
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
        if not done and not self._thumb_cancel.is_set():
            self.after(200, lambda c=cancel: self._poll_thumbnails(c))

    def _auto_start_users(self):
        settings = getattr(self.app, 'settings', None) or {}
        return {str(u).casefold() for u in settings.get('twitcasting_follow_auto_start', []) or []}

    def _auto_start_click(self, event):
        # A click on the 自動起動 cell of a followed user toggles it.
        if self.discovery_tree.identify_column(event.x) != '#1':
            return None
        row = self.discovery_tree.identify_row(event.y)
        try:
            data = self._discovery_shown[int(row)]
        except (ValueError, IndexError, TypeError):
            return None
        if not data.get('is_user'):
            return None
        toggle = getattr(self.app, 'twitcasting_toggle_auto_start', None)
        if toggle is None:
            return 'break'
        toggle(data['user'])
        self.discovery_tree.set(
            row, 'auto_start',
            '☑' if data['user'].casefold() in self._auto_start_users() else '☐')
        return 'break'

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
        if row.get('is_user') and not row.get('is_live'):
            self.app.status.set(tr('{0} は今は配信していません。').format(
                row.get('title') or row['user']))
            return
        self.app.twitcasting_play_user(row['user'])

