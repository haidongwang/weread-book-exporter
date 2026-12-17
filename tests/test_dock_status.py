import unittest
from unittest.mock import patch
from tests import test_gui_compression as compression_tests
from tests import test_gui_notifications as notification_tests
from dock_status import set_dock_running


class DockStatusTests(unittest.TestCase):
    @patch('dock_status.sys.platform', 'linux')
    @patch('dock_status._native_api')
    def test_other_platform_does_not_load_cocoa(self, native):
        self.assertFalse(set_dock_running(True))
        native.assert_not_called()

    @patch('dock_status.sys.platform', 'darwin')
    @patch('dock_status._native_api', side_effect=OSError('unavailable'))
    def test_native_error_does_not_break_capture(self, native):
        self.assertFalse(set_dock_running(True))

    @patch('gui.set_dock_running')
    def test_capture_start_sets_badge_but_export_does_not(self, badge):
        fixture = compression_tests.CompressionButtonTests()
        fixture.setUp()
        try:
            for export_only in (False, True):
                ui = fixture.window()
                ui.set_chapter_detail = unittest.mock.Mock()
                ui.runner.start = unittest.mock.Mock()
                ui.start(export_only=export_only)
                badge.assert_called_with(not export_only)
        finally:
            fixture.doCleanups()

    @patch('gui.send_system_notification')
    @patch('gui.set_dock_running')
    def test_success_failure_and_stop_clear_badge(self, badge, notify):
        fixture = notification_tests.NotificationTests()
        for code, stopped in [(0, False), (1, False), (130, True)]:
            badge.reset_mock()
            fixture.finish_task(code, stopped=stopped)
            badge.assert_called_once_with(False)
