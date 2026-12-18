"""Subprocess controller shared by the desktop UI and its tests (no Tk dependency)."""
from __future__ import annotations

import os
import json
from pathlib import Path
import queue
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import threading
from urllib.parse import urlsplit


def parse_book_input(value: str) -> str:
    value = value.strip()
    if value.startswith(('https://', 'http://')):
        url = urlsplit(value)
        if url.hostname != 'weread.qq.com':
            raise ValueError('请输入微信读书的书籍链接。')
        match = re.fullmatch(r'/(?:web/)?(?:reader|bookDetail)/([A-Za-z0-9_-]{6,128})/?', url.path)
        if not match:
            raise ValueError('链接中未找到书籍 ID，请使用阅读页或书籍详情页链接。')
        return match[1]
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{5,127}', value):
        raise ValueError('请输入有效的书籍 ID 或完整微信读书链接。')
    return value


def project_python(root: Path) -> Path:
    candidate = root / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    return candidate if candidate.is_file() else Path(sys.executable)


def parse_article_input(value: str) -> str:
    value = value.strip()
    if re.fullmatch(r'[A-Za-z0-9_-]+', value):
        return f'https://weread.qq.com/web/mp/reader/{value}'
    url = urlsplit(value)
    if url.scheme != 'https' or url.netloc not in {'weread.qq.com', 'mp.weixin.qq.com'}:
        raise ValueError('请输入微信公众号或微信读书的 HTTPS 文章链接。')
    if not url.path.strip('/'):
        raise ValueError('请输入完整文章链接，而不是网站首页。')
    return value


def read_book_title(root: Path, value: str) -> str:
    """Read only the current book's capture metadata; partial writes are retried."""
    try:
        book_id = parse_book_input(value)
        data = json.loads((root / 'output' / f'{book_id}_v2' / 'meta.json').read_text(encoding='utf-8-sig'))
        title = data.get('title') if isinstance(data, dict) else None
        return ' '.join(title.split()) if isinstance(title, str) else ''
    except (ValueError, OSError, UnicodeError):
        return ''


def find_pdfs():
    candidates = [shutil.which('pdfs'), '/usr/local/bin/pdfs', '/opt/homebrew/bin/pdfs',
                  '/Applications/PDF Squeezer.app/Contents/Helpers/pdfs']
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise RuntimeError('未找到 PDF Squeezer 命令行工具 pdfs，请先安装该工具。')


PDF_COMPRESSION_PROFILE = Path('resources/pdf-squeezer-maximum.pdfscp')


def compression_profile(root):
    profile = (Path(root) / PDF_COMPRESSION_PROFILE).resolve()
    if not profile.is_file() or profile.stat().st_size == 0:
        raise RuntimeError('尚未配置最大压缩方案。请在 PDF Squeezer 中将最大压缩配置单独导出为：'
                           f'\n{profile}\n配置文件应只包含这一个方案。')
    return profile


def parse_compression_rate(log):
    match = re.search(r'\bsucces{1,2}fully compressed file by\s+(\d+(?:\.\d+)?)\s+percent\b', log, re.I)
    if match and 0 <= float(match[1]) <= 100:
        return float(match[1])
    return None


def compression_result(code, stopped, target, before, rate):
    status = ('压缩已停止 · 请检查日志' if stopped else
                  '压缩完成 · PDF 已替换' if code == 0 else
                  f'压缩失败（退出码 {code}）· 请查看日志')
    if code == 0 and not stopped:
        size_change = ''
        if target is not None and before is not None:
            try:
                compressed_size = target.stat().st_size
            except OSError:
                pass
            else:
                size_change = f' ({before / 1048576:.2f}M --> {compressed_size / 1048576:.2f}M)'
                if rate is None and before > 0:
                    rate = (1 - compressed_size / before) * 100
        if rate is not None:
            status += f' · 压缩率 {rate:.2f}%'
        status += size_change
    return status


class TaskRunner:
    """One process at a time. All UI events are consumed on the Tk main thread."""

    def __init__(self, root: Path):
        self.root = root
        self.events = queue.Queue()
        self.process = None
        self.stop_requested = False
        self._temp = None
        self._lock = threading.Lock()

    @property
    def running(self):
        with self._lock:
            return self.process is not None

    def start(self, book_id: str, *, export_only=False):
        book_id = parse_book_input(book_id)
        self._start('export_book.py' if export_only else 'main.py', book_id, capture=True)

    def start_article(self, value: str):
        self._start('export_article.py', parse_article_input(value), capture=False)

    def start_compression(self, pdf_path):
        target = Path(pdf_path).resolve()
        if target.suffix.lower() != '.pdf' or not target.is_file():
            raise ValueError('刚导出的 PDF 文件不存在，请重新导出。')
        profile = compression_profile(self.root)
        self._launch([find_pdfs(), str(target), '--profile', str(profile),
                      '--verbose', '--replace'], capture=False)

    def _start(self, script, value, *, capture):
        command = [str(project_python(self.root)), '-u', str(self.root / script), value]
        self._launch(command, capture=capture)

    def _launch(self, command, *, capture):
        with self._lock:
            if self.process is not None:
                raise RuntimeError('已有任务正在运行。')
            self._temp = tempfile.TemporaryDirectory(prefix='weread-gui-')
            self.stop_file = Path(self._temp.name) / 'stop'
            env = os.environ.copy()
            env.update(PYTHONUNBUFFERED='1', PYTHONIOENCODING='utf-8', WEREAD_STOP_FILE=str(self.stop_file))
            options = dict(cwd=str(self.root), env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, encoding='utf-8', errors='replace', bufsize=1)
            if os.name == 'nt':
                options['creationflags'] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
            else:
                options['start_new_session'] = True
            try:
                self.process = subprocess.Popen(command, **options)
            except Exception:
                self._temp.cleanup()
                self._temp = None
                raise
            self.stop_requested = False
            self._capture_task = capture
            process = self.process
        threading.Thread(target=self._read, args=(process,), daemon=True).start()

    def _read(self, process):
        try:
            for line in process.stdout:
                if line.startswith('@weread-pdf '):
                    try:
                        path = json.loads(line[len('@weread-pdf '):])['path']
                        if isinstance(path, str) and Path(path).is_absolute() and Path(path).suffix.lower() == '.pdf':
                            self.events.put(('pdf', path))
                            continue
                    except (ValueError, KeyError, TypeError):
                        pass
                if line.startswith('@weread-progress '):
                    try:
                        progress = json.loads(line[len('@weread-progress '):])
                        done, total = progress['done'], progress['total']
                        if type(done) is int and type(total) is int and 0 <= done <= total and total > 0:
                            self.events.put(('progress', (done, total)))
                            continue
                    except (ValueError, KeyError, TypeError):
                        pass
                self.events.put(('log', line))
            code = process.wait()
        finally:
            process.stdout.close()
        with self._lock:
            stopped = self.stop_requested
            self.process = None
            if self._temp:
                self._temp.cleanup()
                self._temp = None
            # Queue completion before a subsequent task can be started.
            self.events.put(('done', (code, stopped)))

    def stop(self):
        with self._lock:
            process = self.process
            if process is None or self.stop_requested:
                return
            self.stop_requested = True
            self.stop_file.touch()
            grace = 20 if self._capture_task else 0
        message = '等待当前操作结束并保存章节。' if grace else '正在停止当前转换任务。'
        self.events.put(('log', f'\n正在请求停止：{message}\n'))
        threading.Thread(target=self._stop_fallback, args=(process, grace), daemon=True).start()

    @staticmethod
    def _signal(process, sig):
        if process.poll() is not None:
            return
        try:
            if os.name != 'nt':
                os.killpg(process.pid, sig)
            elif sig == signal.SIGINT:
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.terminate()
        except (ProcessLookupError, OSError):
            pass

    def _stop_fallback(self, process, grace=20):
        # The crawler checks its stop file during long page delays. Give a
        # browser action time to finish before escalating only this child group.
        for timeout, sig in [(grace, signal.SIGINT), (6, signal.SIGTERM), (4, signal.SIGKILL if os.name != 'nt' else signal.SIGTERM)]:
            try:
                process.wait(timeout=timeout)
                return
            except subprocess.TimeoutExpired:
                self._signal(process, sig)
