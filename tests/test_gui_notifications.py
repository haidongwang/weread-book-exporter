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
        ui.task_kind = 'export' if export_only else 'capture'
        ui.pending_pdf = None
        ui.compress_target = None
        ui.compress_button = Mock()
        ui.closing = closing
        ui.poll()
        return ui

    @patch('gui.messagebox.showerror')
    @patch('gui.messagebox.showinfo')
    @patch('gui.send_system_notification')
    def test_success_notifies_once_without_popup(self, notify, info, error):
        ui = self.finish_task()
        notify.assert_called_once()
        self.assertIn('测试书名', notify.call_args.args[1])
        info.assert_not_called()
        error.assert_not_called()
        ui.poll()
        notify.assert_called_once()

    @patch('gui.send_system_notification')
    def test_failure_notifies_and_keeps_log_guidance(self, notify):
        self.finish_task(code=1)
        notify.assert_called_once()
        self.assertIn('运行日志', notify.call_args.args[1])

    @patch('gui.send_system_notification')
    def test_pdf_only_success_and_failure_are_silent(self, notify):
        for code in (0, 1):
            self.finish_task(code=code, export_only=True)
        notify.assert_not_called()

    @patch('gui.send_system_notification')
    def test_manual_stop_and_closing_are_silent(self, notify):
        self.finish_task(code=130, stopped=True)
        ui = self.finish_task(code=130, stopped=True, closing=True)
        ui.window.destroy.assert_called_once()
        notify.assert_not_called()

    @patch('gui.messagebox.showerror')
    @patch('gui.messagebox.showinfo')
    @patch('gui.send_system_notification')
    def test_delivery_error_only_updates_logs(self, notify, info, error):
        ui = self.finish_task()
        ui.append = Mock()
        notify.call_args.kwargs['on_error']('通知不可用')
        ui.poll()
        self.assertIn('通知不可用', ui.append.call_args.args[0])
        info.assert_not_called()
        error.assert_not_called()
