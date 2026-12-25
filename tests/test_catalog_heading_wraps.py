import unittest
from crawl_weread import (combine_catalog_heading_lines, advance_catalog, catalog_gap,
                         safe_gap_resume, make_gap_checkpoint)

TITLE = '第一章 可以使用百年的身体——事实上，每个人的一生都能自行走路'
PARTS = ['第一章', '可以使用百年的身体', '——事实上，每个人的一生都能自行', '走路']


class CatalogHeadingWrapTests(unittest.TestCase):
    def setUp(self):
        self.catalog = ['扉页', '总序', '文前', '插图', '前言', TITLE, '人为什么会丧失行走能力？']
        self.rows = [dict(text=t, cls='title', viewport_y=200 + 40*i) for i,t in enumerate(PARTS)]

    def test_four_rows_match_exact_next_catalog_title(self):
        result = combine_catalog_heading_lines(self.rows, self.catalog, 4)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['text'], TITLE)
        self.assertEqual(result[0]['viewport_y'], 200)
        self.assertEqual(advance_catalog(self.catalog, 4, result[0]['text'], 'title'), 5)
        self.assertIsNone(catalog_gap(self.catalog, 5, self.catalog[6], 'title'))

    def test_resume_current_title_is_also_combined(self):
        self.assertEqual(combine_catalog_heading_lines(self.rows, self.catalog, 5)[0]['text'], TITLE)

    def test_reader_and_catalog_ellipsis_match_in_split_heading(self):
        catalog = ['42 上一章', '43 “春桥同志说⋯⋯”', '44 边城的欢乐']
        reader_title = '“春桥同志说……”'
        index = advance_catalog(catalog, 0, reader_title, 'title', '43')
        self.assertEqual(index, 1)
        self.assertIsNone(catalog_gap(catalog, index, '边城的欢乐', 'title', '44'))

    def test_body_or_unrelated_title_is_never_swallowed(self):
        rows = [self.rows[0], dict(text=PARTS[1], cls='js'), *self.rows[2:]]
        self.assertEqual(combine_catalog_heading_lines(rows, self.catalog, 4), rows)
        rows = [dict(text='另一个标题', cls='title'), *self.rows]
        self.assertEqual(combine_catalog_heading_lines(rows, self.catalog, 4)[0], rows[0])

    def test_incomplete_heading_keeps_all_original_rows(self):
        self.assertEqual(combine_catalog_heading_lines(self.rows[:-1], self.catalog, 4), self.rows[:-1])

    def test_failed_fragment_files_are_replayed(self):
        titles = ['总序', '文前', '插图', '前言', *PARTS[:-1]]
        checkpoint = dict(catalog_index=5, keep_count=7)
        self.assertEqual(safe_gap_resume(checkpoint, self.catalog, titles), (5, 4))
        self.assertEqual(make_gap_checkpoint(self.catalog, titles, 5)['keep_count'], 4)


if __name__ == '__main__':
    unittest.main()
