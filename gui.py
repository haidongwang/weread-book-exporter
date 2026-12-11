#!/usr/bin/env python3
"""Desktop front end for the existing WeRead capture/PDF pipeline."""
from pathlib import Path
import os
import queue
import subprocess
import sys
import time
import tkinter as tk
from tkinter import ttk, messagebox
from tkinter.scrolledtext import ScrolledText

from gui_runner import TaskRunner, parse_book_input

ROOT = Path(__file__).resolve().parent


class ExporterWindow:
    def __init__(self, window):
        self.window = window
        self.runner = TaskRunner(ROOT)
        self.closing = False
        self.started_at = None
        self.phase = '就绪'
        self.status = tk.StringVar(value='就绪 · 失败后可用同一书籍 ID 继续抓取')
        self.book = tk.StringVar()
        window.title('微信读书 · 抓取与 PDF 导出')
        window.geometry('980x700')
        window.minsize(760, 520)
        window.protocol('WM_DELETE_WINDOW', self.close)
        style = ttk.Style(window)
        style.configure('Heading.TLabel', font=('Helvetica', 22, 'bold'))
        style.configure('Hint.TLabel', foreground='#64748b')
        frame = ttk.Frame(window, padding=24)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text='微信读书导出工具', style='Heading.TLabel').pack(anchor='w')
        ttk.Label(frame, text='输入书籍 ID 或完整链接，抓取完成后自动生成 PDF。', style='Hint.TLabel').pack(anchor='w', pady=(8, 22))
        ttk.Label(frame, text='书籍 ID / 阅读链接').pack(anchor='w')
        self.entry = ttk.Entry(frame, textvariable=self.book, font=('Helvetica', 13))
        self.entry.pack(fill='x', pady=(8, 14), ipady=5)
        self.entry.bind('<Return>', lambda event: self.start())
        actions = ttk.Frame(frame)
        actions.pack(fill='x')
        self.start_button = ttk.Button(actions, text='开始抓取并导出', command=self.start)
        self.start_button.pack(side='left')
        self.stop_button = ttk.Button(actions, text='停止任务', command=self.stop, state='disabled')
        self.stop_button.pack(side='left', padx=10)
        ttk.Button(actions, text='打开输出目录', command=self.open_output).pack(side='right')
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

    def start(self):
        if self.runner.running or self.start_button.instate(['disabled']):
            return
        try:
            book_id = parse_book_input(self.book.get())
            self.runner.start(book_id)
        except (ValueError, RuntimeError, OSError) as exc:
            messagebox.showerror('无法开始', str(exc), parent=self.window)
            return
        self.started_at = time.monotonic()
        self.phase = '抓取中'
        self.entry.configure(state='disabled')
        self.start_button.configure(state='disabled')
        self.stop_button.configure(state='normal')
        self.progress.start(15)
        self.append(f'\n开始任务：{book_id}\n')
        self.status.set('正在启动浏览器…')

    def stop(self):
        self.runner.stop()
        self.stop_button.configure(state='disabled')
        self.phase = '正在停止，保留已保存进度'
        self.status.set(self.phase)

    def poll(self):
        for _ in range(250):
            try:
                kind, value = self.runner.events.get_nowait()
            except queue.Empty:
                break
            if kind == 'log':
                self.append(value)
                if '【步骤 2/2】' in value and not self.runner.stop_requested:
                    self.phase = '正在导出 PDF'
                elif '[进度 第' in value and not self.runner.stop_requested:
                    self.phase = value.strip()
            else:
                code, stopped = value
                self.progress.stop()
                self.entry.configure(state='normal')
                self.start_button.configure(state='normal')
                self.stop_button.configure(state='disabled')
                self.started_at = None
                self.phase = ('已停止 · 已保存内容保留，可用相同 ID 续抓' if stopped else
                              '完成 · PDF 已保存到输出目录' if code == 0 else
                              f'任务未完成（退出码 {code}）· 请查看上方日志，可用相同 ID 续抓')
                self.status.set(self.phase)
                if self.closing:
                    self.window.destroy()
                    return
        if self.started_at is not None:
            seconds = int(time.monotonic() - self.started_at)
            self.status.set(f'{self.phase}  ·  {seconds // 60:02d}:{seconds % 60:02d}')
        self.window.after(100, self.poll)

    def open_output(self):
        folder = ROOT / 'output'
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

    def close(self):
        if self.runner.running:
            if messagebox.askyesno('停止并关闭？', '任务仍在运行。停止任务并关闭窗口？已保存进度会保留。', parent=self.window):
                self.closing = True
                self.stop()
        else:
            self.window.destroy()


def main():
    window = tk.Tk()
    ExporterWindow(window)
    window.mainloop()


if __name__ == '__main__':
    main()
