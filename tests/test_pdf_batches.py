import tempfile
import unittest
from pathlib import Path
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject, NumberObject
from export_book import BATCH_LINK_BASE, merge_pdf_batches, partition_pdf_chapters


def chapter(name, images=0, classes=''):
    return f'<section class="chapter {classes}" id="{name}">' + '<img src="x">' * images + '</section>'


class PdfBatchTests(unittest.TestCase):
    def test_soft_image_limit_does_not_split_chapter(self):
        parts = [chapter('a', 120), chapter('b', 1)]
        self.assertEqual(partition_pdf_chapters(parts), [[parts[0]], [parts[1]]])

    def test_continuations_and_inline_headings_stay_with_parent(self):
        parts = [chapter('a'), chapter('b', classes='heading-followed'),
                 chapter('c', classes='continue-page'), '<div class="subsection-title">small</div>', chapter('d')]
        self.assertEqual(partition_pdf_chapters(parts, max_chapters=1), [parts[:1], parts[1:4], parts[4:]])

    def test_merge_remaps_cross_batch_link_and_keeps_outline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            front = PdfWriter()
            page = front.add_blank_page(300, 400)
            action = DictionaryObject({NameObject('/S'): NameObject('/URI'), NameObject('/URI'): TextStringObject(BATCH_LINK_BASE + 'chap-1')})
            front.add_annotation(0, DictionaryObject({NameObject('/Type'): NameObject('/Annot'), NameObject('/Subtype'): NameObject('/Link'), NameObject('/Rect'): ArrayObject([NumberObject(x) for x in [0, 0, 10, 10]]), NameObject('/A'): action}))
            front.write(root / 'front.pdf')
            body = PdfWriter()
            body.add_blank_page(300, 400)
            body.add_named_destination('/chap-1', 0)
            body.add_outline_item('chapter', 0)
            body.write(root / 'body.pdf')
            merge_pdf_batches([root / 'front.pdf', root / 'body.pdf'], root / 'book.pdf')
            reader = PdfReader(root / 'book.pdf')
            annotation = reader.pages[0]['/Annots'][0].get_object()
            self.assertNotIn('/A', annotation)
            self.assertEqual(annotation['/Dest'][0], reader.pages[1].indirect_reference)
            self.assertEqual(reader.get_destination_page_number(reader.outline[0]), 1)

    def test_missing_target_preserves_existing_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            writer = PdfWriter()
            writer.add_blank_page(300, 400)
            writer.add_annotation(0, DictionaryObject({NameObject('/Subtype'): NameObject('/Link'), NameObject('/Rect'): ArrayObject([NumberObject(x) for x in [0, 0, 10, 10]]), NameObject('/A'): DictionaryObject({NameObject('/S'): NameObject('/URI'), NameObject('/URI'): TextStringObject(BATCH_LINK_BASE + 'missing')})}))
            writer.write(root / 'part.pdf')
            final = root / 'book.pdf'
            final.write_bytes(b'previous output')
            with self.assertRaisesRegex(RuntimeError, 'missing'):
                merge_pdf_batches([root / 'part.pdf'], final)
            self.assertEqual(final.read_bytes(), b'previous output')


if __name__ == '__main__':
    unittest.main()
