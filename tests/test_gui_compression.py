from pathlib import Path
import queue
import tempfile
import unittest
from unittest.mock import Mock, patch

from gui import ExporterWindow


class CompressionButtonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        (self.root / 'output').mkdir()
        self.pdf = self.root / 'output/书籍.pdf'
        self.pdf.write_bytes(b'%PDF-test')
        self.root_patch = patch('gui.ROOT', self.root)
        self.root_patch.start()
        self.addCleanup(self.root_patch.stop)
        self.addCleanup(self.temp.cleanup)

    def window(self, kind='export'):
        ui = ExporterWindow.__new__(ExporterWindow)
        ui.runner = Mock(running=False)
        ui.runner.events = queue.Queue()
        for name in ('window', 'progress', 'entry', 'start_button', 'stop_button', 'export_button',
                     'compress_button', 'status', 'append', 'refresh_book_title', 'notify_result', 'article_panel'):
            setattr(ui, name, Mock())
        ui.article_panel.busy = False
        ui.start_button.instate.return_value = False
        ui.compress_button.instate.return_value = True
        ui.started_at = None
        ui.task_kind = kind
        ui.export_only = kind != 'capture'
        ui.closing = False
        ui.next_title_refresh = float('inf')
        ui.pending_pdf = None
        ui.compress_target = None
        ui.compression_rate = None
        ui.compression_file = None
        ui.compression_before = None
        ui.book = Mock()
        ui.book.get.return_value = 'abcdef123'
        ui.selected_book = 'abcdef123'
        ui.chapter_progress = Mock()
        return ui

    def finish(self, ui, code=0, stopped=False):
        ui.runner.events.put(('pdf', str(self.pdf)))
        ui.runner.events.put(('done', (code, stopped)))
        ui.poll()

    def test_only_successful_manual_export_enables_compression(self):
        ui = self.window()
        self.finish(ui)
        self.assertEqual(ui.compress_target, self.pdf)
        ui.compress_button.configure.assert_called_with(state='normal')
        for kind, code, stopped in [('capture', 0, False), ('export', 1, False), ('export', 130, True)]:
            with self.subTest(kind=kind, code=code, stopped=stopped):
                ui = self.window(kind)
                self.finish(ui, code, stopped)
                self.assertIsNone(ui.compress_target)
                self.assertNotIn(unittest.mock.call(state='normal'), ui.compress_button.configure.call_args_list)

    def test_success_without_an_actual_pdf_does_not_enable_compression(self):
        self.pdf.unlink()
        ui = self.window()
        self.finish(ui)
        self.assertIsNone(ui.compress_target)

    def test_changing_book_clears_previous_compression_target(self):
        ui = self.window()
        self.finish(ui)
        ui.book.get.return_value = 'another123'
        ui.book_changed()
        self.assertIsNone(ui.compress_target)
        ui.compress_button.configure.assert_called_with(state='disabled')

    def test_compression_is_single_use_and_does_not_reenable_after_completion(self):
        for code in (0, 1):
            ui = self.window()
            self.finish(ui)
            ui.compress_button.instate.return_value = False
            ui.compress_pdf()
            ui.runner.start_compression.assert_called_once_with(self.pdf)
            ui.compress_button.configure.assert_called_with(state='disabled')
            self.assertIsNone(ui.compress_target)
            ui.runner.events.put(('log', 'verbose 压缩日志\n'))
            ui.runner.events.put(('done', (code, False)))
            ui.poll()
            self.assertIsNone(ui.compress_target)
            ui.compress_button.configure.assert_called_with(state='disabled')
            ui.append.assert_any_call('verbose 压缩日志\n')
            self.assertIn('压缩完成' if code == 0 else '压缩失败', ui.status.set.call_args.args[0])
            ui.compress_pdf()
            ui.runner.start_compression.assert_called_once()

    @patch('gui.messagebox.showwarning')
    def test_article_task_prevents_concurrent_compression(self, warning):
        ui = self.window()
        self.finish(ui)
        ui.compress_button.instate.return_value = False
        ui.article_panel.busy = True
        ui.compress_pdf()
        ui.runner.start_compression.assert_not_called()
        warning.assert_called_once()

    def test_compression_rate_uses_verbose_reduction_and_rounds_to_two_decimals(self):
        for value, expected in [('99.63284355353204', '99.63'), ('0', '0.00'), ('100', '100.00')]:
            with self.subTest(value=value):
                ui = self.window('compress')
                ui.runner.events.put(('log', f'Succesfully compressed file by {value} percent of: 书籍.pdf\n'))
                ui.runner.events.put(('done', (0, False)))
                ui.poll()
                self.assertEqual(ui.status.set.call_args.args[0], f'压缩完成 · PDF 已替换 · 压缩率 {expected}%')

    def test_missing_rate_or_failed_compression_does_not_show_a_success_rate(self):
        for code in (0, 1):
            ui = self.window('compress')
            if code:
                ui.runner.events.put(('log', 'Successfully compressed file by 30 percent of: 书籍.pdf\n'))
            ui.runner.events.put(('done', (code, False)))
            ui.poll()
            self.assertNotIn('压缩率', ui.status.set.call_args.args[0])

    def test_compression_shows_actual_before_and_after_file_sizes(self):
        for verbose in (True, False):
            with self.subTest(verbose=verbose):
                self.pdf.write_bytes(b'x' * (2 * 1048576))
                ui = self.window()
                self.finish(ui)
                ui.compress_button.instate.return_value = False
                ui.compress_pdf()
                self.pdf.write_bytes(b'x' * 1048576)
                if verbose:
                    ui.runner.events.put(('log', 'Succesfully compressed file by 50 percent of: 书籍.pdf\n'))
                ui.runner.events.put(('done', (0, False)))
                ui.poll()
                self.assertEqual(ui.status.set.call_args.args[0],
                                 '压缩完成 · PDF 已替换 · 压缩率 50.00% (2.00M --> 1.00M)')

    def test_unreadable_final_size_does_not_invent_size_change(self):
        ui = self.window('compress')
        ui.compression_file = self.pdf
        ui.compression_before = 1048576
        self.pdf.unlink()
        ui.runner.events.put(('log', 'Succesfully compressed file by 50 percent of: 书籍.pdf\n'))
        ui.runner.events.put(('done', (0, False)))
        ui.poll()
        self.assertEqual(ui.status.set.call_args.args[0], '压缩完成 · PDF 已替换 · 压缩率 50.00%')

    @patch('gui.messagebox.showerror')
    def test_new_export_launch_failure_clears_previous_target(self, error):
        ui = self.window()
        self.finish(ui)
        ui.runner.start.side_effect = OSError('launch failed')
        ui.export_pdf()
        self.assertIsNone(ui.compress_target)
        ui.compress_button.configure.assert_called_with(state='disabled')
        error.assert_called_once()
