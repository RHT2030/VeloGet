"""Windows startup and download completion sound preferences."""

from __future__ import annotations

import ntpath
import os
from pathlib import Path
import subprocess
import sys

RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'
STARTUP_PREFS = r'Software\VeloGet\Preferences'


def startup_registered():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            command, _ = winreg.QueryValueEx(key, 'VeloGet')
            return bool(command)
    except FileNotFoundError:
        return False


def set_startup(enabled):
    import winreg
    arguments = [sys.executable]
    if not getattr(sys, 'frozen', False):
        arguments.append(str(Path(__file__).with_name('main.py')))
    arguments.append('--tray')
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if enabled:
            winreg.SetValueEx(key, 'VeloGet', 0, winreg.REG_SZ, subprocess.list2cmdline(arguments))
            try:
                winreg.DeleteValue(key, 'Wayline Downloads')
            except FileNotFoundError:
                pass
        else:
            for reg_name in ('VeloGet', 'Wayline Downloads'):
                try:
                    winreg.DeleteValue(key, reg_name)
                except FileNotFoundError:
                    pass
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, STARTUP_PREFS) as key:
        winreg.SetValueEx(key, 'SignInChoice', 0, winreg.REG_SZ, 'on' if enabled else 'off')


def play_finished(path):
    if not path or os.name != 'nt':
        return
    if not isinstance(path, str) or len(path) > 8_192 or path.startswith('\\\\') or any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise ValueError('Completion sound must be a local WAV file.')
    drive, _ = ntpath.splitdrive(path)
    if not ntpath.isabs(path) or not (len(drive) == 2 and drive[0].isalpha() and drive[1] == ':'):
        raise ValueError('Completion sound must be on a local drive.')
    target = Path(path)
    if target.suffix.lower() != '.wav' or target.is_symlink() or target.is_junction() or not target.is_file():
        raise ValueError('Completion sound must be an existing regular WAV file.')
    import winsound
    winsound.PlaySound(str(target), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
