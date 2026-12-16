import asyncio
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock, AsyncMock

from PIL import Image

from image_assets import download_images, require_complete_images, REPORT_NAME
from export_book import build_pdf, print_pdf_page


def png():
    output = io.BytesIO()
    Image.new('RGB', (8, 8), 'white').save(output, format='PNG')
    return output.getvalue()


class ImageAssetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'images').mkdir()
        (self.root / 'chapters').mkdir()
        (self.root / 'raw').mkdir()
        self.text = '# 第一章\n\n![图](images/one.png)\n'
        (self.root / 'chapters/0001.md').write_text(self.text)
        (self.root / 'raw/chap_0001.json').write_text(json.dumps({
            'images': [{'name': 'one.png', 'src': 'https://example.com/one.png'}]}))

    def tearDown(self):
        self.temp.cleanup()

    @patch('image_assets.time.sleep')
    @patch('image_assets.urllib.request.urlopen')
    def test_transient_errors_retry_then_install_valid_image(self, open_url, sleep):
        open_url.side_effect = [TimeoutError('timeout'), OSError('offline'), io.BytesIO(png())]
        report = download_images(self.root)
        self.assertEqual(open_url.call_count, 3)
        self.assertEqual(report['ready'], 1)
        self.assertEqual(report['failures'], [])
        require_complete_images(self.root, [self.text])
        self.assertEqual(list((self.root / 'images').iterdir()), [self.root / 'images/one.png'])

    @patch('image_assets.time.sleep')
    @patch('image_assets.urllib.request.urlopen', side_effect=TimeoutError('network timeout'))
    def test_failure_is_persisted_and_successful_retry_clears_it(self, open_url, sleep):
        report = download_images(self.root)
        failure = report['failures'][0]
        self.assertEqual(failure['attempts'], 3)
        self.assertEqual(failure['chapters'], ['chapters/0001.md'])
        self.assertEqual(failure['url'], 'https://example.com/one.png')
        self.assertIn('network timeout', failure['error'])
        self.assertEqual(json.loads((self.root / REPORT_NAME).read_text())['failed_count'], 1)
        with self.assertRaisesRegex(RuntimeError, '未生成 PDF'):
            require_complete_images(self.root, [self.text])
        self.assertEqual(json.loads((self.root / REPORT_NAME).read_text())['failures'][0]['attempts'], 3)
        open_url.side_effect = None
        open_url.return_value = io.BytesIO(png())
        self.assertEqual(download_images(self.root)['failed_count'], 0)
        self.assertEqual(json.loads((self.root / REPORT_NAME).read_text())['failures'], [])

    @patch('image_assets.urllib.request.urlopen')
    def test_valid_small_images_are_reused_without_network(self, open_url):
        (self.root / 'images/one.png').write_bytes(png())
        self.assertLess((self.root / 'images/one.png').stat().st_size, 500)
        self.assertEqual(download_images(self.root)['ready'], 1)
        open_url.assert_not_called()

    @patch('image_assets.time.sleep')
    @patch('image_assets.urllib.request.urlopen')
    def test_html_response_is_not_saved_as_an_image(self, open_url, sleep):
        open_url.side_effect = lambda *a, **kw: io.BytesIO(b'<html>server error</html>')
        self.assertEqual(download_images(self.root)['failed_count'], 1)
        self.assertFalse((self.root / 'images/one.png').exists())
        self.assertFalse(list((self.root / 'images').glob('tmp*')))

    def test_manual_image_without_raw_url_is_validated(self):
        (self.root / 'raw/chap_0001.json').unlink()
        report = download_images(self.root)
        self.assertEqual(report['failures'][0]['attempts'], 0)
        (self.root / 'images/one.png').write_bytes(png())
        require_complete_images(self.root, [self.text])
        self.assertEqual(json.loads((self.root / REPORT_NAME).read_text())['failed_count'], 0)

    @patch('image_assets.urllib.request.urlopen')
    def test_stop_prevents_new_downloads(self, open_url):
        self.assertEqual(download_images(self.root, should_stop=lambda: True)['failed_count'], 1)
        open_url.assert_not_called()

    def test_pdf_preflight_blocks_corrupt_image_before_touching_existing_pdf(self):
        (self.root / 'images/one.png').write_bytes(b'broken')
        (self.root / 'output').mkdir()
        pdf = self.root / 'output/测试.pdf'
        pdf.write_bytes(b'previous PDF')
        with patch('export_book.BASE', str(self.root)), patch('export_book.launch_browser_headless') as launch:
            with self.assertRaisesRegex(RuntimeError, '图片缺失或损坏'):
                asyncio.run(build_pdf('test', str(self.root), '测试', '', '', [self.text], False))
            launch.assert_not_called()
        self.assertEqual(pdf.read_bytes(), b'previous PDF')

    @patch('image_assets.urllib.request.urlopen')
    def test_removed_image_references_do_not_trigger_stale_downloads(self, open_url):
        (self.root / 'chapters/0001.md').write_text('# 第一章\n\n已手动删除该图片。\n')
        report = download_images(self.root)
        self.assertEqual(report['total'], 0)
        open_url.assert_not_called()

    def test_interruption_leaves_completed_text_reusable(self):
        import crawl_weread
        (self.root / '_state.json').write_text(json.dumps({'completed': True}))
        with patch('image_assets.download_images', side_effect=RuntimeError('模拟中断')):
            with self.assertRaises(RuntimeError):
                crawl_weread.download_all_images(str(self.root / 'raw'), str(self.root / 'images'))
        state = json.loads((self.root / '_state.json').read_text())
        self.assertFalse(state['completed'])
        self.assertTrue(state['text_completed'])

    def test_failed_browser_image_decode_prevents_printing(self):
        browser = Mock()
        page = Mock()
        browser.new_page = AsyncMock(return_value=page)
        page.goto = AsyncMock()
        page.evaluate = AsyncMock()
        page.locator.return_value.evaluate_all = AsyncMock(return_value=['one.png'])
        page.pdf = AsyncMock()
        page.close = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, '图片渲染失败'):
            asyncio.run(print_pdf_page(browser, self.root / 'source.html', self.root / 'output.pdf'))
        page.pdf.assert_not_called()
        page.close.assert_awaited_once()


class ImageResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_text_retries_images_without_launching_capture(self):
        import crawl_weread
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            root = base / 'output/testbook_v2'
            (root / 'chapters').mkdir(parents=True)
            (root / 'raw').mkdir()
            (root / 'chapters/0001.md').write_text('# 第一章\n\n![图](images/one.png)\n')
            (root / '_catalog.json').write_text(json.dumps(['扉页', '第一章']))
            (root / '_state.json').write_text(json.dumps({'completed': True, 'saved_chapter_count': 1}))
            (root / 'raw/chap_0001.json').write_text(json.dumps({'images': [
                {'name': 'one.png', 'src': 'https://example.com/one.png'}]}))
            with patch.object(crawl_weread, 'BASE', str(base)), \
                 patch.object(crawl_weread, 'USER_DATA_DIR', str(base / 'browser')), \
                 patch.object(crawl_weread, 'async_playwright', side_effect=AssertionError('不应重抓正文')), \
                 patch.object(crawl_weread, 'stop_requested', return_value=False), \
                 patch('image_assets.time.sleep'), \
                 patch('image_assets.urllib.request.urlopen', side_effect=TimeoutError('offline')) as open_url:
                self.assertFalse(await crawl_weread.main('testbook'))
                state = json.loads((root / '_state.json').read_text())
                self.assertTrue(state['text_completed'])
                self.assertFalse(state['completed'])
                self.assertEqual(state['image_failure_count'], 1)
                open_url.side_effect = None
                open_url.return_value = io.BytesIO(png())
                self.assertTrue(await crawl_weread.main('testbook'))
                state = json.loads((root / '_state.json').read_text())
                self.assertTrue(state['completed'])
                self.assertTrue(state['images_completed'])
                self.assertEqual(state['stop_reason'], '')
