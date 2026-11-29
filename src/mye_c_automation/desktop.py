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


def process_command(value, config_directory, *, data_directory=None, audit_only=False, shop=None):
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
    if shop is not None:
        command.extend(['--shop', str(shop), '--select-shop'])
    return command


def shop_profiles(config_directory, data_directory):
    config_base = config_root(use_environment=False)
    data_base = data_root(use_environment=False)
    presets = {
        'shana1': (7, config_base, data_base),
        '62 店': (4, config_base / 'shops' / '4', data_base / 'shops' / '4'),
    }
    profiles = {name: profile for name, profile in presets.items() if (profile[1] / 'site.local.json').is_file()}
    config = config_root(config_directory)
    initial = next((name for name, profile in profiles.items() if profile[1] == config), '自定义配置')
    if initial in profiles and (data_directory is not None or os.environ.get('MYEC_DATA_ROOT')):
        shop, directory, _ = profiles[initial]
        profiles[initial] = (shop, directory, data_root(data_directory))
    profiles['自定义配置'] = (None, config, data_root(data_directory))
    return profiles, initial


def review_summary(items):
    lines=[]
    styles=set()
    products=[]
    unqueued=0
    for row in items:
        result=row['result']
        pid=row.get('pid')
        if result.get('status')=='FINAL_REVIEW_QUEUED':
            count=result['final_review']['unique_images']
            lines.append(f'商品 {pid} · 本地处理完成，{count} 张最终图片已交后台复审。')
            if result.get('formal_processing'):
                lines.append(f"商品 {pid} · 正式处理已转后台，结果见 {result['formal_processing']['result']}")
        if result.get('status')=='DISCOVERY_QUEUED':
            count=result.get('discovery',{}).get('unique_images',0)
            lines.append(f'商品 {pid} · {count} 张原图已交后台审核，本轮跳过。新水印可在「审核待确认水印」查看。')
        review=result.get('watermark_review') or {}
        pending=review.get('pending_style_ids') or []
        unqueued+=len(review.get('unqueued') or [])
        if review.get('error'):
            lines.append(f'商品 {pid} · 水印工作台登记未完成，请查看商品报告。')
        if pending:
            styles.update(pending)
            products.append(str(pid))
    if styles:
        lines.append(f"本次有 {len(styles)} 条待确认水印记录（商品 {'、'.join(products)}）。点击「审核待确认水印」查看。")
    if unqueued:
        lines.append(f"另有 {unqueued} 条水印发现未能入队，请查看对应商品报告。")
    return ''.join(message+'\n' for message in lines)


def format_log_line(line):
    if line.lstrip().startswith('{'):
        try:
            result = json.loads(line)
        except ValueError:
            return line
        if result.get('schema') == 'auto-batch/v1' and isinstance(result.get('items'), list):
            label = '批次暂停' if result.get('halted') else '批次结束'
            return (f"{label}，已返回 {len(result['items'])} 件结果，未启动 {len(result.get('not_started', []))} 件。\n"
                    + review_summary(result['items']))
        if result.get('status') == 'ERROR' and isinstance(result.get('message'), str):
            return f"错误：{result['message']}\n"
        if result.get('pid') is not None:
            return line.rstrip('\r\n')+'\n'+review_summary([{'pid':result['pid'],'result':result}])
    return line


class AuditWindow:
    def __init__(self, root, config_directory=None, data_directory=None):
        self.root = root
        self.events = Queue()
        self.running = False
        self.profiles, initial_shop = shop_profiles(config_directory, data_directory)
        self.selected_shop = tk.StringVar(master=root, value=initial_shop)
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
        panel.rowconfigure(5, weight=1)

        ttk.Label(panel, text='店铺').grid(row=0, column=0, sticky='w', pady=(0, 12))
        self.shop_choice = ttk.Combobox(panel, textvariable=self.selected_shop, values=tuple(self.profiles), state='readonly')
        self.shop_choice.grid(row=0, column=1, sticky='w', pady=(0, 12))
        self.shop_choice.bind('<<ComboboxSelected>>', self.change_shop)

        ttk.Label(panel, text='商品 ID 或网址\n可粘贴多行，也可用逗号分隔', justify='left').grid(
            row=1, column=0, sticky='nw', padx=(0, 12)
        )
        self.product_input = ScrolledText(panel, height=4, width=32, wrap='word', padx=6, pady=6)
        self.product_input.grid(row=1, column=1, columnspan=2, sticky='ew')
        self.product_input.focus_set()

        ttk.Label(panel, text='配置目录').grid(row=2, column=0, sticky='w', pady=10)
        ttk.Entry(panel, textvariable=self.config, state='readonly').grid(row=2, column=1, sticky='ew')
        self.config_button = ttk.Button(panel, text='选择…', command=self.choose_config)
        self.config_button.grid(row=2, column=2, padx=(8, 0))
        self.change_shop()

        actions = ttk.Frame(panel)
        actions.grid(row=3, column=0, columnspan=3, sticky='ew')
        ttk.Radiobutton(actions, text='正式全流程（会保存商品）', variable=self.audit_only, value=False).pack(side='left')
        ttk.Radiobutton(actions, text='只读审核', variable=self.audit_only, value=True).pack(
            side='left', padx=12
        )
        self.start_button = ttk.Button(actions, text='开始', command=self.start)
        self.start_button.pack(side='right')

        ttk.Label(panel, text='运行日志').grid(row=4, column=0, sticky='w', pady=(16, 6))
        self.pending_watermarks_button = ttk.Button(
            panel, text='审核待确认水印', command=self.open_watermarks,
        )
        self.pending_watermarks_button.grid(row=4, column=1, columnspan=2, sticky='e', pady=(16, 6))
        self.log = ScrolledText(
            panel, wrap='word', state='disabled', relief='flat', borderwidth=0,
            highlightthickness=1, highlightbackground='#ced7e1', background='#f6f8fb',
            foreground='#152337', padx=12, pady=10,
        )
        self.log.grid(row=5, column=0, columnspan=3, sticky='nsew')
        ttk.Label(panel, textvariable=self.status).grid(row=6, column=0, columnspan=3, sticky='w', pady=(8, 0))

    def change_shop(self, _event=None):
        _, directory, self.data_directory = self.profiles[self.selected_shop.get()]
        self.config.set(str(directory))

    def open_watermarks(self):
        try:
            subprocess.Popen([sys.executable,'-m','mye_c_automation','watermark-library','review'],
                             env=dict(os.environ,MYEC_CONFIG_DIR=self.config.get(),MYEC_DATA_ROOT=str(self.data_directory)),
                             creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        except OSError as exc:
            messagebox.showerror('水印工作台',str(exc),parent=self.root)

    def choose_config(self):
        directory = filedialog.askdirectory(parent=self.root, initialdir=self.config.get())
        if directory:
            path = config_root(directory)
            name = next((name for name, profile in self.profiles.items() if profile[1] == path), '自定义配置')
            if name == '自定义配置':
                self.profiles[name] = (None, path, self.profiles[name][2])
            self.selected_shop.set(name)
            self.change_shop()

    def start(self):
        if self.running:
            return
        audit_only = self.audit_only.get()
        shop_name = self.selected_shop.get()
        shop, directory, _ = self.profiles[shop_name]
        try:
            command = process_command(
                self.product_input.get('1.0', 'end-1c'), directory,
                data_directory=self.data_directory, audit_only=audit_only, shop=shop,
            )
        except (ValueError, OSError) as exc:
            self.append_log(f'\n无法开始：{exc}\n')
            self.status.set('提交前检查未通过。')
            messagebox.showerror('无法开始', str(exc), parent=self.root)
            return
        if not audit_only and not messagebox.askyesno(
            '开始正式处理',
            f'当前选择：{shop_name}。程序会自动分批，每批最多 5 件并行审核。符合条件的原首图会先删除并保存。\n是否继续？',
            parent=self.root,
        ):
            return

        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.log.configure(state='disabled')
        self.running = True
        self.start_button.state(['disabled'])
        self.shop_choice.state(['disabled'])
        self.config_button.state(['disabled'])
        self.status.set('正在运行…')
        self.append_log(f'{shop_name} · '+('已启动只读审核。\n' if audit_only else '已启动正式处理。\n'))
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
                env=dict(os.environ, PYTHONIOENCODING='utf-8', MYEC_WATERMARK_REVIEW_IN_SUMMARY='1'),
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
                self.shop_choice.state(['!disabled'])
                self.config_button.state(['!disabled'])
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
    from .watermark_discovery import queue_directory,wake
    profiles,_=shop_profiles(config_directory,data_directory)
    for _,config,data in set(profiles.values()):
        wake(queue_directory(data/'jobs',config),config)
        from .watermark_continuation import wake as wake_formal
        wake_formal(data/'jobs',config)
    root = tk.Tk()
    AuditWindow(root, config_directory, data_directory)
    root.mainloop()
    return 0
