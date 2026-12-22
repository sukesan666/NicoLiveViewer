"""Tk selectors: network and image decoding run off the Tk thread."""
from .i18n import tr
from pathlib import Path
import os
import re
import queue
import subprocess
import threading
from concurrent.futures import Future
import tkinter as tk
from tkinter import ttk, messagebox
from datetime import datetime
from .catalog import Catalog, CatalogError, thumbnail_bytes
from .thumbnail_cache import THUMBNAIL_LIMIT
from .layout import enable_tree_sorting, fit_window, zoom_container, zoom_factor, ScrollableTree, PageFrame
import webbrowser
from .url import web_url_for_item

def thumbnail_png(raw,ffmpeg_path):
    if not raw or len(raw)>2*1024*1024 or not ffmpeg_path or not Path(ffmpeg_path).is_file():return None
    args=[str(ffmpeg_path),'-nostdin','-hide_banner','-loglevel','error','-max_alloc','33554432',
          '-protocol_whitelist','pipe','-f','image2pipe','-i','pipe:0','-frames:v','1',
          '-vf','scale=96:54:force_original_aspect_ratio=decrease,pad=96:54:(ow-iw)/2:(oh-ih)/2',
          '-f','image2pipe','-vcodec','png','pipe:1']
    try:
        result=subprocess.run(args,input=raw,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=8,
                              creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if result.returncode==0 and len(result.stdout)<65536 and result.stdout.startswith(b'\x89PNG'):return result.stdout
    except (OSError,subprocess.TimeoutExpired):pass
    return None


class _Selector:
    def __init__(self, root, cookies, on_select, schedule=False,ffmpeg_path='',schedule_mode=None,on_reservations=None,reserved_keys=None,on_uncheck=None,
                 list_rules=None,remove_rule=None,search_rules=None):
        self.on_select=on_select
        # Saved official tag / keyword rules: listed in their tabs when the
        # input is empty, and deleted from there (list_rules(kind) -> dicts).
        self.list_rules=list_rules;self.remove_rule=remove_rule;self.search_rules=search_rules;self.rule_rows={}
        # When both are given, a checkbox mirrors a saved reservation (check = reserve, uncheck = cancel).
        self.reserved_keys=reserved_keys;self.on_uncheck=on_uncheck
        self.ffmpeg_path=ffmpeg_path
        self.cookies=[dict(c) for c in cookies]
        self.schedule=schedule
        self.schedule_mode=(schedule_mode or 'play') if schedule else schedule_mode
        self.window=PageFrame(root)
        self.window.title(tr('予約') if schedule else tr('番組を探す'))
        self.window.geometry('1000x680')
        self.window.minsize(740,440)
        self.events=queue.Queue();self.generation=0;self.closed=False
        self.cancel=threading.Event();self.rows={};self.images={};self.checked=set();self.checked_play=set();self.checked_record=set();self._session_toggled={}
        self._load_pending=None;self._force_pending=False;self._poll_after=None
        self._loading_key=None;self._loaded_key=None;self._active_key=None
        self.visible_keys=()
        self._list_lock=threading.Lock();self._list_inflight={}
        self.window.protocol('WM_DELETE_WINDOW',self.close)
        self.window.bind('<Destroy>',self._destroyed,add='+')
        actions_row=ttk.Frame(self.window)
        actions_row.pack(side='top',fill='x',padx=10,pady=(10,0))
        content=zoom_container(self.window,always=True)
        self.book=ttk.Notebook(content);self.book.pack(fill='x',padx=10,pady=(10,4))
        self.tabs=[(tr('フォローユーザー'),'followed_users'),(tr('フォロー中チャンネル'),'followed_channels'),(tr('今後7日・公式'),'official_week'),(tr('公式タグ'),'official_tag'),(tr('公式キーワード'),'keyword'),(tr('検索'),'search'),('URL / チャンネル','url')] if schedule else [(tr('フォロー中のユーザー'),'following_live_users'),(tr('フォロー中チャンネル'),'followed_channels'),(tr('ユーザーとチャンネルのランキング'),'ranking'),(tr('放送中の公式'),'official_live'),(tr('見逃し'),'missed'),(tr('検索'),'search')]
        for label,_ in self.tabs:self.book.add(ttk.Frame(self.book),text=label)
        self._search_bar=ttk.Frame(content)
        self.query=tk.StringVar()
        self.entry=ttk.Entry(self._search_bar,textvariable=self.query)
        self.entry.pack(side='left',fill='x',expand=True)
        self.entry.bind('<Return>',lambda e:self.request_load(force=True))
        ttk.Button(self._search_bar,text=tr('検索'),command=lambda:self.request_load(force=True)).pack(side='left',padx=(8,0))
        self._rule_delete_button=ttk.Button(self._search_bar,text=tr('選択した登録を削除'),command=lambda:self.delete_rules(self.tree.selection()))
        self._rule_search_button=ttk.Button(self._search_bar,text=tr('今すぐ登録'),command=self.search_rules_now)
        self.status=tk.StringVar(value='')
        self._status_label=ttk.Label(content,textvariable=self.status,wraplength=940)
        self._status_label.pack(fill='x',padx=10,pady=4)
        ttk.Style(self.window).configure('Discovery.Treeview',rowheight=int(62*zoom_factor(self.window)))
        body=ScrollableTree(content,columns=('play','record','author','start','status'),style='Discovery.Treeview',selectmode='extended')
        body.pack(fill='both',expand=True,padx=10)
        self.tree=body.tree
        self.tree.heading('#0',text=tr('番組 / ユーザー'),anchor='w');self.tree.column('#0',width=420,minwidth=220,anchor='w')
        for name,label,width,anchor,minwidth in [('play',tr('再生'),56,'center',48),('record',tr('録画'),56,'center',48),('author',tr('放送者'),130,'w',70),('start',tr('開始予定'),130,'w',70),('status',tr('状態'),90,'w',70)]:
            self.tree.heading(name,text=label,anchor=anchor);self.tree.column(name,width=width,minwidth=minwidth,anchor=anchor,stretch=name not in ('play','record'))
        enable_tree_sorting(self.tree)
        self._sync_columns(rules=False)
        def scrolled(first,last):
            body.scrollbar.set(first,last)
            children=self.tree.get_children()
            start=int(float(first)*len(children));end=int(float(last)*len(children))+1
            self.visible_keys=tuple(children[start:end])
        self.tree.configure(yscrollcommand=scrolled)
        self.tree.bind('<ButtonRelease-1>',self._toggle)
        self.tree.bind('<Button-3>',self._show_menu)
        self.tree.bind('<space>',self._toggle)
        self.tree.bind('<Delete>',lambda e:self.delete_rules(self.tree.selection()))
        self.tree.bind('<Double-1>',lambda e:self.choose('play') if not self.schedule else None)
        bottom=ttk.Frame(content);bottom.pack(side='bottom',fill='x',padx=10,pady=10,before=body)
        label=(tr('クリックでチェックすると、その場で予約されます（チェックを外すと解除）。チェックは次回も残ります。') if self.persistent else
               tr('チェックしたユーザーの今後の番組、または選択した番組を予約します。')) if schedule else tr('番組を選んで操作してください。')
        ttk.Label(bottom,text=label,wraplength=700).pack(anchor='w',pady=(0,6))
        if schedule:
            ttk.Label(bottom,text=tr('予約したユーザー・チャンネルをニコニコでフォローし、放送開始のプッシュ通知で実行します。'),wraplength=700).pack(anchor='w',pady=(0,6))
        actions=[(tr('再生＋録画を予約'),'both'),(tr('再生を予約'),'play'),(tr('録画を予約'),'record'),(tr('タイムシフトで録画を予約'),'timeshift')] if schedule else [(tr('再生＋録画'),'both'),(tr('録画'),'record'),(tr('再生'),'play')]
        if schedule and on_reservations:
            ttk.Button(actions_row,text=tr('予約と履歴'),command=on_reservations).pack(side='left',padx=3)
        for label,mode in actions:
            ttk.Button(actions_row,text=label,command=lambda m=mode:self.choose(m)).pack(side='left',padx=3)
        self.book.bind('<<NotebookTabChanged>>',self._on_tab_changed)
        self.window.bind('<F5>',lambda e:self.request_load(force=True))
        self._poll_after=self.window.after(60,self._poll)
        self._sync_search_bar()
        fit_window(self.window,1000,680,flex=body)
        self.request_load()

    def _sync_search_bar(self):
        needs_input=self.kind in ('search','keyword','official_tag','url')
        if needs_input:
            if not self._search_bar.winfo_manager():
                self._search_bar.pack(fill='x',padx=10,pady=5,before=self._status_label)
        else:
            if self._search_bar.winfo_manager():
                self._search_bar.pack_forget()
        rule_tab=bool(self.schedule and self.list_rules and self.remove_rule and self.kind in ('keyword','official_tag'))
        if rule_tab and not self._rule_delete_button.winfo_manager():
            if self.search_rules:self._rule_search_button.pack(side='left',padx=(8,0))
            self._rule_delete_button.pack(side='left',padx=(8,0))
        elif not rule_tab and self._rule_delete_button.winfo_manager():
            self._rule_search_button.pack_forget();self._rule_delete_button.pack_forget()

    def _on_tab_changed(self,_event=None):
        self._sync_search_bar()
        self.request_load()

    @property
    def kind(self):return self.tabs[self.book.index('current')][1]

    @property
    def persistent(self):return bool(self.schedule and self.schedule_mode and self.reserved_keys and self.on_uncheck)

    @property
    def _mode_columns(self):return bool(self.schedule and self.kind in ('followed_users','followed_channels'))

    def _sync_columns(self,rules=False):
        if not rules and self._mode_columns:
            self.tree.configure(displaycolumns=('play','record','author','start','status'))
        else:
            self.tree.configure(displaycolumns=('author','start','status'))

    def _column_name(self,event):
        ident=self.tree.identify_column(event.x)
        if not ident or ident=='#0':return '#0'
        try:index=int(ident[1:])-1
        except ValueError:return ''
        cols=self.tree.cget('displaycolumns')
        if not cols or cols==('#all',) or cols=='#all':cols=self.tree['columns']
        if isinstance(cols,str):cols=self.tree.tk.splitlist(cols)
        return cols[index] if 0<=index<len(cols) else ''

    def _row_text(self,key):
        title=self.rows[key].get('title','')
        if self.schedule and not self._mode_columns:
            return ('☑ ' if key in self.checked else '☐ ')+title
        return title

    def _update_row_display(self,key):
        if not self.tree.exists(key) or key not in self.rows:return
        if self._mode_columns:
            self.tree.item(key,text=self.rows[key].get('title',''))
            self.tree.set(key,'play','☑' if key in self.checked_play else '☐')
            self.tree.set(key,'record','☑' if key in self.checked_record else '☐')
        else:
            self.tree.item(key,text=self._row_text(key))

    @property
    def loading(self):return self._loading_key is not None

    def _cancel_callbacks(self):
        for name in ('_load_pending','_poll_after'):
            handle=getattr(self,name,None)
            if handle:
                try:self.window.after_cancel(handle)
                except tk.TclError:pass
                setattr(self,name,None)

    def _destroyed(self,event):
        if event.widget is self.window:
            self.closed=True;self.cancel.set();self.cookies.clear();self._cancel_callbacks()

    def close(self):
        self.closed=True;self.cancel.set();self.cookies.clear();self._cancel_callbacks();self.window.destroy()

    def request_load(self,force=False):
        """Coalesce initial/tab/refresh events into one Tk idle callback."""
        if self.closed:return
        self._force_pending=self._force_pending or force
        if self._load_pending is None:self._load_pending=self.window.after_idle(self._dispatch_load)

    def _dispatch_load(self):
        self._load_pending=None
        force=self._force_pending;self._force_pending=False
        self.load(force=force)

    def load(self,force=True):
        if self.closed:return
        kind=self.kind;query=self.query.get().strip();key=(kind,query)
        if key==self._loading_key or not force and key==self._loaded_key:return
        self.cancel.set();self.cancel=threading.Event();cancel=self.cancel
        self.generation+=1;generation=self.generation
        self._loading_key=key;self._active_key=key;self._loaded_key=None
        self.rows.clear();self.images.clear();self.checked.clear();self.checked_play.clear();self.checked_record.clear();self._session_toggled.clear();self.visible_keys=();self.rule_rows.clear()
        self.tree.delete(*self.tree.get_children())
        self._set_headings(rules=False)
        if kind in ('keyword','official_tag') and not query:
            self._loading_key=None;self._loaded_key=key
            self._show_rules(kind);return
        if kind in ('search','url') and not query:
            self._loading_key=None;self._loaded_key=key
            self.status.set(tr('検索語を入力してください。') if kind=='search' else tr('番組URLまたは lv 番組番号、チャンネル番号（ch…）を入力してください。'));return
        self.status.set(tr('読み込み中…'))
        cookies=[dict(c) for c in self.cookies]
        def work():
            try:
                if cancel.is_set():return
                items=self._fetch_items(cookies,kind,query)
                if cancel.is_set():return
                self.events.put((generation,'rows',items))
                if self.ffmpeg_path and Path(self.ffmpeg_path).is_file():
                    self._load_thumbnails(items,generation,cancel)
            except CatalogError as e:
                if not cancel.is_set():self.events.put((generation,'error',str(e)))
            except Exception:
                if not cancel.is_set():self.events.put((generation,'error',tr('番組一覧を読み込めませんでした。更新して再試行してください。')))
            finally:
                cookies.clear()
                if not cancel.is_set():self.events.put((generation,'done',None))
        threading.Thread(target=work,daemon=True,name='catalog-selector').start()

    def _fetch_items(self,cookies,kind,query):
        # A tab switch cancels display work, not an HTTP request already in flight.
        # Returning to that tab can subscribe to the same pending result.
        key=(kind,query)
        with self._list_lock:
            future=self._list_inflight.get(key);owner=future is None
            if owner:future=Future();self._list_inflight[key]=future
        if not owner:return future.result()
        catalog=None
        try:
            catalog=Catalog(cookies)
            if kind=='url':
                m_ch = re.search(r'/(?:channels?/)?(ch[0-9]+)', query) or (re.fullmatch(r'ch[0-9]+', query) and [None, query])
                if m_ch:
                    items = [catalog.channel_info(m_ch[1])]
                else:
                    items = [catalog.program(query)]
            elif kind=='official_tag':items=catalog.search(query,is_tag=True,provider='official',statuses=('onair','reserved'))
            elif kind=='keyword':items=catalog.search(query,provider='official',statuses=('onair','reserved'))
            elif kind=='search':items=catalog.search(query)
            else:items=getattr(catalog,kind)()
            future.set_result(items)
            return items
        except Exception as exc:
            future.set_exception(exc)
            raise
        finally:
            try:
                if catalog:catalog.close()
            finally:
                with self._list_lock:self._list_inflight.pop(key,None)

    def _next_thumbnail(self,remaining):
        # The UI publishes this immutable tuple; background workers never call Tk.
        visible=set(self.visible_keys)
        index=next((i for i,p in enumerate(remaining) if self._key(p) in visible),0)
        return remaining.pop(index)

    def _load_thumbnails(self,items,generation,cancel):
        converted={};missing=[];remaining=list(items[:THUMBNAIL_LIMIT])
        def display(p,raw):
            url=p.get('thumbnail','')
            if url not in converted:converted[url]=thumbnail_png(raw,self.ffmpeg_path)
            picture=converted[url]
            if picture and not cancel.is_set():self.events.put((generation,'image',(self._key(p),picture)))
        # Populate all available disk images before requesting any missing ones.
        while remaining and not cancel.is_set():
            p=self._next_thumbnail(remaining);url=p.get('thumbnail','')
            if url in converted:
                display(p,None);continue
            raw=thumbnail_bytes(url,cache_only=True)
            if raw:display(p,raw)
            else:missing.append(p)
        fetched=set()
        while missing and not cancel.is_set():
            p=self._next_thumbnail(missing);url=p.get('thumbnail','')
            if url in converted:display(p,None)
            elif url not in fetched:
                fetched.add(url);raw=thumbnail_bytes(url,cancel=cancel)
                if raw:display(p,raw)

    @staticmethod
    def _key(p):
        ident = str(p.get('id') or '')
        if re.fullmatch(r'lv\d+', ident): return ident
        if p.get('channel_id'):
            ch = str(p['channel_id'])
            return 'channel:' + (ch if ch.startswith('ch') else f'ch{ch}')
        if p.get('user_id'): return f"user:{p['user_id']}"
        return ('channel:' + ident) if ident.startswith('ch') else ident

    def _poll(self):
        if self.closed:return
        for _ in range(100):
            try:g,kind,value=self.events.get_nowait()
            except queue.Empty:break
            if g!=self.generation:continue
            if kind=='error':self._loading_key=None;self.status.set(tr(value))
            elif kind=='done':self._loading_key=None
            elif kind=='rows':
                self._loading_key=None;self._loaded_key=self._active_key
                reserved_play=self.reserved_keys('play') if self.persistent else set()
                reserved_record=self.reserved_keys('record') if self.persistent else set()
                reserved=reserved_play|reserved_record
                mode_cols=self._mode_columns
                for p in value:
                    key=self._key(p)
                    if key in self.rows:continue
                    self.rows[key]=p
                    if key in reserved_play:self.checked_play.add(key)
                    if key in reserved_record:self.checked_record.add(key)
                    if key in reserved:self.checked.add(key)
                    start=datetime.fromtimestamp(p['start']).strftime('%y/%m/%d %H:%M') if p.get('start') else ''
                    state={'ON_AIR':tr('放送中'),'RESERVED':tr('放送予定'),'ENDED':tr('終了',context='state'),'USER_RULE':tr('自動予約'),'channel':tr('チャンネル')}.get(p.get('status'),p.get('status',''))
                    title=self._row_text(key)
                    play_mark=('☑' if key in self.checked_play else '☐') if mode_cols else ''
                    record_mark=('☑' if key in self.checked_record else '☐') if mode_cols else ''
                    self.tree.insert('', 'end',iid=key,text=title,values=(play_mark,record_mark,p.get('author',''),start,state))
                note=tr('  サムネイル表示には設定でFFmpegを指定してください。') if not self.ffmpeg_path else ''
                self.status.set((tr('{0}件。クリックで対象をチェックできます。').format(len(self.rows)) if self.schedule else tr('{0}件。').format(len(self.rows)))+note)
            elif kind=='image':
                key,im=value
                if key in self.rows:
                    try:
                        self.images[key]=tk.PhotoImage(data=im,master=self.window)
                        self.tree.item(key,image=self.images[key])
                    except tk.TclError:pass
        self._poll_after=self.window.after(60,self._poll)

    def set_schedule_mode(self,mode):
        if mode not in ('play','record'):return
        self.schedule_mode=mode
        if hasattr(self,'mode_var'):self.mode_var.set(mode)
        self._session_toggled.clear()
        self._refresh_checks()

    def _on_mode_changed(self):
        self.set_schedule_mode(self.mode_var.get())

    def _refresh_checks(self):
        if not self.schedule:return
        if self.persistent:
            self.checked_play=set(self.reserved_keys('play')) & set(self.rows)
            self.checked_record=set(self.reserved_keys('record')) & set(self.rows)
            self.checked=self.checked_play | self.checked_record
        for key in self.rows:
            self._update_row_display(key)

    def _toggle_mode(self,key,mode):
        if key not in self.rows or mode not in ('play','record'):return
        target=self.checked_play if mode=='play' else self.checked_record
        mode_label=tr('再生') if mode=='play' else tr('録画')
        if self.persistent:
            program=dict(self.rows[key]);name=program.get('title','')
            if key in target:
                self.on_uncheck(program,mode)
                target.discard(key)
                self.checked=self.checked_play | self.checked_record
                if key in self.checked_play:self._session_toggled[key]='play'
                elif key in self.checked_record:self._session_toggled[key]='record'
                else:self._session_toggled.pop(key,None)
                self.status.set(tr('{0}の予約を解除しました：').format(mode_label)+name)
            else:
                error=self.on_select(program,mode,show=False)
                if error:self.status.set(tr(error));return
                target.add(key)
                self.checked.add(key)
                self._session_toggled[key]=mode
                self.status.set(tr('{0}を予約しました：').format(mode_label)+name+tr('（ソフト起動中に自動実行します）'))
        elif key in target:
            target.discard(key)
            self.checked=self.checked_play | self.checked_record
        else:
            target.add(key)
            self.checked.add(key)
        self._update_row_display(key)

    def _toggle(self,event):
        if not self.schedule:return
        if self._mode_columns:
            if getattr(event,'keysym','')=='space':return
            key=self.tree.identify_row(event.y)
            if key not in self.rows:return
            col=self._column_name(event)
            if col in ('play','record'):self._toggle_mode(key,col)
            return
        key=self.tree.identify_row(event.y) if getattr(event,'keysym','')!='space' else self.tree.focus()
        if key not in self.rows:return
        if self.persistent:
            program=dict(self.rows[key]);name=program.get('title','')
            if key in self.checked:
                self.on_uncheck(program,'play');self.on_uncheck(program,'record');self.checked.remove(key)
                self._session_toggled.pop(key,None)
                self.status.set(tr('予約を解除しました：')+name)
            else:
                error=self.on_select(program,self.schedule_mode,show=False)
                if error:self.status.set(tr(error));return
                self.checked.add(key);self._session_toggled[key]='auto'
                self.status.set(tr('予約しました：')+name+tr('（ソフト起動中に自動実行します）'))
        elif key in self.checked:self.checked.remove(key)
        else:self.checked.add(key)
        self._update_row_display(key)

    MODE_LABELS={'play':'再生','record':'録画','both':'再生＋録画'}

    def _set_headings(self,rules):
        self._sync_columns(rules=rules)
        names=((tr('登録'),tr('動作'),tr('次の公式検索'),tr('状態')) if rules else
               (tr('番組 / ユーザー'),tr('放送者'),tr('開始予定'),tr('状態')))
        for column,text in zip(('#0','author','start','status'),names):self.tree.heading(column,text=text)

    def _show_rules(self,kind):
        """List the saved tag / keyword rules of this tab (input empty)."""
        label=tr('タグ') if kind=='official_tag' else tr('キーワード')
        rules=self.list_rules(kind) if self.schedule and self.list_rules else []
        self._set_headings(rules=bool(rules))
        for rule in rules:
            iid='rule:'+rule['id']
            mode=(tr('タイムシフト録画') if rule.get('via_timeshift') else
                  tr('コメント保存') if rule.get('record_scope')=='comments' else tr(self.MODE_LABELS.get(rule.get('mode'),rule.get('mode',''))))
            self.rule_rows[iid]=rule
            self.tree.insert('','end',iid=iid,text=rule.get('value',''),values=(mode,rule.get('next_search',''),tr(rule.get('message',''),context='state')))
        if rules:
            self.status.set(tr('登録済みの{0}：{1}件。選んで「選択した登録を削除」（Delete キー、右クリック）で削除できます。入力欄に入れて「検索」で番組を見る、上の予約ボタンで追加登録します。公式検索は毎日午前3時（日本時間）です。').format(label,len(rules)))
        else:
            self.status.set(tr('登録済みの{0}はありません。入力欄に入れて「検索」で番組を見るか、上の予約ボタンで登録してください。公式検索は毎日午前3時（日本時間）、取得失敗時は1時間おきです。').format(label))

    def search_rules_now(self):
        """Run the official search of the selected rules (all in this tab
        when none is selected) now instead of at 3:00."""
        if not self.search_rules or self.kind not in ('keyword','official_tag'):return
        if self.query.get().strip():
            self.query.set('');self.request_load(force=True)
            self.status.set(tr('登録済みの一覧に戻しました。選んで（または選ばずに全部）もう一度「今すぐ登録」を押してください。'));return
        picked=[self.rule_rows[k]['id'] for k in self.tree.selection() if k in self.rule_rows]
        ids=picked or [r['id'] for r in self.rule_rows.values()]
        if not ids:
            self.status.set(tr('登録がありません。入力欄に入れて上の予約ボタンで登録してください。'));return
        count=self.search_rules(ids)
        self.status.set(tr('{0}件の登録で公式検索を始めました。見つかった番組は予約に追加され、通知でお知らせします。').format(count) if count
                        else tr('検索できる登録がありませんでした（無効になっている登録は検索しません）。'))

    def delete_rules(self,keys):
        rules=[self.rule_rows[k] for k in keys if k in self.rule_rows]
        if not rules or not self.remove_rule:return
        names='\n'.join(r.get('title') or r.get('value','') for r in rules[:10])
        if len(rules)>10:names+='\n'+tr('ほか{0}件').format(len(rules)-10)
        if not messagebox.askyesno(tr('登録の削除'),tr('次の登録を削除しますか？\n毎日の公式検索で予約されなくなります（すでに入った番組の予約は残ります）。')+'\n\n'+names,parent=self.window):return
        for rule in rules:self.remove_rule(rule['id'])
        self.request_load(force=True)
        self.status.set(tr('{0}件の登録を削除しました。').format(len(rules)))

    def get_browser_url(self):
        kind=self.kind;query=self.query.get().strip()
        from urllib.parse import quote
        if kind=='official_tag':
            return f"https://live.nicovideo.jp/search?keyword={quote(query)}&isTagSearch=true&providerTypes=official" if query else "https://live.nicovideo.jp/search"
        if kind=='keyword':
            return f"https://live.nicovideo.jp/search?keyword={quote(query)}&providerTypes=official" if query else "https://live.nicovideo.jp/search"
        if kind=='search':
            return f"https://live.nicovideo.jp/search?keyword={quote(query)}" if query else "https://live.nicovideo.jp/search"
        if kind=='url':
            return web_url_for_item({'url':query}) or 'https://live.nicovideo.jp/'
        if kind=='followed_channels':
            return "https://ch.nicovideo.jp/my/following"
        if kind in ('followed_users','following_live_users'):
            return "https://www.nicovideo.jp/my/follow/user"
        if kind=='ranking':
            return "https://live.nicovideo.jp/ranking"
        if kind=='official_live':
            return "https://live.nicovideo.jp/search?status=onair&providerTypes=official"
        if kind=='official_week':
            return "https://live.nicovideo.jp/timetable"
        if kind=='missed':
            return "https://live.nicovideo.jp/search?status=past"
        return "https://live.nicovideo.jp/"

    def open_in_browser(self):
        try:
            import webbrowser
            webbrowser.open(self.get_browser_url())
        except Exception:
            pass

    def _show_menu(self,event):
        row=self.tree.identify_row(event.y)
        if not row:return
        if row in self.rule_rows:
            if row not in self.tree.selection():self.tree.selection_set(row)
            self.tree.focus(row)
            value=self.rule_rows[row].get('value','')
            menu=tk.Menu(self.tree,tearoff=False)
            menu.add_command(label=tr('この登録の番組を検索'),command=lambda v=value:(self.query.set(v),self.request_load(force=True)))
            menu.add_separator()
            menu.add_command(label=tr('選択した登録を削除'),command=lambda:self.delete_rules(self.tree.selection()))
            try:menu.tk_popup(event.x_root,event.y_root)
            finally:menu.grab_release()
            return
        self.tree.selection_set(row);self.tree.focus(row)
        p=self.rows.get(row)
        url=web_url_for_item(p) if p else ''
        if not url and self.kind in ('official_tag','keyword','search') and self.query.get().strip():
            url=self.get_browser_url()
        menu=tk.Menu(self.tree,tearoff=False)
        if url:
            menu.add_command(label=tr('既定のブラウザで表示する'),command=lambda u=url:webbrowser.open(u))
            menu.add_separator()
        if self.schedule:
            for label,mode in [(tr('再生＋録画を予約'),'both'),(tr('再生を予約'),'play'),(tr('録画を予約'),'record'),(tr('タイムシフトで録画を予約'),'timeshift')]:
                menu.add_command(label=label,command=lambda m=mode:self.choose(m,row=row))
        else:
            for label,mode in [(tr('再生＋録画'),'both'),(tr('録画'),'record'),(tr('再生'),'play'),(tr('コメントだけ保存'),'comments')]:
                menu.add_command(label=label,command=lambda m=mode:self.choose(m,row=row))
        try:menu.tk_popup(event.x_root,event.y_root)
        finally:menu.grab_release()

    def choose(self,mode=None,*,row=None):
        mode=mode or self.schedule_mode or 'play'
        if row is None and self.schedule and self.kind in ('keyword','official_tag'):
            val=self.query.get().strip()
            field='official_tag' if self.kind=='official_tag' else 'keyword'
            label=tr('タグ') if self.kind=='official_tag' else tr('キーワード')
            if not val or len(val)>100:
                self.status.set(tr('{0}は1～100文字で入力してください。').format(label));return
            if mode=='timeshift':error=self.on_select({field:val,'via_timeshift':True},'record')
            else:error=self.on_select({field:val},mode)
            if not error and self.list_rules:
                # Show the saved list with the new rule in it.
                self.query.set('');self.request_load(force=True)
            return
        if row is not None:
            keys=(row,)
        elif self.schedule:
            toggled=[k for k in self.checked if k in self._session_toggled]
            selected=[k for k in self.tree.selection() if k in self.rows]
            keys=selected or toggled or list(self.checked)
        else:
            keys=list(self.tree.selection())
        if not keys:
            messagebox.showinfo(tr('番組の選択'),tr('ユーザーをチェック、または番組を選択してください。'),parent=self.window);return
        for key in keys:
            if key in self.rows:
                program=dict(self.rows[key])
                prev_mode=self._session_toggled.get(key)
                if self.persistent and prev_mode=='auto' and mode!=self.schedule_mode:
                    self.on_uncheck(program,self.schedule_mode)
                if mode=='comments' and not self.schedule:
                    # Comments-only saving is a record job without video.
                    error=self.on_select(program,'record',record_scope='comments')
                elif mode=='timeshift':
                    if not re.search(r'/watch/lv\d+',str(program.get('url') or '')):
                        self.status.set(tr('タイムシフトで録画できるのは番組だけです（ユーザー・チャンネルは不可）。'));continue
                    error=self.on_select(dict(program,via_timeshift=True),'record',show=False)
                    if not error:self.status.set(tr('タイムシフトで録画する予定に追加しました：')+str(program.get('title','')))
                    continue
                else:error=self.on_select(program,mode)
                if not error and self.schedule:
                    self._session_toggled[key]=mode
                    if mode in ('play','both'):self.checked_play.add(key)
                    if mode in ('record','both'):self.checked_record.add(key)
                    self.checked.add(key)
                    self._update_row_display(key)


class DiscoveryWindow(_Selector):
    def __init__(self,root,cookies,on_select,ffmpeg_path=''):super().__init__(root,cookies,on_select,False,ffmpeg_path)

class SchedulePicker(_Selector):
    def __init__(self,root,cookies,on_select,ffmpeg_path='',mode='play',on_reservations=None,reserved_keys=None,on_uncheck=None,list_rules=None,remove_rule=None,search_rules=None):
        if mode not in ('play','record','both'):raise ValueError(tr('予約方法が不正です。'))
        super().__init__(root,cookies,on_select,True,ffmpeg_path,mode,on_reservations,reserved_keys,on_uncheck,list_rules,remove_rule,search_rules)
