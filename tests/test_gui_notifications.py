import queue
import unittest
from unittest.mock import Mock, patch

from gui import ExporterWindow


class NotificationTests(unittest.TestCase):
    def finish_task(self, code=0, *, stopped=False, export_only=False, closing=False):
        # Exercise the completion event without creating native windows.
        ui = ExporterWindow.__new__(ExporterWindow)
        ui.runner = Mock()
        ui.runner.events = queue.Queue()
        ui.runner.events.put(('done', (code, stopped)))
        ui.window = Mock()
        ui.progress = Mock()
        ui.entry = Mock()
        ui.start_button = Mock()
        ui.stop_button = Mock()
        ui.status = Mock()
        ui.update_export_button = Mock()
        ui.refresh_book_title = Mock()
        ui.book = Mock()
        ui.book.get.return_value = 'abcdef123'
        ui.book_title = '测试书名'
        ui.started_at = 1
        ui.next_title_refresh = float('inf')
        ui.export_only = export_only
        ui.closing = closing
        ui.poll()
        return ui

    @patch('gui.messagebox.showerror')
    @patch('gui.messagebox.showinfo')
    def test_success_notifies_once_with_book_title(self, info, error):
        ui = self.finish_task()
        info.assert_called_once()
        self.assertIn('测试书名', info.call_args.args[1])
        error.assert_not_called()
        ui.poll()
        info.assert_called_once()

    @patch('gui.messagebox.showerror')
    @patch('gui.messagebox.showinfo')
    def test_failure_notifies_and_keeps_log_guidance(self, info, error):
        self.finish_task(code=1)
        error.assert_called_once()
        self.assertIn('运行日志', error.call_args.args[1])
        info.assert_not_called()

    @patch('gui.messagebox.showerror')
    @patch('gui.messagebox.showinfo')
    def test_pdf_only_success_and_failure_are_silent(self, info, error):
        for code in (0, 1):
            self.finish_task(code=code, export_only=True)
        info.assert_not_called()
        error.assert_not_called()

    @patch('gui.messagebox.showerror')
    @patch('gui.messagebox.showinfo')
    def test_manual_stop_and_closing_are_silent(self, info, error):
        self.finish_task(code=130, stopped=True)
        ui = self.finish_task(code=130, stopped=True, closing=True)
        ui.window.destroy.assert_called_once()
        info.assert_not_called()
        error.assert_not_called()
