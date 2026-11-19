"""Desktop launcher for single-product and batch audits."""

import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import subprocess
import sys
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from mye_c_automation.one_command import _load, product_id_from_url
from mye_c_automation.paths import config_root, data_root


def process_command(value, config_directory, *, data_directory=None, audit_only=False):
    entries = [entry for entry in re.split(r'[\s,，、;；]+', value) if entry]
    if not entries:
        raise ValueError('请输入商品 ID 或后台网址。')
    site = _load(config_directory / 'site.local.json')
    base = site.get('base') if isinstance(site, dict) else None
    if not isinstance(base, str) or not base:
        raise ValueError('请在 site.local.json 中配置后台地址。')
    prefix = f"{base.rstrip('/')}/products/"
    urls_by_pid = {}
    for index, entry in enumerate(entries, 1):
        url = prefix + entry if re.fullmatch(r'[1-9][0-9]*', entry) else entry
        try:
            pid = product_id_from_url(url, base)
        except ValueError:
            raise ValueError(f'第 {index} 项无效，请输入正整数商品 ID 或同一后台的商品网址。') from None
        urls_by_pid.setdefault(pid, prefix + str(pid))

    executable = Path(sys.executable)
    if executable.name.lower() == 'pythonw.exe':
        executable = executable.with_name('python.exe')
    action = 'process-batch' if len(urls_by_pid) > 1 else 'process'
    command = [
        str(executable), '-u', '-m', 'mye_c_automation', action, *urls_by_pid.values(),
        '--config-dir', str(config_directory),
    ]
    if audit_only:
        command.append('--audit-only')
    if data_directory is not None:
        command.extend(['--data-root', str(data_directory)])
    return command


def format_log_line(line):
    if line.lstrip().startswith('{'):
        try:
            result = json.loads(line)
        except ValueError:
            return line
        if result.get('schema') == 'auto-batch/v1' and isinstance(result.get('items'), list):
            label = '批次暂停' if result.get('halted') else '批次结束'
            return f"{label}，已返回 {len(result['items'])} 件结果，未启动 {len(result.get('not_started', []))} 件。\n"
        if result.get('status') == 'ERROR' and isinstance(result.get('message'), str):
            return f"错误：{result['message']}\n"
    return line


class AuditWindow:
    def __init__(self, root, config_directory=None, data_directory=None):
        self.root = root
        self.data_directory = data_root(data_directory)
        self.events = Queue()
        self.running = False
        self.config = tk.StringVar(master=root, value=str(config_root(config_directory)))
        self.audit_only = tk.BooleanVar(master=root, value=False)
        self.status = tk.StringVar(master=root, value='就绪')

        root.title('商品图片审核')
        root.geometry('840x620')
        root.minsize(600, 460)
        root.protocol('WM_DELETE_WINDOW', self.close)

        panel = ttk.Frame(root, padding=20)
        panel.pack(fill='both', expand=True)
        panel.columnconfigure(1, weight=1)
        panel.rowconfigure(4, weight=1)

        ttk.Label(panel, text='商品 ID 或网址\n可粘贴多行，也可用逗号分隔', justify='left').grid(
            row=0, column=0, sticky='nw', padx=(0, 12)
        )
        self.product_input = ScrolledText(panel, height=4, width=32, wrap='word', padx=6, pady=6)
        self.product_input.grid(row=0, column=1, columnspan=2, sticky='ew')
        self.product_input.focus_set()

        ttk.Label(panel, text='配置目录').grid(row=1, column=0, sticky='w', pady=10)
        ttk.Entry(panel, textvariable=self.config).grid(row=1, column=1, sticky='ew')
        ttk.Button(panel, text='选择…', command=self.choose_config).grid(row=1, column=2, padx=(8, 0))

        actions = ttk.Frame(panel)
        actions.grid(row=2, column=0, columnspan=3, sticky='ew')
        ttk.Radiobutton(actions, text='正式全流程（会保存商品）', variable=self.audit_only, value=False).pack(side='left')
        ttk.Radiobutton(actions, text='只读审核', variable=self.audit_only, value=True).pack(
            side='left', padx=12
        )
        self.start_button = ttk.Button(actions, text='开始', command=self.start)
        self.start_button.pack(side='right')

        ttk.Label(panel, text='运行日志').grid(row=3, column=0, sticky='w', pady=(16, 6))
        self.log = ScrolledText(
            panel, wrap='word', state='disabled', relief='flat', borderwidth=0,
            highlightthickness=1, highlightbackground='#ced7e1', background='#f6f8fb',
            foreground='#152337', padx=12, pady=10,
        )
        self.log.grid(row=4, column=0, columnspan=3, sticky='nsew')
        ttk.Label(panel, textvariable=self.status).grid(row=5, column=0, columnspan=3, sticky='w', pady=(8, 0))

    def choose_config(self):
        directory = filedialog.askdirectory(parent=self.root, initialdir=self.config.get())
        if directory:
            self.config.set(directory)

    def start(self):
        if self.running:
            return
        audit_only = self.audit_only.get()
        try:
            directory = config_root(self.config.get().strip())
            command = process_command(
                self.product_input.get('1.0', 'end-1c'), directory,
                data_directory=self.data_directory, audit_only=audit_only,
            )
        except (ValueError, OSError) as exc:
            self.append_log(f'\n无法开始：{exc}\n')
            self.status.set('提交前检查未通过。')
            messagebox.showerror('无法开始', str(exc), parent=self.root)
            return
        if not audit_only and not messagebox.askyesno(
            '开始正式处理',
            '程序会自动分批，每批最多 5 件并行审核。符合条件的原首图会先删除并保存。\n是否继续？',
            parent=self.root,
        ):
            return

        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.log.configure(state='disabled')
        self.running = True
        self.start_button.state(['disabled'])
        self.status.set('正在运行…')
        self.append_log('已启动只读审核。\n' if audit_only else '已启动正式处理。\n')
        Thread(target=self.run_worker, args=(command,), daemon=True).start()
        self.root.after(75, self.poll)

    def run_worker(self, command):
        try:
            batch_input = None
            if command[4] == 'process-batch':
                end = command.index('--config-dir', 5)
                batch_input = '\n'.join(command[5:end])
                command = [*command[:5], '--stdin', *command[end:]]
            with subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                stdin=subprocess.PIPE if batch_input is not None else None,
                encoding='utf-8', errors='replace',
                env=dict(os.environ, PYTHONIOENCODING='utf-8'),
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            ) as worker:
                if batch_input is not None:
                    with worker.stdin:
                        worker.stdin.write(batch_input)
                for line in worker.stdout:
                    self.events.put(format_log_line(line))
                self.events.put(worker.wait())
        except OSError as exc:
            self.events.put(f'无法启动审核进程（错误代码 {exc.errno}）。\n')
            self.events.put(2)

    def append_log(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', text)
        self.log.see('end')
        self.log.configure(state='disabled')

    def poll(self):
        for _ in range(200):
            try:
                event = self.events.get_nowait()
            except Empty:
                break
            if isinstance(event, int):
                status = {
                    0: '流程已结束，请查看日志中的审核结果。',
                    3: '流程已暂停，请查看日志中的任务 ID 和未启动商品。',
                }.get(event, f'流程退出（代码 {event}），请查看日志。')
                self.append_log(f'\n{status}\n')
                self.status.set(status)
                self.start_button.state(['!disabled'])
                self.running = False
                return
            self.append_log(event)
        self.root.after(75, self.poll)

    def close(self):
        if self.running:
            messagebox.showinfo('任务运行中', '请等待当前任务结束。', parent=self.root)
        else:
            self.root.destroy()


def main(config_directory=None, data_directory=None):
    root = tk.Tk()
    AuditWindow(root, config_directory, data_directory)
    root.mainloop()
    return 0
