"""Niconico-style smooth scrolling comment overlay for MPC-BE on Windows.

Reproduces the layout and timing model of assets/comments.lua (720p logical
coordinates, collision-free lanes with catch-up speed checks, dynamic speed
scaling under high chat volume, never cutting off active comments mid-scroll)
rendered onto a click-through Win32 layered window (UpdateLayeredWindow +
GDI+ stroked text) that tracks MPC-BE's video viewport.
"""
from collections import OrderedDict, deque
import ctypes
from ctypes import wintypes as W
import math
import os
from pathlib import Path
import queue
import re
import threading
import time

# Kick chat carries stamps (emotes) inline as [emote:<id>:<name>].
EMOTE_TOKEN = re.compile(r'\[emote:(\d{1,12}):([^\[\]]{1,60})\]')
EMOTE_URL = 'https://files.kick.com/emotes/{0}/fullsize'
EMOTE_MAX_BYTES = 2 * 1024 * 1024
EMOTE_SCALE = 1.15  # stamp height relative to the font size
IMAGE_SIGNATURES = (b'\x89PNG\r\n\x1a\n', b'GIF87a', b'GIF89a', b'\xff\xd8\xff', b'BM')


def _rgb_hex(value):
    """'RRGGBB' (any case, optional #) as upper-case hex, or ''."""
    text = str(value or '').strip().lstrip('#')
    return text.upper() if re.fullmatch(r'[0-9A-Fa-f]{6}', text) else ''


def argb_color(value):
    """GDI+ ARGB for 'RRGGBB'; opaque white when empty or invalid."""
    code = _rgb_hex(value)
    return 0xFF000000 | int(code, 16) if code else 0xFFFFFFFF


def split_emotes(text):
    """[('text', str) | ('emote', id, name)] for a chat line."""
    parts, last = [], 0
    for match in EMOTE_TOKEN.finditer(text or ''):
        if match.start() > last:
            parts.append(('text', text[last:match.start()]))
        parts.append(('emote', match.group(1), match.group(2)))
        last = match.end()
    if last < len(text or ''):
        parts.append(('text', text[last:]))
    return parts


class EmoteStore:
    """Kick stamp images cached on disk, downloaded one at a time off-thread.

    path(id) returns the cached file once it exists; request(id) queues a
    download. Failed ids are not retried during this run."""

    IDLE_SECONDS = 30
    _shared = {}
    _shared_lock = threading.Lock()

    @classmethod
    def shared(cls, directory):
        key = str(Path(directory).resolve())
        with cls._shared_lock:
            store = cls._shared.get(key)
            if store is None:
                store = cls._shared[key] = cls(directory)
            return store

    def __init__(self, directory, fetch=None):
        self.directory = Path(directory)
        self.fetch = fetch or self._fetch
        self._queue = queue.Queue()
        self._pending = set()
        self._failed = set()
        self._lock = threading.Lock()
        self._thread = None

    def _file(self, emote_id):
        return self.directory / f'{emote_id}.img'

    def path(self, emote_id):
        emote_id = str(emote_id)
        if not emote_id.isdigit():
            return None
        target = self._file(emote_id)
        return target if target.is_file() else None

    def request(self, emote_id):
        emote_id = str(emote_id)
        if not emote_id.isdigit() or self.path(emote_id):
            return
        with self._lock:
            if emote_id in self._pending or emote_id in self._failed:
                return
            self._pending.add(emote_id)
            self._queue.put(emote_id)
            # _run clears _thread under this lock before it exits, so an id
            # queued here is always picked up by a running worker.
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True,
                                                name='kick-emotes')
                self._thread.start()

    def failed(self, emote_id):
        return str(emote_id) in self._failed

    def _run(self):
        while True:
            try:
                emote_id = self._queue.get(timeout=self.IDLE_SECONDS)
            except queue.Empty:
                with self._lock:
                    if self._queue.empty():
                        self._thread = None
                        return
                continue
            ok = False
            try:
                data = self.fetch(emote_id)
                if data:
                    self.directory.mkdir(parents=True, exist_ok=True)
                    tmp = self._file(emote_id).with_suffix('.part')
                    tmp.write_bytes(data)
                    tmp.replace(self._file(emote_id))
                    ok = True
            except Exception:
                ok = False
            with self._lock:
                self._pending.discard(emote_id)
                if not ok:
                    self._failed.add(emote_id)

    @staticmethod
    def _fetch(emote_id):
        import requests
        response = requests.get(EMOTE_URL.format(emote_id), timeout=(5, 15),
                                headers={'User-Agent': 'Mozilla/5.0'}, stream=True)
        try:
            if response.status_code != 200:
                return None
            data = b''
            for chunk in response.iter_content(65536):
                data += chunk
                if len(data) > EMOTE_MAX_BYTES:
                    return None
            # Kick serves some stamps as binary/octet-stream, so trust the
            # file's own signature: only formats GDI+ can draw are kept.
            return data if data.startswith(IMAGE_SIGNATURES) else None
        finally:
            response.close()


class CommentOverlayEngine:
    """Pure-Python port of comments.lua's layout, lane collision, and timing."""

    def __init__(self, flow=True, duration=7.0, lanes=12, font='Meiryo',
                 size=44, opacity=100, outline=3, fps=120, delay=0.0):
        self._lock = threading.Lock()
        self.comments = []
        self.arrivals = []
        self.pending = deque(maxlen=500)
        self.flow = True
        self.duration = 7.0
        self.lanes = 12
        self.font = 'Meiryo'
        self.size = 44
        self.opacity = 100
        self.outline = 3
        self.fps = 120
        self.delay = 0.0
        self._paused = False
        self._speed = 1.0
        self._clock_real = None
        self._clock_virt = 0.0
        self.configure(flow=flow, duration=duration, lanes=lanes, font=font,
                       size=size, opacity=opacity, outline=outline, fps=fps, delay=delay)

    def _virtual_now_locked(self, real_now=None):
        real = time.monotonic() if real_now is None else float(real_now)
        if self._clock_real is None:
            self._clock_real = real
            self._clock_virt = real
            return self._clock_virt
        dt = max(0.0, real - self._clock_real)
        self._clock_real = real
        if not self._paused:
            self._clock_virt += dt * self._speed
        return self._clock_virt

    def set_playback_state(self, paused=False, speed=1.0, real_now=None):
        """Sync pause and playback speed (for mpv timeshift/local playback)."""
        with self._lock:
            self._virtual_now_locked(real_now)
            self._paused = bool(paused)
            try:
                sp = float(speed)
                if math.isfinite(sp) and sp > 0:
                    self._speed = max(0.1, min(10.0, sp))
            except (TypeError, ValueError):
                pass

    def configure(self, flow=None, duration=None, lanes=None, font=None,
                  size=None, opacity=None, outline=None, fps=None, delay=None):
        with self._lock:
            if flow is not None:
                self.flow = bool(flow)
            if duration is not None:
                try:
                    val = float(duration)
                    if math.isfinite(val):
                        self.duration = max(2.0, min(20.0, val))
                except (TypeError, ValueError):
                    pass
            if lanes is not None:
                try:
                    self.lanes = max(4, min(24, int(float(lanes))))
                except (TypeError, ValueError):
                    pass
            if font is not None:
                clean = ''.join(ch for ch in str(font).strip()
                                if ch not in '{},\\\r\n')[:99]
                if clean:
                    self.font = clean
            if size is not None:
                try:
                    self.size = max(12, min(120, int(float(size))))
                except (TypeError, ValueError):
                    pass
            if opacity is not None:
                try:
                    self.opacity = max(10, min(100, int(float(opacity))))
                except (TypeError, ValueError):
                    pass
            if outline is not None:
                try:
                    self.outline = max(0, min(8, int(float(outline))))
                except (TypeError, ValueError):
                    pass
            if fps is not None:
                try:
                    self.fps = max(1, min(240, int(float(fps))))
                except (TypeError, ValueError):
                    pass
            if delay is not None:
                try:
                    val = float(delay)
                    if math.isfinite(val):
                        self.delay = max(0.0, min(30.0, val))
                except (TypeError, ValueError):
                    pass

    def clear(self):
        with self._lock:
            self.comments.clear()
            self.arrivals.clear()
            self.pending.clear()

    def remove(self, comment_id):
        """Drop a comment by Kick message id (deleted by a moderator)."""
        comment_id = str(comment_id or '')
        if not comment_id:
            return
        with self._lock:
            self.comments = [c for c in self.comments if c.get('id') != comment_id]
            self.pending = deque((p for p in self.pending if p[3] != comment_id),
                                 maxlen=self.pending.maxlen)

    def has_active(self, now=None):
        with self._lock:
            t = self._virtual_now_locked() if now is None else now
            return bool(self.pending) or any(t - c['at'] < c['duration'] for c in self.comments)

    @staticmethod
    def _logical_canvas(pixel_w, pixel_h):
        if pixel_w <= 0 or pixel_h <= 0:
            return 1920.0, 1080.0
        return float(pixel_w) * 1080.0 / float(pixel_h), 1080.0

    @staticmethod
    def _estimate_width(text, font_size):
        # CJK / wide glyphs ~1.0em, ASCII ~0.58em; slight safety margin prevents overlap.
        # A stamp is drawn about EMOTE_SCALE em square.
        units = 0.0
        for part in split_emotes(text):
            if part[0] == 'emote':
                units += EMOTE_SCALE + 0.1
                continue
            for ch in part[1]:
                units += 0.62 if ord(ch) < 128 else 1.02
        return max(font_size, units * font_size)

    def _active_duration_locked(self, now):
        self.arrivals = [t for t in self.arrivals if t <= now and now - t <= 2.0]
        pressure = max(len(self.comments), len(self.arrivals) * 2)
        base = self.duration
        min_dur = min(base, 3.2)
        if pressure <= 4:
            return base
        scale = min(1.0, (pressure - 4) / 46.0)
        return base - scale * (base - min_dur)

    def add(self, text, pixel_w=1920, pixel_h=1080, now=None, color='', comment_id=''):
        text = str(text or '').replace('\r', ' ').replace('\n', ' ').strip()[:300]
        if not text:
            return False
        color = color if _rgb_hex(color) else ''
        comment_id = str(comment_id or '')
        with self._lock:
            t = self._virtual_now_locked() if now is None else now
            if self.delay > 0.0:
                self.pending.append((t + self.delay, text, color, comment_id))
                return True
            return self._insert_locked(text, pixel_w, pixel_h, t, color, comment_id)

    def _insert_locked(self, text, pixel_w, pixel_h, now, color='', comment_id=''):
        w, h = self._logical_canvas(pixel_w, pixel_h)
        self.comments = [c for c in self.comments if now - c['at'] < c['duration']]
        if len(self.arrivals) < 200:
            self.arrivals.append(now)
        cur_duration = self._active_duration_locked(now)
        # Speed up active comments smoothly without jumping or cutting them off.
        for c in self.comments:
            if c['flow'] and c['duration'] > cur_duration:
                progress = max(0.0, (now - c['at']) / c['duration'])
                c['duration'] = cur_duration
                c['at'] = now - progress * cur_duration
        if len(self.comments) >= 100:
            return False

        # 1080p logical canvas: kick_comment_size maps 1:1 to pixels at 1080p.
        font_size = float(self.size)
        width = self._estimate_width(text, font_size)
        parts = split_emotes(text)
        parts = parts if any(p[0] == 'emote' for p in parts) else None
        natural_row_h = max(font_size + 14.0, 48.0)
        max_row_h = max(32.0, (h - 36.0) / max(1, self.lanes))
        row_h = min(natural_row_h, max_row_h)

        if self.flow:
            chosen = None
            for lane in range(self.lanes):
                y = 18.0 + lane * row_h
                if y + font_size > h - 10.0:
                    break
                free = True
                for c in self.comments:
                    if not c['flow']:
                        continue
                    if abs(c['y'] - y) < max(c['size'], font_size) + 9.0:
                        c_dur = c['duration']
                        x = w - ((now - c['at']) / c_dur) * (w + c['width'])
                        if x + c['width'] + 36.0 > w:
                            free = False
                            break
                        new_speed = (w + width) / cur_duration
                        old_speed = (w + c['width']) / c_dur
                        if (new_speed > old_speed
                                and (w - x - c['width']) / (new_speed - old_speed)
                                < (x + c['width']) / old_speed):
                            free = False
                            break
                if free:
                    chosen = y
                    break
            if chosen is None:
                best_lane = 0
                best_score = float('inf')
                for lane in range(self.lanes):
                    y = 18.0 + lane * row_h
                    if y + font_size > h - 10.0:
                        break
                    score = sum(1 for c in self.comments
                                if c['flow'] and abs(c['y'] - y) < row_h * 0.6)
                    if score < best_score:
                        best_score = score
                        best_lane = lane
                chosen = 18.0 + best_lane * row_h
            self.comments.append({
                'text': text, 'at': now, 'duration': cur_duration,
                'y': chosen, 'size': font_size, 'font': self.font,
                'width': width, 'parts': parts, 'flow': True,
                'opacity': self.opacity, 'outline': self.outline,
                'color': color, 'id': comment_id,
            })
        else:
            used = {round(c['y']) for c in self.comments if not c['flow']}
            chosen = h - 28.0 - font_size
            for slot in range(min(self.lanes, 8)):
                cand = h - 28.0 - font_size - slot * row_h
                if cand < 18.0:
                    break
                if round(cand) not in used:
                    chosen = cand
                    break
            self.comments.append({
                'text': text, 'at': now, 'duration': self.duration,
                'y': chosen, 'size': font_size, 'font': self.font,
                'width': width, 'parts': parts, 'flow': False,
                'opacity': self.opacity, 'outline': self.outline,
                'color': color, 'id': comment_id,
            })
        return True

    def frame(self, pixel_w, pixel_h, now=None):
        """Return list of draw commands in pixel coordinates for the current frame."""
        if pixel_w <= 0 or pixel_h <= 0:
            return []
        w, h = self._logical_canvas(pixel_w, pixel_h)
        scale = float(pixel_h) / 1080.0
        result = []
        with self._lock:
            t = self._virtual_now_locked() if now is None else now
            # Delay can change between arrivals, so pending is not
            # necessarily sorted by ready time; scan all of it.
            waiting = deque()
            while self.pending:
                ready_at, text, color, comment_id = self.pending.popleft()
                if ready_at <= t:
                    if t - ready_at < 10.0:
                        self._insert_locked(text, pixel_w, pixel_h, t, color, comment_id)
                else:
                    waiting.append((ready_at, text, color, comment_id))
            self.pending = waiting
            keep = []
            for c in self.comments:
                elapsed = t - c['at']
                if elapsed < c['duration']:
                    keep.append(c)
                    if c['flow']:
                        x_logical = w - (elapsed / c['duration']) * (w + c['width'])
                        center = False
                    else:
                        x_logical = max(18.0, (w - c['width']) / 2.0)
                        center = True
                    result.append({
                        'text': c['text'],
                        'parts': c.get('parts'),
                        'x': x_logical * scale,
                        'y': c['y'] * scale,
                        'size': max(10.0, c['size'] * scale),
                        'font': c['font'],
                        'opacity': c['opacity'],
                        'outline': max(0.0, c['outline'] * scale),
                        'center': center,
                        'color': c.get('color') or '',
                    })
            self.comments = keep
        return result


# --- Win32 GDI+ layered click-through overlay ------------------------

if os.name == 'nt':
    _user32 = ctypes.WinDLL('user32', use_last_error=True)
    _gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)
    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    _LRESULT = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)
    _WNDENUMPROC = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)

    _WS_POPUP = 0x80000000
    _WS_EX_LAYERED = 0x00080000
    _WS_EX_TRANSPARENT = 0x00000020
    _WS_EX_NOACTIVATE = 0x08000000
    _WS_EX_TOOLWINDOW = 0x00000080
    _WS_EX_TOPMOST = 0x00000008

    _SW_HIDE = 0
    _SW_SHOWNOACTIVATE = 4
    _SWP_NOACTIVATE = 0x0010
    _SWP_SHOWWINDOW = 0x0040
    _SWP_NOSIZE = 0x0001
    _SWP_NOMOVE = 0x0002
    _SWP_NOZORDER = 0x0004
    _GWL_EXSTYLE = -20
    _GW_HWNDPREV = 3
    _HWND_TOP = W.HWND(0)
    _HWND_TOPMOST = W.HWND(-1)
    _HWND_NOTOPMOST = W.HWND(-2)
    _ULW_ALPHA = 0x00000002
    _AC_SRC_OVER = 0x00
    _AC_SRC_ALPHA = 0x01
    _DIB_RGB_COLORS = 0
    _PM_REMOVE = 0x0001

    class _WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ('cbSize', W.UINT), ('style', W.UINT), ('lpfnWndProc', _WNDPROC),
            ('cbClsExtra', ctypes.c_int), ('cbWndExtra', ctypes.c_int),
            ('hInstance', W.HINSTANCE), ('hIcon', W.HICON),
            ('hCursor', W.HANDLE), ('hbrBackground', W.HBRUSH),
            ('lpszMenuName', W.LPCWSTR), ('lpszClassName', W.LPCWSTR),
            ('hIconSm', W.HICON),
        ]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ('biSize', W.DWORD), ('biWidth', W.LONG), ('biHeight', W.LONG),
            ('biPlanes', W.WORD), ('biBitCount', W.WORD),
            ('biCompression', W.DWORD), ('biSizeImage', W.DWORD),
            ('biXPelsPerMeter', W.LONG), ('biYPelsPerMeter', W.LONG),
            ('biClrUsed', W.DWORD), ('biClrImportant', W.DWORD),
        ]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [('bmiHeader', _BITMAPINFOHEADER), ('bmiColors', W.DWORD * 3)]

    class _BLENDFUNCTION(ctypes.Structure):
        _fields_ = [('BlendOp', ctypes.c_ubyte), ('BlendFlags', ctypes.c_ubyte),
                    ('SourceConstantAlpha', ctypes.c_ubyte), ('AlphaFormat', ctypes.c_ubyte)]

    class _POINT(ctypes.Structure):
        _fields_ = [('x', W.LONG), ('y', W.LONG)]

    class _SIZE(ctypes.Structure):
        _fields_ = [('cx', W.LONG), ('cy', W.LONG)]

    class _RectF(ctypes.Structure):
        _fields_ = [('X', ctypes.c_float), ('Y', ctypes.c_float),
                    ('Width', ctypes.c_float), ('Height', ctypes.c_float)]

    class _GdiplusStartupInput(ctypes.Structure):
        _fields_ = [('GdiplusVersion', W.UINT), ('DebugEventCallback', ctypes.c_void_p),
                    ('SuppressBackgroundThread', W.BOOL), ('SuppressExternalCodecs', W.BOOL)]

    _user32.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
    _user32.DefWindowProcW.restype = _LRESULT
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = W.ATOM
    _user32.CreateWindowExW.argtypes = [
        W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID,
    ]
    _user32.CreateWindowExW.restype = W.HWND
    _user32.DestroyWindow.argtypes = [W.HWND]
    _user32.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
    _user32.SetWindowPos.argtypes = [W.HWND, W.HWND, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, W.UINT]
    _user32.GetWindowLongPtrW.argtypes = [W.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.GetWindow.argtypes = [W.HWND, W.UINT]
    _user32.GetWindow.restype = W.HWND
    _user32.IsWindow.argtypes = [W.HWND]
    _user32.IsWindowVisible.argtypes = [W.HWND]
    _user32.IsIconic.argtypes = [W.HWND]
    _user32.GetWindowRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
    _user32.GetClientRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
    _user32.ClientToScreen.argtypes = [W.HWND, ctypes.POINTER(_POINT)]
    _user32.GetDC.argtypes = [W.HWND]
    _user32.GetDC.restype = W.HDC
    _user32.ReleaseDC.argtypes = [W.HWND, W.HDC]
    _user32.UpdateLayeredWindow.argtypes = [
        W.HWND, W.HDC, ctypes.POINTER(_POINT), ctypes.POINTER(_SIZE),
        W.HDC, ctypes.POINTER(_POINT), W.COLORREF,
        ctypes.POINTER(_BLENDFUNCTION), W.DWORD,
    ]
    _user32.PeekMessageW.argtypes = [ctypes.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT]
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(W.MSG)]
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(W.MSG)]
    _gdi32.CreateCompatibleDC.argtypes = [W.HDC]
    _gdi32.CreateCompatibleDC.restype = W.HDC
    _gdi32.DeleteDC.argtypes = [W.HDC]
    _gdi32.CreateDIBSection.argtypes = [W.HDC, ctypes.POINTER(_BITMAPINFO), W.UINT,
                                        ctypes.POINTER(ctypes.c_void_p), W.HANDLE, W.DWORD]
    _gdi32.CreateDIBSection.restype = W.HBITMAP
    _gdi32.SelectObject.argtypes = [W.HDC, W.HGDIOBJ]
    _gdi32.SelectObject.restype = W.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [W.HGDIOBJ]
    _kernel32.GetModuleHandleW.argtypes = [W.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = W.HMODULE

    _CLASS_NAME = 'NicoLiveKickCommentOverlay'
    _CLASS_LOCK = threading.Lock()
    _CLASS_REGISTERED = False
    _WNDPROC_REF = None


def find_mpc_be_windows(pid):
    """Return (main_hwnd, video_rect) for a running MPC-BE process, or (None, None)."""
    if os.name != 'nt' or not pid:
        return None, None
    found = []

    def enum_top(hwnd, _lp):
        proc_id = W.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
        if proc_id.value != pid or not _user32.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, cls, 256)
        r = W.RECT()
        _user32.GetWindowRect(hwnd, ctypes.byref(r))
        area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
        if area > 0:
            found.append((cls.value in ('MPC-BE', 'mpv'), area, hwnd))
        return True

    _user32.EnumWindows(_WNDENUMPROC(enum_top), 0)
    if not found:
        return None, None
    found.sort(key=lambda item: (item[0], item[1]), reverse=True)
    main_hwnd = found[0][2]
    return main_hwnd, mpc_be_video_rect(main_hwnd)


def mpc_be_video_rect(main_hwnd):
    """Screen rectangle (left, top, width, height) of MPC-BE's video viewport."""
    if os.name != 'nt' or not main_hwnd or not _user32.IsWindow(main_hwnd):
        return None
    if not _user32.IsWindowVisible(main_hwnd) or _user32.IsIconic(main_hwnd):
        return None
    candidates = []

    def enum_child(hwnd, _lp):
        if not _user32.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(256)
        txt = ctypes.create_unicode_buffer(64)
        _user32.GetClassNameW(hwnd, cls, 256)
        _user32.GetWindowTextW(hwnd, txt, 64)
        cname = cls.value
        if cname in ('VRWindow', 'madVR') or (cname.startswith('Afx:') and not txt.value):
            r = W.RECT()
            _user32.GetWindowRect(hwnd, ctypes.byref(r))
            w = r.right - r.left
            h = r.bottom - r.top
            if w >= 64 and h >= 64:
                priority = 2 if cname in ('VRWindow', 'madVR') else 1
                candidates.append((priority, w * h, (r.left, r.top, w, h)))
        return True

    _user32.EnumChildWindows(main_hwnd, _WNDENUMPROC(enum_child), 0)
    if candidates:
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return candidates[0][2]

    cr = W.RECT()
    if not _user32.GetClientRect(main_hwnd, ctypes.byref(cr)):
        return None
    w = cr.right - cr.left
    h = cr.bottom - cr.top
    if w < 64 or h < 64:
        return None
    pt = _POINT(0, 0)
    _user32.ClientToScreen(main_hwnd, ctypes.byref(pt))
    return (pt.x, pt.y, w, h)


class _GdipCanvas:
    """Reusable GDI+ premultiplied ARGB surface for UpdateLayeredWindow."""

    _PIXEL_FORMAT_32BPP_PARGB = 0x000E200B

    def __init__(self):
        self.gdip = ctypes.WinDLL('gdiplus')
        self._bind()
        self.token = ctypes.c_void_p()
        si = _GdiplusStartupInput(1, None, 0, 0)
        if self.gdip.GdiplusStartup(ctypes.byref(self.token), ctypes.byref(si), None) != 0:
            raise OSError('GdiplusStartup failed')
        self.screen_dc = _user32.GetDC(None)
        self.mem_dc = _gdi32.CreateCompatibleDC(self.screen_dc)
        self.bitmap = None
        self.old_bitmap = None
        self.gp_bitmap = ctypes.c_void_p()
        self.bits = ctypes.c_void_p()
        self.width = 0
        self.height = 0
        self.families = {}
        self.images = {}      # emote id -> (GpImage, width, height) or None
        self.advances = {}    # (text, font, size) -> pixel advance
        self.sprites = OrderedDict()  # NicoJK-style per-comment bitmap cache -> (GpBitmap, w, h, pad_x, pad_y)
        self._dirty_rows = None       # (top_row, bottom_row) touched in previous frame
        self.fmt = ctypes.c_void_p()
        self.center_fmt = ctypes.c_void_p()
        # 0x1000 = NoWrap, 0x0800 = MeasureTrailingSpaces
        self.gdip.GdipCreateStringFormat(0x1800, 0, ctypes.byref(self.fmt))
        self.gdip.GdipCreateStringFormat(0x1800, 0, ctypes.byref(self.center_fmt))
        if self.center_fmt.value:
            self.gdip.GdipSetStringFormatAlign(self.center_fmt, 1)  # Center

    def _bind(self):
        g = self.gdip
        vp = ctypes.c_void_p
        pvp = ctypes.POINTER(vp)
        g.GdiplusStartup.argtypes = [pvp, ctypes.POINTER(_GdiplusStartupInput), vp]
        g.GdiplusShutdown.argtypes = [vp]
        g.GdipCreateBitmapFromScan0.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, vp, pvp]
        g.GdipDisposeImage.argtypes = [vp]
        g.GdipGetImageGraphicsContext.argtypes = [vp, pvp]
        g.GdipDeleteGraphics.argtypes = [vp]
        g.GdipSetPageUnit.argtypes = [vp, ctypes.c_int]
        g.GdipSetSmoothingMode.argtypes = [vp, ctypes.c_int]
        g.GdipSetTextRenderingHint.argtypes = [vp, ctypes.c_int]
        g.GdipCreateFontFamilyFromName.argtypes = [W.LPCWSTR, vp, pvp]
        g.GdipGetGenericFontFamilySansSerif.argtypes = [pvp]
        g.GdipDeleteFontFamily.argtypes = [vp]
        g.GdipCreateStringFormat.argtypes = [ctypes.c_int, W.WORD, pvp]
        g.GdipSetStringFormatAlign.argtypes = [vp, ctypes.c_int]
        g.GdipDeleteStringFormat.argtypes = [vp]
        g.GdipCreatePath.argtypes = [ctypes.c_int, pvp]
        g.GdipDeletePath.argtypes = [vp]
        g.GdipAddPathString.argtypes = [vp, W.LPCWSTR, ctypes.c_int, vp, ctypes.c_int,
                                        ctypes.c_float, ctypes.POINTER(_RectF), vp]
        g.GdipCreatePen1.argtypes = [W.DWORD, ctypes.c_float, ctypes.c_int, pvp]
        g.GdipSetPenLineJoin.argtypes = [vp, ctypes.c_int]
        g.GdipDeletePen.argtypes = [vp]
        g.GdipCreateSolidFill.argtypes = [W.DWORD, pvp]
        g.GdipDeleteBrush.argtypes = [vp]
        g.GdipDrawPath.argtypes = [vp, vp, vp]
        g.GdipFillPath.argtypes = [vp, vp, vp]
        g.GdipGetPathWorldBounds.argtypes = [vp, ctypes.POINTER(_RectF), vp, vp]
        g.GdipLoadImageFromFile.argtypes = [W.LPCWSTR, pvp]
        g.GdipGetImageWidth.argtypes = [vp, ctypes.POINTER(W.UINT)]
        g.GdipGetImageHeight.argtypes = [vp, ctypes.POINTER(W.UINT)]
        g.GdipDrawImageRectI.argtypes = [vp, vp, ctypes.c_int, ctypes.c_int,
                                         ctypes.c_int, ctypes.c_int]
        g.GdipDrawImageI.argtypes = [vp, vp, ctypes.c_int, ctypes.c_int]
        g.GdipSetInterpolationMode.argtypes = [vp, ctypes.c_int]

    def _ensure_size(self, width, height):
        if width == self.width and height == self.height and self.bitmap:
            return
        if self.gp_bitmap.value:
            self.gdip.GdipDisposeImage(self.gp_bitmap)
            self.gp_bitmap = ctypes.c_void_p()
        if self.bitmap:
            _gdi32.SelectObject(self.mem_dc, self.old_bitmap)
            _gdi32.DeleteObject(self.bitmap)
            self.bitmap = None
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        self.bits = ctypes.c_void_p()
        self.bitmap = _gdi32.CreateDIBSection(
            self.mem_dc, ctypes.byref(bmi), _DIB_RGB_COLORS,
            ctypes.byref(self.bits), None, 0)
        self.old_bitmap = _gdi32.SelectObject(self.mem_dc, self.bitmap)
        if self.bits.value:
            self.gdip.GdipCreateBitmapFromScan0(
                width, height, width * 4, self._PIXEL_FORMAT_32BPP_PARGB,
                self.bits, ctypes.byref(self.gp_bitmap))
        self.width = width
        self.height = height
        self._dirty_rows = (0, height)

    def _font_family(self, name):
        fam = self.families.get(name)
        if fam:
            return fam
        fam = ctypes.c_void_p()
        if self.gdip.GdipCreateFontFamilyFromName(name, None, ctypes.byref(fam)) != 0 or not fam.value:
            self.gdip.GdipGetGenericFontFamilySansSerif(ctypes.byref(fam))
        self.families[name] = fam
        return fam

    def _draw_text(self, graphics, text, item, x, center_width=0):
        """White bold text with a black outline at (x, item['y'])."""
        if not text:
            return
        fam = self._font_family(item['font'])
        path = ctypes.c_void_p()
        if self.gdip.GdipCreatePath(0, ctypes.byref(path)) != 0:
            return
        try:
            if center_width and self.center_fmt.value:
                rect = _RectF(0.0, float(item['y']), float(center_width), 0.0)
                fmt = self.center_fmt
            else:
                rect = _RectF(float(x), float(item['y']), 0.0, 0.0)
                fmt = self.fmt
            self.gdip.GdipAddPathString(path, text, len(text), fam, 1,  # 1 = Bold
                                        float(item['size']), ctypes.byref(rect), fmt)
            outline_w = float(item['outline']) * 2.0
            if outline_w >= 0.5:
                pen = ctypes.c_void_p()
                if self.gdip.GdipCreatePen1(0xFF000000, outline_w, 2, ctypes.byref(pen)) == 0:
                    try:
                        self.gdip.GdipSetPenLineJoin(pen, 2)  # Round
                        self.gdip.GdipDrawPath(graphics, pen, path)
                    finally:
                        self.gdip.GdipDeletePen(pen)
            brush = ctypes.c_void_p()
            if self.gdip.GdipCreateSolidFill(argb_color(item.get('color')), ctypes.byref(brush)) == 0:
                try:
                    self.gdip.GdipFillPath(graphics, brush, path)
                finally:
                    self.gdip.GdipDeleteBrush(brush)
        finally:
            self.gdip.GdipDeletePath(path)

    def _advance(self, text, item):
        """Pixel width a text run takes, spaces included (cached)."""
        size = float(item['size'])
        key = (text, item['font'], round(size, 1))
        cached = self.advances.get(key)
        if cached is not None:
            return cached
        core = text.strip()
        spaces = (len(text) - len(text.lstrip())) + (len(text) - len(text.rstrip()))
        width = spaces * size * 0.3
        if core:
            path = ctypes.c_void_p()
            if self.gdip.GdipCreatePath(0, ctypes.byref(path)) == 0:
                try:
                    rect = _RectF(0.0, 0.0, 0.0, 0.0)
                    self.gdip.GdipAddPathString(path, core, len(core), self._font_family(item['font']),
                                                1, size, ctypes.byref(rect), self.fmt)
                    bounds = _RectF()
                    if self.gdip.GdipGetPathWorldBounds(path, ctypes.byref(bounds), None, None) == 0:
                        width += max(0.0, bounds.X) + max(0.0, bounds.Width) + size * 0.08
                finally:
                    self.gdip.GdipDeletePath(path)
        if len(self.advances) > 2000:
            self.advances.clear()
        self.advances[key] = width
        return width

    def _image(self, emote_id, emotes):
        """Loaded GDI+ stamp image, None while missing or unreadable."""
        if emote_id in self.images:
            return self.images[emote_id]
        path = emotes.path(emote_id) if emotes else None
        if not path:
            return None
        image = ctypes.c_void_p()
        if self.gdip.GdipLoadImageFromFile(str(path), ctypes.byref(image)) != 0 or not image.value:
            self.images[emote_id] = None  # e.g. WebP: GDI+ cannot read it
            return None
        w, h = W.UINT(), W.UINT()
        self.gdip.GdipGetImageWidth(image, ctypes.byref(w))
        self.gdip.GdipGetImageHeight(image, ctypes.byref(h))
        if not w.value or not h.value:
            self.gdip.GdipDisposeImage(image)
            self.images[emote_id] = None
            return None
        self.images[emote_id] = (image, w.value, h.value)
        return self.images[emote_id]

    def _draw_parts(self, graphics, item, canvas_width, emotes):
        """Text runs and stamp images side by side on one line."""
        size = float(item['size'])
        stamp_h = size * EMOTE_SCALE
        runs = []
        for part in item['parts']:
            if part[0] == 'text':
                runs.append(('text', part[1], self._advance(part[1], item)))
                continue
            image = self._image(part[1], emotes)
            if image:
                runs.append(('image', image, stamp_h * image[1] / image[2] + size * 0.1))
            elif emotes and emotes.failed(part[1]):
                label = f':{part[2]}:'
                runs.append(('text', label, self._advance(label, item)))
            else:
                runs.append(('gap', None, stamp_h + size * 0.1))  # still downloading
        total = sum(run[2] for run in runs)
        x = max(18.0, (canvas_width - total) / 2.0) if item.get('center') else float(item['x'])
        top = float(item['y']) + size * 0.08
        for kind, value, advance in runs:
            if kind == 'text':
                self._draw_text(graphics, value, item, x)
            elif kind == 'image':
                image, w, h = value
                self.gdip.GdipDrawImageRectI(graphics, image, int(x), int(top),
                                             max(1, int(stamp_h * w / h)), max(1, int(stamp_h)))
            x += advance

    def _dispose_images(self):
        for entry in self.images.values():
            if entry:
                self.gdip.GdipDisposeImage(entry[0])
        self.images.clear()

    def _dispose_sprites(self):
        for entry in self.sprites.values():
            if entry and entry[0].value:
                self.gdip.GdipDisposeImage(entry[0])
        self.sprites.clear()

    def _sprite_key(self, item, emotes):
        parts = item.get('parts')
        emote_sig = None
        if parts:
            emote_sig = tuple(
                (p[1], bool(self._image(p[1], emotes)), bool(emotes and emotes.failed(p[1])))
                for p in parts if p[0] == 'emote'
            )
        return (
            item['text'],
            item['font'],
            round(float(item['size']), 1),
            round(float(item['outline']), 1),
            item.get('color', ''),
            emote_sig,
        )

    def _get_or_bake_sprite(self, item, emotes):
        """NicoJK-style per-comment pre-rendered GDI+ bitmap (cached)."""
        key = self._sprite_key(item, emotes)
        cached = self.sprites.get(key)
        if cached is not None:
            self.sprites.move_to_end(key)
            return cached

        size = float(item['size'])
        outline = float(item['outline'])
        pad = max(4, int(math.ceil(outline * 2.0 + 4.0)))
        parts = item.get('parts')
        if parts:
            stamp_h = size * EMOTE_SCALE
            runs = []
            for part in parts:
                if part[0] == 'text':
                    runs.append(('text', part[1], self._advance(part[1], item)))
                    continue
                image = self._image(part[1], emotes)
                if image:
                    runs.append(('image', image, stamp_h * image[1] / image[2] + size * 0.1))
                elif emotes and emotes.failed(part[1]):
                    label = f':{part[2]}:'
                    runs.append(('text', label, self._advance(label, item)))
                else:
                    runs.append(('gap', None, stamp_h + size * 0.1))
            content_w = sum(run[2] for run in runs)
            content_h = max(size * 1.45, stamp_h + size * 0.2)
        else:
            runs = None
            content_w = self._advance(item['text'], item)
            content_h = size * 1.45

        sw = max(2, min(4096, int(math.ceil(content_w)) + pad * 2))
        sh = max(2, min(512, int(math.ceil(content_h)) + pad * 2))
        bmp = ctypes.c_void_p()
        if self.gdip.GdipCreateBitmapFromScan0(
                sw, sh, 0, self._PIXEL_FORMAT_32BPP_PARGB, None, ctypes.byref(bmp)) != 0 or not bmp.value:
            return None
        g = ctypes.c_void_p()
        if self.gdip.GdipGetImageGraphicsContext(bmp, ctypes.byref(g)) != 0:
            self.gdip.GdipDisposeImage(bmp)
            return None
        try:
            self.gdip.GdipSetPageUnit(g, 2)
            self.gdip.GdipSetSmoothingMode(g, 4)
            self.gdip.GdipSetTextRenderingHint(g, 4)
            self.gdip.GdipSetInterpolationMode(g, 7)
            local_item = dict(item, x=float(pad), y=float(pad), center=False)
            if runs is not None:
                cur_x = float(pad)
                top = float(pad) + size * 0.08
                stamp_h = size * EMOTE_SCALE
                for kind, value, advance in runs:
                    if kind == 'text':
                        self._draw_text(g, value, local_item, cur_x)
                    elif kind == 'image':
                        image, iw, ih = value
                        self.gdip.GdipDrawImageRectI(
                            g, image, int(cur_x), int(top),
                            max(1, int(stamp_h * iw / ih)), max(1, int(stamp_h)))
                    cur_x += advance
            else:
                self._draw_text(g, item['text'], local_item, float(pad))
        finally:
            self.gdip.GdipDeleteGraphics(g)

        entry = (bmp, sw, sh, pad, pad, content_w)
        self.sprites[key] = entry
        while len(self.sprites) > 256:
            _, evicted = self.sprites.popitem(last=False)
            if evicted and evicted[0].value:
                self.gdip.GdipDisposeImage(evicted[0])
        return entry

    def render(self, hwnd, x, y, width, height, items, opacity=100, emotes=None):
        self._ensure_size(width, height)
        if not self.bits.value or not self.gp_bitmap.value:
            return
        # NicoJK-style dirty-row clear: only zero the vertical band drawn last frame.
        if self._dirty_rows is not None:
            top_r, bot_r = self._dirty_rows
            top_r = max(0, min(height, top_r))
            bot_r = max(top_r, min(height, bot_r))
            if bot_r > top_r:
                stride = width * 4
                ctypes.memset(self.bits.value + top_r * stride, 0, (bot_r - top_r) * stride)
            self._dirty_rows = None
        # Trim the stamp cache between frames, never while a line is being
        # laid out: its runs may hold images that would be freed.
        if len(self.images) > 400:
            self._dispose_images()
        min_y, max_y = height, 0
        if items:
            graphics = ctypes.c_void_p()
            if self.gdip.GdipGetImageGraphicsContext(self.gp_bitmap, ctypes.byref(graphics)) == 0:
                try:
                    self.gdip.GdipSetPageUnit(graphics, 2)           # UnitPixel (DPI-independent)
                    for item in items:
                        sprite = self._get_or_bake_sprite(item, emotes)
                        if sprite is not None:
                            bmp, sw, sh, pad_x, pad_y, content_w = sprite
                            if item.get('center'):
                                draw_x = int(max(18.0, (width - content_w) / 2.0) - pad_x)
                            else:
                                draw_x = int(float(item['x']) - pad_x)
                            draw_y = int(float(item['y']) - pad_y)
                            self.gdip.GdipDrawImageI(graphics, bmp, draw_x, draw_y)
                            min_y = min(min_y, draw_y)
                            max_y = max(max_y, draw_y + sh)
                        else:
                            self.gdip.GdipSetSmoothingMode(graphics, 4)
                            self.gdip.GdipSetTextRenderingHint(graphics, 4)
                            self.gdip.GdipSetInterpolationMode(graphics, 7)
                            if item.get('parts'):
                                self._draw_parts(graphics, item, width, emotes)
                            else:
                                self._draw_text(graphics, item['text'], item, float(item['x']),
                                                center_width=width if item.get('center') else 0)
                            min_y, max_y = 0, height
                finally:
                    self.gdip.GdipDeleteGraphics(graphics)
        if max_y > min_y:
            self._dirty_rows = (max(0, min_y), min(height, max_y))
        sca = max(1, min(255, round(int(opacity) * 255 / 100)))
        pt_dst = _POINT(int(x), int(y))
        sz = _SIZE(int(width), int(height))
        pt_src = _POINT(0, 0)
        blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, sca, _AC_SRC_ALPHA)
        _user32.UpdateLayeredWindow(
            hwnd, self.screen_dc, ctypes.byref(pt_dst), ctypes.byref(sz),
            self.mem_dc, ctypes.byref(pt_src), 0, ctypes.byref(blend), _ULW_ALPHA)

    def close(self):
        self._dispose_sprites()
        self._dispose_images()
        for fam in self.families.values():
            if fam.value:
                self.gdip.GdipDeleteFontFamily(fam)
        self.families.clear()
        for fmt_attr in ('fmt', 'center_fmt'):
            handle = getattr(self, fmt_attr, None)
            if handle and handle.value:
                self.gdip.GdipDeleteStringFormat(handle)
                setattr(self, fmt_attr, ctypes.c_void_p())
        if self.gp_bitmap.value:
            self.gdip.GdipDisposeImage(self.gp_bitmap)
            self.gp_bitmap = ctypes.c_void_p()
        if self.bitmap:
            _gdi32.SelectObject(self.mem_dc, self.old_bitmap)
            _gdi32.DeleteObject(self.bitmap)
            self.bitmap = None
        if self.mem_dc:
            _gdi32.DeleteDC(self.mem_dc)
            self.mem_dc = None
        if self.screen_dc:
            _user32.ReleaseDC(None, self.screen_dc)
            self.screen_dc = None
        if self.token.value:
            self.gdip.GdiplusShutdown(self.token)
            self.token = ctypes.c_void_p()


def _ensure_window_class():
    global _CLASS_REGISTERED, _WNDPROC_REF
    with _CLASS_LOCK:
        if _CLASS_REGISTERED:
            return
        _WNDPROC_REF = _WNDPROC(lambda hwnd, msg, wp, lp: _user32.DefWindowProcW(hwnd, msg, wp, lp))
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = _WNDPROC_REF
        wc.hInstance = _kernel32.GetModuleHandleW(None)
        wc.lpszClassName = _CLASS_NAME
        _user32.RegisterClassExW(ctypes.byref(wc))
        _CLASS_REGISTERED = True


class Win32CommentOverlay:
    """Click-through transparent comment overlay window tracking one MPC-BE process."""

    def __init__(self, pid, settings=None, is_alive=None, emotes=None):
        self.pid = int(pid or 0)
        self.is_alive = is_alive
        self.emotes = emotes
        self.engine = CommentOverlayEngine(**self._engine_kwargs(settings))
        self._stop = threading.Event()
        self._rect = (0, 0, 1920, 1080)
        self._thread = None

    @staticmethod
    def _engine_kwargs(settings):
        if not isinstance(settings, dict):
            return {}
        return {
            'flow': settings.get('kick_comment_mode', 'flow') != 'bottom',
            'duration': settings.get('kick_comment_duration', 7.0),
            'lanes': settings.get('kick_comment_lanes', 12),
            'font': settings.get('kick_comment_font', 'Meiryo'),
            'size': settings.get('kick_comment_size', 44),
            'opacity': settings.get('kick_comment_opacity', 100),
            'outline': settings.get('kick_comment_outline', 3),
            'fps': settings.get('kick_comment_fps', 120),
            'delay': settings.get('kick_comment_delay', 0.0),
        }

    def configure(self, settings):
        self.engine.configure(**self._engine_kwargs(settings))

    def set_playback_state(self, paused=False, speed=1.0):
        self.engine.set_playback_state(paused=paused, speed=speed)

    def add(self, text, color='', comment_id=''):
        _, _, w, h = self._rect
        if self.emotes:
            for match in EMOTE_TOKEN.finditer(text or ''):
                self.emotes.request(match.group(1))  # fetch while it waits to appear
        self.engine.add(text, pixel_w=w, pixel_h=h, color=color, comment_id=comment_id)

    def remove(self, comment_id):
        self.engine.remove(comment_id)

    def clear(self):
        self.engine.clear()

    def start(self):
        if os.name != 'nt' or not self.pid:
            return self
        if self._thread and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name='kick-overlay')
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def _sync_zorder(self, overlay_hwnd, mpc_hwnd, rect, rect_changed=True, force_show=False):
        x, y, w, h = rect
        ex_style = _user32.GetWindowLongPtrW(mpc_hwnd, _GWL_EXSTYLE)
        prev = _user32.GetWindow(mpc_hwnd, _GW_HWNDPREV)
        if ex_style & _WS_EX_TOPMOST:
            ov_ex = _user32.GetWindowLongPtrW(overlay_hwnd, _GWL_EXSTYLE)
            if (ov_ex & _WS_EX_TOPMOST) and prev == overlay_hwnd and not rect_changed and not force_show:
                return
            _user32.SetWindowPos(overlay_hwnd, _HWND_TOPMOST, x, y, w, h,
                                 _SWP_NOACTIVATE | _SWP_SHOWWINDOW)
            return
        ov_ex = _user32.GetWindowLongPtrW(overlay_hwnd, _GWL_EXSTYLE)
        if ov_ex & _WS_EX_TOPMOST:
            _user32.SetWindowPos(overlay_hwnd, _HWND_NOTOPMOST, 0, 0, 0, 0,
                                 _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE)
            prev = _user32.GetWindow(mpc_hwnd, _GW_HWNDPREV)
        if prev == overlay_hwnd:
            if rect_changed or force_show:
                _user32.SetWindowPos(overlay_hwnd, None, x, y, w, h,
                                     _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_SHOWWINDOW)
            return
        insert_after = prev if prev else _HWND_TOP
        _user32.SetWindowPos(overlay_hwnd, insert_after, x, y, w, h,
                             _SWP_NOACTIVATE | _SWP_SHOWWINDOW)

    def _run(self):
        _ensure_window_class()
        ex = _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_NOACTIVATE | _WS_EX_TOOLWINDOW
        hwnd = _user32.CreateWindowExW(
            ex, _CLASS_NAME, '', _WS_POPUP, 0, 0, 1, 1,
            None, None, _kernel32.GetModuleHandleW(None), None)
        if not hwnd:
            return
        try:
            canvas = _GdipCanvas()
        except OSError:
            _user32.DestroyWindow(hwnd)
            return

        msg = W.MSG()
        mpc_hwnd = None
        visible = False
        last_rect = None
        last_probe = 0.0
        drawn_nonempty = False
        try:
            while not self._stop.is_set():
                if callable(self.is_alive) and not self.is_alive():
                    break
                while _user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, _PM_REMOVE):
                    _user32.TranslateMessage(ctypes.byref(msg))
                    _user32.DispatchMessageW(ctypes.byref(msg))

                now = time.monotonic()
                if not mpc_hwnd or not _user32.IsWindow(mpc_hwnd):
                    if now - last_probe >= 0.2:
                        last_probe = now
                        mpc_hwnd, rect = find_mpc_be_windows(self.pid)
                    else:
                        rect = None
                else:
                    rect = mpc_be_video_rect(mpc_hwnd)

                if not rect:
                    if visible:
                        _user32.ShowWindow(hwnd, _SW_HIDE)
                        visible = False
                    self._stop.wait(0.05)
                    continue

                self._rect = rect
                x, y, w, h = rect
                rect_changed = rect != last_rect
                if not visible or rect_changed or now - last_probe >= 0.15:
                    last_probe = now
                    self._sync_zorder(hwnd, mpc_hwnd, rect,
                                      rect_changed=rect_changed, force_show=not visible)
                    visible = True
                    last_rect = rect

                items = self.engine.frame(w, h)
                if items or drawn_nonempty:
                    canvas.render(hwnd, x, y, w, h, items, opacity=self.engine.opacity,
                                  emotes=self.emotes)
                    drawn_nonempty = bool(items)
                    interval = 1.0 / max(1, self.engine.fps)
                else:
                    interval = 0.05
                self._stop.wait(interval)
        finally:
            canvas.close()
            _user32.DestroyWindow(hwnd)


def use_win32_overlay(settings):
    """True when mpv platforms should use the unified NicoJK-style Win32 overlay."""
    if os.name != 'nt':
        return False
    return (settings or {}).get('comment_renderer', 'overlay') == 'overlay'


def mpv_overlay_settings(settings):
    """Map general app settings (720p size) to Win32CommentOverlay's 1080p settings."""
    s = settings or {}
    size_720 = int(s.get('size', 28) or 28)
    return {
        'kick_comment_mode': 'flow',
        'kick_comment_duration': 8.0,
        'kick_comment_lanes': 12,
        'kick_comment_font': s.get('font', 'Meiryo'),
        'kick_comment_size': max(12, min(120, round(size_720 * 1.5))),
        'kick_comment_opacity': 100,
        'kick_comment_outline': 3,
        'kick_comment_fps': int(s.get('fps', 120) or 120),
        'kick_comment_delay': 0.0,  # Niconico/TwitCasting already apply delay before delivery
    }
