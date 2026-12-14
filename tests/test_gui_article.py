import queue
import unittest
from unittest.mock import Mock, patch

from gui_article import ArticlePanel


class ArticlePanelTests(unittest.TestCase):
    def make_panel(self):
        ui = ArticlePanel.__new__(ArticlePanel)
        ui.window = Mock()
        ui.runner = Mock(running=False, stop_requested=False)
        ui.runner.events = queue.Queue()
        ui.started_at = None
        ui.url = Mock()
        ui.url.get.return_value = 'https://mp.weixin.qq.com/s/test'
        ui.status = Mock()
        ui.start_button = Mock()
        ui.stop_button = Mock()
        ui.entry = Mock()
        ui.progress = Mock()
        ui.append = Mock()
        ui.can_start = Mock(return_value=True)
        ui.on_finished = Mock(return_value=False)
        return ui

    @patch('gui_article.messagebox.showwarning')
    def test_book_task_blocks_article_start(self, warning):
        ui = self.make_panel()
        ui.can_start.return_value = False
        ui.start()
        ui.runner.start_article.assert_not_called()
        warning.assert_called_once()

    @patch('gui_article.messagebox.showerror')
    def test_invalid_url_does_not_launch_process(self, error):
        ui = self.make_panel()
        ui.url.get.return_value = 'https://example.com/article'
        ui.start()
        ui.runner.start_article.assert_not_called()
        error.assert_called_once()

    def test_completion_and_failure_restore_controls_and_keep_logs(self):
        for code in (0, 1):
            ui = self.make_panel()
            ui.runner.events.put(('log', '转换结果日志\n'))
            ui.runner.events.put(('done', (code, False)))
            ui.poll()
            ui.append.assert_called_once_with('转换结果日志\n')
            ui.entry.configure.assert_called_with(state='normal')
            ui.start_button.configure.assert_called_with(state='normal')
            ui.progress.stop.assert_called_once()
            self.assertIn('完成' if code == 0 else '失败', ui.status.set.call_args.args[0])

    def test_closing_does_not_schedule_another_poll(self):
        ui = self.make_panel()
        ui.on_finished.return_value = True
        ui.runner.events.put(('done', (130, True)))
        ui.poll()
        ui.window.after.assert_not_called()
