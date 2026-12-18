"""Public-account article conversion tab for the desktop exporter."""
from pathlib import Path
import queue
import time
import tkinter as tk
from tkinter import ttk, messagebox
from tkinter.scrolledtext import ScrolledText

from gui_runner import (TaskRunner, compression_result, parse_article_input,
                        parse_compression_rate)
from time_format import format_elapsed


class ArticlePanel(ttk.Frame):
    def __init__(self, parent, *, root, window, can_start, open_output, on_finished):
        super().__init__(parent, padding=24)
        self.window = window
        self.runner = TaskRunner(root)
        self.can_start = can_start
        self.on_finished = on_finished
        self.started_at = None
        self.pending_pdf = None
        self.compress_target = None
        self.compression = None
        self.compression_rate = None
        self.url = tk.StringVar()
        self.status = tk.StringVar(value='就绪 · 输入文章链接后开始转换')
        ttk.Label(self, text='微信公众号转PDF', style='Heading.TLabel').pack(anchor='w')
        ttk.Label(self, text='粘贴微信公众号原文链接，或微信读书中的公众号文章链接。',
                  style='Hint.TLabel').pack(anchor='w', pady=(8, 22))
        ttk.Label(self, text='文章链接 / 微信读书文章 ID').pack(anchor='w')
        self.entry = ttk.Entry(self, textvariable=self.url, font=('Helvetica', 13))
        self.entry.pack(fill='x', pady=(8, 14), ipady=5)
        self.entry.bind('<Return>', lambda event: self.start())
        actions = ttk.Frame(self)
        actions.pack(fill='x')
        self.start_button = ttk.Button(actions, text='转换为PDF', command=self.start, state='disabled')
        self.start_button.pack(side='left')
        self.stop_button = ttk.Button(actions, text='停止任务', command=self.stop, state='disabled')
        self.stop_button.pack(side='left', padx=10)
        self.compress_button = ttk.Button(actions, text='压缩PDF', command=self.compress_pdf, state='disabled')
        self.compress_button.pack(side='left')
        ttk.Button(actions, text='打开输出目录', command=open_output).pack(side='right')
        self.url.trace_add('write', self.input_changed)
        self.progress = ttk.Progressbar(self, mode='indeterminate')
        self.progress.pack(fill='x', pady=(20, 8))
        ttk.Label(self, textvariable=self.status, wraplength=850).pack(anchor='w')
        log_heading = ttk.Frame(self)
        log_heading.pack(fill='x', pady=(18, 6))
        ttk.Label(log_heading, text='转换日志').pack(side='left')
        ttk.Button(log_heading, text='清空显示', command=self.clear_log).pack(side='right')
        self.log = ScrolledText(self, wrap='word', font=('Menlo', 11), background='#111827',
                                foreground='#e5e7eb', insertbackground='white', relief='flat', padx=12, pady=12)
        self.log.pack(fill='both', expand=True)
        self.log.configure(state='disabled')
        ttk.Label(self, text='PDF 保存到 output_articles/；微信读书文章可能需要在浏览器中扫码登录。',
                  style='Hint.TLabel').pack(anchor='w', pady=(12, 0))
        self.window.after(100, self.poll)

    @property
    def busy(self):
        return self.started_at is not None or self.runner.running

    def update_start_button(self, *_):
        self.start_button.configure(state='normal' if self.url.get().strip() and not self.busy else 'disabled')

    def input_changed(self, *_):
        self.pending_pdf = None
        self.compress_target = None
        self.compress_button.configure(state='disabled')
        self.update_start_button()

    def append(self, text):
        at_bottom = self.log.yview()[1] >= .98
        self.log.configure(state='normal')
        self.log.insert('end', text)
        count = int(self.log.index('end-1c').split('.')[0])
        if count > 6500:
            self.log.delete('1.0', f'{count - 6000}.0')
        if at_bottom:
            self.log.see('end')
        self.log.configure(state='disabled')

    def clear_log(self):
        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.log.configure(state='disabled')

    def start(self):
        if self.busy or not self.url.get().strip():
            return
        if not self.can_start():
            messagebox.showwarning('已有任务运行中', '请等待书籍任务完成，或先停止该任务。', parent=self.window)
            return
        self.input_changed()
        try:
            url = parse_article_input(self.url.get())
            self.runner.start_article(url)
        except (ValueError, RuntimeError, OSError) as exc:
            messagebox.showerror('无法开始转换', str(exc), parent=self.window)
            return
        self.begin_task('正在读取文章并生成 PDF…')
        self.append(f'\n开始转换：{url}\n')

    def compress_pdf(self):
        target = self.compress_target
        if self.busy or target is None:
            return
        if not self.can_start():
            messagebox.showwarning('已有任务运行中', '请等待书籍任务完成，或先停止该任务。', parent=self.window)
            return
        try:
            before = target.stat().st_size
            self.runner.start_compression(target)
        except (ValueError, RuntimeError, OSError) as exc:
            messagebox.showerror('无法开始压缩', str(exc), parent=self.window)
            return
        self.compress_target = None
        self.compression = (target, before)
        self.compression_rate = None
        self.compress_button.configure(state='disabled')
        self.begin_task('正在压缩 PDF')
        self.append(f'\n开始压缩：{target}\n方案：最大压缩\n')

    def begin_task(self, status):
        self.started_at = time.monotonic()
        self.entry.configure(state='disabled')
        self.update_start_button()
        self.stop_button.configure(state='normal')
        self.progress.start(15)
        self.status.set(status)

    def stop(self):
        if self.busy:
            self.runner.stop()
            self.stop_button.configure(state='disabled')
            self.status.set('正在停止压缩任务' if self.compression else '正在停止转换…')

    def poll(self):
        for _ in range(250):
            try:
                kind, value = self.runner.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'log':
                self.append(value)
                if self.compression:
                    rate = parse_compression_rate(value)
                    if rate is not None:
                        self.compression_rate = rate
            elif kind == 'pdf' and self.compression is None:
                candidate = Path(value).resolve()
                output = (self.runner.root / 'output_articles').resolve()
                if candidate.is_relative_to(output) and candidate.suffix.lower() == '.pdf':
                    self.pending_pdf = candidate
            elif kind == 'done':
                code, stopped = value
                self.started_at = None
                self.progress.stop()
                self.entry.configure(state='normal')
                self.update_start_button()
                self.stop_button.configure(state='disabled')
                if self.compression:
                    self.status.set(compression_result(code, stopped, *self.compression, self.compression_rate))
                    self.compression = None
                else:
                    if code == 0 and not stopped and self.pending_pdf and self.pending_pdf.is_file():
                        self.compress_target = self.pending_pdf
                        self.compress_button.configure(state='normal')
                    self.pending_pdf = None
                    self.status.set('已停止 · 已有 PDF 文件保留' if stopped else
                                    '转换完成 · PDF 已保存到 output_articles/' if code == 0 else
                                    f'转换失败（退出码 {code}）· 请查看转换日志')
                if self.on_finished():
                    return
        if self.started_at is not None and not self.runner.stop_requested:
            phase = '正在压缩 PDF' if self.compression else '正在转换'
            self.status.set(f'{phase} · 已用时 {format_elapsed(time.monotonic() - self.started_at)}')
        self.window.after(100, self.poll)
