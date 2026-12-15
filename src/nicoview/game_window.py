"""Niconico live games (Akashic) in a window of their own.

The official watch page is opened in a web view (pywebview: WebView2 on
Windows) that runs in a helper process, so its GUI loop never meets Tk's.
Injected CSS shows only the page's Akashic game layer, scaled to the
window; the official video is muted and paused (the game keeps running
without it, checked 2026-12-16), so the stream is not downloaded twice.

The app talks to the helper with one JSON object per line:
  app -> helper: open {url, title, topmost, storage, cookies}, topmost {on},
                 close
  helper -> app: ready, game {running}, login {logged_in}, error {text},
                 closed
The helper keeps its own persistent web profile in `storage`. On Windows
the app's Niconico login (user_session cookies only) is handed over in
`open` through the pipe and set with WebView2's CookieManager, so the user
does not log in twice; it is never logged or written anywhere else.
"""
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading

WATCH_URL = re.compile(r'https://live\.nicovideo\.jp/watch/(lv\d{1,12})')
LOGIN_URL = 'https://account.nicovideo.jp/login?site=niconico&next_url=/watch/{0}'
MAX_LINE = 64 * 1024
APP_TYPES = {'open', 'topmost', 'close'}
HELPER_TYPES = {'ready', 'game', 'login', 'error', 'closed'}
STATUS_SECONDS = 2.0
SESSION_COOKIES = {'user_session', 'user_session_secure'}
# Only WebView2 lets the helper set cookies before the page loads.
HANDOVER_COOKIES = os.name == 'nt'


def program_id(url):
    """lvNNN of a live watch URL, or ''."""
    match = WATCH_URL.match(str(url or '').strip())
    return match.group(1) if match else ''


def watch_url(lv):
    return f'https://live.nicovideo.jp/watch/{lv}'


def login_url(lv):
    return LOGIN_URL.format(lv)


def session_cookies(cookies):
    """Only the Niconico login cookies, reduced to what WebView2 needs."""
    result = []
    for cookie in cookies or []:
        if not isinstance(cookie, dict) or cookie.get('name') not in SESSION_COOKIES:
            continue
        value, domain = str(cookie.get('value') or ''), str(cookie.get('domain') or '')
        if not value or not domain.lstrip('.').endswith('nicovideo.jp') or len(value) > 4096:
            continue
        result.append({'name': cookie['name'], 'value': value, 'domain': domain, 'path': '/'})
    return result


def set_webview2_cookies(window, cookies):
    """Add cookies to the window's WebView2 profile (Windows only)."""
    from System import Action  # pythonnet, loaded by pywebview on Windows
    view = window.native.browser.webview

    def run():
        manager = view.CoreWebView2.CookieManager
        for cookie in cookies:
            item = manager.CreateCookie(cookie['name'], cookie['value'], cookie['domain'], cookie['path'])
            item.IsSecure = True
            item.IsHttpOnly = True
            manager.AddOrUpdateCookie(item)
    view.Invoke(Action(run))


def encode(message):
    return json.dumps(message, ensure_ascii=False, separators=(',', ':')) + '\n'


def decode(line, allowed):
    """A message dict of an allowed type, or None for anything else."""
    if not isinstance(line, str) or len(line) > MAX_LINE:
        return None
    try:
        message = json.loads(line)
    except ValueError:
        return None
    if not isinstance(message, dict) or message.get('type') not in allowed:
        return None
    return message


def supported():
    """'' when the game window can run here, else why it cannot."""
    if importlib.util.find_spec('webview') is None:
        return 'ゲーム画面の部品（pywebview）が入っていません。'
    if os.name == 'nt' and not webview2_installed():
        return 'Microsoft Edge WebView2 ランタイムが入っていません。'
    if sys.platform.startswith('linux') and importlib.util.find_spec('gi') is None:
        return 'ゲーム画面に必要な WebKitGTK（PyGObject）が入っていません。'
    return ''


def webview2_installed():
    try:
        import winreg
    except ImportError:
        return False
    key = r'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    for root, path in ((winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\\' + key),
                       (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\\' + key),
                       (winreg.HKEY_CURRENT_USER, r'Software\\' + key)):
        try:
            with winreg.OpenKey(root, path) as handle:
                version, _ = winreg.QueryValueEx(handle, 'pv')
                if version and version != '0.0.0.0':
                    return True
        except OSError:
            continue
    return False


# --- page script ---------------------------------------------------------

LAYER = '[class*="akashic-game-view-layer"]'
GAME_ORIGIN = 'https://resource.akashic.coe.nicovideo.jp/'

_ISOLATE = r"""
(() => {
  if (!/^https:\/\/live\.nicovideo\.jp\/watch\//.test(location.href)) return 'other';
  if (window.__nlvGame) return 'again';
  window.__nlvGame = true;
  const LAYER = '%(layer)s';
  const style = document.createElement('style');
  style.textContent = `
    html, body { overflow: hidden !important; background: %(background)s !important; }
    body * { visibility: hidden !important; }
    ${LAYER}, ${LAYER} * { visibility: visible !important; }
    ${LAYER} { position: fixed !important; left: 0 !important; top: 0 !important;
      width: 640px !important; height: 360px !important; z-index: 2147483646 !important;
      transform-origin: 0 0 !important; background: %(background)s !important; overflow: hidden !important;
      contain: paint !important; }
    #nlv-wait { position: fixed; inset: 0; display: flex; align-items: center; justify-content: center;
      color: #bbb; font: 16px sans-serif; visibility: visible !important; z-index: 2147483645; }
  `;
  document.head.appendChild(style);
  const wait = document.createElement('div');
  wait.id = 'nlv-wait';
  wait.textContent = %(waiting)s;
  document.body.appendChild(wait);
  const tick = () => {
    const layer = document.querySelector(LAYER);
    if (layer) {
      const k = Math.min(innerWidth / 640, innerHeight / 360);
      layer.style.setProperty('transform',
        `translate(${(innerWidth - 640 * k) / 2}px, ${(innerHeight - 360 * k) / 2}px) scale(${k})`, 'important');
    }
    // The game runs without the official video: keep it silent and paused
    // so the stream is not downloaded next to the player's own.
    document.querySelectorAll('video').forEach(v => { v.muted = true; if (!v.paused) v.pause(); });
    wait.style.display = (%(overlay)s || window.__nlvRunning()) ? 'none' : 'flex';
  };
  // The game frame is briefly replaced between rounds: only a frame
  // missing for 5 seconds in a row counts as the game having stopped.
  let lastSeen = 0;
  window.__nlvRunning = () => {
    const layer = document.querySelector(LAYER);
    if (layer && [...layer.querySelectorAll('iframe')].some(f => (f.src || '').startsWith('%(origin)s')))
      lastSeen = Date.now();
    return lastSeen > 0 && Date.now() - lastSeen < 5000;
  };
  tick();
  setInterval(tick, 1000);
  addEventListener('resize', tick);
  return 'isolated';
})()
"""


def isolate_js(overlay=False):
    """Page script showing only the game layer.

    overlay: no waiting text, for the window that lies over the player's
    video (hidden while no game runs)."""
    return _ISOLATE % {'layer': LAYER, 'origin': GAME_ORIGIN,
                       'background': '#000',
                       'overlay': 'true' if overlay else 'false',
                       'waiting': json.dumps('ゲームは始まっていません。始まるとここに表示されます。',
                                             ensure_ascii=False)}


ISOLATE_JS = isolate_js(False)

STATUS_JS = r"""
(() => {
  let loggedIn = null;
  try {
    const props = JSON.parse(document.getElementById('embedded-data').getAttribute('data-props'));
    loggedIn = !!(props.user && props.user.isLoggedIn);
  } catch (e) {}
  return JSON.stringify({watch: /^https:\/\/live\.nicovideo\.jp\/watch\//.test(location.href),
                         running: !!(window.__nlvRunning && window.__nlvRunning()), loggedIn});
})()
"""


# --- overlay on the player's video (Windows) --------------------------------

class VideoFollower:
    """Keeps one window over the client area of another process's main
    window: owned by it (so it stays just above it and minimizes with
    it) and moved with it.

    While `visible()` is false the window gets an empty region instead of
    being hidden: it draws nothing and clicks fall through to the player,
    but WebView2 still counts it as visible. (A hidden WebView2 never
    builds the game; checked 2026-12-16.)"""

    INTERVAL = 0.1

    def __init__(self, pid, own_title, visible, on_gone, user32=None):
        import ctypes
        from ctypes import wintypes as W
        self.ctypes, self.W = ctypes, W
        self.user32 = user32 or ctypes.WinDLL('user32', use_last_error=True)
        self.kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        self.pid, self.own_title, self.visible, self.on_gone = int(pid), own_title, visible, on_gone
        self.target = None
        self.own = None
        self.placed = None
        u = self.user32
        u.FindWindowW.argtypes = [W.LPCWSTR, W.LPCWSTR]
        u.FindWindowW.restype = W.HWND
        u.GetWindowThreadProcessId.argtypes = [W.HWND, ctypes.POINTER(W.DWORD)]
        u.IsWindow.argtypes = [W.HWND]
        u.IsWindowVisible.argtypes = [W.HWND]
        u.IsIconic.argtypes = [W.HWND]
        u.GetWindowRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
        u.GetClientRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
        u.ClientToScreen.argtypes = [W.HWND, ctypes.POINTER(W.POINT)]
        u.SetWindowPos.argtypes = [W.HWND, W.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.UINT]
        u.ShowWindow.argtypes = [W.HWND, ctypes.c_int]
        u.SetWindowRgn.argtypes = [W.HWND, W.HRGN, W.BOOL]
        gdi = ctypes.WinDLL('gdi32')
        gdi.CreateRectRgn.argtypes = [ctypes.c_int] * 4
        gdi.CreateRectRgn.restype = W.HRGN
        self.empty_region = lambda: gdi.CreateRectRgn(0, 0, 0, 0)
        self.clipped = None
        u.SetWindowLongPtrW.argtypes = [W.HWND, ctypes.c_int, ctypes.c_ssize_t]
        u.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        u.GetWindowLongPtrW.argtypes = [W.HWND, ctypes.c_int]
        u.GetWindowLongPtrW.restype = ctypes.c_ssize_t

        self.enum_proc = ctypes.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
        u.EnumWindows.argtypes = [self.enum_proc, W.LPARAM]
        self.kernel32.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        self.kernel32.OpenProcess.restype = W.HANDLE
        self.kernel32.GetExitCodeProcess.argtypes = [W.HANDLE, ctypes.POINTER(W.DWORD)]
        self.kernel32.CloseHandle.argtypes = [W.HANDLE]

    def alive(self):
        handle = self.kernel32.OpenProcess(0x1000, False, self.pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = self.W.DWORD()
            return bool(self.kernel32.GetExitCodeProcess(handle, self.ctypes.byref(code))) and code.value == 259
        finally:
            self.kernel32.CloseHandle(handle)

    def find_target(self):
        """The largest visible top-level window of the process."""
        found = []
        W, ctypes, u = self.W, self.ctypes, self.user32

        def each(hwnd, _):
            pid = W.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == self.pid and u.IsWindowVisible(hwnd):
                r = W.RECT()
                u.GetWindowRect(hwnd, ctypes.byref(r))
                found.append(((r.right - r.left) * (r.bottom - r.top), hwnd))
            return True
        u.EnumWindows(self.enum_proc(each), 0)
        return max(found)[1] if found else None

    def client_rect(self):
        """(x, y, w, h) of the target's client area on screen, or None
        while it is hidden or minimized."""
        u, W, ctypes = self.user32, self.W, self.ctypes
        if not self.target or not u.IsWindowVisible(self.target) or u.IsIconic(self.target):
            return None
        r = W.RECT()
        if not u.GetClientRect(self.target, ctypes.byref(r)) or r.right < 64 or r.bottom < 64:
            return None
        origin = W.POINT(0, 0)
        u.ClientToScreen(self.target, ctypes.byref(origin))
        return (origin.x, origin.y, r.right, r.bottom)

    def step(self):
        """One tracking pass; False once the player is gone."""
        u = self.user32
        if not self.alive():
            return False
        if not self.own:
            self.own = u.FindWindowW(None, self.own_title)
            if not self.own:
                return True
            # WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW: no focus theft, no taskbar
            # button. (Not see-through: WebView2 draws with DirectComposition,
            # which ignores layered-window colour keys; checked 2026-12-16.)
            style = u.GetWindowLongPtrW(self.own, -20)
            u.SetWindowLongPtrW(self.own, -20, style | 0x8000000 | 0x80)
        if not self.target or not u.IsWindow(self.target):
            self.target = self.find_target()
            if not self.target:
                return True
            u.SetWindowLongPtrW(self.own, -8, self.target)  # GWLP_HWNDPARENT: owner
            self.placed = None
        rect = self.client_rect()
        if not rect:
            # The player is minimized or hidden: so is the game.
            if u.IsWindowVisible(self.own):
                u.ShowWindow(self.own, 0)  # SW_HIDE
            self.placed = None
            return True
        if rect != self.placed or not u.IsWindowVisible(self.own):
            # SWP_NOACTIVATE | SWP_NOOWNERZORDER | SWP_SHOWWINDOW
            u.SetWindowPos(self.own, None, rect[0], rect[1], rect[2], rect[3], 0x0010 | 0x0200 | 0x0040)
            self.placed = rect
        clip = not self.visible()
        if clip != self.clipped:
            # The system owns a region once set; None restores the whole window.
            u.SetWindowRgn(self.own, self.empty_region() if clip else None, True)
            self.clipped = clip
        return True

    def run(self, stop):
        while not stop.wait(self.INTERVAL):
            try:
                if not self.step():
                    self.on_gone()
                    return
            except Exception:
                continue


# --- helper process --------------------------------------------------------

class _Out:
    def __init__(self, stream):
        self.stream = stream
        self.lock = threading.Lock()

    def __call__(self, kind, **data):
        with self.lock:
            try:
                self.stream.write(encode(dict(data, type=kind)))
                self.stream.flush()
            except (OSError, ValueError):
                pass


def helper_main(stdin=None, stdout=None):
    """Entry of the helper process (`--game-window`)."""
    stdin = stdin or sys.stdin
    out = _Out(stdout or sys.stdout)
    first = decode(stdin.readline(), {'open'})
    url = str((first or {}).get('url') or '')
    if not first or not (program_id(url) or url.startswith('https://account.nicovideo.jp/login?')):
        out('error', text='ゲーム画面を開けませんでした。')
        return 2
    try:
        import webview
    except ImportError:
        out('error', text='ゲーム画面の部品（pywebview）が入っていません。')
        return 2
    storage = str(first.get('storage') or '')
    cookies = session_cookies(first.get('cookies')) if HANDOVER_COOKIES else []
    follow_pid = first.get('follow_pid')
    overlay = (os.name == 'nt' and bool(first.get('overlay')) and isinstance(follow_pid, int)
               and follow_pid > 0)
    title = str(first.get('title') or 'ニコ生ゲーム')[:200]
    running_flag = [False]
    if overlay:
        # Found again by title to place it over the player: make it unique.
        import uuid
        title += ' ' + uuid.uuid4().hex[:8]
        # Created shown, right over the video: WebView2 keeps a window
        # created hidden (and shown later with Win32) suspended.
        follower = VideoFollower(follow_pid, title, lambda: running_flag[0], lambda: player_gone())
        follower.target = follower.find_target()
        place = follower.client_rect() or (0, 0, 960, 540)
        options = dict(frameless=True, focus=False, easy_drag=False, on_top=False,
                       background_color='#000000', x=place[0], y=place[1])
        size = place[2:]
    else:
        options = dict(on_top=bool(first.get('topmost', True)), background_color='#000000')
        size = (960, 560)
    # With cookies to hand over, start on a blank page: WebView2 must be
    # ready before they can be set, and the watch page must load after.
    window = webview.create_window(title, None if cookies else url,
                                   html='<body style="background:#000"></body>' if cookies else None,
                                   width=size[0], height=size[1], min_size=(320, 200), **options)
    closing = threading.Event()
    primed = [not cookies]
    page_script = isolate_js(overlay)

    def on_loaded():
        if not primed[0]:
            primed[0] = True
            try:
                set_webview2_cookies(window, cookies)
            except Exception:
                pass  # fall back to the profile's own login
            cookies.clear()
            window.load_url(url)
            return
        try:
            window.evaluate_js(page_script)
        except Exception:
            pass

    def on_closed():
        closing.set()
        out('closed')

    window.events.loaded += on_loaded
    window.events.closed += on_closed

    def read_commands():
        for line in stdin:
            message = decode(line, APP_TYPES)
            if not message:
                continue
            if message['type'] == 'close':
                break
            if message['type'] == 'topmost' and not overlay:  # the overlay rides on the player
                try:
                    window.on_top = bool(message.get('on'))
                except Exception:
                    pass
        # The app closed the pipe or asked to close.
        if not closing.is_set():
            closing.set()
            try:
                window.destroy()
            except Exception:
                pass

    def watch_status():
        last = {}
        while not closing.wait(1.0 if overlay else STATUS_SECONDS):
            try:
                status = json.loads(window.evaluate_js(STATUS_JS) or '{}')
            except Exception:
                continue
            if not status.get('watch'):
                continue
            running = bool(status.get('running'))
            running_flag[0] = running
            if last.get('running') != running:
                out('game', running=running)
            logged_in = status.get('loggedIn')
            if isinstance(logged_in, bool) and last.get('logged_in') != logged_in:
                out('login', logged_in=logged_in)
            last = {'running': running, 'logged_in': logged_in}

    def player_gone():
        if not closing.is_set():
            closing.set()
            try:
                window.destroy()
            except Exception:
                pass

    def started():
        out('ready')
        threading.Thread(target=read_commands, daemon=True, name='game-commands').start()
        if overlay:
            threading.Thread(target=follower.run, args=(closing,), daemon=True, name='game-follow').start()
        watch_status()

    kwargs = {'private_mode': False}
    if storage:
        Path(storage).mkdir(parents=True, exist_ok=True)
        kwargs['storage_path'] = storage
    if os.name == 'nt':
        kwargs['gui'] = 'edgechromium'
    try:
        webview.start(started, **kwargs)
    except Exception:
        out('error', text='ゲーム画面を表示できませんでした。')
        return 1
    return 0


# --- app side --------------------------------------------------------------

class GameWindowHost:
    """One helper process showing one program's game.

    on_event(message) is called from a reader thread for every helper
    message; after the helper exits a final {'type': 'closed'} is sent."""

    def __init__(self, on_event, popen=subprocess.Popen):
        self.on_event = on_event
        self.popen = popen
        self.proc = None
        self.job = None
        self._lock = threading.Lock()
        self._closed_sent = False

    @staticmethod
    def command():
        if getattr(sys, 'frozen', False):
            return [sys.executable, '--game-window']
        return [sys.executable, '-m', 'nicoview', '--game-window']

    @property
    def running(self):
        return bool(self.proc and self.proc.poll() is None)

    def open(self, url, title, storage, topmost=True, cookies=None, follow_pid=0):
        if not (program_id(url) or str(url).startswith('https://account.nicovideo.jp/login?')):
            raise ValueError('Invalid game page')
        env = os.environ.copy()
        env['PYTHONPATH'] = str(Path(__file__).resolve().parents[1])
        self.proc = self.popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, encoding='utf-8', bufsize=1, env=env,
                               creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if os.name == 'nt':
            try:
                from .windows_job import Job
                self.job = Job(self.proc)  # the helper ends with the app
            except Exception:
                self.job = None
        threading.Thread(target=self._read, args=(self.proc,), daemon=True, name='game-window').start()
        overlay = os.name == 'nt' and isinstance(follow_pid, int) and follow_pid > 0
        self.send('open', url=url, title=title, topmost=bool(topmost), storage=str(storage),
                  cookies=session_cookies(cookies) if HANDOVER_COOKIES else [],
                  overlay=overlay, follow_pid=follow_pid if overlay else 0)
        return self

    def _read(self, proc):
        try:
            for line in proc.stdout:
                message = decode(line, HELPER_TYPES)
                if message:
                    if message['type'] == 'closed':
                        self._closed()
                    else:
                        self.on_event(message)
        except (OSError, ValueError):
            pass
        self._closed()

    def _closed(self):
        with self._lock:
            if self._closed_sent:
                return
            self._closed_sent = True
        self.on_event({'type': 'closed'})

    def send(self, kind, **data):
        if not self.proc or not self.proc.stdin:
            return False
        with self._lock:
            try:
                self.proc.stdin.write(encode(dict(data, type=kind)))
                self.proc.stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def set_topmost(self, on):
        return self.send('topmost', on=bool(on))

    def close(self):
        proc = self.proc
        if not proc:
            return
        self.send('close')
        try:
            proc.stdin.close()
        except (OSError, ValueError, AttributeError):
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        except Exception:
            pass
        if self.job:
            try:
                self.job.close()
            except Exception:
                pass
            self.job = None
