import json
import os
from pathlib import Path
import tempfile
import unittest

from crawl_weread import (plan_resume, advance_catalog, ResumeCapture,
                         restore_chapter_snapshots, save_crawl_state)


class ResumePlanTests(unittest.TestCase):
    def test_split_catalog_heading_and_internal_subsections(self):
        catalog = ['扉页', '版权信息', '18 李斯：法家', '19 秦武王：举鼎', '20 后章']
        titles = ['版权信息', '18', '李斯：法家', '1 开始', '19', '秦武王：举鼎',
                  '1 战国第一', '5 鲁莽少年']
        self.assertEqual(plan_resume(catalog, titles), (3, 4))

    def test_last_catalog_entry_must_be_replayed_not_marked_complete(self):
        self.assertEqual(plan_resume(['版权信息', '后记'], ['版权信息', '后记']), (1, 1))

    def test_reject_ambiguous_or_unknown_catalog(self):
        with self.assertRaises(ValueError):
            plan_resume(['一', '一'], ['一'])
        with self.assertRaises(ValueError):
            plan_resume(['第一章 投资', '第二章 套利'], ['1', '套利'])

    def test_repeated_numbered_sections_resume_inside_unique_article(self):
        catalog = ['扉页', '版权信息', '第一篇', '01', '02', '第二篇', '01', '02', '第三篇', '01']
        titles = ['版权信息', '第一篇', '作者甲 著', '01', '02', '第二篇', '作者乙 著', '01', '02']
        self.assertEqual(plan_resume(catalog, titles), (7, 8))

    def test_duplicates_elsewhere_do_not_block_unique_resume_heading(self):
        self.assertEqual(plan_resume(['版权信息', '第一篇', '01', '第二篇', '01'],
                                     ['版权信息', '第一篇']), (1, 1))

    def test_repeated_title_inside_same_scope_is_still_ambiguous(self):
        with self.assertRaisesRegex(ValueError, '歧义'):
            plan_resume(['版权信息', '文章', '01', '01', '下一篇'], ['版权信息', '文章', '01'])

    def test_missing_enclosing_article_does_not_guess_numbered_resume(self):
        with self.assertRaises(ValueError):
            plan_resume(['版权信息', '第一篇', '01', '第二篇', '01'], ['版权信息', '01'])

    def test_sequential_split_heading_advances_catalog(self):
        catalog = ['19 秦武王：举鼎', '20 新人物：故事']
        self.assertEqual(advance_catalog(catalog, 0, '新人物：故事', 'title', '20'), 1)
        self.assertEqual(advance_catalog(catalog, 0, '新人物：故事', 'js', '20'), 0)
        self.assertEqual(advance_catalog(catalog, 0, '无关标题', 'title', '20'), 0)


class ResumeStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / 'chapters').mkdir()
        (self.root / 'raw').mkdir()
        for i, title in enumerate(['前章', '旧断点'], 1):
            (self.root / 'chapters' / f'{i:04d}.md').write_text(f'# {title}\n\n旧内容\n')
            (self.root / 'raw' / f'chap_{i:04d}.json').write_text(json.dumps(
                {'title': title, 'images': [], 'text_len': 3}))
        save_crawl_state(str(self.root), {'saved_chapter_count': 2, 'completed': False})

    def tearDown(self):
        self.temp.cleanup()

    def snapshot(self):
        return {str(p.relative_to(self.root)): p.read_bytes()
                for p in self.root.rglob('*') if p.is_file()}

    def test_failed_replay_leaves_old_content_and_checkpoint_untouched(self):
        before = self.snapshot()
        capture = ResumeCapture(str(self.root), 1)
        Path(capture.md_dir, '0002.md').write_text('尚未达到旧断点')
        capture.close()
        self.assertEqual(before, self.snapshot())

    def test_publish_and_exact_recovery_do_not_duplicate_old_raw_pages(self):
        capture = ResumeCapture(str(self.root), 1)
        body = '# 重抓章节\n\n完整的新正文\n'
        Path(capture.md_dir, '0002.md').write_text(body)
        Path(capture.raw_dir, 'chap_0002.json').write_text(json.dumps(
            {'title': '重抓章节', 'images': [], 'text_len': 9, 'markdown': body}))
        save_crawl_state(capture.root, {'saved_chapter_count': 2, 'completed': False})
        # A stale surplus tail must disappear only after the replacement is ready.
        (self.root / 'chapters' / '0003.md').write_text('旧尾部')
        (self.root / 'raw' / 'chap_0003.json').write_text('{}')
        capture.publish()
        self.assertFalse((self.root / 'chapters' / '0003.md').exists())
        self.assertFalse((self.root / 'raw' / 'chap_0003.json').exists())
        # Overlapping page captures must never be used to rebuild this snapshot.
        (self.root / 'raw' / 'page_0000.json').write_text('{"lines":["重复文字"]}')
        for f in (self.root / 'chapters').glob('*.md'):
            f.unlink()
        self.assertEqual(restore_chapter_snapshots(str(self.root)), 2)
        self.assertEqual((self.root / 'chapters' / '0002.md').read_text(), body)
        self.assertIn('旧内容', (self.root / 'chapters' / '0001.md').read_text())

    def test_incomplete_staging_is_not_published(self):
        before = self.snapshot()
        capture = ResumeCapture(str(self.root), 1)
        save_crawl_state(capture.root, {'saved_chapter_count': 2})
        with self.assertRaises(FileNotFoundError):
            capture.publish()
        capture.close()
        self.assertEqual(before, self.snapshot())


if __name__ == '__main__':
    unittest.main()
