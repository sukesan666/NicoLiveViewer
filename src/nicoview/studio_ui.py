"""Desktop shell: one isolated controller for each playback or recording."""
from .i18n import get_language, set_language, tr
import copy
from datetime import datetime
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, simpledialog, font as tkfont
import uuid
import webbrowser

from .controller import Controller
from .desktop import SleepInhibitor, TrayIcon, NotificationSound, WindowsNotification, set_startup
from .post_window import PostWindow
from .game_window import GameWindowHost, login_url, program_id, supported as game_supported, watch_url
from .preferences import PreferenceStore
from .scheduler import ANIME_TAG, Scheduler, reservation_key, next_official_search, JST
from .timeshift import TimeshiftPlan
from .settings import clean_settings
from .settings_ui import SettingsDialog, KickSettingsDialog, TwitCastingSettingsDialog, FirstRunGuide
from .ui import App as LoginApp, app_dir, find_player
from .url import normalize_url, web_url_for_item
from . import svp
from .layout import enable_tree_sorting, fit_window, initialize_zoom, reapply_tree_sort, zoom_container, zoom_factor, WindowMemory, AutoScrollbar, ScrollableTree
from .theme_ui import MenuBar, theme_widgets

from .webpush import WebPushClient
from .push_notifications import parse_notification
from .live_watch import CATEGORY_SETTINGS, LiveStartTracker, category_for_program
from .push_registration import FollowSubscriptions, session_fingerprint
from .kick import (KickClient, KickError, KickLiveWatcher, KickLoginRequired, KickPlayer, best_variant_url,
                   KickSessionStore, configure_mpc_be, find_mpc_be, is_mpc_be_running, kick_live_actions,
                   kick_watch_targets, parse_slug, start_svp_manager)
from .kick_ui import (KickDiscoveryWindow, KickPanel, KickRewardsWindow, kick_state_label,
                      kick_stream_title, render_followed, show_followed_error)
from .twitcasting import (TwitCastingApiClient, TwitCastingClient, TwitCastingError,
                          TwitCastingLiveWatcher, TwitCastingPlayer,
                          TwitCastingTokenStore, catchup_rows,
                          parse_user as parse_twitcasting_user)
from .twitcasting_ui import TwitCastingPanel, twitcasting_state_label

MODE={'play':'再生','record':'録画','both':'再生＋録画'}

def mode_label(mode,record_scope='full'):
    """Display name of a job/reservation mode; comments-only saving is a record scope."""
    if mode=='record' and record_scope=='comments':return 'コメント保存'
    return MODE.get(mode,MODE['play'])
STATE={'waiting':'待機','queued':'起動待ち','started':'実行済み','ended':'終了','disabled':'無効'}

def protocol_command(frozen,executable,base_dir):
    """Command line registered for nicoview:// links ('' when it cannot be built)."""
    if frozen:return f'"{executable}" "%1"'
    launcher=Path(base_dir)/'launch.py'
    if not launcher.is_file():return ''
    pythonw=Path(executable).with_name('pythonw.exe')
    runner=str(pythonw if pythonw.is_file() else Path(executable))
    return subprocess.list2cmdline([runner,str(launcher)])+' "%1"'

_FONT_FAMILY=None
def ui_font_family(root):
    """UI font: prefer Noto Sans JP when installed, else Yu Gothic UI."""
    global _FONT_FAMILY
    if _FONT_FAMILY is None:
        try:_FONT_FAMILY='Noto Sans JP' if 'Noto Sans JP' in tkfont.families(root) else 'Yu Gothic UI'
        except Exception:_FONT_FAMILY='Yu Gothic UI'
    return _FONT_FAMILY

def clock_text(seconds):
    seconds=max(0,int(seconds or 0));h,rem=divmod(seconds,3600);m,s=divmod(rem,60)
    return f'{h}:{m:02}:{s:02}' if h else f'{m:02}:{s:02}'

def object_rows(value,limit):
    return [dict(item) for item in value[:limit] if isinstance(item,dict)] if isinstance(value,list) else []

def check_resources(settings,mode,active_count=0,player_count=0,local_path='',record_scope='full'):
    if active_count>=settings['max_jobs']:return False,tr('同時処理数の上限です。空きができるまで待機します。')
    if mode!='record':
        player=settings['player_path']
        if not player_count and settings['svp_enabled']:player=settings['svp_player_path'] or player
        if not Path(player).is_file():return False,tr('設定から mpv の場所を指定してください。')
    if local_path and not Path(local_path).is_file():return False,tr('録画ファイルが見つかりません。')
    if mode in ('record','both'):
        directory=Path(settings['recording_dir'] or Path.home()/'Videos'/'NicoLive Studio')
        try:
            directory.mkdir(parents=True,exist_ok=True)
            if record_scope=='comments':
                # Comments only: no video, so a small reserve is enough.
                if shutil.disk_usage(directory).free<16*1024*1024:return False,tr('保存先の空き容量が16MB未満です。')
            elif shutil.disk_usage(directory).free<512*1024*1024:return False,tr('録画先の空き容量が512MB未満です。')
            if not os.access(directory,os.W_OK):return False,tr('録画先に書き込めません。')
        except OSError:return False,tr('録画先を確認してください。')
    return True,''

class StudioApp:
    KICK_GAMIFICATION_SECONDS=3600
    KICK_CATCHUP_SECONDS=300  # at most one followed re-read per 5 minutes after reconnects
    NICO_FOLLOWED_LIVE_SECONDS=120  # followed Niconico users on air: re-read interval
    TWITCASTING_CATCHUP_SECONDS=300  # same cap for the Realtime catch-up read
    def __init__(self,root,store=None,controller_factory=Controller,background=True):
        self.root=root;self.store=store or PreferenceStore();self.controller_factory=controller_factory
        self.closed=False;self.closing=False;self.jobs={};self.events=queue.Queue();self.stop_event=threading.Event()
        self.background=background;self.tray=None;self.account=None;self.account_window=None
        self.sleep=SleepInhibitor();self.sound=NotificationSound();self.windows_notification=WindowsNotification();self.reservation_window=None
        self.page_host=None;self.page_body=None;self.page_name=None;self.body_content=None;self.platform_stage=None;self._platform_pages=[];self._active_platform_page=None
        self.page_back_stack=[];self.page_forward_stack=[];self._page_navigating=False
        self.reservation_sort=(None,False);self.execution_sort=(None,False);self._hidden_toplevels=[]
        self.webpush=None
        self.push_generation='';self.push_ready=False;self.last_push_check=0
        self.push_attempted=set();self.push_setup_thread=None
        self.push_follow_results={}
        self.push_reset_requested=False;self.force_push_registration=False;self.push_follow_cancel=threading.Event()
        self.follow_subscriptions=FollowSubscriptions(self.store.directory/'push-follows.json')
        self.live_start_tracker=LiveStartTracker()
        self.kick_panel=None;self.kick_players={};self.game_windows={};self.kick_watcher=None;self.kick_discovery=None
        self.twitcasting_panel=None;self.twitcasting_players={};self._twitcasting_connecting=set()
        self.twitcasting_watcher=None;self.twitcasting_supporting=[];self.twitcasting_tracker=LiveStartTracker()
        self._twitcasting_notify_generation=0;self._twitcasting_catchup_busy=False;self._twitcasting_last_catchup_at=0.0
        self._twitcasting_catchup_pending=None;self._twitcasting_catchup_job=None
        self.kick_followed=[];self.kick_tracker=LiveStartTracker();self._kick_connecting=set()
        self.kick_gamification=None;self.kick_rewards_window=None;self._kick_known_level=0
        self._kick_claiming_ids=set();self._kick_auto_claim_tried=set();self._kick_notified_claimable=set()
        self._kick_catchup_due=0.0;self._kick_last_catchup_at=0.0;self._kick_catchup_busy=False
        self._kick_pushed_live={}  # slug -> time a push showed it live (newer than a list read)
        self.nico_followed_live=[];self._nico_followed_live_busy=False;self._nico_followed_live_last=0.0
        self._kick_last_gamification_at=0.0;self._kick_gamification_busy=False;self._kick_gamification_again=False
        self.settings_dialog=None;self.kick_settings_dialog=None;self.twitcasting_settings_dialog=None
        self.kick_session_store=None  # set after store is known below
        if background:self.store.migrate(app_dir())
        self.settings=self.store.load_settings();initialize_zoom(root,self.settings['ui_scale']);self.state=self.store.load_state()
        set_language(self.settings['language'])
        self.kick_session_store=KickSessionStore(self.store.directory/'kick-session.dat')
        self.scheduler=Scheduler(self.state.get('reservations',[]))
        self.timeshift_plan=TimeshiftPlan(self.state.get('timeshift_plan',[]))
        self.timeshift_busy=False;self.timeshift_last_run=0;self.timeshift_status=''
        self.nightly_busy=False;self.nightly_retry_at=0
        self.history=object_rows(self.state.get('history'),200)
        self.executions=object_rows(self.state.get('executions'),500)
        self.last_saved=time.monotonic()
        if not Path(self.settings['player_path']).is_file():self.settings['player_path']=find_player()
        if not Path(self.settings['ffmpeg_path']).is_file():
            exe='ffmpeg.exe' if os.name=='nt' else 'ffmpeg'
            candidates=[app_dir()/'player'/exe,app_dir().parent/'ffmpeg'/exe]
            if sys.platform=='darwin':
                candidates+=[Path('/opt/homebrew/bin/ffmpeg'),Path('/usr/local/bin/ffmpeg')]
            self.settings['ffmpeg_path']=next((str(p) for p in candidates if p.is_file()),shutil.which('ffmpeg') or '')
        if not self.settings['svp_player_path']:self.settings['svp_player_path']=svp.find_player()
        root._window_memory=WindowMemory(root,self.store.directory/'window-layout.json')
        root.title('NicoLive Studio')
        self.url=tk.StringVar(root);self.status=tk.StringVar(root,value=tr('番組URLを入力するか、番組を探して再生できます。'))
        self.detail=tk.StringVar(root,value=tr('再生・録画する番組がここに並びます。'))
        self.push_status=tk.StringVar(root,value=tr('プッシュ通知: ログインが必要です。'))
        self.push_follow_status=tk.StringVar(root)
        self.position=tk.DoubleVar(root,value=0);self.time_label=tk.StringVar(root,value='00:00 / --:--')
        self.volume=tk.IntVar(root,value=self.settings['volume']);self.muted=tk.BooleanVar(root,value=self.settings['muted'])
        self.comments_enabled=tk.BooleanVar(root,value=self.settings['enabled']);self.seeking=False
        self.hide_anytime=tk.BooleanVar(root,value=bool(self.settings.get('hide_anytime',False)))
        self.build_menu();self.build_body();self.apply_theme()
        root.bind_all('<Map>',lambda e:theme_widgets(e.widget) if isinstance(e.widget,(tk.Tk,tk.Toplevel)) else None,add='+')
        from .playback import asset_path
        try:
            root.iconbitmap(str(asset_path('studio.ico')))
        except tk.TclError:pass
        root.protocol('WM_DELETE_WINDOW',self.close_requested)
        root.bind('<Control-l>',lambda e:self.url_entry.focus_set())
        root.bind('<Control-o>',lambda e:self.open_local())
        root.bind('<Control-comma>',lambda e:self.open_settings())
        root.bind('<F5>',lambda e:self.reconnect_selected())
        # Login state stays in its DPAPI file; never enters settings/history.
        self.ensure_account()
        self.fit_initial_window()
        root._window_memory.track(root)
        if background:
            with self.scheduler.lock:
                seen_targets=set();deduped=[]
                for r in self.scheduler.records:
                    tkey=(reservation_key(r) or ('kw:'+r['keyword'].casefold() if r.get('keyword') else 'tag:'+r['official_tag'].casefold()+':'+r.get('record_scope','full') if r.get('official_tag') else r['id']))
                    slots={(tkey,'play'),(tkey,'record')} if r['mode']=='both' else {(tkey,r['mode'])}
                    if not (slots & seen_targets):
                        seen_targets.update(slots);deduped.append(r)
                if len(deduped)!=len(self.scheduler.records):
                    self.scheduler.records=deduped;self.save_state()
            self.seed_default_rules()
            self.expire_recording_reservations()
            root.after(100,self.poll);root.after(1000,self.schedule_tick)
            root.bind_all('<Alt-Left>',lambda e:'break' if self.page_back() else None)
            root.bind_all('<Alt-Right>',lambda e:'break' if self.page_forward() else None)
            self.kick_register_protocol()
            if self.kick_session_store.load():
                root.after(1500,self.kick_refresh_followed)
                root.after(2500,self.kick_refresh_gamification)
            pending=getattr(root,'_kick_play_slug','')
            if pending:root.after(800,lambda:self.kick_play_slug(pending))
            root.after(2500,self.twitcasting_refresh_notifications)
            root.after(1800,self.nico_refresh_followed_live)
            pending_user=getattr(root,'_twitcasting_play_user','')
            if pending_user:root.after(800,lambda:self.twitcasting_play_user(pending_user))
            pending_lv=getattr(root,'_nico_play_program','')
            if pending_lv:root.after(1500,lambda:self.nico_play_program(pending_lv))
            if not self.settings['first_run_complete']:
                root.after(400,lambda:FirstRunGuide(root,self.settings,self.apply_settings,self.show_account))

    def fit_initial_window(self):
        """Fit themed widgets after login styles initialize, within the desktop."""
        root=self.root
        if zoom_factor(root)>1:
            fit_window(root,1040,690);return
        root.update_idletasks()
        left=top=0;right=root.winfo_screenwidth();bottom=root.winfo_screenheight()
        if os.name=='nt':
            try:
                import ctypes
                from ctypes import wintypes
                area=wintypes.RECT()
                if ctypes.windll.user32.SystemParametersInfoW(48,0,ctypes.byref(area),0):
                    left,top,right,bottom=area.left,area.top,area.right,area.bottom
            except (OSError,AttributeError):pass
        # Leave room for the title/menu bars, borders and desktop margins.
        scale=max(1,float(root.tk.call('tk','scaling'))/(96/72))
        available_w=max(1,right-left-int(32*scale))
        available_h=max(1,bottom-top-int(90*scale))
        width=min(max(1040,root.winfo_reqwidth()+24),available_w)
        height=min(root.winfo_reqheight()+24,available_h)
        fixed_height=root.winfo_reqheight()-self.tree.winfo_reqheight()
        root.minsize(min(root.winfo_reqwidth(),width),min(fixed_height+100,height))
        root.geometry(f'{width}x{height}+{left+max(0,(right-left-width)//2)}+{top+int(12*scale)}')

    def build_menu(self):
        self.menu_bar=MenuBar(self.root)
        def menu(name,items):self.menu_bar.add(name,items)
        menu(tr('ファイル'),[(tr('番組URLを入力  Ctrl+L'),lambda:self.url_entry.focus_set()),(tr('録画ファイルを開く  Ctrl+O'),self.open_local),(tr('録画一覧'),self.open_library),(tr('視聴履歴'),self.open_history),(None,None),(tr('設定を書き出す'),self.export_settings),(tr('設定を読み込む'),self.import_settings),(tr('設定のバックアップを復元'),self.restore_settings),(None,None),(tr('終了'),self.quit_requested)])
        menu(tr('再生'),[(tr('一時停止・再開'),lambda:self.selected_control('pause')),(tr('再接続  F5'),self.reconnect_selected),(tr('コメント投稿'),self.open_post),(tr('ニコ生ゲームを開く'),self.open_game),(tr('ゲーム画面でログイン'),self.open_game_login),(tr('選択した番組を停止'),self.stop_selected),(tr('コメントのテスト'),self.preview)])
        menu(tr('録画・予約'),[(tr('予約'),self.open_schedule_picker),(tr('予約と実行履歴'),self.open_reservations),(tr('入力したURLを録画'),lambda:self.launch_url('record')),(tr('入力したURLを再生＋録画'),lambda:self.launch_url('both')),(tr('入力したURLのコメントだけ保存'),lambda:self.launch_url('record',record_scope='comments'))])
        menu(tr('表示'),[(tr('番組を探す'),self.open_discovery),(tr('ダーク／ライト切り替え'),self.toggle_theme),(tr('録画一覧'),self.open_library)])
        menu(tr('設定'),[(tr('設定  Ctrl+,'),self.open_settings),(tr('Kick専用設定'),self.open_kick_settings),(tr('ツイキャス専用設定'),self.open_twitcasting_settings),(tr('ログイン・アカウント'),self.show_account)])
        menu(tr('ヘルプ'),[(tr('使い方と制限'),self.help),(tr('診断情報を書き出す'),self.export_diagnostics)])

    def build_body(self):
        # A plain frame, not a scrolling page: when the zoom is above 100%
        # a scrolling page moves the 全部/ニコ生/Kick tab headers out of view
        # on a tab switch or focus change. The lists scroll inside instead.
        content=ttk.Frame(self.root);content.pack(fill='both',expand=True)
        self.body_content=content
        # Always-visible tab bar (全部 / ニコ生 / Kick / ツイキャス) shared
        # by both the main platform views and sub-pages.
        self.platform_book=ttk.Notebook(content,height=0);self.platform_book.pack(side='top',fill='x')
        self.platform_stage=ttk.Frame(content);self.platform_stage.pack(fill='both',expand=True)
        self._platform_pages=[];self._active_platform_page=None
        def _add_platform_tab(widget,label):
            self.platform_book.add(ttk.Frame(self.platform_book,height=0),text=label)
            self._platform_pages.append(widget)
        all_page=ttk.Frame(self.platform_stage,padding=16)
        _add_platform_tab(all_page,tr('全部'))
        ttk.Label(all_page,text=tr('再生・録画中と、フォロー中の配信（プラットフォーム混在）'),
                  font=(ui_font_family(self.root),13,'bold')).pack(anchor='w',pady=(0,8))
        all_frame=ScrollableTree(all_page,columns=('badge','author','title','state'),
                                 show='headings',selectmode='browse',height=14)
        all_frame.pack(fill='both',expand=True)
        self.all_tree=all_frame.tree
        for key,label,width in [('badge',tr('種別'),90),('author',tr('配信者'),200),
                                ('title',tr('番組'),470),('state',tr('状態'),180)]:
            self.all_tree.heading(key,text=label,anchor='w')
            self.all_tree.column(key,width=width,minwidth=60,stretch=key=='title',anchor='w')
        enable_tree_sorting(self.all_tree)
        self.all_tree.bind('<Double-1>',self._all_double_click)
        self.all_tree.bind('<Button-3>',self._all_context)
        body=ttk.Frame(self.platform_stage,padding=24)
        _add_platform_tab(body,tr('ニコ生'))
        row=ttk.Frame(body);row.pack(fill='x')
        self.url_entry=ttk.Entry(row,textvariable=self.url,font=(ui_font_family(self.root),12))
        self.url_entry.pack(side='left',fill='x',expand=True,padx=(0,10));self.url_entry.bind('<Return>',lambda e:self.launch_url())
        self.url_entry.bind('<Button-3>',self.url_context);self.url_entry.bind('<Shift-F10>',self.url_context)
        ttk.Button(row,text=tr('▶ 再生'),style='Accent.TButton',command=self.launch_url).pack(side='left')
        nav=ttk.Frame(body);nav.pack(fill='x',pady=(12,20))
        for label,command in [(tr('番組を探す'),self.open_discovery),(tr('予約'),self.open_schedule_picker),(tr('予約と履歴'),self.open_reservations),(tr('録画一覧'),self.open_library)]:
            ttk.Button(nav,text=label,command=command).pack(side='left',padx=(0,8))
        self.nico_login_button=ttk.Button(nav,text=tr('ログイン'),command=self.show_account)
        self.nico_login_button.pack(side='right')
        ttk.Label(body,text=tr('再生・録画中'),font=(ui_font_family(self.root),13,'bold')).pack(anchor='w',pady=(0,8))
        footer=ttk.Frame(body);footer.pack(side='bottom',fill='x')
        frame=ScrollableTree(body,columns=('badge','mode','title','state'),show='headings',selectmode='browse',height=4)
        frame.pack(fill='x')
        self.tree=frame.tree
        for key,label,width in [('badge',tr('種別'),80),('mode',tr('操作'),110),('title',tr('番組'),470),('state',tr('状態'),245)]:
            self.tree.heading(key,text=label,anchor='w');self.tree.column(key,width=width,minwidth=70,stretch=key!='mode',anchor='w')
        enable_tree_sorting(self.tree)
        self.tree.bind('<<TreeviewSelect>>',lambda e:self.refresh_selection())
        def job_context(event):
            row=self.tree.identify_row(event.y)
            if not row:return
            self.tree.selection_set(row);self.tree.focus(row)
            job=self.jobs.get(row)
            url=web_url_for_item(job.get('program',{})) if job else ''
            if not url and job:url=web_url_for_item({'url':job.get('url','')})
            menu=tk.Menu(self.tree,tearoff=False)
            if url:
                menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda u=url:webbrowser.open(u))
                menu.add_command(label=tr('ニコ生ゲームを開く'),command=self.open_game)
                menu.add_separator()
            menu.add_command(label=tr('選択した番組を停止'),command=self.stop_selected)
            try:menu.tk_popup(event.x_root,event.y_root)
            finally:menu.grab_release()
        self.tree.bind('<Button-3>',job_context)
        ttk.Label(footer,textvariable=self.detail,style='Muted.TLabel',wraplength=940).pack(anchor='w',pady=(12,5))
        timeline=ttk.Frame(footer);timeline.pack(fill='x')
        self.seek=ttk.Scale(timeline,from_=0,to=1,variable=self.position,state='disabled')
        self.seek.pack(side='left',fill='x',expand=True,padx=(0,14))
        self.seek.bind('<ButtonPress-1>',lambda e:setattr(self,'seeking',True))
        self.seek.bind('<ButtonRelease-1>',self.seek_released)
        ttk.Label(timeline,textvariable=self.time_label,width=20).pack(side='right')
        controls=ttk.Frame(footer);controls.pack(fill='x',pady=10)
        for label,command in [(tr('一時停止／再開'),lambda:self.selected_control('pause')),(tr('停止'),self.stop_selected),(tr('コメント投稿'),self.open_post),(tr('ゲーム'),self.open_game)]:
            ttk.Button(controls,text=label,command=command).pack(side='left',padx=(0,7))
        ttk.Checkbutton(controls,text=tr('コメント'),variable=self.comments_enabled,command=self.toggle_comments).pack(side='left',padx=8)
        ttk.Checkbutton(controls,text=tr('消音'),variable=self.muted,command=lambda:self.selected_control('mute',self.muted.get())).pack(side='right')
        ttk.Scale(controls,from_=0,to=100,variable=self.volume,command=self.volume_changed,length=110).pack(side='right',padx=8)
        ttk.Label(controls,text=tr('音量')).pack(side='right')
        ttk.Label(footer,textvariable=self.status,style='Muted.TLabel',wraplength=950).pack(anchor='w',pady=(6,0))
        pushbar=ttk.Frame(footer);pushbar.pack(fill='x',pady=(4,0))
        ttk.Label(pushbar,textvariable=self.push_status,style='Muted.TLabel',wraplength=760).pack(side='left',fill='x',expand=True)
        ttk.Button(pushbar,text=tr('通知登録を再試行'),command=self.retry_push_setup).pack(side='right')
        ttk.Label(footer,textvariable=self.push_follow_status,style='Muted.TLabel',wraplength=950).pack(anchor='w')
        self.kick_panel=KickPanel(self.platform_stage,self)
        _add_platform_tab(self.kick_panel,'Kick')
        self.twitcasting_panel=TwitCastingPanel(self.platform_stage,self)
        _add_platform_tab(self.twitcasting_panel,tr('ツイキャス'))
        self.platform_book.select(1)
        self._platform_tab_index=1
        self._show_platform_tab()
        self.platform_book.bind('<<NotebookTabChanged>>',self._on_platform_tab_changed)
        self.platform_book.bind('<Button-1>',self._on_platform_tab_click,add='+')
        self.refresh_all_list()

    def _show_platform_tab(self):
        if not self._platform_pages:return
        try:index=self.platform_book.index('current')
        except tk.TclError:index=0
        if not (0<=index<len(self._platform_pages)):return
        self._platform_tab_index=index
        target=self._platform_pages[index]
        if self._active_platform_page is target and target.winfo_manager():return
        if self._active_platform_page is not None:
            self._active_platform_page.pack_forget()
        self._active_platform_page=target
        target.pack(fill='both',expand=True)

    def _on_platform_tab_changed(self,_event=None):
        try:index=self.platform_book.index('current')
        except tk.TclError:return
        if index==self._platform_tab_index:return
        self._platform_tab_index=index
        if self.page_host is not None:
            self.close_page()
            return
        self._show_platform_tab()

    def _on_platform_tab_click(self,event):
        if self.page_host is None:return
        try:index=self.platform_book.index(f'@{event.x},{event.y}')
        except tk.TclError:return
        try:current=self.platform_book.index('current')
        except tk.TclError:current=-1
        if index==current:
            self.close_page()

    def show_page(self,title,name):
        """Switch the main window body to a sub-page; returns the frame the
        page builds into. Opening a page (or going back) closes the current
        one, so screens that used to be separate windows now live here."""
        if not self._page_navigating:
            self.page_back_stack.append(self.page_name)
            self.page_forward_stack.clear()
        self._close_page()
        parent=self.body_content if self.body_content is not None else self.root
        if self.platform_stage is not None:self.platform_stage.pack_forget()
        host=ttk.Frame(parent);host.pack(fill='both',expand=True)
        header=ttk.Frame(host,padding=(16,10,16,0));header.pack(fill='x')
        ttk.Button(header,text=tr('\u2190 \u623b\u308b'),command=self.page_back).pack(side='left')
        ttk.Label(header,text=title,font=(ui_font_family(self.root),13,'bold')).pack(side='left',padx=12)
        body=ttk.Frame(host);body.pack(fill='both',expand=True)
        body._page_close=self.close_page
        self.page_host=host;self.page_body=body;self.page_name=name
        # A page is a frame, so the Toplevel <Map> theming never reaches it:
        # theme the page once the caller has built its widgets (that happens
        # synchronously before the loop goes idle).
        self.root.after_idle(lambda b=body:theme_widgets(b) if b.winfo_exists() else None)
        return body
    def close_page(self):
        # While _close_page is destroying the host, the dying page's own
        # destroy() calls back here through _page_close; that inner call
        # must not wipe the history the outer navigation just recorded.
        if getattr(self,'_closing_page',False):return
        self.page_back_stack.clear();self.page_forward_stack.clear()
        self._close_page()
    def page_back(self):
        if self.page_host is None and not self.page_back_stack:return False
        target=self.page_back_stack.pop() if self.page_back_stack else None
        self.page_forward_stack.append(self.page_name)
        self._page_navigating=True
        try:
            if target is None:self._close_page()
            else:self._open_page_by_name(target)
        finally:self._page_navigating=False
        return True
    def page_forward(self):
        if not self.page_forward_stack:return False
        target=self.page_forward_stack.pop()
        self.page_back_stack.append(self.page_name)
        self._page_navigating=True
        try:
            if target is None:self._close_page()
            else:self._open_page_by_name(target)
        finally:self._page_navigating=False
        return True
    def _open_page_by_name(self,name):
        openers={'settings':self.open_settings,'kick_settings':self.open_kick_settings,
            'twitcasting_settings':self.open_twitcasting_settings,'library':self.open_library,
            'discovery':self.open_discovery,'schedule':self.open_schedule_picker,
            'reservations':self.open_reservations,'history':self.open_history,
            'kick_discovery':self.open_kick_discovery,'kick_rewards':self.open_kick_rewards,
            'twitcasting_discovery':lambda:self.twitcasting_panel.open_discovery() if self.twitcasting_panel else None}
        opener=openers.get(name)
        if opener:opener()
    def _close_page(self):
        if self.page_host is None:return
        name=self.page_name
        host=self.page_host;self.page_host=None;self.page_body=None;self.page_name=None
        self.settings_dialog=None;self.kick_settings_dialog=None;self.twitcasting_settings_dialog=None
        self.reservation_window=None
        if name=='kick_discovery':self.kick_discovery=None
        if name=='kick_rewards':self.kick_rewards_window=None
        if name=='twitcasting_discovery' and self.twitcasting_panel is not None:self.twitcasting_panel.discovery_window=None
        self._closing_page=True
        try:host.destroy()
        finally:self._closing_page=False
        # On exit the main content may already be destroyed.
        if self.platform_stage is not None and not self.closed:
            self.platform_stage.pack(fill='both',expand=True)
            self._show_platform_tab()

    def ensure_account(self):
        if self.account:return
        top=tk.Toplevel(self.root);top.withdraw()
        self.account=LoginApp(top,self.store.settings_path);self.account_window=top
        # Preserve the proven browser login flow while exposing only its account panel.
        for canvas in top.winfo_children():
            if isinstance(canvas,tk.Canvas):
                canvas.unbind_all('<MouseWheel>')
                for outer in canvas.winfo_children():
                    for child in outer.winfo_children():
                        if not isinstance(child,ttk.LabelFrame) or child.cget('text')!=tr('ログイン'):child.pack_forget()
        top.title(tr('ログイン・アカウント'));top.minsize(700,370);top.geometry('760x420')
        top.protocol('WM_DELETE_WINDOW',top.withdraw)
        def attach_logout(widget):
            for child in widget.winfo_children():
                if isinstance(child,ttk.Button) and child.cget('text')==tr('ログアウト・保存削除'):child.configure(command=self.logout)
                attach_logout(child)
        attach_logout(top)
        self.apply_theme()
        if zoom_factor(self.root)>1:
            for canvas in top.winfo_children():
                if isinstance(canvas,tk.Canvas):
                    bar=AutoScrollbar(top,orient='horizontal',command=canvas.xview)
                    bar.grid(row=1,column=0,sticky='ew');canvas.configure(xscrollcommand=bar.set)
                    def resize(event,c=canvas):
                        for item in c.find_all():
                            if c.type(item)=='window':
                                child=c.nametowidget(c.itemcget(item,'window'))
                                c.itemconfigure(item,width=max(event.width,child.winfo_reqwidth()))
                    canvas.bind('<Configure>',resize)

    def logout(self):
        if any(j['controller'].busy and j['mode']!='play' for j in self.jobs.values()):
            if not messagebox.askyesno(tr('録画中です'),tr('ログアウトすると録画も停止します。続けますか？'),parent=self.account_window):return
        for job in list(self.jobs.values()):self.stop_job(job)
        self.account.logout()
        self.ensure_webpush()

    def show_account(self):
        self.ensure_account();self.account_window.deiconify();self.account_window.lift()
        self.account_window.update_idletasks()
        for canvas in self.account_window.winfo_children():
            if isinstance(canvas,tk.Canvas):
                for outer in canvas.winfo_children():
                    canvas.configure(width=outer.winfo_reqwidth(),height=outer.winfo_reqheight())
        fit_window(self.account_window,760,420)

    def credentials(self):
        if not self.account or not self.account.login.get():return None
        if self.account.browser_session:return {'session':copy.deepcopy(self.account.browser_session)}
        email=self.account.email.get().strip();password=self.account.password.get()
        return {'email':email,'password':password} if email and password else None

    def cookies(self):return copy.deepcopy((self.credentials() or {}).get('session',[]))

    def refresh_login_buttons(self):
        """Turn each platform's login button red and label it ログイン中
        while logged in."""
        def mark(button,logged_in,base_text):
            if button is None:return
            try:button.configure(style='LoggedIn.TButton' if logged_in else 'TButton',
                                 text=tr('ログイン中') if logged_in else base_text)
            except tk.TclError:pass
        account=self.account
        nico=bool(account and (getattr(account,'authenticated',False)
            or any(c.get('name')=='user_session' for c in getattr(account,'browser_session',[]) or [])))
        mark(getattr(self,'nico_login_button',None),nico,tr('ログイン'))
        if self.kick_panel is not None:
            mark(getattr(self.kick_panel,'login_button',None),
                 bool(self.kick_session_store and self.kick_session_store.load()),
                 tr('Kickにログイン'))
        if self.twitcasting_panel is not None:
            mark(getattr(self.twitcasting_panel,'login_button',None),bool(self._twitcasting_login()),tr('ログイン'))

    def url_context(self,event):
        entry=self.url_entry;entry.focus_set();menu=tk.Menu(self.root,tearoff=False)
        for label,action in [(tr('切り取り'),'<<Cut>>'),(tr('コピー'),'<<Copy>>'),(tr('貼り付け'),'<<Paste>>')]:
            menu.add_command(label=label,command=lambda a=action:entry.event_generate(a))
        menu.add_separator();menu.add_command(label=tr('すべて選択'),command=lambda:entry.selection_range(0,'end'))
        try:menu.tk_popup(event.x_root,event.y_root)
        finally:menu.grab_release()
        return 'break'

    def preflight(self,program,mode,local_path='',record_scope=None):
        active=[j for j in self.jobs.values() if j['controller'].busy]
        scope=record_scope or (program or {}).get('record_scope') or 'full'
        return check_resources(self.settings,mode,len(active),sum(j['mode']!='record' for j in active),local_path,scope)

    def launch_url(self,mode='play',record_scope='full'):
        try:url=normalize_url(self.url.get())
        except ValueError as exc:self.status.set(tr(str(exc)));return False
        return self.launch({'url':url},mode,record_scope=record_scope)

    def launch(self,program,mode='play',local_path='',start_time=0,preview=False,schedule_id=None,replace_ident=None,record_scope=None,timeshift_id=None):
        if self.closed or self.closing:return False
        program=dict(program);url=program.get('url','')
        # Scheduled comments-only reservations carry their scope in the program.
        record_scope=record_scope or program.get('record_scope') or 'full'
        try:
            if record_scope not in ('full','comments') or (record_scope=='comments' and (mode!='record' or local_path or preview)):
                raise ValueError(tr('コメントだけの保存は番組URLの録画でのみ使えます。'))
            if not local_path and not preview:url=normalize_url(url)
            run_key=('local:'+str(Path(local_path).resolve()).casefold()) if local_path else 'preview' if preview else url
            slots={'play','record'} if mode=='both' else {mode}
            for existing_id,existing in self.jobs.items():
                if existing_id==replace_ident:continue
                occupied={'play','record'} if existing['mode']=='both' else {existing['mode']}
                if existing.get('run_key')==run_key and slots & occupied:
                    self.tree.selection_set(existing_id)
                    raise ValueError(tr('この番組は同じ動作で実行中、または再接続待ちです。再生と録画は各1件までです。'))
            ok,reason=self.preflight(program,mode,local_path,record_scope)
            if not ok:raise ValueError(reason)
            settings=dict(self.settings)
            first=not any(j['controller'].busy and j['mode']!='record' for j in self.jobs.values())
            settings['svp_enabled']=bool(settings['svp_enabled'] and first and mode!='record')
            settings['muted']=bool(settings['muted'] or (not first and mode!='record'))
            credentials=None if local_path or preview else self.credentials()
            controller=self.controller_factory();controller.configure(settings)
            job_options={'record_scope':record_scope} if record_scope!='full' else {}
            if timeshift_id and not (self.timeshift_plan.get(timeshift_id) or {}).get('no_ticket'):job_options['use_ticket']=True
            if record_scope=='comments':
                # Work and episode for matching the saved comments later (design 3.3).
                job_options['program_info']={k:str(program[k])[:300] for k in ('channel_id','work_title','episode') if program.get(k)}
            controller.start_job(url,settings['player_path'],copy.deepcopy(credentials),
                                 settings['ffmpeg_path'],mode=mode,local_path=local_path,start_time=start_time,preview=preview,**job_options)
        except Exception as exc:
            self.status.set(tr(str(exc))[:300])
            if 'controller' in locals():controller.close()
            if schedule_id:self.scheduler.ack(schedule_id,False,str(exc),program)
            return False
        ident=replace_ident or uuid.uuid4().hex
        retries=self.jobs[ident]['retries']+1 if ident in self.jobs else 0
        ever_ready=bool(self.jobs[ident].get('ever_ready') or self.jobs[ident].get('ready')) if ident in self.jobs else False
        disconnect_notified=bool(self.jobs[ident].get('disconnect_notified')) if ident in self.jobs else False
        # A reconnect rebuilds the job: the game it was showing (or waiting
        # to lay over the new player) must survive that.
        game={k:v for k,v in self.jobs[ident].items() if k in ('game_running','game_auto','game_reopen')} if ident in self.jobs else {}
        # The game message server only streams from now on: a game that
        # ended while the stream was down never sends its end.
        if game.get('game_running'):game['game_state_stale']=True
        title=str(program.get('title') or (Path(local_path).name if local_path else url) or tr('コメントのテスト'))
        source=''
        if schedule_id:
            rec=next((r for r in self.scheduler.snapshot() if r['id']==schedule_id),None)
            if rec:
                source=rec.get('source') or ''
                if not source:
                    rules=[r for r in self.scheduler.snapshot() if r.get('keyword') or r.get('official_tag')]
                    matched=next((rule for rule in rules if rec.get('url') and rec['url'] in rule.get('seen',[])),None)
                    if matched:source=matched['title']
                    elif rec.get('user_id') or rec.get('channel_id'):source=rec.get('title') or ''
                    else:source=tr('手動予約')
            else:source=tr('手動予約')
        elif program.get('source'):source=program['source']
        if not source and replace_ident and replace_ident in self.jobs:
            source=self.jobs[replace_ident].get('source') or ''
        if not source:source=tr('手動')
        self.jobs[ident]={'controller':controller,'program':program,'url':url,'title':title,'mode':mode,
            'local_path':local_path,'position':start_time,'duration':0,'seekable':False,'paused':False,
            'settings':settings,'state':tr('接続中'),'post_ready':False,'post':None,'manual_stop':False,
            'retries':retries,'error':False,'completed':False,'preview':preview,'schedule_id':schedule_id,
            'run_key':run_key,'restart_pending':False,'record_scope':record_scope,'timeshift_id':timeshift_id,
            'auth_snapshot':credentials,'ready':False,'ever_ready':ever_ready,'source':source,
            'disconnect_notified':disconnect_notified,'error_notified':False,**game}
        host=self.game_windows.get(ident)
        if game.get('game_state_stale') and host and getattr(host,'auto',False):
            # A screen that outlived the reconnect (a window of its own): its
            # page may already have lost the game while the old job was in place.
            lost=getattr(host,'game_running',None) is False
            self.root.after(self.GAME_END_GRACE_MS if lost else self.GAME_STALE_CHECK_MS,
                            lambda:self.close_ended_game(ident,host))
        label=tr(mode_label(mode,record_scope))
        if self.tree.exists(ident):self.tree.item(ident,values=(tr('ニコ生'),label,title,tr('接続中')))
        else:self.tree.insert('',0,iid=ident,values=(tr('ニコ生'),label,title,tr('接続中')))
        self.tree.selection_set(ident)
        self.status.set(tr('接続を開始しました。'));self.update_sleep()
        self.execution(self.jobs[ident],tr('開始'));self.save_state();return True

    def execution(self,job,status,reason='',source=None):
        src=source or job.get('source') or ''
        if not src and job.get('schedule_id'):
            rec=next((r for r in self.scheduler.snapshot() if r['id']==job['schedule_id']),None)
            if rec:
                src=rec.get('source') or ''
                if not src and (rec.get('user_id') or rec.get('channel_id')):src=rec.get('title') or ''
        if not src and job.get('url'):
            rules=[r for r in self.scheduler.snapshot() if r.get('keyword') or r.get('official_tag')]
            matched=next((rule for rule in rules if job['url'] in rule.get('seen',[])),None)
            if matched:src=matched['title']
        if not src:src=tr('手動')
        self.executions.append({'time':time.time(),'title':job.get('title',''),'url':job.get('url',''),'mode':job.get('mode','play'),'source':src,'status':status,'reason':reason[:300]})
        self.executions=self.executions[-500:]

    def selected(self):
        selection=self.tree.selection();return self.jobs.get(selection[0]) if selection else None

    def selected_control(self,action,value=None):
        job=self.selected()
        if not job or not job['controller'].busy or job['mode']=='record':return
        try:
            job['controller'].control(action,value)
            if action=='volume':job['settings']['volume']=int(value)
            if action=='mute':job['settings']['muted']=bool(value)
        except (ValueError,OSError):self.status.set(tr('再生画面への操作を送れませんでした。'))

    def volume_changed(self,value):self.selected_control('volume',float(value))
    def seek_released(self,event=None):
        self.seeking=False;job=self.selected()
        if job and job['seekable']:self.selected_control('seek',self.position.get())

    def refresh_selection(self):
        job=self.selected()
        if not job:
            self.detail.set(tr('再生・録画する番組がここに並びます。'))
            self.seek.configure(state='disabled');self.time_label.set('00:00 / --:--');return
        self.detail.set(job['title']+'  ·  '+job.get('comment_status',''))
        self.volume.set(job['settings']['volume']);self.muted.set(job['settings']['muted'])
        self.seek.configure(to=max(1,job['duration']),state='normal' if job['seekable'] and job['controller'].busy else 'disabled')
        if not self.seeking:self.position.set(job['position'])
        self.time_label.set(clock_text(job['position'])+' / '+(clock_text(job['duration']) if job['duration'] else '--:--'))

    def stop_selected(self):
        job=self.selected()
        if job:self.stop_job(job)

    def stop_job(self,job,restarting=False):
        was_busy=job['controller'].busy
        job['manual_stop']=True;job['restart_pending']=restarting;job['post_ready']=False;job['state']=tr('停止中');job['controller'].stop()
        if job['post']:job['post'].stop()
        if not was_busy and not restarting:
            ident=next((i for i,j in self.jobs.items() if j is job),None)
            if ident:
                self.finish_job_reservation(job,tr('手動で終了しました。'))
                self.remove_job(ident)

    def finish_job_reservation(self,job,message):
        if job.get('schedule_id') and (job['ready'] or job.get('ever_ready') or job.get('manual_stop')):
            self.scheduler.finish(job['schedule_id'],message)
            self.save_state();self.refresh_reservations()

    def remove_job(self,ident):
        job=self.jobs.pop(ident,None)
        if not job:return
        self.remember(job);job['controller'].close()
        if job['post']:job['post'].stop()
        self.close_game(ident)
        if self.tree.exists(ident):self.tree.delete(ident)
        job['auth_snapshot']=None
        self.refresh_selection();self.update_sleep()

    def reconnect_selected(self):
        selection=self.tree.selection()
        if not selection:return
        ident=selection[0];job=self.jobs[ident]
        if job['mode']!='play':
            self.status.set(tr('録画中は停止してから新しく開始してください。録画済みファイルは保持されます。'));return
        self.stop_job(job,restarting=True);self.root.after(300,lambda:self.restart(ident,manual=True))

    def restart(self,ident,manual=False):
        if self.closed or self.closing:return
        job=self.jobs.get(ident)
        if not job or not job.get('restart_pending') or (job['manual_stop'] and not manual):return
        if job['controller'].busy:self.root.after(300,lambda:self.restart(ident,manual));return
        if not self.launch(job['program'],job['mode'],job['local_path'],job['position'] if job['seekable'] else 0,job['preview'],job['schedule_id'],replace_ident=ident,record_scope=job.get('record_scope','full'),timeshift_id=job.get('timeshift_id')):
            self.finish_job_reservation(job,tr('終了'))
            if job.get('timeshift_id'):self.timeshift_job_finished(dict(job,completed=False))
            self.remove_job(ident)

    # --- Niconico live games (Akashic): over the video or in a window -----

    # A game closed by the broadcaster may start its next round soon after:
    # a screen opened for it waits this long before closing with it.
    GAME_END_GRACE_MS=15000
    # With the game state unsure (after a reconnect), a screen opened for a
    # game that its page never shows is closed after this long.
    GAME_STALE_CHECK_MS=60000

    def game_overlay_wanted(self):
        """True when games are to be laid over mpv's video (Windows only)."""
        return os.name=='nt' and self.settings.get('game_display','overlay')=='overlay'

    def game_target(self,ident=None):
        """(ident, job, lvNNN) of the selected (or given) live program,
        else None after telling the user why."""
        if ident is None:
            selection=self.tree.selection()
            ident=selection[0] if selection else ''
        job=self.jobs.get(ident)
        lv=program_id(job.get('url','')) if job and not job.get('local_path') and not job.get('preview') else ''
        if not lv:
            self.status.set(tr('ニコ生ゲームは、再生中の生放送を選んでから開いてください。'));return None
        if job.get('seekable'):
            self.status.set(tr('タイムシフトのニコ生ゲームには対応していません。'));return None
        return ident,job,lv

    def open_game(self,login=False,ident=None,auto=False):
        """Show the program's game. auto: opened because a game started,
        so it also closes when the game ends."""
        target=self.game_target(ident)
        if not target:return
        ident,job,lv=target
        host=self.game_windows.get(ident)
        if host and host.running and not login:
            if getattr(host,'overlay',False):
                # The overlay has no frame to close it by: the button toggles it.
                job.pop('game_reopen',None);self.close_game(ident)
                self.status.set(tr('映像に重ねたニコ生ゲームを閉じました。'));return
            self.status.set(tr('ニコ生ゲームの画面はすでに開いています。'));return
        reason=game_supported()
        if reason and auto:
            # Not a browser tab popping up on its own at every game start.
            self.status.set(tr(reason)[:300]);return
        if reason:
            webbrowser.open(watch_url(lv))
            self.status.set((tr(reason)+' '+tr('既定のブラウザで番組を開きました。'))[:300]);return
        if host:self.close_game(ident)
        holder=[]
        def on_event(message):
            if holder:self.events.put(('game',(ident,holder[0],message)))
        host=GameWindowHost(on_event);holder.append(host)
        title=tr('ニコ生ゲーム — {0}').format(job.get('title') or lv)
        # Over mpv's video when set and the player is known; the login
        # page always gets a window of its own.
        follow=job.get('player_pid',0) if (not login and self.game_overlay_wanted()) else 0
        try:
            host.open(login_url(lv) if login else watch_url(lv),title,self.store.directory/'game-webview',
                      topmost=self.settings.get('game_topmost',True),cookies=[] if login else self.cookies(),
                      follow_pid=follow)
        except (OSError,ValueError):
            self.status.set(tr('ニコ生ゲームの画面を開けませんでした。'));return
        host.overlay=bool(follow);host.auto=bool(auto) and not login
        job['game_auto']=host.auto
        self.game_windows[ident]=host
        if host.auto and job.get('game_state_stale'):
            self.root.after(self.GAME_STALE_CHECK_MS,lambda:self.close_ended_game(ident,host))
        self.status.set(tr('ゲーム画面でニコニコにログインしてください。ログインが終わると番組のゲームが表示されます。') if login
                        else tr('ニコ生ゲームを映像の上に重ねています…ゲームが動いている間だけ表示されます。') if follow
                        else tr('ニコ生ゲームの画面を開いています…'))

    def game_state_changed(self,ident,job,state):
        """A game started or ended in a playing program (from the worker)."""
        if state not in ('start','end') or job.get('preview'):return
        job['game_running']=state=='start'
        job.pop('game_state_stale',None)
        host=self.game_windows.get(ident)
        if state=='end':
            if job.get('game_auto'):
                job.pop('game_reopen',None)  # no player to wait for any more
            if host and getattr(host,'auto',False):
                self.root.after(self.GAME_END_GRACE_MS,lambda:self.close_ended_game(ident,host))
            return
        if host and host.running:return
        display=self.settings.get('game_display','overlay')
        title=job.get('title','')
        if display not in ('overlay','window') or job.get('seekable'):
            self.status.set(tr('ニコ生ゲームが始まりました。「ゲーム」ボタンで表示できます: {0}').format(title)[:300]);return
        if self.game_overlay_wanted() and not job.get('player_pid') and not job.get('ready') and job.get('mode')!='record':
            # mpv is not up yet: lay the game over it once job_ready names it.
            # (Recording alone has no player: the game gets its own window.)
            job['game_reopen']=True;job['game_auto']=True;return
        self.open_game(ident=ident,auto=True)
        if ident in self.game_windows:
            self.status.set((tr('ニコ生ゲームが始まったので、映像に重ねて表示しています: {0}') if self.game_windows[ident].overlay
                             else tr('ニコ生ゲームが始まったので、ゲーム画面を開きました: {0}')).format(title)[:300])

    def close_ended_game(self,ident,host):
        """Close a screen opened for a game that has ended and not restarted."""
        job=self.jobs.get(ident)
        if self.closed or not job or self.game_windows.get(ident) is not host:return
        if job.get('game_running'):
            # Only a state left over from before a reconnect gives way to
            # the game page, which has not shown the game since.
            if not job.get('game_state_stale') or getattr(host,'game_running',None) is True:return
            job['game_running']=False;job.pop('game_state_stale',None)
        self.close_game(ident)
        self.status.set(tr('ニコ生ゲームが終わったので、ゲーム画面を閉じました: {0}').format(job.get('title',''))[:300])

    def reopen_game(self,ident):
        """Lay the game over a (new) player once it is ready."""
        job=self.jobs.get(ident)
        if self.closed or not job or ident in self.game_windows:return
        if job.get('game_auto') and (not job.get('game_running') or self.settings.get('game_display','overlay')=='off'):
            return  # the game it was for has ended, or is no longer to be shown
        if not job.get('game_auto') and not (self.game_overlay_wanted() and job.get('player_pid')):
            return  # an overlay opened by hand comes back only as an overlay
        self.open_game(ident=ident,auto=job.get('game_auto',False))

    def open_game_login(self):
        self.open_game(login=True)

    def close_game(self,ident):
        host=self.game_windows.pop(ident,None)
        if host:host.close()

    def game_event(self,ident,host,message):
        if self.closed or self.game_windows.get(ident) is not host:return
        kind=message.get('type')
        title=(self.jobs.get(ident) or {}).get('title','')
        if kind=='game':
            # The page reports no game while it is still loading: only a game
            # it has shown and lost counts (the stale check covers the rest).
            was_running=getattr(host,'game_running',None) is True
            host.game_running=bool(message.get('running'))
            job=self.jobs.get(ident)
            if was_running and not host.game_running and getattr(host,'auto',False) and job and job.get('game_state_stale'):
                self.root.after(self.GAME_END_GRACE_MS,lambda:self.close_ended_game(ident,host))
            self.status.set((tr('ニコ生ゲームが始まりました: {0}') if message.get('running')
                             else tr('ニコ生ゲームは動いていません: {0}')).format(title)[:300])
        elif kind=='login' and message.get('logged_in') is False:
            self.status.set(tr('ゲーム画面はログインしていません。見るだけならこのままで大丈夫です。参加するには「再生」メニューの「ゲーム画面でログイン」を使ってください。'))
        elif kind=='error':
            self.status.set(tr(str(message.get('text') or ''))[:300])
        elif kind=='closed':
            self.game_windows.pop(ident,None)
            job=self.jobs.get(ident)
            if getattr(host,'overlay',False) and job and (not job.get('manual_stop') or job.get('restart_pending')):
                # The overlay ends with its mpv; a reconnect (F5 too, which
                # stops the old job first) starts a new one, so lay the game
                # over that once it is ready.
                job['game_reopen']=True

    def open_post(self):
        job=self.selected()
        if not job or job['manual_stop'] or not job['post_ready'] or not job['controller'].busy:
            self.status.set(tr('コメント投稿は、ログインして再生中の生放送で利用できます。'));return
        if job['post'] and not job['post'].closed:job['post'].window.lift();return
        job['post']=PostWindow(self.root,job['controller'],job['controller'].current,job['url'])

    @staticmethod
    def _notify_images(*urls):
        """Ordered unique image URLs (thumbnail -> broadcaster icon -> app icon)."""
        picked=tuple(dict.fromkeys(u for u in urls if isinstance(u,str) and u.strip()))
        return picked if len(picked)>1 else (picked[0] if picked else None)

    def _job_images(self,job):
        prog=job.get('program') or {}
        return self._notify_images(prog.get('thumbnail'),prog.get('icon'))

    def notify_windows(self,title,body='',image_url=None,launch=None):
        # Image order for every toast: program thumbnail -> broadcaster icon
        # -> app icon (the last is added by WindowsNotification when the
        # others are missing or fail). Live-start toasts carry a protocol
        # launch so a click starts playback.
        try:
            if launch:
                self.windows_notification.notify(title,body,self.settings,image_url=image_url,launch=launch)
            else:
                self.windows_notification.notify(title,body,self.settings,image_url=image_url)
        except Exception:pass
    def handle_event(self,ident,event):
        job=self.jobs.get(ident)
        if not job:return
        kind=event.get('type');text=tr(event.get('text',''))
        if kind in ('status','error'):
            job['state']=text[:160]
            if kind=='error':
                job['error']=True;job['incomplete']=event.get('incomplete') is True;self.execution(job,tr('エラー'),text)
                # Transient disconnect errors are covered by the disconnect /
                # reconnected toasts; notifying here too would triple-toast.
                if not job['preview'] and not job.get('error_notified') and '再接続を確認しています' not in str(event.get('text','')):
                    job['error_notified']=True
                    self.notify_windows(tr('エラーが発生しました'),f"{job['title']}\n{text}" if text else job['title'],
                                        image_url=self._job_images(job))
        elif kind=='game_state':
            self.game_state_changed(ident,job,event.get('state'))
        elif kind=='metadata':
            job['title']=str(event.get('title') or job['title']);job['program'].update({k:event[k] for k in ('title','author','provider','id') if k in event})
            job['seekable']=bool(event.get('seekable',False))
        elif kind=='position':
            for key in ('position','duration','paused','seekable'):
                if key in event:job[key]=event[key]
            self.remember(job)
        elif kind=='recording':
            job['recording_path']=event.get('path','')
            comments_only=job.get('record_scope')=='comments'
            job['state']=(tr('コメント保存中') if comments_only else tr('録画中')) if event.get('state')=='recording' else str(event.get('state',tr('録画')))
        elif kind=='completed':
            job['completed']=event.get('ok') is True;job['recording_path']=event.get('path',job.get('recording_path',''))
            self.execution(job,tr('完了') if event.get('ok') else tr('中断'));self.remember(job)
            # 'completed' fires for every mode (playback, preview, manual
            # stop, errors); only a recording that ended on its own is a
            # recording completion/interruption worth a toast.
            if job['mode'] in ('record','both') and not job['preview'] and not job['manual_stop'] and (event.get('ok') or not job['error']):
                prog=job.get('program') or {}
                if job.get('record_scope')=='comments':
                    title=tr('コメントの保存が完了しました') if event.get('ok') else tr('コメントの保存が中断しました')
                else:title=tr('録画が完了しました') if event.get('ok') else tr('録画が中断しました')
                self.notify_windows(title,
                    f"{job['title']}\n{Path(job['recording_path']).name}" if job.get('recording_path') else job['title'],
                    image_url=self._notify_images(prog.get('thumbnail'),prog.get('icon')))
        elif kind=='player_closed':
            job['manual_stop']=True;job['restart_pending']=False;job['post_ready']=False;job['state']=tr('終了',context='state')
        elif kind=='comment_status':job['comment_status']=text
        elif kind=='post_ready':job['post_ready']=bool(event.get('enabled')) and not job['manual_stop']
        elif kind=='post_result':
            if job['post']:job['post'].receive(event)
        elif kind=='session_invalid' and job.get('auth_snapshot')==self.credentials():
            self.account.browser_session=[]
            try:self.account.session_store.delete()
            except OSError:pass
            self.account.auth_status.set(tr('ログイン期限が切れました。ブラウザでログインし直してください。'))
            self.notify_windows(tr('ログイン期限が切れました'),tr('ブラウザでログインし直してください。'))
        elif kind=='otp_required':
            self.notify_windows(tr('二段階認証'),tr('メールに届いた6桁の認証コードの入力待ちです。'))
            self.ask_otp(job,event.get('request_id',''))
        elif kind=='authenticated':
            credentials=job.get('auth_snapshot') or {}
            if self.account.remember.get() and credentials==self.credentials() and credentials.get('password'):
                try:self.account.credential_store.save(credentials['email'],credentials['password'])
                except (OSError,ValueError):pass
        elif kind=='job_ready':
            was_ready=job.get('ever_ready')
            pid=event.get('player_pid')
            # mpv's process, for the game window to lie over its video.
            job['player_pid']=pid if isinstance(pid,int) and pid>0 else 0
            # Without a player pid the game falls back to a window of its own.
            if job.pop('game_reopen',False):
                self.root.after_idle(lambda ident=ident:self.reopen_game(ident))
            # A timeshift recording starts over each time: being ready again
            # does not mean the retry worked, so its count is kept.
            if not (job['mode']=='record' and job.get('seekable')):job['retries']=0
            job['ready']=True;job['ever_ready']=True;job['disconnect_notified']=False;job['error_notified']=False
            if not job['preview']:
                # Reservation recording reaches job_ready the same way as
                # manual starts, so it toasts here too; reconnects also carry
                # the program thumbnail. Playback starts are not toasted.
                started={'play':tr('再生を開始しました'),'record':tr('コメントの保存を開始しました') if job.get('record_scope')=='comments' else tr('録画を開始しました'),'both':tr('再生＋録画を開始しました')}
                prog=job.get('program') or {}
                if was_ready:
                    self.notify_windows(tr('再接続しました'),job['title'],
                                        image_url=self._notify_images(prog.get('thumbnail'),prog.get('icon')))
                elif job['mode']!='play':
                    # Playback start is not toasted (Niconico, Kick and
                    # TwitCasting alike); recording starts still are.
                    self.notify_windows(started.get(job['mode'],tr('開始しました')),job['title'],
                                        image_url=self._notify_images(prog.get('thumbnail'),prog.get('icon')))
            if job['schedule_id']:
                self.scheduler.ack(job['schedule_id'],True,tr('実行中'),job['program']);self.save_state();self.refresh_reservations()
                self.sound.notify(job['mode'],self.settings)
        elif kind=='stopped':
            job['post_ready']=False
            if job['post']:job['post'].stop()
            if job['state'] in (tr('接続中'),tr('停止中')):job['state']=tr('停止')
            if job['schedule_id'] and not job['ready'] and not job.get('ever_ready'):
                self.scheduler.ack(job['schedule_id'],job['manual_stop'],tr('手動で終了しました。') if job['manual_stop'] else tr('接続に失敗しました。再試行を待っています。'),job['program'])
            # A timeshift recording cut short is recorded again from the
            # start; planned ones (timeshift_id) are retried by their plan.
            retake=job['mode']=='record' and job.get('incomplete') and not job.get('timeshift_id')
            if job['error'] and not job['manual_stop'] and not job['completed'] and not job['local_path'] and (not job['schedule_id'] or job['ready'] or job.get('ever_ready')) and (job['mode']=='play' or not job['seekable'] or retake) and job['retries']<3 and self.settings['reconnect']:
                job['restart_pending']=True;job['state']=tr('再接続待ち');self.root.after((60000 if retake else 3000)*(job['retries']+1),lambda:self.restart(ident))
                if not job.get('disconnect_notified'):
                    job['disconnect_notified']=True
                    self.notify_windows(tr('切断しました'),f"{job['title']}\n{tr('再接続を待っています。')}",
                                        image_url=self._job_images(job))
            elif job['error'] and not job.get('error_notified') and not job['manual_stop'] and not job['completed'] and not job['preview']:
                # Reconnects exhausted (or not attempted) after only transient
                # errors: surface the final failure once.
                job['error_notified']=True
                self.notify_windows(tr('エラーが発生しました'),f"{job['title']}\n{job['state']}" if job.get('state') else job['title'],
                                    image_url=self._job_images(job))
            self.remember(job);self.save_state();self.update_sleep()
            job['controller'].close()
            job['auth_snapshot']=None
            if not job.get('restart_pending'):
                status_text=tr('完了') if job.get('completed') else (tr('手動で終了しました。') if job.get('manual_stop') else tr('終了'))
                self.finish_job_reservation(job,status_text)
                if job.get('timeshift_id'):self.timeshift_job_finished(job)
                self.remove_job(ident)
        if self.tree.exists(ident):self.tree.item(ident,values=(tr('ニコ生'),tr(mode_label(job['mode'],job.get('record_scope','full'))),job['title'],tr(job['state'])))
        self.refresh_all_list()
        self.refresh_selection()

    def ask_otp(self,job,request_id):
        code=simpledialog.askstring(tr('二段階認証'),tr('メールに届いた6桁の認証コード'),parent=self.root)
        job['controller'].submit_otp(request_id,code if code and len(code)==6 and code.isdecimal() else None)

    def remember(self,job):
        if job['preview'] or job['mode']=='record':return
        key=job['local_path'] or job['url']
        if not key:return
        old=next((h for h in self.history if (h.get('local_path') or h.get('url'))==key),{})
        entry={'url':job['url'],'title':job['title'],'position':job['position'],'duration':job['duration'],'seekable':job['seekable'],'local_path':job['local_path'],'seen_at':time.time(),'watched':old.get('watched',False)}
        if job['duration'] and job['position']>job['duration']*.95:entry['watched']=True
        self.history=[entry]+[h for h in self.history if (h.get('local_path') or h.get('url'))!=key][:199]

    def save_state(self):
        self.state.update(reservations=self.scheduler.snapshot(),executions=self.executions,history=self.history,
                          timeshift_plan=self.timeshift_plan.snapshot())
        try:self.store.save_state(self.state)
        except (OSError,ValueError):self.status.set(tr('状態を保存できません。保存先の空き容量を確認してください。'))

    def poll(self):
        if self.closed:return
        instance_event=getattr(self.root,'_instance_event',None)
        if instance_event and os.name=='nt':
            import ctypes
            kernel=ctypes.windll.kernel32
            kernel.WaitForSingleObject.argtypes=[ctypes.c_void_p,ctypes.c_uint32]
            kernel.WaitForSingleObject.restype=ctypes.c_uint32
            if kernel.WaitForSingleObject(ctypes.c_void_p(instance_event),0)==0:
                self.show()
                request=self.store.directory/'kick-play-request.txt'
                try:
                    slug=parse_slug(request.read_text(encoding='utf-8').strip())
                    request.unlink(missing_ok=True)
                    if slug:self.kick_play_slug(slug)
                except OSError:pass
                request=self.store.directory/'twitcasting-play-request.txt'
                try:
                    user=parse_twitcasting_user(request.read_text(encoding='utf-8').strip())
                    request.unlink(missing_ok=True)
                    if user:self.twitcasting_play_user(user)
                except OSError:pass
                request=self.store.directory/'nico-play-request.txt'
                try:
                    lv=nico_program_id(request.read_text(encoding='utf-8').strip())
                    request.unlink(missing_ok=True)
                    if lv:self.nico_play_program(lv)
                except OSError:pass
        if self.background and time.monotonic()-self.last_push_check>=1:
            self.last_push_check=time.monotonic();self.ensure_webpush()
        for ident,job in list(self.jobs.items()):
            for event in job['controller'].poll_events():self.handle_event(ident,event)
        for _ in range(50):
            try:kind,data=self.events.get_nowait()
            except queue.Empty:break
            if kind in ('launch','launch_push'):
                if kind=='launch_push':
                    generation,reservation,program,mode=data
                    if generation!=self.push_generation or generation!=session_fingerprint(self.cookies()):continue
                else:reservation,program,mode=data
                if not self.closing:
                    self.expire_recording_reservations()
                    if any(r['id']==reservation and r['state']=='queued' for r in self.scheduler.snapshot()):
                        self.launch(program,mode,schedule_id=reservation)
            elif kind=='schedule_done':self.save_state();self.refresh_reservations()
            elif kind=='timeshift_fetch':self.timeshift_fetch(data)
            elif kind=='timeshift_notice':self.notify_windows(*data)
            elif kind=='timeshift_done':
                self.timeshift_status=data or '';self.drop_duplicate_comments();self.save_state();self.refresh_reservations()
            elif kind=='nightly_done':self.nightly_finished(*data)
            elif kind=='reservations_added':
                lines=[f"{tr(mode_label(item.get('mode'),item.get('record_scope','full')))}: {item.get('title','')}" for item in data[:3]]
                if len(data)>3:lines.append(tr('ほか{0}件').format(len(data)-3))
                first=data[0] if data else {}
                self.notify_windows(tr('予約を登録しました'),f"{tr('{0}件の予約を自動登録しました。').format(len(data))}\n"+'\n'.join(lines),
                                    image_url=self._notify_images(first.get('thumbnail'),first.get('icon')))
                self.save_state();self.refresh_reservations()
            elif kind=='push_live_toast':
                generation,program=data
                # The thumbnail fetch ran in a thread; the account or the
                # notification settings may have changed meanwhile.
                category=category_for_program(program)
                if (generation==self.push_generation
                        and generation==session_fingerprint(self.cookies())
                        and not self.closed and not self.closing and category
                        and self.settings.get('windows_notifications',True)
                        and self.settings.get(CATEGORY_SETTINGS[category],True)):
                    self.toast_live_started(program)
            elif kind=='kick_panel':
                view,generation,done,result,error=data
                view.deliver(generation,done,result,error)
            elif kind=='kick_followed':
                streams,error=data
                if error:
                    self.status.set(tr(error)[:200]);show_followed_error(self,error)
                else:
                    self.kick_followed=streams or []
                    render_followed(self)
                    self.kick_restart_watcher();self.refresh_all_list()
            elif kind=='kick_live':
                self._kick_mark_live(data)
                self.kick_handle_live_started(data)
            elif kind=='kick_live_toast':
                if (not self.closed and not self.closing
                        and self.settings.get('windows_notifications',True)
                        and self.settings.get('kick_notify',True)):
                    author=str(data.get('author') or data.get('slug') or '').strip()
                    stream_title=str(data.get('title') or '').strip()
                    toast_title=tr('{0}が配信開始').format(author) if author else tr('Kickで配信が始まりました')
                    body=f'{stream_title}\nKick' if stream_title else 'Kick'
                    self.notify_windows(
                        toast_title,
                        body,
                        image_url=self._notify_images(data.get('thumbnail'),data.get('icon')),
                        launch='nicoview://kick/'+data['slug'])
                # Only this streamer changed: update its row instead of
                # re-reading every followed page and reconnecting the watcher.
                self._kick_mark_live(data)
            elif kind=='kick_updated':
                self._apply_kick_stream_update(*data)
            elif kind=='kick_watch_reconnected':
                # Starts during the gap were not pushed: re-read the list once
                # (spaced out so a flapping connection cannot repeat it).
                now=time.time()
                if not self._kick_catchup_due:
                    self._kick_catchup_due=max(now,self._kick_last_catchup_at+self.KICK_CATCHUP_SECONDS)
                if now>=self._kick_catchup_due:self.kick_catch_up()
            elif kind=='kick_catchup':
                self._handle_kick_catch_up(*data)
            elif kind=='kick_offline':
                changed=False
                for s in self.kick_followed:
                    if s.get('slug')==data and s.get('is_live'):
                        s['is_live']=False;changed=True
                if changed:
                    render_followed(self);self.refresh_all_list()
            elif kind=='kick_login_done':
                if data:
                    self.status.set(tr('Kickにログインしました: {0}').format(data)[:200])
                self.kick_refresh_followed()
                self.kick_refresh_gamification()
            elif kind=='kick_gamification':
                self._handle_kick_gamification(*data)
            elif kind=='kick_reward_claimed':
                self._handle_kick_reward_claimed(*data)
            elif kind=='kick_status':
                self.status.set(data[:200])
            elif kind=='kick_player':
                self.kick_player_event(*data)
            elif kind=='game':
                self.game_event(*data)
            elif kind=='kick_play_ready':
                slug,stream,error=data
                self._kick_connecting.discard(slug)
                if error:self.status.set(tr(error)[:300])
                else:self.kick_start_player(stream)
            elif kind=='twitcasting_play_ready':
                user,stream,error=data
                self._twitcasting_connecting.discard(user)
                if error:
                    if '配信していません' in error:
                        self._twitcasting_mark_offline(user)
                    self.status.set(tr(error)[:300])
                else:self.twitcasting_start_player(stream)
            elif kind=='twitcasting_player':
                self.twitcasting_player_event(*data)
            elif kind=='twitcasting_supporting':
                self._handle_twitcasting_supporting(*data)
            elif kind=='twitcasting_live':
                self.twitcasting_handle_live_started(data)
            elif kind=='twitcasting_watch_reconnected':
                self.twitcasting_catch_up(data)
            elif kind=='twitcasting_catchup':
                self._handle_twitcasting_catchup(*data)
            elif kind=='nico_followed_live':
                items,error=data
                self._nico_followed_live_busy=False
                if items is not None and not self.closed and not self.closing:
                    self.nico_followed_live=list(items);self.refresh_all_list()
            elif kind=='push':
                generation,payload=data
                if generation==self.push_generation and generation==session_fingerprint(self.cookies()):self.handle_push(payload)
            elif kind=='push_resolved':
                generation,program=data
                if generation==self.push_generation and generation==session_fingerprint(self.cookies()):
                    self.expire_recording_reservations()
                    self._deliver_push(generation,program)
            elif kind=='push_status':
                generation,state=data
                if generation==self.push_generation:self.handle_push_status(state)
            elif kind=='push_follow':
                generation,cancel,user,result=data
                if generation!=self.push_generation or cancel.is_set():continue
                self.push_follow_results[user]=result
                message=self.follow_result_message(result)
                with self.scheduler.lock:
                    for r in self.scheduler.records:
                        if r['state']=='waiting' and (r.get('notify_user_id')==user or r.get('user_id')==user or r.get('channel_id')==user or r.get('notify_channel_id')==user):r['message']=message
                self.refresh_push_follow_status()
                self.save_state();self.refresh_reservations()
        if time.monotonic()-self.last_saved>=30:
            self.save_state();self.last_saved=time.monotonic()
        self.root.after(100,self.poll)

    def expire_recording_reservations(self,now=None):
        protected={job['schedule_id'] for job in self.jobs.values()
                   if job.get('schedule_id') and (job['controller'].busy or job.get('restart_pending'))}
        expired=self.scheduler.expire_recordings(now=now,protected_ids=protected)
        if expired:
            for record in expired:
                self.execution(record,tr('予約期限切れ'),tr('開始予定から1時間以内に実行できなかったため、予約を自動削除しました。'))
            self.save_state();self.refresh_reservations()
        return expired

    def schedule_tick(self):
        if self.closed or self.closing:return
        now=time.time()
        self.expire_recording_reservations(now)
        generation=self.push_generation
        self.scheduler.retry_push(lambda ident,p,mode:self.events.put(('launch_push',(generation,ident,p,mode))),
                                  preflight=lambda p,mode:self.preflight(p,mode),now=now)
        if self.scheduler.search_due(now) and not getattr(self,'scheduling',False):
            self.scheduling=True;cookies=self.cookies()
            def run():
                catalog=None
                try:
                    from .catalog import Catalog
                    catalog=Catalog(cookies)
                    self.scheduler.anime_live_save=not (self.settings.get('timeshift_auto') and self.settings.get('timeshift_only'))
                    added=self.scheduler.expand_rules(catalog,now)
                    for program in self.scheduler.take_timeshift_found():
                        try:self.timeshift_plan.add(program)
                        except ValueError:pass
                    self.drop_duplicate_comments()
                    if added:self.events.put(('reservations_added',added))
                except Exception:
                    self.scheduler.defer_searches(now)
                finally:
                    if catalog:catalog.close()
                    self.scheduling=False;self.events.put(('schedule_done',None))
            threading.Thread(target=run,daemon=True,name='official-search').start()
        if self.nightly_due(now):self.run_nightly_check(now)
        if (not self.timeshift_busy and not self.nightly_busy and now-self.timeshift_last_run>=300
                and (self.settings.get('timeshift_auto') or self.timeshift_plan.has_explicit_work())):
            self.run_timeshift(now)
        if self._kick_catchup_due and now>=self._kick_catchup_due:self.kick_catch_up()
        if not self._kick_gamification_busy and self.kick_session_store.load():
            # Hourly while playing or while the rewards window is open; the
            # window's 更新 button, opening it and a claim still read at once.
            playing_kick=any(p.running for p in self.kick_players.values())
            rewards_open=bool(self.kick_rewards_window and self.kick_rewards_window.alive)
            if (playing_kick or rewards_open) and now-self._kick_last_gamification_at>=self.KICK_GAMIFICATION_SECONDS:
                self.kick_refresh_gamification()
        self.refresh_login_buttons()
        if self.cookies():
            if (not self._nico_followed_live_busy
                    and now-self._nico_followed_live_last>=self.NICO_FOLLOWED_LIVE_SECONDS):
                self.nico_refresh_followed_live()
        elif self.nico_followed_live:
            self.nico_followed_live=[];self.refresh_all_list()
        self.root.after(1000,self.schedule_tick)

    # --- nightly check (03:00): what was recorded, what was not ------------

    def nightly_state(self):
        saved=self.state.get('timeshift_nightly')
        return saved if isinstance(saved,dict) else {}

    def nightly_checked_at(self):
        at=self.nightly_state().get('at',0)
        return at if isinstance(at,(int,float)) and not isinstance(at,bool) else 0

    def nightly_due(self,now):
        """Once a day after 03:00 Japan time, or at the next start of the app.
        The official search of 03:00 goes first: its programs are planned here."""
        return bool(self.settings.get('timeshift_nightly') and not self.nightly_busy and not self.timeshift_busy
                    and now>=self.nightly_retry_at and self.nightly_checked_at()<next_official_search(now)-86400
                    and not getattr(self,'scheduling',False) and not self.scheduler.search_due(now))

    def nightly_reserve_until(self):
        """The check reserves everything up to the following night's last program."""
        at=self.nightly_checked_at()
        return next_official_search(at)+3*3600 if at and self.settings.get('timeshift_nightly') else 0

    def run_nightly_check(self,now):
        """Delete the reservations no longer needed, fetch what can still be
        fetched of the programs that were not recorded, and plan the coming
        ones from their timeshift."""
        from .i18n import ENGLISH
        from .recording import whole_recording
        from .timeshift import RULE_SOURCES,TimeshiftClient,reconcile,ticket_expired
        cookies=self.cookies()
        if not any(c.get('name')=='user_session' for c in cookies):
            self.nightly_retry_at=now+600;return
        self.nightly_busy=True
        for r in self.scheduler.snapshot():
            # A rule's live recording becomes the fallback of the timeshift
            # (dropped once that is reserved). Known ones, cancelled ones
            # included, stay as they are.
            if (r.get('url') and r['mode'] in ('record','both') and r.get('record_scope','full')=='full' and r['state']=='waiting'
                    and r['start']>now and str(r.get('source') or '').startswith(RULE_SOURCES)
                    and not self.timeshift_plan.get(r['url'].rsplit('/',1)[-1])):
                try:self.timeshift_plan.add(dict(r,explicit=True))
                except ValueError:pass
        # The history keeps the words of the language it was written in.
        words={ENGLISH.get(w,w):w for w in ('開始','完了','中断','エラー','予約期限切れ')}
        executions=[dict(e,status=words.get(e.get('status'),e.get('status'))) for e in self.executions]
        running={j['url'].rsplit('/',1)[-1] for j in self.jobs.values() if j.get('url')}
        known=[lv for lv in self.nightly_state().get('lost',[]) if isinstance(lv,str)]
        recorded,missing=reconcile(self.timeshift_plan.snapshot(),executions,running,set(known),now)
        folder=self.settings['recording_dir'];ffmpeg=self.settings['ffmpeg_path'];tp=self.timeshift_plan
        def run():
            client=None;rescued=[];lost=[];cleaned=[];error=False
            try:
                client=TimeshiftClient(cookies)
                reservations=client.reservations()
                # Reservations made by hand included: the program is on disk
                # in full, or cannot be watched any more.
                for lv,ticket in list(reservations.items()):
                    entry=tp.get(lv)
                    if lv in running or entry and entry['state']=='fetching':continue
                    try:
                        info=client.program(lv)
                        if info['status']!='ENDED':continue
                        expired=ticket_expired(ticket,info,now)
                        if not expired and not whole_recording(folder,lv,info['end']-(info['open'] or info['begin']),ffmpeg):continue
                        client.delete(lv)
                    except Exception:continue  # looked at again tomorrow
                    reservations.pop(lv);cleaned.append(lv)
                    if not entry:continue
                    if entry['state']=='done' or not expired:tp.update(lv,state='done',deleted=True,message='取得完了・予約を削除しました')
                    else:tp.update(lv,state='skipped' if entry['state']=='skipped' else 'failed',deleted=True,message='視聴期限が切れたため予約を削除しました')
                for program in missing[:60]:
                    lv=program['id']
                    if (tp.get(lv) or {}).get('state')=='done':continue
                    try:info=client.program(lv)
                    except Exception:continue  # looked at again tomorrow
                    if info['status']!='ENDED':continue
                    ticket=reservations.get(lv)
                    if ticket and not ticket_expired(ticket,info,now):tp.rescue(program)
                    elif info['free']:tp.rescue(program,no_ticket=True)
                    else:lost.append(program);continue
                    rescued.append(program)
            except Exception:error=True
            finally:
                if client:client.close()
                cookies.clear()
                self.events.put(('nightly_done',(now,recorded,rescued,lost,known,cleaned,error)))
        threading.Thread(target=run,daemon=True,name='nightly-check').start()

    def nightly_finished(self,now,recorded,rescued,lost,known,cleaned,error):
        self.nightly_busy=False
        if error:
            self.nightly_retry_at=time.time()+1800;return
        self.state['timeshift_nightly']={'at':now,'recorded':recorded,'rescued':len(rescued),'missed':len(lost),'cleaned':len(cleaned),
                                         'lost':(known+[p['id'] for p in lost])[-300:]}
        self.timeshift_last_run=0;self.save_state();self.refresh_reservations()
        if rescued or lost:
            names=[tr('録り直し：')+p['title'] for p in rescued]+[tr('録画できず：')+p['title'] for p in lost]
            more='\n'+tr('ほか{0}件').format(len(names)-3) if len(names)>3 else ''
            self.notify_windows(self.nightly_summary(),'\n'.join(names[:3])+more)

    def nightly_summary(self):
        s=self.nightly_state()
        if not s.get('at'):return ''
        return tr('{0} の確認：録画済み {1}件・録り直し {2}件・録画できず {3}件・予約の整理 {4}件').format(
            datetime.fromtimestamp(s['at']).strftime('%m/%d %H:%M'),s.get('recorded',0),s.get('rescued',0),s.get('missed',0),s.get('cleaned',0))

    def run_timeshift(self,now):
        """Every 5 minutes: reserve, fetch and delete timeshifts (design 3.4).

        Network calls run in a thread; fetch jobs start on the UI thread.
        Only reservations this app made are ever deleted.
        """
        self.timeshift_last_run=now
        if self.drop_duplicate_comments():self.save_state()
        cookies=self.cookies()
        if not any(c.get('name')=='user_session' for c in cookies):
            self.timeshift_status=tr('タイムシフト自動予約：ログインが必要です。');return
        self.timeshift_busy=True
        budget=self.settings['reservation_budget'];lead=self.settings['reserve_lead_minutes']*60;until=self.nightly_reserve_until()
        auto=bool(self.settings.get('timeshift_auto'))
        timeshift_only=auto and bool(self.settings.get('timeshift_only'))
        def run():
            from .timeshift import FETCH_DELAY,CHECK_SECONDS,FREE_LIMIT,TimeshiftClient,TimeshiftError,plan
            client=None;status=''
            try:
                client=TimeshiftClient(cookies)
                reservations=client.reservations()
                self.timeshift_plan.prune(now)
                tp=self.timeshift_plan
                # Anime candidates wait for the auto switch; timeshift rules and
                # reservations the user made explicitly always run.
                entries=[e for e in tp.snapshot() if auto or e['explicit'] or e['reserved_by_app']]
                for action,lv in plan(entries,reservations,budget,now,lead,until=until):
                    entry=tp.get(lv)
                    if not entry:continue
                    try:
                        if action=='inspect':
                            info=client.program(lv)
                            values={k:info[k] for k in ('deadline','end','publication_end') if info[k]}
                            if info['begin']:values['start']=info['begin']
                            if entry['state']=='reserved' and info['status']=='ENDED':
                                values.update(state='ready',next_at=now+FETCH_DELAY,message='放送終了・取得待ち')
                            else:values['next_at']=now+CHECK_SECONDS
                            tp.update(lv,**values)
                        elif action=='reserve':
                            client.reserve(lv)
                            tp.update(lv,state='reserved',reserved_by_app=True,deleted=False,next_at=0,message='タイムシフト予約済み（アプリ）')
                        elif action=='adopt':
                            tp.update(lv,state='reserved',reserved_by_app=False,next_at=0,message='タイムシフト予約済み（手動）')
                        elif action=='skip':
                            live_backup=not entry['explicit'] and not timeshift_only
                            tp.update(lv,state='skipped',message='予約期限を過ぎました（生放送の保存のみ）' if live_backup else '予約期限を過ぎました')
                            # Only news: a stale candidate (the switch was off,
                            # the app was closed) is skipped quietly.
                            if not live_backup and now-entry['deadline']<3600:
                                self.events.put(('timeshift_notice',(tr('タイムシフト予約できませんでした'),entry['title']+'\n'+tr('予約期限を過ぎました。'))))
                        elif action=='forget':
                            if entry['state'] in ('done','skipped','failed'):tp.update(lv,deleted=True)
                            else:tp.update(lv,state='skipped',reserved_by_app=False,message='タイムシフト予約が削除されていました')
                        elif action=='fetch':
                            tp.update(lv,state='fetching',message='取得を開始しています')
                            self.events.put(('timeshift_fetch',lv))
                        elif action=='expire':tp.update(lv,state='failed',message='視聴期限が切れたため取得できませんでした')
                        elif action=='delete':
                            client.delete(lv)
                            tp.update(lv,deleted=True,message=('取得完了・予約を削除しました' if entry['state']=='done' else '予約を削除しました'))
                    except TimeshiftError as exc:
                        text=str(exc)
                        if action=='reserve' and '時期' in text:
                            tp.update(lv,state='skipped',message=text)
                            self.events.put(('timeshift_notice',(tr('タイムシフト予約できませんでした'),entry['title']+'\n'+tr(text))))
                        else:tp.update(lv,next_at=now+CHECK_SECONDS,message=text)
                    except Exception:
                        tp.update(lv,next_at=now+CHECK_SECONDS,message='通信に失敗しました。5分後に再試行します。')
                reservations=client.reservations()
                mine=len(self.timeshift_plan.app_reserved()&set(reservations))
                status=tr('タイムシフト予約 {0}/{1}（うちアプリ {2}）').format(len(reservations),FREE_LIMIT,mine)
            except TimeshiftError as exc:status=tr('タイムシフト自動予約：')+tr(str(exc))
            except Exception:status=tr('タイムシフト自動予約：通信に失敗しました。5分後に再試行します。')
            finally:
                if client:client.close()
                cookies.clear()
                self.timeshift_busy=False
                self.events.put(('timeshift_done',status))
        threading.Thread(target=run,daemon=True,name='timeshift-plan').start()

    def timeshift_fetch(self,lv):
        entry=self.timeshift_plan.get(lv)
        if not entry or entry['state']!='fetching' or self.closed or self.closing:return
        program={'url':entry['url'],'id':lv,'title':entry['title'],'thumbnail':entry['thumbnail'],
                 'channel_id':entry['channel_id'],'work_title':entry['work_title'],'episode':entry['episode'],
                 'source':entry['source'] or tr('タイムシフト自動取得')}
        if not self.launch(program,'record',record_scope=entry['record_scope'],timeshift_id=lv):
            self.timeshift_job_finished({'timeshift_id':lv,'completed':False,'state':self.status.get()})

    def timeshift_job_finished(self,job):
        from .timeshift import MAX_ATTEMPTS,RETRY_SECONDS
        lv=job['timeshift_id'];entry=self.timeshift_plan.get(lv)
        if not entry:return
        if job.get('completed'):
            self.timeshift_plan.update(lv,state='done',path=job.get('recording_path',''),message='取得完了')
        else:
            attempts=entry['attempts']+1
            if attempts>=MAX_ATTEMPTS:
                self.timeshift_plan.update(lv,state='failed',attempts=attempts,message='取得に失敗しました（3回）。右クリックで再実行できます')
                self.notify_windows(tr('タイムシフトの取得に失敗しました'),f"{entry['title']}\n{tr('3回試しましたが取得できませんでした。予約は残してあります。「予約と履歴」の「タイムシフト」で右クリックすると再実行できます。')}")
            else:
                self.timeshift_plan.update(lv,state='ready',attempts=attempts,next_at=time.time()+RETRY_SECONDS,
                                           message=f'取得に失敗しました。30分後に再試行します（{attempts}/{MAX_ATTEMPTS}）')
        self.save_state();self.refresh_reservations()

    def maybe_notify_live_started(self,generation,program):
        """Toast a stream start received via WebPush (never by polling).

        The program thumbnail needs one program-page fetch; do it in a
        thread so reservation launching is not delayed, and fall back to
        the broadcaster icon carried by the push itself.
        """
        category=category_for_program(program)
        if not category or self.closed or self.closing:return
        if generation!=self.push_generation:return
        if not self.settings.get('windows_notifications',True):return
        if not self.settings.get(CATEGORY_SETTINGS[category],True):return
        if not self.live_start_tracker.claim(program.get('id')):return
        cookies=copy.deepcopy(self.cookies())
        if program.get('thumbnail') or not cookies:
            self.toast_live_started(program);return
        def resolve():
            catalog=None;enriched=dict(program)
            try:
                from .catalog import Catalog
                catalog=Catalog(cookies)
                info=catalog.program(program['url'])
                for k in ('title','author','thumbnail','icon'):
                    if info.get(k):enriched[k]=info[k]
                # Right after a start the live screenshot can still be an
                # all-black frame (about 1.7 KB); show the broadcaster icon then.
                shot=enriched.get('thumbnail','')
                if shot and 'screenshot' in shot:
                    from .catalog import thumbnail_bytes
                    data=thumbnail_bytes(shot)
                    if not data or len(data)<3000:enriched.pop('thumbnail',None)
            except Exception:pass
            finally:
                # A close() failure must not swallow the toast event; the
                # program ID is already claimed in the tracker.
                try:
                    if catalog:catalog.close()
                except Exception:pass
                cookies.clear()
                self.events.put(('push_live_toast',(generation,enriched)))
        threading.Thread(target=resolve,daemon=True,name='push-live-toast').start()

    def toast_live_started(self,program):
        titles={'official':tr('公式番組が始まりました'),
                'channels':tr('チャンネルの配信が始まりました'),
                'users':tr('ユーザーが配信を始めました')}
        category=category_for_program(program)
        title=str(program.get('title') or program.get('id') or '')
        author=str(program.get('author') or '').strip()
        if category=='users':
            toast_title=tr('{0}が配信開始').format(author) if author else titles['users']
            body=f"{title}\n{tr('ニコ生')}" if title else tr('ニコ生')
        else:
            toast_title=titles.get(category,tr('配信が始まりました'))
            body=f'{title}\n{author}' if author and author not in title else title
        lv=nico_program_id(program.get('id')) or nico_program_id(program.get('url'))
        self.notify_windows(toast_title,body,
                            image_url=self._notify_images(program.get('thumbnail'),program.get('icon')),
                            launch=('nicoview://nico/'+lv) if lv else None)

    def nico_play_program(self,lv):
        """Play a Niconico program from a toast click (nicoview://nico/lv…)."""
        lv=nico_program_id(lv)
        if not lv or self.closed or self.closing:return
        url='https://live.nicovideo.jp/watch/'+lv
        if any(j.get('url')==url and j['controller'].busy and j.get('mode') in ('play','both') for j in self.jobs.values()):
            self.status.set(tr('この番組は再生中です。'));return
        self.launch({'url':url},'play')

    def ensure_webpush(self):
        if self.closed or self.closing:return
        cookies=self.cookies()
        generation=session_fingerprint(cookies)
        if generation!=self.push_generation:
            self.push_follow_cancel.set()
            if self.webpush:self.webpush.stop()
            self.webpush=None;self.push_ready=False;self.push_generation=generation
            with self.scheduler.lock:
                for r in self.scheduler.records:
                    if r['id'] in self.scheduler.pending_push and r['state']=='queued':r['state']='waiting'
            self.push_attempted.clear();self.scheduler.pending_push.clear()
            self.push_follow_results.clear();self.push_follow_status.set('')
            # A different account must not inherit the previous account's
            # already-toasted program IDs.
            self.live_start_tracker.reset()
        if not generation:
            self.push_status.set(tr('プッシュ通知: ログインが必要です。'))
            return
        if self.webpush:
            if self.push_ready:self.start_push_follows(cookies)
            return
        # Never call cookies()/Tk variables from the socket thread.
        snapshot=copy.deepcopy(cookies)
        self.webpush=WebPushClient(lambda:snapshot,
            lambda payload:self.events.put(('push',(generation,payload))),
            storage_path=self.store.directory/'push-session.json',
            on_status=lambda state:self.events.put(('push_status',(generation,state))))
        if self.force_push_registration:
            self.webpush.registered_for='';self.force_push_registration=False
        self.webpush.start()

    def retry_push_setup(self):
        self.push_follow_cancel.set()
        self.push_attempted.clear();self.push_follow_results.clear()
        self.push_reset_requested=True
        if not (self.webpush and self.push_ready):
            if self.webpush:self.webpush.stop()
            self.webpush=None;self.push_ready=False;self.force_push_registration=True
        self.ensure_webpush()

    def handle_push_status(self,state):
        labels={
            'connecting':tr('プッシュ通知: 接続しています…'),
            'registering':tr('プッシュ通知: 受信先を登録しています…'),
            'ready':tr('プッシュ通知: 接続済み・通知待ち'),
            'received':tr('プッシュ通知: 通知を受信しました。'),
            'disconnected':tr('プッシュ通知: 切断・再接続を待っています。'),
            'login_required':tr('プッシュ通知: ログインが必要です。'),
            'registration_failed':tr('プッシュ通知: 受信先の登録に失敗しました。再試行ボタンでやり直せます。'),
            'rate_limited':tr('プッシュ通知: 接続先から制限されました。自動登録を停止しました。'),
            'decode_failed':tr('プッシュ通知: 読み取れない通知を受信しました。'),
            'storage_failed':tr('プッシュ通知: 登録情報を保存できませんでした。'),
        }
        kind=state.get('state')
        if kind=='ready':self.push_ready=True
        elif kind in ('connecting','disconnected','login_required','registration_failed','rate_limited'):self.push_ready=False
        message=labels.get(kind,tr('プッシュ通知: 状態を確認してください。'))
        if isinstance(state.get('http_status'),int):message+=f" [HTTP {state['http_status']}]"
        self.push_status.set(message)

    @staticmethod
    def follow_result_message(result):
        if result['ok']:return tr('プッシュ通知待ち')
        labels={
            'follow_deferred':'通知用フォローは保留中です。原因を確認して再試行してください。',
            'rate_limited':'通知用フォロー: アクセス制限のため追加登録を停止しました。',
            'login_required':'通知用フォロー: ログインを確認して再試行してください。',
            'access_denied':'通知用フォロー: アクセスが拒否されたため追加登録を停止しました。',
            'network_error':'通知用フォロー: 通信に失敗したため追加登録を停止しました。',
            'follow_button_not_found':'通知用フォロー: フォローボタンを読み取れません。',
        }
        text=labels.get(result.get('state')) or labels.get(result.get('reason'))
        message=tr(text or '通知用フォローの登録に失敗しました。再試行してください。')
        stages={'channel_page':'チャンネルページ取得','channel_status':'チャンネルのフォロー状態確認',
                'channel_follow':'チャンネルのフォロー登録','user_follow':'ユーザーのフォロー登録'}
        if result.get('stage') in stages:message+=' ('+tr(stages[result['stage']])+')'
        if isinstance(result.get('http_status'),int):message+=f" [HTTP {result['http_status']}]"
        if isinstance(result.get('api_status'),int):message+=f" [API {result['api_status']}]"
        return message

    def refresh_push_follow_status(self):
        results=list(self.push_follow_results.values())
        if any(r.get('stop_batch') for r in results):
            message=tr('通知用フォロー: 追加登録を停止しました。予約一覧で理由を確認して再試行してください。')
        elif any(not r['ok'] and r.get('state')!='follow_deferred' for r in results):
            message=tr('通知用フォロー: 一部の登録に失敗しました。予約一覧で理由を確認してください。')
        elif any(r.get('state')=='follow_deferred' for r in results):
            message=tr('通知用フォローは保留中です。原因を確認して再試行してください。')
        else:message=tr('通知用フォロー: 登録済み') if results else ''
        self.push_follow_status.set(message)

    def start_push_follows(self,cookies):
        if self.push_setup_thread and self.push_setup_thread.is_alive():return
        generation=session_fingerprint(cookies)
        records=[r for r in self.scheduler.snapshot() if r['state']=='waiting']
        user_targets={r.get('notify_user_id') or r.get('user_id') for r in records}
        user_targets={('user', u) for u in user_targets if u and u.isascii() and u.isdigit() and (generation,u) not in self.push_attempted}
        channel_targets={r.get('notify_channel_id') or r.get('channel_id') for r in records if (r.get('notify_channel_id') or r.get('channel_id'))}
        channel_targets={('channel', ch) for ch in channel_targets if ch and (ch.startswith('ch') or ch.isdigit()) and (generation,ch) not in self.push_attempted}
        targets=user_targets | channel_targets
        if not targets:return
        snapshot=copy.deepcopy(cookies)
        reset=self.push_reset_requested;self.push_reset_requested=False
        cancel=threading.Event();self.push_follow_cancel=cancel
        self.push_attempted.update((generation,t[1]) for t in targets)
        self.push_follow_status.set(tr('通知用フォロー: 登録を確認しています…'))
        def work():
            if reset:self.follow_subscriptions.reset_failures()
            for target_type,target_id in sorted(targets):
                if self.stop_event.is_set() or cancel.is_set() or generation!=self.push_generation:break
                result=self.follow_subscriptions.follow(target_id,snapshot,target_type=target_type,cancel=cancel)
                if cancel.is_set() or generation!=self.push_generation:break
                self.events.put(('push_follow',(generation,cancel,target_id,result)))
                # The subscription store returns cached successes or distinct deferred
                # results after a batch refusal, without further network requests.
                if not result.get('cached') and result.get('state')!='follow_deferred' and cancel.wait(1):break
        self.push_setup_thread=threading.Thread(target=work,daemon=True,name='push-follow-setup')
        self.push_setup_thread.start()

    def handle_push(self,payload):
        program=parse_notification(payload)
        if not program:return
        self.expire_recording_reservations()
        generation=self.push_generation
        if (not program.get('user_id') and not program.get('channel_id')
                and any(r['state']=='waiting' and (r.get('user_id') or r.get('channel_id')) for r in self.scheduler.snapshot())):
            cookies=copy.deepcopy(self.cookies())
            if cookies:
                def resolve():
                    catalog=None;enriched=dict(program)
                    try:
                        from .catalog import Catalog
                        catalog=Catalog(cookies)
                        info=catalog.program(program['url'])
                        for k in ('user_id','channel_id','title','author','thumbnail'):
                            if info.get(k) and not enriched.get(k):enriched[k]=info[k]
                    except Exception:pass
                    finally:
                        # A close() failure must not swallow the delivery;
                        # reservations launch from this event.
                        try:
                            if catalog:catalog.close()
                        except Exception:pass
                        self.events.put(('push_resolved',(generation,enriched)))
                threading.Thread(target=resolve,daemon=True,name='push-resolve').start()
                return
        self._deliver_push(generation,program)

    def nico_refresh_followed_live(self):
        """Read the followed Niconico users on air (off-thread) for the 全部 tab."""
        if self.closed or self.closing or self._nico_followed_live_busy:return
        cookies=self.cookies()
        if not cookies:
            if self.nico_followed_live:
                self.nico_followed_live=[];self.refresh_all_list()
            return
        self._nico_followed_live_busy=True;self._nico_followed_live_last=time.time()
        def work():
            catalog=None
            try:
                from .catalog import Catalog
                catalog=Catalog(cookies)
                self.events.put(('nico_followed_live',(catalog.following_live_users(),'')))
            except Exception as exc:
                self.events.put(('nico_followed_live',(None,str(exc))))
            finally:
                if catalog:catalog.close()
        threading.Thread(target=work,daemon=True,name='nico-followed-live').start()

    def _nico_live_item(self,ident):
        for p in self.nico_followed_live:
            if ident in (str(p.get('id') or ''),str(p.get('url') or '')):return dict(p)
        if ident.startswith('lv'):return {'url':f'https://live.nicovideo.jp/watch/{ident}'}
        return {'url':ident}

    def _deliver_push(self,generation,program):
        if isinstance(program,dict) and program.get('provider')=='user' and program.get('id'):
            self.nico_followed_live=[p for p in self.nico_followed_live if p.get('id')!=program['id']]
            self.nico_followed_live.insert(0,dict(program));self.refresh_all_list()
        self.scheduler.notify_live(program,
            lambda ident,p,mode:self.events.put(('launch_push',(generation,ident,p,mode))),
            preflight=lambda p,mode:self.preflight(p,mode))
        self.maybe_notify_live_started(generation,program)
        self.save_state();self.refresh_reservations()

    # --- Kick -------------------------------------------------------
    def refresh_all_list(self):
        tree=getattr(self,'all_tree',None)
        if not tree:return
        try:
            tree.delete(*tree.get_children())
            for ident,job in self.jobs.items():
                tree.insert('','end',iid='nico:'+ident,values=(
                    tr('ニコ生'),(job.get('program') or {}).get('author',''),
                    job['title'],tr(job['state'])))
            active_nico={str(job.get('url') or '') for job in self.jobs.values()}
            active_nico|={str((job.get('program') or {}).get('url') or '') for job in self.jobs.values()}
            active_nico|={str((job.get('program') or {}).get('id') or '') for job in self.jobs.values()}
            active_nico.discard('')
            for p in self.nico_followed_live:
                lv=str(p.get('id') or '')
                url=str(p.get('url') or (f'https://live.nicovideo.jp/watch/{lv}' if lv else ''))
                if not (lv or url) or lv in active_nico or url in active_nico:continue
                tree.insert('','end',iid='nico-live:'+(lv or url),values=(
                    tr('ニコ生'),p.get('author',''),p.get('title',''),tr('配信中')))
            active_kick=set()
            for slug,player in list(self.kick_players.items()):
                if player.running:
                    active_kick.add(slug)
                    state=tr(kick_state_label(player.state))
                    if not getattr(player,'comments_visible',True):state+='（'+tr('コメント非表示')+'）'
                    tree.insert('','end',iid='kickplay:'+slug,values=(
                        'Kick',player.stream.get('author',''),
                        kick_stream_title(player.stream),state))
            active_tc=set()
            for user,player in list(self.twitcasting_players.items()):
                if player.running:
                    active_tc.add(user.casefold())
                    state=tr(twitcasting_state_label(player.state))
                    if not getattr(player,'comments_visible',True):state+='（'+tr('コメント非表示')+'）'
                    tree.insert('','end',iid='twitcasting:'+user,values=(
                        tr('ツイキャス'),player.stream.get('author',user),
                        player.stream.get('title',''),state))
            for stream in self.kick_followed:
                if stream.get('is_live') and stream['slug'] not in active_kick:
                    tree.insert('','end',iid='kick:'+stream['slug'],values=(
                        'Kick',stream.get('author',''),kick_stream_title(stream),
                        tr('配信中')))
            for entry in self.twitcasting_supporting:
                tc_user=entry.get('user','')
                if entry.get('is_live') and tc_user and tc_user.casefold() not in active_tc:
                    tree.insert('','end',iid='twitcasting-live:'+tc_user,values=(
                        tr('ツイキャス'),entry.get('author') or tc_user,
                        entry.get('title',''),tr('配信中')))
            reapply_tree_sort(tree)
        except tk.TclError:
            pass

    def _all_double_click(self,event):
        selection=self.all_tree.selection()
        if not selection:return
        iid=selection[0]
        if iid.startswith('kick:'):
            self.kick_play_slug(iid[5:])
        elif iid.startswith('kickplay:'):
            slug=iid[9:]
            self.platform_book.select(2)
            if self.kick_panel and self.kick_panel.tree.exists(slug):
                self.kick_panel.tree.selection_set(slug)
        elif iid.startswith('twitcasting-live:'):
            self.twitcasting_play_user(iid[len('twitcasting-live:'):])
        elif iid.startswith('twitcasting:'):
            user=iid[len('twitcasting:'):]
            self.platform_book.select(3)
            if self.twitcasting_panel and self.twitcasting_panel.tree.exists(user):
                self.twitcasting_panel.tree.selection_set(user)
        elif iid.startswith('nico-live:'):
            self.launch(self._nico_live_item(iid[len('nico-live:'):]),'play')
        elif iid.startswith('nico:'):
            ident=iid[5:]
            self.platform_book.select(1)
            if self.tree.exists(ident):self.tree.selection_set(ident)

    def _all_context(self,event):
        row=self.all_tree.identify_row(event.y)
        if not row:return
        self.all_tree.selection_set(row);self.all_tree.focus(row)
        menu=tk.Menu(self.all_tree,tearoff=False)
        if row.startswith('kick:'):
            slug=row[5:]
            menu.add_command(label=tr('▶ 再生'),command=lambda s=slug:self.kick_play_slug(s))
            menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda s=slug:webbrowser.open('https://kick.com/'+s))
        elif row.startswith('kickplay:'):
            slug=row[9:]
            player=self.kick_players.get(slug)
            menu.add_command(label=tr('コメントを隠す') if not player or getattr(player,'comments_visible',True) else tr('コメントを表示'),command=lambda s=slug:self.kick_toggle_stream_comments(s))
            menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda s=slug:webbrowser.open('https://kick.com/'+s))
            menu.add_separator()
            menu.add_command(label=tr('停止'),command=lambda s=slug:self.kick_stop(s))
        elif row.startswith('twitcasting-live:'):
            user=row[len('twitcasting-live:'):]
            menu.add_command(label=tr('▶ 再生'),command=lambda u=user:self.twitcasting_play_user(u))
            menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda u=user:webbrowser.open('https://twitcasting.tv/'+u))
        elif row.startswith('twitcasting:'):
            user=row[len('twitcasting:'):]
            player=self.twitcasting_players.get(user)
            menu.add_command(label=tr('コメントを隠す') if not player or getattr(player,'comments_visible',True) else tr('コメントを表示'),command=lambda u=user:self.twitcasting_toggle_comments(u))
            menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda u=user:webbrowser.open('https://twitcasting.tv/'+u))
            menu.add_separator()
            menu.add_command(label=tr('停止'),command=lambda u=user:self.twitcasting_stop(u))
        elif row.startswith('nico-live:'):
            item=self._nico_live_item(row[len('nico-live:'):])
            menu.add_command(label=tr('▶ 再生'),command=lambda i=item:self.launch(dict(i),'play'))
            menu.add_command(label=tr('録画'),command=lambda i=item:self.launch(dict(i),'record'))
            menu.add_command(label=tr('再生＋録画'),command=lambda i=item:self.launch(dict(i),'both'))
            url=web_url_for_item(item)
            if url:
                menu.add_separator()
                menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda u=url:webbrowser.open(u))
        elif row.startswith('nico:'):
            ident=row[5:];job=self.jobs.get(ident)
            url=web_url_for_item(job.get('program',{})) if job else ''
            if not url and job:url=web_url_for_item({'url':job.get('url','')})
            if url:
                menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda u=url:webbrowser.open(u))
                menu.add_separator()
            if job:
                menu.add_command(label=tr('選択した番組を停止'),command=lambda j=job:self.stop_job(j))
        try:menu.tk_popup(event.x_root,event.y_root)
        finally:menu.grab_release()

    # --- TwitCasting --------------------------------------------------
    def twitcasting_play_user(self,user):
        user=parse_twitcasting_user(user)
        if not user:
            self.status.set(tr('ツイキャスの配信者名またはURLを確認してください。'));return
        self.twitcasting_running()
        user_key=user.casefold()
        connecting=any(u.casefold()==user_key for u in self._twitcasting_connecting)
        playing=any(u.casefold()==user_key and p.running for u,p in self.twitcasting_players.items())
        if connecting or playing:
            self.status.set(tr('このツイキャス配信は再生中です。'));return
        player_path=self.settings.get('player_path','')
        svp_want=bool(self.settings.get('twitcasting_svp_enabled',False))
        svp_path=self.settings.get('svp_player_path','') or svp.find_player()
        if not (player_path and Path(player_path).is_file()) and not (svp_want and svp_path and Path(svp_path).is_file()):
            self.status.set(tr('設定から mpv の場所を指定してください。'));return
        self._twitcasting_connecting.add(user)
        self.status.set(tr('ツイキャスの配信に接続しています…'))
        preferred_quality=self.settings.get('twitcasting_quality','high')
        def work():
            try:
                stream=TwitCastingClient().fetch_stream(user,preferred_quality=preferred_quality)
                self.events.put(('twitcasting_play_ready',(user,stream,'')))
            except TwitCastingError as exc:
                self.events.put(('twitcasting_play_ready',(user,None,str(exc))))
            except Exception:
                self.events.put(('twitcasting_play_ready',(user,None,'ツイキャスの配信に接続できませんでした。')))
        threading.Thread(target=work,daemon=True,name='twitcasting-play').start()

    def twitcasting_start_player(self,stream):
        self.twitcasting_running()
        user=stream['user']
        existing=self.twitcasting_players.get(user)
        if existing and existing.running:
            self.status.set(tr('このツイキャス配信は再生中です。'));return
        holder=[]
        def on_event(kind,data=None):
            if holder:self.events.put(('twitcasting_player',(user,holder[0],kind,data)))
        svp_in_use=(any(j['controller'].busy and j['settings'].get('svp_enabled') for j in self.jobs.values())
                    or any(p.running and getattr(p,'use_svp',False) for p in self.twitcasting_players.values()))
        use_svp=bool(self.settings.get('twitcasting_svp_enabled',False) and not svp_in_use)
        if use_svp and os.name=='nt':
            try:start_svp_manager(self.settings.get('kick_svp_manager_path',''))
            except KickError:pass
        player=TwitCastingPlayer(stream,self.settings.get('player_path',''),
                                 self.settings,on_event=on_event,use_svp=use_svp)
        holder.append(player)
        self.twitcasting_players[user]=player
        player.start()
        if self.twitcasting_panel:self.twitcasting_panel.refresh()
        self.status.set(tr('ツイキャスの再生を開始しました: {0}').format(stream.get('author',user))[:300])
        # No toast for a playback start (same for Niconico and Kick).
        self.update_sleep();self.refresh_all_list()

    TWITCASTING_PLAYER_MESSAGES={
        'reconnecting':'ツイキャスの再生が止まったため再接続しています: {0}',
        'recovered':'ツイキャスの配信に再接続しました: {0}',
        'ended':'ツイキャスの配信が終了しました: {0}',
        'closed':'ツイキャスの再生を停止しました: {0}'}

    def twitcasting_player_event(self,user,player,kind,data=None):
        if self.twitcasting_players.get(user) is not player:return
        author=player.stream.get('author',user)
        if kind=='failed':
            self.status.set(tr(data or 'ツイキャスの再生に失敗しました。')[:300])
        elif kind in self.TWITCASTING_PLAYER_MESSAGES:
            self.status.set(tr(self.TWITCASTING_PLAYER_MESSAGES[kind]).format(author)[:300])
        if kind in ('ended','failed','closed'):
            self.twitcasting_players.pop(user,None);player.stop()
        if kind=='ended':
            self._twitcasting_mark_offline(user)
        if self.twitcasting_panel:self.twitcasting_panel.refresh()
        self.update_sleep();self.refresh_all_list()

    def _twitcasting_mark_offline(self,user):
        key=str(user or '').casefold()
        changed=False
        for entry in self.twitcasting_supporting:
            if str(entry.get('user','')).casefold()==key and entry.get('is_live'):
                entry['is_live']=False;changed=True
        if changed:self.refresh_all_list()

    def twitcasting_running(self):
        """Playing TwitCasting streams as (user, stream); ended are cleaned up."""
        ended=[user for user,player in self.twitcasting_players.items() if not player.running]
        for user in ended:self.twitcasting_players.pop(user).stop()
        if ended:
            self.update_sleep();self.refresh_all_list()
        return [(user,dict(player.stream,state=player.state,comments_visible=getattr(player,'comments_visible',True),
                           volume=getattr(player,'volume',100),muted=getattr(player,'muted',False)))
                for user,player in self.twitcasting_players.items()]

    def twitcasting_set_volume(self,user,volume):
        player=self.twitcasting_players.get(user)
        if player and player.running:player.set_volume(volume)

    def twitcasting_set_mute(self,user,muted):
        player=self.twitcasting_players.get(user)
        if player and player.running:player.set_mute(muted)

    def twitcasting_toggle_comments(self,user):
        player=self.twitcasting_players.get(user)
        if not player or not player.running:
            self.status.set(tr('コメントを切り替える配信を「再生中」から選んでください。'));return
        if not self.settings.get('twitcasting_comments_enabled',True) or not self.settings.get('enabled',True):
            self.status.set(tr('コメント表示がオフになっています。'));return
        player.toggle_comments()
        author=player.stream.get('author',user)
        self.status.set((tr('コメントを表示しました: {0}') if player.comments_visible else tr('コメントを隠しました: {0}')).format(author))
        if self.twitcasting_panel:self.twitcasting_panel.refresh()
        self.refresh_all_list()

    def twitcasting_stop(self,user):
        player=self.twitcasting_players.pop(user,None)
        if not player:return
        player.stop()
        self.status.set(tr('ツイキャスの再生を停止しました: {0}').format(player.stream.get('author',user)))
        if self.twitcasting_panel:self.twitcasting_panel.refresh()
        self.update_sleep();self.refresh_all_list()

    def _twitcasting_login(self):
        login=TwitCastingTokenStore(self.store.directory/'twitcasting-token.dat').load()
        if login and login.get('expires_at',0)<=time.time():return {}
        return login

    def _twitcasting_notify_status(self,text):
        if self.twitcasting_panel is not None:
            try:self.twitcasting_panel.notify_status.set(text)
            except Exception:pass

    def twitcasting_stop_notifications(self):
        self._twitcasting_notify_generation+=1
        if self.twitcasting_watcher:
            self.twitcasting_watcher.stop();self.twitcasting_watcher=None
        self.twitcasting_supporting=[]
        self._twitcasting_notify_status(tr(
            '配信開始通知: ログインすると、サポート中の配信開始を通知します。'))
        self.refresh_all_list()

    def twitcasting_refresh_notifications(self,manual=False):
        """Read the supporting list once and (re)start the Realtime watcher.

        Called at startup, after login, on the tab's refresh button and
        when settings change -- never on a timer.
        """
        if self.closed or self.closing:return
        if (not self.settings.get('twitcasting_notify',True)
                and not self.settings.get('twitcasting_follow_auto_start')):
            # Auto-start users are watched even with notifications off.
            self.twitcasting_stop_notifications()
            self._twitcasting_notify_status(tr('配信開始通知は設定でオフになっています。'))
            return
        login=self._twitcasting_login()
        if not login:
            self.twitcasting_stop_notifications()
            if manual:self.status.set(tr('ツイキャスにログインしてください。'))
            return
        self._twitcasting_notify_generation+=1
        generation=self._twitcasting_notify_generation
        self._twitcasting_notify_status(tr('配信開始通知: サポート中の一覧を取得しています…'))
        token=login['access_token'];user_id=login.get('user_id','')
        expires_at=login.get('expires_at',0)
        token_store=TwitCastingTokenStore(self.store.directory/'twitcasting-token.dat')
        def work():
            try:
                client=TwitCastingApiClient(access_token=token)
                uid=user_id
                if not uid:
                    verified,_=client.verify_credentials()
                    uid=verified.get('user_id','')
                    if uid:
                        try:
                            token_store.save(token,expires_at,user_id=uid,
                                             screen_id=verified.get('screen_id',''),
                                             name=verified.get('name',''))
                        except Exception:pass
                users,_remaining=client.supporting(uid)
                self.events.put(('twitcasting_supporting',(generation,users,'')))
            except TwitCastingError as exc:
                self.events.put(('twitcasting_supporting',(generation,None,str(exc))))
            except Exception:
                self.events.put(('twitcasting_supporting',(generation,None,'サポート中の一覧を取得できませんでした。')))
        threading.Thread(target=work,daemon=True,name='twitcasting-supporting').start()

    def _handle_twitcasting_supporting(self,generation,users,error):
        if generation!=self._twitcasting_notify_generation or self.closed or self.closing:return
        if error or users is None:
            self._twitcasting_notify_status(tr(error or 'サポート中の一覧を取得できませんでした。')[:200])
            self.status.set(tr(error or 'サポート中の一覧を取得できませんでした。')[:200]);return
        self.twitcasting_supporting=list(users)
        self.refresh_all_list()
        if self.twitcasting_watcher:
            self.twitcasting_watcher.stop();self.twitcasting_watcher=None
        login=self._twitcasting_login()
        if not login:return
        self.twitcasting_watcher=TwitCastingLiveWatcher(
            login['access_token'],self.twitcasting_supporting,
            lambda row:self.events.put(('twitcasting_live',row)),
            on_reconnect=lambda since:self.events.put(('twitcasting_watch_reconnected',since)))
        self.twitcasting_watcher.start()
        self._twitcasting_notify_status(tr(
            '配信開始通知: サポート中{0}人の配信開始を待っています。').format(len(users)))

    def twitcasting_toggle_auto_start(self,user):
        user=parse_twitcasting_user(user)
        if not user:return
        auto=set(self.settings.get('twitcasting_follow_auto_start',[]))
        key=user.casefold()
        if key in auto:auto.discard(key)
        else:auto.add(key)
        values=dict(self.settings);values['twitcasting_follow_auto_start']=sorted(auto)
        had_watcher=self.twitcasting_watcher is not None
        self.settings=self.store.save_settings(values)
        # The watcher runs when notifications are on or someone is set to
        # auto-start: start it when this toggle made it needed, and close it
        # when the last auto-start user was removed with notifications off.
        if not had_watcher and auto:self.twitcasting_refresh_notifications()
        elif had_watcher and not auto and not self.settings.get('twitcasting_notify',True):
            self.twitcasting_refresh_notifications()

    def twitcasting_handle_live_started(self,row):
        if self.closed or self.closing:return
        user=parse_twitcasting_user(row.get('user',''))
        row_uid=str(row.get('user_id') or '')
        if not user and row_uid:
            matched=next((e for e in self.twitcasting_supporting if e.get('user_id')==row_uid and e.get('user')),None)
            if matched:
                user=parse_twitcasting_user(matched.get('user',''))
                if not row.get('author') and matched.get('author'):
                    row=dict(row,author=matched['author'])
        if not user:return
        user_key=user.casefold()
        notify=bool(self.settings.get('twitcasting_notify',True))
        auto_start=user_key in {str(u).casefold() for u in self.settings.get('twitcasting_follow_auto_start',[]) or []}
        if not notify and not auto_start:return
        changed=False
        matched_icon=''
        for entry in self.twitcasting_supporting:
            if ((row_uid and entry.get('user_id')==row_uid)
                    or (entry.get('user') and entry['user'].casefold()==user_key)):
                if entry.get('icon'):
                    matched_icon=entry['icon']
                if not entry.get('is_live'):
                    entry['is_live']=True;changed=True
                if row.get('title') and entry.get('title')!=row['title']:
                    entry['title']=row['title'];changed=True
                if row.get('author') and not entry.get('author'):
                    entry['author']=row['author'];changed=True
        if changed:self.refresh_all_list()
        live_key=(f"twitcasting:{row['movie_id']}" if row.get('movie_id')
                  else f"twitcasting:{user}:{int(time.time()//600)}:{row.get('title','')}")
        if not self.twitcasting_tracker.claim(live_key):return
        if auto_start:
            # Push received: start playback right away (already-playing
            # streams are ignored by twitcasting_play_user).
            self.twitcasting_play_user(user)
        if not notify or not self.settings.get('windows_notifications',True):return
        author=str(row.get('author') or user or '').strip()
        stream_title=str(row.get('title') or '').strip()
        toast_title=tr('{0}が配信開始').format(author) if author else tr('ツイキャスで配信が始まりました')
        body=f"{stream_title}\n{tr('ツイキャス')}" if stream_title else tr('ツイキャス')
        self.notify_windows(
            toast_title,
            body,
            image_url=self._notify_images(row.get('thumbnail'),row.get('icon'),matched_icon),
            launch='nicoview://twitcasting/'+user)

    def twitcasting_catch_up(self,disconnected_at):
        """After a Realtime reconnect: one new-lives read (5-minute cap)."""
        now=time.time()
        if self.closed or self.closing:return
        if self._twitcasting_catchup_busy or now-self._twitcasting_last_catchup_at<self.TWITCASTING_CATCHUP_SECONDS:
            # Too soon (or a read is running): keep the earliest disconnect
            # and read once the 5-minute spacing allows, so this gap is not lost.
            pending=self._twitcasting_catchup_pending
            self._twitcasting_catchup_pending=disconnected_at if pending is None else min(pending,disconnected_at)
            if self._twitcasting_catchup_job is None:
                wait=max(1.0,self._twitcasting_last_catchup_at+self.TWITCASTING_CATCHUP_SECONDS-now)
                self._twitcasting_catchup_job=self.root.after(int(wait*1000),self._twitcasting_catch_up_pending)
            return
        login=self._twitcasting_login()
        if not login or not self.twitcasting_supporting:return
        self._twitcasting_catchup_busy=True;self._twitcasting_last_catchup_at=now
        token=login['access_token']
        def work():
            try:
                rows,_remaining=TwitCastingApiClient(access_token=token).search_lives('new',limit=100)
                self.events.put(('twitcasting_catchup',(rows,disconnected_at,'')))
            except Exception as exc:
                self.events.put(('twitcasting_catchup',(None,disconnected_at,str(exc))))
        threading.Thread(target=work,daemon=True,name='twitcasting-catch-up').start()

    def _twitcasting_catch_up_pending(self):
        self._twitcasting_catchup_job=None
        since,self._twitcasting_catchup_pending=self._twitcasting_catchup_pending,None
        if since is not None:self.twitcasting_catch_up(since)

    def _handle_twitcasting_catchup(self,rows,disconnected_at,error):
        self._twitcasting_catchup_busy=False
        if self.closed or self.closing or error or rows is None:return
        for row in catchup_rows(rows,self.twitcasting_supporting,since=disconnected_at):
            self.twitcasting_handle_live_started(row)

    def kick_mpc_path(self):
        path=self.settings.get('kick_mpc_be_path') or find_mpc_be()
        return path if path and Path(path).is_file() else ''

    def kick_play(self,stream):
        # Always re-read the channel: list entries lack the chatroom id that
        # comments need, and the playback URL is resolved to the best variant.
        if stream:self.kick_play_slug(stream.get('slug',''))

    def kick_play_slug(self,slug,auto_start=False):
        slug=parse_slug(slug)
        if not slug:
            self.status.set(tr('Kickの配信者名またはURLを確認してください。'));return
        self.kick_running()
        existing=self.kick_players.get(slug)
        if slug in self._kick_connecting or (existing and existing.running):
            self.status.set(tr('このKick配信は再生中です。'));return
        if not self.kick_mpc_path():
            messagebox.showinfo(tr('MPC-BEが必要です'),
                tr('Kickの再生にはMPC-BEが必要です。MPC-BEをインストールし、設定→Kick専用設定の「Kick用 MPC-BE 実行ファイル」で場所を指定してください。'),
                parent=self.root)
            self.status.set(tr('MPC-BEが見つかりません。設定から場所を指定してください。'))
            return
        self._kick_connecting.add(slug)
        self.status.set(tr('Kickの配信に接続しています…'))
        has_running_kick=any(p.running for p in list(self.kick_players.values()))
        svp_mode=self.settings.get('kick_svp_mode','keep')
        auto_svp=bool(self.settings.get('kick_svp_auto_start',True))
        svp_mgr=self.settings.get('kick_svp_manager_path','')
        need_svp=auto_svp and (svp_mode=='all' or (svp_mode=='first' and not has_running_kick))
        def work():
            client=KickClient(self.kick_session_store.load())
            try:
                # Right after a live-start push the channel API can still say
                # offline for a few seconds: an auto start waits and retries.
                delays=(3,5,8,10,15) if auto_start else ()
                attempt=0
                while True:
                    try:
                        stream=client.channel(slug)
                        if not stream['is_live'] or not stream['playback_url']:
                            raise KickError('このKick配信はオフラインか、ログイン必須のため再生できません。')
                        break
                    except Exception:
                        if attempt>=len(delays) or self.stop_event.is_set():raise
                        if self.stop_event.wait(delays[attempt]):raise
                        attempt+=1
                if stream.get('subscriber_only'):
                    raise KickError('サブ限定配信は対象外です。')
                stream=dict(stream,playback_url=best_variant_url(stream['playback_url'],client.http))
                if need_svp:
                    try:
                        if start_svp_manager(svp_mgr):
                            self.stop_event.wait(1.5)
                    except KickError:
                        pass
                self.events.put(('kick_play_ready',(slug,stream,'')))
            except Exception as exc:
                self.events.put(('kick_play_ready',(slug,None,str(exc))))
            finally:
                client.close()
        threading.Thread(target=work,daemon=True,name='kick-play').start()

    def kick_start_player(self,stream):
        # Clean up finished players first so first-stream SVP tracking is exact.
        self.kick_running()
        slug=stream['slug']
        existing=self.kick_players.get(slug)
        if existing and existing.running and existing.state=='ended':
            # Ended but left open (close on end is off): replace it.
            self.kick_players.pop(slug,None);existing.stop();existing=None
        if existing and existing.running:
            self.status.set(tr('このKick配信は再生中です。'));return
        is_first=len(self.kick_players)==0
        if self.settings.get('kick_svp_auto_start',True):
            svp_mode=self.settings.get('kick_svp_mode','keep')
            if svp_mode=='all' or (svp_mode=='first' and is_first):
                try:start_svp_manager(self.settings.get('kick_svp_manager_path',''))
                except KickError:pass
        holder=[]
        def on_event(kind,data=None):
            if holder:self.events.put(('kick_player',(slug,holder[0],kind,data)))
        player=KickPlayer(stream,self.kick_mpc_path(),
                          self.store.directory/'kick-comments',on_event=on_event,
                          settings=self.settings,is_first_stream=is_first,
                          cookies=self.kick_session_store.load())
        holder.append(player)
        try:
            player.start()
        except Exception as exc:
            self.status.set(tr(str(exc))[:300]);return
        self.kick_players[slug]=player
        if self.kick_panel:self.kick_panel.refresh()
        msg=tr('Kickの再生を開始しました: {0}').format(stream.get('author',slug))
        if player.warnings:
            msg+=' — '+tr(player.warnings[0])
        self.status.set(msg[:300])
        # No toast for a playback start (same for Niconico and TwitCasting).
        self.update_sleep();self.refresh_all_list()

    KICK_PLAYER_MESSAGES={
        'reconnecting':'Kickの再生が止まったため再接続しています: {0}',
        'recovered':'Kickの配信に再接続しました: {0}',
        'failed':'Kickの配信に再接続できませんでした: {0}',
        'ended':'Kickの配信が終了しました: {0}'}

    def kick_player_event(self,slug,player,kind,data=None):
        """Status line and list refresh for one player's guard events."""
        current=self.kick_players.get(slug)
        # An ended player that closed MPC-BE may already be cleaned up by
        # the panel's tick; its 'ended' message still belongs to this slug.
        if self.closed or (current is not player and not (kind=='ended' and current is None)):return
        if kind=='updated':
            self._apply_kick_stream_update(slug,data);return
        message=self.KICK_PLAYER_MESSAGES.get(kind)
        if not message:return
        self.status.set(tr(message).format(player.stream.get('author',slug))[:300])
        if kind=='ended':
            for s in self.kick_followed:
                if s.get('slug')==slug:s['is_live']=False
        self.kick_running()
        if self.kick_panel:self.kick_panel.refresh()
        self.refresh_all_list()

    def _kick_mark_live(self,stream):
        """Show a followed streamer as live from the push itself (no Kick requests)."""
        if self.closed or self.closing or not isinstance(stream,dict):return
        changed=False
        self._kick_pushed_live[stream.get('slug')]=time.time()
        for s in self.kick_followed:
            if s.get('slug')!=stream.get('slug'):continue
            if not s.get('is_live'):s['is_live']=True;changed=True
            for key in ('title','thumbnail','icon','category'):
                if stream.get(key) and s.get(key)!=stream[key]:s[key]=stream[key];changed=True
        if changed:
            self.kick_followed.sort(key=lambda s:(not s.get('is_live'),-int(s.get('viewers') or 0),
                                                  str(s.get('author') or s.get('slug') or '').casefold()))
            render_followed(self);self.refresh_all_list()

    def _apply_kick_stream_update(self,slug,info):
        """Live title/category change pushed by Kick for a followed or playing stream."""
        if self.closed or not isinstance(info,dict):return
        fields={k:v for k,v in info.items() if k in ('title','category','language')}
        for s in self.kick_followed:
            if s.get('slug')==slug:s.update(fields)
        player=self.kick_players.get(slug)
        if player and player.running:player.stream=dict(player.stream,**fields)
        render_followed(self)
        if self.kick_panel:self.kick_panel.refresh()
        self.refresh_all_list()

    def _kick_restore_svp_after_all_stopped(self):
        if not self.kick_players and self.settings.get('kick_svp_mode')=='first' and not is_mpc_be_running():
            configure_mpc_be(self.settings,self.kick_mpc_path(),is_first_stream=True)

    def kick_running(self):
        """Playing Kick streams as (slug, stream); ended players are cleaned up."""
        ended=[slug for slug,player in self.kick_players.items() if not player.running]
        for slug in ended:self.kick_players.pop(slug).stop()
        if ended:
            self._kick_restore_svp_after_all_stopped()
            self.update_sleep();self.refresh_all_list()
        return [(slug,dict(player.stream,state=player.state,comments_visible=getattr(player,'comments_visible',True)))
                for slug,player in self.kick_players.items()]

    def kick_toggle_stream_comments(self,slug):
        player=self.kick_players.get(slug)
        if not player or not player.running:
            self.status.set(tr('コメントを切り替える配信を「再生中」から選んでください。'));return
        if not player.comments_enabled:
            self.status.set(tr('Kick専用設定でコメント表示がオフになっています。'));return
        player.set_comments_visible(not player.comments_visible)
        author=player.stream.get('author',slug)
        self.status.set((tr('コメントを表示しました: {0}') if player.comments_visible else tr('コメントを隠しました: {0}')).format(author))
        if self.kick_panel:self.kick_panel.refresh()
        self.refresh_all_list()

    def kick_stop(self,slug):
        player=self.kick_players.pop(slug,None)
        if not player:return
        player.stop()
        self._kick_restore_svp_after_all_stopped()
        self.status.set(tr('Kickの再生を停止しました: {0}').format(player.stream.get('author',slug)))
        self.update_sleep();self.refresh_all_list()

    def kick_login(self):
        if getattr(self,'kick_login_thread',None) and self.kick_login_thread.is_alive():
            return
        self.status.set(tr('専用ブラウザでKickにログインし、完了したらウィンドウを閉じてください。'))
        def work():
            from .auth import Cancelled
            from .browser_login import BrowserLogin, BrowserLoginError
            try:
                cookies=BrowserLogin.kick(self.stop_event,browser=self.settings.get('login_browser','auto'),
                                          browser_path=self.settings.get('login_browser_path','')).run()
                # Save only a session Kick itself accepts. A network or
                # Cloudflare failure cannot decide, so that session is kept
                # and the follow refresh reports the problem.
                client=KickClient(cookies)
                try:user=client.current_user()
                except KickError:user={}
                finally:client.close()
                if user is None:
                    raise KickLoginRequired('Kickのログインを確認できませんでした。専用ブラウザでログインを完了してから閉じてください。')
                self.kick_session_store.save(cookies)
                self.events.put(('kick_login_done',user.get('username','')))
            except (Cancelled,BrowserLoginError,ValueError) as exc:
                if str(exc):
                    self.events.put(('kick_followed',(None,str(exc))))
        self.kick_login_thread=threading.Thread(target=work,daemon=True,name='kick-login')
        self.kick_login_thread.start()

    def kick_logout(self):
        try:self.kick_session_store.delete()
        except OSError:pass
        if self.kick_watcher:
            self.kick_watcher.stop();self.kick_watcher=None
        self.kick_followed=[]
        self.kick_gamification=None;self._kick_known_level=0
        self._kick_auto_claim_tried.clear();self._kick_notified_claimable.clear()
        if self.kick_panel:self.kick_panel.set_gamification(None)
        if self.kick_rewards_window and self.kick_rewards_window.alive:
            self.kick_rewards_window.set_overview(None)
        render_followed(self);self.refresh_all_list()
        self.status.set(tr('Kickからログアウトしました。'))

    def open_kick_discovery(self):
        if self.kick_discovery and self.kick_discovery.alive:
            self.kick_discovery.show();return
        body=self.show_page(tr('Kick — 番組を探す'),'kick_discovery')
        self.kick_discovery=KickDiscoveryWindow(body,self)

    def open_kick_rewards(self):
        if self.kick_rewards_window and self.kick_rewards_window.alive:
            self.kick_rewards_window.show()
        else:
            body=self.show_page(tr('Kick — スタンプ報酬・レベル'),'kick_rewards')
            self.kick_rewards_window=KickRewardsWindow(body,self)
        self.kick_refresh_gamification(manual=True)

    def kick_set_auto_claim(self,enabled):
        values=dict(self.settings);values['kick_auto_claim_rewards']=bool(enabled)
        self.settings=self.store.save_settings(values)

    def kick_refresh_gamification(self,manual=False):
        cookies=self.kick_session_store.load()
        if not cookies:
            self.kick_gamification=None
            if self.kick_panel:self.kick_panel.set_gamification(None)
            if self.kick_rewards_window and self.kick_rewards_window.alive:
                self.kick_rewards_window.set_overview(None)
            return
        if self._kick_gamification_busy:
            # A read already under way may predate a claim: read once more after it.
            self._kick_gamification_again=True
            return
        self._kick_gamification_busy=True
        self._kick_last_gamification_at=time.time()
        def work():
            client=None
            try:
                client=KickClient(cookies)
                self.events.put(('kick_gamification',(client.gamification_overview(),'',manual)))
            except Exception as exc:
                self.events.put(('kick_gamification',(None,str(exc),manual)))
            finally:
                if client:client.close()
        threading.Thread(target=work,daemon=True,name='kick-gamification').start()

    def _handle_kick_gamification(self,overview,error,manual):
        self._kick_gamification_busy=False
        if self.closed or self.closing:return
        if self._kick_gamification_again:
            self._kick_gamification_again=False
            self.root.after_idle(self.kick_refresh_gamification)
        if error or not isinstance(overview,dict):
            if manual and self.kick_rewards_window and self.kick_rewards_window.alive:
                self.kick_rewards_window.set_error(tr('スタンプ報酬を取得できませんでした: {0}').format(tr(error)))
            return
        self.kick_gamification=overview
        if self.kick_panel:self.kick_panel.set_gamification(overview)
        if self.kick_rewards_window and self.kick_rewards_window.alive:
            self.kick_rewards_window.set_overview(overview,claiming_ids=self._kick_claiming_ids)
        lvl=int((overview.get('level') or {}).get('level') or 0)
        if self._kick_known_level>0 and lvl>self._kick_known_level:
            prev=self._kick_known_level
            self.status.set(tr('Kickのレベルが上がりました！ Lv.{0} → Lv.{1}').format(prev,lvl))
            if self.settings.get('windows_notifications',True) and self.settings.get('kick_notify',True):
                self.notify_windows(tr('Kickのレベルが上がりました！'),f'Lv.{prev} → Lv.{lvl}',
                                    image_url=(overview.get('level') or {}).get('badge_url') or None)
        if lvl>0:self._kick_known_level=lvl
        auto_claim=bool(self.settings.get('kick_auto_claim_rewards',True))
        for ch in overview.get('challenges') or []:
            if ch.get('status')!='claimable':continue
            key=f"{ch['id']}:{ch.get('window_starts_at','')}"
            if auto_claim:
                if key not in self._kick_auto_claim_tried and ch['id'] not in self._kick_claiming_ids:
                    self._kick_auto_claim_tried.add(key)
                    self.kick_claim_reward(ch['id'],challenge=ch,auto=True)
            elif key not in self._kick_notified_claimable:
                self._kick_notified_claimable.add(key)
                if self.settings.get('windows_notifications',True) and self.settings.get('kick_notify',True):
                    self.notify_windows(tr('Kickのスタンプ報酬を受け取れます'),ch.get('name',''))

    def kick_claim_reward(self,challenge_id,challenge=None,auto=False):
        cookies=self.kick_session_store.load()
        if not cookies or not challenge_id or challenge_id in self._kick_claiming_ids:
            return
        self._kick_claiming_ids.add(challenge_id)
        if self.kick_rewards_window and self.kick_rewards_window.alive and self.kick_gamification:
            self.kick_rewards_window.set_overview(self.kick_gamification,claiming_ids=self._kick_claiming_ids)
        def work():
            client=None
            try:
                client=KickClient(cookies)
                claimed=client.claim_challenge(challenge_id)
                self.events.put(('kick_reward_claimed',(challenge_id,challenge,claimed,'',auto)))
            except Exception as exc:
                self.events.put(('kick_reward_claimed',(challenge_id,challenge,None,str(exc),auto)))
            finally:
                if client:client.close()
        threading.Thread(target=work,daemon=True,name='kick-claim').start()

    def _handle_kick_reward_claimed(self,challenge_id,challenge,claimed,error,auto):
        self._kick_claiming_ids.discard(challenge_id)
        if self.closed or self.closing:return
        if error or not isinstance(claimed,dict):
            msg=(tr('スタンプ報酬の自動受取に失敗しました。「スタンプ報酬・レベル」から確認してください。')
                 if auto else tr('スタンプ報酬を受け取れませんでした: {0}').format(tr(error)))
            self.status.set(msg[:300])
            if self.kick_rewards_window and self.kick_rewards_window.alive:
                if self.kick_gamification:
                    self.kick_rewards_window.set_overview(self.kick_gamification,claiming_ids=self._kick_claiming_ids)
                self.kick_rewards_window.set_error(msg)
            return
        name=(challenge or {}).get('name') or claimed.get('name') or challenge_id
        rarity=(claimed.get('winner_rarity') or '').upper()
        bonus=int(claimed.get('bonus_minutes') or 0)
        parts=[p for p in (rarity,tr('重複ボーナス +{0}分').format(bonus) if bonus else '') if p]
        detail=f"{name}（{'・'.join(parts)}）" if parts else name
        self.status.set(tr('Kickのスタンプ報酬を受け取りました: {0}').format(detail)[:300])
        if self.settings.get('windows_notifications',True):
            self.notify_windows(tr('Kickのスタンプ報酬を受け取りました'),detail,
                                image_url=claimed.get('winner_thumbnail') or None)
        if self.kick_panel:
            for post in list(self.kick_panel.posts.values()):
                if not post.closed:post.reload_emotes()
        self.kick_refresh_gamification()

    def kick_refresh_followed(self):
        cookies=self.kick_session_store.load()
        if not cookies:
            self.status.set(tr('Kickのフォロー中を見るには、Kickタブからログインしてください。'))
            return
        def work():
            client=KickClient(cookies)
            try:
                self.events.put(('kick_followed',(client.followed(),'')))
            except KickLoginRequired as exc:
                # Kick rejected the saved session: drop it so startup does
                # not keep retrying, and ask for a fresh login.
                try:self.kick_session_store.delete()
                except OSError:pass
                self.events.put(('kick_followed',(None,str(exc))))
            except Exception as exc:
                self.events.put(('kick_followed',(None,str(exc))))
            finally:
                client.close()
        threading.Thread(target=work,daemon=True,name='kick-followed').start()

    def kick_catch_up(self):
        """After the live watcher reconnected: one followed read to pick up starts missed meanwhile."""
        self._kick_catchup_due=0.0
        cookies=self.kick_session_store.load()
        if not cookies or self.closed or self.closing:return
        if self._kick_catchup_busy:
            # A read already under way began before this reconnect: run one
            # more later rather than miss starts during the newer gap.
            self._kick_catchup_due=self._kick_last_catchup_at+self.KICK_CATCHUP_SECONDS
            return
        self._kick_catchup_busy=True;self._kick_last_catchup_at=time.time()
        def work():
            client=None
            try:
                client=KickClient(cookies)
                self.events.put(('kick_catchup',(client.followed(),'')))
            except Exception as exc:
                self.events.put(('kick_catchup',(None,str(exc))))
            finally:
                if client:client.close()
        threading.Thread(target=work,daemon=True,name='kick-catch-up').start()

    def _handle_kick_catch_up(self,streams,error):
        self._kick_catchup_busy=False
        if self.closed or self.closing or error or streams is None:return
        before={s.get('slug'):bool(s.get('is_live')) for s in self.kick_followed}
        # A push that arrived after the read began is newer than the read.
        read_at=self._kick_last_catchup_at
        streams=[dict(s,is_live=True) if not s.get('is_live')
                 and self._kick_pushed_live.get(s.get('slug'),0)>=read_at else s for s in streams]
        # Only streamers known as offline before: an empty old list (never
        # read) must not toast everyone who is live right now.
        started=[s for s in streams if s.get('is_live') and before.get(s.get('slug')) is False]
        self.kick_followed=list(streams)
        render_followed(self)
        # The new watcher starts from this list, so its live set is current.
        self.kick_restart_watcher();self.refresh_all_list()
        for stream in started:
            self.kick_handle_live_started(stream)

    def kick_toggle_notify(self,slug):
        disabled=set(self.settings.get('kick_follow_disabled',[]))
        if slug in disabled:disabled.discard(slug)
        else:disabled.add(slug)
        values=dict(self.settings);values['kick_follow_disabled']=sorted(disabled)
        self.settings=self.store.save_settings(values)
        self.kick_restart_watcher()

    def kick_toggle_auto_start(self,slug):
        auto=set(self.settings.get('kick_follow_auto_start',[]))
        if slug in auto:auto.discard(slug)
        else:auto.add(slug)
        values=dict(self.settings);values['kick_follow_auto_start']=sorted(auto)
        self.settings=self.store.save_settings(values)
        self.kick_restart_watcher()

    def kick_restart_watcher(self):
        if self.kick_watcher:
            self.kick_watcher.stop();self.kick_watcher=None
        # Auto-start channels are watched even when notifications are
        # off globally or for that streamer; the two are independent.
        targets=kick_watch_targets(
            self.kick_followed,self.settings.get('kick_notify',True),
            self.settings.get('kick_follow_disabled',[]),
            self.settings.get('kick_follow_auto_start',[]))
        if not targets:return
        self.kick_watcher=KickLiveWatcher(
            targets,
            lambda stream:self.events.put(('kick_live',stream)),
            on_offline=lambda slug:self.events.put(('kick_offline',slug)),
            on_update=lambda slug,info:self.events.put(('kick_updated',(slug,info))),
            on_reconnect=lambda:self.events.put(('kick_watch_reconnected',None)))
        self.kick_watcher.start()

    def kick_handle_live_started(self,stream):
        if self.closed or self.closing:return
        notify,auto_start=kick_live_actions(
            stream['slug'],self.settings.get('kick_notify',True),
            self.settings.get('kick_follow_disabled',[]),
            self.settings.get('kick_follow_auto_start',[]))
        notify=notify and self.settings.get('windows_notifications',True)
        if not notify and not auto_start:return
        live_key=(f"{stream['slug']}:{stream['live_id']}" if stream.get('live_id')
                  else f"{stream['slug']}:{int(time.time()//600)}:{stream.get('title','')}")
        if not self.kick_tracker.claim(live_key):
            return
        if auto_start:
            # Push received: start playback right away. kick_play_slug
            # re-reads the channel and ignores already-playing streams.
            self.kick_play_slug(stream['slug'],auto_start=True)
        if not notify:return
        # Refresh thumbnail/title once off-thread, then hand back to poll()
        # so Tkinter variables and follow refresh run only on the main thread.
        cookies=self.kick_session_store.load()
        def work():
            client=KickClient(cookies)
            enriched=dict(stream)
            try:
                info=client.channel(stream['slug'])
                for key in ('title','author','thumbnail','icon'):
                    if info.get(key):enriched[key]=info[key]
                # The channel info has no live thumbnail; Kick serves a JPEG
                # one per channel (the icon alone is WebP).
                channel_id=str(info.get('channel_id') or '')
                if not enriched.get('thumbnail') and channel_id.isdigit():
                    enriched['thumbnail']=f'https://web.kick.com/api/v1/channels/{channel_id}/thumbnail.jpeg?height=720'
            except Exception:
                pass
            finally:
                client.close()
            self.events.put(('kick_live_toast',enriched))
        threading.Thread(target=work,daemon=True,name='kick-live-toast').start()

    def kick_register_protocol(self):
        """Register nicoview:// so toast clicks can start Kick playback."""
        if os.name!='nt':return
        try:
            import winreg
            command=protocol_command(getattr(sys,'frozen',False),sys.executable,app_dir())
            if not command:return
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                                  r'Software\Classes\nicoview') as key:
                winreg.SetValueEx(key,None,0,winreg.REG_SZ,'URL:NicoLive Studio')
                winreg.SetValueEx(key,'URL Protocol',0,winreg.REG_SZ,'')
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                                  r'Software\Classes\nicoview\shell\open\command') as key:
                winreg.SetValueEx(key,None,0,winreg.REG_SZ,command)
        except OSError:
            pass

    def open_discovery(self):
        from .discovery_ui import DiscoveryWindow
        if self.page_name=='discovery':return
        body=self.show_page(tr('\u756a\u7d44\u3092\u63a2\u3059'),'discovery')
        DiscoveryWindow(body,self.cookies(),self.launch,ffmpeg_path=self.settings['ffmpeg_path'])
    def open_schedule_picker(self,mode='play'):
        from .discovery_ui import SchedulePicker
        if self.page_name=='schedule':return
        body=self.show_page(tr('\u4e88\u7d04'),'schedule')
        SchedulePicker(body,self.cookies(),self.add_reservation,ffmpeg_path=self.settings['ffmpeg_path'],mode=mode,on_reservations=self.open_reservations,
                       reserved_keys=self.scheduler.keys,on_uncheck=self.remove_reservation,
                       list_rules=self.reservation_rules,remove_rule=self.remove_rule,search_rules=self.search_rules_now)
    def reservation_rules(self,kind):
        """Saved official tag ('official_tag') or keyword ('keyword') rules."""
        field='official_tag' if kind=='official_tag' else 'keyword'
        rules=[]
        for r in self.scheduler.snapshot():
            if not r.get(field):continue
            next_at=r.get('search_next_at') or 0
            rules.append({'id':r['id'],'value':r[field],'title':r.get('title',''),'mode':r['mode'],'via_timeshift':bool(r.get('via_timeshift')),
                          'record_scope':r.get('record_scope','full'),'message':r.get('message') or '',
                          'next_search':datetime.fromtimestamp(next_at,JST).strftime('%m/%d %H:%M') if next_at else ''})
        return sorted(rules,key=lambda r:(r['value'].casefold(),r['mode'],r['record_scope']))
    def search_rules_now(self,ids):
        """Official search for these rules at the next tick (about a second)."""
        count=self.scheduler.search_now(set(ids))
        if count:self.save_state();self.refresh_reservations()
        return count
    def remove_rule(self,ident):
        self.scheduler.remove(ident)
        self.save_state();self.refresh_reservations()
    def seed_default_rules(self):
        """Register the anime screening comments rule once by default.

        Only the first start after this version adds it; a user who deletes
        the rule does not get it back.
        """
        if self.state.get('default_anime_comments_rule'):return
        try:self.scheduler.add({'official_tag':ANIME_TAG,'record_scope':'comments','anime_filter':True},'record')
        except ValueError:pass  # already registered, or the reservation list is full
        self.state['default_anime_comments_rule']=True
        self.save_state()

    def add_anime_comments_rule(self,show=False):
        """Daily rule: save only the comments of official anime screenings.

        show: tell the result in a dialog over the reservation window (the
        button); the main window's status line is not visible from there.
        """
        rule={'official_tag':ANIME_TAG,'record_scope':'comments','anime_filter':True}
        registered=any(str(r.get('official_tag') or '').strip().casefold()==ANIME_TAG and r.get('record_scope','full')=='comments'
                       for r in self.scheduler.snapshot())
        error='' if registered else self.add_reservation(rule,'record',show=False)
        if not registered and not error:
            self.status.set(tr('アニメ上映会のコメントを毎日3時の検索で自動予約します。'))
            self.save_state();self.refresh_reservations()
        if show:
            parent=self.reservation_window if self.reservation_window and self.reservation_window.winfo_exists() else self.root
            if error:messagebox.showwarning(tr('チャンネルのアニメのコメントを毎日自動保存'),tr(error),parent=parent)
            else:
                text=tr('アニメ上映会のコメントの自動保存は登録済みです。') if registered else tr('アニメ上映会のコメントの自動保存を登録しました。毎日3時の検索で上映会を予約します。')
                messagebox.showinfo(tr('チャンネルのアニメのコメントを毎日自動保存'),text,parent=parent)
        return tr('アニメ上映会のコメントの自動保存は登録済みです。') if registered else error

    def add_reservation(self,program,mode,show=True):
        """Returns '' on success (or already reserved), otherwise the error text."""
        if program.get('via_timeshift') and not (program.get('keyword') or program.get('official_tag')):
            return self.add_timeshift_reservation(program,show)
        key=reservation_key(program)
        if key:
            wanted={'play','record'} if mode=='both' else {mode}
            occupied=({m for m in ('play','record') if key in self.scheduler.keys(m)})
            missing=wanted-occupied
            if not missing:
                self.status.set(tr('この番組・ユーザーは予約済みです。'))
                if show:self.open_reservations()
                return ''
            if len(missing)==1:mode=next(iter(missing))
        kw=str(program.get('keyword') or '').strip()
        if kw:
            wanted={'play','record'} if mode=='both' else {mode}
            occupied={m for r in self.scheduler.snapshot() if str(r.get('keyword') or '').strip().casefold()==kw.casefold()
                      and bool(r.get('via_timeshift'))==bool(program.get('via_timeshift')) and r.get('record_scope','full')==(program.get('record_scope') or 'full')
                      for m in (('play','record') if r['mode']=='both' else (r['mode'],))}
            missing=wanted-occupied
            if not missing:
                msg=tr('このキーワードは同じ動作で登録済みです。');self.status.set(msg);return msg
            if len(missing)==1:mode=next(iter(missing))
        tag=str(program.get('official_tag') or '').strip()
        if tag:
            wanted={'play','record'} if mode=='both' else {mode}
            scope=program.get('record_scope') or 'full'
            occupied={m for r in self.scheduler.snapshot() if str(r.get('official_tag') or '').strip().casefold()==tag.casefold() and r.get('record_scope','full')==scope
                      and bool(r.get('via_timeshift'))==bool(program.get('via_timeshift')) for m in (('play','record') if r['mode']=='both' else (r['mode'],))}
            missing=wanted-occupied
            if not missing:
                msg=tr('このタグは同じ動作で登録済みです。');self.status.set(msg);return msg
            if len(missing)==1:mode=next(iter(missing))
        try:ident=self.scheduler.add(program,mode)
        except ValueError as exc:self.status.set(tr(str(exc)));return str(exc)
        # A handled target is not requested again. Reuse its result for a new
        # reservation too, including another mode and delete/re-add operations.
        with self.scheduler.lock:
            record=next(r for r in self.scheduler.records if r['id']==ident)
            known=[self.push_follow_results[target] for target in
                   (record.get('notify_user_id'),record.get('user_id'),record.get('notify_channel_id'),record.get('channel_id'))
                   if target in self.push_follow_results]
            if known:
                result=next((r for r in known if not r['ok']),known[0])
                record['message']=self.follow_result_message(result)
        self.save_state();self.status.set(tr('予約を追加しました。ソフトを起動している間に自動実行します。'))
        if show:self.open_reservations()
        else:self.refresh_reservations()
        return ''
    def add_timeshift_reservation(self,program,show=True):
        """One program, recorded from its timeshift after the broadcast."""
        url=str(program.get('url') or '')
        try:
            lv=normalize_url(url or str(program.get('id') or '')).rsplit('/',1)[-1]
            old=self.timeshift_plan.get(lv)
            widened=bool(old and old['record_scope']!='full' and old['state'] not in ('done','skipped','failed','fetching'))
            added=self.timeshift_plan.add(dict(program,url=f'https://live.nicovideo.jp/watch/{lv}',record_scope='full',
                                               explicit=True,source=tr('手動（タイムシフト）')))
        except ValueError:
            msg=tr('番組URLまたは lv 番組番号を確認してください。');self.status.set(msg);return msg
        if not added and not widened:
            msg=tr('この番組はタイムシフトの予定に入っています。');self.status.set(msg);return msg
        self.drop_duplicate_comments()
        self.timeshift_last_run=0;self.save_state()
        self.status.set(tr('タイムシフトで録画する予定に追加しました。放送前にタイムシフト予約し、放送後に録画します（ログインとアプリの起動が必要）。'))
        if show:self.open_reservations()
        else:self.refresh_reservations()
        return ''
    def remove_reservation(self,program,mode):
        self.scheduler.remove_key(reservation_key(program),mode)
        self.save_state();self.refresh_reservations();self.status.set(tr('予約を解除しました。'))

    def open_reservations(self):
        if self.page_name=='reservations':self.refresh_reservations();return
        top=self.show_page(tr('予約と実行履歴'),'reservations');self.reservation_window=top
        row=ttk.Frame(top);row.pack(side='top',fill='x',padx=16,pady=(10,0))
        reservation_actions=ttk.Frame(row);reservation_actions.pack(side='left')
        history_actions=ttk.Frame(row)
        content=zoom_container(top,always=True)
        book=ttk.Notebook(content);book.pack(fill='both',expand=True,padx=16,pady=16)
        tabs=[]
        for label in (tr('予約'),tr('実行履歴'),tr('タイムシフト')):
            frame=ttk.Frame(book);book.add(frame,text=label);tabs.append(frame)
        reserved=ScrollableTree(tabs[0],columns=('start','mode','title','source','state'),show='headings')
        self.reservations_tree=reserved.tree
        for k,title,width in [('start',tr('開始予定'),130),('mode',tr('動作'),90),('title',tr('番組・ユーザー'),310),('source',tr('予約元'),160),('state',tr('状態'),220)]:self.reservations_tree.heading(k,text=title,anchor='w',command=lambda col=k:self.sort_reservations(col));self.reservations_tree.column(k,width=width,anchor='w')
        reserved.pack(fill='both',expand=True)
        ttk.Button(reservation_actions,text=tr('予約を追加'),command=self.open_schedule_picker).pack(side='left')
        def remove():
            for ident in self.reservations_tree.selection():
                if ident.startswith('ts-'):self.cancel_timeshift(ident[3:])
                else:
                    for one in getattr(self,'_reservation_groups',{}).get(ident,[ident]):self.scheduler.remove(one)
            self.save_state();self.refresh_reservations()
        remove_button=ttk.Button(reservation_actions,text=tr('選択した予約を削除'),command=remove)
        remove_button.pack(side='left',padx=8)
        self.hide_anytime_cb=ttk.Checkbutton(reservation_actions,text=tr('随時を表示しない'),variable=self.hide_anytime,command=self.on_toggle_hide_anytime)
        self.hide_anytime_cb.pack(side='left',padx=12)
        def reservation_context(event):
            row=self.reservations_tree.identify_row(event.y)
            if not row:return
            self.reservations_tree.selection_set(row);self.reservations_tree.focus(row)
            rec=next((r for r in self.scheduler.snapshot() if r['id']==row),None)
            url=web_url_for_item(rec) if rec else ('https://live.nicovideo.jp/watch/'+row[3:] if row.startswith('ts-') else '')
            menu=tk.Menu(self.reservations_tree,tearoff=False)
            if url:
                menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda u=url:webbrowser.open(u))
                menu.add_separator()
            menu.add_command(label=tr('選択した予約を削除'),command=remove)
            try:menu.tk_popup(event.x_root,event.y_root)
            finally:menu.grab_release()
        self.reservations_tree.bind('<Button-3>',reservation_context)
        def clear_history():
            if book.index('current')!=1 or not self.executions:return
            self.executions.clear();self.save_state();self.refresh_reservations()
        ttk.Button(history_actions,text=tr('実行履歴をクリア'),command=clear_history).pack(side='left')
        def show_actions(event=None):
            current=book.index('current');reserved_tab=current==0
            remove_button.configure(state='normal' if reserved_tab else 'disabled')
            reservation_actions.pack_forget();history_actions.pack_forget()
            if reserved_tab:reservation_actions.pack(side='left')
            elif current==1:history_actions.pack(side='left')
        book.bind('<<NotebookTabChanged>>',show_actions)
        show_actions()
        executed=ScrollableTree(tabs[1],columns=('time','title','source','status'),show='headings')
        self.execution_tree=executed.tree
        for k,title,width in [('time',tr('実行日時'),140),('title',tr('番組'),350),('source',tr('予約元・実行元'),160),('status',tr('結果'),230)]:self.execution_tree.heading(k,text=title,anchor='w',command=lambda col=k:self.sort_executions(col));self.execution_tree.column(k,width=width,anchor='w')
        def execution_context(event):
            row=self.execution_tree.identify_row(event.y)
            if not row:return
            self.execution_tree.selection_set(row);self.execution_tree.focus(row)
            url=getattr(self,'_execution_urls',{}).get(row,'')
            if not url:return
            menu=tk.Menu(self.execution_tree,tearoff=False)
            menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda u=url:webbrowser.open(u))
            try:menu.tk_popup(event.x_root,event.y_root)
            finally:menu.grab_release()
        self.execution_tree.bind('<Button-3>',execution_context)
        executed.pack(fill='both',expand=True)
        self.build_timeshift_tab(tabs[2])
        self.refresh_reservations()
    def build_timeshift_tab(self,frame):
        """Timeshift auto-reservation switch, budget and candidates (design 3.4)."""
        bar=ttk.Frame(frame);bar.pack(side='top',fill='x',pady=(8,4))
        # One choice for anime screenings instead of a rule button plus two
        # switches: it adds/removes the anime comments rule and sets
        # timeshift_auto / timeshift_only together.
        ttk.Label(bar,text=tr('アニメ上映会のコメント')).pack(side='left',padx=(0,6))
        self.anime_mode_var=tk.StringVar(value=self.anime_mode())
        def chose():
            mode=self.anime_mode_var.get()
            if not self.set_anime_mode(mode,parent=frame.winfo_toplevel()):
                self.anime_mode_var.set(self.anime_mode())
            self.refresh_reservations()
        for value,label in (('off',tr('使わない')),('live',tr('生放送だけ')),('timeshift',tr('タイムシフトだけ')),('both',tr('両方'))):
            ttk.Radiobutton(bar,text=label,value=value,variable=self.anime_mode_var,command=chose).pack(side='left',padx=(0,6))
        ttk.Button(bar,text=tr('今すぐ確認'),command=self.check_timeshift_now).pack(side='right')
        ttk.Label(bar,text=tr('使ってよい枠')).pack(side='left',padx=(16,4))
        self.timeshift_budget_var=tk.StringVar(value=str(self.settings['reservation_budget']))
        def budget_changed(*_):
            try:value=int(self.timeshift_budget_var.get())
            except ValueError:return
            if 1<=value<=100 and value!=self.settings['reservation_budget']:
                self.settings['reservation_budget']=value;self.store.save_settings(self.settings)
        ttk.Spinbox(bar,from_=1,to=100,width=4,textvariable=self.timeshift_budget_var,command=budget_changed).pack(side='left')
        self.timeshift_budget_var.trace_add('write',budget_changed)
        self.nightly_var=tk.BooleanVar(value=self.settings['timeshift_nightly'])
        def nightly_changed():
            self.settings['timeshift_nightly']=bool(self.nightly_var.get());self.nightly_retry_at=0
            self.store.save_settings(self.settings);self.refresh_timeshift_tab()
        ttk.Checkbutton(frame,text=tr('毎日3時に録画状況を確認し、録れていない番組を録り直す（タグ・キーワードの録画はタイムシフトを優先）'),
                        variable=self.nightly_var,command=nightly_changed).pack(side='top',anchor='w',pady=(0,4))
        self.timeshift_status_label=ttk.Label(frame,text='');self.timeshift_status_label.pack(side='top',fill='x',pady=(0,4))
        tree=ScrollableTree(frame,columns=('start','kind','title','source','state'),show='headings')
        self.timeshift_tree=tree.tree
        for k,title,width in [('start',tr('開始予定'),120),('kind',tr('動作'),90),('title',tr('番組'),330),('source',tr('予約元'),150),('state',tr('状態'),240)]:
            self.timeshift_tree.heading(k,text=title,anchor='w');self.timeshift_tree.column(k,width=width,anchor='w')
        tree.pack(fill='both',expand=True)
        def cancel(event=None):
            picked=[iid[3:] for iid in self.timeshift_tree.selection() if iid.startswith('ts-')]
            entries=[e for e in (self.timeshift_plan.get(lv) for lv in picked) if e and e['state'] not in ('done','skipped','fetching')]
            if not entries:return
            names='\n'.join(e['title'] for e in entries[:10])
            if not messagebox.askyesno(tr('タイムシフトの予定を取り消す'),tr('次の予定を取り消しますか？\nアプリが入れたタイムシフト予約は、次の確認（5分以内）でニコニコの予約リストからも削除します。')+'\n\n'+names,parent=frame.winfo_toplevel()):return
            for e in entries:self.cancel_timeshift(e['id'])
            self.save_state();self.refresh_reservations()
        def retry():
            picked=[iid[3:] for iid in self.timeshift_tree.selection() if iid.startswith('ts-')]
            if not any([self.timeshift_plan.retry(lv) for lv in picked]):return
            self.timeshift_last_run=0;self.save_state();self.refresh_reservations()
        def context(event):
            row=self.timeshift_tree.identify_row(event.y)
            if not row:return
            if row not in self.timeshift_tree.selection():self.timeshift_tree.selection_set(row)
            menu=tk.Menu(self.timeshift_tree,tearoff=False)
            menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda u='https://live.nicovideo.jp/watch/'+row[3:]:webbrowser.open(u))
            menu.add_separator()
            states=[(self.timeshift_plan.get(iid[3:]) or {}).get('state') for iid in self.timeshift_tree.selection()]
            menu.add_command(label=tr('もう一度取得する'),command=retry,state='normal' if 'failed' in states else 'disabled')
            menu.add_command(label=tr('選択した予定を取り消す'),command=cancel)
            try:menu.tk_popup(event.x_root,event.y_root)
            finally:menu.grab_release()
        self.timeshift_tree.bind('<Button-3>',context)
        self.timeshift_tree.bind('<Delete>',cancel)
    def drop_duplicate_comments(self):
        """A program that is recorded (live or from its timeshift) gets no
        separate comments-only save: the recording carries the comments.
        One recorded from its timeshift is not recorded live by a rule either."""
        changed=False
        for e in self.timeshift_plan.snapshot():
            if e['state'] in ('done','skipped','failed','fetching'):continue
            if e['record_scope']=='full':
                # Only once the timeshift is reserved: if it never is, the
                # live recording or comments save is all that is left.
                if e['state'] in ('reserved','ready'):
                    changed|=bool(self.scheduler.drop_comments_only(e['url']))
                    changed|=bool(self.scheduler.drop_live_recording(e['url']))
            elif self.scheduler.records_program(e['url']):
                self.timeshift_plan.update(e['id'],state='skipped',message='録画予約があるため取得しません')
                changed=True
        if changed:self.timeshift_last_run=0
        return changed
    def timeshift_rows(self):
        """Timeshift plans still to run, as listed in the reservation tab."""
        auto=bool(self.settings.get('timeshift_auto'))
        return [e for e in self.timeshift_plan.snapshot() if e['state'] in ('candidate','reserved','ready','fetching')
                and (auto or e['explicit'] or e['reserved_by_app'])]
    def cancel_timeshift(self,lv):
        e=self.timeshift_plan.get(lv)
        if not e or e['state'] in ('done','skipped','fetching'):return False
        self.timeshift_plan.update(lv,state='skipped',cancelled=True,message='取り消しました')
        self.timeshift_last_run=0
        return True
    def anime_mode(self):
        """'off', 'live', 'timeshift' or 'both' from the rule and the switches."""
        rule=any(str(r.get('official_tag') or '').strip().casefold()==ANIME_TAG and r.get('record_scope','full')=='comments'
                 and r.get('anime_filter') and not r.get('via_timeshift') for r in self.scheduler.snapshot())
        if not rule:return 'off'
        if not self.settings.get('timeshift_auto'):return 'live'
        return 'timeshift' if self.settings.get('timeshift_only') else 'both'
    def set_anime_mode(self,mode,parent=None):
        """Apply one anime screening choice; False if the user declined."""
        if mode not in ('off','live','timeshift','both'):return False
        uses_timeshift=mode in ('timeshift','both')
        if uses_timeshift and not self.settings.get('timeshift_auto') and not messagebox.askyesno(tr('タイムシフト自動予約'),
                tr('ニコニコのタイムシフト予約リストを、このアプリが自動で追加・削除します。\n'
                   'アニメ上映会のコメントを放送後にタイムシフトから取得し、取得が終わったら予約を削除して枠を空けます。\n'
                   '自分で入れた予約は削除しません。\n\nオンにしますか？'),parent=parent or self.root):
            return False
        rules=[r for r in self.scheduler.snapshot() if str(r.get('official_tag') or '').strip().casefold()==ANIME_TAG
               and r.get('record_scope','full')=='comments' and r.get('anime_filter') and not r.get('via_timeshift')]
        if mode=='off':
            for r in rules:self.scheduler.remove(r['id'])
        elif not rules:
            error=self.add_reservation({'official_tag':ANIME_TAG,'record_scope':'comments','anime_filter':True},'record',show=False)
            if error:
                messagebox.showwarning(tr('アニメ上映会のコメント'),tr(error),parent=parent or self.root);return False
        self.settings['timeshift_auto']=uses_timeshift
        self.settings['timeshift_only']=mode=='timeshift'
        self.store.save_settings(self.settings)
        self.timeshift_last_run=0;self.save_state();self.refresh_timeshift_tab()
        return True
    def check_timeshift_now(self):
        if self.timeshift_busy or self.nightly_busy:
            self.timeshift_status=tr('タイムシフト：確認中です…');self.refresh_timeshift_tab();return
        self.timeshift_status=tr('タイムシフト：確認しています…');self.refresh_timeshift_tab()
        self.run_timeshift(time.time())
        if not self.timeshift_busy:self.refresh_timeshift_tab()  # e.g. login required
    def refresh_timeshift_tab(self):
        tree=getattr(self,'timeshift_tree',None)
        if not tree or not tree.winfo_exists():return
        if hasattr(self,'anime_mode_var'):self.anime_mode_var.set(self.anime_mode())
        if not self.settings.get('timeshift_auto'):
            status=tr('アニメ上映会はタイムシフトを使いません。「タイムシフトだけ」「両方」にすると、03:00 の検索で見つけた上映会を放送の{0}分前に予約します。').format(self.settings['reserve_lead_minutes'])
            if self.timeshift_plan.has_explicit_work():
                status+='\n'+(self.timeshift_status or tr('「タイムシフトで録画」の予約は、オフでも5分ごとに処理します。'))
        else:
            status=self.timeshift_status or tr('タイムシフト自動予約：次の確認を待っています（5分ごと）。')
            if self.settings.get('timeshift_only'):
                status+='\n'+tr('タイムシフトだけで保存します。予約できなかった番組（予約期限切れ・枠不足・アプリが起動していなかった）のコメントは保存されません。')
        if self.settings.get('timeshift_nightly'):
            status+='\n'+(self.nightly_summary() or tr('3時の確認：まだ実行していません。'))
        self.timeshift_status_label.configure(text=status)
        tree.delete(*tree.get_children())
        for e in sorted(self.timeshift_plan.snapshot(),key=lambda e:(e['start'] or 0,e['id'])):
            start=datetime.fromtimestamp(e['start']).strftime('%y/%m/%d %H:%M') if e['start'] else tr('未定')
            kind=tr('タイムシフト録画') if e['record_scope']=='full' else tr('コメント保存')
            source=e['source'] or (tr('アニメ上映会') if not e['explicit'] else '')
            tree.insert('','end',iid='ts-'+e['id'],values=(start,kind,e['title'],source,tr(e['message'] or e['state'],context='state')))
    def on_toggle_hide_anytime(self):
        self.settings['hide_anytime']=bool(self.hide_anytime.get())
        self.store.save_settings(self.settings)
        self.refresh_reservations()
    def sort_reservations(self,col):
        cur,rev=self.reservation_sort
        self.reservation_sort=(col,not rev if cur==col else False)
        self.refresh_reservations()
    def sort_executions(self,col):
        cur,rev=self.execution_sort
        self.execution_sort=(col,not rev if cur==col else False)
        self.refresh_reservations()
    def reservation_message(self,r):
        """State column text of one saved reservation (translated)."""
        message=r.get('message') or STATE.get(r['state'],r['state'])
        if r['state']=='waiting':
            if (r.get('keyword') or r.get('official_tag')) and message in ('待機中','待機'):
                return tr('次の公式検索: {0}（日本時間）').format(datetime.fromtimestamp(r['search_next_at'],JST).strftime('%y/%m/%d %H:%M'))
            if not (r.get('keyword') or r.get('official_tag') or r.get('notify_user_id') or r.get('user_id') or r.get('channel_id') or r.get('notify_channel_id') or r.get('url')):
                return tr('通知対象が不明です。配信者の予約または通知設定を確認してください。')
            if message in ('待機中','待機'):return tr('プッシュ通知待ち')
        return tr(message,context='state')
    def refresh_reservations(self):
        if not self.reservation_window or not self.reservation_window.winfo_exists():return
        col,rev=self.reservation_sort
        for k,title in [('start',tr('開始予定')),('mode',tr('動作')),('title',tr('番組・ユーザー')),('source',tr('予約元')),('state',tr('状態'))]:
            self.reservations_tree.heading(k,text=title+(' ▼' if rev else ' ▲') if k==col else title)
        selected=set(self.reservations_tree.selection())
        self.reservations_tree.delete(*self.reservations_tree.get_children())
        snapshot=self.scheduler.snapshot()
        rules=[r for r in snapshot if r.get('keyword') or r.get('official_tag')]
        rows=[];groups={};self._reservation_groups={}
        for idx,r in enumerate(snapshot):
            is_rule=bool(r.get('keyword') or r.get('official_tag'))
            # 随時を表示しない hides everything without a start time, daily
            # rules included (they are listed in the schedule picker's
            # 公式タグ / 公式キーワード tabs, where they can be deleted).
            if self.hide_anytime.get() and not r.get('start'):
                continue
            if not r.get('url') and not is_rule and r['mode'] in ('play','record'):
                # A broadcaster's play and record reservations share one row.
                gkey=(reservation_key(r),r.get('record_scope','full'))
                if gkey in groups:
                    first=groups[gkey];first['_modes'].add(r['mode']);first['_ids'].append(r['id'])
                    first['_messages'].append(self.reservation_message(r))
                    continue
                r=dict(r,_modes={r['mode']},_ids=[r['id']],_messages=[self.reservation_message(r)])
                groups[gkey]=r
            start=datetime.fromtimestamp(r['start']).strftime('%y/%m/%d %H:%M') if r['start'] else tr('随時')
            message=r['_messages'][0] if '_messages' in r else self.reservation_message(r)
            source=r.get('source') or ''
            if not source and r.get('url') and rules:
                matched=next((rule for rule in rules if r['url'] in rule.get('seen',[])),None)
                if matched:source=matched['title']
            rows.append((idx,r,[start,tr('タイムシフト録画') if r.get('via_timeshift') else tr(mode_label(r['mode'],r.get('record_scope','full'))),r['title'],source or tr('手動'),message]))
        for _,r,values in rows:
            if '_ids' not in r:continue
            self._reservation_groups[r['id']]=r['_ids']
            if r['_modes']=={'play','record'}:values[1]=tr(mode_label('both'))
            texts=list(dict.fromkeys(r['_messages']))
            if len(texts)>1:values[4]=' / '.join(texts)
        base=len(rows)
        for e in self.timeshift_rows():
            start=datetime.fromtimestamp(e['start']).strftime('%y/%m/%d %H:%M') if e['start'] else tr('未定')
            kind=tr('タイムシフト録画') if e['record_scope']=='full' else tr('タイムシフト（コメント）')
            rows.append((base,{'id':'ts-'+e['id'],'start':e['start']},
                         [start,kind,e['title'],e['source'] or tr('アニメ上映会'),tr(e['message'] or e['state'],context='state')]))
            base+=1
        if col:
            cidx={'start':0,'mode':1,'title':2,'source':3,'state':4}[col]
            if col=='start':rows.sort(key=lambda item:(item[1].get('start',0) or 0,item[2][2].casefold(),item[0]),reverse=rev)
            else:rows.sort(key=lambda item:(str(item[2][cidx]).casefold(),item[2][2].casefold(),item[0]),reverse=rev)
        for _,r,values in rows:self.reservations_tree.insert('','end',iid=r['id'],values=tuple(values))
        self.refresh_timeshift_tab()
        restore=[r['id'] for _,r,_ in rows if r['id'] in selected]
        if restore:self.reservations_tree.selection_set(restore)
        ecol,erev=self.execution_sort
        for k,title in [('time',tr('実行日時')),('title',tr('番組')),('source',tr('予約元・実行元')),('status',tr('結果'))]:
            self.execution_tree.heading(k,text=title+(' ▼' if erev else ' ▲') if k==ecol else title)
        self.execution_tree.delete(*self.execution_tree.get_children())
        exec_rows=[]
        for idx,e in enumerate(reversed(self.executions[-200:])):
            exec_rows.append((idx,e,(datetime.fromtimestamp(e['time']).strftime('%y/%m/%d %H:%M'),e['title'],e.get('source') or '—',tr(e['status'])+(' · '+tr(e['reason']) if e.get('reason') else ''))))
        if ecol:
            ecidx={'time':0,'title':1,'source':2,'status':3}[ecol]
            if ecol=='time':exec_rows.sort(key=lambda item:(item[1].get('time',0) or 0,item[2][1].casefold(),item[0]),reverse=erev)
            else:exec_rows.sort(key=lambda item:(str(item[2][ecidx]).casefold(),item[2][1].casefold(),item[0]),reverse=erev)
        self._execution_urls={}
        for idx,(_,e,values) in enumerate(exec_rows):
            iid=f"exec_{idx}";self._execution_urls[iid]=web_url_for_item({'url':e.get('url','')})
            self.execution_tree.insert('','end',iid=iid,values=values)

    def open_local(self):
        path=filedialog.askopenfilename(parent=self.root,title=tr('録画を開く（同名のコメントを自動読込）'),filetypes=[(tr('動画'),'*.ts *.mp4 *.mkv *.webm'),(tr('すべて'),'*.*')])
        if path:
            old=next((h for h in self.history if h.get('local_path')==path),{})
            start=old.get('position',0) if old and messagebox.askyesno(tr('続きから再生'),tr('{0} から再生しますか？').format(clock_text(old.get('position',0))),parent=self.root) else 0
            self.play_local(path,start)
    def play_local(self,path,start_time=0):self.launch({'title':Path(path).name},local_path=path,start_time=start_time)
    def open_library(self):
        from .library_ui import LibraryWindow
        if self.page_name=='library':return
        body=self.show_page(tr('\u9332\u753b\u4e00\u89a7'),'library')
        LibraryWindow(body,self.settings['recording_dir'] or str(Path.home()/'Videos'/'NicoLive Studio'),self.history,self.play_local,self.mark_watched,ffmpeg_path=self.settings['ffmpeg_path'])
    def open_history(self):
        if self.page_name=='history':return
        top=self.show_page(tr('視聴履歴'),'history')
        content=zoom_container(top,always=True)
        listing=ScrollableTree(content,columns=('title','position','date'),show='headings',selectmode='browse')
        tree=listing.tree
        for key,label,width,align in [('title',tr('番組'),500,'w'),('position',tr('再開位置'),100,'e'),('date',tr('最終視聴'),160,'w')]:tree.heading(key,text=label,anchor=align);tree.column(key,width=width,anchor=align)
        enable_tree_sorting(tree,numeric_cols=('position',))
        listing.pack(fill='both',expand=True,padx=16,pady=16)
        rows=copy.deepcopy(self.history)
        for i,h in enumerate(rows):
            date=datetime.fromtimestamp(h['seen_at']).strftime('%y/%m/%d %H:%M') if h.get('seen_at') else ''
            tree.insert('','end',iid=str(i),values=(h.get('title',''),clock_text(h.get('position',0)) if h.get('seekable') or h.get('local_path') else tr('生放送'),date))
        def play(resume):
            if not tree.selection():return
            h=rows[int(tree.selection()[0])];start=h.get('position',0) if resume and (h.get('seekable') or h.get('local_path')) else 0
            self.launch({'url':h.get('url',''),'title':h.get('title','')},local_path=h.get('local_path',''),start_time=start)
        buttons=ttk.Frame(content,padding=12);buttons.pack(side='bottom',fill='x',before=listing)
        ttk.Button(buttons,text=tr('続きから再生'),command=lambda:play(True)).pack(side='right',padx=8)
        ttk.Button(buttons,text=tr('最初から／生放送を再生'),command=lambda:play(False)).pack(side='right')
    def mark_watched(self,path,watched=True):
        item=next((h for h in self.history if h.get('local_path')==path),None)
        if item:item['watched']=watched
        else:self.history.insert(0,{'local_path':path,'url':'','title':Path(path).name,'position':0,'watched':watched})
        self.save_state()

    def open_settings(self):
        if self.page_name=='settings':return
        body=self.show_page(tr('\u8a2d\u5b9a'),'settings')
        self.settings_dialog=SettingsDialog(body,self.settings,self.apply_settings)
    def open_kick_settings(self):
        if self.page_name=='kick_settings':return
        body=self.show_page(tr('Kick\u5c02\u7528\u8a2d\u5b9a'),'kick_settings')
        self.kick_settings_dialog=KickSettingsDialog(
            body,self.settings,self.apply_settings,
            on_login=self.kick_login,on_logout=self.kick_logout,
            logged_in=lambda:bool(self.kick_session_store.load()))
    def open_twitcasting_settings(self):
        if self.page_name=='twitcasting_settings':return
        body=self.show_page(tr('\u30c4\u30a4\u30ad\u30e3\u30b9\u5c02\u7528\u8a2d\u5b9a'),'twitcasting_settings')
        from .twitcasting import TwitCastingCredentialStore
        def api_configured():
            cid,csec=TwitCastingCredentialStore(self.store.directory/'twitcasting-api.dat').load()
            return bool(cid and csec)
        self.twitcasting_settings_dialog=TwitCastingSettingsDialog(
            body,self.settings,self.apply_settings,
            api_configured=api_configured,
            logged_in=lambda:bool(self._twitcasting_login()),
            on_open_login=lambda:self.twitcasting_panel.open_login() if self.twitcasting_panel else None,
            on_open_discovery=lambda:self.twitcasting_panel.open_discovery() if self.twitcasting_panel else None)
    def toggle_theme(self):
        values=dict(self.settings);values['theme']='light' if values['theme']=='dark' else 'dark';self.apply_settings(values)
    def toggle_comments(self):
        values=dict(self.settings);values['enabled']=self.comments_enabled.get();self.apply_settings(values)
    def apply_settings(self,values):
        values=clean_settings(values)
        if values['startup']!=self.settings['startup']:
            command=None if getattr(sys,'frozen',False) else subprocess.list2cmdline([sys.executable,str(app_dir()/'launch.py')])
            set_startup(values['startup'],command)
        volume_changed=values['volume']!=self.settings['volume'];mute_changed=values['muted']!=self.settings['muted']
        kick_mpc_keys=('kick_mpc_be_path','kick_auto_reload_subtitles','kick_video_renderer',
                       'kick_svp_mode','kick_svp_filter','kick_svp_manager_path')
        kick_mpc_changed=any(values[k]!=self.settings[k] for k in kick_mpc_keys)
        tc_notify_changed=bool(values.get('twitcasting_notify',True))!=bool(self.settings.get('twitcasting_notify',True))
        self.settings=self.store.save_settings(values);self.comments_enabled.set(values['enabled'])
        for job in self.jobs.values():
            old=job['settings'];new=dict(values);new['svp_enabled']=old['svp_enabled']
            if not mute_changed:new['muted']=old['muted']
            if not volume_changed:new['volume']=old['volume']
            job['settings']=new;job['controller'].configure(new)
        for player in list(self.kick_players.values()):
            player.apply_settings(self.settings)
        for player in list(self.twitcasting_players.values()):
            player.apply_settings(self.settings)
        if self.twitcasting_players:
            if self.twitcasting_panel:self.twitcasting_panel.refresh()
            self.refresh_all_list()
        if self.kick_rewards_window and self.kick_rewards_window.alive:
            self.kick_rewards_window.auto_claim_var.set(bool(self.settings.get('kick_auto_claim_rewards',True)))
        for host in list(self.game_windows.values()):
            if not getattr(host,'overlay',False):host.set_topmost(self.settings.get('game_topmost',True))
        if kick_mpc_changed and not is_mpc_be_running():
            configure_mpc_be(self.settings,self.kick_mpc_path(),is_first_stream=True)
        self.apply_theme();self.update_sleep();self.kick_restart_watcher()
        if tc_notify_changed:
            self.twitcasting_refresh_notifications()
        restart=values['language']!=get_language() or values['ui_scale']!=round(zoom_factor(self.root)*100)
        self.status.set(tr('設定を保存しました。言語と画面の拡大率はソフトの再起動後に適用されます。') if restart else tr('設定を保存しました。画質と再生ソフトの変更は次の再生から適用されます。'))
    def apply_theme(self):
        dark=self.settings['theme']=='dark';self.root._dark_mode=dark;bg='#16181d' if dark else '#eef0f4';fg='#e8eaf0' if dark else '#243149';field='#1f232b' if dark else '#ffffff'
        self.root.configure(bg=bg);style=ttk.Style(self.root);style.theme_use('clam')
        style.configure('.',background=bg,foreground=fg,font=(ui_font_family(self.root),10))
        for kind in ('TLabel','TLabelframe.Label','TCheckbutton','TRadiobutton'):
            style.configure(kind,background=bg,foreground=fg)
        zoom=zoom_factor(self.root)
        style.configure('TButton',background=field,padding=(int(12*zoom),int(8*zoom)));style.configure('TEntry',fieldbackground=field,foreground=fg,insertcolor=fg,padding=int(7*zoom))
        style.configure('TScrollbar',arrowsize=int(14*zoom))
        style.configure('TCheckbutton',padding=int(3*zoom),indicatorsize=int(14*zoom))
        style.configure('TRadiobutton',padding=int(3*zoom),indicatorsize=int(14*zoom))
        style.configure('TNotebook.Tab',padding=(int(8*zoom),int(4*zoom)))
        style.configure('TCombobox',fieldbackground=field,foreground=fg,arrowcolor=fg)
        self.root.option_add('*TCombobox*Listbox.foreground',fg)
        self.root.option_add('*TCombobox*Listbox.background',field)
        self.root.option_add('*TCombobox*Listbox.selectForeground','#ffffff')
        self.root.option_add('*TCombobox*Listbox.selectBackground','#2b4a7a')
        for kind in ('TButton','TCheckbutton','TRadiobutton','TCombobox','TEntry','TNotebook.Tab'):
            style.map(kind,foreground=[('disabled',fg),('active',fg),('!disabled',fg)])
        tab_fg=fg
        style.configure('TNotebook.Tab',foreground=tab_fg)
        style.map('TNotebook.Tab',foreground=[('disabled',tab_fg),('selected',tab_fg),('active',tab_fg),('!disabled',tab_fg)])
        style.map('TButton',background=[('active','#2c333f' if dark else '#e2e7ef')])
        style.map('TCombobox',fieldbackground=[('readonly',field)],selectforeground=[('readonly',fg)],selectbackground=[('readonly',field)])
        style.configure('MenuBar.TFrame',background='#101216' if dark else bg)
        style.configure('Menu.TButton',background='#101216' if dark else bg,foreground=fg,anchor='w',borderwidth=0)
        style.map('Menu.TButton',background=[('active','#2c333f' if dark else '#e2e7ef')],foreground=[('active',fg)])
        style.configure('Treeview',background=field,fieldbackground=field,foreground=fg,rowheight=int(38*zoom),borderwidth=0)
        style.configure('Treeview.Heading',padding=int(8*zoom),background=bg,foreground=fg)
        style.map('Treeview',background=[('selected','#2b4a7a' if dark else '#285da8')],foreground=[('selected','white')])
        style.configure('Accent.TButton',background='#4f83e3' if dark else '#2f6bd8',foreground='white')
        style.map('Accent.TButton',background=[('active','#3a6bd0' if dark else '#2656ad')])
        style.configure('LoggedIn.TButton',background='#c0392b' if dark else '#d43a2f',foreground='white')
        style.map('LoggedIn.TButton',background=[('active','#a93226' if dark else '#b92e24')])
        style.configure('Muted.TLabel',foreground='#9aa3b2' if dark else '#64728a')
        self.paint_ttk(style,dark,bg,fg,field)
        if self.account_window:
            self.account_window.configure(bg=bg)
            for child in self.account_window.winfo_children():
                if isinstance(child,tk.Canvas):child.configure(bg=bg)

        theme_widgets(self.root)

    def paint_ttk(self,style,dark,bg,fg,field):
        """Darken clam's remaining light borders, troughs and indicators; light mode restores clam's own values."""
        saved=self.__dict__.setdefault('_clam_light',{})
        edge,lit,shade,trough,thumb,hover='#3a4152','#2c333f','#1a1e26','#101216','#2c333f','#39424f'
        def paint(name,options=None,maps=None,light=None):
            for option in options or {}:
                if (name,option) not in saved:saved[(name,option)]=style.lookup(name,option)
            for option in maps or {}:
                if (name,option,'map') not in saved:saved[(name,option,'map')]=style.map(name,query_opt=option)
            if dark:
                if options:style.configure(name,**options)
                if maps:style.map(name,**maps)
            else:
                values={option:(light or {}).get(option,saved[(name,option)]) for option in options or {}}
                if values:style.configure(name,**{k:v for k,v in values.items() if v})
                for option in maps or {}:
                    value=saved[(name,option,'map')] or saved.get(('.',option,'map'))
                    if value:style.map(name,**{option:value})
        frame={'bordercolor':edge,'lightcolor':lit,'darkcolor':shade}
        paint('.',maps={'background':[('disabled',bg),('active',thumb)]})
        for name in ('TButton','TEntry','TCombobox','TSpinbox','TScrollbar','TScale','Treeview','Treeview.Heading','TCheckbutton','TRadiobutton','TLabelframe','TNotebook','TSeparator'):
            paint(name,frame)
        paint('TNotebook.Tab',{**frame,'background':field},{'background':[('selected',thumb),(field,)],'lightcolor':[('selected',lit),(shade,)]})
        paint('TButton',maps={'lightcolor':[('pressed',shade)],'darkcolor':[('pressed',shade)]})
        paint('TScrollbar',{'troughcolor':trough,'arrowcolor':fg},{'background':[('disabled',shade),('active',hover),(thumb,)]},light={'arrowcolor':'#000000'})
        paint('TScale',{'troughcolor':trough},{'background':[('disabled',thumb),('active','#55606f'),(hover,)]})
        paint('TSeparator',maps={'background':[(edge,)]})
        paint('TCombobox',maps={'background':[('active',hover),('pressed',hover),(thumb,)],'bordercolor':[('focus',hover)]})
        paint('TSpinbox',{'fieldbackground':field,'arrowcolor':fg},{'background':[('readonly',field),(thumb,)],'bordercolor':[('focus',hover)]},light={'fieldbackground':'#ffffff','arrowcolor':'#000000'})
        paint('TEntry',maps={'background':[('readonly',field)],'bordercolor':[('focus',hover)],'lightcolor':[('focus',edge)]})
        paint('Treeview.Heading',maps={'background':[('active',thumb)]})
        for name in ('TCheckbutton','TRadiobutton'):
            paint(name,{'indicatorbackground':field,'indicatorforeground':fg},{'indicatorbackground':[('pressed',thumb),('disabled',bg)],'indicatorforeground':[('disabled','#999999')]})

    def export_settings(self):
        path=filedialog.asksaveasfilename(parent=self.root,defaultextension='.json',initialfile='NicoLive-settings.json')
        if path:self.file_action(lambda:self.store.export_settings(path),tr('設定を書き出しました（ログイン情報は含みません）。'))
    def import_settings(self):
        path=filedialog.askopenfilename(parent=self.root,filetypes=[(tr('設定'),'*.json')])
        if path:self.file_action(lambda:self.apply_settings(self.store.import_settings(path)),tr('設定を読み込みました。'))
    def restore_settings(self):
        def restore():self.store.restore_backup();self.apply_settings(self.store.load_settings())
        self.file_action(restore,tr('設定のバックアップを復元しました。'))
    def export_diagnostics(self):
        path=filedialog.asksaveasfilename(parent=self.root,defaultextension='.json',initialfile='NicoLive-diagnostics.json')
        if path:self.file_action(lambda:self.store.export_diagnostics(path,{'job_count':len(self.jobs),'running_count':sum(j['controller'].busy for j in self.jobs.values())}),tr('診断情報を書き出しました。'))
    def file_action(self,action,success):
        try:action();self.status.set(success)
        except (OSError,ValueError) as exc:messagebox.showerror(tr('操作できません'),tr(str(exc)),parent=self.root)
    def preview(self):self.launch({},preview=True)
    def help(self):messagebox.showinfo(tr('使い方'),tr('番組URLを入力して再生します。\n「自動起動」で再生、「自動録画」で録画を予約できます。ソフトの起動中に実行します。\n録画は映像とコメントを別ファイルで保存し、一緒に再生します。\nコメントFPSは設定画面で数値を指定できます。\n\nプレミアム限定番組は視聴権限のあるアカウントが必要です。\n公式ギフトの演出については同梱の機能確認表をご覧ください。'),parent=self.root)
    def update_sleep(self):
        busy_nico=any(j['controller'].busy for j in self.jobs.values())
        busy_kick=any(p.running for p in self.kick_players.values())
        busy_twitcasting=any(p.running for p in self.twitcasting_players.values())
        active=bool(self.settings['inhibit_sleep'] and (busy_nico or busy_kick or busy_twitcasting))
        if active!=self.sleep.active:
            try:self.sleep.set_active(active)
            except OSError:self.status.set(tr('自動スリープの抑制を設定できませんでした。'))
    def show(self):
        if self.tray:self.tray.stop()
        self.root.deiconify()
        self.root.state('normal')
        self.root.update_idletasks()
        self.root.lift()
        while self._hidden_toplevels:
            win=self._hidden_toplevels.pop(0)
            if win.winfo_exists():win.deiconify();win.lift()
        if os.name == 'nt':
            try:
                import ctypes
                user = ctypes.windll.user32
                hwnd = user.GetParent(self.root.winfo_id())
                if hwnd:
                    user.ShowWindow(hwnd, 9)
                    user.SetForegroundWindow(hwnd)
            except Exception:
                pass
        self.root.focus_force()
    def close_requested(self):
        if self.settings['tray']:
            try:
                if not self.tray:self.tray=TrayIcon(self.show,self.quit_requested,self.root)
                if self.tray.start():
                    self._hidden_toplevels=[w for w in self.root.winfo_children() if isinstance(w,tk.Toplevel) and w.winfo_exists() and w.state()!='withdrawn']
                    for w in self._hidden_toplevels:w.withdraw()
                    self.root.withdraw();return
            except OSError:
                self.status.set(tr('通知領域に常駐できませんでした。画面を開いたままにします。終了する場合はファイルメニューを使ってください。'))
                return
        self.quit_requested()
    def quit_requested(self):
        if self.closing:return
        recording=any(j['controller'].busy and j['mode'] in ('record','both') for j in self.jobs.values())
        if recording and not messagebox.askyesno(tr('録画中です'),tr('録画を停止して終了しますか？'),parent=self.root):return
        self.closing=True
        for job in list(self.jobs.values()):self.stop_job(job)
        self.status.set(tr('保存して終了しています…'));self.exit_deadline=time.monotonic()+8;self.finish_exit()
    def finish_exit(self):
        if any(j['controller'].busy for j in self.jobs.values()) and time.monotonic()<self.exit_deadline:
            self.root.after(100,self.finish_exit);return
        self.shutdown()
    def shutdown(self):
        if self.closed:return
        self.root._window_memory.capture_all();self.root._window_memory.flush()
        self.closed=True;self.stop_event.set();self.save_state()
        if self.tray:self.tray.stop()
        if self.webpush:self.webpush.stop()
        if self.kick_watcher:self.kick_watcher.stop()
        if self.twitcasting_watcher:self.twitcasting_watcher.stop()
        for player in list(self.kick_players.values()):player.stop()
        for player in list(self.twitcasting_players.values()):player.stop()
        if self.twitcasting_panel:self.twitcasting_panel.close()
        if self.kick_discovery:self.kick_discovery.close();self.kick_discovery=None
        if self.kick_rewards_window:self.kick_rewards_window.close();self.kick_rewards_window=None
        if self.kick_panel:self.kick_panel.close()
        self.sleep.close()
        for ident in list(self.game_windows):self.close_game(ident)
        for job in self.jobs.values():job['controller'].close()
        if self.account:self.account.close()
        instance_event=getattr(self.root,'_instance_event',None)
        if instance_event and os.name=='nt':
            import ctypes
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(instance_event))
            self.root._instance_event=None
        self.root.destroy()

def main():
    instance_event=None
    if os.name=='nt':
        import ctypes
        try:ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:pass
        kernel=ctypes.WinDLL('kernel32',use_last_error=True)
        kernel.CreateEventW.argtypes=[ctypes.c_void_p,ctypes.c_int,ctypes.c_int,ctypes.c_wchar_p]
        kernel.CreateEventW.restype=ctypes.c_void_p
        kernel.SetEvent.argtypes=[ctypes.c_void_p]
        kernel.CloseHandle.argtypes=[ctypes.c_void_p]
        instance_event=kernel.CreateEventW(None,0,0,'Local\\NicoLiveStudio_SingleInstance')
        if instance_event and ctypes.get_last_error()==183:
            slug=kick_slug_from_argv(sys.argv)
            user=twitcasting_user_from_argv(sys.argv)
            lv=nico_program_from_argv(sys.argv)
            if slug or user or lv:
                try:
                    from .preferences import PreferenceStore
                    store=PreferenceStore();store.directory.mkdir(parents=True,exist_ok=True)
                    if slug:(store.directory/'kick-play-request.txt').write_text(slug,encoding='utf-8')
                    if user:(store.directory/'twitcasting-play-request.txt').write_text(user,encoding='utf-8')
                    if lv:(store.directory/'nico-play-request.txt').write_text(lv,encoding='utf-8')
                except OSError:pass
            kernel.SetEvent(instance_event)
            kernel.CloseHandle(instance_event)
            return
    root=tk.Tk()
    if instance_event:root._instance_event=instance_event
    root._kick_play_slug=kick_slug_from_argv(sys.argv)
    root._twitcasting_play_user=twitcasting_user_from_argv(sys.argv)
    root._nico_play_program=nico_program_from_argv(sys.argv)
    StudioApp(root);root.mainloop()

def kick_slug_from_argv(argv):
    for arg in argv[1:]:
        if isinstance(arg,str) and arg.startswith('nicoview://kick/'):
            return parse_slug(arg[len('nicoview://kick/'):].strip('/'))
    return ''

def nico_program_id(value):
    """'lv123' from 'lv123', a watch URL or ''; '' when there is none."""
    match=re.search(r'(?<![A-Za-z0-9])(lv[0-9]{1,15})(?![0-9])',str(value or ''))
    return match.group(1) if match else ''

def nico_program_from_argv(argv):
    for arg in argv[1:]:
        if isinstance(arg,str) and arg.startswith('nicoview://nico/'):
            return nico_program_id(arg[len('nicoview://nico/'):].strip('/'))
    return ''

def twitcasting_user_from_argv(argv):
    for arg in argv[1:]:
        if isinstance(arg,str) and arg.startswith('nicoview://twitcasting/'):
            return parse_twitcasting_user(arg[len('nicoview://twitcasting/'):].strip('/'))
    return ''
