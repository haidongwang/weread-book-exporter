"""Select the largest usable image among known WeRead cover variants."""
from io import BytesIO
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from PIL import Image

_COVER_HOSTS = {"cdn.weread.qq.com", "rescdn.qqmail.com", "wfqqreader-1252317822.image.myqcloud.com"}
_MAX_BYTES = 10 * 1024 * 1024


def larger_cover_urls(url):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in _COVER_HOSTS or not parts.path.startswith("/weread/cover/"):
        return []
    parent, _, filename = parts.path.rpartition("/")
    match = re.fullmatch(r"(s|t[1-9])_(.+\.jpe?g)", filename, re.I)
    if not match:
        return []
    prefix, suffix = match.groups()
    level = int(prefix[1:]) if prefix.lower().startswith("t") else 0
    return [parts._replace(path=f"{parent}/t{size}_{suffix}").geturl()
            for size in range(9, max(5, level), -1)]


def _image_area(image):
    image.load()
    return image.width * image.height


def save_best_cover(url, path, *, upgrade_only=False):
    """Return the saved URL and dimensions, or None when no image was saved."""
    path = Path(path)
    urls = larger_cover_urls(url)
    best_area = 0
    if upgrade_only:
        if not urls:
            return None
        try:
            with Image.open(path) as current:
                best_area = _image_area(current)
        except (OSError, ValueError):
            return None
    else:
        urls.append(url)

    best = None
    for candidate in urls:
        try:
            request = Request(candidate, headers={"Referer": "https://weread.qq.com/", "User-Agent": "Mozilla/5.0"})
            with urlopen(request, timeout=5) as response:
                data = response.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                continue
            with Image.open(BytesIO(data)) as image:
                area = _image_area(image)
                if area > best_area:
                    if image.format != "JPEG":
                        jpeg = BytesIO()
                        image.convert("RGB").save(jpeg, "JPEG", quality=95)
                        data = jpeg.getvalue()
                    best = (candidate, image.size, data)
                    best_area = area
        except (OSError, ValueError, Image.DecompressionBombError):
            continue

    if best is None:
        return None
    selected, dimensions, data = best
    temporary = path.with_suffix(".jpg.tmp")
    temporary.write_bytes(data)
    temporary.replace(path)
    return selected, dimensions
