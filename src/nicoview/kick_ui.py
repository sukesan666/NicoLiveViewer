"""Kick tab and the Kick "番組を探す" window.

Both show the same two lists (popular/search results and followed
streamers) built from the reusable views below, so columns, filters,
notification/auto-start checkboxes and double-click playback behave identically.
"""
from collections import OrderedDict
from pathlib import Path
import queue
import subprocess
import threading
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk
import webbrowser

from .catalog import thumbnail_bytes
from .i18n import tr
from .kick import (LANGUAGES, KickClient, KickError, KickLoginRequired, expand_emote_names,
                   filter_streams, parse_slug)
from .layout import ScrollPage, ScrollableTree, enable_tree_sorting, fit_window, zoom_factor, PageFrame

# The streamer column is the tree column (#0) so it can carry the user icon.
POPULAR_COLUMNS = (('badge', '種別', 70), ('title', 'タイトル', 420),
                   ('viewers', '視聴者', 80), ('lang', '言語', 70),
                   ('category', 'カテゴリ／タグ', 220))
PLAYING_COLUMNS = (('badge', '種別', 80), ('title', '番組', 470), ('state', '状態', 160))
FOLLOW_COLUMNS = (('notify', '通知', 60), ('auto_start', '自動起動', 80),
                  ('badge', '種別', 70), ('state', '状態', 90),
                  ('title', 'タイトル', 420))
AUTHOR_WIDTH = 210
WINDOW_TITLE = 'Kick — 番組を探す'
WINDOW_SIZE = (1400, 820)
WINDOW_MIN_WIDTH = 1100
ICON_LIMIT = 1000
_ICON_PNGS = OrderedDict()  # (url, size) -> PNG bytes, or None when undecodable
_ICON_LOCK = threading.Lock()


def author_label(stream):
    # The icon sits directly left of the text; a gap keeps the name readable.
    return '  ' + stream['author']


def kick_stream_title(stream):
    """'title ｜ category' when both are known (Kick changes them live)."""
    title = str(stream.get('title') or '').strip()
    category = str(stream.get('category') or '').strip()
    return f'{title} ｜ {category}' if title and category else title or category


def _tree(parent, columns, height):
    frame = ScrollableTree(parent, columns=tuple(key for key, _, _ in columns),
                           show='tree headings', selectmode='browse', height=height)
    frame.tree.heading('#0', text=tr('配信者'), anchor='w')
    frame.tree.column('#0', width=AUTHOR_WIDTH, minwidth=120, stretch=False, anchor='w')
    for key, label, width in columns:
        align = 'e' if key == 'viewers' else ('center' if key in ('notify', 'auto_start') else 'w')
        frame.tree.heading(key, text=tr(label), anchor=align)
        frame.tree.column(key, width=width, minwidth=50, stretch=key == 'title', anchor=align)
    enable_tree_sorting(frame.tree, numeric_cols=('viewers',))
    return frame


def icon_png(raw, ffmpeg_path, size):
    """Square PNG for Tk from a Kick profile picture (usually WebP)."""
    if not raw or len(raw) > 2 * 1024 * 1024 or not ffmpeg_path or not Path(ffmpeg_path).is_file():
        return None
    args = [str(ffmpeg_path), '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-max_alloc', '33554432', '-protocol_whitelist', 'pipe',
            '-f', 'image2pipe', '-i', 'pipe:0', '-frames:v', '1',
            '-vf', f'scale={size}:{size}:force_original_aspect_ratio=increase,crop={size}:{size}',
            '-f', 'image2pipe', '-vcodec', 'png', 'pipe:1']
    try:
        result = subprocess.run(args, input=raw, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=8,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0 and len(result.stdout) < 65536 and result.stdout.startswith(b'\x89PNG'):
        return result.stdout
    return None


def _cached_icon(key):
    with _ICON_LOCK:
        if key in _ICON_PNGS:
            _ICON_PNGS.move_to_end(key)
            return True, _ICON_PNGS[key]
    return False, None


def _store_icon(key, png):
    with _ICON_LOCK:
        _ICON_PNGS[key] = png
        while len(_ICON_PNGS) > ICON_LIMIT:
            _ICON_PNGS.popitem(last=False)


def load_icons(urls, ffmpeg_path, size, deliver, cancel):
    """Disk-cached icons first, then downloads; deliver(url, png) per icon.

    Runs off the Tk thread. Converted PNGs are shared by every Kick list."""
    missing = []
    for url in urls:
        if cancel.is_set():
            return
        found, png = _cached_icon((url, size))
        if not found:
            try:
                raw = thumbnail_bytes(url, cache_only=True)
            except Exception:
                raw = None
            if not raw:
                missing.append(url)
                continue
            png = icon_png(raw, ffmpeg_path, size)
            _store_icon((url, size), png)
        if png:
            deliver(url, png)
    for url in missing:
        if cancel.is_set():
            return
        try:
            raw = thumbnail_bytes(url, cancel=cancel)
        except Exception:
            continue
        if not raw:
            continue
        png = icon_png(raw, ffmpeg_path, size)
        _store_icon((url, size), png)
        if png:
            deliver(url, png)


class IconColumn:
    """User icons in a tree's #0 column, loaded in the background."""

    def __init__(self, widget, tree, app):
        self.widget = widget
        self.tree = tree
        self.app = app
        self.size = max(16, int(28 * zoom_factor(widget)))
        self.images = {}
        self.rows = {}
        self.results = queue.Queue()
        self.cancel = threading.Event()
        self.closed = False
        self._poll = widget.after(100, self._deliver)

    def show(self, rows):
        """rows: (iid, icon_url) pairs just inserted into the tree."""
        self.cancel.set()
        self.cancel = cancel = threading.Event()
        self.rows = {}
        for iid, url in rows:
            if url:
                self.rows.setdefault(url, []).append(iid)
                if url in self.images:
                    self.tree.item(iid, image=self.images[url])
        ffmpeg = (getattr(self.app, 'settings', {}) or {}).get('ffmpeg_path', '')
        wanted = [url for url in self.rows if url not in self.images][:ICON_LIMIT]
        if not wanted or not ffmpeg:
            return
        threading.Thread(target=load_icons, daemon=True, name='kick-icons',
                         args=(wanted, ffmpeg, self.size,
                               lambda url, png: self.results.put((url, png)), cancel)).start()

    def _deliver(self):
        if self.closed:
            return
        for _ in range(50):
            try:
                url, png = self.results.get_nowait()
            except queue.Empty:
                break
            try:
                image = self.images.get(url) or tk.PhotoImage(data=png, master=self.widget)
            except tk.TclError:
                continue
            self.images[url] = image
            for iid in self.rows.get(url, ()):
                try:
                    if self.tree.exists(iid):
                        self.tree.item(iid, image=image)
                except tk.TclError:
                    return
        if not self.closed:
            try:
                self._poll = self.widget.after(100, self._deliver)
            except tk.TclError:
                self.closed = True

    def close(self):
        self.closed = True
        self.cancel.set()
        try:
            self.widget.after_cancel(self._poll)
        except tk.TclError:
            pass


def follow_views(app):
    views = getattr(app, 'kick_follow_views', None)
    if views is None:
        views = app.kick_follow_views = set()
    return views


def render_followed(app):
    """Redraw every open followed list from app.kick_followed."""
    for view in list(follow_views(app)):
        view.set_followed(app.kick_followed)


def show_followed_error(app, text):
    for view in list(follow_views(app)):
        view.status.set(tr(text)[:200])


def _attach_entry_menu(entry):
    def popup(event):
        entry.focus_set()
        menu = tk.Menu(entry, tearoff=False)
        for label, action in ((tr('切り取り'), '<<Cut>>'),
                              (tr('コピー'), '<<Copy>>'),
                              (tr('貼り付け'), '<<Paste>>')):
            menu.add_command(label=label, command=lambda a=action: entry.event_generate(a))
        menu.add_separator()
        menu.add_command(label=tr('すべて選択'), command=lambda: entry.selection_range(0, 'end'))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return 'break'
    entry.bind('<Button-3>', popup)
    entry.bind('<Shift-F10>', popup)


class KickPopularView(ttk.Frame):
    """Search bar, filters and the popular/search result list."""

    def __init__(self, parent, app, height=8, streams=None):
        super().__init__(parent)
        self.app = app
        self.popular = []
        self._search_results = []
        self._is_search = False
        self._loaded_language = None
        self._shown = []
        self._generation = 0
        self._closed = False
        self._timers = set()

        self.toolbar = bar = ttk.Frame(self)
        bar.pack(fill='x')
        ttk.Label(bar, text=tr('Kick 配信者名・タグ検索')).pack(side='left')
        self.query = tk.StringVar(self)
        entry = ttk.Entry(bar, textvariable=self.query, width=24)
        entry.pack(side='left', padx=6)
        entry.bind('<Return>', lambda e: self.search())
        _attach_entry_menu(entry)
        ttk.Button(bar, text=tr('検索'), command=self.search).pack(side='left')

        filters = ttk.Frame(self)
        filters.pack(fill='x', pady=(8, 4))
        ttk.Label(filters, text=tr('言語')).pack(side='left')
        default_lang = str((getattr(app, 'settings', {}) or {}).get('kick_default_language', '') or '')
        if default_lang not in LANGUAGES:
            default_lang = ''
        self.language = tk.StringVar(self, value=default_lang)
        lang_box = ttk.Combobox(filters, textvariable=self.language, width=8,
                                values=('',) + LANGUAGES, state='readonly')
        lang_box.pack(side='left', padx=4)
        lang_box.bind('<<ComboboxSelected>>', self.on_filter)
        ttk.Label(filters, text=tr('男女（タグ代替）')).pack(side='left')
        self.gender = tk.StringVar(self, value='')
        gender_box = ttk.Combobox(filters, textvariable=self.gender, width=10,
                                  values=('', 'female', 'male'), state='readonly')
        gender_box.pack(side='left', padx=4)
        gender_box.bind('<<ComboboxSelected>>', lambda e: self.show_popular())
        ttk.Label(filters, text=tr('タグ')).pack(side='left')
        self.tag = tk.StringVar(self)
        tag_entry = ttk.Entry(filters, textvariable=self.tag, width=16)
        tag_entry.pack(side='left', padx=4)
        tag_entry.bind('<Return>', lambda e: self.show_popular())
        _attach_entry_menu(tag_entry)
        ttk.Button(filters, text=tr('絞り込み'),
                   command=self.on_filter).pack(side='left')
        self.status = tk.StringVar(self, value=tr('Kickの人気配信を読み込みます。'))
        ttk.Label(filters, textvariable=self.status, style='Muted.TLabel').pack(side='right')

        ttk.Label(self, text=tr('人気配信・検索結果（ダブルクリックで再生）')).pack(anchor='w', pady=(8, 4))
        frame = _tree(self, POPULAR_COLUMNS, height)
        frame.pack(fill='both', expand=True)
        self.tree = frame.tree
        self.icons = IconColumn(self, self.tree, app)
        self.tree.bind('<Double-1>', lambda e: self.play_selected())
        self.tree.bind('<Return>', lambda e: self.play_selected())
        self.tree.bind('<Button-3>', self._context)
        self.bind('<Destroy>', lambda e: self.close() if e.widget is self else None, add='+')

        if streams:
            self._popular_loaded(list(streams))
        else:
            self._later(300, self.load_popular)
        # No timed refresh: the list is read on opening and with the 更新 button.

    def _later(self, delay, callback):
        def run():
            self._timers.discard(timer)
            if not self._closed:
                callback()
        timer = self.after(delay, run)
        self._timers.add(timer)

    def close(self):
        self._closed = True
        self._generation += 1
        self.icons.close()
        for timer in list(self._timers):
            try:
                self.after_cancel(timer)
            except tk.TclError:
                pass
        self._timers.clear()

    def _run(self, work, done):
        self._generation += 1
        generation = self._generation

        def thread():
            try:
                result, error = work(), ''
            except Exception as exc:
                result, error = None, str(exc)
            self.app.events.put(('kick_panel', (self, generation, done, result, error)))
        threading.Thread(target=thread, daemon=True, name='kick-panel').start()

    def deliver(self, generation, done, result, error):
        if self._closed or generation != self._generation:
            return
        if error:
            self.status.set(tr(error)[:200])
            return
        done(result)

    def on_filter(self, _event=None):
        lang = self.language.get().strip()
        if not self._is_search and self._loaded_language is not None and lang != self._loaded_language:
            self.load_popular(force=True)
            return
        self.show_popular()

    def load_popular(self, force=False):
        self._is_search = False
        lang = self.language.get().strip()
        self._loaded_language = lang
        self.status.set(tr('Kickの人気配信を読み込んでいます…'))

        def work():
            client = KickClient()
            try:
                return client.popular(language=lang)
            finally:
                client.close()
        self._run(work, self._popular_loaded)

    def _popular_loaded(self, streams):
        self._is_search = False
        self.popular = streams or []
        self.show_popular()
        self.status.set(tr('Kickの人気配信 {0}件（「更新」で最新にします）').format(len(self.popular)))

    def _search_loaded(self, streams):
        self._is_search = True
        self._search_results = streams or []
        self.show_popular()
        if self._shown:
            self.status.set(tr('Kickの検索結果 {0}件').format(len(self._shown)))
        else:
            self.status.set(tr('該当するライブ配信が見つかりませんでした。'))

    def search(self):
        query = self.query.get().strip()
        slug = parse_slug(query)
        if slug and ('kick.com' in query or '/' in query):
            self.app.kick_play_slug(slug)
            return
        if not query:
            self.load_popular(force=True)
            return
        self.status.set(tr('Kickを検索しています…'))
        cached = list(self.popular)
        lang = self.language.get().strip()

        def work():
            client = KickClient()
            try:
                pool = list(cached)
                if not pool:
                    try:
                        pool = client.popular(language=lang)
                    except KickError:
                        pool = []
                matched = filter_streams(pool, query=query)
                seen = {s['slug'] for s in matched}
                found = client.search(query)
                live_channels = [s for s in found if s.get('is_live') and s['slug'] not in seen]
                return matched + live_channels
            finally:
                client.close()
        self._run(work, self._search_loaded)

    def show_popular(self):
        source = self._search_results if self._is_search else self.popular
        lang = self.language.get().strip()
        if self._is_search:
            streams = [s for s in filter_streams(source, gender=self.gender.get(), tag=self.tag.get())
                       if not lang or not s.get('language') or lang == s.get('language')
                       or lang in [t.casefold() for t in s.get('tags', [])]]
        else:
            streams = filter_streams(source, language=lang,
                                     gender=self.gender.get(), tag=self.tag.get())
        self.tree.delete(*self.tree.get_children())
        for index, stream in enumerate(streams):
            self.tree.insert('', 'end', iid=str(index), text=author_label(stream), values=(
                'Kick', stream['title'], stream['viewers'],
                stream['language'],
                stream['category'] or ' '.join(stream['tags'][:4])))
        self._shown = streams
        self.icons.show([(str(i), s.get('icon', '')) for i, s in enumerate(streams)])
        if self._is_search:
            self.status.set(tr('Kickの検索結果 {0}件').format(len(streams))
                            if streams else tr('該当するライブ配信が見つかりませんでした。'))

    def _selected_stream(self):
        selection = self.tree.selection()
        if not selection:
            return None
        try:
            idx = int(selection[0])
        except ValueError:
            return None
        return self._shown[idx] if 0 <= idx < len(self._shown) else None

    def play_selected(self):
        stream = self._selected_stream()
        if stream:
            self.app.kick_play(stream)

    def _context(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        self.tree.selection_set(row)
        self.tree.focus(row)
        stream = self._selected_stream()
        if not stream:
            return
        menu = tk.Menu(self.tree, tearoff=False)
        menu.add_command(label=tr('▶ 再生'), command=self.play_selected)
        menu.add_command(label=tr('既定のブラウザで表示する'),
                         command=lambda s=stream['slug']: webbrowser.open('https://kick.com/' + s))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()


class KickFollowedView(ttk.Frame):
    """Followed streamers with notification and auto-start checkboxes."""

    def __init__(self, parent, app, height=6):
        super().__init__(parent)
        self.app = app
        self.followed = []
        caption = ttk.Frame(self)
        caption.pack(fill='x', pady=(0, 4))
        ttk.Label(caption, text=tr('フォロー中の配信者（通知／自動起動をチェック。ダブルクリックで再生）')).pack(side='left')
        self.status = tk.StringVar(self, value='')
        ttk.Label(caption, textvariable=self.status, style='Muted.TLabel').pack(side='right')
        frame = _tree(self, FOLLOW_COLUMNS, height)
        frame.pack(fill='both', expand=True)
        self.tree = frame.tree
        self.icons = IconColumn(self, self.tree, app)
        self.tree.bind('<Button-1>', self._follow_click)
        self.tree.bind('<Double-1>', lambda e: self.play_selected())
        self.tree.bind('<Return>', lambda e: self.play_selected())
        self.tree.bind('<Button-3>', self._context)
        follow_views(app).add(self)
        self.bind('<Destroy>', lambda e: self._destroyed() if e.widget is self else None, add='+')
        self.set_followed(getattr(app, 'kick_followed', []))

    def set_followed(self, streams):
        self.followed = list(streams or [])
        settings = getattr(self.app, 'settings', None) or {}
        disabled = set(settings.get('kick_follow_disabled', []) or [])
        auto_start = set(settings.get('kick_follow_auto_start', []) or [])
        self.tree.delete(*self.tree.get_children())
        for index, stream in enumerate(self.followed):
            self.tree.insert('', 'end', iid=str(index), text=author_label(stream), values=(
                '☐' if stream['slug'] in disabled else '☑',
                '☑' if stream['slug'] in auto_start else '☐', 'Kick',
                tr('配信中') if stream['is_live'] else tr('オフライン'),
                kick_stream_title(stream) if stream['is_live'] else ''))
        self.icons.show([(str(i), s.get('icon', '')) for i, s in enumerate(self.followed)])
        if self.followed:
            live = sum(1 for s in self.followed if s['is_live'])
            self.status.set(tr('フォロー中 {0}件（配信中 {1}件）').format(len(self.followed), live))
        else:
            self.status.set('')

    def _destroyed(self):
        follow_views(self.app).discard(self)
        self.icons.close()

    def _follow_click(self, event):
        row = self.tree.identify_row(event.y)
        column = self.tree.identify_column(event.x)
        if not row or column not in ('#1', '#2'):
            return None
        try:
            idx = int(row)
        except ValueError:
            return None
        if not (0 <= idx < len(self.followed)):
            return None
        if column == '#1':
            self.app.kick_toggle_notify(self.followed[idx]['slug'])
        else:
            self.app.kick_toggle_auto_start(self.followed[idx]['slug'])
        render_followed(self.app)
        return 'break'

    def _selected_stream(self):
        selection = self.tree.selection()
        if not selection:
            return None
        try:
            idx = int(selection[0])
        except ValueError:
            return None
        return self.followed[idx] if 0 <= idx < len(self.followed) else None

    def play_selected(self):
        stream = self._selected_stream()
        if stream:
            self.app.kick_play(stream)

    def _context(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        self.tree.selection_set(row)
        self.tree.focus(row)
        stream = self._selected_stream()
        if not stream:
            return
        menu = tk.Menu(self.tree, tearoff=False)
        if stream.get('is_live'):
            menu.add_command(label=tr('▶ 再生'), command=self.play_selected)
        menu.add_command(label=tr('既定のブラウザで表示する'),
                         command=lambda s=stream['slug']: webbrowser.open('https://kick.com/' + s))
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()


STATE_LABELS = {'playing': '再生中', 'reconnecting': '再接続中', 'ended': '配信終了'}


def kick_state_label(state):
    """Japanese source text for a KickPlayer state (pass through tr())."""
    return STATE_LABELS.get(state, '再生中')


class KickPanel(ttk.Frame):
    """The Kick tab, laid out like the Niconico tab: a URL box with play,
    navigation buttons, and the list of Kick streams playing now. Finding
    streams (followed and popular) happens in KickDiscoveryWindow."""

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
        nav = ttk.Frame(self)
        nav.pack(fill='x', pady=(12, 20))
        ttk.Button(nav, text=tr('番組を探す'),
                   command=app.open_kick_discovery).pack(side='left', padx=(0, 8))
        ttk.Button(nav, text=tr('スタンプ報酬・レベル'),
                   command=getattr(app, 'open_kick_rewards', lambda: None)).pack(side='left', padx=(0, 8))
        self.login_button = ttk.Button(nav, text=tr('Kickにログイン'), command=app.kick_login)
        self.login_button.pack(side='right')
        self.gamification_var = tk.StringVar(self, value='')
        ttk.Label(self, textvariable=self.gamification_var, style='Muted.TLabel',
                  wraplength=920).pack(anchor='w', pady=(0, 6))
        ttk.Label(self, text=tr('再生中'), font=(family, 13, 'bold')).pack(anchor='w', pady=(0, 8))

        footer = ttk.Frame(self)
        footer.pack(side='bottom', fill='x')
        frame = _tree(self, PLAYING_COLUMNS, 6)
        frame.pack(fill='both', expand=True)
        self.tree = frame.tree
        self.icons = IconColumn(self, self.tree, app)
        self.tree.bind('<Button-3>', self._context)
        controls = ttk.Frame(footer)
        controls.pack(fill='x', pady=(12, 10))
        ttk.Button(controls, text=tr('停止'), command=self.stop_selected).pack(side='left', padx=(0, 7))
        ttk.Button(controls, text=tr('既定のブラウザで表示する'),
                   command=self.open_selected).pack(side='left', padx=(0, 7))
        ttk.Button(controls, text=tr('コメント投稿'),
                   command=self.post_selected).pack(side='left', padx=(0, 7))
        ttk.Button(controls, text=tr('コメント表示切替'),
                   command=self.toggle_comments_selected).pack(side='left', padx=(0, 7))
        self.posts = {}
        ttk.Label(footer, textvariable=app.status, style='Muted.TLabel',
                  wraplength=950).pack(anchor='w', pady=(6, 0))
        self._shown = None
        self._closed = False
        if getattr(app, 'kick_gamification', None):
            self.set_gamification(app.kick_gamification)
        self.bind('<Destroy>', lambda e: self.close() if e.widget is self else None, add='+')
        self._timer = self.after(0, self._tick)

    def set_gamification(self, overview):
        if self._closed:
            return
        try:
            self.gamification_var.set(format_gamification_summary(overview))
        except tk.TclError:
            pass

    def play_url(self):
        slug = parse_slug(self.url.get())
        if not slug:
            self.app.status.set(tr('Kickの配信者名またはURLを確認してください。'))
            return
        self.app.kick_play_slug(slug)

    def _tick(self):
        if self._closed:
            return
        try:
            self.refresh()
            self._timer = self.after(self.REFRESH_MS, self._tick)
        except tk.TclError:
            self._closed = True

    def refresh(self):
        playing = self.app.kick_running()
        key = tuple((slug, kick_stream_title(stream), stream.get('state', 'playing'),
                     bool(stream.get('comments_visible', True)))
                    for slug, stream in playing)
        if key == self._shown:
            return
        self._shown = key
        selected = self.selected_slug()
        self.tree.delete(*self.tree.get_children())
        for slug, stream in playing:
            state = tr(kick_state_label(stream.get('state')))
            if not stream.get('comments_visible', True):
                state += '（' + tr('コメント非表示') + '）'
            self.tree.insert('', 'end', iid=slug, text=author_label(stream), values=(
                'Kick', kick_stream_title(stream), state))
        if selected and self.tree.exists(selected):
            self.tree.selection_set(selected)
        self.icons.show([(slug, stream.get('icon', '')) for slug, stream in playing])

    def selected_slug(self):
        selection = self.tree.selection()
        return selection[0] if selection else ''

    def stop_selected(self):
        slug = self.selected_slug()
        if slug:
            self.app.kick_stop(slug)
            self.refresh()

    def open_selected(self):
        slug = self.selected_slug()
        if slug:
            webbrowser.open('https://kick.com/' + slug)

    def _context(self, event):
        row = self.tree.identify_row(event.y)
        if not row:
            return
        self.tree.selection_set(row)
        self.tree.focus(row)
        menu = tk.Menu(self.tree, tearoff=False)
        visible = dict(self.app.kick_running()).get(row, {}).get('comments_visible', True)
        menu.add_command(label=tr('コメントを隠す') if visible else tr('コメントを表示'),
                         command=self.toggle_comments_selected)
        menu.add_command(label=tr('既定のブラウザで表示する'), command=self.open_selected)
        menu.add_command(label=tr('コメント投稿'), command=self.post_selected)
        menu.add_separator()
        menu.add_command(label=tr('停止'), command=self.stop_selected)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def toggle_comments_selected(self):
        slug = self.selected_slug()
        if not slug:
            self.app.status.set(tr('コメントを切り替える配信を「再生中」から選んでください。'))
            return
        toggle = getattr(self.app, 'kick_toggle_stream_comments', None)
        if toggle:
            toggle(slug)
        self.refresh()

    def post_selected(self):
        slug = self.selected_slug()
        playing = dict(self.app.kick_running())
        if not slug or slug not in playing:
            self.app.status.set(tr('コメントを投稿する配信を「再生中」から選んでください。'))
            return
        window = self.posts.get(slug)
        if window and not window.closed:
            window.window.deiconify()
            window.window.lift()
            return
        self.posts[slug] = KickPostWindow(self.winfo_toplevel(), self.app, playing[slug])

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.icons.close()
        for window in self.posts.values():
            window.close()
        try:
            self.after_cancel(self._timer)
        except tk.TclError:
            pass


class KickPostWindow:
    """Kick chat box for one playing stream.

    A text line with a send button, and the stamps usable in that chat
    (channel, Global, Emojis). Clicking a stamp inserts :name: into the
    line, double-clicking sends that stamp on its own; :name: of a listed
    stamp is sent as Kick's [emote:id:name]."""

    STAMP_PX = 32
    COLUMNS = 10
    POLL_MS = 150
    COOLDOWN_MS = 1500

    def __init__(self, root, app, stream, client_factory=KickClient):
        self.app = app
        self.stream = stream
        self.client_factory = client_factory
        self.closed = False
        self.sending = False
        self.names = {}          # stamp name -> id
        self.photos = {}         # stamp id -> PhotoImage (kept referenced)
        self.waiting = []        # (label, emote) whose image is not shown yet
        self.results = queue.Queue()
        self._timers = set()
        from .kick_overlay import EmoteStore
        self.store = EmoteStore.shared(Path(app.store.directory) / 'kick-emotes')
        author = stream.get('author') or stream.get('slug', '')
        self.window = tk.Toplevel(root)
        self.window.title(tr('Kickにコメント投稿 — {0}').format(author))
        self.topmost = tk.BooleanVar(self.window, value=True)
        self.window.attributes('-topmost', True)
        frame = ttk.Frame(self.window, padding=10)
        frame.pack(fill='both', expand=True)
        family = tkfont.nametofont('TkDefaultFont').actual('family')
        ttk.Label(frame, text=tr('投稿先: {0}').format(author)).pack(anchor='w')
        row = ttk.Frame(frame)
        row.pack(fill='x', pady=(6, 4))
        self.text = tk.StringVar(self.window)
        self.entry = ttk.Entry(row, textvariable=self.text, font=(family, 12))
        self.entry.pack(side='left', fill='x', expand=True, padx=(0, 8))
        self.entry.bind('<Return>', self.submit)
        _attach_entry_menu(self.entry)
        self.button = ttk.Button(row, text=tr('投稿'), style='Accent.TButton', command=self.submit)
        self.button.pack(side='left')
        bar = ttk.Frame(frame)
        bar.pack(fill='x')
        ttk.Checkbutton(bar, text=tr('最前面'), variable=self.topmost,
                        command=lambda: self.window.attributes('-topmost', self.topmost.get())
                        ).pack(side='right')
        self.status = tk.StringVar(self.window, value=tr(
            'Enterで投稿。スタンプはクリックで挿入、ダブルクリックでそのまま投稿します。'))
        ttk.Label(bar, textvariable=self.status, style='Muted.TLabel',
                  wraplength=520).pack(side='left', anchor='w')
        self.book = ttk.Notebook(frame)
        self.book.pack(fill='both', expand=True, pady=(8, 0))
        self.loading = ttk.Label(self.book, text=tr('スタンプを読み込んでいます…'), padding=12)
        self.book.add(self.loading, text=tr('スタンプ'))
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.entry.focus_set()
        fit_window(self.window, 600, 420, flex=self.book)
        threading.Thread(target=self._load_emotes, daemon=True, name='kick-emote-list').start()
        self._later(self.POLL_MS, self._poll)

    # --- background work, results come back through self.results ---------

    def _client(self):
        return self.client_factory(self.app.kick_session_store.load())

    def reload_emotes(self):
        """Reload stamp tabs in the background (e.g. after claiming a reward)."""
        if self.closed:
            return
        threading.Thread(target=self._load_emotes, daemon=True, name='kick-emote-list').start()

    def _load_emotes(self):
        client = self._client()
        try:
            self.results.put(('emotes', client.emotes(self.stream['slug'])))
        except Exception as exc:
            self.results.put(('emotes_error', str(exc)))
        finally:
            client.close()

    def _send(self, content):
        client = self._client()
        try:
            client.send_message(self.stream.get('chatroom_id'), content)
            self.results.put(('sent', None))
        except KickLoginRequired as exc:
            self.results.put(('send_error', str(exc)))
        except Exception as exc:
            self.results.put(('send_error', str(exc)))
        finally:
            client.close()

    def _poll(self):
        if self.closed:
            return

        try:
            while True:
                kind, data = self.results.get_nowait()
                if kind == 'emotes':
                    self._show_emotes(data)
                elif kind == 'emotes_error':
                    if getattr(self, 'loading', None) and self.loading.winfo_exists():
                        self.loading.configure(text=tr('スタンプを読み込めませんでした: {0}').format(tr(data)))
                    else:
                        self.status.set(tr('スタンプを読み込めませんでした: {0}').format(tr(data)))
                elif kind == 'sent':
                    self.text.set('')
                    self.status.set(tr('投稿しました。'))
                    self._later(self.COOLDOWN_MS, self._ready)
                elif kind == 'send_error':
                    self.status.set(tr(data)[:300])
                    self._later(self.COOLDOWN_MS, self._ready)
        except queue.Empty:
            pass
        self._show_ready_images()
        self._later(self.POLL_MS, self._poll)

    def _later(self, ms, callback):
        """window.after, remembered so close() can cancel every pending call."""
        if self.closed:
            return
        def run():
            self._timers.discard(timer)
            if not self.closed:
                callback()
        try:
            timer = self.window.after(ms, run)
        except tk.TclError:
            self.closed = True
            return
        self._timers.add(timer)

    def _ready(self):
        if self.closed:
            return
        self.sending = False
        self.button.configure(state='normal')

    # --- sending ----------------------------------------------------------

    def submit(self, event=None):
        self.send(self.text.get())
        return 'break'

    def send(self, text):
        if self.closed or self.sending:
            return False
        content = expand_emote_names(str(text or '').strip(), self.names)
        if not content:
            self.status.set(tr('コメントを入力してください。'))
            return False
        if not self.stream.get('chatroom_id'):
            self.status.set(tr('この配信のチャット欄が見つかりません。'))
            return False
        self.sending = True
        self.button.configure(state='disabled')
        self.status.set(tr('送信中…'))
        threading.Thread(target=self._send, args=(content,), daemon=True,
                         name='kick-post').start()
        return True

    # --- stamps -------------------------------------------------------------

    def _show_emotes(self, groups):
        for tab in list(self.book.tabs()):
            widget = self.book.nametowidget(tab)
            self.book.forget(tab)
            widget.destroy()
        self.loading = None
        self.names = {}
        self.waiting = []
        if not groups:
            empty = ttk.Label(self.book, text=tr('使えるスタンプがありません。'), padding=12)
            self.book.add(empty, text=tr('スタンプ'))
            return
        size = max(16, int(self.STAMP_PX * zoom_factor(self.window)))
        # With an image, a Label's width/height are pixels: a blank image of
        # the stamp size keeps every cell square while the real one loads.
        self.blank = tk.PhotoImage(master=self.window, width=size, height=size)
        for group in groups:
            page = ScrollPage(self.book)
            self.book.add(page, text=group['name'])
            for index, emote in enumerate(group['emotes']):
                self.names.setdefault(emote['name'], emote['id'])
                cell = tk.Label(page.inner, text=emote['name'][:6], cursor='hand2',
                                image=self.blank, width=size, height=size, compound='center',
                                font=(tkfont.nametofont('TkDefaultFont').actual('family'), 7))
                cell.grid(row=index // self.COLUMNS, column=index % self.COLUMNS, padx=2, pady=2)
                cell.bind('<Button-1>', lambda e, em=emote: self.insert(em))
                cell.bind('<Double-Button-1>', lambda e, em=emote: self.send_stamp(em))
                cell.bind('<Enter>', lambda e, em=emote: self.status.set(
                    f":{em['name']}:" + (tr('（サブスク限定）') if em['subscribers_only'] else '')))
                self.waiting.append((cell, emote, size))
                self.store.request(emote['id'])
            page.refresh()

    def _show_ready_images(self):
        if not self.waiting:
            return
        still = []
        for cell, emote, size in self.waiting:
            path = self.store.path(emote['id'])
            if not path:
                if not self.store.failed(emote['id']):
                    still.append((cell, emote, size))
                continue
            try:
                photo = tk.PhotoImage(master=self.window, file=str(path))
                factor = max(1, -(-max(photo.width(), photo.height()) // size))
                if factor > 1:
                    photo = photo.subsample(factor)
            except tk.TclError:
                continue  # a format Tk cannot read: keep the name label
            self.photos[emote['id']] = photo
            try:
                cell.configure(image=photo, text='', width=size, height=size)
            except tk.TclError:
                pass
        self.waiting = still

    def insert(self, emote):
        self.entry.insert('insert', f":{emote['name']}: ")
        self.entry.focus_set()

    def send_stamp(self, emote):
        # The single click before the double click inserted :name: too.
        current = self.text.get().replace(f":{emote['name']}: ", '', 1)
        self.text.set(current)
        if self.send(f"[emote:{emote['id']}:{emote['name']}]") and current.strip():
            self.status.set(tr('送信中…（入力中の文は残しています）'))

    def close(self):
        if self.closed:
            return
        self.closed = True
        for timer in list(self._timers):
            try:
                self.window.after_cancel(timer)
            except tk.TclError:
                pass
        self._timers.clear()
        try:
            self.window.destroy()
        except tk.TclError:
            pass


class KickDiscoveryWindow:
    """Separate window: one tab per list, same columns as the Kick tab."""

    def __init__(self, root, app):
        self.app = app
        self.window = PageFrame(root)
        title = tr(WINDOW_TITLE)
        self.window.title(title)
        self.window.geometry('{0}x{1}'.format(*WINDOW_SIZE))
        self.window.minsize(740, 480)
        # Placements saved by the first, narrower version are dropped so
        # the wider default applies; widths chosen since then are kept.
        memory = getattr(root, '_window_memory', None)
        saved = memory.records.get(title) if memory is not None else None
        if saved and saved.get('width', 0) < WINDOW_MIN_WIDTH:
            del memory.records[title]
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        # A plain frame, not a ScrollPage: a scrolling page would move the
        # refresh button and tab headers out of view when a tab is taller
        # than the window or a field takes focus. The lists scroll instead.
        content = ttk.Frame(self.window)
        content.pack(fill='both', expand=True)
        # One refresh button above the tabs stays visible on every tab and
        # reloads whichever list is shown.
        bar = ttk.Frame(content)
        bar.pack(fill='x', padx=10, pady=(10, 0))
        ttk.Button(bar, text=tr('更新'), command=self.refresh).pack(side='left')
        self.book = ttk.Notebook(content)
        self.book.pack(fill='both', expand=True, padx=10, pady=10)

        follow_page = ttk.Frame(self.book, padding=10)
        self.followed_view = KickFollowedView(follow_page, app, height=8)
        self.followed_view.pack(fill='both', expand=True)

        popular_page = ttk.Frame(self.book, padding=10)
        self.popular_view = KickPopularView(popular_page, app, height=8)
        self.popular_view.pack(fill='both', expand=True)

        self.book.add(follow_page, text=tr('フォロー中の配信者'))
        self.book.add(popular_page, text=tr('Kickの人気配信'))
        fit_window(self.window, *WINDOW_SIZE, flex=self.book)
        self.window.bind('<Destroy>',lambda e:self._page_destroyed() if e.widget is self.window else None,add='+')
        # fit_window sizes the minimum from the content; keep the lists wide.
        width = min(WINDOW_MIN_WIDTH, self.window.winfo_screenwidth() - 100)
        self.window.minsize(max(width, self.window.minsize()[0]), self.window.minsize()[1])

    def _page_destroyed(self):
        try:self.popular_view.close()
        except Exception:pass
        try:self.followed_view.icons.close()
        except Exception:pass

    def refresh(self):
        if self.book.index('current') == 0:
            self.app.kick_refresh_followed()
        else:
            self.popular_view.load_popular(force=True)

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

    def close(self):
        self.popular_view.close()
        self.followed_view.icons.close()
        try:
            self.window.destroy()
        except tk.TclError:
            pass


def format_gamification_summary(overview):
    """Concise level / streak / stamp reward line for KickPanel."""
    if not isinstance(overview, dict) or not isinstance(overview.get('level'), dict):
        return ''
    lvl = overview['level']
    streak = overview.get('streak') if isinstance(overview.get('streak'), dict) else {}
    head = tr('Lv.{0}（{1}%）・連続 {2}日').format(
        lvl.get('level', 0), lvl.get('level_percent', 0), streak.get('current_streak', 0))
    challenges = overview.get('challenges') or []
    claimable = [c for c in challenges if c.get('status') == 'claimable']
    in_progress = [c for c in challenges if c.get('status') == 'in_progress']
    if claimable:
        tail = tr('受け取れるスタンプ報酬 {0}件！').format(len(claimable))
    elif in_progress:
        rem = min(max(1, int(c.get('threshold', 1)) - int(c.get('progress', 0))) for c in in_progress)
        tail = tr('次のスタンプ報酬まであと {0}分').format(rem)
    elif challenges:
        tail = tr('現在のスタンプ報酬はすべて受取済')
    else:
        return head
    return f'{head} ｜ {tail}'


class KickRewardsWindow:
    """Kick global level, streak, and daily / weekly / event stamp rewards."""

    SIZE = (780, 600)

    def __init__(self, root, app):
        self.app = app
        self.closed = False
        self._images = {}
        self._targets = {}
        self._results = queue.Queue()
        self._cancel = threading.Event()
        self._timers = set()
        self.window = PageFrame(root)
        self.window.title(tr('Kick — スタンプ報酬・レベル'))
        self.window.geometry('{0}x{1}'.format(*self.SIZE))
        self.window.minsize(640, 440)
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.window.bind('<Destroy>',lambda e:self._page_destroyed() if e.widget is self.window else None,add='+')

        content = ttk.Frame(self.window, padding=12)
        content.pack(fill='both', expand=True)

        bar = ttk.Frame(content)
        bar.pack(fill='x', pady=(0, 8))
        ttk.Button(bar, text=tr('更新'),
                   command=lambda: getattr(app, 'kick_refresh_gamification', lambda **_: None)(manual=True)
                   ).pack(side='left', padx=(0, 10))
        auto_val = bool((getattr(app, 'settings', {}) or {}).get('kick_auto_claim_rewards', True))
        self.auto_claim_var = tk.BooleanVar(self.window, value=auto_val)
        ttk.Checkbutton(bar, text=tr('達成時に自動で受け取って通知する'),
                        variable=self.auto_claim_var,
                        command=self._toggle_auto_claim).pack(side='left')
        ttk.Button(bar, text=tr('ブラウザでKickを開く'),
                   command=lambda: webbrowser.open('https://kick.com/')).pack(side='right')

        self.status = tk.StringVar(self.window, value=tr('スタンプ報酬を読み込んでいます…'))
        ttk.Label(content, textvariable=self.status, style='Muted.TLabel',
                  wraplength=720).pack(anchor='w', pady=(0, 8))

        family = tkfont.nametofont('TkDefaultFont').actual('family')
        header = ttk.LabelFrame(content, text=tr('レベル・連続視聴'), padding=10)
        header.pack(fill='x', pady=(0, 10))
        hrow = ttk.Frame(header)
        hrow.pack(fill='x')
        self.badge_label = ttk.Label(hrow, text='')
        self.badge_label.pack(side='left', padx=(0, 10))
        hinfo = ttk.Frame(hrow)
        hinfo.pack(side='left', fill='x', expand=True)
        self.level_var = tk.StringVar(self.window, value=tr('未ログイン'))
        ttk.Label(hinfo, textvariable=self.level_var, font=(family, 14, 'bold')).pack(anchor='w')
        self.xp_bar = ttk.Progressbar(hinfo, maximum=100, value=0)
        self.xp_bar.pack(fill='x', pady=(4, 4))
        self.xp_var = tk.StringVar(self.window, value='')
        ttk.Label(hinfo, textvariable=self.xp_var, style='Muted.TLabel').pack(anchor='w')

        self.page = ScrollPage(content)
        self.page.pack(fill='both', expand=True)
        fit_window(self.window, *self.SIZE, flex=self.page)
        self._later(120, self._deliver_images)
        if getattr(app, 'kick_gamification', None):
            self.set_overview(app.kick_gamification)

    def _later(self, ms, cb):
        if self.closed:
            return
        def run():
            self._timers.discard(timer)
            if not self.closed:
                cb()
        try:
            timer = self.window.after(ms, run)
        except tk.TclError:
            self.closed = True
            return
        self._timers.add(timer)

    def _toggle_auto_claim(self):
        setter = getattr(self.app, 'kick_set_auto_claim', None)
        if setter:
            setter(bool(self.auto_claim_var.get()))

    def _claim(self, challenge_id, challenge):
        claimer = getattr(self.app, 'kick_claim_reward', None)
        if claimer:
            claimer(challenge_id, challenge=challenge, auto=False)

    def set_error(self, text):
        if self.closed:
            return
        try:
            self.status.set(tr(text)[:300])
        except tk.TclError:
            pass

    def _request_images(self, pairs):
        self._cancel.set()
        self._cancel = cancel = threading.Event()
        self._targets = {}
        wanted = []
        for widget, url in pairs:
            if not url:
                continue
            self._targets.setdefault(url, []).append(widget)
            if url in self._images:
                try:
                    widget.configure(image=self._images[url])
                except tk.TclError:
                    pass
            elif url not in wanted:
                wanted.append(url)
        if not wanted:
            return
        ffmpeg = (getattr(self.app, 'settings', {}) or {}).get('ffmpeg_path', '')
        size = max(24, int(44 * zoom_factor(self.window)))

        def work():
            for url in wanted:
                if cancel.is_set():
                    return
                try:
                    raw = thumbnail_bytes(url, cancel=cancel)
                except Exception:
                    raw = None
                if not raw or cancel.is_set():
                    continue
                png = icon_png(raw, ffmpeg, size) if ffmpeg else None
                if not png and raw.startswith((b'\x89PNG\r\n\x1a\n', b'GIF87a', b'GIF89a')):
                    png = raw
                if png:
                    self._results.put((url, png, size))
        threading.Thread(target=work, daemon=True, name='kick-reward-imgs').start()

    def _deliver_images(self):
        if self.closed:
            return
        for _ in range(20):
            try:
                url, raw, size = self._results.get_nowait()
            except queue.Empty:
                break
            try:
                photo = self._images.get(url) or tk.PhotoImage(data=raw, master=self.window)
                factor = max(1, -(-max(photo.width(), photo.height()) // size))
                if factor > 1:
                    photo = photo.subsample(factor)
            except tk.TclError:
                continue
            self._images[url] = photo
            for widget in self._targets.get(url, ()):
                try:
                    if widget.winfo_exists():
                        widget.configure(image=photo)
                except tk.TclError:
                    pass
        self._later(150, self._deliver_images)

    def set_overview(self, overview, claiming_ids=None):
        if self.closed:
            return
        claiming_ids = set(claiming_ids or ())
        for child in list(self.page.inner.winfo_children()):
            child.destroy()
        if not isinstance(overview, dict) or not isinstance(overview.get('level'), dict):
            self.level_var.set(tr('未ログイン'))
            self.xp_bar.configure(value=0)
            self.xp_var.set('')
            self.status.set(tr('Kickにログインするとレベルとスタンプ報酬を確認・受け取りできます。'))
            self.page.refresh()
            return
        lvl = overview['level']
        streak = overview.get('streak') if isinstance(overview.get('streak'), dict) else {}
        prog = int(lvl.get('progress_xp', 0))
        rem = int(lvl.get('xp_to_next_level', 0))
        self.level_var.set(f"Lv.{lvl.get('level', 0)}   " + tr('連続 {0}日').format(streak.get('current_streak', 0)))
        self.xp_bar.configure(maximum=100, value=int(lvl.get('level_percent', 0)))
        self.xp_var.set(tr('現在 {0} / {1} XP（次のレベルまであと {2} XP）').format(prog, prog + rem, rem))
        self.status.set(format_gamification_summary(overview))

        image_pairs = [(self.badge_label, lvl.get('badge_url', ''))]
        challenges = overview.get('challenges') or []
        if not challenges:
            ttk.Label(self.page.inner, text=tr('表示できるスタンプ報酬はありません。'),
                      padding=12).pack(anchor='w')
        for ch in challenges:
            if ch.get('featured'):
                kind = tr('イベント限定')
            elif ch.get('recurrence') == 'daily':
                kind = tr('毎日')
            elif ch.get('recurrence') == 'weekly':
                kind = tr('毎週')
            else:
                kind = tr('報酬')
            card = ttk.LabelFrame(self.page.inner, text=f'[{kind}] {ch["name"]}', padding=8)
            card.pack(fill='x', pady=(0, 8))
            row = ttk.Frame(card)
            row.pack(fill='x')
            left = ttk.Frame(row)
            left.pack(side='left', fill='x', expand=True, padx=(0, 10))
            p, t = int(ch.get('progress', 0)), max(1, int(ch.get('threshold', 1)))
            ttk.Progressbar(left, maximum=t, value=min(p, t)).pack(fill='x', pady=(0, 4))
            if ch.get('status') == 'in_progress':
                ptxt = tr('{0} / {1} 分（あと {2} 分）').format(p, t, max(0, t - p))
            else:
                ptxt = tr('{0} / {1} 分').format(p, t)
            ttk.Label(left, text=ptxt, style='Muted.TLabel').pack(anchor='w')

            right = ttk.Frame(row)
            right.pack(side='right')
            st = ch.get('status', '')
            if st == 'claimable':
                busy = ch['id'] in claiming_ids
                btn = ttk.Button(
                    right,
                    text=tr('受取中…') if busy else tr('受け取る'),
                    style='Accent.TButton',
                    state='disabled' if busy else 'normal',
                    command=lambda cid=ch['id'], c=ch: self._claim(cid, c))
                btn.pack(side='right')
            elif st == 'claimed':
                thumb = ttk.Label(right, text='')
                thumb.pack(side='left', padx=(0, 6))
                if ch.get('winner_thumbnail'):
                    image_pairs.append((thumb, ch['winner_thumbnail']))
                rarity = (ch.get('winner_rarity') or '').upper()
                bonus = int(ch.get('bonus_minutes') or 0)
                if rarity and bonus:
                    label = tr('受取済（{0}・重複ボーナス +{1}分 XP）').format(rarity, bonus)
                elif bonus:
                    label = tr('受取済（重複ボーナス +{0}分 XP）').format(bonus)
                elif rarity:
                    label = tr('受取済（{0}）').format(rarity)
                else:
                    label = tr('受取済')
                ttk.Label(right, text=label).pack(side='left')
            else:
                ttk.Label(right, text=tr('視聴中'), style='Muted.TLabel').pack(side='right')
        self.page.refresh()
        self._request_images(image_pairs)

    @property
    def alive(self):
        if self.closed:
            return False
        try:
            return bool(self.window.winfo_exists())
        except tk.TclError:
            return False

    def show(self):
        self.window.deiconify()
        self.window.lift()
        self.window.focus_force()

    def _page_destroyed(self):
        if self.closed:return
        self.closed=True
        self._cancel.set()
        for timer in list(self._timers):
            try:self.window.after_cancel(timer)
            except tk.TclError:pass
        self._timers.clear()

    def close(self):
        if self.closed:
            return
        self.closed = True
        self._cancel.set()
        for timer in list(self._timers):
            try:
                self.window.after_cancel(timer)
            except tk.TclError:
                pass
        self._timers.clear()
        try:
            self.window.destroy()
        except tk.TclError:
            pass
