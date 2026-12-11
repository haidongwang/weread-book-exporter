import unittest
from playwright.async_api import async_playwright
from export_book import launch_browser_headless
from online_book_to_pdf import (EXTRACT_CONTENT_JS, http_url, validate_content,
                                extract_stable_content, prepare_blocks, select_language)
from export_book import md_to_html_simple


class OnlineBookTests(unittest.IsolatedAsyncioTestCase):
    async def test_extract_semantics_without_site_navigation_or_active_html(self):
        async with async_playwright() as p:
            browser = await launch_browser_headless(p)
            try:
                page = await browser.new_page()
                await page.set_content('''<main><h1>第一章</h1><nav>目录导航</nav><article><div>面包屑</div>
                <article class="prose"><p>中文<strong>重点</strong><em>斜体</em>正文。</p>
                <blockquote><p>独立引用。</p></blockquote><h2>小标题</h2>
                <ol start="3"><li>第三项</li><li>第四项</li></ol>
                <table><tr><td>左列</td><td>右列</td></tr></table>
                <p><a href="javascript:alert(1)">链接文字</a></p>
                <aside>侧栏广告</aside><p hidden>隐藏内容</p>
                <script type="application/json">{"ignored":true}</script></article></article></main>''')
                result = await page.evaluate(EXTRACT_CONTENT_JS, {'selector':'.prose, article'})
                validate_content(result)
                markup = '\n'.join(b['html'] for b in result['blocks'])
                self.assertIn('<strong>重点</strong>', markup)
                self.assertIn('<em>斜体</em>', markup)
                self.assertIn('3. 第三项', markup)
                self.assertIn('4. 第四项', markup)
                self.assertIn('<table', markup)
                self.assertIn('subsection-title', markup)
                self.assertIn('链接文字', markup)
                for unwanted in ['javascript:', '<script', '侧栏广告', '目录导航', '隐藏内容', '面包屑']:
                    self.assertNotIn(unwanted, markup)
                with self.assertRaises(Exception):
                    await page.evaluate(EXTRACT_CONTENT_JS, {'selector':'.missing'})
            finally:
                await browser.close()


    async def test_nested_list_inline_numbers_code_and_literal_table_stars(self):
        async with async_playwright() as p:
            browser=await launch_browser_headless(p)
            try:
                page=await browser.new_page()
                await page.set_content('''<article class="prose"><ol start="3">
                  <li><!-- framework marker -->检查数字是否小于等于 <code>1</code>。<ul><li>是：结束。</li></ul>然后继续。</li>
                  <li><figure><figcaption>Python</figcaption><pre><code>def f(x):
    y = x * 2

    return "**literal**"</code></pre></figure></li>
                  <li value="8"><p>自定义编号。</p><ul><li>嵌套项。</li></ul></li>
                </ol><table><tr><td>Instagram***</td><td>Foursquare***</td></tr></table></article>''')
                data=await page.evaluate(EXTRACT_CONTENT_JS, {'selector':'.prose, article'})
                validate_content(data)
                first=data['blocks'][0]
                self.assertEqual(first['text'],'检查数字是否小于等于 1。')
                self.assertIn('3. 检查数字是否小于等于 <code>1</code>。',first['html'])
                self.assertTrue(any('8. 自定义编号' in b['html'] for b in data['blocks']))
                code=next(b for b in data['blocks'] if b.get('kind')=='code')
                self.assertIn('<br/><br/>',code['html'])
                self.assertNotIn('\n',code['html'])
                blocks=prepare_blocks(data['blocks'])
                rendered=md_to_html_simple('\n\n'.join(b['html'] for b in blocks),'')
                await page.set_content(rendered)
                self.assertEqual(await page.locator('td').all_text_contents(),['Instagram***','Foursquare***'])
                code_text=await page.locator('div[style*="monospace"]').inner_text()
                self.assertIn('    y = x * 2\n\n    return "**literal**"',code_text)
                self.assertEqual(await page.locator('figcaption').count(),0)
            finally:
                await browser.close()

    async def test_late_content_is_waited_for_and_busy_page_fails(self):
        async with async_playwright() as p:
            browser=await launch_browser_headless(p)
            try:
                page=await browser.new_page()
                await page.set_content('''<article class="prose"><p>开头</p></article>
                  <script>setTimeout(()=>document.querySelector('article').insertAdjacentHTML('beforeend','<p>延迟正文</p>'),700)</script>''')
                result=await extract_stable_content(page,'.prose',5000,stable_seconds=1)
                self.assertEqual([b['text'] for b in result['blocks']],['开头','延迟正文'])
                await page.evaluate("setInterval(()=>document.querySelector('article p').textContent=String(Date.now()),100)")
                with self.assertRaisesRegex(RuntimeError,'正文持续变化'):
                    await extract_stable_content(page,'.prose',700,stable_seconds=1)
            finally:
                await browser.close()

    def test_coverage_failure_and_separate_languages(self):
        with self.assertRaisesRegex(ValueError,'不完整'):
            validate_content({'sourceText':'正文还有尾段','blocks':[{'text':'正文'}]})
        links=[{'url':'https://example.org/book/zh-00'}, {'url':'https://example.org/book/en-00'}]
        self.assertEqual(select_language(links,'auto','中文书'),links[:1])
        self.assertEqual(select_language(links,'en','中文书'),links[1:])
        self.assertEqual(select_language(links,'all','中文书'),links)
        with self.assertRaisesRegex(ValueError,'部分条目无标记'):
            select_language(links+[{'url':'https://example.org/book/appendix'}],'auto','中文书')

    def test_only_web_urls(self):
        self.assertEqual(http_url('https://example.org/book'), 'https://example.org/book')
        for url in ['file:///etc/passwd','javascript:alert(1)']:
            with self.assertRaises(ValueError): http_url(url)


if __name__ == '__main__':
    unittest.main()
