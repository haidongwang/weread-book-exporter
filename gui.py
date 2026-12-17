#!/usr/bin/env python3
"""Desktop front end for the existing WeRead capture/PDF pipeline."""
from pathlib import Path
import os
import queue
import re
import subprocess
import sys
import time
import tkinter as tk
from tkinter import ttk, messagebox
from tkinter.scrolledtext import ScrolledText

from gui_runner import TaskRunner, parse_book_input, read_book_title
from gui_article import ArticlePanel
from time_format import format_elapsed
from system_notifications import send_system_notification
from dock_status import set_dock_running

ROOT = Path(__file__).resolve().parent


class ExporterWindow:
    def __init__(self, window):
        self.window = window
        self.runner = TaskRunner(ROOT)
        self.closing = False
        self.started_at = None
        self.export_only = False
        self.task_kind = 'capture'
        self.pending_pdf = None
        self.compress_target = None
        self.compression_rate = None
        self.compression_file = None
        self.compression_before = None
        self.phase = '就绪'
        self.status = tk.StringVar(value='就绪 · 失败后可用同一书籍 ID 继续抓取')
        self.book = tk.StringVar()
        self.book_title = ''
        self.selected_book = ''
        self.chapter_detail = '章节进度：等待抓取目录'
        self.next_title_refresh = 0
        window.title('微信读书 · 书籍与公众号 PDF 导出')
        window.geometry('980x700')
        window.minsize(760, 520)
        window.protocol('WM_DELETE_WINDOW', self.close)
        style = ttk.Style(window)
        style.configure('Heading.TLabel', font=('Helvetica', 22, 'bold'))
        style.configure('Hint.TLabel', foreground='#64748b')
        self.tabs = ttk.Notebook(window)
        self.tabs.pack(fill='both', expand=True)
        frame = ttk.Frame(self.tabs, padding=24)
        self.tabs.add(frame, text='微信读书导出')
        ttk.Label(frame, text='微信读书导出工具', style='Heading.TLabel').pack(anchor='w')
        ttk.Label(frame, text='输入书籍 ID 或完整链接，抓取完成后自动生成 PDF。', style='Hint.TLabel').pack(anchor='w', pady=(8, 22))
        ttk.Label(frame, text='书籍 ID / 阅读链接').pack(anchor='w')
        input_row = ttk.Frame(frame)
        input_row.pack(fill='x', pady=(8, 14))
        self.entry = ttk.Entry(input_row, textvariable=self.book, font=('Helvetica', 13))
        self.entry.pack(side='left', fill='x', expand=True, ipady=5)
        self.copy_button = ttk.Button(input_row, text='拷贝', command=self.copy_book_id)
        self.copy_button.pack(side='left', padx=(10, 0))
        self.copy_feedback_timer = None
        self.entry.bind('<Return>', lambda event: self.start())
        actions = ttk.Frame(frame)
        actions.pack(fill='x')
        self.start_button = ttk.Button(actions, text='开始抓取并导出', command=self.start)
        self.start_button.pack(side='left')
        self.stop_button = ttk.Button(actions, text='停止任务', command=self.stop, state='disabled')
        self.stop_button.pack(side='left', padx=10)
        self.export_button = ttk.Button(actions, text='导出PDF', command=self.export_pdf, state='disabled')
        self.export_button.pack(side='left')
        self.compress_button = ttk.Button(actions, text='压缩PDF', command=self.compress_pdf, state='disabled')
        self.compress_button.pack(side='left', padx=(10, 0))
        self.book.trace_add('write', self.update_export_button)
        self.book.trace_add('write', self.book_changed)
        ttk.Button(actions, text='打开输出目录', command=self.open_output).pack(side='right')
        self.chapter_progress = ttk.Progressbar(frame, mode='determinate', maximum=100)
        self.chapter_progress.pack(fill='x', pady=(14, 4))
        self.chapter_status = tk.StringVar(value='章节进度：等待抓取目录')
        ttk.Label(frame, textvariable=self.chapter_status).pack(anchor='w')
        self.progress = ttk.Progressbar(frame, mode='indeterminate')
        self.progress.pack(fill='x', pady=(20, 8))
        ttk.Label(frame, textvariable=self.status).pack(anchor='w')
        log_heading = ttk.Frame(frame)
        log_heading.pack(fill='x', pady=(18, 6))
        ttk.Label(log_heading, text='运行日志').pack(side='left')
        ttk.Button(log_heading, text='清空显示', command=self.clear_log).pack(side='right')
        self.log = ScrolledText(frame, wrap='word', font=('Menlo', 11), background='#111827',
                                foreground='#e5e7eb', insertbackground='white', relief='flat', padx=12, pady=12)
        self.log.pack(fill='both', expand=True)
        self.log.configure(state='disabled')
        ttk.Label(frame, text='首次使用时在弹出的浏览器扫码登录；停止后保留已保存进度。', style='Hint.TLabel').pack(anchor='w', pady=(12, 0))
        self.article_panel = ArticlePanel(
            self.tabs, root=ROOT, window=window,
            can_start=lambda: self.started_at is None and not self.runner.running and not self.closing,
            open_output=lambda: self.open_output('output_articles'),
            on_finished=self.article_finished,
        )
        self.tabs.add(self.article_panel, text='微信公众号转PDF')
        self.entry.focus_set()
        self.window.after(100, self.poll)

    def append(self, text):
        at_bottom = self.log.yview()[1] >= .98
        self.log.configure(state='normal')
        self.log.insert('end', text)
        # Bound memory during long captures, keeping the latest ~6000 lines.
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

    def copy_book_id(self):
        value = self.book.get()
        if not value.strip():
            return
        try:
            self.window.clipboard_clear()
            self.window.clipboard_append(value)
            if self.copy_feedback_timer is not None:
                self.window.after_cancel(self.copy_feedback_timer)
            self.copy_button.configure(text='已拷贝')
            self.copy_feedback_timer = self.window.after(1500, self.reset_copy_feedback)
        except tk.TclError as exc:
            messagebox.showerror('无法拷贝', str(exc), parent=self.window)

    def reset_copy_feedback(self):
        self.copy_feedback_timer = None
        self.copy_button.configure(text='拷贝')

    def update_export_button(self, *_):
        enabled = bool(self.book.get().strip()) and self.started_at is None and not self.runner.running
        self.export_button.configure(state='normal' if enabled else 'disabled')

    def set_chapter_detail(self, detail):
        self.chapter_detail = detail
        self.chapter_status.set(f'{self.book_title} | {detail}' if self.book_title else detail)

    def refresh_book_title(self):
        self.book_title = read_book_title(ROOT, self.book.get())
        self.set_chapter_detail(self.chapter_detail)
        self.next_title_refresh = time.monotonic() + 1

    def book_changed(self, *_):
        try:
            selected = parse_book_input(self.book.get())
        except ValueError:
            selected = ''
        if selected != self.selected_book:
            self.selected_book = selected
            self.invalidate_compression()
            self.chapter_progress.configure(value=0)
            self.chapter_detail = '章节进度：等待抓取目录'
        self.refresh_book_title()

    def export_pdf(self):
        self.start(export_only=True)

    def invalidate_compression(self):
        self.pending_pdf = None
        self.compress_target = None
        self.compression_rate = None
        self.compression_file = None
        self.compression_before = None
        self.compress_button.configure(state='disabled')

    def compress_pdf(self):
        if (self.runner.running or self.started_at is not None
                or self.compress_button.instate(['disabled']) or self.compress_target is None):
            return
        if self.article_panel.busy:
            messagebox.showwarning('已有任务运行中', '请等待公众号转换完成，或先停止该任务。', parent=self.window)
            return
        target = self.compress_target
        try:
            original_size = target.stat().st_size
            self.runner.start_compression(target)
        except (ValueError, RuntimeError, OSError) as exc:
            messagebox.showerror('无法开始压缩', str(exc), parent=self.window)
            return
        self.invalidate_compression()
        self.compression_file = target
        self.compression_before = original_size
        self.task_kind = 'compress'
        self.export_only = True
        self.started_at = time.monotonic()
        self.phase = '正在压缩 PDF'
        self.entry.configure(state='disabled')
        self.start_button.configure(state='disabled')
        self.update_export_button()
        self.stop_button.configure(state='normal')
        self.progress.start(15)
        self.status.set(self.phase)
        self.append(f'\n开始压缩：{target}\n方案：最大压缩（resources/pdf-squeezer-maximum.pdfscp）\n参数：--profile + --verbose --replace\n')

    def start(self, *, export_only=False):
        if self.runner.running or self.start_button.instate(['disabled']):
            return
        if self.article_panel.busy:
            messagebox.showwarning('已有任务运行中', '请等待公众号转换完成，或先停止该任务。', parent=self.window)
            return
        self.invalidate_compression()
        try:
            book_id = parse_book_input(self.book.get())
            self.runner.start(book_id, export_only=export_only)
        except (ValueError, RuntimeError, OSError) as exc:
            messagebox.showerror('无法开始', str(exc), parent=self.window)
            return
        self.started_at = time.monotonic()
        self.export_only = export_only
        self.task_kind = 'export' if export_only else 'capture'
        set_dock_running(not export_only)
        self.chapter_progress.configure(value=0)
        self.refresh_book_title()
        self.set_chapter_detail('章节进度：仅导出本地 PDF，不进行抓取' if export_only else '章节进度：等待抓取目录')
        self.phase = '正在导出 PDF' if export_only else '抓取中'
        self.entry.configure(state='disabled')
        self.start_button.configure(state='disabled')
        self.stop_button.configure(state='normal')
        self.update_export_button()
        self.progress.start(15)
        self.append(f'\n开始{"导出 PDF" if export_only else "任务"}：{book_id}\n')
        self.status.set('正在读取本地内容并生成 PDF…' if export_only else '正在启动浏览器…')

    def stop(self):
        self.runner.stop()
        self.stop_button.configure(state='disabled')
        self.phase = '正在停止压缩任务' if self.task_kind == 'compress' else '正在停止，保留已保存进度'
        self.status.set(self.phase)

    def notify_result(self, code, stopped):
        if stopped or self.closing or self.export_only:
            return
        self.refresh_book_title()
        book = self.book_title or self.book.get().strip()
        if code == 0:
            title = '抓取并导出完成'
            message = f'{book}\nPDF 已保存到输出目录。'
        else:
            title = '任务失败'
            message = f'{book}\n任务未完成（退出码 {code}），请查看运行日志。已保存内容保留。'
        send_system_notification(title, message, on_error=lambda error:
                                 self.runner.events.put(('notification_error', error)))

    def poll(self):
        for _ in range(250):
            try:
                kind, value = self.runner.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'progress':
                done, total = value
                self.chapter_progress.configure(value=done / total * 100)
                self.set_chapter_detail(f'章节进度：{done} / {total}（{done / total:.0%}）')
            elif kind == 'pdf':
                candidate = Path(value).resolve()
                if (self.task_kind == 'export' and candidate.is_relative_to((ROOT / 'output').resolve())
                        and candidate.suffix.lower() == '.pdf'):
                    self.pending_pdf = candidate
            elif kind == 'log':
                self.append(value)
                if self.task_kind == 'compress':
                    match = re.search(r'\bsucces{1,2}fully compressed file by\s+(\d+(?:\.\d+)?)\s+percent\b', value, re.I)
                    if match and 0 <= float(match[1]) <= 100:
                        self.compression_rate = float(match[1])
                if '【步骤 2/2】' in value and not self.runner.stop_requested:
                    self.phase = '正在导出 PDF'
                elif '[进度 第' in value and not self.runner.stop_requested:
                    self.phase = value.strip()
            elif kind == 'notification_error':
                self.append(f'\n系统通知未能发送：{value}\n')
            else:
                code, stopped = value
                if self.task_kind == 'capture':
                    set_dock_running(False)
                self.progress.stop()
                self.entry.configure(state='normal')
                self.start_button.configure(state='normal')
                self.stop_button.configure(state='disabled')
                self.started_at = None
                self.update_export_button()
                if self.task_kind == 'export' and code == 0 and not stopped and self.pending_pdf and self.pending_pdf.is_file():
                    self.compress_target = self.pending_pdf
                    self.compress_button.configure(state='normal')
                if self.task_kind == 'compress':
                    self.phase = ('压缩已停止 · 请检查日志' if stopped else
                                  '压缩完成 · PDF 已替换' if code == 0 else
                                  f'压缩失败（退出码 {code}）· 请查看日志')
                    if code == 0 and not stopped:
                        rate = self.compression_rate
                        size_change = ''
                        if self.compression_file is not None and self.compression_before is not None:
                            try:
                                compressed_size = self.compression_file.stat().st_size
                            except OSError:
                                pass
                            else:
                                size_change = f' ({self.compression_before / 1048576:.2f}M --> {compressed_size / 1048576:.2f}M)'
                                if rate is None and self.compression_before > 0:
                                    rate = (1 - compressed_size / self.compression_before) * 100
                        if rate is not None:
                            self.phase += f' · 压缩率 {rate:.2f}%'
                        self.phase += size_change
                else:
                    self.phase = ('已停止 · 已保存内容保留，可用相同 ID 续抓' if stopped else
                                  '完成 · PDF 已保存到输出目录' if code == 0 else
                                  f'任务未完成（退出码 {code}）· 请查看上方日志，可用相同 ID 续抓')
                self.status.set(self.phase)
                if self.closing:
                    self.window.destroy()
                    return
                self.notify_result(code, stopped)
        if time.monotonic() >= self.next_title_refresh:
            self.refresh_book_title()
        if self.started_at is not None:
            seconds = int(time.monotonic() - self.started_at)
            elapsed = format_elapsed(seconds) if seconds >= 3600 else f'{seconds // 60:02d}:{seconds % 60:02d}'
            self.status.set(f'{self.phase}  ·  {elapsed}')
        self.window.after(100, self.poll)

    def open_output(self, name='output'):
        folder = ROOT / name
        folder.mkdir(exist_ok=True)
        try:
            if sys.platform == 'darwin':
                subprocess.Popen(['open', str(folder)])
            elif os.name == 'nt':
                os.startfile(folder)
            else:
                subprocess.Popen(['xdg-open', str(folder)])
        except OSError as exc:
            messagebox.showerror('无法打开目录', str(exc), parent=self.window)

    def article_finished(self):
        if self.closing:
            self.window.destroy()
            return True
        return False

    def close(self):
        if self.runner.running or self.started_at is not None or self.article_panel.busy:
            if messagebox.askyesno('停止并关闭？', '任务仍在运行。停止任务并关闭窗口？已保存内容会保留。', parent=self.window):
                self.closing = True
                if self.article_panel.busy:
                    self.article_panel.stop()
                else:
                    self.stop()
        else:
            self.window.destroy()


def main():
    window = tk.Tk()
    ExporterWindow(window)
    window.mainloop()


if __name__ == '__main__':
    main()
