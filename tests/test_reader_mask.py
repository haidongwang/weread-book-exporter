import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from crawl_weread import clear_reader_mask, open_reader_catalog, PlaywrightTimeoutError


class ReaderMaskTests(unittest.IsolatedAsyncioTestCase):
    def page(self):
        page = MagicMock()
        rows, masks = MagicMock(), MagicMock()
        page.locator.side_effect = lambda selector: rows if selector == '.readerCatalog_list_item' else masks
        page.keyboard.press = AsyncMock()
        page.click = AsyncMock()
        rows.first.is_visible = AsyncMock(return_value=False)
        rows.first.wait_for = AsyncMock()
        masks.count = AsyncMock(return_value=0)
        masks.last.click = AsyncMock()
        masks.wait_for = AsyncMock()
        return page, rows, masks

    async def test_orphan_mask_without_catalog_rows_is_dismissed(self):
        page, rows, masks = self.page()
        masks.count.side_effect = [1, 1]
        await clear_reader_mask(page)
        page.keyboard.press.assert_awaited_once_with('Escape')
        masks.last.click.assert_awaited_once()
        masks.wait_for.assert_awaited_once_with(state='hidden', timeout=5000)

    async def test_visible_catalog_is_not_toggled_closed(self):
        page, rows, masks = self.page()
        rows.first.is_visible.return_value = True
        await open_reader_catalog(page)
        page.click.assert_not_awaited()

    async def test_overlay_race_retries_normal_click(self):
        page, rows, masks = self.page()
        page.click.side_effect = [PlaywrightTimeoutError('intercepted'), None]
        with patch('crawl_weread.clear_reader_mask', AsyncMock()) as clear:
            await open_reader_catalog(page)
        self.assertEqual(clear.await_count, 2)
        self.assertEqual(page.click.await_count, 2)
        self.assertNotIn('force', page.click.call_args.kwargs)
        rows.first.wait_for.assert_awaited_once_with(state='visible', timeout=8000)

    async def test_persistent_overlay_stops_instead_of_forcing_click(self):
        page, rows, masks = self.page()
        masks.count.return_value = 1
        masks.last.click.side_effect = PlaywrightTimeoutError('blocked')
        with self.assertRaises(PlaywrightTimeoutError):
            await open_reader_catalog(page)
        page.click.assert_not_awaited()
