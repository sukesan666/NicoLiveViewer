"""Interactive login in a new, app-owned Chromium-browser profile (Edge, Chrome,
Chromium or Brave). No personal profiles read."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
import requests
import websocket
from .auth import Cancelled
from .sessions import clean_cookies
from .kick import clean_kick_cookies, has_kick_session
from .windows_job import Job

LOGIN_URL='https://account.nicovideo.jp/login'

class BrowserLoginError(ValueError):
    """Safe, user-facing messages only; never include browser data."""

BROWSERS=('edge','chrome','chromium','brave')
BROWSER_NAMES={'edge':'Microsoft Edge','chrome':'Google Chrome','chromium':'Chromium','brave':'Brave'}

def _windows_candidates(kind):
    env=os.environ
    program=[env.get('ProgramFiles','C:/Program Files'),env.get('ProgramFiles(x86)','C:/Program Files (x86)')]
    local=[env.get('LOCALAPPDATA','')]
    relative={'edge':('Microsoft/Edge/Application/msedge.exe',program),
              'chrome':('Google/Chrome/Application/chrome.exe',program+local),
              'chromium':('Chromium/Application/chrome.exe',local+program),
              'brave':('BraveSoftware/Brave-Browser/Application/brave.exe',program+local)}[kind]
    for root in relative[1]:
        if root:yield Path(root)/relative[0]
    # Per-machine or per-user installs in non-default folders register App Paths.
    exe={'edge':'msedge.exe','chrome':'chrome.exe','brave':'brave.exe'}.get(kind)
    if exe:
        try:
            import winreg
            for hive in (winreg.HKEY_CURRENT_USER,winreg.HKEY_LOCAL_MACHINE):
                try:
                    with winreg.OpenKey(hive,'SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\'+exe) as key:
                        value=winreg.QueryValue(key,None)
                    if value:yield Path(value.strip('"'))
                except OSError:pass
        except ImportError:pass

def _mac_candidates(kind):
    app={'edge':('Microsoft Edge.app','Microsoft Edge'),'chrome':('Google Chrome.app','Google Chrome'),
         'chromium':('Chromium.app','Chromium'),'brave':('Brave Browser.app','Brave Browser')}[kind]
    for base in (Path('/Applications'),Path.home()/'Applications'):
        yield base/app[0]/'Contents'/'MacOS'/app[1]

_POSIX_NAMES={'edge':('microsoft-edge','microsoft-edge-stable'),
              'chrome':('google-chrome','google-chrome-stable'),
              'chromium':('chromium','chromium-browser'),
              'brave':('brave-browser','brave')}

def _find_kind(kind):
    if os.name=='nt':candidates=_windows_candidates(kind)
    elif sys.platform=='darwin':candidates=_mac_candidates(kind)
    else:candidates=()
    for path in candidates:
        if path.is_file():return str(path)
    if os.name!='nt':
        for name in _POSIX_NAMES[kind]:
            found=shutil.which(name)
            if found:return found
    return None

def find_browser(preference='auto',custom_path=''):
    """Chromium-based browser for the app-owned login profile.

    An explicit path wins; a named browser must exist; 'auto' prefers Edge,
    then Chrome, Chromium and Brave. All speak the same DevTools protocol."""
    if isinstance(custom_path,str) and custom_path.strip():
        path=Path(custom_path.strip().strip('"'))
        if path.is_file():return str(path)
        raise BrowserLoginError('設定したログイン用ブラウザが見つかりません。設定の場所を確認してください。')
    if preference in BROWSERS:
        found=_find_kind(preference)
        if found:return found
        raise BrowserLoginError('{0}が見つかりません。インストールするか、設定でログイン用ブラウザを変更してください。'
                                .format(BROWSER_NAMES[preference]))
    for kind in BROWSERS:
        found=_find_kind(kind)
        if found:return found
    raise BrowserLoginError('ログイン用ブラウザが見つかりません。Microsoft EdgeまたはGoogle Chromeをインストールしてください。')

def find_edge():
    """Backward-compatible name: any supported browser, Edge first."""
    return find_browser()

class BrowserLogin:
    def __init__(self,stop,login_url=LOGIN_URL,cookie_urls=None,
                 cookie_cleaner=None,session_check=None,browser='auto',browser_path=''):
        self.stop=stop;self.browser=browser;self.browser_path=browser_path;self.proc=None;self.job=None;self.profile=None;self.http=None
        self.login_url=login_url
        self.cookie_urls=cookie_urls or ['https://live.nicovideo.jp/','https://www.nicovideo.jp/']
        self.cookie_cleaner=cookie_cleaner or clean_cookies
        self.session_check=session_check or (
            lambda cookies:any(c['name']=='user_session' for c in cookies))

    @classmethod
    def kick(cls,stop,**options):
        return cls(stop,login_url='https://kick.com/login',
                   cookie_urls=['https://kick.com/'],
                   cookie_cleaner=clean_kick_cookies,
                   session_check=has_kick_session,**options)

    def prepare_profile(self):
        if self.profile is not None:return
        self.profile=Path(tempfile.mkdtemp(prefix='nicoview-login-')).resolve()
        default=self.profile/'Default';default.mkdir()
        (default/'Preferences').write_text(json.dumps({'credentials_enable_service':False,
                         'session':{'restore_on_startup':1},
                         'profile':{'password_manager_enabled':False}}),encoding='utf-8')

    def is_running(self):
        # The browser can replace its launcher and exit with code 0 before the actual
        # browser is ready. Only our job's descendants count, never the user's own browser windows.
        if self.proc and self.proc.poll() is None:return True
        return bool(self.job and self.job.active_process_count > 0)

    def open(self,url=None,headless=False,debugging=True):
        url=url or self.login_url
        if self.stop.is_set():raise Cancelled()
        self.prepare_profile()
        args=[find_browser(self.browser,self.browser_path),'--user-data-dir='+str(self.profile),
              '--no-first-run','--no-default-browser-check',
              '--disable-sync','--disable-background-mode','--new-window',url]
        if debugging:
            # No debugging connection is available during interactive authentication.
            (self.profile/'DevToolsActivePort').unlink(missing_ok=True)
            args[1:1]=['--remote-debugging-port=0','--remote-debugging-address=127.0.0.1']
        if headless:args.insert(1,'--headless=new')
        try:
            self.proc=subprocess.Popen(args,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            self.job=Job(self.proc)
        except OSError:
            raise BrowserLoginError('ログイン用ブラウザを起動・管理できませんでした。ブラウザを更新して再試行してください。') from None
        if not debugging:return
        self.http=requests.Session();self.http.trust_env=False
        deadline=time.monotonic()+25
        while time.monotonic()<deadline and not self.stop.is_set():
            if not self.is_running():
                raise BrowserLoginError('ブラウザが終了したためログイン状態を引き継げませんでした。')
            try:
                lines=(self.profile/'DevToolsActivePort').read_text().splitlines()
                port=int(lines[0])
                if 0<port<65536:
                    self.base=f'http://127.0.0.1:{port}'
                    return
            except (OSError,ValueError,IndexError):pass
            self.stop.wait(.1)
        if self.stop.is_set():raise Cancelled()
        raise BrowserLoginError('ログイン状態の引き継ぎ用ブラウザに接続できませんでした。')

    def cookies(self):
        response=self.http.get(self.base+'/json/list',timeout=2);response.raise_for_status()
        tabs=response.json()
        if not isinstance(tabs,list):raise ValueError('Unexpected DevTools response')
        for tab in tabs:
            if not isinstance(tab,dict) or tab.get('type')!='page':continue
            address=tab.get('webSocketDebuggerUrl','')
            if not isinstance(address,str):continue
            try:
                parsed=urlsplit(address)
                if parsed.scheme!='ws' or parsed.hostname not in ('127.0.0.1','localhost') or parsed.port!=urlsplit(self.base).port:continue
                ws=websocket.create_connection(address,timeout=2,suppress_origin=True,http_no_proxy=['127.0.0.1','localhost'])
                try:
                    ws.send(json.dumps({'id':1,'method':'Network.getCookies','params':{
                        'urls':self.cookie_urls}}))
                    for _ in range(32):
                        packet=json.loads(ws.recv())
                        if isinstance(packet,dict) and packet.get('id')==1:return self.cookie_cleaner(packet.get('result',{}).get('cookies',[]))
                finally:ws.close()
            except (websocket.WebSocketException,OSError,ValueError,AttributeError,TypeError):
                # One bad tab (or a transient DevTools hiccup) must not abort
                # the harvest; run() keeps retrying within its window anyway.
                continue
        return []

    def run(self):
        try:
            if self.stop.is_set():raise Cancelled()
            self.open(debugging=False)
            deadline=time.monotonic()+600
            while self.is_running():
                if self.stop.wait(.2):raise Cancelled()
                if time.monotonic()>=deadline:
                    raise BrowserLoginError('ログイン待ちが10分を超えました。もう一度ログインしてください。')
            if self.stop.is_set():raise Cancelled()
            if self.proc.returncode!=0:
                raise BrowserLoginError('ログイン用ブラウザが正常に終了しませんでした。もう一度お試しください。')
            # Normal exit flushes the app-owned encrypted cookie store before restart.
            if self.job:self.job.close();self.job=None
            self.proc=None
            self.open('about:blank',headless=True)
            deadline=time.monotonic()+15
            while not self.stop.is_set() and time.monotonic()<deadline:
                if not self.is_running():
                    raise BrowserLoginError('ログイン状態の読み取り中にブラウザが終了しました。')
                try:
                    cookies=self.cookies()
                    if self.session_check(cookies):return cookies
                except (requests.RequestException,websocket.WebSocketException,OSError,ValueError):pass
                self.stop.wait(.5)
            if self.stop.is_set():raise Cancelled()
            raise BrowserLoginError('ログイン状態を取得できませんでした。専用ブラウザでログイン完了後、ログアウトせずにウィンドウを閉じてください。')
        finally:self.close()

    def close(self):
        if self.job:self.job.close();self.job=None
        if self.proc:
            if self.proc.poll() is None:self.proc.terminate()
            try:self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:self.proc.kill();self.proc.wait(timeout=3)
        if self.http:self.http.close()
        # Only the exact fresh directory allocated above is eligible for cleanup.
        if self.profile and self.profile.parent==Path(tempfile.gettempdir()).resolve() and self.profile.name.startswith('nicoview-login-'):
            for _ in range(5):
                try:shutil.rmtree(self.profile);break
                except FileNotFoundError:break
                except OSError:time.sleep(.2)
