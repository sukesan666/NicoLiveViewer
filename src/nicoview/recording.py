"""Crash-safe transport-stream recordings and bounded JSONL comment sidecars."""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .scheduler import anime_episode, anime_work_title


def era_date(now=None):
    now=now or datetime.now()
    return f'令和{now.year-2018}年{now.month:02}月{now.day:02}日' if now.year>=2019 else now.strftime('%Y年%m月%d日')


def safe_name(value):
    name=re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_',str(value)).strip(' .')[:60].rstrip(' .') or '番組'
    if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])',name.split('.')[0],re.IGNORECASE):name='_'+name
    return name



class Recording:
    def __init__(self,root,metadata,comments_only=False):
        now=datetime.now()
        # An anime screening is filed under its work, not under the channel's
        # company, and says its work and episode in the metadata, so a save can
        # be matched to an episode later (by Prime JK Sync, for example).
        episode=str(metadata.get('episode') or anime_episode(metadata.get('title')))[:300]
        work=str(metadata.get('work_title') or (anime_work_title(metadata.get('title'),metadata.get('author')) if episode else ''))[:300]
        group=work if episode and work else metadata.get('author','配信者不明')
        folder=Path(root or str(Path.home()/'Videos'/'NicoLive Studio'))/safe_name(group)/(era_date(now)+f' {now:%H時%M分%S秒} '+safe_name(metadata.get('title','番組'))+' '+uuid.uuid4().hex[:6])
        folder.mkdir(parents=True,exist_ok=True)
        self.comments_only=bool(comments_only)
        if self.comments_only:
            # Comments only: no video file, and only a small disk reserve.
            if shutil.disk_usage(folder).free<16*1024*1024:raise ValueError('録画先の空き容量が不足しています（16MB以上必要です）。')
            self.path=folder/'comments.partial.jsonl'
            self.metadata_path=folder/'comments.metadata.json'
            self.comment_path=self.path
            self.video=None;self.comments=self.comment_path.open('x',encoding='utf-8')
        else:
            if shutil.disk_usage(folder).free<256*1024*1024:raise ValueError('録画先の空き容量が不足しています（256MB以上必要です）。')
            base='video'
            self.path=folder/(base+'.partial.ts')
            self.metadata_path=self.path.with_suffix('.metadata.json')
            self.comment_path=self.path.with_suffix('.comments.jsonl')
            self.video=self.path.open('xb');self.comments=self.comment_path.open('x',encoding='utf-8')
        self.lock=threading.RLock();self.closed=False;self.ids=set();self.bytes=0;self.comment_count=0;self.started=time.monotonic()
        self.metadata={k:str(metadata.get(k,''))[:2000] for k in ('id','url','title','author','provider')}
        if self.comments_only:
            # Positions are seconds from the program's beginTime, for live and timeshift alike.
            self.metadata.update(kind='comments',position_base='program_begin',
                                 begin_time=_epoch(metadata.get('begin_time')),open_time=_epoch(metadata.get('open_time')),comment_count=0,
                                 # For matching a save to its work and episode (the author names the work).
                                 channel_id=str(metadata.get('channel_id',''))[:300],
                                 work_title=work or str(metadata.get('author',''))[:300],
                                 episode=episode)
        elif episode:self.metadata.update(work_title=work,episode=episode)
        self.metadata.update(state='recording',created=datetime.now().astimezone().isoformat(),path=str(self.path))
        self._metadata()

    def _metadata(self):
        tmp=self.metadata_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.metadata,ensure_ascii=False,indent=2),encoding='utf-8');tmp.replace(self.metadata_path)

    def flush(self):
        with self.lock:
            if self.closed or self.video is None:return
            self.video.flush()

    def write(self,data):
        with self.lock:
            if self.closed or self.video is None:return
            if self.bytes//(8*1024*1024)!=(self.bytes+len(data))//(8*1024*1024) and shutil.disk_usage(self.path.parent).free<64*1024*1024:
                raise ValueError('録画先の空き容量が不足しています。')
            self.video.write(data);self.bytes+=len(data)

    def add_comment(self,comment,position):
        with self.lock:
            if self.closed:return
            if comment.id in self.ids:return
            self.ids.add(comment.id)
            row=asdict(comment);row.pop('received_at',None);row['position']=max(0,float(position))
            self.comments.write(json.dumps(row,ensure_ascii=False)+'\n');self.comments.flush()
            self.comment_count+=1

    def finish(self,complete=False):
        with self.lock:
            if self.closed:return
            self.closed=True
            for f in (self.video,self.comments):
                if f is None:continue
                f.flush();os.fsync(f.fileno());f.close()
            if self.comments_only:
                complete=complete and self.comment_count>0
                if complete:
                    target=self.path.with_name('comments.jsonl')
                    self.path.rename(target);self.path=target;self.comment_path=target
                    self.metadata.update(state='complete',path=str(target))
                else:self.metadata.update(state='interrupted',path=str(self.path))
                self.metadata.update(comment_count=self.comment_count,bytes=self.bytes,elapsed=round(time.monotonic()-self.started,3))
                self._metadata()
                return
            complete=complete and self.bytes>0
            if complete:
                target=self.path.with_name(self.path.name.replace('.partial.ts','.ts'))
                comment_target=target.with_suffix('.comments.jsonl')
                metadata_target=target.with_suffix('.metadata.json')
                self.path.rename(target);self.comment_path.rename(comment_target)
                old=self.metadata_path;self.path=target;self.comment_path=comment_target;self.metadata_path=metadata_target
                self.metadata.update(state='complete',path=str(target));self._metadata();old.unlink(missing_ok=True)
            else:self.metadata.update(state='interrupted',path=str(self.path))
            self.metadata.update(bytes=self.bytes,elapsed=round(time.monotonic()-self.started,3))
            self._metadata()


def whole_recording(root,lv,seconds,ffmpeg_path,tolerance=60):
    """Path of a finished video of program lv in the recording folder that
    really lasts the given seconds (a live recording misses the first few), or ''."""
    if seconds<=0 or not ffmpeg_path or not Path(ffmpeg_path).is_file():return ''
    # Unfinished ones are video.partial.metadata.json.
    for path in Path(root or str(Path.home()/'Videos'/'NicoLive Studio')).glob('*/*/video.metadata.json'):
        try:data=json.loads(path.read_text(encoding='utf-8'))
        except (OSError,ValueError):continue
        if not isinstance(data,dict) or data.get('id')!=lv or data.get('state')!='complete':continue
        video=path.with_name('video.ts')
        if video.is_file() and probe_ts_info(ffmpeg_path,video).get('duration',0)>=seconds-tolerance:return str(video)
    return ''


def _epoch(value):
    try:value=float(value)
    except (TypeError,ValueError):return 0
    if value!=value or value in (float('inf'),float('-inf')):return 0
    return int(value) if value.is_integer() else value


def parse_ts_info(stderr_text):
    """Extract stream geometry, audio params, and end timestamp from ffmpeg -i output."""
    info={'width':1280,'height':720,'fps':30.0,'has_audio':True,'sample_rate':48000,'channels':'stereo','ts_offset':0.0,'duration':0.0}
    if not isinstance(stderr_text,str):return info
    vm=re.search(r'Stream\s+#\d+:\d+.*?Video:.*?,\s*(\d{2,5})x(\d{2,5})\b',stderr_text)
    if vm:
        w,h=int(vm.group(1)),int(vm.group(2))
        if 64<=w<=7680 and 64<=h<=4320:
            info['width']=w if w%2==0 else w-1
            info['height']=h if h%2==0 else h-1
    fm=re.search(r'Stream\s+#\d+:\d+.*?Video:.*?,\s*(\d+(?:\.\d+)?)\s*fps\b',stderr_text)
    if fm:
        fps=float(fm.group(1))
        if 1<=fps<=120:info['fps']=fps
    am=re.search(r'Stream\s+#\d+:\d+.*?Audio:.*?,\s*(\d+)\s*Hz,\s*([^,\r\n]+)',stderr_text)
    if am:
        sr=int(am.group(1))
        if 8000<=sr<=192000:info['sample_rate']=sr
        info['channels']='mono' if 'mono' in am.group(2).lower() else 'stereo'
    elif 'Video:' in stderr_text:
        info['has_audio']=False
    dm=re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?).*?start:\s*(-?\d+(?:\.\d+)?)',stderr_text)
    if dm:
        dur=int(dm.group(1))*3600+int(dm.group(2))*60+float(dm.group(3))
        start=float(dm.group(4))
        info['ts_offset']=max(0.0,start+dur)
        info['duration']=dur
    return info


def probe_ts_info(ffmpeg_path,video_path):
    if not ffmpeg_path or not Path(ffmpeg_path).is_file() or not Path(video_path).is_file():
        return parse_ts_info('')
    try:
        proc=subprocess.run(
            [str(ffmpeg_path),'-nostdin','-hide_banner','-protocol_whitelist','file','-i',str(video_path)],
            capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=10,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        return parse_ts_info(proc.stderr or '')
    except (OSError,subprocess.SubprocessError):
        return parse_ts_info('')


def build_gap_fill_args(ffmpeg_path,duration,info,image_path):
    dur=max(0.5,min(120.0,float(duration)))
    w=int(info.get('width',1280)); h=int(info.get('height',720))
    fps=float(info.get('fps',30.0)); gop=max(1,round(fps))
    args=[str(ffmpeg_path),'-nostdin','-hide_banner','-loglevel','error',
          '-loop','1','-framerate',f'{fps:g}','-i',str(image_path)]
    has_audio=bool(info.get('has_audio',True))
    if has_audio:
        sr=int(info.get('sample_rate',48000))
        ch='mono' if info.get('channels')=='mono' else 'stereo'
        args+=['-f','lavfi','-i',f'anullsrc=r={sr}:cl={ch}']
    args+=['-t',f'{dur:.3f}',
           '-vf',f'scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=#14161c',
           '-c:v','libx264','-preset','ultrafast','-pix_fmt','yuv420p','-g',str(gop)]
    if has_audio:
        args+=['-c:a','aac','-ar',str(int(info.get('sample_rate',48000))),'-ac','1' if info.get('channels')=='mono' else '2']
    offset=float(info.get('ts_offset',0.0))
    if offset>0:
        args+=['-output_ts_offset',f'{offset:.3f}']
    args+=['-f','mpegts','pipe:1']
    return args


def generate_reconnecting_ts(ffmpeg_path,duration,info,image_path,stop=None):
    if not ffmpeg_path or not Path(ffmpeg_path).is_file() or not Path(image_path).is_file():
        return b''
    if stop and stop.is_set():return b''
    args=build_gap_fill_args(ffmpeg_path,duration,info,image_path)
    try:
        proc=subprocess.Popen(args,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        out,_=proc.communicate(timeout=30)
        if proc.returncode==0 and out:return out
    except subprocess.TimeoutExpired:
        proc.kill(); proc.wait(timeout=2)
    except (OSError,subprocess.SubprocessError):
        pass
    return b''
