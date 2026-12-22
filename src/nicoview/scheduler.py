"""Persistent reservation state machine. Network calls run off the Tk thread."""
import copy
import math
import re
import threading
import time
import uuid
import unicodedata
from datetime import datetime, timedelta, timezone
from .url import normalize_url

def keyword_text(value):
    return unicodedata.normalize('NFKC',str(value)).casefold().strip()

def _comments_only(record):
    return record.get('mode')=='record' and record.get('record_scope','full')=='comments'

def reservation_key(item):
    """Key shared by picker rows and saved reservations: 'lv123', 'channel:ch456', or 'user:456'."""
    if not isinstance(item,dict) or item.get('keyword') or item.get('official_tag'):return ''
    ident=str(item.get('id') or '')
    if re.fullmatch(r'lv\d+',ident):return ident
    m=re.search(r'/watch/(lv\d+)',str(item.get('url') or ''))
    if m:return m.group(1)
    if item.get('channel_id'):
        ch=str(item['channel_id'])
        return 'channel:'+(ch if ch.startswith('ch') else 'ch'+ch)
    if ident.startswith('ch') and re.fullmatch(r'ch\d+',ident):
        return 'channel:'+ident
    if item.get('user_id'):return 'user:'+str(item['user_id'])
    m_ch=re.search(r'/(?:channels?/)?(ch\d+)',str(item.get('url') or ''))
    if m_ch:return 'channel:'+m_ch.group(1)
    return ''

JST=timezone(timedelta(hours=9))
SEARCH_CALENDAR='daily-03-jst'

ANIME_TAG='アニメ'
ANIME_RULE_TITLE='アニメ上映会のコメント（毎日自動）'
# Anime episodes air as official programs whose title ends in 上映会
# (「11話上映会」「1～11話振り返り上映会」).  The strict form also needs an
# episode marker; titles are NFKC-normalized first, so ～ becomes ~.
ANIME_SCREENING=re.compile(r'上映会$')
ANIME_EPISODE=re.compile(r'(\d+(?:[~〜-]\d+)?話|[一二三四五六七八九十]+枚目|request\s*\d+\.?)\s*(?:振り返り)?上映会$',re.IGNORECASE)


def _channel(value):
    text=str(value or '').strip()
    if re.fullmatch(r'[0-9]+',text):text='ch'+text
    return text if re.fullmatch(r'ch[0-9]+',text) else ''


def _screening_title(title):
    # NFKC, without bracketed notes such as 【ニコニコプレミアム限定】 that may follow 上映会.
    return re.sub(r'\s+',' ',re.sub(r'【[^】]*】',' ',unicodedata.normalize('NFKC',str(title or '')))).strip()


def anime_episode(title):
    """Episode text of an anime screening title ('11話', '1~11話'), or ''."""
    m=ANIME_EPISODE.search(_screening_title(title))
    return m.group(1) if m else ''


def anime_work_title(title,author=''):
    """Work name of an anime screening: the title before 'N話上映会'.

    The program's author is often the company that runs the channel
    (株式会社ドワンゴ), so it is only the fallback."""
    text=_screening_title(title)
    m=ANIME_EPISODE.search(text)
    work=re.sub(r'\s*第\s*$','',text[:m.start()]).strip(' 　:：') if m else ''
    return (work or str(author or '').strip())[:300]


def is_anime_screening(program,rule):
    """An official anime episode screening on a work channel (design 3.3)."""
    channel=_channel(program.get('channel_id'))
    if not channel:return False
    title=unicodedata.normalize('NFKC',str(program.get('title') or '')).strip()
    if not (ANIME_EPISODE if rule.get('anime_strict') else ANIME_SCREENING).search(title):return False
    folded=keyword_text(title)
    if any(keyword_text(k) and keyword_text(k) in folded for k in rule.get('exclude_keywords') or ()):return False
    channels=rule.get('channel_ids') or []
    return not channels or channel in channels


def _text_list(value,check=None,limit=100):
    if not isinstance(value,(list,tuple)):return []
    result=[]
    for item in value[:limit]:
        text=str(item).strip()[:100] if isinstance(item,(str,int)) and not isinstance(item,bool) else ''
        if check:text=check(text)
        if text and text not in result:result.append(text)
    return result


def next_official_search(now, inclusive=False):
    """Next daily 03:00 in fixed Japan time, independent of host TZ."""
    local=datetime.fromtimestamp(now,JST)
    candidate=local.replace(hour=3,minute=0,second=0,microsecond=0)
    if candidate.timestamp()>now or inclusive and candidate.timestamp()==now:
        return candidate.timestamp()
    return (candidate+timedelta(days=1)).timestamp()


def _thumbnail_url(value):
    """Keep only https thumbnails on NicoNico image hosts (for toasts)."""
    from urllib.parse import urlparse
    text=str(value or '')[:1000]
    try:
        parsed=urlparse(text);host=parsed.hostname or ''
        # .port raises ValueError for a non-numeric / out-of-range port.
        port=parsed.port
    except ValueError:
        return ''
    if parsed.scheme!='https' or parsed.username or parsed.password or port not in (None,443):
        return ''
    return text if any(host==d or host.endswith('.'+d) for d in ('nimg.jp','nicovideo.jp')) else ''

class Scheduler:
    def __init__(self,records=None):
        self.lock=threading.RLock();self.records=[];self.pending_push={}
        # Screenings found by comments-only anime rules: timeshift candidates
        # (design 3.4), drained by the app into its TimeshiftPlan.
        self.timeshift_found=[]
        # False: anime comments rules only record timeshift candidates and
        # add no live comments-only reservations (timeshift-only operation).
        self.anime_live_save=True
        used=set()
        for r in (records if isinstance(records,list) else [])[:500]:
            try:
                state=r.get('state','waiting')
                msg=r.get('message')
                if state=='ended' or (state=='started' and r.get('url') and msg in ('実行中','Running')):
                    continue
                ident=self.add(r,r.get('mode','play'),_restore=True)
                q=self.records[-1]
                saved_id=str(r.get('id',ident))[:100]
                q['id']=saved_id if saved_id and saved_id not in used else ident
                used.add(q['id'])
                q['state']=state if state in ('waiting','started','disabled') else 'waiting'
                seen=r.get('seen',[])
                q['seen']=[str(x)[:100] for x in seen if isinstance(x,str)][-2000:] if isinstance(seen,list) else []
                if msg:
                    if msg in ('実行中','Running') and not q.get('url') and (q.get('user_id') or q.get('channel_id')):
                        q['state']='waiting'
                    else:q['message']=str(msg)[:300]
            except (ValueError,TypeError,AttributeError):pass
        rules=[r for r in self.records if r.get('keyword') or r.get('official_tag')]
        if rules:
            for r in self.records:
                if r.get('url') and not r.get('source'):
                    matched=next((rule for rule in rules if r['url'] in rule.get('seen',[]) and rule['mode'] in (r['mode'],'both')),None)
                    if not matched:matched=next((rule for rule in rules if r['url'] in rule.get('seen',[])),None)
                    if matched:r['source']=matched['title']
    def add(self,program,mode,_restore=False):
        if mode not in ('play','record','both'):raise ValueError('実行方法を選択してください。')
        record_scope=program.get('record_scope') or 'full'
        if record_scope not in ('full','comments'):raise ValueError('実行方法を選択してください。')
        if record_scope=='comments' and mode!='record':raise ValueError('コメントだけの保存は録画として予約してください。')
        url=program.get('url','');user=str(program.get('user_id',''))[:100]
        keyword=str(program.get('keyword','')).strip()
        official_tag=str(program.get('official_tag','')).strip()
        channel=str(program.get('channel_id') or '').strip()
        if not channel and user.startswith('ch') and re.fullmatch(r'ch[0-9]+', user):
            channel = user
            user = ''
        if url:
            m_ch = re.search(r'/(?:channels?/)?(ch[0-9]+)', url)
            if m_ch:
                if not channel:
                    channel = m_ch.group(1)
                url = ''
        if 'keyword' in program and (not keyword or len(keyword)>100 or url or user or official_tag or channel):
            raise ValueError('キーワードは1～100文字で入力してください。')
        if 'official_tag' in program and (not official_tag or len(official_tag)>100 or url or user or keyword or channel):
            raise ValueError('タグは1～100文字で入力してください。')
        if url:url=normalize_url(url)
        if not url and not user and not keyword and not official_tag and not channel:
            raise ValueError('番組またはユーザー、チャンネルを選択してください。')
        if not url and not keyword and not official_tag and not channel and not user.isdecimal():
            # tests and alternate provider IDs may use alphanumerics; never form URLs from it.
            if not user.isalnum():raise ValueError('ユーザーIDを確認してください。')
        start=program.get('start',0)
        try:start=max(0,float(start or 0))
        except (ValueError,TypeError):start=0
        if not math.isfinite(start) or start>4102444800:start=0
        channel_id=channel if re.fullmatch(r'ch[0-9]+',channel) else (f'ch{channel}' if re.fullmatch(r'[0-9]+',channel) and program.get('provider')=='channel' else '')
        item={'id':uuid.uuid4().hex,'url':url,'user_id':user if not url and not channel_id else '',
              'channel_id':channel_id,
              'title':str(program.get('title') or program.get('author') or channel_id or url or user)[:300],
              'start':start,'mode':mode,'state':'waiting','seen':[],'message':'待機中','retry_at':0,
              'source':str(program.get('source') or '')[:300] if url else '',
              'thumbnail':_thumbnail_url(program.get('thumbnail'))}
        notify_user=str(program.get('notify_user_id') or user)
        item['notify_user_id']=notify_user if re.fullmatch(r'[0-9]{1,20}',notify_user) else ''
        notify_channel=str(program.get('notify_channel_id') or channel_id)
        item['notify_channel_id']=notify_channel if re.fullmatch(r'ch[0-9]+',notify_channel) else ''
        item['record_scope']=record_scope
        for key in ('episode','work_title'):
            if url and program.get(key):item[key]=str(program[key])[:300]
        stamp=program.get('last_push_at',0)
        item['last_push_at']=stamp if isinstance(stamp,(int,float)) and math.isfinite(stamp) and stamp>=0 else 0
        if keyword or official_tag:
            now=time.time()
            deadline=program.get('search_next_at')
            if not isinstance(deadline,(int,float)) or isinstance(deadline,bool) or not math.isfinite(deadline) or not 0<deadline<=4102444800:
                deadline=next_official_search(now,inclusive=True)
            elif program.get('search_schedule')!=SEARCH_CALENDAR:
                previous=datetime.fromtimestamp(deadline,JST)
                retrying=str(program.get('message','')).endswith('1時間後に再試行します。')
                if (previous.weekday() in (0,4) and previous.hour==2
                        and previous.minute==previous.second==previous.microsecond==0 and not retrying):
                    # Pull future weekly dates forward; preserve one missed run,
                    # but never execute its old 02:00 slot before the new 03:00.
                    deadline=min(deadline+3600,next_official_search(now,inclusive=True))
            item['search_next_at']=deadline
            item['search_schedule']=SEARCH_CALENDAR
        if keyword:item.update(keyword=keyword,title='公式キーワード：'+keyword)
        if official_tag:item.update(official_tag=official_tag,title='公式タグ：'+official_tag)
        via_timeshift=bool(program.get('via_timeshift')) and bool(keyword or official_tag)
        if via_timeshift:
            # Found programs go to the timeshift plan: reserved before the
            # broadcast, fetched after it (design 3.4), never recorded live.
            if mode!='record':raise ValueError('タイムシフトでの保存は録画として予約してください。')
            item.update(via_timeshift=True,title=item['title']+'（タイムシフト）')
        if official_tag and program.get('anime_filter'):
            # Rule extension: official tag search narrowed to anime screenings.
            item.update(anime_filter=True,anime_strict=bool(program.get('anime_strict')),
                        channel_ids=_text_list(program.get('channel_ids'),_channel),
                        exclude_keywords=_text_list(program.get('exclude_keywords')),
                        title=ANIME_RULE_TITLE if record_scope=='comments' else 'アニメ上映会（毎日自動）')
        with self.lock:
            if keyword:
                if any(keyword_text(r.get('keyword',''))==keyword_text(keyword) and bool(r.get('via_timeshift'))==via_timeshift
                       and r.get('record_scope','full')==record_scope and (r['mode']==mode or r['mode']=='both' or mode=='both') for r in self.records):
                    raise ValueError('このキーワードは同じ動作で登録済みです。')
            if official_tag:
                # Rules with another record scope (comments only vs. full) coexist.
                if any(keyword_text(r.get('official_tag',''))==keyword_text(official_tag) and r.get('record_scope','full')==record_scope
                       and bool(r.get('via_timeshift'))==via_timeshift and (r['mode']==mode or r['mode']=='both' or mode=='both') for r in self.records):
                    raise ValueError('このタグは同じ動作で登録済みです。')
            key=reservation_key(item)
            replaced=[]
            if not _restore and key:
                records_here=mode in ('record','both')
                for r in self.records:
                    if reservation_key(r)!=key or not (r['mode']==mode or r['mode']=='both' or mode=='both'):continue
                    if record_scope=='full' and records_here and _comments_only(r) and r['state']=='waiting':
                        # A recording saves the comments too: it replaces a
                        # pending comments-only save of the same program.
                        replaced.append(r['id']);continue
                    if record_scope=='comments' and r['mode'] in ('record','both') and r.get('record_scope','full')=='full':
                        raise ValueError('この番組は録画予約済みです（録画でコメントも保存されます）。')
                    raise ValueError('この番組・ユーザーは予約済みです。')
            if len(self.records)-len(replaced)>=500:raise ValueError('予約は500件までです。')
            if replaced:self.records=[r for r in self.records if r['id'] not in replaced]
            self.records.append(item)
        return item['id']
    def snapshot(self):
        with self.lock:return copy.deepcopy(self.records)
    def records_program(self,url):
        """True if a pending or running live recording (with comments) has this program."""
        with self.lock:
            return any(r.get('url')==url and r['mode'] in ('record','both') and r.get('record_scope','full')=='full'
                       and r['state'] in ('waiting','queued','started') for r in self.records)
    def drop_comments_only(self,url):
        """Remove pending comments-only saves of this program; returns how many."""
        with self.lock:
            before=len(self.records)
            self.records=[r for r in self.records if not (r.get('url')==url and _comments_only(r) and r['state']=='waiting')]
            return before-len(self.records)
    def drop_live_recording(self,url):
        """Remove a rule's pending live recording of this program (its playback
        stays); returns how many. One the user reserved by hand is kept."""
        with self.lock:
            kept=[];dropped=0
            for r in self.records:
                if (r.get('url')==url and r.get('source') and r['mode'] in ('record','both')
                        and r.get('record_scope','full')=='full' and r['state']=='waiting'):
                    dropped+=1
                    if r['mode']=='record':continue
                    r['mode']='play'
                kept.append(r)
            self.records=kept
            return dropped
    def remove(self,ident):
        with self.lock:self.records=[r for r in self.records if r['id']!=ident]
    def expire_recordings(self,now=None,protected_ids=()):
        """Drop unexecuted single-program reservations one hour after their start."""
        now=time.time() if now is None else now
        protected=set(protected_ids)
        with self.lock:
            expired=[];kept=[]
            for r in self.records:
                url=r.get('url','')
                if (url and not r.get('keyword') and not r.get('official_tag')
                        and r['mode'] in ('play','record','both') and r['state'] in ('waiting','queued')
                        and r['start']>0 and r['start']+3600<=now
                        and r['id'] not in protected):
                    expired.append(r);self.pending_push.pop(r['id'],None)
                else:kept.append(r)
            self.records=kept
            return copy.deepcopy(expired)
    def keys(self,mode):
        """Program/user keys that already have a reservation covering mode."""
        with self.lock:
            return {k for k in (reservation_key(r) for r in self.records if r.get('state')!='ended' and r['mode'] in (mode,'both')) if k}
    def remove_key(self,key,mode):
        """Drop mode from reservations matching key; a 'both' keeps the other mode."""
        if not key:return
        with self.lock:
            kept=[]
            for r in self.records:
                if reservation_key(r)==key and r['mode'] in (mode,'both'):
                    if r['mode']=='both':
                        r['mode']='record' if mode=='play' else 'play';kept.append(r)
                    continue
                kept.append(r)
            self.records=kept
    def ack(self,ident,ok,message,program=None,now=None):
        now=time.time() if now is None else now
        with self.lock:
            r=next((r for r in self.records if r['id']==ident),None)
            if not r:return
            r['message']=str(message)[:300]
            is_rule=bool((r.get('user_id') or r.get('channel_id')) and not r.get('url'))
            if ok:
                pending=self.pending_push.get(ident)
                completed=str((program or {}).get('id') or (program or {}).get('url','').rsplit('/',1)[-1])
                if not is_rule or not pending or not program or pending['program']['id']==completed:
                    self.pending_push.pop(ident,None)
                r['retry_at']=0
                if is_rule:
                    if program:r['seen']=(r['seen']+[str(program.get('id') or program.get('url'))])[-200:]
                    r['state']='waiting'
                else:r['state']='started'
            else:
                r['state']='waiting';r['retry_at']=now+60
                if not is_rule:r['seen']=[]
    def finish(self,ident,message=None):
        with self.lock:
            r=next((r for r in self.records if r['id']==ident),None)
            if not r:return
            if r.get('url'):
                self.records=[x for x in self.records if x['id']!=ident]
                self.pending_push.pop(ident,None)
            elif (r.get('user_id') or r.get('channel_id')) and r['state']=='waiting' and ident not in self.pending_push:
                r['message']='待機中' if message is None else str(message)[:300]
    def search_due(self,now=None):
        now=time.time() if now is None else now
        return any((r.get('keyword') or r.get('official_tag')) and r['state']=='waiting'
                   and r['search_next_at']<=now for r in self.snapshot())

    def search_now(self,ids,now=None):
        """Make these rules' official search due now; returns how many."""
        now=time.time() if now is None else now
        count=0
        with self.lock:
            for rule in self.records:
                if rule['id'] in ids and (rule.get('keyword') or rule.get('official_tag')) and rule['state']=='waiting':
                    rule['search_next_at']=now;rule['message']='今すぐ検索します';count+=1
        return count

    def defer_searches(self,now):
        """Back off remaining due searches if setup/processing itself failed."""
        with self.lock:
            for rule in self.records:
                if (rule.get('keyword') or rule.get('official_tag')) and rule['state']=='waiting' and rule['search_next_at']<=now:
                    rule['search_next_at']=now+3600
                    rule['message']='公式検索に失敗しました。1時間後に再試行します。'

    def expand_rules(self,catalog,now):
        """Auto-register matching programs; returns the added reservations."""
        rules=[r for r in self.snapshot() if (r.get('keyword') or r.get('official_tag'))
               and r['state']=='waiting' and r['search_next_at']<=now]
        fetched={};added_programs=[]
        for saved in rules:
            # Share a single timetable/tag request between rules due in this run.
            # A failed search is cached too; successful searches are not retried.
            key=('tag',saved['official_tag']) if saved.get('official_tag') else ('week','')
            if key not in fetched:
                try:
                    result=(catalog.search(key[1],is_tag=True,provider='official',statuses=('onair','reserved'))
                            if key[0]=='tag' else catalog.official_week())
                    if not isinstance(result,list):raise ValueError('Invalid catalog response')
                    fetched[key]=result
                except Exception:
                    fetched[key]=None
            programs=fetched[key]
            with self.lock:
                rule=next((r for r in self.records if r['id']==saved['id']),None)
                if not rule or rule['state']!='waiting' or rule['search_next_at']>now:continue
                if programs is None:
                    rule['search_next_at']=now+3600
                    rule['message']=('公式タグ検索に失敗しました。1時間後に再試行します。' if key[0]=='tag' else
                                     '公式番組表を取得できません。1時間後に再試行します。')
                    continue
                added=0;full=False
                for program in programs:
                    if not isinstance(program,dict) or program.get('provider')!='official' or program.get('status')=='ENDED':continue
                    if rule.get('keyword') and keyword_text(rule['keyword']) not in keyword_text(program.get('title','')):continue
                    if rule.get('anime_filter') and not is_anime_screening(program,rule):continue
                    try:url=normalize_url(program.get('url',''))
                    except ValueError:continue
                    anime_comments=bool(rule.get('anime_filter') and rule.get('record_scope','full')=='comments')
                    if (anime_comments or rule.get('via_timeshift')) and program.get('status')!='ON_AIR':
                        # On air: too late to reserve a timeshift (general
                        # members reserve until 30 minutes before opening).
                        found={'url':url,'title':str(program.get('title') or url)[:300],
                            'start':program.get('start',0),'channel_id':program.get('channel_id') or '',
                            'thumbnail':_thumbnail_url(program.get('thumbnail')),
                            'record_scope':rule.get('record_scope','full'),'source':rule['title'],
                            'explicit':bool(rule.get('via_timeshift'))}
                        if anime_comments:
                            found.update(work_title=anime_work_title(program.get('title'),program.get('author')),
                                         episode=anime_episode(program.get('title')))
                        self.timeshift_found.append(found)
                        del self.timeshift_found[:-500]
                    # Not marked seen: turning the live save back on still
                    # reserves the programs still to come.
                    if rule.get('via_timeshift') or (anime_comments and not self.anime_live_save):continue
                    if url in rule['seen']:continue
                    wanted={'play','record'} if rule['mode']=='both' else {rule['mode']}
                    occupied=set()
                    for existing in self.records:
                        if existing['url']!=url:continue
                        if rule.get('record_scope','full')=='full' and _comments_only(existing) and existing['state']=='waiting':
                            continue  # the recording replaces it (see add)
                        occupied.update({'play','record'} if existing['mode']=='both' else {existing['mode']})
                    missing=wanted-occupied
                    if missing:
                        mode='both' if len(missing)==2 else next(iter(missing))
                        extra={}
                        if rule.get('record_scope','full')=='comments':
                            extra=dict(record_scope='comments',work_title=anime_work_title(program.get('title'),program.get('author')),
                                       episode=anime_episode(program.get('title')))
                        try:self.add(dict(program,source=rule['title'],**extra),mode)
                        except ValueError:
                            if len(self.records)>=500:
                                full=True;break
                            # Already reserved under another key: not a cap
                            # problem. The seen-mark below stops the rule
                            # from retrying (and misreporting) it daily.
                        else:
                            added+=1
                            added_programs.append({'title':str(program.get('title') or url)[:300],
                                                   'mode':mode,'record_scope':extra.get('record_scope','full'),'thumbnail':_thumbnail_url(program.get('thumbnail')),
                                                   'icon':_thumbnail_url(program.get('icon'))})
                    rule['seen']=(rule['seen']+[url])[-2000:]
                rule['search_next_at']=next_official_search(now)
                rule['message']='予約が上限です。不要な予約を削除してください。' if full else f'定期検索完了・今回{added}件を追加'
        return added_programs

    def take_timeshift_found(self):
        with self.lock:
            found,self.timeshift_found=self.timeshift_found,[]
        return found

    def expand_keywords(self,catalog,now):
        self.expand_rules(catalog,now)

    def tick(self,catalog,launch=None,now=None,preflight=None):
        """Scheduled discovery only. A catalog response never starts playback."""
        self.expand_rules(catalog,time.time() if now is None else now)

    def notify_live(self, program_data, launch, preflight=None, now=None):
        """Called when a live broadcast starts via WebPush notification."""
        now=time.time() if now is None else now
        url=str(program_data.get('url') or '')
        try:
            clean=normalize_url(url or str(program_data.get('id') or ''))
        except ValueError:return
        lv_id=clean.rsplit('/',1)[-1]
        if program_data.get('id') and program_data['id']!=lv_id:return
        clean_url=f"https://live.nicovideo.jp/watch/{lv_id}"
        user_id=str(program_data.get('user_id') or '')
        channel_id=str(program_data.get('channel_id') or '')
        matched=[]
        with self.lock:
            for r in self.records:
                if r['state'] not in ('waiting','queued'):continue
                if r.get('url'):
                    if reservation_key(r)==lv_id and r['state']=='waiting':matched.append(r)
                elif user_id and r.get('user_id')==user_id:
                    if clean_url not in r['seen'] and lv_id not in r['seen']:
                        matched.append(r)
                elif channel_id and (r.get('channel_id')==channel_id or r.get('channel_id')==channel_id.lstrip('ch') or r.get('user_id')==channel_id):
                    if clean_url not in r['seen'] and lv_id not in r['seen']:
                        matched.append(r)
        for r in matched:
            p={
                'id': lv_id,
                'url': clean_url,
                'title': program_data.get('title') or r.get('title') or clean_url,
                'status': 'ON_AIR',
                'start': program_data.get('start',now),
                'user_id': user_id,
                'channel_id': channel_id,
                'author': program_data.get('author') or program_data.get('user_name') or '',
                'thumbnail': _thumbnail_url(program_data.get('thumbnail')) or r.get('thumbnail') or '',
                'record_scope': r.get('record_scope','full'),
            }
            for key in ('episode','work_title'):
                if r.get(key):p[key]=r[key]
            with self.lock:
                if p['start']<r.get('last_push_at',0):continue
                r['last_push_at']=p['start']
                previous=self.pending_push.get(r['id'])
                if previous and previous['program']['id']!=lv_id:self.pending_push.pop(r['id'],None)
                pending=self.pending_push.setdefault(r['id'],{'program':p,'expires':min(now+600,program_data.get('expires_at',now+600))})
                if pending['expires']<=now:
                    self.pending_push.pop(r['id'],None);continue
                if r['state']!='waiting':continue
                if r.get('retry_at',0)>now:continue
            if preflight:
                ok,reason=preflight(p,r['mode'])
                if not ok:self.ack(r['id'],False,reason,now=now);continue
            with self.lock:
                rec=next((x for x in self.records if x['id']==r['id']),None)
                if not rec or rec['state']!='waiting':continue
                rec['state']='queued';rec['message']='起動待ち（プッシュ通知）'
            launch(r['id'],p,r['mode'])

    def retry_push(self,launch,preflight=None,now=None):
        """Retry resource-blocked pushes locally; never query a catalog."""
        now=time.time() if now is None else now
        with self.lock:
            live={r['id'] for r in self.records}
            self.pending_push={k:v for k,v in self.pending_push.items() if k in live and v['expires']>now}
            pending=list(self.pending_push.values())
        for item in pending:
            self.notify_live(dict(item['program'],expires_at=item['expires']),launch,preflight,now)
