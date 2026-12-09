import unittest
from export_book import render_pdf_chapters


class PdfHeadingHierarchyTests(unittest.TestCase):
    def render(self, titles):
        texts = ['# ' + title + '\n\n测试正文。' for title in titles]
        return render_pdf_chapters(texts, titles, '/unused')

    def test_small_catalog_entries_keep_toc_but_do_not_force_pages(self):
        titles = ['第一章 财富', '第一节 资产', '四 如何积累资产',
                  '1 智力资产', '2 内容资产', '3 微型所有权']
        toc, parts = self.render(titles)
        self.assertEqual(len(toc), 6)
        for i in range(2, 6):
            self.assertIn('class="subsection-title"', parts[i])
            self.assertNotIn('<section class="chapter', parts[i])
            self.assertNotIn('<h1>', parts[i])
            self.assertIn(f'id="chap-{i+1}"', parts[i])
            self.assertIn(f'href="#chap-{i+1}"', toc[i])

    def test_chapters_and_sections_stay_page_level(self):
        _, parts = self.render(['第一章 财富', '第一节 资产', '一 说明', '第二节 时间', '1 提示',
                                '第二章 判断', '1 独立目录项'])
        for i in [0, 1, 3, 5, 6]:
            self.assertIn('<section class="chapter', parts[i])
        self.assertIn('class="subsection-title"', parts[4])

    def test_numbered_stories_without_explicit_section_are_not_demoted(self):
        _, parts = self.render(['版权信息', '01 乡愁', '02 白沙瓦', '一 前言', '二 毕业'])
        self.assertTrue(all('<section class="chapter' in part for part in parts))

    def test_unnumbered_heading_resets_descendant_context(self):
        _, parts = self.render(['第一章 财富', '第一节 资产', '案例一：创作',
                                '附录', '1 独立条目'])
        self.assertIn('class="subsection-title"', parts[2])
        self.assertIn('<section class="chapter', parts[4])

    def test_explicit_phase_container_keeps_short_phases_together(self):
        _, parts = self.render(['第一章 财富', '四大演进阶段',
                                '【第一阶段：认知唤醒】', '【第二阶段：肉身入局】',
                                '附录', '【第三阶段：其他内容】'])
        self.assertIn('class="subsection-title"', parts[2])
        self.assertIn('class="subsection-title"', parts[3])
        self.assertIn('<section class="chapter', parts[5])

    def test_empty_major_chapter_still_has_standalone_title_page(self):
        titles = ['第一章 财富', '第一节 资产', '1 智力资产']
        toc, parts = render_pdf_chapters(
            ['# 第一章 财富\n', '# 第一节 资产\n\n说明。', '# 1 智力资产\n\n内容。'],
            titles, '/unused')
        self.assertIn('heading-only', parts[0])
        self.assertIn('class="subsection-title"', parts[2])
        self.assertEqual(len(toc), 3)


if __name__ == '__main__':
    unittest.main()
