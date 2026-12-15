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

ISOLATE_JS = r"""
(() => {
  if (!/^https:\/\/live\.nicovideo\.jp\/watch\//.test(location.href)) return 'other';
  if (window.__nlvGame) return 'again';
  window.__nlvGame = true;
  const LAYER = '%(layer)s';
  const style = document.createElement('style');
  style.textContent = `
    html, body { overflow: hidden !important; background: #000 !important; }
    body * { visibility: hidden !important; }
    ${LAYER}, ${LAYER} * { visibility: visible !important; }
    ${LAYER} { position: fixed !important; left: 0 !important; top: 0 !important;
      width: 640px !important; height: 360px !important; z-index: 2147483646 !important;
      transform-origin: 0 0 !important; background: #000 !important; overflow: hidden !important;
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
    wait.style.display = window.__nlvRunning() ? 'none' : 'flex';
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
""" % {'layer': LAYER, 'origin': GAME_ORIGIN,
       'waiting': json.dumps('ゲームは始まっていません。始まるとここに表示されます。', ensure_ascii=False)}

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
    # With cookies to hand over, start on a blank page: WebView2 must be
    # ready before they can be set, and the watch page must load after.
    window = webview.create_window(str(first.get('title') or 'ニコ生ゲーム')[:200],
                                   None if cookies else url,
                                   html='<body style="background:#000"></body>' if cookies else None,
                                   width=960, height=560, min_size=(320, 200),
                                   on_top=bool(first.get('topmost', True)), background_color='#000000')
    closing = threading.Event()
    primed = [not cookies]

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
            window.evaluate_js(ISOLATE_JS)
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
            if message['type'] == 'topmost':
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
        while not closing.wait(STATUS_SECONDS):
            try:
                status = json.loads(window.evaluate_js(STATUS_JS) or '{}')
            except Exception:
                continue
            if not status.get('watch'):
                continue
            running = bool(status.get('running'))
            if last.get('running') != running:
                out('game', running=running)
            logged_in = status.get('loggedIn')
            if isinstance(logged_in, bool) and last.get('logged_in') != logged_in:
                out('login', logged_in=logged_in)
            last = {'running': running, 'logged_in': logged_in}

    def started():
        out('ready')
        threading.Thread(target=read_commands, daemon=True, name='game-commands').start()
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

    def open(self, url, title, storage, topmost=True, cookies=None):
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
        self.send('open', url=url, title=title, topmost=bool(topmost), storage=str(storage),
                  cookies=session_cookies(cookies) if HANDOVER_COOKIES else [])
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
