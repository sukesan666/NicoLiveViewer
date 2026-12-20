import gc
import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch
from nicoview.comments import Comment
from nicoview.library import scan_library
from nicoview.preferences import PreferenceStore
from nicoview.recording import Recording
from nicoview.studio_ui import StudioApp, check_resources, mode_label
from test_studio_shell import FakeController

URL='https://live.nicovideo.jp/watch/lv351511418'


class ManualCommentsOnly(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=tk.Tk();self.root.withdraw()
        self.app=StudioApp(self.root,PreferenceStore(self.temp.name),FakeController,background=False)
        self.app.settings.update(player_path=__file__,svp_player_path=__file__,recording_dir=self.temp.name,ffmpeg_path=__file__)
        # No real toasts or sounds from these tests.
        self.app.windows_notification.notify=lambda *args,**kwargs:None
        self.app.sound.notify=lambda *args,**kwargs:None
    def tearDown(self):
        self.app.shutdown();self.temp.cleanup()
        # Mocks form reference cycles that keep this Tk alive; collect it here
        # on the main thread, not later inside another test's worker thread.
        del self.app,self.root;gc.collect()

    def test_menu_has_comments_only_entry_for_entered_url(self):
        with patch('nicoview.studio_ui.MenuBar') as bar:
            self.app.build_menu()
        items=dict(next(c.args[1] for c in bar.return_value.add.call_args_list if c.args[0]=='録画・予約'))
        self.assertIn('入力したURLのコメントだけ保存',items)
        self.app.url.set(URL)
        with patch.object(self.app,'launch',return_value=True) as launch:
            items['入力したURLのコメントだけ保存']()
        launch.assert_called_once_with({'url':URL},'record',record_scope='comments')

    def test_launch_passes_scope_and_labels_the_job(self):
        self.app.url.set(URL)
        self.assertTrue(self.app.launch_url('record',record_scope='comments'))
        ident,job=next(iter(self.app.jobs.items()))
        self.assertEqual(job['controller'].kw['mode'],'record')
        self.assertEqual(job['controller'].kw['record_scope'],'comments')
        self.assertEqual(job['record_scope'],'comments')
        self.assertEqual(self.app.tree.item(ident,'values')[1],'コメント保存')
        self.app.handle_event(ident,{'type':'recording','path':'x','state':'recording'})
        self.assertEqual(job['state'],'コメント保存中')

    def test_full_record_does_not_send_scope(self):
        self.assertTrue(self.app.launch({'url':URL},'record'))
        job=next(iter(self.app.jobs.values()))
        self.assertNotIn('record_scope',job['controller'].kw)
        self.assertEqual(job['record_scope'],'full')

    def test_comments_only_needs_record_mode_and_shares_the_record_slot(self):
        self.assertFalse(self.app.launch({'url':URL},'both',record_scope='comments'))
        self.assertFalse(self.app.launch({'url':URL},'play',record_scope='comments'))
        self.assertTrue(self.app.launch({'url':URL},'record',record_scope='comments'))
        # A recording already includes comments: the two cannot run together.
        self.assertFalse(self.app.launch({'url':URL},'record'))
        self.assertTrue(self.app.launch({'url':URL},'play'))
        self.assertEqual(len(self.app.jobs),2)

    def test_scheduled_program_scope_is_used(self):
        self.assertTrue(self.app.launch({'url':URL,'record_scope':'comments'},'record'))
        self.assertEqual(next(iter(self.app.jobs.values()))['controller'].kw['record_scope'],'comments')

    def test_restart_keeps_scope(self):
        self.app.launch({'url':URL},'record',record_scope='comments')
        ident,job=next(iter(self.app.jobs.items()))
        job['error']=True;job['controller'].busy=False;job['ready']=True
        with patch.object(self.root,'after'):self.app.handle_event(ident,{'type':'stopped'})
        self.assertTrue(job['restart_pending'])
        self.app.restart(ident)
        self.assertEqual(self.app.jobs[ident]['controller'].kw['record_scope'],'comments')

    def test_toasts_use_comment_wording(self):
        self.app.launch({'url':URL,'title':'11話上映会'},'record',record_scope='comments')
        ident=next(iter(self.app.jobs))
        with patch.object(self.app,'notify_windows') as notify:
            self.app.handle_event(ident,{'type':'job_ready','player_pid':0})
            self.app.handle_event(ident,{'type':'completed','ok':True,'path':'comments.jsonl'})
        titles=[c.args[0] for c in notify.call_args_list]
        self.assertEqual(titles,['コメントの保存を開始しました','コメントの保存が完了しました'])

    def test_resources_skip_large_disk_reserve_for_comments(self):
        settings=dict(self.app.settings)
        with patch('nicoview.studio_ui.shutil.disk_usage') as usage:
            usage.return_value.free=100*1024*1024
            self.assertFalse(check_resources(settings,'record')[0])
            self.assertEqual(check_resources(settings,'record',record_scope='comments'),(True,''))
            usage.return_value.free=1024*1024
            self.assertFalse(check_resources(settings,'record',record_scope='comments')[0])
        settings['max_jobs']=1
        self.assertFalse(check_resources(settings,'record',active_count=1,record_scope='comments')[0])

    def test_discovery_context_menu_choice_launches_comments_only(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from nicoview.discovery_ui import _Selector
        fake=SimpleNamespace(schedule=False,schedule_mode=None,kind='onair',rows={'k':{'url':URL}},
                             on_select=MagicMock(return_value=True),persistent=False,_session_toggled={},checked=set())
        _Selector.choose(fake,'comments',row='k')
        fake.on_select.assert_called_once_with({'url':URL},'record',record_scope='comments')

    def test_mode_label(self):
        self.assertEqual(mode_label('record','comments'),'コメント保存')
        self.assertEqual(mode_label('record'),'録画')
        self.assertEqual(mode_label('both','comments'),'再生＋録画')


class LibraryCommentsOnly(unittest.TestCase):
    def save(self,folder,complete,comments=1):
        rec=Recording(folder,{'title':'11話上映会','author':'彼方から'},comments_only=True)
        for i in range(comments):rec.add_comment(Comment(str(i),'c',0),i)
        rec.finish(complete);return rec

    def test_comments_only_saves_are_listed_with_their_state(self):
        with tempfile.TemporaryDirectory() as folder:
            done=self.save(folder,True,2);broken=self.save(folder,False)
            rows={r['path']:r for r in scan_library(folder)}
            self.assertEqual(set(rows),{str(done.path),str(broken.path)})
            self.assertEqual(rows[str(done.path)]['kind'],'comments')
            self.assertEqual(rows[str(done.path)]['state'],'complete')
            self.assertEqual(rows[str(done.path)]['comment_count'],2)
            self.assertEqual(rows[str(broken.path)]['state'],'interrupted')
            self.assertTrue(rows[str(broken.path)]['path'].endswith('comments.partial.jsonl'))

    def test_recording_in_progress_is_interrupted_and_lost_file_is_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            rec=Recording(folder,{'title':'t','author':'a'},comments_only=True)
            row=scan_library(folder)[0]
            self.assertEqual((row['kind'],row['state']),('comments','interrupted'))
            rec.finish(False);rec.path.unlink()
            self.assertEqual(scan_library(folder)[0]['state'],'missing')

    def test_video_rows_are_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            rec=Recording(folder,{'title':'t','author':'a'});rec.write(b'x');rec.finish(True)
            row=scan_library(folder)[0]
            self.assertEqual((row['kind'],row['state'],row['path']),('video','complete',str(rec.path)))

    def test_library_window_opens_folder_instead_of_playing(self):
        from nicoview.library_ui import LibraryWindow
        root=tk.Tk();root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as folder:
                rec=self.save(folder,True)
                played=[]
                window=LibraryWindow(root,folder,[],lambda *a:played.append(a))
                window.rows=scan_library(folder);window.render()
                self.assertIn('コメントのみ',window.tree.item('0','values')[1])
                window.tree.selection_set('0')
                with patch('nicoview.library_ui.open_folder') as opened:
                    window.play();window._double_click()
                self.assertEqual(played,[])
                self.assertEqual([c.args[0] for c in opened.call_args_list],[rec.path.parent]*2)
                window.preview()
                self.assertIn('映像なし',window.thumbnail.cget('text'))
                window.destroy()
        finally:root.destroy()


if __name__=='__main__':
    unittest.main()
