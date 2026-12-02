"""Small, persistent conflict review for an unbuilt publication workspace."""

import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread
import tkinter as tk
from tkinter import messagebox, ttk

from .rebase import analyze_rebase, finish_rebase, save_choice


class RebaseDialog:
    def __init__(self, app, batch):
        self.app, self.batch = app, Path(batch)
        self.session = None
        self.loading = False
        self.poll_id = None
        self.queue = Queue()
        self.rows = {}
        self.window = tk.Toplevel(app.root)
        self.window.title('更新工作区基线')
        self.window.transient(app.root)
        width = min(app.px(1000), app.root.winfo_screenwidth() - app.px(40))
        height = min(app.px(690), app.root.winfo_screenheight() - app.px(80))
        self.window.geometry(f'{width}x{height}')
        self.window.minsize(min(app.px(720), width), min(app.px(520), height))
        body = ttk.Frame(self.window, padding=app.px(12))
        body.pack(fill='both', expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=2)
        body.rowconfigure(4, weight=3)
        self.hint = tk.StringVar(value='正在比较旧基线、工作区和当前 active…')
        ttk.Label(body, textvariable=self.hint, wraplength=width-app.px(40)).grid(row=0, column=0, sticky='ew')
        self.location = tk.StringVar(value='原工作区：' + self.batch.name)
        ttk.Label(body, textvariable=self.location, style='Muted.TLabel',
                  wraplength=width-app.px(40)).grid(row=1, column=0, sticky='ew', pady=(3, 6))
        filters = ttk.Frame(body)
        filters.grid(row=2, column=0, sticky='ew', pady=(0, 6))
        self.filter = tk.StringVar(value='全部变更')
        for text in ('全部变更', '待解决', '已解决'):
            ttk.Radiobutton(filters, text=text, value=text, variable=self.filter,
                            command=self.render).pack(side='left', padx=(0, 12))
        self.analyze_button = ttk.Button(filters, text='重新分析', command=self.analyze)
        self.analyze_button.pack(side='right')
        ttk.Button(filters, text='迁移说明…', command=lambda: app.show_help(
            ('workflow', 'workspace_rebase'))).pack(side='right', padx=6)
        listing = ttk.Frame(body)
        listing.grid(row=3, column=0, sticky='nsew')
        self.tree = ttk.Treeview(listing, columns=('path', 'state'), show='headings', selectmode='browse', height=6)
        self.tree.heading('path', text='文件 / 字段')
        self.tree.heading('state', text='处理结果')
        self.tree.column('path', width=app.px(600), stretch=True)
        self.tree.column('state', width=app.px(180), stretch=False)
        scroll = ttk.Scrollbar(listing, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.tree.pack(fill='both', expand=True)
        self.tree.tag_configure('pending', foreground='#b42318')
        self.tree.bind('<<TreeviewSelect>>', lambda event: self.select())
        details = ttk.Notebook(body)
        details.grid(row=4, column=0, sticky='nsew', pady=(8, 0))
        compare, result = ttk.Frame(details), ttk.Frame(details)
        details.add(compare, text='版本对比')
        details.add(result, text='合并结果 / 手动编辑 JSON')
        self.compare = tk.Text(compare, wrap='word', height=8, state='disabled', font=('Microsoft YaHei UI', 10))
        compare_scroll = ttk.Scrollbar(compare, command=self.compare.yview)
        self.compare.configure(yscrollcommand=compare_scroll.set)
        compare_scroll.pack(side='right', fill='y')
        self.compare.pack(fill='both', expand=True)
        self.editor = tk.Text(result, wrap='none', height=8, font=('Consolas', 10))
        editor_scroll = ttk.Scrollbar(result, command=self.editor.yview)
        editor_horizontal = ttk.Scrollbar(result, orient='horizontal', command=self.editor.xview)
        self.editor.configure(yscrollcommand=editor_scroll.set, xscrollcommand=editor_horizontal.set)
        editor_scroll.pack(side='right', fill='y')
        editor_horizontal.pack(side='bottom', fill='x')
        self.editor.pack(fill='both', expand=True)
        choices = ttk.Frame(body)
        choices.grid(row=5, column=0, sticky='ew', pady=(8, 0))
        self.active_button = ttk.Button(choices, text='采用当前 active', command=lambda: self.choose('active'))
        self.workspace_button = ttk.Button(choices, text='采用工作区版本', command=lambda: self.choose('workspace'))
        self.custom_button = ttk.Button(choices, text='保存手动结果', command=lambda: self.choose('custom'))
        self.open_active = ttk.Button(choices, text='打开当前文件', command=lambda: self.open_file('active'))
        self.open_workspace = ttk.Button(choices, text='打开工作区文件', command=lambda: self.open_file('workspace'))
        for button in (self.active_button, self.workspace_button, self.custom_button, self.open_active, self.open_workspace):
            button.pack(side='left', padx=(0, 6))
        actions = ttk.Frame(body)
        actions.grid(row=6, column=0, sticky='ew', pady=(10, 0))
        ttk.Button(actions, text='保存，稍后继续', command=self.close).pack(side='left')
        self.reset_button = ttk.Button(actions, text='清除本次选择…', command=self.reset)
        self.reset_button.pack(side='left', padx=6)
        self.finish_button = ttk.Button(actions, text='完成迁移并审核新工作区', command=self.finish)
        self.finish_button.pack(side='right')
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.window.bind('<Escape>', lambda event: self.close())
        self.select()
        self.analyze()

    def _run(self, operation, function):
        if self.loading or self.app.busy:
            return
        self.loading = self.app.busy = True
        self.operation = operation
        self.analyze_button.configure(state='disabled')
        self.finish_button.configure(state='disabled')
        self.reset_button.configure(state='disabled')
        self.select()
        self.hint.set('正在复制和校验迁移候选；原工作区与 active 保留…' if operation == 'finish'
                      else '正在核验并分析资源；窗口可以继续查看…')
        def worker():
            try:
                self.queue.put((function(), None))
            except Exception as error:
                self.queue.put((None, str(error)))
        Thread(target=worker, daemon=True).start()
        self.poll_id = self.window.after(50, self.poll)

    def analyze(self):
        current, origin = self.app._collect(), self.app.config_path.parent
        self._run('analyze', lambda: analyze_rebase(self.batch.parent, self.batch, current, origin))

    def poll(self):
        self.poll_id = None
        try:
            result, error = self.queue.get_nowait()
        except Empty:
            self.poll_id = self.window.after(50, self.poll)
            return
        self.loading = self.app.busy = False
        if self.app.workspace_manager:
            self.app.workspace_manager.select()
        self.analyze_button.configure(state='normal')
        self.reset_button.configure(state='normal')
        if error:
            self.hint.set('未完成：' + error)
            self.select()
            self.finish_button.configure(state='disabled')
            return
        if self.operation == 'finish':
            self.close()
            if self.app.workspace_manager:
                self.app.workspace_manager.close()
            self.app.resume_workspace(Path(result))
            self.app.status.set('已迁移到当前 active；请审核新工作区后执行 02。原工作区保留供参照。')
            return
        self.session = result
        self.render()

    def render(self):
        if not self.session:
            return
        selected = self.tree.selection()
        previous = self.rows.get(selected[0], {}).get('id') if selected else None
        self.rows = {}
        self.tree.delete(*self.tree.get_children())
        session = self.session
        count = len(session['conflicts'])
        self.hint.set(f"共 {len(session['files'])} 个文件变化；待解决 {session['unresolved']} 项，已解决 {count-session['unresolved']} 项。选择会自动保存；完成迁移后仍须审核并执行 02。")
        self.location.set('原工作区：' + self.batch.name + '\n目标 active：' + session['assets_root'])
        for item in session['files']:
            file = item['area'] + ':' + item['path']
            conflicts = [c for c in session['conflicts'] if c['file'] == file]
            rows = conflicts or [dict(item, id=file)]
            for row in rows:
                is_conflict = 'resolved' in row
                if self.filter.get() == '待解决' and (not is_conflict or row['resolved']):
                    continue
                if self.filter.get() == '已解决' and (not is_conflict or not row['resolved']):
                    continue
                path = item['area'] + '/' + item['path']
                if is_conflict:
                    path += ' → ' + (' / '.join(json.dumps(p, ensure_ascii=False) if isinstance(p, dict) else str(p) for p in row['path']) or '整个文件')
                    choice = row.get('choice') or {}
                    state = ('已解决：' + {'active': '当前 active', 'workspace': '工作区', 'custom': '手动结果'}[choice['side']]) if row['resolved'] else '待解决'
                else:
                    state = {'active': '保留当前 active', 'workspace': '采用工作区' if item['workspace'] else '应用删除',
                             'same': '双方结果相同', 'document': '已自动合并'}[item['kind']]
                identity = self.tree.insert('', 'end', values=(path, state), tags=('pending',) if is_conflict and not row['resolved'] else ())
                self.rows[identity] = {**row, 'item': item}
                if row['id'] == previous:
                    self.tree.selection_set(identity)
        self.finish_button.configure(state='normal' if not session['unresolved'] and not self.loading else 'disabled')
        if not self.tree.selection() and self.tree.get_children():
            self.tree.selection_set(self.tree.get_children()[0])
        self.select()

    def selected(self):
        selection = self.tree.selection()
        return self.rows.get(selection[0]) if selection else None

    def select(self):
        row = self.selected()
        conflict = row is not None and 'resolved' in row and not self.loading
        for button in (self.active_button, self.workspace_button):
            button.configure(state='normal' if conflict else 'disabled')
        document = row and row['item']['path'] in (self.session or {}).get('documents', {})
        self.custom_button.configure(state='normal' if conflict and document else 'disabled')
        for side, button in (('active', self.open_active), ('workspace', self.open_workspace)):
            button.configure(state='normal' if row and row['item'][side] is not None and not self.loading else 'disabled')
        self.compare.configure(state='normal')
        self.compare.delete('1.0', 'end')
        self.editor.configure(state='normal')
        self.editor.delete('1.0', 'end')
        if row:
            if 'resolved' in row:
                for key, title in (('base', '旧基线'), ('active', '当前 active'), ('workspace', '工作区版本')):
                    state = row[key]
                    text = json.dumps(state['value'], ensure_ascii=False, indent=2) if state['present'] else '（不存在 / 已删除）'
                    self.compare.insert('end', title + '\n' + text + '\n\n')
                if document:
                    choice = row.get('choice') or {}
                    value = choice.get('value') if choice.get('side') == 'custom' else row.get(choice.get('side', 'active'))
                    if choice.get('side') != 'custom' and isinstance(value, dict) and 'present' in value:
                        value = value['value']
                    self.editor.insert('1.0', json.dumps(value, ensure_ascii=False, indent=2))
            else:
                self.compare.insert('end', '此项无需解决冲突。\n\n' + json.dumps(row['item'], ensure_ascii=False, indent=2))
                if document:
                    self.editor.insert('1.0', json.dumps(self.session['documents'][row['item']['path']]['result']['value'], ensure_ascii=False, indent=2))
        self.compare.configure(state='disabled')
        if not conflict or not document:
            self.editor.configure(state='disabled')

    def choose(self, side):
        row = self.selected()
        if not row or 'resolved' not in row or self.loading:
            return
        try:
            value = json.loads(self.editor.get('1.0', 'end')) if side == 'custom' else None
            self.session = save_choice(self.batch.parent, self.batch, row['id'], side, value)
            self.render()
        except (ValueError, OSError) as error:
            messagebox.showerror('无法保存合并结果', str(error), parent=self.window)

    def open_file(self, side):
        row = self.selected()
        if not row:
            return
        item = row['item']
        if item.get(side) is None:
            messagebox.showinfo('该版本没有此文件', '所选版本已删除或未包含此文件。', parent=self.window)
            return
        if side == 'workspace':
            root = self.batch / ('prepared/active' if item['area'] == 'assets' else 'prepared/database')
        else:
            from .workspaces import workspace_settings
            from .publishing import _database
            settings = workspace_settings(self.batch.parent, self.batch, self.app._collect(), self.app.config_path.parent)
            root = (Path(self.session['assets_root']) if item['area'] == 'assets' else
                    Path(self.session['remote_database_root']) if self.session.get('remote_database_root') else _database(settings))
        path = root / item['path']
        try:
            if os.name == 'nt':
                os.startfile(path)
            else:
                subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', str(path)])
        except OSError as error:
            messagebox.showerror('无法打开文件', str(error), parent=self.window)

    def reset(self):
        if self.loading or not self.session:
            return
        if messagebox.askyesno('清除合并选择', '清除本次迁移的选择并重新分析？原工作区和 active 保留。', parent=self.window):
            from .workspaces import workspace_lock, write_json
            with workspace_lock(self.batch.parent, self.batch):
                self.session['choices'] = {}
                write_json(self.batch / 'rebase.json', self.session)
            self.analyze()

    def finish(self):
        if not self.session or self.session['unresolved'] or self.loading:
            return
        current, origin = self.app._collect(), self.app.config_path.parent
        self._run('finish', lambda: finish_rebase(self.batch.parent, self.batch, current, origin))

    def close(self):
        if self.loading:
            self.hint.set('正在核验或复制资源，请完成后再关闭。')
            return
        if self.poll_id:
            self.window.after_cancel(self.poll_id)
        self.app.rebase_dialog = None
        self.window.destroy()
