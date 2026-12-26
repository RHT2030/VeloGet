"""Windows sign-in preferences and download detection defaults."""
from contextlib import nullcontext
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

from desktop_tools import RUN_KEY, STARTUP_PREFS, set_startup, startup_registered
from manager import Settings


class StartupDefaultsTests(unittest.TestCase):
    def test_desktop_defaults(self):
        settings = Settings()
        self.assertTrue(settings.start_at_signin)
        self.assertTrue(settings.clipboard)
        self.assertTrue(settings.bridge_enabled)
        self.assertTrue(settings.show_completion)

    @unittest.skipUnless(os.name == 'nt', 'Windows startup')
    def test_signin_command_and_optout_survive_independent_registry_reads(self):
        values = {}
        registry = MagicMock()
        registry.CreateKey.side_effect = registry.OpenKey.side_effect = lambda _, key: nullcontext(key)

        def delete(key, name):
            if (key, name) not in values:
                raise FileNotFoundError(name)
            del values[key, name]

        def read(key, name):
            if (key, name) not in values:
                raise FileNotFoundError(name)
            return values[key, name], registry.REG_SZ

        registry.SetValueEx.side_effect = lambda k, n, _, t, v: values.update({(k, n): v})
        registry.QueryValueEx.side_effect = read
        registry.DeleteValue.side_effect = delete
        with patch.dict(sys.modules, winreg=registry), patch.object(sys, 'frozen', True, create=True), \
                patch.object(sys, 'executable', str(Path('C:/Program Files/VeloGet/VeloGet.exe'))):
            self.assertFalse(startup_registered())
            set_startup(True)
            self.assertTrue(startup_registered())
            self.assertEqual(values[RUN_KEY, 'VeloGet'], f'"{sys.executable}" --tray')
            set_startup(False)
            self.assertFalse(startup_registered())
            self.assertEqual(values[STARTUP_PREFS, 'SignInChoice'], 'off')
            values[RUN_KEY, 'VeloGet'] = ''
            self.assertFalse(startup_registered())
            set_startup(True)
            self.assertEqual(values[STARTUP_PREFS, 'SignInChoice'], 'on')
