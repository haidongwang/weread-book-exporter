import unittest
from crawl_weread import (insert_catalog_boundary, safe_gap_resume,
                         make_gap_checkpoint, untitled_catalog_slot, verified_front_start)


class UntitledCatalogTests(unittest.TestCase):
    def setUp(self):
        self.catalog = ['扉页', '版权信息', '总序', '文前', '插图', '前言']

    def test_boundary_inside_spread_does_not_move_previous_text(self):
        content = [(False, {'text': '总序最后一段完整的文字', 'cls': 'js'}),
                   (True, {'src': 'intro.jpg'}),
                   (False, {'text': '这是一段没有标题的文前内容', 'cls': 'js'})]
        result = insert_catalog_boundary(content, self.catalog, 2, {3: ('img', 'intro.jpg')})
        self.assertEqual(result[0], content[0])
        self.assertEqual(result[1][1]['text'], '文前')
        self.assertEqual(result[2:], content[1:])

    def test_consecutive_untitled_slots_on_same_side(self):
        content = [(False, {'text': '这是一段没有标题的文前内容', 'cls': 'js'}),
                   (True, {'src': 'illustration.jpg'})]
        result = insert_catalog_boundary(content, self.catalog, 2,
            {3: ('line', content[0][1]['text']), 4: ('img', 'illustration.jpg')})
        self.assertEqual([x['text'] for image, x in result if 'catalog_boundary' in x], ['文前', '插图'])
        self.assertEqual([x for x in result if 'catalog_boundary' not in x[1]], content)

    def test_no_guess_without_verified_anchor_or_when_skipping_slot(self):
        content = [(True, {'src': 'illustration.jpg'})]
        self.assertEqual(insert_catalog_boundary(content, self.catalog, 2, {}), content)
        self.assertEqual(insert_catalog_boundary(content, self.catalog, 2,
                         {4: ('img', 'illustration.jpg')}), content)

    def test_duplicate_image_is_not_a_boundary(self):
        content = [(True, {'src': 'same.jpg'}), (True, {'src': 'same.jpg'})]
        self.assertEqual(insert_catalog_boundary(content, self.catalog, 2,
                         {3: ('img', 'same.jpg')}), content)

    def test_real_heading_before_illustrations_is_respected(self):
        content = [(False, {'text': '文前', 'cls': 'title'}),
                   (True, {'src': 'illustration.jpg'})]
        result = insert_catalog_boundary(content, self.catalog, 2,
                                        {4: ('img', 'illustration.jpg')})
        self.assertEqual(result[1][1]['text'], '插图')

    def test_staged_failure_rewinds_to_first_unsaved_slot(self):
        titles = ['版权信息', '版权申明', '总序']
        checkpoint = make_gap_checkpoint(self.catalog, titles, 4)
        self.assertEqual(safe_gap_resume(checkpoint, self.catalog, titles), (3, 3))
        titles.append('文前')
        checkpoint = make_gap_checkpoint(self.catalog, titles, 4)
        self.assertEqual(safe_gap_resume(checkpoint, self.catalog, titles), (4, 4))

    def test_only_named_front_matter_is_probed(self):
        self.assertTrue(untitled_catalog_slot('插图'))
        self.assertTrue(untitled_catalog_slot('文前'))
        self.assertFalse(untitled_catalog_slot('第一章 插图设计'))
        self.assertFalse(untitled_catalog_slot('身体健康'))

    def test_first_missing_front_matter_replays_possibly_mixed_copyright(self):
        catalog = ['扉页', '版权信息', '文前', '前言']
        checkpoint = make_gap_checkpoint(catalog, ['版权信息'], 2)
        self.assertEqual(safe_gap_resume(checkpoint, catalog, ['版权信息']), (1, 0))
        ordinary = ['扉页', '版权信息', '第一章']
        checkpoint = make_gap_checkpoint(ordinary, ['版权信息'], 2)
        self.assertEqual(safe_gap_resume(checkpoint, ordinary, ['版权信息']), (2, 1))


class CatalogProbeTests(unittest.IsolatedAsyncioTestCase):
    async def probe(self, selected=True, side=0):
        from unittest.mock import AsyncMock, MagicMock, patch
        from crawl_weread import probe_untitled_catalog_starts
        catalog = ['扉页', '总序', '插图']
        page = MagicMock()
        items = MagicMock()
        page.locator.return_value = items
        items.first.is_visible = AsyncMock(return_value=True)
        items.first.click = AsyncMock()
        items.count = AsyncMock(return_value=len(catalog))
        items.nth.return_value.click = AsyncMock()
        async def row_values(script):
            return ([2] if selected else []) if 'classList' in script else catalog
        items.evaluate_all = AsyncMock(side_effect=row_values)
        items.all_inner_texts = AsyncMock(return_value=['扉页', '总序', '插图\n+书签']
                                        if selected else catalog)
        page.click = AsyncMock()
        image = {'src': 'verified.jpg', 'side': side, 'top': 175, 'left': 20}
        async def evaluate(script):
            return [image] if 'wr_readerImage' in script else []
        page.evaluate = evaluate
        with patch('crawl_weread.close_reader_catalog', AsyncMock()), \
             patch('crawl_weread.wait_stable_chars', AsyncMock(return_value=True)), \
             patch('crawl_weread.ensure_reader_identity', AsyncMock()), \
             patch('crawl_weread.filter_transparent_images', AsyncMock(return_value=[image])):
            return await probe_untitled_catalog_starts(page, catalog, 'book', 'reader')

    async def test_confirmed_toc_selection_supplies_image_anchor(self):
        self.assertEqual(await self.probe(), {2: ('img', 'verified.jpg')})

    async def test_unconfirmed_selection_does_not_supply_anchor(self):
        self.assertEqual(await self.probe(False), {})

    async def test_right_page_image_is_also_probed(self):
        self.assertEqual(await self.probe(side=1), {2: ('img', 'verified.jpg')})


class VerifiedFrontStartTests(unittest.TestCase):
    def test_unquoted_epigraph_after_copyright_matches_during_capture(self):
        def row(text): return (False, {'text': text, 'cls': 'js'})
        quote = row('断亲不是冷漠，而是拒绝被无谓羁绊拖累的勇气')
        legal = [row('书名：断亲'), row('作者：胡小武'), row('版权所有·侵权必究')]
        anchor = verified_front_start(legal + [quote])
        self.assertEqual(anchor, ('line', quote[1]['text']))
        catalog = ['扉页', '版权信息', '文前', '前言']
        result = insert_catalog_boundary(legal + [quote], catalog, 1, {2: anchor})
        self.assertEqual(result[:-2], legal)
        self.assertEqual(result[-2][1]['text'], '文前')
        self.assertEqual(result[-1], quote)

    def test_legal_or_incomplete_copyright_cannot_supply_anchor(self):
        def row(text): return (False, {'text': text, 'cls': 'js'})
        legal = [row('书名：断亲'), row('作者：胡小武')]
        self.assertIsNone(verified_front_start(legal + [row('一段尚未确认归属的文字')]))
        self.assertIsNone(verified_front_start(legal + [row('版权所有·侵权必究'), row('特别说明：未经授权不得转载')]))


class CatalogPanelTests(unittest.IsolatedAsyncioTestCase):
    async def test_mask_closes_panel_when_escape_does_not(self):
        from unittest.mock import AsyncMock, MagicMock
        from crawl_weread import close_reader_catalog
        page = MagicMock()
        first = MagicMock()
        mask = MagicMock()
        first.is_visible = AsyncMock(side_effect=[True, True])
        first.wait_for = AsyncMock()
        mask.click = AsyncMock()
        page.locator.side_effect = lambda selector: MagicMock(first=first) if selector == '.readerCatalog_list_item' else MagicMock(last=mask)
        page.keyboard.press = AsyncMock()
        await close_reader_catalog(page)
        page.keyboard.press.assert_awaited_once_with('Escape')
        mask.click.assert_awaited_once()
        first.wait_for.assert_awaited_once_with(state='hidden', timeout=3000)

    async def test_titles_use_title_nodes_not_bookmark_labels(self):
        from unittest.mock import AsyncMock, MagicMock
        from crawl_weread import catalog_row_titles
        items = MagicMock()
        items.evaluate_all = AsyncMock(return_value=['版权信息', '插图'])
        self.assertEqual(await catalog_row_titles(items), ['版权信息', '插图'])
        self.assertIn('readerCatalog_list_item_title_text', items.evaluate_all.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
