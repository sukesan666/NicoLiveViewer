import unittest

from nicoview.live_watch import CATEGORY_SETTINGS, LiveStartTracker, category_for_program
from nicoview.push_notifications import parse_notification
from nicoview.settings import clean_settings


def notification(topic='live_user_program_onairs', ident='lv123', icon=None, title=None):
    return {'title': title or '配信者さんが生放送を開始', 'body': '「番組」を放送',
            'icon': icon or 'https://secure-dcdn.cdn.nimg.jp/nicoaccount/usericon/1/42.jpg?1',
            'data': {'on_click': f'https://live.nicovideo.jp/watch/{ident}?_topic={topic}',
                     'created_at': '2026-12-14T03:00:00+09:00', 'ttl': 600}}


class LiveStartTrackerTests(unittest.TestCase):
    def test_each_program_claims_once(self):
        tracker = LiveStartTracker()
        self.assertTrue(tracker.claim('lv1'))
        self.assertFalse(tracker.claim('lv1'))
        self.assertTrue(tracker.claim('lv2'))
        self.assertFalse(tracker.claim(''))
        self.assertFalse(tracker.claim(None))

    def test_reset_allows_claiming_again(self):
        tracker = LiveStartTracker()
        self.assertTrue(tracker.claim('lv1'))
        tracker.reset()
        self.assertTrue(tracker.claim('lv1'))

    def test_known_set_is_capped(self):
        tracker = LiveStartTracker()
        for i in range(2100):
            tracker.claim(f'lv{i}')
        # The oldest IDs were evicted; recent ones are still known.
        self.assertTrue(tracker.claim('lv0'))
        self.assertFalse(tracker.claim('lv2099'))


class PushCategoryTests(unittest.TestCase):
    def test_topics_map_to_categories(self):
        cases = [('live_user_program_onairs', 'users', 'user'),
                 ('live_channel_program_onairs', 'channels', 'channel'),
                 ('live_official_program_onairs', 'official', 'official')]
        for topic, category, provider in cases:
            program = parse_notification(notification(topic), now=1797184860)
            self.assertEqual(program['category'], category)
            self.assertEqual(program['provider'], provider)
            self.assertEqual(category_for_program(program), category)
            self.assertEqual(CATEGORY_SETTINGS[category],
                             {'official': 'live_notify_official',
                              'channels': 'live_notify_channels',
                              'users': 'live_notify_users'}[category])

    def test_channel_topic_without_channel_icon_stays_channel(self):
        program = parse_notification(
            notification('live_channel_program_onairs', icon='https://example.com/x.jpg'),
            now=1797184860)
        self.assertEqual(program['provider'], 'channel')
        self.assertEqual(program['icon'], '')

    def test_icon_and_author_are_kept_for_toast_fallback(self):
        program = parse_notification(notification(), now=1797184860)
        self.assertEqual(program['author'], '配信者')
        self.assertTrue(program['icon'].startswith('https://secure-dcdn.cdn.nimg.jp/'))

    def test_category_falls_back_to_provider(self):
        self.assertEqual(category_for_program({'provider': 'channel'}), 'channels')
        self.assertIsNone(category_for_program({'provider': 'unknown'}))
        self.assertIsNone(category_for_program(None))

    def test_underscore_content_type_and_topic_fallback(self):
        payload = notification()
        payload['data']['log_params'] = {'content_type': 'live_channel_program_onairs'}
        program = parse_notification(payload, now=1797184860)
        self.assertEqual(program['category'], 'channels')
        # An unrelated content_type must not mask a valid _topic.
        payload = notification('live_official_program_onairs')
        payload['data']['log_params'] = {'content_type': 'something_else'}
        program = parse_notification(payload, now=1797184860)
        self.assertEqual(program['category'], 'official')

    def test_title_extraction_stops_at_first_closing_quote(self):
        payload = notification()
        payload['body'] = '「番組A」を放送中です。「番組B」を放送予定'
        program = parse_notification(payload, now=1797184860)
        self.assertEqual(program['title'], '番組A')

    def test_settings_default_on_and_sanitized(self):
        settings = clean_settings({})
        for key in ('live_notify_official', 'live_notify_channels', 'live_notify_users'):
            self.assertTrue(settings[key])
        settings = clean_settings({'live_notify_users': False, 'live_notify_official': 'yes'})
        self.assertFalse(settings['live_notify_users'])
        self.assertTrue(settings['live_notify_official'])


if __name__ == '__main__':
    unittest.main()
