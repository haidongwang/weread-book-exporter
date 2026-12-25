import unittest
from crawl_weread import image_only_front_starts, semantic_front_matter_line


def line(text):
    return {'type': 'line', 'cls': 'js', 'text': text}


class FrontMatterTests(unittest.TestCase):
    def setUp(self):
        self.legal = [line('书名：本想出国领低保'), line('作者：没用的知识点'),
                      line('版权所有·侵权必究')]
        self.quote = [line('“人是一个谜。这个谜需要被解开；即使你花上一生去解它，也不'),
                      line('要说你浪费了时间。我致力于这个谜，因为我想成为一个人。”'),
                      line('——陀思妥耶夫斯基')]

    def test_same_spread_without_geometry(self):
        rows = self.legal + self.quote
        self.assertIs(semantic_front_matter_line(rows, [], '文前'), self.quote[0])

    def test_image_only_front_after_completed_copyright(self):
        copyright_blocks = [dict(row, type='line') for row in self.legal]
        plate = (True, {'top': 186, 'bottom': 718})
        self.assertTrue(image_only_front_starts([plate], copyright_blocks, '文前'))
        self.assertFalse(image_only_front_starts([plate], copyright_blocks[:-1], '文前'))
        self.assertFalse(image_only_front_starts([plate], copyright_blocks, '自序'))
        self.assertFalse(image_only_front_starts(
            [(True, {'top': 186, 'bottom': 240})], copyright_blocks, '文前'))
        self.assertFalse(image_only_front_starts(
            [plate, (False, self.quote[0])], copyright_blocks, '文前'))

    def test_copyright_in_previous_spread(self):
        self.assertIs(semantic_front_matter_line(self.quote, self.legal, '文前'), self.quote[0])

    def test_no_inferred_front_section_if_catalog_does_not_have_one(self):
        self.assertIsNone(semantic_front_matter_line(self.legal + self.quote, [], '第一章 正文'))

    def test_legal_note_and_its_quote_are_not_front_matter(self):
        rows = self.legal + [line('特别说明：以下声明适用于全书'), line('“书中案例为改编。”')]
        self.assertIsNone(semantic_front_matter_line(rows, [], '文前'))

    def test_require_copyright_end_and_metadata(self):
        self.assertIsNone(semantic_front_matter_line(self.quote, [], '文前'))
        self.assertIsNone(semantic_front_matter_line(self.legal[:2] + self.quote, [], '文前'))

    def test_unquoted_introduction_requires_short_text_and_attribution(self):
        quote = line('我最怕更多的人还没走到穷途末路时，却先选择了放弃。')
        attribution = line('——血液科医生')
        self.assertIs(semantic_front_matter_line(
            self.legal + [quote, attribution], [], '引言'), quote)
        self.assertIsNone(semantic_front_matter_line(self.legal + [quote], [], '引言'))
        self.assertIsNone(semantic_front_matter_line(
            self.legal + [quote, attribution], [], '第一章'))
        self.assertIsNone(semantic_front_matter_line(
            self.legal + [line('特别说明：病例由真实经历改编'), attribution], [], '引言'))
        self.assertIsNone(semantic_front_matter_line(
            self.legal + [line('长段正文' * 50), attribution], [], '引言'))

    def test_dedication_but_not_plain_legal_text(self):
        dedication = line('献给我的母亲')
        self.assertIs(semantic_front_matter_line(self.legal + [dedication], [], '献词'), dedication)
        self.assertIsNone(semantic_front_matter_line(self.legal + [line('保留所有权利')], [], '文前'))

    def test_short_unsigned_lead_requires_explicit_article_byline(self):
        lead = [line('一个两次患癌、处在生命末期的35岁女人“柱子哥”，与她不懈的'), line('战斗。')]
        for byline in ['文|谢梦遥', '文｜谢梦遥', '撰文／谢梦遥', '摄影：尹夕远']:
            with self.subTest(byline=byline):
                self.assertIs(semantic_front_matter_line(self.legal + lead + [line(byline)], [], '文前'), lead[0])
        self.assertIsNone(semantic_front_matter_line(self.legal + lead, [], '文前'))
        self.assertIsNone(semantic_front_matter_line(self.legal + lead + [line('文|谢梦遥')], [], '第一章'))

    def test_legal_image_notice_and_long_body_are_not_signed_leads(self):
        self.assertIsNone(semantic_front_matter_line(self.legal + [line('图片版权归原作者所有'), line('图|某某')], [], '文前'))
        self.assertIsNone(semantic_front_matter_line(self.legal + [line('长篇正文' * 50), line('文|谢梦遥')], [], '文前'))
        self.assertIsNone(semantic_front_matter_line([line('一段导语'), line('文|谢梦遥')], [], '文前'))

    def test_unsigned_reading_invitation_only_for_expected_front_page(self):
        lead = line('翻开这本书，找到那根撬动你生活的“经济学杠杆”。')
        self.assertIs(semantic_front_matter_line(self.legal + [lead], [], '文前'), lead)
        for title in ['前言', '第一章', '版权信息']:
            self.assertIsNone(semantic_front_matter_line(self.legal + [lead], [], title))
        self.assertIsNone(semantic_front_matter_line([lead], [], '文前'))
        self.assertIsNone(semantic_front_matter_line(self.legal[:2] + [lead], [], '文前'))
        self.assertIsNone(semantic_front_matter_line(
            self.legal + [line('特别说明：翻开这本书，代表您同意相关声明。')], [], '文前'))
        self.assertIsNone(semantic_front_matter_line(
            self.legal + [line('这是一段没有署名的普通正文。')], [], '文前'))
        self.assertIsNone(semantic_front_matter_line(
            self.legal + [line('翻开这本书，' + '普通正文' * 30 + '。')], [], '文前'))


if __name__ == '__main__':
    unittest.main()
