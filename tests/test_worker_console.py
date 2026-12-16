import subprocess
import sys
import unittest
from unittest import mock

from nicoview import worker


class HideChildConsolesTests(unittest.TestCase):
    @unittest.skipUnless(getattr(subprocess, 'CREATE_NO_WINDOW', 0), 'Windows only')
    def test_children_start_without_a_window_unless_flags_are_given(self):
        seen = []

        class FakePopen:
            def __init__(self, *args, **kwargs):
                seen.append(kwargs.get('creationflags'))

        with mock.patch.object(subprocess, 'Popen', FakePopen):
            worker.hide_child_consoles()
            worker.hide_child_consoles()  # a second call does not wrap again
            subprocess.Popen(['ffmpeg', '-version'])  # like streamlink's muxer
            subprocess.Popen(['mpv'], creationflags=0x8)  # explicit flags are kept
            self.assertIs(subprocess.Popen.__mro__[1], FakePopen)
        self.assertEqual(seen, [subprocess.CREATE_NO_WINDOW, 0x8])

    @unittest.skipUnless(getattr(subprocess, 'CREATE_NO_WINDOW', 0), 'Windows only')
    def test_trio_processes_get_the_flag_too(self):
        # streamlink checks the ffmpeg version through trio.run_process.
        import trio
        seen = []
        real = subprocess.Popen

        class Recording(real):
            def __init__(self, *args, **kwargs):
                seen.append(kwargs.get('creationflags'))
                super().__init__(*args, **kwargs)

        with mock.patch.object(subprocess, 'Popen', Recording):
            worker.hide_child_consoles()

            async def run():
                await trio.run_process([sys.executable, '-c', 'pass'])
            trio.run(run)
        self.assertEqual(seen, [subprocess.CREATE_NO_WINDOW])


if __name__ == '__main__':
    unittest.main()
