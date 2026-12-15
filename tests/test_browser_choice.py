import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from nicoview import browser_login
from nicoview.browser_login import BrowserLogin, BrowserLoginError, find_browser
from nicoview.i18n import set_language, tr
from nicoview.settings import clean_settings


class FindBrowserTests(unittest.TestCase):
    def test_custom_path_wins_and_missing_custom_path_is_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            exe = Path(directory) / 'chrome.exe'; exe.write_bytes(b'')
            self.assertEqual(find_browser('edge', str(exe)), str(exe))
            self.assertEqual(find_browser('auto', f'"{exe}"'), str(exe))
            with self.assertRaises(BrowserLoginError):
                find_browser('auto', str(Path(directory) / 'missing.exe'))

    def test_named_browser_is_strict(self):
        with patch.object(browser_login, '_find_kind', side_effect=lambda k: 'edge.exe' if k == 'edge' else None):
            with self.assertRaises(BrowserLoginError) as caught:
                find_browser('chrome')
            self.assertIn('Google Chrome', str(caught.exception))
            self.assertEqual(find_browser('edge'), 'edge.exe')

    def test_auto_prefers_edge_then_chrome(self):
        found = {'chrome': 'chrome.exe', 'brave': 'brave.exe'}
        with patch.object(browser_login, '_find_kind', side_effect=found.get):
            self.assertEqual(find_browser(), 'chrome.exe')
        found['edge'] = 'edge.exe'
        with patch.object(browser_login, '_find_kind', side_effect=found.get):
            self.assertEqual(find_browser('unknown'), 'edge.exe')
        with patch.object(browser_login, '_find_kind', return_value=None):
            with self.assertRaises(BrowserLoginError):
                find_browser()

    @unittest.skipUnless(os.name == 'nt', 'Windows install layout')
    def test_windows_finds_per_user_chrome(self):
        with tempfile.TemporaryDirectory() as directory:
            exe = Path(directory) / 'Google/Chrome/Application/chrome.exe'
            exe.parent.mkdir(parents=True); exe.write_bytes(b'')
            env = {'LOCALAPPDATA': directory, 'ProgramFiles': directory + '/none',
                   'ProgramFiles(x86)': directory + '/none'}
            with patch.dict(os.environ, env):
                self.assertEqual(Path(browser_login._find_kind('chrome')), exe)


class BrowserLoginChoiceTests(unittest.TestCase):
    def test_login_and_kick_launch_the_chosen_browser(self):
        for make in (lambda stop: BrowserLogin(stop, browser='chrome', browser_path='x'),
                     lambda stop: BrowserLogin.kick(stop, browser='chrome', browser_path='x')):
            browser = make(threading.Event())
            proc = MagicMock(); proc.poll.return_value = 0
            with patch('nicoview.browser_login.find_browser', return_value='chrome.exe') as find, \
                 patch('nicoview.browser_login.subprocess.Popen', return_value=proc) as launch, \
                 patch('nicoview.browser_login.Job'):
                try:
                    browser.open(debugging=False)
                    find.assert_called_once_with('chrome', 'x')
                    self.assertEqual(launch.call_args.args[0][0], 'chrome.exe')
                finally:
                    browser.close()


class SettingsTests(unittest.TestCase):
    def test_login_browser_settings_are_validated(self):
        self.assertEqual(clean_settings({})['login_browser'], 'auto')
        self.assertEqual(clean_settings({'login_browser': 'chrome'})['login_browser'], 'chrome')
        self.assertEqual(clean_settings({'login_browser': 'firefox'})['login_browser'], 'auto')
        self.assertEqual(clean_settings({'login_browser_path': 'C:/x/chrome.exe'})['login_browser_path'], 'C:/x/chrome.exe')
        self.assertEqual(clean_settings({'login_browser_path': 'a\x00b'})['login_browser_path'], '')

    def test_missing_browser_message_translates(self):
        try:
            set_language('en')
            self.assertEqual(tr('Google Chromeが見つかりません。インストールするか、設定でログイン用ブラウザを変更してください。'),
                             'Google Chrome was not found. Install it or choose another login browser in Settings.')
        finally:
            set_language('ja')


if __name__ == '__main__':
    unittest.main()
