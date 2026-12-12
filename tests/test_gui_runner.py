import asyncio
import os
from pathlib import Path
import queue
import tempfile
import time
import unittest
from unittest.mock import patch

from gui_runner import TaskRunner, parse_book_input, read_book_title
from crawl_weread import capture_delay, stop_requested


class InputTests(unittest.TestCase):
    def test_ids_and_reader_locations(self):
        self.assertEqual(parse_book_input(' 42b32b40813ab8fbcg01551c '), '42b32b40813ab8fbcg01551c')
        self.assertEqual(parse_book_input('https://weread.qq.com/web/reader/abcdef123?foo=bar'), 'abcdef123')
        self.assertEqual(parse_book_input('https://weread.qq.com/web/bookDetail/abcdef123'), 'abcdef123')

    def test_shell_strings_and_other_hosts_are_rejected(self):
        for value in ['', 'abc; touch /tmp/pwn', '--force', 'https://example.com/web/reader/abcdef123', '../main.py']:
            with self.assertRaises(ValueError):
                parse_book_input(value)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='weread-gui-test-')
        self.root = Path(self.temp.name)
        self.runner = TaskRunner(self.root)

    def tearDown(self):
        if self.runner.running:
            self.runner.stop()
            self.finish()
        self.temp.cleanup()

    def test_title_tracks_selected_book_and_retries_partial_metadata(self):
        folder = self.root / 'output' / 'abcdef123_v2'
        folder.mkdir(parents=True)
        meta = folder / 'meta.json'
        self.assertEqual(read_book_title(self.root, 'abcdef123'), '')
        meta.write_text('{"title":')
        self.assertEqual(read_book_title(self.root, 'abcdef123'), '')
        meta.write_text('{"title":"测试书名"}')
        self.assertEqual(read_book_title(self.root, 'https://weread.qq.com/web/reader/abcdef123'), '测试书名')
        self.assertEqual(read_book_title(self.root, 'another123'), '')
        self.assertEqual(read_book_title(self.root, ''), '')
        meta.write_text('{"title":42}')
        self.assertEqual(read_book_title(self.root, 'abcdef123'), '')

    def finish(self):
        events = []
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                item = self.runner.events.get(timeout=.2)
            except queue.Empty:
                continue
            events.append(item)
            if item[0] == 'done':
                return events
        self.fail('child did not finish')

    def test_streams_logs_success_and_nonzero_exit(self):
        (self.root / 'main.py').write_text("import sys\nprint('中文进度', flush=True)\nraise SystemExit(0 if sys.argv[1]=='success123' else 7)\n")
        self.runner.start('success123')
        events = self.finish()
        self.assertIn(('log', '中文进度\n'), events)
        self.assertEqual(events[-1], ('done', (0, False)))
        self.assertFalse(self.runner.running)
        self.runner.start('failure123')
        self.assertEqual(self.finish()[-1], ('done', (7, False)))

    def test_stop_saves_progress_and_prevents_parallel_start(self):
        (self.root / 'main.py').write_text("import os,time\nfrom pathlib import Path\np=Path(os.environ['WEREAD_STOP_FILE'])\nprint('ready',flush=True)\nwhile not p.exists(): time.sleep(.02)\nPath('saved.txt').write_text('saved')\nraise SystemExit(130)\n")
        self.runner.start('abcdef123')
        self.assertEqual(self.runner.events.get(timeout=5), ('log', 'ready\n'))
        with self.assertRaises(RuntimeError):
            self.runner.start('another123')
        self.runner.stop()
        self.runner.stop()  # Idempotent.
        self.assertEqual(self.finish()[-1], ('done', (130, True)))
        self.assertEqual((self.root / 'saved.txt').read_text(), 'saved')
        self.assertFalse(self.runner.stop_file.exists())

    def test_launch_failure_is_recoverable(self):
        with patch('gui_runner.subprocess.Popen', side_effect=OSError('launch failed')):
            with self.assertRaises(OSError):
                self.runner.start('abcdef123')
        self.assertFalse(self.runner.running)
        (self.root / 'main.py').write_text("print('ok')\n")
        self.runner.start('abcdef123')
        self.assertEqual(self.finish()[-1], ('done', (0, False)))

    def test_export_only_runs_local_exporter_with_book_id(self):
        (self.root / 'main.py').write_text("raise SystemExit('不应抓取')\n")
        (self.root / 'export_book.py').write_text("import sys\nprint('导出：'+sys.argv[1],flush=True)\n")
        self.runner.start('abcdef123_v2', export_only=True)
        events = self.finish()
        self.assertIn(('log', '导出：abcdef123_v2\n'), events)
        self.assertEqual(events[-1], ('done', (0, False)))

    def test_structured_progress_is_separate_from_logs(self):
        (self.root / 'main.py').write_text(
            "print('@weread-progress {\"done\": 2, \"total\": 5}')\n"
            "print('@weread-progress {\"done\": 8, \"total\": 5}')\n"
            "print('普通日志')\n")
        self.runner.start('abcdef123')
        events = self.finish()
        self.assertIn(('progress', (2, 5)), events)
        self.assertNotIn(('progress', (8, 5)), events)
        self.assertIn(('log', '普通日志\n'), events)


class StopTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_interrupts_long_pause_and_absent_flag_does_not_stop(self):
        with tempfile.TemporaryDirectory() as folder:
            flag = Path(folder) / 'stop'
            with patch.dict(os.environ, WEREAD_STOP_FILE=str(flag)):
                self.assertFalse(stop_requested())
                async def request():
                    await asyncio.sleep(.02)
                    flag.touch()
                job = asyncio.create_task(request())
                await asyncio.wait_for(capture_delay(120), timeout=1)
                await job
                self.assertTrue(stop_requested())
