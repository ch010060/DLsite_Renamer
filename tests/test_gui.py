"""Exercise the real Tk widgets with hidden windows and temporary settings."""
import gc
import runpy
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import renamer_core as core

try:
    import tkinter as tk
except ImportError:
    tk = None


REPO = Path(__file__).resolve().parents[1]


@unittest.skipIf(tk is None, 'Tkinter is unavailable')
class GuiTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        for name in ('dlsite_renamer.py', 'config.json'):
            shutil.copyfile(REPO / name, self.directory / name)
        self.addCleanup(gc.collect)

    def load_gui(self):
        create_root = tk.Tk

        def hidden_root():
            try:
                root = create_root()
            except tk.TclError as error:
                if 'display' in str(error).lower():
                    self.skipTest(f'Tk display unavailable: {error}')
                raise
            root.withdraw()
            self.addCleanup(self.destroy_root, root)
            return root

        with patch.object(tk, 'Tk', side_effect=hidden_root), patch.object(tk.Misc, 'mainloop'):
            return runpy.run_path(str(self.directory / 'dlsite_renamer.py'))['start'].__globals__

    @staticmethod
    def destroy_root(root):
        try:
            root.update_idletasks()
            root.destroy()
        except tk.TclError:
            pass  # A close test may already have destroyed the window.

    def test_queued_start_does_not_replace_stopping_banner(self):
        gui = self.load_gui()
        entry = str(self.directory / 'RJ111111.zip')
        gui['on_progress']('begin', 0, 1, None, [entry])
        gui['progress']('start', 0, 1, entry, 'RJ111111')
        gui['stop']()
        gui['root'].after_cancel(gui['pump_id'])
        gui['pump_ui']()
        self.assertEqual(gui['banner_state'].cget('text'), '停止中')

    def test_close_signals_worker_and_waits_for_it(self):
        gui = self.load_gui()
        root = gui['root']
        entered = threading.Event()
        release = threading.Event()
        exited = threading.Event()

        def paused_work(*args, stop, **kwargs):
            entered.set()
            release.wait(5)
            exited.set()
            return core.Report(stopped=0)

        gui['folder'].set(str(self.directory))
        with patch.object(core, 'process', side_effect=paused_work):
            gui['start']()
            self.assertTrue(entered.wait(2))
            try:
                root.tk.call(root.protocol('WM_DELETE_WINDOW'))
                self.assertTrue(gui['stop_event'].is_set())
                self.assertTrue(root.winfo_exists())
                self.assertFalse(exited.is_set())
            finally:
                release.set()
                self.assertTrue(exited.wait(2))
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                root.update()
                try:
                    if not root.winfo_exists():
                        return
                except tk.TclError:
                    return
                time.sleep(0.01)
            self.fail('The close request did not destroy the window after the worker finished')
