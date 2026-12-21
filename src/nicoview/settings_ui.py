"""Settings and first-run dialogs; parent applies saved changes to live jobs."""
from .i18n import LANGUAGES, tr
import os
from pathlib import Path
import tkinter as tk
from tkinter import ttk,filedialog,messagebox
from tkinter import font as tkfont
from .settings import LOGIN_BROWSERS, clean_settings
from .layout import fit_window, ScrollPage, PageFrame

class _SettingsBase(PageFrame):
    def _init_form(self,root,settings,on_save):
        self.transient(root); self.settings=clean_settings(settings); self.on_save=on_save
        self.variables={}; self.texts={}; self.choice_maps={}
    def _entry(self,page,key,label,directory=False,file=False):
        row=page.grid_size()[1]; variable=tk.StringVar(value=str(self.settings[key])); self.variables[key]=variable
        ttk.Label(page,text=label).grid(row=row,column=0,sticky='w',pady=5,padx=(0,12))
        ttk.Entry(page,textvariable=variable).grid(row=row,column=1,sticky='ew',pady=5)
        if directory or file:
            def choose():
                value=filedialog.askdirectory(parent=self) if directory else filedialog.askopenfilename(parent=self)
                if value: variable.set(value)
            ttk.Button(page,text=tr('参照'),command=choose).grid(row=row,column=2,padx=5)
    def _slider(self,page,key,label,low,high,step=1):
        row=page.grid_size()[1]; digits=0 if step==1 else 1
        current=float(self.settings[key]); low=min(low,current); high=max(high,current)
        variable=tk.DoubleVar(value=current); self.variables[key]=variable
        ttk.Label(page,text=label).grid(row=row,column=0,sticky='w',pady=5,padx=(0,12))
        box=ttk.Frame(page); box.grid(row=row,column=1,sticky='ew',pady=5); box.columnconfigure(0,weight=1)
        shown=tk.StringVar(value=f'{current:.{digits}f}')
        def sync_label(*_):
            try: shown.set(f'{float(variable.get()):.{digits}f}')
            except (tk.TclError,ValueError): pass
        variable.trace_add('write',sync_label)
        def moved(value):
            rounded=round(round(float(value)/step)*step,digits); variable.set(rounded); shown.set(f'{rounded:.{digits}f}')
        ttk.Scale(box,from_=low,to=high,variable=variable,command=moved).grid(row=0,column=0,sticky='ew')
        ttk.Label(box,textvariable=shown,width=7,anchor='e').grid(row=0,column=1,padx=(10,0))
    def _font(self,page,key,label):
        row=page.grid_size()[1]; fonts=sorted({f for f in tkfont.families(self) if not f.startswith('@')})
        name=self.settings[key]
        if name not in fonts: name='Meiryo' if 'Meiryo' in fonts else (fonts[0] if fonts else name)
        v=tk.StringVar(value=name); self.variables[key]=v
        ttk.Label(page,text=label).grid(row=row,column=0,sticky='w',pady=5,padx=(0,12))
        ttk.Combobox(page,textvariable=v,values=fonts,state='readonly',height=15).grid(row=row,column=1,sticky='ew',pady=5)
    def _check(self,page,key,label):
        v=tk.BooleanVar(value=self.settings[key]); self.variables[key]=v
        ttk.Checkbutton(page,text=label,variable=v).grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='w',pady=6)
    def _choice(self,page,key,label,values):
        row=page.grid_size()[1]; v=tk.StringVar(value=self.settings[key]); self.variables[key]=v
        ttk.Label(page,text=label).grid(row=row,column=0,sticky='w',pady=5)
        ttk.Combobox(page,textvariable=v,values=values,state='readonly').grid(row=row,column=1,sticky='ew',pady=5)
    def _mapped_choice(self,page,key,label,mapping):
        row=page.grid_size()[1]
        current=mapping.get(self.settings[key],next(iter(mapping.values())))
        v=tk.StringVar(value=current); self.variables[key]=v; self.choice_maps[key]=mapping
        ttk.Label(page,text=label).grid(row=row,column=0,sticky='w',pady=5,padx=(0,12))
        ttk.Combobox(page,textvariable=v,values=tuple(mapping.values()),state='readonly').grid(row=row,column=1,sticky='ew',pady=5)
    def _textbox(self,page,key,label,height=3):
        row=page.grid_size()[1]
        ttk.Label(page,text=label).grid(row=row,column=0,sticky='nw',pady=5,padx=(0,12))
        box=tk.Text(page,height=height,width=32); box.grid(row=row,column=1,sticky='ew',pady=5)
        box.insert('1.0','\n'.join(self.settings[key])); self.texts[key]=box
    def _current_values(self):
        values=dict(self.settings); values.update({k:v.get() for k,v in self.variables.items()})
        if 'language' in self.variables:
            values['language']=next((code for code,label in LANGUAGES.items() if label==values['language']),self.settings['language'])
        for key,mapping in self.choice_maps.items():
            shown=values.get(key)
            values[key]=next((code for code,label in mapping.items() if label==shown),self.settings[key])
        values.update({k:box.get('1.0','end').strip().splitlines() for k,box in self.texts.items()})
        return values

class SettingsDialog(_SettingsBase):
    def __init__(self,root,settings,on_save):
        super().__init__(root)
        self.title(tr('設定 — NicoLive Studio')); self.geometry('760x650'); self.minsize(680,580)
        self._init_form(root,settings,on_save)
        notebook=ttk.Notebook(self); notebook.pack(fill='both',expand=True,padx=16,pady=12)
        panes={name:ScrollPage(notebook) for name in (tr('再生・コメント'),tr('録画・動作'),tr('通知'))}
        pages={name:pane.inner for name,pane in panes.items()}
        for name,pane in panes.items(): notebook.add(pane,text=name); pane.inner.columnconfigure(1,weight=1)
        self._choice(pages[tr('再生・コメント')],'ui_scale',tr('画面の拡大率 ％（再起動後に適用）'),tuple(str(n) for n in range(100,251,10)))
        self._font(pages[tr('再生・コメント')],'font',tr('コメントのフォント'))
        self._check(pages[tr('再生・コメント')],'enabled',tr('コメントを表示'))
        self._mapped_choice(pages[tr('再生・コメント')],'comment_renderer',tr('コメントの描画方式'),{
            'overlay':tr('NicoJK方式 オーバーレイ描画（共通・推奨）'),
            'osd':tr('mpv 内蔵 OSD（従来方式）'),
        })
        self._slider(pages[tr('再生・コメント')],'delay',tr('コメント受信待機 秒'),0,30,.5)
        self._slider(pages[tr('再生・コメント')],'size',tr('文字サイズ'),12,96)
        self._slider(pages[tr('再生・コメント')],'fps',tr('コメント FPS'),1,240)
        self._choice(pages[tr('再生・コメント')],'theme',tr('テーマ'),('dark','light'))
        self._language(pages[tr('再生・コメント')])
        self._slider(pages[tr('再生・コメント')],'volume',tr('音量'),0,100)
        self._check(pages[tr('再生・コメント')],'muted',tr('消音'))
        self._choice(pages[tr('再生・コメント')],'quality',tr('画質'),('best','worst','high','normal','low','audio_only','1080p','720p','480p','360p'))
        self._slider(pages[tr('再生・コメント')],'comment_offset',tr('コメント時間補正 秒 (負数は早める)'),-60,60,.5)
        self._textbox(pages[tr('再生・コメント')],'ng_words',tr('NGワード（1行に1件）'))
        self._textbox(pages[tr('再生・コメント')],'ng_users',tr('NGユーザーID（1行に1件）'))
        page=pages[tr('録画・動作')]
        self._entry(page,'recording_dir',tr('録画先'),directory=True)
        self._slider(page,'max_jobs',tr('同時処理数'),1,16)
        self._entry(page,'player_path',tr('mpv 実行ファイル'),file=True)
        self._entry(page,'ffmpeg_path',tr('FFmpeg 実行ファイル'),file=True)
        self._choice(page,'login_browser',tr('ログイン用ブラウザ'),LOGIN_BROWSERS)
        self._entry(page,'login_browser_path',tr('ログイン用ブラウザの場所（空欄で自動）'),file=True)
        self._check(page,'svp_enabled',tr('最初の再生だけ SVP を利用'))
        self._entry(page,'svp_player_path',tr('SVP用 mpv'),file=True)
        self._check(page,'reconnect',tr('切断時に再接続'))
        self._check(page,'game_topmost',tr('ニコ生ゲームの画面を最前面に表示'))
        # Laying the game over mpv's video needs Win32: elsewhere a started
        # game can only get a window of its own.
        displays={'overlay':tr('再生中の映像に重ねる（ゲーム中は背景が黒になります）')} if os.name=='nt' else {}
        displays.update({'window':tr('別ウィンドウで開く'),'off':tr('自動では表示しない（「ゲーム」ボタンで開く）')})
        self._mapped_choice(page,'game_display',tr('ニコ生ゲームが始まったとき'),displays)
        self._check(page,'inhibit_sleep',tr('処理中は自動スリープを抑制'))
        self._check(page,'startup',tr('Windows サインイン時に起動'))
        self._check(page,'tray',tr('閉じる操作で通知領域に常駐'))
        page=pages[tr('通知')]
        self._check(page,'windows_notifications',tr('Windows標準の通知を表示'))
        self._check(page,'live_notify_official',tr('フォロー中の公式番組の配信開始を通知'))
        self._check(page,'live_notify_channels',tr('登録済みチャンネルの配信開始を通知'))
        self._check(page,'live_notify_users',tr('フォロー済みユーザーの配信開始を通知'))
        self._entry(page,'sound_play',tr('予約再生の開始音 (PCM WAV)'),file=True)
        self._entry(page,'sound_record',tr('予約録画の開始音 (PCM WAV)'),file=True)
        self._slider(page,'sound_volume',tr('通知音量'),0,100)
        self._slider(page,'notification_group_seconds',tr('連続通知をまとめる秒数'),0,300)
        self._check(page,'quiet_enabled',tr('指定時間は通知音を鳴らさない'))
        self._entry(page,'quiet_start',tr('開始時刻 (HH:MM)')); self._entry(page,'quiet_end',tr('終了時刻 (HH:MM)'))
        testbar=ttk.Frame(page); testbar.grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='w',pady=8)
        ttk.Button(testbar,text=tr('再生の開始音を試す'),command=lambda:self.test_sound('play')).pack(side='left',padx=4)
        ttk.Button(testbar,text=tr('録画の開始音を試す'),command=lambda:self.test_sound('record')).pack(side='left',padx=4)
        ttk.Button(testbar,text=tr('通知を試す'),command=self.test_notification).pack(side='left',padx=4)
        ttk.Label(page,text=tr('同時刻なら時間制限なし。WAV は60秒・10MB以内。\n録画を伴う予約では録画の開始音を使います。'),wraplength=500).grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='w',pady=14)
        buttons=ttk.Frame(self,padding=(16,0,16,16)); buttons.pack(side='bottom',fill='x',before=notebook)
        ttk.Button(buttons,text=tr('キャンセル'),command=self.destroy).pack(side='right',padx=4)
        ttk.Button(buttons,text=tr('保存して適用'),command=self.save).pack(side='right',padx=4)
        for pane in panes.values():pane.refresh()
        fit_window(self,760,650,flex=notebook)
    def test_sound(self,kind):
        from .desktop import NotificationSound
        values=clean_settings(self._current_values()); values['quiet_enabled']=False; values['notification_group_seconds']=0
        if not NotificationSound().notify(kind,values):
            messagebox.showinfo(tr('通知音'), tr('PCM WAVファイルを選び、音量を1以上にしてください。'),parent=self)
    def test_notification(self):
        from .desktop import WindowsNotification
        values=clean_settings(self._current_values()); values['windows_notifications']=True; values['notification_group_seconds']=0
        if not WindowsNotification().notify(tr('NicoLive Studio'),tr('Windows標準の通知テストです。'),values):
            messagebox.showinfo(tr('通知'),tr('Windows標準の通知を表示できませんでした。Windowsの通知設定を確認してください。'),parent=self)
    def _language(self,page):
        row=page.grid_size()[1]
        variable=tk.StringVar(value=LANGUAGES[self.settings['language']])
        self.variables['language']=variable
        ttk.Label(page,text=tr('言語（再起動後に適用）')).grid(row=row,column=0,sticky='w',pady=5)
        ttk.Combobox(page,textvariable=variable,values=tuple(LANGUAGES.values()),state='readonly').grid(row=row,column=1,sticky='ew',pady=5)
    def save(self):
        values=self._current_values()
        try:
            for key in ('size','fps','volume','max_jobs','sound_volume','notification_group_seconds'): int(values[key])
            float(values['comment_offset']); float(values['delay'])
            for key in ('quiet_start','quiet_end'):
                h,m=map(int,values[key].split(':'))
                if not (0<=h<24 and 0<=m<60): raise ValueError()
            for key in ('sound_play','sound_record'):
                if values[key]:
                    from .desktop import scaled_wav
                    scaled_wav(values[key],values['sound_volume'])
            self.on_save(clean_settings(values))
        except Exception as exc:
            messagebox.showerror(tr('設定を保存できません'),tr('入力値とファイルを確認してください。\n{0}').format(tr(str(exc))),parent=self); return
        self.destroy()

class KickSettingsDialog(_SettingsBase):
    def __init__(self,root,settings,on_save,on_login=None,on_logout=None,logged_in=None):
        super().__init__(root)
        self.title(tr('Kick専用設定 — NicoLive Studio')); self.geometry('800x700'); self.minsize(700,580)
        self._init_form(root,settings,on_save)
        self._on_login=on_login; self._on_logout=on_logout; self._logged_in=logged_in
        notebook=ttk.Notebook(self); notebook.pack(fill='both',expand=True,padx=16,pady=12)
        panes={name:ScrollPage(notebook) for name in (tr('プレイヤー・madVR・SVP'),tr('コメント・NG'),tr('通知・一覧'))}
        pages={name:pane.inner for name,pane in panes.items()}
        for name,pane in panes.items(): notebook.add(pane,text=name); pane.inner.columnconfigure(1,weight=1)
        self._build_player_page(pages[tr('プレイヤー・madVR・SVP')])
        self._build_comment_page(pages[tr('コメント・NG')])
        self._build_notify_page(pages[tr('通知・一覧')])
        buttons=ttk.Frame(self,padding=(16,0,16,16)); buttons.pack(side='bottom',fill='x',before=notebook)
        ttk.Button(buttons,text=tr('キャンセル'),command=self.destroy).pack(side='right',padx=4)
        ttk.Button(buttons,text=tr('保存して適用'),command=self.save).pack(side='right',padx=4)
        self.bind('<FocusIn>',lambda e:self._on_focus() if e.widget is self else None,add='+')
        for pane in panes.values():pane.refresh()
        fit_window(self,800,700,flex=notebook)
    def _on_focus(self):
        self._refresh_login_status()
        self.refresh_kick_status()
    def _build_player_page(self,page):
        status_box=ttk.LabelFrame(page,text=tr('連携状態（MPC-BE / madVR / SVP）'),padding=10)
        status_box.grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='ew',pady=(0,10))
        self.kick_status_mpc=tk.StringVar(self)
        self.kick_status_madvr=tk.StringVar(self)
        self.kick_status_svp=tk.StringVar(self)
        for var in (self.kick_status_mpc,self.kick_status_madvr,self.kick_status_svp):
            ttk.Label(status_box,textvariable=var,wraplength=660).pack(anchor='w',pady=2)
        tools=ttk.Frame(status_box); tools.pack(anchor='w',pady=(8,0))
        ttk.Button(tools,text=tr('状態を更新'),command=self.refresh_kick_status).pack(side='left',padx=(0,4))
        ttk.Button(tools,text=tr('MPC-BEを自動検出'),command=self.detect_kick_mpc).pack(side='left',padx=4)
        ttk.Button(tools,text=tr('SVP Manager を起動'),command=self.launch_svp_manager).pack(side='left',padx=4)
        ttk.Button(tools,text=tr('madVR を登録（管理者）'),command=self.register_madvr).pack(side='left',padx=4)
        ttk.Button(tools,text=tr('MPC-BEに設定を今すぐ反映'),command=self.apply_kick_mpc_now).pack(side='left',padx=4)
        self._entry(page,'kick_mpc_be_path',tr('Kick用 MPC-BE 実行ファイル（空欄で自動検出）'),file=True)
        self._check(page,'kick_auto_reload_subtitles',tr('再生時にMPC-BEの字幕自動再読込を有効にする（ASS字幕方式で使用）'))
        self._mapped_choice(page,'kick_video_renderer',tr('MPC-BE 描画エンジン'),{
            'keep':tr('MPC-BEの設定のまま'),
            'madvr':tr('madVR（高画質レンダラー）'),
            'mpcvr':tr('MPC Video Renderer'),
        })
        self._mapped_choice(page,'kick_svp_mode',tr('SVP フレーム補間'),{
            'keep':tr('MPC-BEの設定のまま'),
            'first':tr('最初の 1 本だけ SVP を使う（推奨）'),
            'all':tr('すべての再生で SVP を使う'),
            'off':tr('SVP を使わない'),
        })
        self._mapped_choice(page,'kick_svp_filter',tr('SVP フィルタの種類'),{
            'avisynth':tr('AviSynth Filter（標準・安定）'),
            'vapoursynth':tr('VapourSynth Filter（RIFE AI対応）'),
        })
        self._check(page,'kick_svp_auto_start',tr('再生時に SVP Manager を自動で起動する'))
        self._entry(page,'kick_svp_manager_path',tr('SVP Manager 実行ファイル（空欄で自動検出）'),file=True)
        self._check(page,'kick_fullscreen',tr('フルスクリーンで再生を開始する'))
        self._slider(page,'kick_monitor',tr('再生するモニター番号（0 で既定）'),0,4)
        self._check(page,'kick_auto_recover',tr('再生が止まったら自動で再接続する'))
        self._check(page,'kick_close_on_end',tr('配信が終わったら MPC-BE を閉じる'))
        ttk.Label(page,text=tr('再生開始時に描画エンジン・字幕自動再読込・SVP外部フィルタをMPC-BEへ反映します。設定変更時はMPC-BEを閉じた状態で保存すると確実です。'),wraplength=640).grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='w',pady=10)
        self.refresh_kick_status()
    def _build_comment_page(self,page):
        bar=ttk.Frame(page); bar.grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='w',pady=(0,8))
        ttk.Button(bar,text=tr('ニコ生のコメント設定を取り込む'),command=self.copy_nico_comment_settings).pack(side='left')
        self._font(page,'kick_comment_font',tr('コメントのフォント'))
        self._check(page,'kick_comments_enabled',tr('コメントを表示'))
        self._slider(page,'kick_comment_delay',tr('コメント受信待機 秒'),0,30,.5)
        self._slider(page,'kick_comment_size',tr('文字サイズ'),12,120)
        self._slider(page,'kick_comment_fps',tr('コメント FPS'),1,240)
        self._mapped_choice(page,'kick_comment_renderer',tr('コメントの描画方式'),{
            'overlay':tr('NicoJK方式 オーバーレイ描画（共通・推奨）'),
            'ass':tr('MPC-BE ASS字幕（従来方式）'),
        })
        self._mapped_choice(page,'kick_comment_mode',tr('コメントの表示方法'),{
            'flow':tr('横に流す（ニコ生風）'),
            'bottom':tr('画面下に表示'),
        })
        self._slider(page,'kick_comment_duration',tr('Kickコメントの表示秒数'),2,20,.5)
        self._slider(page,'kick_comment_lanes',tr('Kickコメントの行数'),4,24)
        self._slider(page,'kick_comment_opacity',tr('Kickコメントの不透明度 ％'),10,100)
        self._slider(page,'kick_comment_outline',tr('Kickコメントの縁取りの太さ'),0,8)
        self._check(page,'kick_comment_show_author',tr('投稿者名も表示する（名前: コメント）'))
        self._check(page,'kick_comment_show_emotes',tr('エモート表記（:emote:）を表示する'))
        self._check(page,'kick_show_special',tr('ギフト・サブスク・ポイント交換などの特別な通知もコメントに流す'))
        self._check(page,'kick_use_shared_ng_words',tr('ニコ生のNGワードもKickに適用する'))
        self._textbox(page,'kick_ng_words',tr('Kick用 NGワード（1行に1件）'))
        self._textbox(page,'kick_ng_users',tr('Kick用 NGユーザー名（1行に1件）'))
    def copy_nico_comment_settings(self):
        self.variables['kick_comment_font'].set(self.settings['font'])
        self.variables['kick_comments_enabled'].set(bool(self.settings['enabled']))
        self.variables['kick_comment_delay'].set(float(self.settings['delay']))
        self.variables['kick_comment_size'].set(max(12,min(120,round(self.settings['size']*1.5))))
        self.variables['kick_comment_fps'].set(int(self.settings['fps']))
        existing=self.texts['kick_ng_words'].get('1.0','end').strip().splitlines()
        merged=list(dict.fromkeys([w for w in existing if w.strip()]+list(self.settings['ng_words'])))
        self.texts['kick_ng_words'].delete('1.0','end')
        self.texts['kick_ng_words'].insert('1.0','\n'.join(merged))
        messagebox.showinfo(tr('Kick専用設定'),tr('ニコ生のコメント設定（フォント・表示・受信待機・文字サイズ換算・FPS・NGワード）を取り込みました。「保存して適用」で確定します。'),parent=self)
    def _build_notify_page(self,page):
        from .kick import LANGUAGES as KICK_LANGUAGES
        self._check(page,'kick_notify',tr('フォロー中の配信開始を通知（クリックで再生）'))
        self._check(page,'kick_watch_tracking',tr('MPC-BEでの再生中にKickの視聴時間（レベル・スタンプ報酬）を進める（要ログイン）'))
        self._check(page,'kick_auto_claim_rewards',tr('スタンプ報酬の視聴条件を達成したら自動で受け取って通知する'))
        lang_map={'':tr('すべて（指定なし）')}
        for code in KICK_LANGUAGES: lang_map[code]=code
        self._mapped_choice(page,'kick_default_language',tr('人気配信の既定の言語フィルタ'),lang_map)
        if self._on_login or self._on_logout:
            acct=ttk.LabelFrame(page,text=tr('Kick アカウント'),padding=10)
            acct.grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='ew',pady=(10,6))
            self.kick_login_status=tk.StringVar(self)
            ttk.Label(acct,textvariable=self.kick_login_status).pack(anchor='w',pady=(0,6))
            row=ttk.Frame(acct); row.pack(anchor='w')
            if self._on_login:
                ttk.Button(row,text=tr('Kickにログイン'),command=self._do_login).pack(side='left',padx=(0,6))
            if self._on_logout:
                ttk.Button(row,text=tr('Kickからログアウト'),command=self._do_logout).pack(side='left')
            self._refresh_login_status()
        ttk.Label(page,text=tr('Kickはライブ配信の再生・コメント・通知に対応しています（最高画質固定、録画・VOD・サブ限定は対象外）。\n配信開始通知を使うには、Windows標準の通知を有効にしたうえでKickにログインしてください。'),wraplength=640).grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='w',pady=10)
    def _refresh_login_status(self):
        if not hasattr(self,'kick_login_status'): return
        signed=bool(self._logged_in()) if callable(self._logged_in) else False
        self.kick_login_status.set(tr('ログイン状態: ログイン済み') if signed else tr('ログイン状態: 未ログイン'))
    def _do_login(self):
        if self._on_login: self._on_login()
    def _do_logout(self):
        if self._on_logout: self._on_logout()
        self._refresh_login_status()
    def refresh_kick_status(self):
        from .kick import MPC_RENDERER_MADVR, MPC_RENDERER_MPCVR, inspect_kick_environment
        probe=dict(self.settings)
        for key in ('kick_mpc_be_path','kick_svp_manager_path'):
            if key in self.variables:
                probe[key]=self.variables[key].get().strip()
        env=inspect_kick_environment(probe)
        if env['mpc_found']:
            rcode=env['mpc_video_renderer']
            if rcode==MPC_RENDERER_MADVR: rname='madVR'
            elif rcode==MPC_RENDERER_MPCVR: rname='MPC Video Renderer'
            elif rcode is None: rname=tr('未設定')
            else: rname=tr('EVR / その他 ({0})').format(rcode)
            reload_label=tr('有効') if env['mpc_auto_reload'] is True else (tr('無効') if env['mpc_auto_reload'] is False else tr('未設定'))
            running_note=tr('（起動中）') if env['mpc_running'] else ''
            self.kick_status_mpc.set(tr('MPC-BE: 検出済み ({0}) / 描画: {1} / 字幕自動再読込: {2}{3}').format(
                env['mpc_path'],rname,reload_label,running_note))
        else:
            self.kick_status_mpc.set(tr('MPC-BE: 未検出（場所を指定するか導入してください）'))
        if env['madvr_registered']:
            self.kick_status_madvr.set(tr('madVR: 登録済み ({0})').format(env['madvr_ax']))
        elif env['madvr_ax']:
            self.kick_status_madvr.set(tr('madVR: 未登録（{0} を検出・「madVR を登録」で有効化できます）').format(env['madvr_ax']))
        else:
            self.kick_status_madvr.set(tr('madVR: 未検出'))
        if env['svp_found']:
            run_state=tr('起動中') if env['svp_running'] else tr('停止中')
            avail='/'.join(name for name,ax in (('AviSynth',env['avisynth_ax']),('VapourSynth',env['vapoursynth_ax'])) if ax) or tr('フィルタ未検出')
            ext=', '.join(f"{item['name']}({tr('有効') if item['enabled'] else tr('無効')})" for item in env['mpc_svp_filters']) or tr('未登録')
            self.kick_status_svp.set(tr('SVP 4: 検出済み（SVP Manager: {0} / 利用可能: {1} / MPC-BE外部フィルタ: {2}）').format(
                run_state,avail,ext))
        else:
            self.kick_status_svp.set(tr('SVP 4: 未検出'))
    def detect_kick_mpc(self):
        from .kick import find_mpc_be
        found=find_mpc_be()
        if found:
            self.variables['kick_mpc_be_path'].set(found)
            self.refresh_kick_status()
        else:
            messagebox.showinfo(tr('MPC-BE'),tr('MPC-BEが見つかりませんでした。「参照」から mpc-be64.exe を指定してください。'),parent=self)
    def launch_svp_manager(self):
        from .kick import KickError, start_svp_manager
        configured=self.variables['kick_svp_manager_path'].get().strip()
        try:
            started=start_svp_manager(configured)
        except KickError as exc:
            messagebox.showerror(tr('SVP Manager'),tr(str(exc)),parent=self); return
        if not started:
            messagebox.showinfo(tr('SVP Manager'),tr('SVP Manager はすでに起動しています。'),parent=self)
            self.refresh_kick_status()
            return
        self.after(700,lambda:self.refresh_kick_status() if self.winfo_exists() else None)
    def register_madvr(self):
        from .kick import _is_player_64bit, find_mpc_be, register_madvr_admin
        mpc=self.variables['kick_mpc_be_path'].get().strip() or find_mpc_be()
        ok,msg=register_madvr_admin(prefer_64=_is_player_64bit(mpc))
        if not ok:
            messagebox.showwarning(tr('madVR 登録'),tr(msg),parent=self); return
        self.after(1500,lambda:self.refresh_kick_status() if self.winfo_exists() else None)
    def apply_kick_mpc_now(self):
        from .kick import configure_mpc_be, is_mpc_be_running
        if is_mpc_be_running():
            messagebox.showwarning(tr('MPC-BEが起動中です'),tr('MPC-BEは終了時に設定を上書きするため、MPC-BEをすべて閉じてから反映してください。'),parent=self)
            self.refresh_kick_status()
            return
        values=clean_settings(self._current_values())
        warnings=configure_mpc_be(values,values.get('kick_mpc_be_path',''),is_first_stream=True)
        self.refresh_kick_status()
        if warnings:
            messagebox.showwarning(tr('MPC-BE連携'),'\n'.join(tr(w) for w in warnings),parent=self)
        else:
            messagebox.showinfo(tr('MPC-BE連携'),tr('MPC-BEの設定を更新しました。'),parent=self)
    def save(self):
        values=self._current_values()
        try:
            for key in ('kick_monitor','kick_comment_size','kick_comment_lanes',
                        'kick_comment_opacity','kick_comment_outline','kick_comment_fps'):
                int(values[key])
            float(values['kick_comment_duration']); float(values['kick_comment_delay'])
            self.on_save(clean_settings(values))
        except Exception as exc:
            messagebox.showerror(tr('設定を保存できません'),tr('入力値とファイルを確認してください。\n{0}').format(tr(str(exc))),parent=self); return
        self.destroy()

class TwitCastingSettingsDialog(_SettingsBase):
    def __init__(self,root,settings,on_save,api_configured=None,logged_in=None,
                 on_open_login=None,on_open_discovery=None):
        super().__init__(root)
        self.title(tr('ツイキャス専用設定 — NicoLive Studio')); self.geometry('700x560'); self.minsize(600,480)
        self._init_form(root,settings,on_save)
        self._api_configured=api_configured; self._logged_in=logged_in
        self._on_open_login=on_open_login; self._on_open_discovery=on_open_discovery
        pane=ScrollPage(self); pane.pack(fill='both',expand=True,padx=16,pady=12)
        page=pane.inner; page.columnconfigure(1,weight=1)
        self._check(page,'twitcasting_comments_enabled',tr('ツイキャスのコメントを表示'))
        self._check(page,'twitcasting_items_enabled',tr('ツイキャスのアイテムを表示'))
        self._check(page,'twitcasting_notify',tr('サポート中のツイキャス配信開始を通知（クリックで再生）'))
        self._check(page,'twitcasting_svp_enabled',tr('最初の再生だけ SVP を利用'))
        self._mapped_choice(page,'twitcasting_quality',tr('優先画質'),{
            'high':tr('高画質（high・既定）'),
            'medium':tr('標準画質（medium）'),
            'low':tr('低画質（low）'),
        })
        status_box=ttk.LabelFrame(page,text=tr('ログイン・API状態'),padding=10)
        status_box.grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='ew',pady=(12,6))
        self.tc_api_status=tk.StringVar(self)
        self.tc_login_status=tk.StringVar(self)
        ttk.Label(status_box,textvariable=self.tc_api_status).pack(anchor='w',pady=2)
        ttk.Label(status_box,textvariable=self.tc_login_status).pack(anchor='w',pady=2)
        row=ttk.Frame(status_box); row.pack(anchor='w',pady=(8,0))
        ttk.Button(row,text=tr('状態を更新'),command=self.refresh_status).pack(side='left',padx=(0,6))
        if self._on_open_login:
            ttk.Button(row,text=tr('ログイン窓を開く'),command=self._on_open_login).pack(side='left',padx=(0,6))
        if self._on_open_discovery:
            ttk.Button(row,text=tr('番組を探す（API設定）を開く'),command=self._on_open_discovery).pack(side='left')
        ttk.Label(page,text=tr('ツイキャスはライブ配信の再生・コメント・アイテム表示・通知に対応しています（録画・アーカイブ・合言葉・メンバー限定は対象外）。\nコメントのフォント・文字サイズ・NG設定は一般設定と共通です。'),wraplength=620).grid(row=page.grid_size()[1],column=0,columnspan=3,sticky='w',pady=10)
        buttons=ttk.Frame(self,padding=(16,0,16,16)); buttons.pack(side='bottom',fill='x',before=pane)
        ttk.Button(buttons,text=tr('キャンセル'),command=self.destroy).pack(side='right',padx=4)
        ttk.Button(buttons,text=tr('保存して適用'),command=self.save).pack(side='right',padx=4)
        self.refresh_status()
        self.bind('<FocusIn>',lambda e:self.refresh_status() if e.widget is self else None,add='+')
        pane.refresh(); fit_window(self,700,560,flex=pane)
    def refresh_status(self):
        api_ok=bool(self._api_configured()) if callable(self._api_configured) else False
        signed=bool(self._logged_in()) if callable(self._logged_in) else False
        self.tc_api_status.set(
            tr('API設定（ClientID / ClientSecret）: 登録済み') if api_ok
            else tr('API設定（ClientID / ClientSecret）: 未登録'))
        self.tc_login_status.set(
            tr('ログイン状態: ログイン済み') if signed else tr('ログイン状態: 未ログイン'))
    def save(self):
        values=self._current_values()
        try:
            self.on_save(clean_settings(values))
        except Exception as exc:
            messagebox.showerror(tr('設定を保存できません'),tr('入力値とファイルを確認してください。\n{0}').format(tr(str(exc))),parent=self); return
        self.destroy()

class FirstRunGuide(tk.Toplevel):
    def __init__(self,root,settings,on_save,on_login):
        super().__init__(root); self.title(tr('NicoLive Studio へようこそ')); self.geometry('680x420'); self.transient(root)
        self.settings=clean_settings(settings)
        pane=ScrollPage(self);pane.pack(fill='both',expand=True);body=pane.inner;body.columnconfigure(0,weight=1)
        ttk.Label(body,text=tr('はじめの設定'),font=('Meiryo',18,'bold')).grid(row=0,column=0,sticky='w',pady=(0,12))
        ttk.Label(body,text=tr('視聴に使うアカウントと録画先を設定します。\nあとから設定メニューで変更できます。')).grid(row=1,column=0,sticky='w',pady=8)
        self.folder=tk.StringVar(value=self.settings['recording_dir'])
        ttk.Entry(body,textvariable=self.folder).grid(row=2,column=0,sticky='ew')
        def browse():
            path=filedialog.askdirectory(parent=self)
            if path: self.folder.set(path)
        ttk.Button(body,text=tr('録画先を選択'),command=browse).grid(row=2,column=1,padx=8)
        self.paths={}
        for index,(key,label) in enumerate((('player_path',tr('mpv 実行ファイル')),('ffmpeg_path',tr('FFmpeg 実行ファイル'))),3):
            variable=tk.StringVar(value=self.settings[key]); self.paths[key]=variable
            row=ttk.Frame(body); row.grid(row=index,column=0,columnspan=2,sticky='ew',pady=6)
            ttk.Label(row,text=label).pack(side='left')
            ttk.Entry(row,textvariable=variable).pack(side='left',fill='x',expand=True,padx=8)
            def choose(v=variable):
                types=[(tr('実行ファイル'),'*.exe'),(tr('すべて'),'*.*')] if os.name=='nt' else [(tr('すべて'),'*.*')]
                path=filedialog.askopenfilename(parent=self,filetypes=types)
                if path: v.set(path)
            ttk.Button(row,text=tr('参照'),command=choose).pack(side='right')
        ttk.Button(body,text=tr('ログインを設定'),command=on_login).grid(row=5,column=0,sticky='w',pady=16)
        def finish():
            values=dict(self.settings); values.update(recording_dir=self.folder.get(),first_run_complete=True); values.update({k:v.get() for k,v in self.paths.items()})
            on_save(clean_settings(values)); self.destroy()
        ttk.Button(body,text=tr('この設定で始める'),command=finish).grid(row=6,column=0,sticky='e',pady=8)

        pane.refresh();fit_window(self,680,420,flex=pane)
