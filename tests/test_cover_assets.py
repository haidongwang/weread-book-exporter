from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
from cover_assets import save_best_cover


class CoverSelectionTests(TestCase):
    def test_selects_by_pixels_and_preserves_cover_when_upgrade_fails(self):
        url = 'https://cdn.weread.qq.com/weread/cover/27/t6_example.jpg'

        def jpeg(width, height):
            data = BytesIO()
            Image.new('RGB', (width, height)).save(data, 'JPEG')
            return data.getvalue()

        versions = {'t9_example.jpg': b'not an image',
                    't8_example.jpg': jpeg(428, 616),
                    't7_example.jpg': jpeg(300, 432),
                    't6_example.jpg': jpeg(250, 360)}

        def fetch(request, timeout):
            return BytesIO(versions[request.full_url.rsplit('/', 1)[-1]])

        with TemporaryDirectory() as folder:
            path = Path(folder) / 'cover.jpg'
            path.write_bytes(versions['t6_example.jpg'])
            with patch('cover_assets.urlopen', side_effect=fetch):
                self.assertEqual(save_best_cover(url, path, upgrade_only=True),
                                 (url.replace('t6_', 't8_'), (428, 616)))
            with patch('cover_assets.urlopen', side_effect=OSError('offline')):
                self.assertIsNone(save_best_cover(url, path, upgrade_only=True))
            self.assertEqual(path.read_bytes(), versions['t8_example.jpg'])
