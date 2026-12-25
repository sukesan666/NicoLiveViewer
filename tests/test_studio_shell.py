import tempfile
import tkinter as tk
from tkinter import ttk
import unittest
from pathlib import Path
from unittest.mock import patch
from nicoview.preferences import PreferenceStore
from nicoview.studio_ui import StudioApp

class FakeController:
    instances=[]
    def __init__(self):
        self.busy=False; self.settings={}; self.events=[]; self.current='test'; self.closed=False
        self.instances.append(self)
    def configure(self,settings): self.settings=dict(settings)
    def start_job(self,*args,**kw): self.args=args;self.kw=kw;self.busy=True;return self.current
    def poll_events(self):
        events,self.events=self.events,[]
        if any(e['type']=='stopped' for e in events):self.busy=False
        return events
    def control(self,*args):self.control_args=args
    def stop(self):self.busy=False
    def close(self):self.closed=True;self.busy=False

class ShellTests(unittest.TestCase):
    def test_background_startup_removes_restored_expired_recording(self):
        store=PreferenceStore(Path(self.temp.name)/'startup')
        store.save_settings({'first_run_complete':True})
        store.save_state({'default_anime_comments_rule':True,'reservations':[
            {'id':'expired','url':'https://live.nicovideo.jp/watch/lv1','start':1000,'mode':'record'},
            {'id':'recurring','user_id':'123','mode':'record'}]})
        root=tk.Tk();root.withdraw();startup=None
        try:
            with patch.object(store,'migrate'),patch('nicoview.studio_ui.time.time',return_value=4600):
                startup=StudioApp(root,store,FakeController,background=True)
            self.assertEqual([r['id'] for r in startup.scheduler.snapshot()],['recurring'])
            saved=store.load_state()
            self.assertEqual([r['id'] for r in saved['reservations']],['recurring'])
            self.assertEqual(saved['executions'][-1]['status'],'予約期限切れ')
        finally:
            if startup:startup.shutdown()
            else:root.destroy()

    def test_schedule_tick_expires_recording_reservation_and_saves_reason(self):
        ident=self.app.scheduler.add({'url':'https://live.nicovideo.jp/watch/lv1','start':1000},'record')
        self.app.open_reservations()
        with patch('nicoview.studio_ui.time.time',return_value=4600),patch.object(self.root,'after'),patch('nicoview.catalog.Catalog') as catalog:
            self.app.schedule_tick()
        self.assertEqual(self.app.scheduler.snapshot(),[])
        self.assertFalse(self.app.reservations_tree.exists(ident))
        saved=self.app.store.load_state()
        self.assertEqual(saved['reservations'],[])
        self.assertEqual(saved['executions'][-1]['status'],'予約期限切れ')
        self.assertIn('1時間',saved['executions'][-1]['reason'])
        catalog.assert_not_called()

    def test_expiry_keeps_busy_recording_and_reconnect_wait(self):
        self.app.settings.update(recording_dir=self.temp.name,ffmpeg_path=__file__)
        program={'url':'https://live.nicovideo.jp/watch/lv1','start':1000}
        ident=self.app.scheduler.add(program,'record')
        self.assertTrue(self.app.launch(program,'record',schedule_id=ident))
        job=next(iter(self.app.jobs.values()))
        for busy,restarting in ((True,False),(False,True)):
            job['controller'].busy=busy;job['restart_pending']=restarting
            with patch('nicoview.studio_ui.time.time',return_value=4600),patch.object(self.root,'after'):
                self.app.schedule_tick()
            self.assertEqual([r['id'] for r in self.app.scheduler.snapshot()],[ident])

    def test_queued_launch_cannot_start_after_recording_deadline(self):
        self.app.settings.update(recording_dir=self.temp.name,ffmpeg_path=__file__)
        program={'url':'https://live.nicovideo.jp/watch/lv1','start':1000}
        ident=self.app.scheduler.add(program,'record')
        self.app.scheduler.records[0]['state']='queued'
        self.app.events.put(('launch',(ident,program,'record')))
        with patch('nicoview.studio_ui.time.time',return_value=4600),patch.object(self.root,'after'):
            self.app.poll()
        self.assertEqual(self.app.jobs,{})
        self.assertEqual(self.app.scheduler.snapshot(),[])
        self.assertEqual(self.app.store.load_state()['reservations'],[])

    def test_late_push_cannot_queue_expired_recording(self):
        self.app.settings.update(recording_dir=self.temp.name,ffmpeg_path=__file__)
        program={'url':'https://live.nicovideo.jp/watch/lv1','id':'lv1','start':1000}
        self.app.scheduler.add(program,'record')
        with patch('nicoview.studio_ui.time.time',return_value=4600),patch('nicoview.studio_ui.parse_notification',return_value=program):
            self.app.handle_push({})
        self.assertEqual(self.app.scheduler.snapshot(),[])
        self.assertTrue(self.app.events.empty())

    def test_stopping_an_idle_reconnect_removes_single_reservation(self):
        self.app.settings.update(recording_dir=self.temp.name,ffmpeg_path=__file__)
        program={'url':'https://live.nicovideo.jp/watch/lv1'}
        ident=self.app.scheduler.add(program,'record')
        self.assertTrue(self.app.launch(program,'record',schedule_id=ident))
        job_id,job=next(iter(self.app.jobs.items()))
        self.app.handle_event(job_id,{'type':'job_ready'})
        job['controller'].busy=False
        job['restart_pending']=True
        self.app.stop_job(job)
        self.assertEqual(self.app.jobs,{})
        self.assertEqual(self.app.scheduler.snapshot(),[])
        self.assertEqual(self.app.store.load_state()['reservations'],[])

    def test_clear_execution_history_is_saved_and_recording_continues(self):
        self.app.settings.update(recording_dir=self.temp.name,ffmpeg_path=__file__)
        recording=Path(self.temp.name)/'recording.ts'
        recording.write_bytes(b'offline recording')
        self.app.scheduler.add({'url':'https://live.nicovideo.jp/watch/lv1'},'record')
        self.app.executions=[{'time':number+1,'title':'Earlier execution','status':'開始'}
                             for number in range(230)]
        self.assertTrue(self.app.launch({'url':'https://live.nicovideo.jp/watch/lv2'},'record'))
        job=next(iter(self.app.jobs.values()))
        self.app.history=[{'local_path':str(recording),'title':'Recording','position':42}]
        self.app.save_state()
        reservations=self.app.scheduler.snapshot()
        history=list(self.app.history)
        self.app.open_reservations()

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        widgets=list(descendants(self.app.reservation_window))
        button=next((w for w in widgets if isinstance(w,ttk.Button)
                     and w.cget('text')=='実行履歴をクリア'),None)
        self.assertIsNotNone(button)
        book=next(w for w in widgets if isinstance(w,ttk.Notebook))
        self.root.deiconify();book.select(1);self.root.update()
        self.assertTrue(button.winfo_ismapped())
        self.assertLess(button.winfo_rootx()-self.app.reservation_window.winfo_rootx(),40)
        self.assertLessEqual(button.winfo_rooty()+button.winfo_height(),book.winfo_rooty())
        self.assertGreater(len(self.app.executions),len(self.app.execution_tree.get_children()))
        button.invoke()
        self.assertEqual(self.app.executions,[])
        self.assertEqual(self.app.execution_tree.get_children(),())
        saved=self.app.store.load_state()
        self.assertEqual(saved['executions'],[])
        self.assertEqual(saved['reservations'],reservations)
        self.assertEqual(saved['history'],history)
        self.assertTrue(job['controller'].busy)
        self.assertTrue(recording.exists())
        self.app.execution(job,'完了');self.app.save_state();self.app.refresh_reservations()
        self.assertEqual(len(self.app.execution_tree.get_children()),1)
        self.assertEqual(self.app.store.load_state()['executions'][0]['status'],'完了')

    def test_same_program_allows_one_play_and_one_record(self):
        self.app.settings.update(recording_dir=self.temp.name,ffmpeg_path=__file__)
        p={'url':'https://live.nicovideo.jp/watch/lv1'}
        self.assertTrue(self.app.launch(p,'play'))
        self.assertFalse(self.app.launch({'url':p['url']+'?status=onair'},'play'))
        self.assertTrue(self.app.launch(p,'record'))
        self.assertFalse(self.app.launch(p,'record'))
        self.assertFalse(self.app.launch(p,'both'))
        self.assertEqual(len(self.app.jobs),2)

    def test_player_closed_removes_only_play_row_without_reconnect(self):
        self.app.settings.update(recording_dir=self.temp.name,ffmpeg_path=__file__)
        p={'url':'https://live.nicovideo.jp/watch/lv1'}
        self.app.launch(p,'play');ident=next(iter(self.app.jobs))
        self.app.launch(p,'record')
        job=self.app.jobs[ident];job['error']=True;job['controller'].busy=False
        with patch.object(self.root,'after') as after:
            self.app.handle_event(ident,{'type':'player_closed'})
            self.app.handle_event(ident,{'type':'stopped'})
            after.assert_not_called()
        self.assertNotIn(ident,self.app.jobs)
        self.assertFalse(self.app.tree.exists(ident))
        self.assertEqual([j['mode'] for j in self.app.jobs.values()],['record'])

    def test_retry_reuses_row_and_pending_retry_blocks_duplicate(self):
        p={'url':'https://live.nicovideo.jp/watch/lv1'}
        self.app.launch(p);ident=next(iter(self.app.jobs));job=self.app.jobs[ident]
        job['error']=True;job['controller'].busy=False
        with patch.object(self.root,'after'):
            self.app.handle_event(ident,{'type':'stopped'})
        self.assertFalse(self.app.launch(p))
        self.app.restart(ident)
        self.assertEqual(list(self.app.jobs),[ident])
        self.assertEqual(self.app.jobs[ident]['retries'],1)
        self.assertEqual(self.app.tree.get_children(),(ident,))

    def test_stop_during_retry_removes_row_and_cancels_retry(self):
        self.app.launch({'url':'https://live.nicovideo.jp/watch/lv1'})
        ident=next(iter(self.app.jobs));job=self.app.jobs[ident]
        job['error']=True;job['controller'].busy=False
        with patch.object(self.root,'after'):self.app.handle_event(ident,{'type':'stopped'})
        self.app.stop_job(job);self.app.restart(ident)
        self.assertEqual(self.app.jobs,{})

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=tk.Tk();self.root.withdraw()
        self.app=StudioApp(self.root,PreferenceStore(self.temp.name),FakeController,background=False)
        self.app.settings.update(player_path=__file__,svp_player_path=__file__,svp_enabled=True)
    def tearDown(self):self.app.shutdown();self.temp.cleanup()
    def test_only_first_player_has_svp_recording_does_not_consume_slot(self):
        self.app.settings.update(recording_dir=self.temp.name,ffmpeg_path=__file__)
        self.assertTrue(self.app.launch({'url':'https://live.nicovideo.jp/watch/lv1'},'record'))
        self.assertTrue(self.app.launch({'url':'https://live.nicovideo.jp/watch/lv2'},'play'))
        self.assertTrue(self.app.launch({'url':'https://live.nicovideo.jp/watch/lv3'},'play'))
        jobs=list(self.app.jobs.values())
        self.assertFalse(jobs[0]['controller'].settings['svp_enabled'])
        self.assertTrue(jobs[1]['controller'].settings['svp_enabled'])
        self.assertFalse(jobs[2]['controller'].settings['svp_enabled'])
        self.assertTrue(jobs[2]['controller'].settings['muted'])
    def test_limit_does_not_start_another_worker(self):
        self.app.settings['max_jobs']=1
        self.assertTrue(self.app.launch({'url':'https://live.nicovideo.jp/watch/lv1'}))
        self.assertFalse(self.app.launch({'url':'https://live.nicovideo.jp/watch/lv2'}))
        self.assertEqual(len(self.app.jobs),1)
    def test_position_is_saved_and_selected_job_controlled(self):
        self.app.launch({'url':'https://live.nicovideo.jp/watch/lv1','title':'test'})
        ident=next(iter(self.app.jobs));job=self.app.jobs[ident]
        self.app.handle_event(ident,{'type':'position','position':31,'duration':120,'paused':False,'seekable':True})
        self.app.save_state()
        self.assertEqual(self.app.store.load_state()['history'][0]['position'],31)
        self.app.selected_control('seek',45)
        self.assertEqual(job['controller'].control_args,('seek',45))

    def test_reservation_acknowledges_only_ready_and_retries_failed_start(self):
        program={'url':'https://live.nicovideo.jp/watch/lv1'}
        rid=self.app.scheduler.add(program,'play')
        self.app.launch(program,schedule_id=rid)
        self.assertNotEqual(self.app.scheduler.snapshot()[0]['state'],'started')
        ident=next(iter(self.app.jobs))
        self.app.handle_event(ident,{'type':'job_ready'})
        self.assertEqual(self.app.scheduler.snapshot()[0]['state'],'started')
        self.assertEqual(self.app.scheduler.snapshot()[0]['message'],'実行中')
        self.app.handle_event(ident,{'type':'completed','ok':True})
        self.app.handle_event(ident,{'type':'stopped'})
        self.assertEqual(self.app.scheduler.snapshot(),[])
        self.assertEqual(self.app.executions[-1]['status'],'完了')

    def test_stale_auth_failure_cannot_clear_new_login(self):
        self.app.account.login.set(True);self.app.account.browser_session=[{'value':'old'}]
        self.app.launch({'url':'https://live.nicovideo.jp/watch/lv1'})
        self.app.account.browser_session=[{'value':'new'}]
        with patch.object(self.app.account.session_store,'delete') as delete:
            self.app.handle_event(next(iter(self.app.jobs)),{'type':'session_invalid'})
            delete.assert_not_called()
        self.assertEqual(self.app.account.browser_session,[{'value':'new'}])

    def test_exit_rejects_late_launch(self):
        self.app.closing=True
        self.assertFalse(self.app.launch({'url':'https://live.nicovideo.jp/watch/lv1'}))

    def test_discovery_and_schedule_dialogs_accept_shell_options(self):
        with patch('nicoview.discovery_ui.Catalog'):
            # Pages of the main window: opening one closes the other.
            self.app.open_discovery()
            self.assertEqual(self.app.page_name,'discovery')
            first=self.app.page_host
            self.app.open_schedule_picker('record')
            self.assertEqual(self.app.page_name,'schedule')
            self.assertFalse(first.winfo_exists())

    def test_exit_with_a_page_open(self):
        self.app.open_reservations()
        self.app.shutdown()  # raised TclError: the main content was gone already
        self.assertTrue(self.app.closed)

    def test_reservations_and_execution_history_columns_are_sortable(self):
        self.app.scheduler.add({'title':'B番組','url':'https://live.nicovideo.jp/watch/lv2','start':2000,'source':'公式タグ：ゲーム'},'record')
        self.app.scheduler.add({'title':'A番組','url':'https://live.nicovideo.jp/watch/lv1','start':3000},'play')
        self.app.executions=[
            {'time':1000,'title':'Z実行','status':'自動起動しました','source':'公式キーワード：アニメ'},
            {'time':2000,'title':'A実行','status':'自動録画を開始しました','source':'手動'},
        ]
        self.app.open_reservations()
        self.app.sort_reservations('title')
        titles=[self.app.reservations_tree.item(i,'values')[2] for i in self.app.reservations_tree.get_children()]
        sources=[self.app.reservations_tree.item(i,'values')[3] for i in self.app.reservations_tree.get_children()]
        self.assertEqual(titles,['A番組','B番組'])
        self.assertEqual(sources,['手動','公式タグ：ゲーム'])
        self.assertTrue(self.app.reservations_tree.heading('title')['text'].endswith('▲'))
        self.app.sort_reservations('title')
        titles=[self.app.reservations_tree.item(i,'values')[2] for i in self.app.reservations_tree.get_children()]
        self.assertEqual(titles,['B番組','A番組'])
        self.assertTrue(self.app.reservations_tree.heading('title')['text'].endswith('▼'))
        self.app.sort_reservations('source')
        sources=[self.app.reservations_tree.item(i,'values')[3] for i in self.app.reservations_tree.get_children()]
        self.assertEqual(sources,['公式タグ：ゲーム','手動'])
        self.app.sort_reservations('start')
        titles=[self.app.reservations_tree.item(i,'values')[2] for i in self.app.reservations_tree.get_children()]
        self.assertEqual(titles,['B番組','A番組'])
        self.app.sort_executions('title')
        exec_titles=[self.app.execution_tree.item(i,'values')[1] for i in self.app.execution_tree.get_children()]
        self.assertEqual(exec_titles,['A実行','Z実行'])
        self.app.sort_executions('time')
        exec_titles=[self.app.execution_tree.item(i,'values')[1] for i in self.app.execution_tree.get_children()]
        self.assertEqual(exec_titles,['Z実行','A実行'])
        self.app.sort_executions('source')
        exec_sources=[self.app.execution_tree.item(i,'values')[2] for i in self.app.execution_tree.get_children()]
        self.assertEqual(exec_sources,['公式キーワード：アニメ','手動'])

    def test_tray_minimize_hides_toplevels_and_show_stops_tray_icon(self):
        self.app.settings['tray']=True
        self.root.deiconify()
        self.app.open_reservations()
        self.root.update_idletasks()
        with patch('nicoview.studio_ui.TrayIcon') as tray_cls:
            tray=tray_cls.return_value
            tray.start.return_value=True
            self.app.close_requested()
            tray.start.assert_called_once()
            self.assertEqual(self.root.state(),'withdrawn')
            self.app.show()
            tray.stop.assert_called_once()
            self.assertEqual(self.root.state(),'normal')
            self.assertEqual(self.app.page_name,'reservations')  # the open page is still there

    def test_hide_anytime_checkbox_filters_reservations(self):
        self.app.scheduler.add({'title':'特定番組','url':'https://live.nicovideo.jp/watch/lv2','start':2000},'record')
        self.app.scheduler.add({'title':'ユーザー自動追従','user_id':'12345','start':0},'play')
        self.app.open_reservations()
        items=self.app.reservations_tree.get_children()
        self.assertEqual(len(items),2)
        starts=[self.app.reservations_tree.item(i,'values')[0] for i in items]
        self.assertIn('随時',starts)

        # Toggle hide anytime
        self.app.hide_anytime.set(True)
        self.app.on_toggle_hide_anytime()
        filtered_items=self.app.reservations_tree.get_children()
        self.assertEqual(len(filtered_items),1)
        self.assertEqual(self.app.reservations_tree.item(filtered_items[0],'values')[2],'特定番組')
        self.assertTrue(self.app.settings['hide_anytime'])

        # Untoggle hide anytime
        self.app.hide_anytime.set(False)
        self.app.on_toggle_hide_anytime()
        restored_items=self.app.reservations_tree.get_children()
        self.assertEqual(len(restored_items),2)
        self.assertFalse(self.app.settings['hide_anytime'])

if __name__=='__main__':unittest.main()


class PlatformTabTests(unittest.TestCase):
    """The 全部/ニコ生/Kick tab headers stay in view on every tab, also zoomed."""

    def test_platform_tabs_stay_visible_when_switching_tabs(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        store = PreferenceStore(temp.name)
        store.save_settings({**store.load_settings(), 'ui_scale': 150})
        root = tk.Tk()
        app = StudioApp(root, store, FakeController, background=False)
        self.addCleanup(app.shutdown)
        root.deiconify()
        root.geometry('1000x480')
        book = app.platform_book
        for index in range(book.index('end')):
            book.select(index)
            page = root.nametowidget(book.select())
            page.focus_set()
            for child in page.winfo_children():
                if isinstance(child, (ttk.Entry, ttk.Frame)):
                    child.focus_set()
            root.update()
            self.assertGreaterEqual(book.winfo_rooty(), root.winfo_rooty(),
                                    book.tab(index, 'text'))
            self.assertLess(book.winfo_rooty(), root.winfo_rooty() + 60,
                            book.tab(index, 'text'))

    def test_platform_tabs_stay_visible_on_subpages_and_switch_back(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = tk.Tk()
        app = StudioApp(root, PreferenceStore(temp.name), FakeController, background=False)
        self.addCleanup(app.shutdown)
        root.deiconify()
        root.geometry('1000x600')
        root.update()
        book = app.platform_book
        self.assertTrue(book.winfo_ismapped())
        # Open a sub-page; the platform tab bar must remain visible.
        app.open_reservations()
        root.update()
        self.assertEqual(app.page_name, 'reservations')
        self.assertTrue(book.winfo_ismapped())
        self.assertFalse(app.platform_stage.winfo_ismapped())
        self.assertTrue(app.page_host.winfo_ismapped())
        # Switching to another platform tab closes the sub-page and shows that tab.
        book.select(2)
        root.update()
        self.assertIsNone(app.page_name)
        self.assertTrue(app.platform_stage.winfo_ismapped())
        self.assertTrue(app.kick_panel.winfo_ismapped())
        # Clicking the already-selected tab while on a sub-page also closes the sub-page.
        app.show_page('テスト', 'test_page')
        root.update()
        self.assertEqual(app.page_name, 'test_page')
        app._on_platform_tab_click(type('E', (), {'x': 1, 'y': 1})())
        root.update()
        # With mock coordinates hitting tab 0 (different from current=2), page stays open until tab change;
        # verify exact same-tab click closes it.
        from unittest import mock
        with mock.patch.object(book, 'index', side_effect=lambda arg: 2 if arg in ('current', '@1,1') else 4):
            app._on_platform_tab_click(type('E', (), {'x': 1, 'y': 1})())
        root.update()
        self.assertIsNone(app.page_name)
        self.assertTrue(app.kick_panel.winfo_ismapped())


class KickPlayerEventTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = StudioApp(self.root, PreferenceStore(self.temp.name), FakeController, background=False)

    def tearDown(self):
        self.app.shutdown()
        self.temp.cleanup()

    def player(self, running=True, state='playing'):
        class Player:
            def __init__(self):
                self.stream = {'slug': 'someone', 'author': 'Someone', 'title': 't'}
                self.running = running
                self.state = state

            def stop(self):
                self.running = False
        return Player()

    def test_guard_events_update_status_and_state(self):
        player = self.player(state='reconnecting')
        self.app.kick_players['someone'] = player
        self.app.kick_player_event('someone', player, 'reconnecting')
        self.assertIn('Someone', self.app.status.get())
        self.assertIn('再接続', self.app.status.get())
        self.assertEqual(self.app.kick_running()[0][1]['state'], 'reconnecting')

    def test_an_ended_stream_left_open_can_be_played_again(self):
        old = self.player(state='ended')
        self.app.kick_players['someone'] = old
        started = []

        class Player:
            def __init__(self, stream, *args, **kwargs):
                self.stream, self.running, self.state, self.warnings = stream, False, 'playing', []

            def start(self):
                self.running = True
                started.append(self)
                return self

            def stop(self):
                self.running = False
        with patch('nicoview.studio_ui.KickPlayer', Player), \
                patch.object(self.app, 'notify_windows', lambda *a, **k: None):
            self.app.kick_start_player({'slug': 'someone', 'author': 'Someone'})
        self.assertFalse(old.running)
        self.assertEqual(len(started), 1)
        self.assertIs(self.app.kick_players['someone'], started[0])

    def test_ended_message_survives_cleanup_and_stale_players_are_ignored(self):
        player = self.player(running=False, state='ended')
        self.app.kick_players['someone'] = player
        self.app.kick_running()  # the panel tick cleans up the closed player
        self.app.kick_player_event('someone', player, 'ended')
        self.assertIn('終了', self.app.status.get())
        self.app.status.set('')
        newer = self.player()
        self.app.kick_players['someone'] = newer
        self.app.kick_player_event('someone', player, 'failed')
        self.assertEqual(self.app.status.get(), '')


class KickAutoStartAndAllTabTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = StudioApp(self.root, PreferenceStore(self.temp.name), FakeController, background=False)

    def tearDown(self):
        self.app.shutdown()
        self.temp.cleanup()

    def test_auto_start_retries_until_the_channel_api_reports_live(self):
        reads = []

        class Client:
            def __init__(self, cookies=None):
                self.http = None

            def channel(self, slug):
                reads.append(slug)
                if len(reads) < 3:
                    return {'slug': slug, 'is_live': False, 'playback_url': ''}
                return {'slug': slug, 'is_live': True, 'playback_url': 'https://cdn/x.m3u8', 'author': 'A'}

            def close(self):
                pass
        self.app.kick_mpc_path = lambda: __file__
        self.app.settings['kick_svp_auto_start'] = False
        with patch('nicoview.studio_ui.KickClient', Client), \
                patch('nicoview.studio_ui.best_variant_url', lambda url, http: url), \
                patch.object(self.app.stop_event, 'wait', return_value=False):
            self.app.kick_play_slug('someone', auto_start=True)
            for _ in range(200):
                if not self.app.events.empty():
                    break
                self.root.after(10)
                self.root.update()
        kind, data = self.app.events.get_nowait()
        self.assertEqual(kind, 'kick_play_ready')
        self.assertEqual(data[2], '')
        self.assertEqual(len(reads), 3)

    def test_all_tab_lists_live_followed_nico_users_and_plays_on_double_click(self):
        self.app.nico_followed_live = [
            {'id': 'lv100', 'url': 'https://live.nicovideo.jp/watch/lv100', 'title': 'テスト番組',
             'author': '投稿者', 'status': 'ON_AIR', 'provider': 'user'}]
        self.app.refresh_all_list()
        tree = self.app.all_tree
        self.assertIn('nico-live:lv100', tree.get_children())
        self.assertEqual(tuple(tree.item('nico-live:lv100', 'values')[1:3]), ('投稿者', 'テスト番組'))
        launched = []
        self.app.launch = lambda program, mode='play', **kw: launched.append((program.get('url'), mode)) or True
        tree.selection_set('nico-live:lv100')
        self.app._all_double_click(None)
        self.assertEqual(launched, [('https://live.nicovideo.jp/watch/lv100', 'play')])
        # An already playing/recording program is listed once, as a job.
        self.app.jobs['job1'] = {'title': 'テスト番組', 'state': '再生中', 'url': 'https://live.nicovideo.jp/watch/lv100',
                                 'program': {'author': '投稿者', 'url': 'https://live.nicovideo.jp/watch/lv100'}}
        self.app.refresh_all_list()
        self.assertNotIn('nico-live:lv100', tree.get_children())
        self.assertIn('nico:job1', tree.get_children())
        self.app.jobs.clear()


class KickGamificationRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = StudioApp(self.root, PreferenceStore(self.temp.name), FakeController, background=False)
        self.app.kick_session_store.load = lambda: [{'name': 'session_token', 'value': 'x'}]

    def tearDown(self):
        self.app.shutdown()
        self.temp.cleanup()

    def test_a_refresh_asked_for_while_one_runs_happens_after_it(self):
        started = []

        class Thread:
            def __init__(self, target=None, **kwargs):
                started.append(target)

            def start(self):
                pass
        with patch('nicoview.studio_ui.threading.Thread', Thread):
            self.app.kick_refresh_gamification()
            self.app.kick_refresh_gamification()  # e.g. right after a claim
            self.assertEqual(len(started), 1)
            self.app._handle_kick_gamification({'level': {'level': 1}, 'challenges': []}, '', False)
            self.root.update()
        self.assertEqual(len(started), 2)

    def test_a_client_that_cannot_be_made_does_not_leave_the_refresh_stuck(self):
        with patch('nicoview.studio_ui.KickClient', side_effect=RuntimeError('boom')):
            self.app.kick_refresh_gamification()
            for _ in range(100):
                self.app.poll() if hasattr(self.app, 'poll') else None
                self.root.update()
                if not self.app._kick_gamification_busy:
                    break
                import time
                time.sleep(0.02)
        self.assertFalse(self.app._kick_gamification_busy)

    def test_levels_and_rewards_are_read_again_only_once_an_hour(self):
        class Player:
            running = True
        self.app.kick_players = {'someone': Player()}
        calls = []
        self.app.kick_refresh_gamification = lambda manual=False: calls.append(manual)
        with patch('nicoview.studio_ui.time.time', return_value=10000.0):
            self.app._kick_last_gamification_at = 10000.0 - 3599
            self.app.schedule_tick()
            self.assertEqual(calls, [])
            self.app._kick_last_gamification_at = 10000.0 - 3600
            self.app.schedule_tick()
        self.assertEqual(calls, [False])
        self.app.kick_players = {}


class KickLiveStartTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = StudioApp(self.root, PreferenceStore(self.temp.name), FakeController, background=False)

    def tearDown(self):
        self.app.shutdown()
        self.temp.cleanup()

    def test_a_live_start_updates_that_row_without_reading_kick_again(self):
        self.app.kick_followed = [
            {'slug': 'a', 'author': 'A', 'title': 'old', 'is_live': True, 'viewers': 5},
            {'slug': 'b', 'author': 'B', 'title': 'b', 'is_live': False, 'viewers': 0}]
        refreshed, restarted = [], []
        self.app.kick_refresh_followed = lambda: refreshed.append(1)
        self.app.kick_restart_watcher = lambda: restarted.append(1)
        self.app.notify_windows = lambda *a, **k: None
        self.app.events.put(('kick_live_toast', {'slug': 'b', 'author': 'B', 'title': 'new title',
                                                 'thumbnail': 'https://files.kick.com/t.jpg'}))
        self.app.poll()
        self.assertEqual(refreshed, [])
        self.assertEqual(restarted, [])
        b = next(s for s in self.app.kick_followed if s['slug'] == 'b')
        self.assertTrue(b['is_live'])
        self.assertEqual(b['title'], 'new title')

    def test_after_a_reconnect_the_list_is_read_once_and_missed_starts_are_picked_up(self):
        self.app.kick_followed = [
            {'slug': 'a', 'author': 'A', 'title': 'a', 'is_live': True, 'viewers': 5},
            {'slug': 'b', 'author': 'B', 'title': 'b', 'is_live': False, 'viewers': 0}]
        reads, restarted, started = [], [], []
        self.app.kick_catch_up = lambda: (reads.append(1), setattr(self.app, '_kick_catchup_due', 0.0),
                                          setattr(self.app, '_kick_last_catchup_at', 1000.0))
        self.app.kick_restart_watcher = lambda: restarted.append(1)
        self.app.kick_handle_live_started = lambda s: started.append(s['slug'])
        with patch('nicoview.studio_ui.time.time', return_value=1000.0):
            self.app.events.put(('kick_watch_reconnected', None))
            self.app.events.put(('kick_watch_reconnected', None))  # flapping: no second read now
            self.app.poll()
        self.assertEqual(reads, [1])
        self.assertTrue(self.app._kick_catchup_due >= 1300.0)
        self.app._handle_kick_catch_up([
            {'slug': 'a', 'author': 'A', 'title': 'a', 'is_live': True, 'viewers': 5},
            {'slug': 'b', 'author': 'B', 'title': 'b2', 'is_live': True, 'viewers': 1},
            {'slug': 'c', 'author': 'C', 'title': 'c', 'is_live': True, 'viewers': 1}], '')
        self.assertEqual(started, ['b'])  # a was already live; c was not known before
        self.assertEqual(restarted, [1])
        self.assertTrue(next(s for s in self.app.kick_followed if s['slug'] == 'b')['is_live'])

    def test_a_catch_up_with_no_earlier_list_does_not_toast_everyone(self):
        started = []
        self.app.kick_followed = []
        self.app.kick_restart_watcher = lambda: None
        self.app.kick_handle_live_started = lambda s: started.append(s['slug'])
        self.app._handle_kick_catch_up([{'slug': 'a', 'author': 'A', 'title': 'a', 'is_live': True, 'viewers': 1}], '')
        self.assertEqual(started, [])

    def test_a_push_newer_than_the_catch_up_read_is_not_undone(self):
        self.app.kick_followed = [{'slug': 'b', 'author': 'B', 'title': 'b', 'is_live': False, 'viewers': 0}]
        self.app.kick_restart_watcher = lambda: None
        started = []
        self.app.kick_handle_live_started = lambda s: started.append(s['slug'])
        self.app._kick_last_catchup_at = 1000.0  # read began
        with patch('nicoview.studio_ui.time.time', return_value=1002.0):
            self.app._kick_mark_live({'slug': 'b', 'is_live': True})  # pushed while reading
        self.app._handle_kick_catch_up([{'slug': 'b', 'author': 'B', 'title': 'b', 'is_live': False, 'viewers': 0}], '')
        self.assertTrue(self.app.kick_followed[0]['is_live'])
        self.assertEqual(started, [])  # the push already handled it

    def test_a_reconnect_during_a_running_catch_up_schedules_another(self):
        self.app.kick_session_store.load = lambda: [{'name': 'session_token', 'value': 'x'}]
        self.app._kick_catchup_busy = True
        self.app._kick_last_catchup_at = 1000.0
        self.app.kick_catch_up()
        self.assertEqual(self.app._kick_catchup_due, 1000.0 + self.app.KICK_CATCHUP_SECONDS)


class TwitCastingCatchUpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = StudioApp(self.root, PreferenceStore(self.temp.name), FakeController, background=False)

    def tearDown(self):
        self.app.shutdown()
        self.temp.cleanup()

    def test_a_reconnect_inside_the_spacing_is_read_later_not_dropped(self):
        scheduled = []
        self.app.root.after = lambda ms, fn: scheduled.append((ms, fn)) or 'job'
        self.app._twitcasting_last_catchup_at = 1000.0
        reads = []
        import nicoview.studio_ui as studio
        original = studio.time.time
        studio.time.time = lambda: 1100.0
        try:
            self.app.twitcasting_catch_up(1090.0)
            self.app.twitcasting_catch_up(1095.0)  # a second one only widens nothing
        finally:
            studio.time.time = original
        self.assertEqual(len(scheduled), 1)
        self.assertEqual(scheduled[0][0], 200000)
        self.app.twitcasting_catch_up = lambda since: reads.append(since)
        scheduled[0][1]()
        self.assertEqual(reads, [1090.0])
