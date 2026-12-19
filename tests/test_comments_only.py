import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from nicoview.comments import Comment
from nicoview.controller import Controller
from nicoview.recording import Recording
from nicoview.worker import Worker

URL='https://live.nicovideo.jp/watch/lv1'
BEGIN=1_700_000_000
OPEN=BEGIN-600


class StrictStream:
    """A stream whose open() must never run in comments-only mode."""
    def __init__(self):self.opened=0
    def open(self):
        self.opened+=1
        raise AssertionError('stream.open() must not be called')


def plugin(timeshift,status='ON_AIR',ws=None):
    stream=StrictStream()
    result=SimpleNamespace(title='11話上映会',author='作品',id='lv1',posting_allowed=False,is_timeshift=timeshift,
                           program={'beginTime':BEGIN,'openTime':OPEN,'status':status,'providerType':'official'},
                           streams=lambda:{'best':stream},stream=stream,
                           wsclient=ws or SimpleNamespace(disconnect_reason=None,close=lambda:None))
    result.get_data=lambda:{'program':result.program}
    return result


class RecordingCommentsOnly(unittest.TestCase):
    def test_no_video_and_complete_renames_partial(self):
        with tempfile.TemporaryDirectory() as folder:
            rec=Recording(folder,{'id':'lv1','title':'t','author':'a','begin_time':BEGIN,'open_time':OPEN},comments_only=True)
            self.assertIsNone(rec.video)
            self.assertEqual(rec.path.name,'comments.partial.jsonl')
            self.assertEqual(rec.metadata_path.name,'comments.metadata.json')
            rec.write(b'ignored');rec.flush()
            rec.add_comment(Comment('1','hello',0,timestamp=BEGIN+5),5)
            rec.add_comment(Comment('1','duplicate',0),6)
            rec.finish(True)
            files=sorted(p.name for p in rec.path.parent.iterdir())
            self.assertEqual(files,['comments.jsonl','comments.metadata.json'])
            self.assertFalse(list(Path(folder).rglob('*.ts')))
            meta=json.loads(rec.metadata_path.read_text(encoding='utf-8'))
            self.assertEqual(meta['state'],'complete')
            self.assertEqual(meta['kind'],'comments')
            self.assertEqual(meta['position_base'],'program_begin')
            self.assertEqual(meta['begin_time'],BEGIN)
            self.assertEqual(meta['open_time'],OPEN)
            self.assertEqual(meta['comment_count'],1)
            self.assertEqual(meta['path'],str(rec.path))
            rows=[json.loads(line) for line in rec.path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual([(r['text'],r['position']) for r in rows],[('hello',5.0)])

    def test_zero_comments_is_interrupted(self):
        with tempfile.TemporaryDirectory() as folder:
            rec=Recording(folder,{'title':'t','author':'a'},comments_only=True)
            rec.finish(True)
            self.assertEqual(rec.path.name,'comments.partial.jsonl');self.assertTrue(rec.path.is_file())
            meta=json.loads(rec.metadata_path.read_text(encoding='utf-8'))
            self.assertEqual(meta['state'],'interrupted');self.assertEqual(meta['comment_count'],0)
            self.assertEqual(meta['begin_time'],0)

    def test_stopped_save_is_interrupted(self):
        with tempfile.TemporaryDirectory() as folder:
            rec=Recording(folder,{'title':'t','author':'a'},comments_only=True)
            rec.add_comment(Comment('1','x',0),1)
            rec.finish(False)
            self.assertEqual(rec.metadata['state'],'interrupted');self.assertEqual(rec.metadata['comment_count'],1)

    def test_full_recording_names_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            rec=Recording(folder,{'title':'t','author':'a'})
            self.assertEqual(rec.path.name,'video.partial.ts')
            rec.write(b'x');rec.finish(True)
            self.assertEqual(rec.path.name,'video.ts');self.assertEqual(rec.comment_path.name,'video.comments.jsonl')
            self.assertNotIn('kind',rec.metadata)


class ControllerScope(unittest.TestCase):
    def test_record_scope_validation_and_message(self):
        c=Controller()
        with self.assertRaises(ValueError):c.start_job(URL,'',None,mode='record',record_scope='video')
        with self.assertRaises(ValueError):c.start_job(URL,'',None,mode='both',record_scope='comments')
        with self.assertRaises(ValueError):c.start_job(URL,'',None,mode='play',record_scope='comments')
        sent=[]
        with patch.object(c,'_ensure'),patch.object(c,'_send',side_effect=sent.append):
            c.start_job(URL,'',None,mode='record',record_scope='comments')
        self.assertEqual(sent[0]['record_scope'],'comments');self.assertEqual(sent[0]['mode'],'record')
        c.busy=False
        with patch.object(c,'_ensure'),patch.object(c,'_send',side_effect=sent.append):
            c.start_job(URL,'',None,mode='record')
        self.assertEqual(sent[1]['record_scope'],'full')


class WorkerCommentsOnly(unittest.TestCase):
    def run_worker(self,worker,source,folder):
        with patch('nicoview.worker.stream_plugin',return_value=source),patch('nicoview.worker.MediaProxy') as proxy,patch.object(worker,'_launch') as launch:
            worker.settings['recording_dir']=folder
            worker.run({'mode':'record','record_scope':'comments','url':URL,'player_path':'','credentials':None})
        proxy.assert_not_called();launch.assert_not_called()

    def test_timeshift_completes_after_archive_without_opening_stream(self):
        events=[];worker=Worker(events.append);source=plugin(True,'ENDED')
        receiver=MagicMock();receiver.thread=threading.current_thread()
        def drain(stop):
            self.assertFalse(worker.recording.closed)
            worker.recording.add_comment(Comment('a','archive',0,timestamp=BEGIN+12),12)
            return True
        receiver.wait_complete.side_effect=drain;worker.receiver=receiver
        with tempfile.TemporaryDirectory() as folder:
            self.run_worker(worker,source,folder)
            self.assertEqual(source.stream.opened,0)
            receiver.wait_complete.assert_called()
            self.assertEqual(worker.recording.metadata['state'],'complete')
            self.assertEqual(worker.recording.path.name,'comments.jsonl')
            self.assertTrue(next(e['ok'] for e in events if e['type']=='completed'))
            self.assertFalse(any(e['type']=='error' for e in events),events)
        worker.close()

    def test_live_finishes_when_program_ends(self):
        events=[];worker=Worker(events.append);source=plugin(False)
        checks=[]
        def ended(*,refresh=False):
            checks.append(refresh)
            if len(checks)==1 and worker.recording:
                worker.recording.add_comment(Comment('l','live',0,timestamp=BEGIN+30),30)
            return len(checks)>=2
        waits=[]
        def fake_wait(timeout=None):
            waits.append(timeout);return False
        with patch.object(worker,'is_program_ended',side_effect=ended),patch.object(worker.stop,'wait',side_effect=fake_wait):
            with tempfile.TemporaryDirectory() as folder:
                self.run_worker(worker,source,folder)
                self.assertEqual(source.stream.opened,0)
                self.assertEqual(worker.recording.metadata['state'],'complete')
                self.assertEqual(worker.recording.metadata['comment_count'],1)
                self.assertTrue(next(e['ok'] for e in events if e['type']=='completed'))
        # Polls every 5 s, then waits 10 s for comments still in flight.
        self.assertEqual(waits[:3],[5,5,10])
        worker.close()

    def test_live_stop_leaves_interrupted(self):
        events=[];worker=Worker(events.append);source=plugin(False)
        threading.Thread(target=lambda:(time.sleep(.2),worker.stop.set()),daemon=True).start()
        with tempfile.TemporaryDirectory() as folder:
            self.run_worker(worker,source,folder)
            self.assertEqual(worker.recording.metadata['state'],'interrupted')
            self.assertFalse(next(e['ok'] for e in events if e['type']=='completed'))
        worker.close()

    def test_live_reconnects_websocket_only(self):
        events=[];worker=Worker(events.append)
        dead=SimpleNamespace(disconnect_reason='SERVICE_TEMPORARILY_UNAVAILABLE',close=MagicMock())
        source=plugin(False,ws=dead)
        fresh=plugin(False)
        reopened=[]
        def reopen(url,quality):
            reopened.append(url);worker.plugin=fresh
            return fresh.stream
        checks=[]
        def ended(*,refresh=False):
            checks.append(refresh)
            if worker.plugin is fresh and worker.recording:worker.recording.add_comment(Comment('r','after',0),1)
            return worker.plugin is fresh
        with patch.object(worker,'_reopen_live_stream',side_effect=reopen),patch.object(worker,'is_program_ended',side_effect=ended),patch.object(worker.stop,'wait',return_value=False):
            with tempfile.TemporaryDirectory() as folder:
                self.run_worker(worker,source,folder)
                self.assertEqual(reopened,[URL]);dead.close.assert_called()
                self.assertEqual(fresh.stream.opened,0)
                self.assertEqual(worker.recording.metadata['state'],'complete')
        self.assertTrue(checks[0])  # a dropped socket forces a program refresh
        worker.close()

    def test_live_position_is_seconds_from_begin_time(self):
        worker=Worker(lambda e:None);worker.current='x';worker.record_scope='comments'
        worker.plugin=SimpleNamespace(program={'beginTime':BEGIN,'openTime':OPEN})
        worker.media_started=time.monotonic()-999
        delivered=[]
        class Receiver:
            def __init__(self,report):self.thread=None
            def start(self,info,session,emit):delivered.append(emit)
            def stop(self):pass
        with patch('nicoview.worker.CommentReceiver',Receiver):
            worker._on_comments({'viewUri':'https://mpn.live.nicovideo.jp/x','archive':False},'x')
        emit=delivered[0]
        emit(Comment('early','before recording',0,timestamp=BEGIN+3))
        with tempfile.TemporaryDirectory() as folder:
            worker.recording=Recording(folder,{'title':'t','author':'a'},comments_only=True)
            with worker.pending_lock:
                for c,p in worker.pending_comments:worker.recording.add_comment(c,p)
            emit(Comment('live','now',0,timestamp=BEGIN+75.5))
            emit(Comment('nots','no timestamp',0))
            worker.recording.finish(True)
            rows={r['id']:r['position'] for r in map(json.loads,worker.recording.path.read_text(encoding='utf-8').splitlines())}
        self.assertEqual(rows['early'],3.0)
        self.assertEqual(rows['live'],75.5)
        self.assertAlmostEqual(rows['nots'],999,delta=5)  # falls back to receive time
        self.assertEqual(len(worker.comments.pending),0)  # nothing queued for an overlay
        worker.recording=None;worker.close()

    def test_timeshift_position_uses_begin_time(self):
        events=[];worker=Worker(events.append);source=plugin(True,'ENDED')
        def fake_receiver(report):
            r=MagicMock();r.thread=None
            def start(info,session,emit):
                emit(Comment('t','archived',0,timestamp=BEGIN+42))
            r.start.side_effect=start;r.wait_complete.return_value=True
            return r
        def streams():
            worker._on_comments({'viewUri':'https://mpn.live.nicovideo.jp/x','archive':True},worker.current)
            return {'best':source.stream}
        source.streams=streams
        with patch('nicoview.worker.CommentReceiver',side_effect=fake_receiver),tempfile.TemporaryDirectory() as folder:
            self.run_worker(worker,source,folder)
            rows=[json.loads(line) for line in worker.recording.path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual([(r['id'],r['position']) for r in rows],[('t',42.0)])
            meta=json.loads(worker.recording.metadata_path.read_text(encoding='utf-8'))
            self.assertEqual((meta['state'],meta['begin_time'],meta['open_time']),('complete',BEGIN,OPEN))
        worker.close()


if __name__=='__main__':
    unittest.main()


class ScreeningNamingTests(unittest.TestCase):
    """Anime screenings are filed and labelled by work, not by the channel's company."""
    def test_work_title_from_program_title(self):
        from nicoview.scheduler import anime_work_title, anime_episode
        cases=[('名探偵プリキュア！ 39話上映会','株式会社ドワンゴ','名探偵プリキュア!','39話'),
               ('冰剣の魔術師が世界を統べるⅡ 第4話上映会','株式会社ドワンゴ','冰剣の魔術師が世界を統べるII','4話'),
               ('TANK CHAIR-戦車椅子- 5話上映会【ニコニコプレミアム限定】','株式会社ドワンゴ','TANK CHAIR-戦車椅子-','5話'),
               ('朱色の仮面 1～4話振り返り上映会','株式会社ドワンゴ','朱色の仮面','1~4話'),
               ('11話上映会','彼方から','彼方から','11話'),
               ('【競馬実況】笠松競馬 11月2日 【生放送】','株式会社ドワンゴ','株式会社ドワンゴ','')]
        for title,author,work,ep in cases:
            self.assertEqual((anime_work_title(title,author),anime_episode(title)),(work,ep),title)

    def test_full_recording_of_screening_goes_to_work_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            rec=Recording(folder,{'title':'名探偵プリキュア！ 39話上映会','author':'株式会社ドワンゴ'})
            data=json.loads(rec.metadata_path.read_text(encoding='utf-8'))
            self.assertEqual(rec.path.parent.parent.name,'名探偵プリキュア!')
            self.assertEqual((data['work_title'],data['episode']),('名探偵プリキュア!','39話'))
            rec.finish(False)

    def test_comments_only_screening_and_other_programs(self):
        with tempfile.TemporaryDirectory() as folder:
            rec=Recording(folder,{'title':'名探偵プリキュア！ 39話上映会','author':'株式会社ドワンゴ'},comments_only=True)
            data=json.loads(rec.metadata_path.read_text(encoding='utf-8'))
            self.assertEqual((rec.path.parent.parent.name,data['work_title'],data['episode']),('名探偵プリキュア!','名探偵プリキュア!','39話'))
            rec.finish(False)
            other=Recording(folder,{'title':'サンデーモーニング','author':'配信者'})
            data=json.loads(other.metadata_path.read_text(encoding='utf-8'))
            self.assertEqual(other.path.parent.parent.name,'配信者')
            self.assertNotIn('episode',data)
            other.finish(False)
