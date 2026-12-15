"""Small, bounded reader for the published N Air NDGR protobuf wire schema.

Schema reference: n-air-app/nicolive-comment-protobuf @ 2e852e08df016888aefa602ec6c5be6a558eb3d9.
Unknown protobuf fields are skipped; only routing, IDs, chat text and colors are used.
"""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import re
import threading
import time
from urllib.parse import urlsplit

MAX_FRAME = 1024 * 1024


def varint(data, offset=0):
    n = 0
    for i in range(10):
        if offset+i >= len(data): raise EOFError()
        b = data[offset+i]
        n |= (b & 127) << (7*i)
        if b < 128: return n, offset+i+1
    raise ValueError('Invalid varint')


class Frames:
    def __init__(self): self.buffer = bytearray()
    def feed(self, data):
        self.buffer.extend(data); result=[]
        while self.buffer:
            try: length, offset = varint(self.buffer)
            except EOFError: break
            if length > MAX_FRAME: raise ValueError('Oversized protobuf frame')
            if len(self.buffer) < offset+length: break
            result.append(bytes(self.buffer[offset:offset+length]))
            del self.buffer[:offset+length]
        return result


def fields(data):
    result={}; offset=0
    try:
        while offset < len(data):
            tag, offset = varint(data, offset)
            number, kind = tag >> 3, tag & 7
            if not number: raise ValueError('Invalid tag')
            if kind == 0: value, offset = varint(data, offset)
            elif kind in (1,2,5):
                if kind == 2: size, offset = varint(data,offset)
                else: size = 8 if kind==1 else 4
                if offset+size > len(data): raise ValueError('Truncated field')
                value=bytes(data[offset:offset+size]); offset+=size
            else: raise ValueError('Unsupported wire type')
            result[number]=value
    except EOFError as exc: raise ValueError('Truncated protobuf') from exc
    return result


def decode_entry(data):
    f=fields(data)
    def sub(value): return fields(value) if isinstance(value,bytes) else {}
    def text(message,number):
        value=message.get(number,b'')
        return value.decode('utf-8') if isinstance(value,bytes) else ''
    if 1 in f: return 'segment', text(sub(f[1]),3)
    if 2 in f: return 'backward',text(sub(sub(f[2]).get(2,b'')),1)
    if 3 in f: return 'previous',text(sub(f[3]),3)
    if 4 in f: return 'next', str(sub(f[4]).get(1,0))
    return None


@dataclass(frozen=True)
class Comment:
    id: str
    text: str
    received_at: float
    color: str = "FFFFFF"
    user_id: str = ""
    position: float | None = None
    timestamp: float | None = None


# NDGR ColorName order (standard and premium palette), in RGB.
COLORS = ('FFFFFF','FF0000','FF8080','FFC000','FFFF00','00FF00','00FFFF',
          '0000FF','C000FF','000000','CCCC99','CC0033','FF33CC','FF6600',
          '999900','00CC66','00CCCC','3399FF','6633CC','666666')


def decode_color(modifier):
    try:
        f=fields(modifier)
        if 4 in f:
            rgb=fields(f[4]); values=[rgb.get(i,0) for i in (1,2,3)]
            if all(isinstance(v,int) and 0<=v<=255 for v in values):
                return ''.join(f'{v:02X}' for v in values)
            return 'FFFFFF'
        index=f.get(3,0)
        return COLORS[index] if isinstance(index,int) and 0<=index<len(COLORS) else 'FFFFFF'
    except (ValueError,TypeError):
        return 'FFFFFF'


GIFT_COLOR='FFC000'
NICOAD_COLOR='FF9900'


def _string(value):
    if not isinstance(value,bytes):return ''
    try:text=value.decode('utf-8')
    except UnicodeDecodeError:return ''
    return text.strip() if text.isprintable() else ''


def _first_string(message,depth=0):
    """The first readable text in a protobuf message (nested once)."""
    for value in message.values():
        text=_string(value)
        if text:return text
    if depth<1:
        for value in message.values():
            if isinstance(value,bytes):
                try:text=_first_string(fields(value),depth+1)
                except ValueError:continue
                if text:return text
    return ''


def gift_text(gift):
    """NDGR Gift: 3 advertiser_name, 4 point, 5 message, 6 item_name."""
    name=_string(gift.get(3)) or '名無し'
    item=_string(gift.get(6)) or 'ギフト'
    point=gift.get(4)
    text=f'【ギフト】{name}さんが{item}'+(f'（{point}pt）' if isinstance(point,int) and point>0 else '')+'を贈りました'
    extra=_string(gift.get(5))
    return text+(f'「{extra}」' if extra else '')


def nicoad_text(nicoad):
    """NDGR Nicoad carries a ready-made line such as
    【ニコニ広告】〇〇さんが800ptニコニ広告しました."""
    text=_first_string(nicoad)
    if not text:return ''
    return text if text.startswith('【') else '【ニコニ広告】'+text


def decode_comment(data):
    f=fields(data)
    if 2 not in f: return None
    if not isinstance(f[2],bytes): return None
    message=fields(f[2]); chat=message.get(1, message.get(20))
    special=''
    if not isinstance(chat,bytes):
        # Gifts (8) and Nico ads (9) are flowed as one line of text: the
        # official animations cannot be reproduced in the player.
        try:
            if isinstance(message.get(8),bytes):special=gift_text(fields(message[8]));color=GIFT_COLOR
            elif isinstance(message.get(9),bytes):special=nicoad_text(fields(message[9]));color=NICOAD_COLOR
        except ValueError:special=''
        if not special:return None
        chat=b''
    chat_fields=fields(chat)
    content=chat_fields.get(1,b'')
    if not isinstance(content,bytes): return None
    text=(special or content.decode('utf-8',errors='replace'))[:1000]
    if not text: return None
    raw_meta=f.get(1,b'')
    meta=fields(raw_meta) if isinstance(raw_meta,bytes) else {}
    raw_ident=meta.get(1,b'')
    ident=(raw_ident.decode('utf-8',errors='replace') if isinstance(raw_ident,bytes) else '') or hashlib.sha256(data).hexdigest()
    user=chat_fields.get(6,b'')
    user=user.decode('utf-8',errors='replace') if isinstance(user,bytes) else ''
    if not user and isinstance(chat_fields.get(5),int):user=str(chat_fields[5])
    position=chat_fields.get(3)
    if isinstance(position,int):
        if position & (1<<31):position-=1<<32
        position=position/100
    else:position=None
    raw_stamp=meta.get(2,b'')
    stamp=fields(raw_stamp) if isinstance(raw_stamp,bytes) else {}
    sec,nsec=stamp.get(1,0),stamp.get(2,0)
    timestamp=sec+nsec/1e9 if stamp and isinstance(sec,int) and isinstance(nsec,int) else None
    return Comment(ident,text,time.monotonic(),color if special else decode_color(chat_fields.get(7,b'')),user,position,timestamp)


@dataclass(frozen=True)
class GameEvent:
    """A Niconico live game (Akashic) starting or ending."""
    id: str
    state: str          # 'start' or 'end'
    session: str = ''


GAME_STATES = {'child_start': 'start', 'child_end': 'end'}


def _strings(data, depth=0):
    """Readable strings nested in a protobuf message, in field order."""
    if depth > 6:return []
    try:items=fields(data)
    except ValueError:return []
    found=[]
    for value in items.values():
        if not isinstance(value,bytes):continue
        try:
            text=value.decode('utf-8')
            if text.isprintable() and text:found.append(text);continue
        except UnicodeDecodeError:pass
        found+=_strings(value,depth+1)
    return found


def decode_game_event(data):
    """GameEvent from the akashicMessageServer stream, else None.

    A game starting or ending arrives as NicoliveState field 13 holding
    'child_start' / 'child_end' with the program id and a sessionId
    (seen 2026-12-16); other frames there (game_end, aggregating_result)
    are result notices and are ignored."""
    try:
        f=fields(data)
        state=f.get(4)
        akashic=fields(state).get(13) if isinstance(state,bytes) else None
    except ValueError:return None
    if not isinstance(akashic,bytes):return None
    strings=_strings(akashic)
    kind=next((GAME_STATES[s] for s in strings if s in GAME_STATES),None)
    if not kind:return None
    session=next((s for s in strings if re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}',s)),'')
    meta=f.get(1)
    raw_ident=fields(meta).get(1,b'') if isinstance(meta,bytes) else b''
    ident=raw_ident.decode('utf-8','replace') if isinstance(raw_ident,bytes) and raw_ident else hashlib.sha256(data).hexdigest()
    return GameEvent(ident,kind,session)


class RecentIDs:
    def __init__(self, limit=2000): self.values=OrderedDict(); self.limit=limit
    def add(self, value):
        if value in self.values: return False
        self.values[value]=None
        if len(self.values)>self.limit: self.values.popitem(last=False)
        return True


def allowed_uri(uri):
    p=urlsplit(uri)
    return (p.scheme=='https' and p.hostname=='mpn.live.nicovideo.jp'
            and not p.username and not p.password and p.port in (None,443))


class CommentReceiver:
    def __init__(self, report=lambda text:None, decode=None):
        # decode turns one segment frame into an item with an .id (a
        # Comment by default; GameEvent for the game message server).
        self.decode=decode or decode_comment
        self.stop_event=threading.Event(); self.report=report
        self.lock=threading.Lock(); self.ids=RecentIDs(); self.segments=RecentIDs(200)
        self.active=set(); self.thread=None
        self.slots=threading.BoundedSemaphore(4);self.workers=set()

    def start(self, connection_info, session, emit):
        self.uri=connection_info['viewUri']; self.emit=emit
        self.archive=bool(connection_info.get('archive',False))
        self.archive_at=connection_info.get('at','now')
        self.cookies=session.http.cookies.copy()
        self.thread=threading.Thread(target=self._views,daemon=True); self.thread.start()

    def _fetch(self, uri, params=None):
        import requests
        if not allowed_uri(uri): raise ValueError('Invalid comment endpoint')
        with requests.Session() as http:
            http.cookies.update(self.cookies)
            # View streams can remain open for 32 seconds; segment streams for 24.
            with http.get(uri,params=params,stream=True,timeout=(8,40),allow_redirects=False) as response:
                response.raise_for_status()
                if response.is_redirect: raise ValueError('Unexpected redirect')
                parser=Frames()
                for data in response.iter_content(1024):
                    if self.stop_event.is_set(): return
                    for frame in parser.feed(data): yield frame

    def _segment(self, uri):
        delay=1
        try:
            for attempt in range(3):
                if self.stop_event.is_set():return
                try:
                    for frame in self._fetch(uri):
                        c=self.decode(frame)
                        with self.lock: fresh = c is not None and self.ids.add(c.id)
                        if fresh and not self.stop_event.is_set(): self.emit(c)
                    return
                except ValueError:
                    if not self.stop_event.is_set():self.report('読み取れないコメント区間をスキップしました。')
                    return
                except Exception as exc:
                    response=getattr(exc,'response',None)
                    if response is not None and response.status_code in (400,401,403,404,410):return
                    if attempt==2 or self.stop_event.is_set():return
                    self.report('コメント接続を再試行しています…')
                    if self.stop_event.wait(delay): return
                    delay=min(delay*2,30)
        finally:
            with self.lock: self.active.discard(uri)

    def _views(self):
        at=getattr(self,'archive_at','now'); delay=1; quick=0
        while not self.stop_event.is_set():
            try:
                started=time.monotonic()
                for frame in self._fetch(self.uri, {'at':at}):
                    item=decode_entry(frame)
                    if not item: continue
                    kind,value=item
                    if kind=='next': at=value
                    elif kind=='backward' and getattr(self,'archive',False):
                        self._backward(value)
                    elif kind=='segment' or (kind=='previous' and getattr(self,'archive',False)):
                        self._schedule_segment(value)
                if getattr(self,'archive',False):
                    self.report('過去コメントを読み込みました');return
                self.report('コメント受信中')
                delay=1
                if time.monotonic()-started<2:
                    # Accepted then closed at once (e.g. broadcast over):
                    # back off instead of spinning at ~3 requests/second.
                    quick+=1; wait=min(2**quick,30)
                else:
                    quick=0; wait=.3
                if self.stop_event.wait(wait): return
            except Exception:
                self.report('コメント接続を再試行しています（映像は継続）')
                if self.stop_event.wait(delay): return
                delay=min(delay*2,30)

    def _schedule_segment(self,uri):
        # Backpressure preserves one-pass archives while bounding concurrency.
        while not self.stop_event.is_set():
            if self.slots.acquire(timeout=.1):break
        else:return
        with self.lock:
            if not self.segments.add(uri):
                self.slots.release();return
            self.active.add(uri)
        def work():
            try:self._segment(uri)
            finally:
                with self.lock:self.workers.discard(threading.current_thread())
                self.slots.release()
        thread=threading.Thread(target=work,daemon=True)
        with self.lock:
            self.workers.add(thread)
            thread.start()

    def wait_complete(self,stop=None):
        # View traversal owns packed archives; it must finish before its children.
        while True:
            if stop and stop.is_set():return False
            with self.lock:workers=list(self.workers)
            if self.thread and self.thread.is_alive():workers.append(self.thread)
            if not workers:return True
            for thread in workers:thread.join(timeout=.1)

    def _backward(self,uri):
        """PackedSegment is one unframed protobuf with repeated message field 1."""
        import requests
        visited=set()
        with requests.Session() as http:
            http.cookies.update(self.cookies)
            for _ in range(10000):
                if not uri or uri in visited or self.stop_event.is_set():return
                if not allowed_uri(uri):raise ValueError('Invalid archive endpoint')
                visited.add(uri)
                with http.get(uri,stream=True,timeout=(8,40),allow_redirects=False) as response:
                    response.raise_for_status()
                    if response.is_redirect:raise ValueError('Unexpected redirect')
                    data=bytearray()
                    for chunk in response.iter_content(65536):
                        if self.stop_event.is_set():return
                        data.extend(chunk)
                        if len(data)>16*1024*1024:raise ValueError('Oversized archive segment')
                messages,next_uri=decode_packed(bytes(data))
                for c in messages:
                    with self.lock:fresh=self.ids.add(c.id)
                    if fresh and not self.stop_event.is_set():self.emit(c)
                uri=next_uri

    def stop(self):
        self.stop_event.set()
        self.cookies.clear() if hasattr(self,'cookies') else None


def decode_packed(data):
    messages=[];next_uri='';offset=0
    while offset<len(data):
        try:
            tag,offset=varint(data,offset);kind=tag&7;number=tag>>3
            if kind==0:_,offset=varint(data,offset);continue
        except EOFError as exc: raise ValueError('Truncated packed segment') from exc
        if kind not in (1,2,5):raise ValueError('Invalid packed wire type')
        if kind==2:size,offset=varint(data,offset)
        else:size=8 if kind==1 else 4
        if offset+size>len(data):raise ValueError('Truncated packed segment')
        value=data[offset:offset+size];offset+=size
        if number==1 and kind==2:
            comment=decode_comment(value)
            if comment:messages.append(comment)
        elif number==2 and kind==2:
            raw_uri=fields(value).get(1,b'')
            next_uri=raw_uri.decode('utf-8') if isinstance(raw_uri,bytes) else ''
    return messages,next_uri
