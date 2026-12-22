import tempfile
import tkinter as tk
import types
import unittest
from unittest import mock
from nicoview import discovery_ui
from nicoview.preferences import PreferenceStore
from nicoview.scheduler import Scheduler, reservation_key
from nicoview.studio_ui import StudioApp

USER=dict(id='',url='',title='配信者A',author='配信者A',thumbnail='',start=0,status='USER_RULE',provider='user',user_id='12345')
CHANNEL=dict(id='ch67',url='https://ch.nicovideo.jp/ch67',title='チャンネルA',author='チャンネルA',thumbnail='',start=0,status='channel',provider='channel',channel_id='ch67')
PROGRAM=dict(id='lv9',url='https://live.nicovideo.jp/watch/lv9',title='番組',author='',thumbnail='',start=0,status='RESERVED',provider='official',user_id='')

class FakeCatalog:
    def __init__(self,cookies):pass
    def followed_users(self):return [dict(USER)]
    def followed_channels(self):return [dict(CHANNEL)]
    def official_week(self):return [dict(PROGRAM)]
    def close(self):pass

class ReservationKeyTests(unittest.TestCase):
    def test_keys_match_picker_rows_and_saved_records(self):
        self.assertEqual(reservation_key(USER),'user:12345')
        self.assertEqual(reservation_key(PROGRAM),'lv9')
        self.assertEqual(reservation_key({'url':'https://live.nicovideo.jp/watch/lv9'}),'lv9')
        self.assertEqual(reservation_key({'url':'https://live.nicovideo.jp/watch/lv9','channel_id':'ch67'}),'lv9')
        self.assertEqual(reservation_key({'keyword':'abc'}),'')
        self.assertEqual(reservation_key({'official_tag':'tag'}),'')
        s=Scheduler();s.add(USER,'play');s.add(PROGRAM,'both');s.add({'keyword':'abc'},'play');s.add({'official_tag':'tag'},'play')
        self.assertEqual(s.keys('play'),{'user:12345','lv9'})
        self.assertEqual(s.keys('record'),{'lv9'})
        with self.assertRaises(ValueError):
            s.add({'url':'https://live.nicovideo.jp/watch/lv9','channel_id':'ch67'},'record')

    def test_remove_key_only_drops_requested_mode(self):
        s=Scheduler();s.add(USER,'play');s.add(USER,'record');s.add(PROGRAM,'both')
        s.remove_key('user:12345','play');s.remove_key('lv9','play')
        rows=s.snapshot()
        self.assertEqual([(reservation_key(r),r['mode']) for r in rows],[('user:12345','record'),('lv9','record')])

class PickerPersistenceTests(unittest.TestCase):
    def pump(self,root,picker):
        for _ in range(100):
            root.update()
            if picker.rows:return
            root.after(10)

    def open_picker(self,root,app):
        picker=discovery_ui.SchedulePicker(root,[],app.add_reservation,mode='play',reserved_keys=app.scheduler.keys,on_uncheck=app.remove_reservation)
        self.pump(root,picker);return picker

    def click_column(self,picker,key,column_id):
        with mock.patch.object(picker.tree,'identify_row',return_value=key), \
             mock.patch.object(picker.tree,'identify_column',return_value=column_id):
            picker._toggle(types.SimpleNamespace(keysym='',x=10,y=10))

    def select_tab(self,root,picker,kind):
        index=next(i for i,(_,k) in enumerate(picker.tabs) if k==kind)
        picker.book.select(index)
        picker.rows.clear()
        picker.request_load(force=True)
        self.pump(root,picker)

    def test_check_reserves_immediately_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(discovery_ui,'Catalog',FakeCatalog):
            root=tk.Tk();root.withdraw()
            try:
                app=StudioApp(root,PreferenceStore(d),background=False)
                picker=self.open_picker(root,app)
                self.assertEqual(picker.tree.cget('displaycolumns'),('play','record','author','start','status'))
                self.assertEqual(picker.tree.item('user:12345','text'),'配信者A')
                self.assertEqual(picker.tree.set('user:12345','play'),'☐')
                self.assertEqual(picker.tree.set('user:12345','record'),'☐')
                # Clicking the name column does not toggle either checkbox.
                self.click_column(picker,'user:12345','#0')
                self.assertEqual(app.scheduler.snapshot(),[])
                # Click play column (#1).
                self.click_column(picker,'user:12345','#1')
                self.assertEqual([r['mode'] for r in app.scheduler.snapshot()],['play'])
                self.assertEqual(picker.tree.set('user:12345','play'),'☑')
                self.assertEqual(picker.tree.set('user:12345','record'),'☐')
                app.shutdown()
            except Exception:
                root.destroy();raise
            self.assertEqual(len(PreferenceStore(d).load_state()['reservations']),1)

            root=tk.Tk();root.withdraw()
            app=StudioApp(root,PreferenceStore(d),background=False)
            try:
                picker=self.open_picker(root,app)
                self.assertIn('user:12345',picker.checked)
                self.assertIn('user:12345',picker.checked_play)
                self.assertNotIn('user:12345',picker.checked_record)
                self.assertEqual(picker.tree.item('user:12345','text'),'配信者A')
                self.assertEqual(picker.tree.set('user:12345','play'),'☑')
                self.assertEqual(picker.tree.set('user:12345','record'),'☐')
                picker.choose('play') # Button on an already checked row must not duplicate.
                self.assertEqual(len(app.scheduler.snapshot()),1)
                picker.choose('record') # Up to 1 play and 1 record is allowed for the same target.
                self.assertEqual([r['mode'] for r in app.scheduler.snapshot()],['play','record'])
                self.assertEqual(picker.tree.set('user:12345','record'),'☑')
                picker.choose('record') # A second record reservation is blocked.
                self.assertEqual([r['mode'] for r in app.scheduler.snapshot()],['play','record'])
                # Uncheck play only -> record stays.
                self.click_column(picker,'user:12345','#1')
                self.assertEqual([r['mode'] for r in app.scheduler.snapshot()],['record'])
                self.assertEqual(picker.tree.set('user:12345','play'),'☐')
                self.assertEqual(picker.tree.set('user:12345','record'),'☑')
                # Uncheck record -> none left.
                self.click_column(picker,'user:12345','#2')
                self.assertEqual(app.scheduler.snapshot(),[])
                self.assertNotIn('user:12345',picker.checked)
                # Button 'both' checks both columns.
                picker.tree.selection_set('user:12345')
                picker.choose('both')
                self.assertEqual([r['mode'] for r in app.scheduler.snapshot()],['both'])
                self.assertEqual(picker.tree.set('user:12345','play'),'☑')
                self.assertEqual(picker.tree.set('user:12345','record'),'☑')
                # Unchecking play splits 'both' into 'record'.
                self.click_column(picker,'user:12345','#1')
                self.assertEqual([r['mode'] for r in app.scheduler.snapshot()],['record'])
                self.click_column(picker,'user:12345','#2')
                self.assertEqual(app.scheduler.snapshot(),[])
                # Followed channels tab also has play/record columns and no prefix checkbox.
                self.select_tab(root,picker,'followed_channels')
                self.assertEqual(picker.tree.cget('displaycolumns'),('play','record','author','start','status'))
                self.assertEqual(picker.tree.item('channel:ch67','text'),'チャンネルA')
                self.assertEqual(picker.tree.set('channel:ch67','play'),'☐')
                self.assertEqual(picker.tree.set('channel:ch67','record'),'☐')
                self.click_column(picker,'channel:ch67','#2')
                self.assertEqual([r['mode'] for r in app.scheduler.snapshot()],['record'])
                self.assertEqual(picker.tree.set('channel:ch67','play'),'☐')
                self.assertEqual(picker.tree.set('channel:ch67','record'),'☑')
                self.click_column(picker,'channel:ch67','#2')
                self.assertEqual(app.scheduler.snapshot(),[])
                # Timeshift button rejects channel rows even when they carry a channel URL.
                picker.tree.selection_set('channel:ch67')
                picker.choose('timeshift')
                self.assertIn('番組だけ',picker.status.get())
                self.assertEqual(app.scheduler.snapshot(),[])
                # Other tabs (official_week) keep prefix checkbox and hide play/record columns.
                self.select_tab(root,picker,'official_week')
                self.assertEqual(picker.tree.cget('displaycolumns'),('author','start','status'))
                self.assertTrue(picker.tree.item('lv9','text').startswith('☐ '))
                picker.tree.focus('lv9')
                picker._toggle(types.SimpleNamespace(keysym='space',y=0))
                self.assertTrue(picker.tree.item('lv9','text').startswith('☑ '))
                picker._toggle(types.SimpleNamespace(keysym='space',y=0))
                self.assertEqual(app.scheduler.snapshot(),[])
            finally:app.shutdown()
            self.assertEqual(PreferenceStore(d).load_state()['reservations'],[])

if __name__=='__main__':unittest.main()
