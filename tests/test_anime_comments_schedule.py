import gc
import json
import tempfile
import tkinter as tk
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch
from nicoview.controller import Controller
from nicoview.preferences import PreferenceStore
from nicoview.recording import Recording
from nicoview.scheduler import ANIME_RULE_TITLE, Scheduler, anime_episode, is_anime_screening
from nicoview.studio_ui import StudioApp
from test_studio_shell import FakeController

JST=timezone(timedelta(hours=9))
NOW=datetime(2026,12,19,2,0,tzinfo=JST).timestamp()
SEARCH=datetime(2026,12,19,3,0,tzinfo=JST).timestamp()
RULE={'official_tag':'アニメ','record_scope':'comments','anime_filter':True}


def program(lv,title,channel='ch2650001',author='彼方から',provider='official',status='RESERVED'):
    return {'id':f'lv{lv}','url':f'https://live.nicovideo.jp/watch/lv{lv}','title':title,'author':author,
            'provider':provider,'channel_id':channel,'status':status,'start':SEARCH+3600}


LISTING=[
    program(1,'彼方から 11話上映会'),
    program(2,'葬送のフリーレン 1～11話振り返り上映会',channel='ch2650002',author='葬送のフリーレン'),
    program(3,'ハライチ岩井勇気のアニ番',channel='ch2600000'),
    program(4,'朗読劇 上映会',channel=''),
    program(5,'animelo+ 特番 上映会',channel='ch312',author='animelo+'),
    program(6,'薬屋のひとりごと 60話上映会',channel='ch2650003',status='ENDED'),
    program(7,'ユーザーの 3話上映会',provider='user'),
]


def scheduler_with(*rules):
    with patch('nicoview.scheduler.time.time',return_value=NOW):
        s=Scheduler()
        for rule,mode in rules:s.add(dict(rule),mode)
    return s


def catalog(rows=LISTING):
    c=Mock();c.search.return_value=[dict(r) for r in rows];c.official_week.return_value=[]
    return c


class AnimeRule(unittest.TestCase):
    def test_rule_fields_title_and_restore(self):
        s=scheduler_with(({**RULE,'channel_ids':['2650001','ch2650002','bad'],'exclude_keywords':['特番']},'record'))
        rule=s.snapshot()[0]
        self.assertEqual((rule['official_tag'],rule['record_scope'],rule['anime_filter'],rule['mode']),('アニメ','comments',True,'record'))
        self.assertEqual(rule['title'],ANIME_RULE_TITLE)
        self.assertEqual(rule['channel_ids'],['ch2650001','ch2650002'])
        self.assertEqual(rule['exclude_keywords'],['特番'])
        restored=Scheduler(s.snapshot()).snapshot()[0]
        for key in ('record_scope','anime_filter','channel_ids','exclude_keywords','title','official_tag'):
            self.assertEqual(restored[key],rule[key],key)

    def test_rules_with_another_scope_coexist_but_not_twice(self):
        s=scheduler_with((RULE,'record'),({'official_tag':'アニメ'},'record'),({'official_tag':'アニメ'},'play'))
        self.assertEqual(len(s.snapshot()),3)
        with self.assertRaises(ValueError):s.add(dict(RULE),'record')
        with self.assertRaises(ValueError):s.add({'official_tag':'アニメ'},'both')
        with self.assertRaises(ValueError):s.add({**RULE,'official_tag':'映画'},'play')
        self.assertEqual(Scheduler(s.snapshot()).snapshot().__len__(),3)

    def test_plain_reservations_default_to_full_scope(self):
        s=scheduler_with(({'url':'https://live.nicovideo.jp/watch/lv9'},'record'))
        self.assertEqual(s.snapshot()[0]['record_scope'],'full')


class AnimeFilter(unittest.TestCase):
    def test_screening_detection(self):
        rule={'anime_filter':True}
        chosen=[p['id'] for p in LISTING if is_anime_screening(p,rule)]
        self.assertEqual(chosen,['lv1','lv2','lv5','lv6','lv7'])
        self.assertFalse(is_anime_screening(LISTING[4],{'exclude_keywords':['ANIMELO']}))
        self.assertEqual([p['id'] for p in LISTING if is_anime_screening(p,{'channel_ids':['ch2650002']})],['lv2'])
        strict={'anime_strict':True}
        self.assertTrue(is_anime_screening(LISTING[0],strict))
        self.assertTrue(is_anime_screening(LISTING[1],strict))
        self.assertFalse(is_anime_screening(LISTING[4],strict))

    def test_episode_text(self):
        self.assertEqual(anime_episode('彼方から 11話上映会'),'11話')
        self.assertEqual(anime_episode('1～11話振り返り上映会'),'1~11話')
        self.assertEqual(anime_episode('１２話 上映会'),'12話')
        self.assertEqual(anime_episode('特番 上映会'),'')


class AnimeExpansion(unittest.TestCase):
    def test_daily_search_adds_only_screenings_as_comment_reservations(self):
        s=scheduler_with(({**RULE,'exclude_keywords':['animelo']},'record'))
        c=catalog()
        added=s.expand_rules(c,SEARCH)
        c.search.assert_called_once_with('アニメ',is_tag=True,provider='official',statuses=('onair','reserved'))
        singles={r['url'].rsplit('/',1)[-1]:r for r in s.snapshot() if r.get('url')}
        self.assertEqual(set(singles),{'lv1','lv2'})
        self.assertEqual({a['record_scope'] for a in added},{'comments'})
        one=singles['lv1']
        self.assertEqual((one['mode'],one['record_scope'],one['source']),('record','comments',ANIME_RULE_TITLE))
        self.assertEqual((one['episode'],one['work_title']),('11話','彼方から'))
        self.assertEqual(singles['lv2']['episode'],'1~11話')
        rule=next(r for r in s.snapshot() if r.get('official_tag'))
        self.assertEqual(rule['message'],'定期検索完了・今回2件を追加')
        # Restore keeps the scope; the next day's search adds nothing twice.
        s=Scheduler(s.snapshot())
        self.assertEqual({r['record_scope'] for r in s.snapshot() if r.get('url')},{'comments'})
        s.expand_rules(catalog(),SEARCH+86400)
        self.assertEqual(len([r for r in s.snapshot() if r.get('url')]),2)

    def test_channel_ids_limit_the_works(self):
        s=scheduler_with(({**RULE,'channel_ids':['ch2650002']},'record'))
        s.expand_rules(catalog(),SEARCH)
        self.assertEqual([r['url'][-3:] for r in s.snapshot() if r.get('url')],['lv2'])

    def test_full_recording_rule_keeps_the_program_a_recording(self):
        s=scheduler_with(({'official_tag':'アニメ'},'record'),(RULE,'record'))
        s.expand_rules(catalog([LISTING[0]]),SEARCH)
        singles=[r for r in s.snapshot() if r.get('url')]
        # A recording already includes comments: one reservation, scope full.
        self.assertEqual([(r['mode'],r['record_scope']) for r in singles],[('record','full')])

    def test_push_start_launches_with_comments_scope(self):
        s=scheduler_with((RULE,'record'))
        s.expand_rules(catalog([LISTING[0]]),SEARCH)
        launched=[]
        s.notify_live({'id':'lv1','url':'https://live.nicovideo.jp/watch/lv1','channel_id':'ch2650001'},
                      lambda ident,p,mode:launched.append((p,mode)),now=SEARCH+3600)
        (p,mode),=launched
        self.assertEqual((mode,p['record_scope'],p['episode'],p['work_title']),('record','comments','11話','彼方から'))


class AnimeStudio(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=tk.Tk();self.root.withdraw()
        self.app=StudioApp(self.root,PreferenceStore(self.temp.name),FakeController,background=False)
        self.app.settings.update(player_path=__file__,svp_player_path=__file__,recording_dir=self.temp.name,ffmpeg_path=__file__)
        self.app.windows_notification.notify=lambda *args,**kwargs:None
        self.app.sound.notify=lambda *args,**kwargs:None
    def tearDown(self):
        self.app.shutdown();self.temp.cleanup()
        del self.app,self.root;gc.collect()

    def test_button_adds_the_rule_once_and_coexists_with_a_tag_rule(self):
        self.assertEqual(self.app.add_reservation({'official_tag':'アニメ'},'record',show=False),'')
        self.assertEqual(self.app.add_anime_comments_rule(),'')
        rules=[r for r in self.app.scheduler.snapshot() if r.get('official_tag')]
        self.assertEqual(sorted(r['record_scope'] for r in rules),['comments','full'])
        self.assertTrue(self.app.add_anime_comments_rule())  # second press: already registered
        self.assertEqual(len([r for r in self.app.scheduler.snapshot() if r.get('official_tag')]),2)
        self.assertEqual(self.app.store.load_state()['reservations'][-1]['record_scope'],'comments')

    def test_reservation_list_shows_comment_saving(self):
        self.app.add_anime_comments_rule()
        self.app.open_reservations();self.app.refresh_reservations()
        values=[self.app.reservations_tree.item(i,'values') for i in self.app.reservations_tree.get_children()]
        self.assertIn(('コメント保存',ANIME_RULE_TITLE),[(v[1],v[2]) for v in values])

    def test_scheduled_launch_sends_scope_and_program_info(self):
        p={'url':'https://live.nicovideo.jp/watch/lv1','title':'彼方から 11話上映会','record_scope':'comments',
           'episode':'11話','work_title':'彼方から','channel_id':'ch2650001'}
        self.assertTrue(self.app.launch(p,'record'))
        kw=next(iter(self.app.jobs.values()))['controller'].kw
        self.assertEqual(kw['record_scope'],'comments')
        self.assertEqual(kw['program_info'],{'channel_id':'ch2650001','work_title':'彼方から','episode':'11話'})

    def test_startup_dedup_keeps_rules_of_both_scopes(self):
        store=PreferenceStore(self.temp.name+'/startup')
        store.save_settings({'first_run_complete':True})
        s=scheduler_with((RULE,'record'),({'official_tag':'アニメ'},'record'))
        store.save_state({'reservations':s.snapshot()})
        root=tk.Tk();root.withdraw()
        try:
            with patch.object(StudioApp,'ensure_webpush'),patch.object(StudioApp,'kick_register_protocol'):
                app=StudioApp(root,store,FakeController,background=True)
            self.assertEqual(len([r for r in app.scheduler.snapshot() if r.get('official_tag')]),2)
            app.shutdown()
        finally:
            del root;gc.collect()


class DefaultAnimeRule(unittest.TestCase):
    def start(self,store):
        root=tk.Tk();root.withdraw()
        with patch.object(StudioApp,'ensure_webpush'),patch.object(StudioApp,'kick_register_protocol'),patch.object(store,'migrate'):
            app=StudioApp(root,store,FakeController,background=True)
        rules=[r for r in app.scheduler.snapshot() if r.get('official_tag')]
        app.shutdown();del root,app;gc.collect()
        return rules

    def test_first_start_registers_rule_and_deleting_it_sticks(self):
        with tempfile.TemporaryDirectory() as folder:
            store=PreferenceStore(folder);store.save_settings({'first_run_complete':True})
            rules=self.start(store)
            self.assertEqual([(r['official_tag'],r['record_scope'],r['mode'],r['anime_filter']) for r in rules],[('アニメ','comments','record',True)])
            self.assertTrue(store.load_state()['default_anime_comments_rule'])
            self.assertEqual(len(self.start(store)),1)  # not added twice
            state=store.load_state();state['reservations']=[];store.save_state(state)
            self.assertEqual(self.start(store),[])  # a deleted rule stays deleted

    def test_existing_user_with_rule_gets_no_duplicate(self):
        with tempfile.TemporaryDirectory() as folder:
            store=PreferenceStore(folder);store.save_settings({'first_run_complete':True})
            store.save_state({'reservations':scheduler_with((RULE,'record'),({'official_tag':'アニメ'},'play')).snapshot()})
            rules=self.start(store)
            self.assertEqual(sorted((r['record_scope'],r['mode']) for r in rules),[('comments','record'),('full','play')])


class ProgramInfoMetadata(unittest.TestCase):
    def test_controller_sends_only_known_strings(self):
        c=Controller();sent=[]
        with patch.object(c,'_ensure'),patch.object(c,'_send',side_effect=sent.append):
            c.start_job('https://live.nicovideo.jp/watch/lv1','',None,mode='record',record_scope='comments',
                        program_info={'episode':'11話','work_title':'彼方から','channel_id':'ch1','password':'x','bad':3})
        self.assertEqual(sent[0]['program_info'],{'episode':'11話','work_title':'彼方から','channel_id':'ch1'})

    def test_recording_metadata_has_work_and_episode(self):
        with tempfile.TemporaryDirectory() as folder:
            rec=Recording(folder,{'title':'彼方から 11話上映会','author':'彼方から','episode':'11話','channel_id':'ch2650001'},comments_only=True)
            meta=json.loads(rec.metadata_path.read_text(encoding='utf-8'))
            self.assertEqual((meta['channel_id'],meta['work_title'],meta['episode']),('ch2650001','彼方から','11話'))
            rec.finish(False)


if __name__=='__main__':
    unittest.main()
