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
from .kick import LANGUAGES, KickClient, KickError, filter_streams, parse_slug
from .layout import ScrollableTree, fit_window, zoom_factor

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


def _tree(parent, columns, height):
    frame = ScrollableTree(parent, columns=tuple(key for key, _, _ in columns),
                           show='tree headings', selectmode='browse', height=height)
    frame.tree.heading('#0', text=tr('配信者'), anchor='w')
    frame.tree.column('#0', width=AUTHOR_WIDTH, minwidth=120, stretch=False)
    for key, label, width in columns:
        frame.tree.heading(key, text=tr(label))
        frame.tree.column(key, width=width, minwidth=50, stretch=key == 'title')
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
        self._later(self._refresh_interval_ms(), self._auto_refresh)

    def _refresh_minutes(self):
        try:
            mins = int((getattr(self.app, 'settings', {}) or {}).get('kick_popular_refresh_minutes', 5))
        except (TypeError, ValueError):
            mins = 5
        return max(1, min(60, mins))

    def _refresh_interval_ms(self):
        return self._refresh_minutes() * 60000

    def _later(self, delay, callback):
        def run():
            self._timers.discard(timer)
            if not self._closed:
                callback()
        timer = self.after(delay, run)
        self._timers.add(timer)

    def _auto_refresh(self):
        if not (self._is_search and self.query.get().strip()):
            self.load_popular()
        self._later(self._refresh_interval_ms(), self._auto_refresh)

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
        mins = self._refresh_minutes()
        if mins == 5:
            self.status.set(tr('Kickの人気配信 {0}件（5分ごとに自動更新）').format(len(self.popular)))
        else:
            self.status.set(tr('Kickの人気配信 {0}件（{1}分ごとに自動更新）').format(len(self.popular), mins))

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
                stream['title'] if stream['is_live'] else ''))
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
        ttk.Button(nav, text=tr('Kick専用設定'),
                   command=getattr(app, 'open_kick_settings', lambda: None)).pack(side='left', padx=(0, 8))
        ttk.Button(nav, text=tr('Kickにログイン'), command=app.kick_login).pack(side='right')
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
        ttk.Label(footer, textvariable=app.status, style='Muted.TLabel',
                  wraplength=950).pack(anchor='w', pady=(6, 0))
        self._shown = None
        self._closed = False
        self.bind('<Destroy>', lambda e: self.close() if e.widget is self else None, add='+')
        self._timer = self.after(0, self._tick)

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
        key = tuple((slug, stream.get('title', '')) for slug, stream in playing)
        if key == self._shown:
            return
        self._shown = key
        selected = self.selected_slug()
        self.tree.delete(*self.tree.get_children())
        for slug, stream in playing:
            self.tree.insert('', 'end', iid=slug, text=author_label(stream), values=(
                'Kick', stream.get('title', ''), tr('再生中')))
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
        menu.add_command(label=tr('既定のブラウザで表示する'), command=self.open_selected)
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
        self.icons.close()
        try:
            self.after_cancel(self._timer)
        except tk.TclError:
            pass


class KickDiscoveryWindow:
    """Separate window: one tab per list, same columns as the Kick tab."""

    def __init__(self, root, app):
        self.app = app
        self.window = tk.Toplevel(root)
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
        # fit_window sizes the minimum from the content; keep the lists wide.
        width = min(WINDOW_MIN_WIDTH, self.window.winfo_screenwidth() - 100)
        self.window.minsize(max(width, self.window.minsize()[0]), self.window.minsize()[1])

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
