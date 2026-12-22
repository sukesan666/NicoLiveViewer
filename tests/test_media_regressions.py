import json
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from nicoview.comments import CommentReceiver
from nicoview.player_ipc import PlayerIPC
from nicoview.worker import Worker

class MediaRegressions(unittest.TestCase):
    def test_player_quit_is_not_a_connection_failure(self):
        for reason in ('quit','stop',None):
            events=[];worker=Worker(events.append);worker.seekable=False
            worker.player=MagicMock();worker.player.poll.return_value=0 if reason is None else None;worker.player.returncode=0
            worker.ipc=PlayerIPC('unused')
            if reason:worker.ipc._consume((json.dumps({'event':'end-file','reason':reason})+'\n').encode())
            worker._watch_player()
            self.assertTrue(any(e['type']=='player_closed' for e in events))
            self.assertFalse(any(e['type']=='error' for e in events))
            worker.player=None;worker.ipc=None;worker.close()

    def test_archive_backpressure_and_drain_all_segments(self):
        receiver=CommentReceiver();receiver.archive=True;receiver.uri='view'
        received=[];running=0;peak=0;lock=threading.Lock()
        def segment(uri):
            nonlocal running,peak
            with lock:running+=1;peak=max(peak,running)
            time.sleep(.035)
            with lock:received.append(uri);running-=1
        with patch.object(receiver,'_fetch',return_value=iter(range(20))),patch('nicoview.comments.decode_entry',side_effect=lambda n:('segment',str(n))),patch.object(receiver,'_segment',side_effect=segment):
            receiver.thread=threading.Thread(target=receiver._views);receiver.thread.start()
            self.assertTrue(receiver.wait_complete())
        self.assertEqual(sorted(received),sorted(map(str,range(20))))
        self.assertLessEqual(peak,4);self.assertFalse(receiver.workers)

    def test_recording_windows_device_names(self):
        from nicoview.recording import safe_name
        for name in ('CON','con.txt','PRN','AUX','NUL','COM1','LPT9.log'):
            self.assertTrue(safe_name(name).startswith('_'))
        self.assertLessEqual(len(safe_name('x'*200)),60)

    def test_player_end_reasons(self):
        for seekable,reason,successful in ((False,'eof',False),(False,'error',False),(True,'eof',True),(True,'error',False)):
            events=[];worker=Worker(events.append);worker.seekable=seekable
            worker.player=MagicMock();worker.player.poll.return_value=None
            worker.ipc=PlayerIPC('unused')
            worker.ipc._consume((json.dumps({'event':'end-file','reason':reason,'error':'failure'})+'\n').encode())
            worker._watch_player()
            self.assertEqual(worker.player_completed,successful)
            self.assertEqual(any(e['type']=='error' for e in events),not successful)
            worker.player=None;worker.ipc=None;worker.close()

    def test_both_natural_eof_keeps_recording_and_archive_drain_alive(self):
        import io
        import tempfile
        from nicoview.comments import Comment
        events=[];worker=Worker(events.append);worker.seekable=True
        archive_finished=threading.Event()
        class Source:
            def open(self):
                # Playback EOF precedes the completion of this recording source.
                worker.ipc._consume(b'{"event":"end-file","reason":"eof"}\n')
                time.sleep(.2)
                self.assert_running=not worker.stop.is_set()
                return io.BytesIO(b'video')
        source=Source()
        def launch(*args):
            worker.player=MagicMock();worker.player.poll.return_value=None
            worker.ipc=PlayerIPC('unused')
            threading.Thread(target=worker._watch_player,daemon=True).start()
        plugin=SimpleNamespace(title='offline',author='test',id='lv1',program={},posting_allowed=False,is_timeshift=True,streams=lambda:{'best':source})
        receiver=MagicMock();receiver.thread=threading.current_thread()
        def drain(stop):
            time.sleep(.05)
            self.assertFalse(stop.is_set())
            self.assertFalse(worker.recording.closed)
            worker.recording.add_comment(Comment('late','archive tail',0),2)
            archive_finished.set();return True
        receiver.wait_complete.side_effect=drain;worker.receiver=receiver
        with tempfile.TemporaryDirectory() as folder,patch('nicoview.worker.stream_plugin',return_value=plugin),patch('nicoview.worker.MediaProxy'),patch.object(worker,'_launch',side_effect=launch):
            worker.settings['recording_dir']=folder
            worker.run({'mode':'both','url':'https://live.nicovideo.jp/watch/lv1','player_path':__file__,'credentials':None})
            self.assertTrue(source.assert_running);self.assertTrue(archive_finished.is_set())
            self.assertEqual(worker.recording.metadata['state'],'complete')
            self.assertIn('archive tail',worker.recording.comment_path.read_text(encoding='utf-8'))
            self.assertTrue(next(e['ok'] for e in events if e['type']=='completed'))
        worker.close()

    def record_timeshift(self,recorded,playlist=None,program=None,read=None):
        """Record an offline timeshift; returns (metadata state, events)."""
        import io
        import tempfile
        events=[];worker=Worker(events.append)
        class Reader(io.BytesIO):pass
        def open_source():
            reader=Reader(b'video')
            if playlist is not None:
                reader.worker=SimpleNamespace(playlist_end=len(playlist),playlist_segments=[SimpleNamespace(duration=d,uri=u) for d,u in playlist])
            if read:reader.read=lambda size,real=reader.read:read(worker,real(size))
            return reader
        plugin=SimpleNamespace(title='offline',author='test',id='lv1',program=program or {},posting_allowed=False,is_timeshift=True,
                               streams=lambda:{'best':SimpleNamespace(open=open_source)})
        with tempfile.TemporaryDirectory() as folder,patch('nicoview.worker.stream_plugin',return_value=plugin), \
             patch('nicoview.worker.probe_ts_info',return_value={'duration':recorded}):
            worker.settings['recording_dir']=folder
            worker.run({'mode':'record','url':'https://live.nicovideo.jp/watch/lv1','player_path':'','ffmpeg_path':__file__,'credentials':None})
            state=worker.recording.metadata['state']
        worker.close()
        return state,events

    def test_timeshift_cut_short_is_not_complete(self):
        program={'openTime':1000,'beginTime':1600,'endTime':3500}
        self.assertEqual(self.record_timeshift(2499.5,program=program)[0],'complete')
        state,events=self.record_timeshift(1200,program=program)
        self.assertEqual(state,'interrupted')
        self.assertTrue(any(e['type']=='error' and e.get('incomplete') is True for e in events),events)
        self.assertFalse(next(e['ok'] for e in events if e['type']=='completed'))

    def test_timeshift_playlist_length_wins_over_program_times(self):
        program={'openTime':1000,'endTime':20000}
        playlist=[(600,'a.cmfv'),(600,'b.cmfv'),(6000,'https://x/blank/c.cmfv')]
        self.assertEqual(self.record_timeshift(1200,playlist,program)[0],'complete')
        self.assertEqual(self.record_timeshift(600,playlist,program)[0],'interrupted')
        self.assertEqual(self.record_timeshift(1200,[],program)[0],'interrupted')  # never loaded

    def test_timeshift_read_error_or_stop_is_not_complete(self):
        def drop(worker,data):
            if not data:raise OSError('connection lost')
            return data
        state,events=self.record_timeshift(2500,read=drop)
        self.assertEqual(state,'interrupted');self.assertTrue(any(e.get('incomplete') for e in events))
        def stop(worker,data):
            if not data:worker.stop.set()
            return data
        state,events=self.record_timeshift(2500,read=stop)
        self.assertEqual(state,'interrupted');self.assertFalse(any(e['type']=='error' for e in events))

    def test_manual_stop_does_not_invent_player_failure(self):
        events=[];worker=Worker(events.append);worker.stop.set();worker.player=MagicMock()
        worker._watch_player();self.assertEqual(events,[])
        worker.player=None;worker.close()

    def test_stalled_playback_triggers_reconnect_error_unless_paused(self):
        events=[];worker=Worker(events.append);worker.seekable=False;worker.stall_timeout=0.15
        worker.proxy=object();worker.player=MagicMock();worker.player.poll.return_value=None
        worker.ipc=PlayerIPC('unused')
        worker.ipc._consume(b'{"event":"property-change","name":"pause","data":false}\n')
        worker.ipc._consume(b'{"event":"property-change","name":"time-pos","data":10.0}\n')
        worker._watch_player()
        self.assertTrue(worker.stop.is_set())
        self.assertTrue(any(e['type']=='error' and '再生が停止しました' in e.get('text','') for e in events),events)
        worker.player=None;worker.ipc=None;worker.close()

        events=[];worker=Worker(events.append);worker.seekable=False;worker.stall_timeout=0.15
        worker.proxy=object();worker.player=MagicMock();worker.player.poll.return_value=None
        worker.ipc=PlayerIPC('unused')
        worker.ipc._consume(b'{"event":"property-change","name":"pause","data":true}\n')
        worker.ipc._consume(b'{"event":"property-change","name":"time-pos","data":10.0}\n')
        threading.Thread(target=lambda:(time.sleep(0.25),worker.stop.set()),daemon=True).start()
        worker._watch_player()
        self.assertEqual(events,[])
        worker.player=None;worker.ipc=None;worker.close()

    def test_interrupted_both_remains_unsuccessful_after_player_stop(self):
        import io
        import tempfile
        events=[];worker=Worker(events.append)
        class Source:
            def open(self):return io.BytesIO(b'video')
        plugin=SimpleNamespace(title='offline',author='test',id='lv1',program={},posting_allowed=False,is_timeshift=False,streams=lambda:{'best':Source()})
        def launch(*args):
            # Playback stops only after recording reached an unexpected live EOF.
            threading.Thread(target=lambda:(time.sleep(.2),worker.stop.set()),daemon=True).start()
        with tempfile.TemporaryDirectory() as folder,patch('nicoview.worker.stream_plugin',return_value=plugin),patch('nicoview.worker.MediaProxy'),patch.object(worker,'_launch',side_effect=launch):
            worker.settings['recording_dir']=folder
            worker.run({'mode':'both','url':'https://live.nicovideo.jp/watch/lv1','player_path':__file__,'credentials':None})
            self.assertEqual(worker.recording.metadata['state'],'interrupted')
            self.assertFalse(next(e['ok'] for e in events if e['type']=='completed'))
            self.assertEqual(sum(e['type']=='job_ready' for e in events),1)
        worker.close()


    @unittest.skipUnless(os.name=='nt','send-side draining is the Windows pipe path; POSIX drains on the reader thread')
    def test_ipc_send_drains_pending_replies_and_overlay_bounds_burst(self):
        import io
        from nicoview.comments import Comment
        ipc=PlayerIPC('unused');ipc.file=io.BytesIO()
        with patch.object(ipc,'_read_available',return_value=b'{"event":"property-change","name":"time-pos","data":4.5}\n'):
            ipc.send(['script-message','nico-comment','hello','FFFFFF'])
        self.assertEqual(ipc.snapshot().get('time-pos'),4.5)
        worker=Worker(lambda e:None);worker.current='burst';worker.ipc=MagicMock()
        now=time.monotonic()
        for i in range(200):worker.comments.add(Comment(str(i),f'c{i}',now-1))
        with patch.object(worker.stop,'wait',side_effect=[False,True]):
            worker._overlay()
        comment_calls=[c for c in worker.ipc.send.call_args_list if c.args[0][:2]==['script-message','nico-comment']]
        self.assertEqual(len(comment_calls),60)
        self.assertEqual(comment_calls[-1].args[0][2],'c199')
        worker.ipc=None;worker.close()

    @unittest.skipUnless(os.name=='nt','send-side draining is the Windows pipe path; POSIX drains on the reader thread')
    def test_ipc_reader_and_snapshot_remain_usable_during_blocked_write(self):
        writing=threading.Event();release_writer=threading.Event();drained=threading.Event()
        snapshot_done=threading.Event()
        class BlockedWriter:
            def write(self,data):
                writing.set()
                release_writer.wait(5)
            def close(self):pass
        ipc=PlayerIPC('unused');ipc.file=BlockedWriter()
        def read_available():
            if writing.is_set() and not drained.is_set():
                drained.set()
                return b'{"event":"property-change","name":"time-pos","data":4.5}\n'
            return b''
        def snapshot():
            ipc.snapshot();snapshot_done.set()
        sender=threading.Thread(target=ipc.send,args=(['script-message','test'],),daemon=True)
        reader=threading.Thread(target=ipc._drain,daemon=True)
        observer=threading.Thread(target=snapshot,daemon=True)
        with patch.object(ipc,'_read_available',side_effect=read_available):
            try:
                sender.start();self.assertTrue(writing.wait(1))
                reader.start();observer.start()
                self.assertTrue(drained.wait(1),'Reader must drain while a write is blocked')
                self.assertTrue(snapshot_done.wait(1),'Snapshot must remain available during blocked writes')
                self.assertTrue(sender.is_alive(),'The write should remain blocked during reader/state checks')
            finally:
                ipc.closed=True;release_writer.set()
                for thread in (sender,reader,observer):
                    if thread.ident is not None:thread.join(1)
        self.assertEqual(ipc.snapshot().get('time-pos'),4.5)
