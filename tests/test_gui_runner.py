import asyncio
import os
from pathlib import Path
import queue
import tempfile
import sys
import time
import unittest
from unittest.mock import patch

from gui_runner import TaskRunner, parse_book_input, read_book_title, parse_article_input
from crawl_weread import capture_delay, stop_requested


class InputTests(unittest.TestCase):
    def test_article_links_keep_query_parameters_and_reject_other_hosts(self):
        url = 'https://mp.weixin.qq.com/s?__biz=abc%3D%3D&mid=123&idx=1&sn=xyz'
        self.assertEqual(parse_article_input(' '+url+' '), url)
        self.assertEqual(parse_article_input('article123'), 'https://weread.qq.com/web/mp/reader/article123')
        for value in ['', 'http://mp.weixin.qq.com/s/abc', 'https://example.com/s/abc',
                      'https://mp.weixin.qq.com.evil.example/s/abc', 'https://mp.weixin.qq.com/',
                      'https://user:password@mp.weixin.qq.com/s/abc']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_article_input(value)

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

    def test_article_task_uses_exporter_and_preserves_complete_url(self):
        (self.root / 'main.py').write_text("raise SystemExit('不应抓取书籍')\n")
        (self.root / 'export_article.py').write_text("import sys\nprint(sys.argv[1],flush=True)\n")
        url = 'https://mp.weixin.qq.com/s?__biz=abc&mid=123&idx=1&sn=xyz'
        self.runner.start_article(url)
        events = self.finish()
        self.assertIn(('log', url+'\n'), events)
        self.assertEqual(events[-1], ('done', (0, False)))

    def test_article_stop_ends_child_without_waiting_for_capture_checkpoint(self):
        (self.root / 'export_article.py').write_text("import time\nprint('ready',flush=True)\ntime.sleep(120)\n")
        self.runner.start_article('https://mp.weixin.qq.com/s/test')
        self.assertEqual(self.runner.events.get(timeout=5), ('log', 'ready\n'))
        with self.assertRaises(RuntimeError):
            self.runner.start('another123')
        self.runner.stop()
        events = self.finish()
        self.assertTrue(events[-1][1][1])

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

    def test_actual_export_path_is_reported_before_task_completion(self):
        target = self.root / '中文 PDF.pdf'
        (self.root / 'export_book.py').write_text(
            "import json,sys\nfrom pathlib import Path\n"
            f"p=Path({str(target)!r})\np.write_bytes(b'%PDF-test')\n"
            "print('@weread-pdf '+json.dumps({'path':str(p)}),flush=True)\n")
        self.runner.start('abcdef123', export_only=True)
        events = self.finish()
        self.assertIn(('pdf', str(target)), events)
        self.assertEqual(events[-1], ('done', (0, False)))

    def test_compression_passes_exact_pdf_path_and_streams_verbose_output(self):
        tool = self.root / 'fake pdfs'
        tool.write_text(f'#!{sys.executable}\nimport json,sys\nprint(json.dumps(sys.argv[1:]),flush=True)\n')
        tool.chmod(0o755)
        target = self.root / '中文 有空格;$(echo test).pdf'
        target.write_bytes(b'%PDF-test')
        profile = self.root / 'resources/pdf-squeezer-maximum.pdfscp'
        profile.parent.mkdir()
        profile.write_bytes(b'test profile')
        with patch('gui_runner.find_pdfs', return_value=str(tool)):
            self.runner.start_compression(target)
        events = self.finish()
        import json
        self.assertEqual(json.loads(events[0][1]), [str(target.resolve()), '--profile', str(profile.resolve()), '--verbose', '--replace'])
        self.assertEqual(events[-1], ('done', (0, False)))

    def test_missing_profile_does_not_launch_or_fall_back(self):
        target = self.root / 'book.pdf'
        target.write_bytes(b'%PDF-test')
        with patch.object(self.runner, '_launch') as launch:
            with self.assertRaisesRegex(RuntimeError, '尚未配置最大压缩方案'):
                self.runner.start_compression(target)
            launch.assert_not_called()

    def test_compression_rejects_a_missing_pdf(self):
        with self.assertRaises(ValueError):
            self.runner.start_compression(self.root / 'missing.pdf')
        self.assertFalse(self.runner.running)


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
