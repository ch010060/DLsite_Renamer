"""Exercise the real Tk widgets with hidden windows and temporary settings."""
import gc
import json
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
            for callback in root.tk.splitlist(root.tk.call('after', 'info')):
                root.after_cancel(callback)
            root.destroy()
        except tk.TclError:
            pass  # A close test may already have destroyed the window.

    @staticmethod
    def pump_once(gui):
        gui['root'].after_cancel(gui['pump_id'])
        gui['pump_ui']()

    def drain_gui(self, gui):
        while gui.get('pending_rows') is not None or not gui['ui_queue'].empty():
            self.pump_once(gui)

    def test_queued_start_does_not_replace_stopping_banner(self):
        gui = self.load_gui()
        entry = str(self.directory / 'RJ111111.zip')
        gui['progress']('begin', 0, 1, None, [entry])
        self.drain_gui(gui)
        gui['progress']('start', 0, 1, entry, 'RJ111111')
        gui['stop']()
        self.pump_once(gui)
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

    def test_metadata_problem_still_displays_successful_filename_repair(self):
        gui = self.load_gui()
        library = self.directory / 'library'
        library.mkdir()
        original = library / 'RJ111111 “old”.zip'
        original.write_bytes(b'fixture')

        class Missing:
            def fetch(self, _code):
                return core.WorkInfo(404, '')

        report = core.process(str(library), core.Options(), core.Config(), lambda _msg: None,
                              fetcher=Missing(), delay=0, progress=gui['progress'])
        self.drain_gui(gui)
        self.assertEqual((report.repaired, len(report.problems)), (1, 1))
        row = gui['tree'].item(gui['rows'][str(original)], 'values')
        self.assertEqual(row[3], "RJ111111 'old'.zip")
        self.assertIn('not found', row[4])
        self.assertIn('已修復 1', gui['summary'].get())
        gui['only_problems'].set(1)
        gui['apply_filter']()
        self.assertEqual(gui['tree'].get_children(), (gui['rows'][str(original)],))

    def test_relative_paths_distinguish_duplicate_names(self):
        gui = self.load_gui()
        left = self.directory / 'a' / 'same.zip'
        right = self.directory / 'b' / 'same.zip'
        gui['on_progress']('begin', 0, 2, str(self.directory), [str(left), str(right)])
        self.drain_gui(gui)
        tree = gui['tree']
        self.assertEqual([tree.item(i, 'values')[2] for i in tree.get_children()], ['a/same.zip', 'b/same.zip'])

    def test_completion_reports_cover_warning_alongside_rename_problem(self):
        gui = self.load_gui()
        report = core.Report()
        report.add('RJ111111', 'not found', 'fixture', 'first')
        report.warnings.append(core.Problem('RJ222222', 'cover download failed', 'fixture', 'second'))
        with patch.object(core, 'process', return_value=report), patch.dict(gui, {'call_in_ui': unittest.mock.Mock()}):
            gui['work'](str(self.directory), core.Options())
            message = gui['call_in_ui'].call_args.args[3]
        self.assertIn('1 個項目未重命名', message)
        self.assertIn('1 個封面下載失敗', message)

    def test_invalid_gui_settings_fall_back_per_field(self):
        settings = self.directory / '.gui_settings.json'
        settings.write_text(json.dumps({'folder': None, 'recursive': 'broken',
                                        'dlcover': '0', 'dryrun': True}), encoding='utf-8')
        gui = self.load_gui()
        self.assertEqual(gui['folder'].get(), '')
        self.assertEqual((gui['recursive'].get(), gui['dlcover'].get(), gui['dryrun'].get()), (0, 0, 1))

    def test_non_object_settings_use_legacy_folder_and_defaults(self):
        (self.directory / '.gui_settings.json').write_text('null', encoding='utf-8')
        (self.directory / '.last_folder').write_text(str(self.directory), encoding='utf-8')
        gui = self.load_gui()
        self.assertEqual(gui['folder'].get(), str(self.directory))
        self.assertEqual(gui['dlcover'].get(), 1)

    def test_failed_settings_save_preserves_existing_file(self):
        settings = self.directory / '.gui_settings.json'
        previous = '{"recursive": 0}'
        settings.write_text(previous, encoding='utf-8')
        gui = self.load_gui()
        gui['recursive'].set(1)
        with patch.object(gui['os'], 'replace', side_effect=OSError('fixture replace failure')) as replace:
            gui['save_settings']()
        replace.assert_called_once()
        self.assertEqual(settings.read_text(encoding='utf-8'), previous)
        self.assertEqual(list(self.directory.glob('.gui-settings-*')), [])
        gui['save_settings']()
        self.assertEqual(json.loads(settings.read_text(encoding='utf-8'))['recursive'], 1)

    def test_new_batch_deletes_old_detached_rows(self):
        gui = self.load_gui()
        names = ['item-a.zip', 'item-b.zip']
        gui['on_progress']('begin', 0, 2, None, names)
        self.drain_gui(gui)
        old_iids = tuple(gui['order'])
        gui['search'].set('absent')
        gui['apply_filter']()
        self.assertEqual(gui['tree'].get_children(), ())
        gui['on_progress']('begin', 0, 1, None, ['new.zip'])
        self.drain_gui(gui)
        self.assertFalse(any(gui['tree'].exists(iid) for iid in old_iids))

    def test_row_result_updates_filter_without_rescanning_other_rows(self):
        gui = self.load_gui()
        names = ['a.zip', 'b.zip', 'c.zip']
        gui['on_progress']('begin', 0, 3, None, names)
        self.drain_gui(gui)
        gui['search'].set('needle')
        gui['apply_filter']()
        with patch.dict(gui, {'apply_filter': unittest.mock.Mock()}):
            for index in (2, 0):
                gui['on_progress']('result', index, 3, names[index], core.ItemResult('renamed', 'needle.zip'))
            gui['apply_filter'].assert_not_called()
        self.assertEqual(gui['tree'].get_children(), (gui['rows']['a.zip'], gui['rows']['c.zip']))

    def test_initial_rows_are_inserted_in_slices_before_result_events(self):
        gui = self.load_gui()
        gui['PUMP_BATCH'] = 2
        names = [f'item-{i}.zip' for i in range(20)]
        gui['progress']('begin', 0, 20, None, names)
        gui['progress']('result', 0, 20, names[0], core.ItemResult('renamed', 'new.zip'))
        self.pump_once(gui)
        self.assertGreater(len(gui['rows']), 0)
        self.assertLess(len(gui['rows']), 20)
        self.assertEqual(gui['counts']['renamed'], 0)
        self.drain_gui(gui)
        self.assertEqual((len(gui['rows']), gui['counts']['renamed']), (20, 1))

    def test_search_input_is_coalesced_before_filtering(self):
        gui = self.load_gui()
        gui['on_progress']('begin', 0, 2, None, ['first.zip', 'second.zip'])
        self.drain_gui(gui)
        apply_filter = unittest.mock.Mock(wraps=gui['apply_filter'])
        with patch.dict(gui, {'apply_filter': apply_filter}):
            for query in ('s', 'se', 'second'):
                gui['search'].set(query)
            apply_filter.assert_not_called()
            deadline = time.monotonic() + 2
            while not apply_filter.called and time.monotonic() < deadline:
                gui['root'].update()
                time.sleep(0.01)
            apply_filter.assert_called_once()
        self.assertEqual(gui['tree'].get_children(), (gui['rows']['second.zip'],))

    def test_typed_activity_updates_banner_without_hiding_stop(self):
        gui = self.load_gui()
        for activity, label in (
            (core.Activity('scanning'), '掃描中'),
            (core.Activity('retry', 'DLsite', 30), '退避中'),
            (core.Activity('fallback', 'ASMR.ONE'), '備援中'),
            (core.Activity('restored', 'DLsite'), '已恢復'),
        ):
            gui['activity'](activity)
            self.pump_once(gui)
            self.assertEqual(gui['banner_state'].cget('text'), label)
        gui['stop']()
        gui['activity'](core.Activity('lookup', 'DLsite'))
        self.pump_once(gui)
        self.assertEqual(gui['banner_state'].cget('text'), '停止中')
