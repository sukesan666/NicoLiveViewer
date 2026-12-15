import threading
import unittest
from nicoview.comments import Frames, fields, decode_entry, decode_comment, RecentIDs
from nicoview.comments import CommentReceiver
from unittest.mock import MagicMock, patch

def vi(n):
    out=bytearray()
    while n>127: out.append((n&127)|128); n>>=7
    return bytes(out)+bytes([n])
def field(n,value):
    return vi(n*8+2)+vi(len(value))+value

class CommentTests(unittest.TestCase):
    def test_permanent_segment_failure_releases_capacity(self):
        receiver=CommentReceiver();receiver.active.add('bad')
        def wait(_):receiver.stop_event.set();return True
        with patch.object(receiver,'_fetch',side_effect=ValueError('invalid frame')), \
             patch.object(receiver.stop_event,'wait',side_effect=wait) as delay:
            receiver._segment('bad')
            delay.assert_not_called()
        self.assertEqual(receiver.active,set())

    def test_transient_segment_retry_is_bounded(self):
        receiver=CommentReceiver();receiver.active.add('offline')
        waits=[]
        def wait(seconds):
            waits.append(seconds)
            if len(waits)>3:receiver.stop_event.set();return True
            return False
        with patch.object(receiver,'_fetch',side_effect=OSError('offline')) as fetch, \
             patch.object(receiver.stop_event,'wait',side_effect=wait):
            receiver._segment('offline')
        self.assertLessEqual(fetch.call_count,3)
        self.assertEqual(receiver.active,set())

    def test_view_stream_read_timeout(self):
        receiver=CommentReceiver();receiver.cookies={}
        http=MagicMock(); response=http.get.return_value.__enter__.return_value
        response.is_redirect=False;response.iter_content.return_value=[]
        with patch('requests.Session') as factory:
            factory.return_value.__enter__.return_value=http
            list(receiver._fetch('https://mpn.live.nicovideo.jp/api/view/v4/test'))
        self.assertGreaterEqual(http.get.call_args.kwargs['timeout'][1],40)

    def test_fragmented_frames(self):
        payload=b'a'*300; data=vi(len(payload))+payload+vi(1)+b'b'
        parser=Frames(); out=[]
        for byte in data: out+=parser.feed(bytes([byte]))
        self.assertEqual(out,[payload,b'b'])

    def test_invalid_frames(self):
        with self.assertRaises(ValueError): Frames().feed(vi(1024*1024+1))
        with self.assertRaises(ValueError): fields(b'\x0a\x04a')
        with self.assertRaises(ValueError): Frames().feed(b'\xff'*11)

    def test_routing(self):
        self.assertEqual(decode_entry(field(1,field(3,b'https://mpn.live.nicovideo.jp/data/segment/1'))),
                         ('segment','https://mpn.live.nicovideo.jp/data/segment/1'))
        self.assertEqual(decode_entry(field(4,b'\x08'+vi(1234))),('next','1234'))

    def test_text_literal(self):
        text='日本語😀 {\\pos(1,1)}'
        raw=field(1,field(1,b'ID'))+field(2,field(1,field(1,text.encode())))
        comment=decode_comment(raw)
        self.assertEqual((comment.id,comment.text),('ID',text))
        self.assertIsNone(decode_comment(field(4,b'')))

    def test_recent_bound(self):
        ids=RecentIDs(2)
        self.assertTrue(ids.add('a')); self.assertFalse(ids.add('a'))
        ids.add('b');ids.add('c'); self.assertTrue(ids.add('a'))

class ColorTests(unittest.TestCase):
    def decode(self, modifier, kind=1):
        chat=field(1,b'color')+field(7,modifier)
        return decode_comment(field(2,field(kind,chat)))

    def test_named_colors_and_overflow(self):
        self.assertEqual(self.decode(bytes([24,1])).color,'FF0000')
        self.assertEqual(self.decode(bytes([24,7]),20).color,'0000FF')
        self.assertEqual(self.decode(bytes([24,15])).color,'00CC66')
        self.assertEqual(self.decode(b'').color,'FFFFFF')
        self.assertEqual(self.decode(bytes([24,99])).color,'FFFFFF')

    def test_rgb_and_invalid_color_keep_text(self):
        self.assertEqual(self.decode(field(4,bytes([8,18,16,52,24,86]))).color,'123456')
        self.assertEqual(self.decode(field(4,b'')).color,'000000')
        c=self.decode(field(4,b'\x08'+vi(256)))
        self.assertEqual((c.text,c.color),('color','FFFFFF'))
        self.assertEqual(self.decode(field(4,b'\xff')).color,'FFFFFF')


class GiftTests(unittest.TestCase):
    def wrap(self, kind, body):
        return field(1,field(1,b'G1'))+field(2,field(kind,body))

    def test_gift_becomes_a_flowing_line(self):
        gift=(field(1,b'item1')+vi(2*8)+vi(12345)+field(3,'かかし'.encode())+vi(4*8)+vi(500)
              +field(5,'がんばれ'.encode())+field(6,'たこ焼き'.encode()))
        comment=decode_comment(self.wrap(8,gift))
        self.assertEqual(comment.id,'G1')
        self.assertEqual(comment.text,'【ギフト】かかしさんがたこ焼き（500pt）を贈りました「がんばれ」')
        self.assertEqual(comment.color,'FFC000')
        minimal=decode_comment(self.wrap(8,vi(4*8)+vi(0)))
        self.assertEqual(minimal.text,'【ギフト】名無しさんがギフトを贈りました')

    def test_nicoad_uses_its_own_message(self):
        line='【ニコニ広告】かかしさんが800ptニコニ広告しました'
        nicoad=field(2,vi(1*8)+vi(426000)+field(2,line.encode()))
        comment=decode_comment(self.wrap(9,nicoad))
        self.assertEqual((comment.text,comment.color),(line,'FF9900'))
        self.assertIsNone(decode_comment(self.wrap(9,b'')))

    def test_other_messages_are_still_ignored(self):
        self.assertIsNone(decode_comment(self.wrap(13,field(1,b'game'))))


class GameEventTests(unittest.TestCase):
    """Frames shaped like the akashicMessageServer ones seen 2026-12-16."""
    SESSION = b'e4544270-b0d2-4c37-a084-0cf5a5b27f05'

    def frame(self, slot, name):
        session = field(5, field(1, field(1, b'sessionId') + field(2, field(3, self.SESSION))))
        event = vi(1 * 8) + vi(9) + field(slot, field(1, name) + field(2, b'lv1') + session)
        return field(1, field(1, b'EV1')) + field(4, field(13, event))

    def test_child_start_and_end_become_game_events(self):
        from nicoview.comments import decode_game_event
        start = decode_game_event(self.frame(4, b'child_start'))
        self.assertEqual((start.id, start.state, start.session), ('EV1', 'start', self.SESSION.decode()))
        self.assertEqual(decode_game_event(self.frame(3, b'child_end')).state, 'end')

    def test_other_frames_are_not_game_events(self):
        from nicoview.comments import decode_game_event
        game_end = field(1, field(1, b'X')) + field(2, field(24, field(1, b'game_end')))
        for data in (game_end, self.frame(4, b'something_else'), b'', field(4, b'\x00')):
            self.assertIsNone(decode_game_event(data))
