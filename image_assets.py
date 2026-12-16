"""Retry book image downloads and persist reference-based integrity reports."""
from datetime import datetime, timezone
import html
import http.client
import json
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET

from PIL import Image


REPORT_NAME = '_image_failures.json'


def image_error(path):
    try:
        if not path.is_file():
            return '图片文件不存在'
        if path.suffix.lower() == '.svg':
            if ET.parse(path).getroot().tag.rsplit('}', 1)[-1] != 'svg':
                return '不是有效的 SVG 图片'
        else:
            with Image.open(path) as image:
                image.verify()
            with Image.open(path) as image:
                image.load()
        return None
    except (OSError, ValueError, SyntaxError, ET.ParseError, Image.DecompressionBombError) as exc:
        return f'图片损坏或无法读取：{exc}'


def references(root, texts=None):
    result = {}
    if texts is None:
        sources = [(str(f.relative_to(root)), f.read_text(encoding='utf-8'))
                   for folder in ('_head', 'chapters') for f in sorted((root / folder).glob('*.md'))]
    else:
        sources = [(text.splitlines()[0] if text.splitlines() else '未命名章节', text) for text in texts]
    for chapter, text in sources:
        matches = re.findall(r'!\[[^\]]*\]\(images/([^\n)]+)\)', text)
        matches += re.findall(r'<img\b[^>]*\bsrc=["\']images/([^"\']+)', text, re.I)
        for name in matches:
            result.setdefault(html.unescape(name), set()).add(chapter)
    return result


def image_sources(root):
    result = {}
    for source in sorted((root / 'raw').glob('chap_*.json')):
        try:
            for item in json.loads(source.read_text(encoding='utf-8')).get('images', []):
                if item.get('name') and item.get('src'):
                    result[item['name']] = item['src']
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return result


def image_path(root, name):
    path = root / 'images' / name
    if not path.resolve().is_relative_to((root / 'images').resolve()):
        raise ValueError('图片路径超出书籍 images 目录')
    return path


def save_report(root, total, failures):
    report = {'checked_at': datetime.now(timezone.utc).isoformat(), 'total': total,
              'ready': total - len(failures), 'failed_count': len(failures), 'failures': failures}
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=root, delete=False) as output:
        temporary = output.name
        json.dump(report, output, ensure_ascii=False, indent=2)
    try:
        os.replace(temporary, root / REPORT_NAME)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return report


def download_images(root, *, should_stop=lambda: False, attempts=3):
    root = Path(root)
    (root / 'images').mkdir(parents=True, exist_ok=True)
    refs, sources = references(root), image_sources(root)
    failures = []
    for name, chapters in refs.items():
        path = image_path(root, name)
        error = image_error(path)
        used = 0
        if error:
            url = sources.get(name)
            if not url:
                error += '；原始记录中无对应下载地址，需手动补图'
            else:
                for attempt in range(1, attempts + 1):
                    if should_stop():
                        error = '已请求停止，图片尚未准备完成'
                        break
                    used = attempt
                    temporary = None
                    try:
                        request = urllib.request.Request(url, headers={
                            'Referer': 'https://weread.qq.com/', 'User-Agent': 'Mozilla/5.0'})
                        with urllib.request.urlopen(request, timeout=20) as response:
                            data = response.read()
                        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as output:
                            temporary = output.name
                            output.write(data)
                        error = image_error(Path(temporary))
                        if error:
                            raise ValueError(error)
                        os.replace(temporary, path)
                        temporary = None
                        break
                    except (OSError, ValueError, http.client.HTTPException) as exc:
                        error = str(exc)
                        print(f'⚠️ 图片下载失败（{attempt}/{attempts}）：{name}；{error}', flush=True)
                    finally:
                        if temporary and os.path.exists(temporary):
                            os.unlink(temporary)
                    if attempt < attempts:
                        # Short intervals keep the GUI stop request responsive.
                        for _ in range(attempt * 4):
                            if should_stop():
                                break
                            time.sleep(.25)
        if error:
            failures.append({'file': f'images/{name}', 'url': sources.get(name),
                             'chapters': sorted(chapters), 'attempts': used, 'error': error})
    report = save_report(root, len(refs), failures)
    print(f'🖼️ 章节配图就绪: {report["ready"]}/{report["total"]}', flush=True)
    if failures:
        print(f'❌ 仍有 {len(failures)} 张图片未就绪，已记录到 {root / REPORT_NAME}；保留正文，停止 PDF 导出。', flush=True)
    return report


def require_complete_images(root, texts):
    root = Path(root)
    refs, sources = references(root, texts), image_sources(root)
    try:
        old = {row['file']: row for row in json.loads((root / REPORT_NAME).read_text(encoding='utf-8'))['failures']}
    except (OSError, ValueError, KeyError, TypeError):
        old = {}
    failures = []
    for name, chapters in refs.items():
        error = image_error(image_path(root, name))
        if error:
            row = dict(old.get(f'images/{name}', {}))
            row.update(file=f'images/{name}', chapters=sorted(chapters), validation_error=error)
            row.setdefault('url', sources.get(name))
            row.setdefault('attempts', 0)
            row.setdefault('error', error)
            failures.append(row)
    save_report(root, len(refs), failures)
    if failures:
        raise RuntimeError(f'有 {len(failures)} 张正文图片缺失或损坏，未生成 PDF，已有 PDF 保持不变。请先补图；详情见 {root / REPORT_NAME}')
