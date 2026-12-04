import unittest

from playwright.async_api import async_playwright
from export_book import PDF_MIXED_SCRIPT_SPACING_JS, launch_browser_headless


class PdfSpacingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.browser = await launch_browser_headless(self.playwright)
        self.page = await self.browser.new_page()
        await self.page.set_content('''<style>
          body { font: 16px sans-serif; text-autospace: no-autospace; }
          .cjk-space-before { margin-inline-start: .125em; }
          .cjk-space-after { margin-inline-end: .125em; }
        </style>''')

    async def asyncTearDown(self):
        await self.browser.close()
        await self.playwright.stop()

    async def apply(self, markup):
        await self.page.locator('body').evaluate('(el, html) => el.innerHTML = html', markup)
        before = await self.page.locator('body').text_content()
        count = await self.page.evaluate(PDF_MIXED_SCRIPT_SPACING_JS)
        self.assertEqual(await self.page.locator('body').text_content(), before)
        return count

    async def test_sample_gets_visible_margins_without_inserting_spaces(self):
        count = await self.apply('<p>一家後來為Slack和Shopify打造經典介面的公司。</p>')
        self.assertEqual(count, 4)
        margins = await self.page.locator('[data-cjk-spacing]').first.evaluate('''el => ({
          before: parseFloat(getComputedStyle(el).marginInlineStart),
          after: parseFloat(getComputedStyle(el).marginInlineEnd)
        })''')
        self.assertEqual(margins, {'before': 2, 'after': 2})
        self.assertEqual(await self.page.evaluate(PDF_MIXED_SCRIPT_SPACING_JS), 0)

    async def test_existing_spaces_and_english_are_unchanged(self):
        count = await self.apply('<p>使用 Slack 和 Shopify。Never Enough: From Barista to Billionaire</p>')
        self.assertEqual(count, 0)

    async def test_cross_inline_boundaries_but_not_across_paragraphs(self):
        count = await self.apply('<p>使用<strong>Slack</strong>聊天</p><p>中文</p><p>Shopify</p>')
        self.assertEqual(count, 2)
        self.assertEqual(await self.page.locator('strong .cjk-space-before.cjk-space-after').count(), 1)

    async def test_numbers_decimals_and_captions(self):
        count = await self.apply('<figcaption>圖12與2025年、時薪6.5美元</figcaption>')
        self.assertEqual(count, 6)
        self.assertEqual(await self.page.locator('[data-cjk-spacing]').all_text_contents(), ['12', '2025', '6.5'])


if __name__ == '__main__':
    unittest.main()
