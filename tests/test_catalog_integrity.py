import unittest
from crawl_weread import (catalog_gap, missing_catalog_entries, catalog_anchors,
                         resume_before_missing, make_gap_checkpoint, valid_gap_checkpoint)


class CatalogIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.catalog = ['扉页', '版权信息', '31 监狱', '32 铁尔梅兹边境', '33 疾病']

    def test_empty_catalog_does_not_crash_capture(self):
        self.assertIsNone(catalog_gap([], 0, '标题', 'title'))

    def test_split_heading_jump_is_detected(self):
        self.assertEqual(catalog_gap(self.catalog, 2, '疾病', 'title', '33'), (3, 4))
        self.assertEqual(catalog_gap(self.catalog, 2, '33 疾病', 'title'), (3, 4))

    def test_expected_heading_or_body_reference_does_not_trigger(self):
        self.assertIsNone(catalog_gap(self.catalog, 2, '铁尔梅兹边境', 'title', '32'))
        self.assertIsNone(catalog_gap(self.catalog, 2, '33 疾病', 'js'))
        self.assertIsNone(catalog_gap(self.catalog, 2, '前往33疾病的故事', 'title'))
        self.assertIsNone(catalog_gap(self.catalog, 2, '31 监狱', 'title'))

    def test_last_entry_does_not_mean_all_entries_are_present(self):
        self.assertEqual(missing_catalog_entries(self.catalog,
            ['版权信息', '31', '监狱', '33', '疾病']), [3])
        self.assertEqual(missing_catalog_entries(self.catalog,
            ['版权信息', '31 监狱', '32 铁尔梅兹边境', '33 疾病']), [])

    def test_legacy_gap_rewinds_to_preceding_chapter(self):
        self.assertEqual(resume_before_missing(self.catalog,
            ['版权信息', '31', '监狱', '33', '疾病']), (2, 1))

    def test_repeated_catalog_titles_are_counted_in_order(self):
        catalog = ['扉页', '版权信息', '一', '二', '一', '二']
        self.assertEqual(missing_catalog_entries(catalog, ['版权信息', '一', '二', '一']), [5])
        self.assertEqual(missing_catalog_entries(catalog, ['版权信息', '一', '二', '一', '二']), [])

    def test_footnotes_and_split_headings_do_not_look_missing(self):
        catalog = ['版权信息', '01 名称', '股东大会问答摘要']
        self.assertEqual(missing_catalog_entries(catalog,
            ['版权信息', '01', '名称', '小节', '股东大会问[1]答摘要']), [])

    def test_checkpoint_targets_missing_entry_without_losing_old_tail(self):
        titles = ['版权信息', '31', '监狱', '33', '疾病']
        checkpoint = make_gap_checkpoint(self.catalog, titles, 3)
        self.assertEqual(checkpoint['keep_count'], 3)
        self.assertEqual(checkpoint['catalog_index'], 3)
        self.assertTrue(valid_gap_checkpoint(checkpoint, self.catalog, titles))
        self.assertFalse(valid_gap_checkpoint(checkpoint, self.catalog, ['版权信息']))
        changed = list(self.catalog)
        changed[3] = '32 变更后的目录'
        self.assertFalse(valid_gap_checkpoint(checkpoint, changed, titles))

    def test_partial_new_capture_checkpoint_keeps_all_safe_records(self):
        titles = ['版权信息', '31', '监狱', '1 小节']
        checkpoint = make_gap_checkpoint(self.catalog, titles, 3)
        self.assertEqual(checkpoint['keep_count'], len(titles))
        self.assertTrue(valid_gap_checkpoint(checkpoint, self.catalog, titles))


if __name__ == '__main__':
    unittest.main()
