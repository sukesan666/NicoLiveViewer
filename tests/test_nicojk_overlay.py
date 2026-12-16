import os
import unittest

from nicoview.kick_overlay import (
    CommentOverlayEngine,
    mpv_overlay_settings,
    use_win32_overlay,
)
from nicoview.settings import clean_settings


class NicoJKOverlayTests(unittest.TestCase):
    def test_comment_renderer_setting_defaults_and_validation(self):
        self.assertEqual(clean_settings({})['comment_renderer'], 'overlay')
        self.assertEqual(clean_settings({'comment_renderer': 'osd'})['comment_renderer'], 'osd')
        self.assertEqual(clean_settings({'comment_renderer': 'invalid'})['comment_renderer'], 'overlay')
        if os.name == 'nt':
            self.assertTrue(use_win32_overlay(clean_settings({})))
            self.assertFalse(use_win32_overlay(clean_settings({'comment_renderer': 'osd'})))

    def test_mpv_overlay_settings_maps_720p_size_to_1080p(self):
        mapped = mpv_overlay_settings({'font': 'Yu Gothic UI', 'size': 28, 'fps': 60, 'delay': 5.0})
        self.assertEqual(mapped['kick_comment_font'], 'Yu Gothic UI')
        self.assertEqual(mapped['kick_comment_size'], 42)
        self.assertEqual(mapped['kick_comment_fps'], 60)
        self.assertEqual(mapped['kick_comment_delay'], 0.0)

    def test_pause_and_speed_control_virtual_clock(self):
        engine = CommentOverlayEngine(duration=8.0)
        engine.set_playback_state(paused=False, speed=1.0, real_now=100.0)
        engine.add('テストコメント', 1920, 1080, now=100.0)
        engine._clock_real = 100.0
        engine._clock_virt = 100.0

        # Advance 1s at 1.0x
        engine.set_playback_state(paused=True, speed=1.0, real_now=101.0)
        items_paused_1 = engine.frame(1920, 1080, now=engine._clock_virt)
        x1 = items_paused_1[0]['x']

        # Stay paused for 5s -> virtual clock must not move
        engine.set_playback_state(paused=True, speed=1.0, real_now=106.0)
        items_paused_2 = engine.frame(1920, 1080, now=engine._clock_virt)
        self.assertAlmostEqual(items_paused_2[0]['x'], x1, places=4)

        # Resume at 2.0x for 1s -> virtual clock advances 2s
        engine.set_playback_state(paused=False, speed=2.0, real_now=106.0)
        engine.set_playback_state(paused=False, speed=2.0, real_now=107.0)
        self.assertAlmostEqual(engine._clock_virt, 103.0, places=4)

    @unittest.skipUnless(os.name == 'nt', 'Win32 GDI+ sprite cache test is Windows-only')
    def test_gdip_canvas_caches_comment_sprites_and_tracks_dirty_rows(self):
        from nicoview.kick_overlay import _GdipCanvas

        canvas = _GdipCanvas()
        try:
            item = {
                'text': 'ニコJK方式キャッシュテスト',
                'parts': None,
                'x': 200.0,
                'y': 40.0,
                'size': 42.0,
                'font': 'Meiryo',
                'opacity': 100,
                'outline': 3.0,
                'center': False,
                'color': 'FFFFFF',
            }
            s1 = canvas._get_or_bake_sprite(item, None)
            self.assertIsNotNone(s1)
            s2 = canvas._get_or_bake_sprite(dict(item, x=150.0), None)
            self.assertIs(s1, s2)
            self.assertEqual(len(canvas.sprites), 1)
        finally:
            canvas.close()
            self.assertEqual(len(canvas.sprites), 0)


if __name__ == '__main__':
    unittest.main()
