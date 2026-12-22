import json
import logging
import math
from dataclasses import replace
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from .auth import AuthSession, Cancelled, CodePrompt
from .comments import Comment, CommentReceiver, decode_game_event
from .overlay import OverlayQueue
from .kick_overlay import Win32CommentOverlay, mpv_overlay_settings, use_win32_overlay
from .playback import asset_path, build_player_args, pump
from .player_ipc import PlayerIPC
from .protocol import decode_message
from .settings import clean_settings
from .url import normalize_url
from . import svp
from .posting import CommentPoster
from .recording import Recording, probe_ts_info, generate_reconnecting_ts
from .timeline import Timeline, allowed_comment
from .media_proxy import MediaProxy


def stream_plugin(session, url, on_comments, on_game=None):
    from streamlink.plugins.nicolive import NicoLive, NicoLiveWsClient, NicoLiveHLSStream

    class ViewerSocket(NicoLiveWsClient):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.disconnect_reason = None
            # streamlink blocks its socket thread for up to 6 s after the
            # 'stream' message and closes the socket unless the HLS stream
            # was opened by then. messageServer follows 'stream', so a job
            # that opens the stream late or never (comments only, a slow
            # timeshift start) lost its comments. The worker closes the
            # socket itself when the job ends.
            self.opened.set()

        def on_message(self, wsapp, data):
            try:
                message=json.loads(data)
                if message.get('type')=='messageServer':
                    info=dict(message['data'])
                    info['archive']=getattr(self,'archive',False)
                    if info['archive']:info['at']=getattr(self,'archive_at','now')
                    on_comments(info)
                elif message.get('type')=='akashicMessageServer' and on_game and not getattr(self,'archive',False):
                    on_game(dict(message['data']))
                if getattr(self,'poster',None):self.poster.receive(message)
                if message.get('type')=='disconnect':
                    self.disconnect_reason=message.get('data',{}).get('reason','')
            except (ValueError,KeyError,TypeError):pass
            super().on_message(wsapp,data)

    class ViewerPlugin(NicoLive):
        def _get_streams(self):
            data=self.get_data()
            if session.http.cookies.get('user_session') and data.get('user',{}).get('isLoggedIn') is False:
                session.http.cookies.clear()
                raise ValueError('ログインの有効期限が切れました。もう一度ログインしてください。')
            self.program=data.get('program',{})
            ws_url=self.find_wss_api_url(data)
            if not ws_url:return {}
            self.id,self.author,self.title=self.find_metadata(data)
            self.is_timeshift='timeshift' in ws_url or self.program.get('status')=='ENDED'
            self.posting_allowed=data.get('user',{}).get('isLoggedIn') is True and data.get('program',{}).get('status')=='ON_AIR'
            self.wsclient=ViewerSocket(session,ws_url)
            self.wsclient.archive=self.is_timeshift
            # An ended program's view at 'now' carries only 'next', nothing to
            # walk back from; reading at its end time yields the archive.
            end=self.program.get('endTime')
            if self.is_timeshift and isinstance(end,(int,float)) and not isinstance(end,bool) and end>0:
                self.wsclient.archive_at=str(int(end)+60)
            self.wsclient.poster=CommentPoster(self.wsclient.send_json,data.get('program',{}).get('openTime'))
            self.wsclient.start()
            hls=self._get_hls_stream_url()
            if not hls:return {}
            return NicoLiveHLSStream.parse_variant_playlist(session,hls,wsclient=self.wsclient,ffmpeg_options={'copyts':True,'format':'mpegts'})
    return ViewerPlugin(session,url)


class Worker:
    def __init__(self, emit):
        logging.disable(logging.CRITICAL)
        self.emit=emit;self.auth=AuthSession.create();self.stop=threading.Event()
        self.thread=None;self.current='';self.prompt=None;self.player=None;self.ipc=None
        self.source=None;self.receiver=None;self.game_receiver=None;self.plugin=None;self.settings=clean_settings({})
        self.comments=OverlayQueue();self.overlay_thread=None;self.win_overlay=None
        self.can_post=False
        self.timeline=None;self.recording=None;self.proxy=None;self.seekable=False;self.position=0.0;self.mode='play'
        self.media_started=None;self.begin_time=0;self.open_time=0
        self.ready_sent=False;self.ready_lock=threading.Lock()
        self.record_scope='full';self.pending_comments=[];self.pending_lock=threading.Lock()
        self.playback_finished=threading.Event()
        self.stall_timeout=12.0

    def is_program_ended(self, *, refresh=False):
        plugin=self.plugin
        if plugin is None:return False
        ws=getattr(plugin,'wsclient',None)
        if getattr(ws,'disconnect_reason',None) in ('END_PROGRAM','PROGRAM_ENDED','end_program'):
            return True
        try:
            program=plugin.get_data().get('program') if refresh else getattr(plugin,'program',None)
        except Exception:
            return False
        return isinstance(program,dict) and program.get('status')=='ENDED'

    def event(self,kind, text=None, **values):
        e={'type':kind,'request_id':self.current}
        if text is not None:e['text']=text
        e.update(values);self.emit(e)

    def handle(self,message):
        kind=message['type']
        if kind=='configure':
            self.settings=clean_settings(message.get('settings',{}))
            return
        if kind=='start':
            if self.thread and self.thread.is_alive():return
            self.current=message['request_id'];self.stop=threading.Event();self.comments.clear();self.can_post=False
            self.settings=clean_settings(message.get('settings',{}))
            self.thread=threading.Thread(target=self.run,args=(message,),daemon=True);self.thread.start()
        elif message['request_id']==self.current:
            if kind=='stop':
                self.stop.set()
                if self.source:
                    source=self.source
                    threading.Thread(target=lambda:source.close(),daemon=True).start()
            elif kind=='otp' and self.prompt:self.prompt.submit(message.get('code'))
            elif kind=='post_comment':self.post_comment(message)
            elif kind=='control':self.control(message.get('action'),message.get('value'))

    def control(self,action,value=None):
        if not self.ipc:return
        try:
            if action=='pause':
                if value is None:self.ipc.send(['cycle','pause'])
                elif isinstance(value,bool):self.ipc.send(['set_property','pause',value])
            elif action=='seek' and self.seekable:
                value=float(value)
                if math.isfinite(value) and value>=0:
                    self.ipc.send(['seek',value,'absolute+exact'])
                    self.ipc.send(['script-message','nico-clear'])
                    if self.win_overlay:self.win_overlay.clear()
                    if self.timeline:self.timeline.seek(value-self.settings.get('comment_offset',0))
            elif action=='volume':
                value=float(value)
                if math.isfinite(value):self.ipc.send(['set_property','volume',max(0,min(100,value))])
            elif action=='mute' and isinstance(value,bool):self.ipc.send(['set_property','mute',value])
        except (OSError,ValueError,TypeError):self.event('status','プレイヤーの操作を適用できませんでした。')

    def post_comment(self,message):
        ident=self.current;stop=self.stop;post_id=message.get('post_id','')
        if not isinstance(post_id,str) or len(post_id)>100:return
        poster=getattr(getattr(self.plugin,'wsclient',None),'poster',None)
        if not self.can_post or not poster or stop.is_set():
            self.emit({'type':'post_result','request_id':ident,'post_id':post_id,'ok':False,
                       'text':'ログインして放送を再生してから投稿してください。'})
            return
        def work():
            try:ok,text=poster.post(message.get('text'),message.get('anonymous',True),stop)
            except (ValueError,UnicodeError):ok,text=False,'コメントを確認してください（75文字以内）。'
            if ident==self.current and not stop.is_set():
                self.emit({'type':'post_result','request_id':ident,'post_id':post_id,'ok':ok,'text':text})
        threading.Thread(target=work,daemon=True).start()

    def _sync_win_overlay(self,settings):
        want=use_win32_overlay(settings) and self.player is not None and self.player.poll() is None
        if want:
            ov_cfg=mpv_overlay_settings(settings)
            if self.win_overlay is None:
                self.win_overlay=Win32CommentOverlay(
                    self.player.pid,ov_cfg,
                    is_alive=lambda:self.player is not None and self.player.poll() is None)
                self.win_overlay.start()
            else:
                self.win_overlay.configure(ov_cfg)
            if not settings.get('enabled',True):
                self.win_overlay.clear()
        elif self.win_overlay is not None:
            self.win_overlay.stop();self.win_overlay=None

    def _overlay(self):
        previous=None;stop=self.stop;ipc=self.ipc;player=self.player;ident=self.current;reported=0;last_position=0
        while not stop.wait(.033) and ident==self.current and not self.playback_finished.is_set():
            try:
                settings=self.settings.copy()
                if settings!=previous:
                    self._sync_win_overlay(settings)
                    mpv_cfg=dict(settings)
                    if self.win_overlay is not None:
                        mpv_cfg['enabled']=False
                    ipc.send(['script-message','nico-config',json.dumps(mpv_cfg,ensure_ascii=False)])
                    ipc.send(['set_property','volume',settings.get('volume',100)])
                    ipc.send(['set_property','mute',settings.get('muted',False)])
                    previous=settings
                now=time.monotonic()
                state=ipc.snapshot()
                if isinstance(state,dict):
                    if self.win_overlay is not None:
                        self.win_overlay.set_playback_state(
                            paused=state.get('pause') is True,
                            speed=state.get('speed') or 1.0)
                    position=state.get('time-pos')
                    if isinstance(position,(int,float)) and math.isfinite(position):
                        if self.mode=='play' and not self.ready_sent:
                            self.ready_sent=True
                            self.event('job_ready',mode=self.mode,player_pid=getattr(self.player,'pid',0) or 0)
                        self.position=position
                        if position<last_position-.1 or position-last_position>2:
                            ipc.send(['script-message','nico-clear'])
                            if self.win_overlay:self.win_overlay.clear()
                            if self.timeline:self.timeline.seek(position-settings.get('comment_offset',0))
                        last_position=position
                    if now-reported>=.5:
                        self.event('position',position=self.position,duration=state.get('duration') or 0,
                                   paused=state.get('pause') is True,seekable=self.seekable)
                        reported=now
                else:state={}
                if self.timeline is not None:
                    ready=[] if state.get('pause') else self.timeline.ready(self.position,settings.get('comment_offset',0)+settings['delay'])
                else:ready=self.comments.ready(now,max(0,settings['delay']+settings.get('comment_offset',0)))
                if settings['enabled']:
                    for c in [c for c in ready if allowed_comment(c,settings)][-60:]:
                        if self.win_overlay is not None:
                            self.win_overlay.add(c.text,color=c.color)
                        else:
                            ipc.send(['script-message','nico-comment',c.text,c.color])
            except (OSError,ValueError):
                if player and player.poll() is not None:return
                elif ident==self.current and not stop.is_set():
                    self.event('comment_status','コメント表示との接続が切れました。停止して再生し直してください。')
                return

    def _on_comments(self, info, ident):
        if self.stop.is_set() or ident!=self.current:return
        if self.receiver:self.receiver.stop()
        if info.get('archive'):
            self.seekable=True
            if self.timeline is None:self.timeline=Timeline()
        if info.get('archive') or self.record_scope=='comments':
            # Comments-only live saving positions comments from beginTime too,
            # and messageServer can arrive before run() reads the program.
            program=getattr(self.plugin,'program',{})
            if isinstance(program,dict):
                self.begin_time=program.get('beginTime',0) or 0;self.open_time=program.get('openTime',0) or 0
        stop=self.stop
        def active():return ident==self.current and not stop.is_set() and self.receiver is receiver
        def report(text):
            if active():self.emit({'type':'comment_status','request_id':ident,'text':text})
        def deliver(comment):
            if active():
                if self.seekable:
                    position=(comment.timestamp-self.begin_time if comment.timestamp is not None and self.begin_time
                              else (comment.position or 0)-(self.begin_time-self.open_time if self.begin_time and self.open_time else 0))
                    comment=replace(comment,position=max(0,position))
                    if self.timeline is not None:self.timeline.add(comment)
                elif self.record_scope=='comments':
                    # No video to align with: use seconds from the program's
                    # beginTime, the same base as timeshift.
                    if comment.timestamp is not None and self.begin_time:
                        position=max(0,comment.timestamp-self.begin_time)
                    else:
                        position=max(0,time.monotonic()-self.media_started) if self.media_started else 0
                    with self.pending_lock:
                        if self.recording is None:
                            # Comments that arrive before the Recording exists.
                            if len(self.pending_comments)<20000:self.pending_comments.append((comment,position))
                            return
                    self.recording.add_comment(comment,position)
                    self._comments_ready()
                    return
                else:
                    position=max(0,time.monotonic()-self.media_started) if self.media_started else 0
                    self.comments.add(comment)
                if self.recording:
                    self.recording.add_comment(comment,position)
                    if self.record_scope=='comments':self._comments_ready()
        receiver=CommentReceiver(report);self.receiver=receiver
        receiver.start(info,self.auth.session,deliver)

    def _on_game(self, info, ident):
        """Follow the program's game message server: Niconico live games
        starting or ending become 'game_state' events for the app."""
        if self.stop.is_set() or ident!=self.current or not isinstance(info.get('viewUri'),str):return
        if self.game_receiver:self.game_receiver.stop()
        stop=self.stop
        def deliver(event):
            if ident==self.current and not stop.is_set() and self.game_receiver is receiver:
                self.event('game_state',state=event.state,session=event.session)
        receiver=CommentReceiver(decode=decode_game_event);self.game_receiver=receiver
        try:receiver.start(info,self.auth.session,deliver)
        except Exception:self.game_receiver=None

    @staticmethod
    def _close_plugin(plugin):
        # stream_plugin() starts the comment websocket inside _get_streams(),
        # so a candidate that fails to yield streams must be closed explicitly
        # or its socket and thread leak.
        ws=getattr(plugin,'wsclient',None)
        if ws is not None:
            try:ws.close()
            except Exception:pass

    def _reopen_live_stream(self,url,quality):
        plugin=None
        try:
            ident=self.current
            plugin=stream_plugin(self.auth.session,url,lambda info:self._on_comments(info,ident),
                                 lambda info:self._on_game(info,ident))
            streams=plugin.streams()
            if not streams:
                self._close_plugin(plugin)
                return None
            self.plugin=plugin
            return streams.get(quality) or streams.get('best') or next(iter(streams.values()))
        except Exception:
            if plugin is not None:self._close_plugin(plugin)
            return None

    # Whole recordings match the expected length within a second or so.
    TIMESHIFT_TOLERANCE=15

    def _timeshift_length(self):
        """Seconds a whole recording of this timeshift lasts: 0 when unknown,
        None when a playlist never loaded (nothing can be complete then)."""
        source=self.source
        readers=getattr(source,'streams',None)
        readers=readers if isinstance(readers,(list,tuple)) else [source]
        lengths=[]
        for reader in readers:
            worker=getattr(reader,'worker',None)
            segments=getattr(worker,'playlist_segments',None)
            if not isinstance(segments,list):continue
            if not segments:return None
            if getattr(worker,'playlist_end',None) is None:continue
            # streamlink leaves out Niconico's blank segments.
            lengths.append(sum(s.duration for s in segments if '/blank/' not in s.uri))
        if lengths:return max(lengths)
        # The archive runs from the opening (openTime), not from beginTime.
        program=getattr(self.plugin,'program',None)
        program=program if isinstance(program,dict) else {}
        start=program.get('openTime') or program.get('beginTime');end=program.get('endTime')
        if all(isinstance(v,(int,float)) and not isinstance(v,bool) for v in (start,end)) and end>start>0:
            return end-start
        return 0

    def _timeshift_complete(self,ffmpeg):
        """A dropped connection ends the stream like its real end does, so
        compare what was written with the timeshift's length."""
        if self.recording.bytes<=0:return False
        expected=self._timeshift_length()
        if expected is None:return False
        if not expected or not ffmpeg or not Path(ffmpeg).is_file():return True
        self.recording.flush()
        recorded=probe_ts_info(ffmpeg,self.recording.path).get('duration',0)
        self.recording.metadata.update(duration=round(recorded,3),expected_duration=round(expected,3))
        return recorded>=expected-self.TIMESHIFT_TOLERANCE

    def _comments_ready(self):
        with self.ready_lock:
            if self.ready_sent:return
            self.ready_sent=True
        self.event('job_ready',mode=self.mode,player_pid=0)

    def _wait_comments(self,url,quality):
        """Comments-only saving: the HLS stream is never opened.

        Timeshift completes once the archive receiver has walked every past
        segment; live completes when the program ends.  A dropped websocket
        on a live program is reopened (websocket only) at most three times.
        """
        stop=self.stop;ident=self.current
        def ready():
            if ident==self.current and not stop.is_set():self._comments_ready()
        timer=threading.Timer(10,ready);timer.daemon=True;timer.start()
        try:
            if self.seekable:
                self.event('status','過去コメントを保存しています…')
                deadline=time.monotonic()+30
                while self.receiver is None and time.monotonic()<deadline:
                    if stop.wait(.2):return False
                if stop.is_set():return False
                if self.receiver is None:raise ValueError('コメントを取得できませんでした。視聴権限があるか確認してください。')
                while True:
                    receiver=self.receiver
                    if receiver is None or not receiver.wait_complete(stop):return False
                    # A new messageServer replaces the receiver; wait for that one too.
                    if self.receiver is receiver:break
                self.event('status','番組の過去コメントを保存しました。')
                return True
            self.event('status','コメント保存中')
            last_refresh=time.monotonic();connected_at=last_refresh;attempts=0
            while not stop.wait(5):
                now=time.monotonic()
                refresh=now-last_refresh>=30
                if refresh:last_refresh=now
                ws=getattr(self.plugin,'wsclient',None)
                alive=getattr(ws,'is_alive',None)
                dropped=ws is None or bool(getattr(ws,'disconnect_reason',None)) or (callable(alive) and not alive())
                if self.is_program_ended(refresh=refresh or dropped):
                    self.event('status','番組の放送が終了しました。残りのコメントを受信しています…')
                    # Let comments still in flight reach the sidecar.
                    if stop.wait(10):return False
                    self.event('status','番組の放送が終了しました。')
                    return True
                if attempts and now-connected_at>=60:attempts=0
                if not dropped:continue
                if not self.settings.get('reconnect',True) or attempts>=3:
                    self.event('error','コメントの接続が終了しました。')
                    return False
                if self.plugin is not None:self._close_plugin(self.plugin)
                self.event('status','再接続中…')
                reopened=None
                while attempts<3:
                    attempts+=1
                    if stop.wait(3*attempts):return False
                    reopened=self._reopen_live_stream(url,quality)
                    if reopened is not None:break
                if reopened is None:
                    self.event('error','コメントの接続が終了しました。')
                    return False
                connected_at=time.monotonic()
                self.event('status','コメント保存中')
            return False
        finally:timer.cancel()

    def _watch_player(self):
        player=self.player;stop=self.stop;ipc=self.ipc
        last_pos=None;last_progress=time.monotonic()
        while not stop.wait(.1):
            events=ipc.take_events() if ipc else []
            ending=next((e for e in events if e.get('event')=='end-file'),None)
            exited=player.poll() is not None
            stalled=False
            if not ending and not exited and ipc and self.proxy is not None and not self.recording:
                state=ipc.snapshot()
                now=time.monotonic()
                if state.get('pause') is True or any(e.get('event') in ('seek','playback-restart') for e in events):
                    last_progress=now
                else:
                    pos=state.get('time-pos')
                    if isinstance(pos,(int,float)) and math.isfinite(pos):
                        if last_pos is None or abs(pos-last_pos)>1e-3:
                            last_pos=pos;last_progress=now
                        elif now-last_progress>=self.stall_timeout:
                            stalled=True
                    elif (last_pos is not None or state.get('paused-for-cache') is True or state.get('core-idle') is True) and now-last_progress>=self.stall_timeout:
                        stalled=True
            if ending or exited or stalled:
                reason=ending.get('reason') if ending else None
                user_closed=not stalled and (reason in ('quit','stop') or (ending is None and exited and player.returncode==0))
                ended=bool(not stalled and reason=='eof' and (self.seekable or self.is_program_ended(refresh=True)))
                if stop.is_set():return
                self.player_completed=ended
                self.playback_finished.set()
                if self.player_completed and self.mode=='both':
                    # A VOD player can reach EOF while recording/comment downloads
                    # are still catching up. Only playback ends in this case.
                    return
                if user_closed:
                    self.event('player_closed')
                elif stalled:
                    self.event('error','再生が停止しました。再接続を確認しています。')
                elif not self.player_completed:
                    self.event('error','再生接続が終了しました。再接続を確認しています。')
                else:
                    self.event('status','番組の放送が終了しました。')
                stop.set()
                if self.source:
                    source=self.source
                    threading.Thread(target=source.close,daemon=True).start()
                return

    def _launch(self,path,preview,media=None,start_time=0):
        use_svp=self.settings['svp_enabled']
        if use_svp:
            path=svp.player_path(self.settings['svp_player_path'])
            svp.check_pipe_available()
        pipe=svp.PIPE if use_svp else (r'\\.\pipe\nicoview-'+uuid.uuid4().hex if os.name=='nt' else str(Path(tempfile.gettempdir())/f'nicoview-{uuid.uuid4().hex}.sock'))
        self.pipe_path=None if (os.name=='nt' or use_svp) else Path(pipe)
        args=build_player_args(path,pipe,asset_path('comments.lua'),svp_enabled=use_svp)
        if preview:args=args[:-1]+['--loop-file=inf',str(asset_path('preview.mp4'))]
        elif media:args=args[:-1]+(['--start='+str(float(start_time))] if start_time else [])+[str(media)]
        self.player=subprocess.Popen(args,stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                                     env=svp.player_environment() if use_svp else None,
                                     creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        self.ipc=PlayerIPC(pipe);self.ipc.connect(self.stop);self.ipc.observe()
        if use_svp:svp.verify_server(self.ipc,self.player.pid)
        # Script registration completes asynchronously after player startup.
        self.stop.wait(.3)
        self.overlay_thread=threading.Thread(target=self._overlay,daemon=True);self.overlay_thread.start()
        threading.Thread(target=self._watch_player,daemon=True).start()

    def run(self,message):
        completed=False;self.recording=None;self.proxy=None;self.timeline=None;self.position=0.0;self.seekable=False
        self.mode=message.get('mode','play');self.media_started=None
        self.record_scope=message.get('record_scope','full')
        with self.pending_lock:self.pending_comments=[]
        self.ready_sent=False;self.player_completed=False;self.playback_finished.clear()
        try:
            if self.mode not in ('play','record','both'):raise ValueError('再生モードを確認してください。')
            if self.record_scope not in ('full','comments') or (self.record_scope=='comments' and self.mode!='record'):
                raise ValueError('再生モードを確認してください。')
            path=message.get('player_path','')
            if self.mode!='record':
                if self.settings['svp_enabled']:path=svp.player_path(self.settings['svp_player_path'])
                if not path or not Path(path).is_file():raise ValueError('mpv.exeを設定してください。')
            preview=message.get('preview',False)
            if preview:
                self._launch(path,True);self.event('status','コメント表示のプレビュー中')
                examples=['コメント表示のプレビューです','フォントと文字サイズを変更できます',
                          'こんにちは！ ニコ生ビューア','表示ON/OFF・遅延も調整できます','日本語 ABC 123 ♪']
                i=0
                while not self.stop.wait(1.2):
                    self.comments.add(Comment(str(i),examples[i%len(examples)],time.monotonic(),('FFFFFF','FF0000','00FF00','3399FF','FFFF00')[i%5]));i+=1
                return
            local=message.get('local_path','')
            if local:
                local=Path(local).resolve()
                if not local.is_file():raise ValueError('録画ファイルが見つかりません。')
                self.seekable=True;self.timeline=Timeline.from_sidecar(local)
                self.event('metadata',title=local.stem,url='',local_path=str(local),seekable=True)
                self._launch(path,False,local,message.get('start_time',0))
                self.event('status','録画ファイルを再生中')
                while not self.stop.wait(.2):pass
                completed=self.player_completed;return
            url=normalize_url(message['url'])
            credentials=message.pop('credentials',None)
            if credentials is None:
                self.auth.clear();self.event('auth_status','ログインなしで視聴しています')
            elif 'session' in credentials:
                try:restored=self.auth.restore(credentials['session'])
                finally:credentials.clear()
                if not restored:
                    self.event('session_invalid','ログインの期限が切れました。ブラウザでログインし直してください。')
                    raise ValueError('ログインの期限が切れました。ブラウザでログインし直してください。')
                self.event('auth_status','保存したセッションで接続しています。')
            elif credentials.get('password'):
                self.event('auth_status','ログイン確認中…')
                self.event('status','ログインしています…')
                self.prompt=CodePrompt(lambda:self.event('otp_required'),self.stop)
                try:success=self.auth.login(credentials.get('email',''),credentials['password'],self.prompt.ask)
                finally:credentials.clear();self.prompt=None
                if not success:raise ValueError('ログインできませんでした。入力内容と認証コードを確認してください。')
                self.event('authenticated','ログインしました（アプリ終了まで保持）')
            elif not self.auth.session.http.cookies.get('user_session'):
                raise ValueError('メールアドレスとパスワードを入力してください。')
            if self.stop.is_set():raise Cancelled()
            ffmpeg=message.get('ffmpeg_path','')
            if ffmpeg:self.auth.session.set_option('ffmpeg-ffmpeg',ffmpeg)
            self.auth.session.set_option('ffmpeg-fout','mpegts')
            if message.get('use_ticket') is True:
                # A reserved timeshift serves nothing until its one viewing
                # ticket is used (the watch page's 視聴する button). The app
                # only asks for this on jobs it planned (design 3.4).
                if not self.auth.session.http.cookies.get('user_session'):
                    raise ValueError('タイムシフトの視聴にはログインが必要です。')
                self.event('status','タイムシフトの視聴を開始しています…')
                from .timeshift import TimeshiftClient
                TimeshiftClient([],session=self.auth.session.http).use_ticket(url.rsplit('/',1)[-1])
            self.event('status','番組に接続しています…')
            ident=self.current
            self.plugin=stream_plugin(self.auth.session,url,lambda info:self._on_comments(info,ident),
                                      lambda info:self._on_game(info,ident))
            try:streams=self.plugin.streams()
            except ValueError as exc:
                if str(exc).startswith('ログインの有効期限'):
                    self.event('session_invalid','ログインが失効しました。ブラウザでログインし直してください。')
                raise
            if self.stop.is_set():raise Cancelled()
            if not streams:
                if self.is_program_ended():
                    raise ValueError('番組の放送は終了しました。')
                raise ValueError('再生できる配信がありません。放送中か、視聴権限があるか確認してください。')
            quality=self.settings.get('quality','best')
            stream=streams.get(quality) or streams.get('best') or next(iter(streams.values()))
            if quality not in streams:self.event('status','選択した画質がないため利用可能な最高画質を使用します。')
            program=getattr(self.plugin,'program',{})
            if not isinstance(program,dict):program={}
            self.begin_time=program.get('beginTime',0) or 0;self.open_time=program.get('openTime',0) or 0
            self.seekable=getattr(self.plugin,'is_timeshift',False) is True
            if self.seekable and self.timeline is None:self.timeline=Timeline()
            metadata={'url':url,'title':str(getattr(self.plugin,'title','番組')),'author':str(getattr(self.plugin,'author','配信者不明')),
                      'id':str(getattr(self.plugin,'id','')),'provider':str(program.get('providerType','')),'status':str(program.get('status',''))}
            self.event('metadata',**metadata,seekable=self.seekable,local_path='')
            if self.mode in ('record','both'):
                if self.record_scope=='comments':
                    with self.pending_lock:
                        info=message.get('program_info')
                        info={k:str(v)[:300] for k,v in info.items() if k in ('channel_id','work_title','episode')} if isinstance(info,dict) else {}
                        self.recording=Recording(self.settings.get('recording_dir',''),
                                                 dict(metadata,begin_time=self.begin_time,open_time=self.open_time,**info),comments_only=True)
                        for c,position in self.pending_comments:self.recording.add_comment(c,position)
                        self.pending_comments=[]
                else:self.recording=Recording(self.settings.get('recording_dir',''),metadata)
                if self.timeline is not None:
                    with self.timeline.lock:
                        for c in self.timeline.items:self.recording.add_comment(c,c.position)
                self.event('recording',path=str(self.recording.path),state='recording',metadata_path=str(self.recording.metadata_path))
            if self.mode!='record':
                self.proxy=MediaProxy(self.auth.session,stream,getattr(self.plugin,'wsclient',None))
                self._launch(path,False,self.proxy.url,message.get('start_time',0) if self.seekable else 0)
            self.media_started=time.monotonic()
            self.can_post=self.mode!='record' and getattr(self.plugin,'posting_allowed',False) is True and any(c.name=='user_session' and not c.is_expired() for c in self.auth.session.http.cookies)
            self.emit({'type':'post_ready','request_id':self.current,'enabled':self.can_post,'url':url})
            if self.record_scope!='comments':
                self.event('status','録画中' if self.mode=='record' else ('再生・録画中' if self.mode=='both' else '再生中'))
            if self.recording and self.record_scope=='comments':
                completed=self._wait_comments(url,quality)
                self.recording.finish(completed)
                # Zero comments is not a finished save.
                completed=self.recording.metadata['state']=='complete'
                self.event('recording',path=str(self.recording.path),state=self.recording.metadata['state'],metadata_path=str(self.recording.metadata_path))
            elif self.recording:
                reconnect_attempts=0
                while not self.stop.is_set():
                    disconnected_at=None
                    try:
                        self.source=stream.open()
                    except Exception:
                        # A failed (re)open is a disconnect too: fall through
                        # to the reconnect logic below instead of aborting.
                        self.source=None
                        disconnected_at=time.monotonic()
                    if self.source is not None:
                        session_started=time.monotonic();read_failed=False
                        while not self.stop.is_set():
                            try:
                                chunk=self.source.read(65536)
                            except Exception:
                                # A network drop raises here instead of
                                # returning b''; treat it exactly like a clean
                                # EOF so reconnect + gap fill can run.
                                chunk=b'';read_failed=True
                            if not chunk:
                                # Stopping closes the source: not the end of a timeshift.
                                if self.seekable and self.stop.is_set():break
                                if self.seekable:ended=not read_failed and self._timeshift_complete(ffmpeg)
                                else:ended=self.recording.bytes>0 and self.is_program_ended(refresh=True)
                                if ended:
                                    completed=True
                                    self.event('status','番組の放送が終了しました。')
                                else:
                                    disconnected_at=time.monotonic()
                                break
                            self.recording.write(chunk)
                            if not self.ready_sent:
                                self.ready_sent=True
                                self.event('job_ready',mode=self.mode,player_pid=getattr(self.player,'pid',0) or 0)
                            if reconnect_attempts and time.monotonic()-session_started>=10:
                                # Only a stream that stays up earns a reset;
                                # a flapping stream keeps counting towards the cap.
                                reconnect_attempts=0
                    if completed or self.stop.is_set():break
                    if self.seekable:
                        # Cannot be resumed; the app records it again from the start.
                        self.event('error','タイムシフトの録画が途中で切れました。',incomplete=True)
                        break
                    can_reconnect=(self.recording.bytes>0 and self.settings.get('reconnect',True) and reconnect_attempts<3)
                    if not can_reconnect:
                        self.event('error','録画接続が終了しました。再接続を確認しています。')
                        break
                    try:self.source.close()
                    except Exception:pass
                    self.source=None
                    if self.plugin and hasattr(self.plugin,'wsclient'):
                        try:self.plugin.wsclient.close()
                        except Exception:pass
                    self.recording.flush()
                    info=probe_ts_info(ffmpeg,self.recording.path) if ffmpeg else {}
                    self.event('status','再接続中…')
                    reopened=None
                    while reconnect_attempts<3 and not self.stop.is_set():
                        reconnect_attempts+=1
                        if self.stop.wait(3*reconnect_attempts):break
                        reopened=self._reopen_live_stream(url,quality)
                        if reopened is not None:break
                    if self.stop.is_set():break
                    if reopened is None:
                        self.event('error','録画接続が終了しました。再接続を確認しています。')
                        break
                    stream=reopened
                    gap_sec=time.monotonic()-(disconnected_at or time.monotonic())
                    if gap_sec>=0.5 and ffmpeg and Path(ffmpeg).is_file():
                        slate=generate_reconnecting_ts(ffmpeg,gap_sec,info,asset_path('reconnecting.png'),self.stop)
                        if slate and not self.stop.is_set():
                            self.recording.write(slate)
                    self.event('status','再生・録画中' if self.mode=='both' else '録画中')
                if completed and self.seekable and self.receiver and self.receiver.thread:
                    self.event('status','過去コメントの保存を完了しています…')
                    completed=self.receiver.wait_complete(self.stop)
                self.recording.finish(completed)
                self.event('recording',path=str(self.recording.path),state=self.recording.metadata['state'],metadata_path=str(self.recording.metadata_path))
            if self.mode!='record':
                while not self.playback_finished.is_set() and not self.stop.wait(.2):pass
                if not self.recording:completed=self.player_completed
        except Cancelled:self.event('status','キャンセルしました。')
        except ValueError as exc:
            # Only explicit application messages, never raw network/credential payloads.
            text=str(exc)
            self.event('error',text if any(text.startswith(p) for p in ('SVP','VapourSynth','mpv.exe','ログイン','メール','再生できる','認証コード','https://','番組URL','録画','コメントファイル','コメントを取得','番組の放送','タイムシフト','番組が見つかりません','ページ'))
                       else '入力または接続内容を確認してください。')
        except BrokenPipeError:
            if not self.stop.is_set():self.event('status','プレイヤーが終了しました。')
        except Exception:
            if not self.stop.is_set():self.event('error','接続に失敗しました。ネット接続・放送状態・ログイン・FFmpeg設定を確認してください。')
        finally:
            self.can_post=False
            message.pop('credentials',None)
            if not self.auth.session.http.cookies.get('user_session'):
                self.event('auth_status','未ログイン / 保存した情報がある場合は次回の再生に利用します')
            self.stop.set()
            if self.recording:
                self.recording.finish(False)
                self.event('recording',path=str(self.recording.path),state=self.recording.metadata['state'],metadata_path=str(self.recording.metadata_path))
            if self.proxy:self.proxy.close();self.proxy=None
            if self.receiver:self.receiver.stop();self.receiver=None
            if self.game_receiver:self.game_receiver.stop();self.game_receiver=None
            if self.player:
                if self.player.poll() is None:
                    self.player.terminate()
                    try:self.player.wait(timeout=2)
                    except subprocess.TimeoutExpired:self.player.kill()
                try:self.player.stdin.close()
                except (OSError,ValueError):pass
            if self.ipc:self.ipc.close();self.ipc=None
            if getattr(self,'pipe_path',None):
                self.pipe_path.unlink(missing_ok=True);self.pipe_path=None
            if self.overlay_thread:self.overlay_thread.join(timeout=1)
            if self.win_overlay:self.win_overlay.stop();self.win_overlay=None
            if self.source:
                try:self.source.close()
                except Exception:pass
                self.source=None
            if self.plugin and hasattr(self.plugin,'wsclient'):
                try:self.plugin.wsclient.close()
                except Exception:pass
            self.plugin=None;self.player=None;self.comments.clear()
            self.event('completed',ok=completed,path=str(self.recording.path) if self.recording else message.get('local_path',''),position=self.position)
            self.event('stopped')

    def close(self):
        self.stop.set()
        if self.thread:self.thread.join(timeout=2)
        if self.player and self.player.poll() is None:self.player.kill()
        self.auth.close()


def hide_child_consoles():
    """Start every child process of this worker without a console window.

    The worker itself runs without a console, so on Windows a console
    program it starts (the ffmpeg that streamlink uses to record, and its
    -version check) would open a window of its own.  streamlink does not
    pass creationflags, so make CREATE_NO_WINDOW the default here; calls
    that pass their own creationflags keep them.  Only this worker process
    is affected.
    """
    flag=getattr(subprocess,'CREATE_NO_WINDOW',0)
    if not flag or getattr(subprocess.Popen,'_nicoview_no_window',False):return
    base=subprocess.Popen
    class NoWindowPopen(base):
        _nicoview_no_window=True
        def __init__(self,*args,**kwargs):
            if not kwargs.get('creationflags'):kwargs['creationflags']=flag
            super().__init__(*args,**kwargs)
    subprocess.Popen=NoWindowPopen


def main():
    hide_child_consoles()
    lock=threading.Lock()
    def emit(event):
        with lock:
            try:sys.stdout.write(json.dumps(event,ensure_ascii=False)+'\n');sys.stdout.flush()
            except (BrokenPipeError,OSError):pass
    worker=Worker(emit)
    try:
        while True:
            line=sys.stdin.readline(65538)
            if not line:break
            try:message=decode_message(line)
            except ValueError:break
            if message['type']=='shutdown':break
            worker.handle(message)
    finally:worker.close()
