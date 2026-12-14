import subprocess
import threading
import unittest
from unittest.mock import Mock, patch

from system_notifications import send_system_notification, MAC_NOTIFICATION_SCRIPT


class SystemNotificationTests(unittest.TestCase):
    @patch('system_notifications.sys.platform', 'darwin')
    @patch('system_notifications.subprocess.run')
    def test_book_text_is_passed_as_arguments_not_script_code(self, run):
        error = Mock()
        title = '书名含"引号"\\与换行\n测试'
        worker = send_system_notification(title, '任务完成', on_error=error)
        worker.join(timeout=2)
        command = run.call_args.args[0]
        self.assertEqual(command, ['/usr/bin/osascript', '-e', MAC_NOTIFICATION_SCRIPT, title, '任务完成'])
        self.assertNotIn(title, MAC_NOTIFICATION_SCRIPT)
        error.assert_not_called()

    @patch('system_notifications.sys.platform', 'darwin')
    @patch('system_notifications.subprocess.run')
    def test_delivery_does_not_block_caller(self, run):
        entered, release = threading.Event(), threading.Event()
        def slow_send(*args, **kwargs):
            entered.set()
            release.wait(timeout=2)
        run.side_effect = slow_send
        worker = send_system_notification('完成', '消息', on_error=Mock())
        try:
            self.assertTrue(entered.wait(timeout=1))
            self.assertTrue(worker.is_alive())
        finally:
            release.set()
            worker.join(timeout=2)

    @patch('system_notifications.sys.platform', 'darwin')
    @patch('system_notifications.subprocess.run', side_effect=subprocess.TimeoutExpired('osascript', 10))
    def test_delivery_failure_reports_without_raising_in_ui(self, run):
        error = Mock()
        worker = send_system_notification('完成', '消息', on_error=error)
        worker.join(timeout=2)
        error.assert_called_once()
