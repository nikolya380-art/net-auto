#!/usr/bin/env python3
"""
NET-AUTO GUI — графическая панель управления настройкой коммутаторов.
Поддерживает работу с GNS3 (C:\\Program Files\\GNS3), локальным TCP-стендом (lab),
реальными устройствами через Netmiko (real) и быстрой имитацией (mock).
"""

import io
import os
import shlex
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, ttk
import webbrowser

import engine
from gns3_client import GNS3Client, nodes_to_inventory
from gns3_launcher import bootstrap_gns3


BASE_DIR = engine.get_app_dir()
VENDORS = ["eltex", "zelax", "str", "signaltek", "aksten", "cisco"]
TRANSPORTS = ["ssh", "telnet", "serial"]
GNS3_EXE_PATHS = [
    r"C:\Program Files\GNS3\gns3.exe",
    r"C:\Program Files (x86)\GNS3\gns3.exe",
]


def dump_template_yaml(tpl):
    lines = ["# Единый шаблон сетевых настроек NET-AUTO"]
    lines.append("vlans:")
    for v in tpl.get("vlans", []):
        lines.append(f"  - id: {v['id']}")
        lines.append(f"    name: {v['name']}")
    lines.append("")
    snmp = tpl.get("snmp", {})
    lines.append("snmp:")
    lines.append(f'  community_ro: "{snmp.get("community_ro", "")}"')
    lines.append(f'  version: "{snmp.get("version", "v2c")}"')
    lines.append(f'  trap_server: "{snmp.get("trap_server", "")}"')
    lines.append(f'  location: "{snmp.get("location", "")}"')
    lines.append(f'  contact: "{snmp.get("contact", "")}"')
    return "\n".join(lines) + "\n"


def dump_inventory_yaml(devices):
    lines = ["# Список целевых коммутаторов (инвентарь)"]
    lines.append("devices:")
    for d in devices:
        lines.append(f'  - hostname: "{d["hostname"]}"')
        lines.append(f'    ip: "{d["ip"]}"')
        lines.append(f'    vendor: "{d["vendor"]}"')
        lines.append(f'    model: "{d.get("model", "")}"')
        lines.append(f'    transport: "{d["transport"]}"')
        lines.append(f'    port: {int(d.get("port", 22))}')
        if d.get("serial_port"):
            lines.append(f'    serial_port: "{d["serial_port"]}"')
        offline_str = "true" if d.get("simulate_offline") else "false"
        lines.append(f"    simulate_offline: {offline_str}")
        lines.append("")
    return "\n".join(lines)


class _StdoutRedirect(io.StringIO):
    def __init__(self, callback):
        super().__init__()
        self.callback = callback

    def write(self, s):
        if s:
            self.callback(s)
        return len(s)


class NetAutoGUI(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("NET-AUTO v0.2 — Мультивендорная настройка VLAN и SNMP (GNS3 / Lab / Netmiko)")
        self.geometry("1200x780")
        self.minsize(1020, 660)
        self.configure(bg="#F4F7FB")

        self.devices = []
        self.template_data = {"vlans": [], "snmp": {}}
        self.results_map = {}
        self.running = False

        self._setup_styles()
        self._build_ui()
        self._load_initial_files()

    def _setup_styles(self):
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("TFrame", background="#F4F7FB")
        style.configure("Card.TFrame", background="#FFFFFF", relief="flat")
        style.configure("TLabel", background="#F4F7FB", foreground="#16243D", font=("Segoe UI", 9))
        style.configure("Card.TLabel", background="#FFFFFF", foreground="#16243D", font=("Segoe UI", 9))
        style.configure("Header.TLabel", background="#0B3B8C", foreground="#FFFFFF", font=("Segoe UI", 13, "bold"))
        style.configure("SubHeader.TLabel", background="#0B3B8C", foreground="#D6E6FF", font=("Segoe UI", 9))
        style.configure("Section.TLabel", background="#FFFFFF", foreground="#0B3B8C", font=("Segoe UI", 10, "bold"))
        style.configure("Primary.TButton", background="#0B3B8C", foreground="#FFFFFF", font=("Segoe UI", 9, "bold"), padding=(12, 6))
        style.map("Primary.TButton", background=[("active", "#1352B8")])
        style.configure("Treeview", font=("Segoe UI", 9), rowheight=25)
        style.configure("Treeview.Heading", background="#0B3B8C", foreground="#FFFFFF", font=("Segoe UI", 9, "bold"))

    def _build_ui(self):
        # Верхняя шапка
        header = tk.Frame(self, bg="#0B3B8C", padx=16, pady=10)
        header.pack(fill="x")
        ttk.Label(header, text="NET-AUTO Control Center", style="Header.TLabel").pack(side="left")
        ttk.Label(
            header,
            text="Единый шаблон VLAN и SNMP • Eltex / Zelax / STR / Signaltek / Aksten / Cisco • Интеграция с GNS3",
            style="SubHeader.TLabel",
        ).pack(side="left", padx=16)

        # Панель режима и GNS3
        top_bar = ttk.Frame(self, padding=(12, 8))
        top_bar.pack(fill="x")

        ttk.Label(top_bar, text="Режим:").pack(side="left")
        self.mode_var = tk.StringVar(value="lab")
        mode_cb = ttk.Combobox(
            top_bar,
            textvariable=self.mode_var,
            values=["lab", "gns3", "real", "mock"],
            state="readonly",
            width=10,
        )
        mode_cb.pack(side="left", padx=(4, 14))

        ttk.Label(top_bar, text="GNS3 URL:").pack(side="left")
        self.gns3_url_var = tk.StringVar(value="http://localhost:3080")
        ttk.Entry(top_bar, textvariable=self.gns3_url_var, width=24).pack(side="left", padx=(4, 6))

        ttk.Button(top_bar, text="Импорт из GNS3", command=self._import_gns3).pack(side="left", padx=3)
        ttk.Button(top_bar, text="Авто-старт GNS3", command=self._launch_gns3).pack(side="left", padx=3)

        self.dry_run_var = tk.BooleanVar(value=False)
        self.pilot_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(top_bar, text="Dry-Run", variable=self.dry_run_var).pack(side="left", padx=(16, 6))
        ttk.Checkbutton(top_bar, text="Пилот (1 узел)", variable=self.pilot_var).pack(side="left", padx=(0, 12))

        self.run_btn = ttk.Button(top_bar, text="▶ Запустить настройку", style="Primary.TButton", command=self._start_run)
        self.run_btn.pack(side="right", padx=3)
        ttk.Button(top_bar, text="Предпросмотр CLI", command=self._preview_cli).pack(side="right", padx=3)
        ttk.Button(top_bar, text="HTML-отчёт", command=self._open_html_report).pack(side="right", padx=3)

        # Панель быстрых сценариев для защиты (Лабы 1-3)
        lab_bar = ttk.Frame(self, padding=(12, 0, 12, 6))
        lab_bar.pack(fill="x")
        ttk.Label(lab_bar, text="Сценарии защиты:", font=("Segoe UI", 9, "bold")).pack(side="left", padx=(0, 8))
        ttk.Button(lab_bar, text="Лаба 1: Ошибка шаблона (FMEA)", command=self._preset_lab_error).pack(side="left", padx=3)
        ttk.Button(lab_bar, text="Лаба 2: Пилот (1 узел, Dry-Run)", command=self._preset_lab_pilot).pack(side="left", padx=3)
        ttk.Button(lab_bar, text="Лаба 3: Все 9 коммутаторов (6 вендоров)", command=self._preset_lab_full).pack(side="left", padx=3)

        # Основная область (слева шаблон, справа таблица устройств)
        main_pane = ttk.PanedWindow(self, orient="horizontal")
        main_pane.pack(fill="both", expand=True, padx=12, pady=(0, 8))

        # Левая карточка — Шаблон
        tpl_card = ttk.Frame(main_pane, style="Card.TFrame", padding=10)
        main_pane.add(tpl_card, weight=1)

        ttk.Label(tpl_card, text="Шаблон VLAN и SNMP (template.yaml)", style="Section.TLabel").pack(anchor="w", pady=(0, 6))

        vlan_frame = ttk.Frame(tpl_card, style="Card.TFrame")
        vlan_frame.pack(fill="both", expand=True)
        self.vlan_tree = ttk.Treeview(vlan_frame, columns=("id", "name"), show="headings", height=5)
        self.vlan_tree.heading("id", text="VLAN ID")
        self.vlan_tree.heading("name", text="Имя")
        self.vlan_tree.column("id", width=70, anchor="center")
        self.vlan_tree.column("name", width=160)
        self.vlan_tree.pack(side="left", fill="both", expand=True)

        vlan_btns = ttk.Frame(tpl_card, style="Card.TFrame", padding=(0, 4))
        vlan_btns.pack(fill="x")
        self.new_vlan_id = ttk.Entry(vlan_btns, width=7)
        self.new_vlan_id.pack(side="left", padx=(0, 4))
        self.new_vlan_name = ttk.Entry(vlan_btns, width=16)
        self.new_vlan_name.pack(side="left", padx=(0, 4))
        ttk.Button(vlan_btns, text="+ VLAN", command=self._add_vlan).pack(side="left", padx=2)
        ttk.Button(vlan_btns, text="-", width=3, command=self._del_vlan).pack(side="left")

        snmp_grid = ttk.Frame(tpl_card, style="Card.TFrame", padding=(0, 8))
        snmp_grid.pack(fill="x")
        self.snmp_vars = {}
        fields = [
            ("community_ro", "Community RO:"),
            ("trap_server", "Trap-сервер:"),
            ("location", "Location:"),
            ("contact", "Contact:"),
        ]
        for row_i, (key, label) in enumerate(fields):
            ttk.Label(snmp_grid, text=label, style="Card.TLabel").grid(row=row_i, column=0, sticky="w", pady=2)
            var = tk.StringVar()
            self.snmp_vars[key] = var
            ttk.Entry(snmp_grid, textvariable=var, width=26).grid(row=row_i, column=1, sticky="ew", padx=(6, 0), pady=2)
        snmp_grid.columnconfigure(1, weight=1)

        ttk.Button(tpl_card, text="Сохранить template.yaml", command=self._save_template).pack(anchor="e", pady=(6, 0))

        # Правая карточка — Устройства
        dev_card = ttk.Frame(main_pane, style="Card.TFrame", padding=10)
        main_pane.add(dev_card, weight=3)

        dev_hdr = ttk.Frame(dev_card, style="Card.TFrame")
        dev_hdr.pack(fill="x", pady=(0, 6))
        ttk.Label(dev_hdr, text="Целевые коммутаторы (двойной клик для редактирования)", style="Section.TLabel").pack(side="left")
        ttk.Button(dev_hdr, text="Сохранить inventory.yaml", command=self._save_inventory).pack(side="right", padx=2)
        ttk.Button(dev_hdr, text="- Удалить", command=self._del_device).pack(side="right", padx=2)
        ttk.Button(dev_hdr, text="+ Добавить", command=self._add_device_dialog).pack(side="right", padx=2)
        ttk.Button(dev_hdr, text="Настроить выбранный узел", command=self._run_selected_device).pack(side="right", padx=2)
        ttk.Button(dev_hdr, text="Проверить доступность (Pre-flight)", command=self._run_preflight).pack(side="right", padx=2)

        cols = ("hostname", "ip", "vendor", "model", "transport", "port", "status", "vlans", "time")
        self.dev_tree = ttk.Treeview(dev_card, columns=cols, show="headings", height=10)
        headers = {
            "hostname": ("Узел", 150),
            "ip": ("IP / Host", 100),
            "vendor": ("Вендор", 85),
            "model": ("Модель", 105),
            "transport": ("Транспорт", 80),
            "port": ("Порт", 55),
            "status": ("Статус", 90),
            "vlans": ("VLANs", 85),
            "time": ("Время", 60),
        }
        for c, (text, w) in headers.items():
            self.dev_tree.heading(c, text=text)
            self.dev_tree.column(c, width=w, anchor="center" if c in ("port", "status", "time") else "w")
        self.dev_tree.pack(fill="both", expand=True)
        self.dev_tree.bind("<Double-1>", self._edit_selected_device)
        self.dev_tree.bind("<<TreeviewSelect>>", self._on_device_select)

        # Нижняя панель с вкладками
        self.bottom_tabs = ttk.Notebook(self)
        self.bottom_tabs.pack(fill="both", expand=True, padx=12, pady=(0, 10))

        diff_tab = ttk.Frame(self.bottom_tabs, padding=6)
        cli_console_tab = ttk.Frame(self.bottom_tabs, padding=6)
        log_tab = ttk.Frame(self.bottom_tabs)
        cli_tab = ttk.Frame(self.bottom_tabs)
        bench_tab = ttk.Frame(self.bottom_tabs, style="Card.TFrame", padding=12)
        self.bottom_tabs.add(diff_tab, text="До / CLI / После")
        self.bottom_tabs.add(cli_console_tab, text="Встроенный CLI")
        self.bottom_tabs.add(log_tab, text="Лог выполнения")
        self.bottom_tabs.add(cli_tab, text="Весь CLI")
        self.bottom_tabs.add(bench_tab, text="Бенчмарк и итоги")

        # Встроенный интерактивный CLI-терминал
        self.term_output = tk.Text(cli_console_tab, height=10, bg="#0B1120", fg="#E2E8F0", font=("Consolas", 9), wrap="word")
        self.term_output.pack(fill="both", expand=True)
        self.term_output.insert("end", "NET-AUTO встроенный CLI. Введите 'help' для списка команд.\n")
        term_input_row = ttk.Frame(cli_console_tab, padding=(0, 6, 0, 0))
        term_input_row.pack(fill="x")
        ttk.Label(term_input_row, text="net-auto>", font=("Consolas", 10, "bold")).pack(side="left", padx=(0, 6))
        self.term_entry = ttk.Entry(term_input_row, font=("Consolas", 10))
        self.term_entry.pack(side="left", fill="x", expand=True)
        self.term_entry.bind("<Return>", self._exec_embedded_cli)
        ttk.Button(term_input_row, text="Выполнить", command=self._exec_embedded_cli).pack(side="left", padx=(6, 0))

        # 3-колоночный просмотр ДО / CLI / ПОСЛЕ
        diff_tab.columnconfigure(0, weight=1)
        diff_tab.columnconfigure(1, weight=1)
        diff_tab.columnconfigure(2, weight=1)
        diff_tab.rowconfigure(1, weight=1)

        ttk.Label(diff_tab, text="ДО (исходный коммутатор)", foreground="#B91C1C", font=("Segoe UI", 9, "bold")).grid(row=0, column=0, sticky="w", padx=4)
        ttk.Label(diff_tab, text="Отправленный CLI", foreground="#1D4ED8", font=("Segoe UI", 9, "bold")).grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(diff_tab, text="ПОСЛЕ (сверка show)", foreground="#15803D", font=("Segoe UI", 9, "bold")).grid(row=0, column=2, sticky="w", padx=4)

        self.before_text = tk.Text(diff_tab, height=10, bg="#0F172A", fg="#FCA5A5", font=("Consolas", 9), wrap="word")
        self.before_text.grid(row=1, column=0, sticky="nsew", padx=4, pady=4)
        self.diff_cli_text = tk.Text(diff_tab, height=10, bg="#0F172A", fg="#93C5FD", font=("Consolas", 9), wrap="word")
        self.diff_cli_text.grid(row=1, column=1, sticky="nsew", padx=4, pady=4)
        self.after_text = tk.Text(diff_tab, height=10, bg="#0F172A", fg="#86EFAC", font=("Consolas", 9), wrap="word")
        self.after_text.grid(row=1, column=2, sticky="nsew", padx=4, pady=4)

        self.log_text = tk.Text(log_tab, height=10, bg="#0F172A", fg="#E2E8F0", font=("Consolas", 9), wrap="word")
        self.log_text.pack(fill="both", expand=True)

        self.cli_text = tk.Text(cli_tab, height=10, bg="#0F172A", fg="#93C5FD", font=("Consolas", 9), wrap="word")
        self.cli_text.pack(fill="both", expand=True)

        self.bench_label = ttk.Label(
            bench_tab,
            text="Запустите настройку, чтобы увидеть сравнение времени (ручной ввод vs NET-AUTO).",
            style="Card.TLabel",
            font=("Segoe UI", 10),
        )
        self.bench_label.pack(anchor="w")

    def _load_initial_files(self):
        try:
            self.template_data = engine.load_yaml_file(os.path.join(BASE_DIR, "template.yaml"))
            self._refresh_template_ui()
        except Exception as exc:
            self._append_log(f"[WARN] Не удалось загрузить template.yaml: {exc}\n")

        try:
            inv = engine.load_yaml_file(os.path.join(BASE_DIR, "inventory.yaml"))
            self.devices = inv.get("devices", [])
            self._refresh_devices_tree()
        except Exception as exc:
            self._append_log(f"[WARN] Не удалось загрузить inventory.yaml: {exc}\n")

    def _refresh_template_ui(self):
        for item in self.vlan_tree.get_children():
            self.vlan_tree.delete(item)
        for v in self.template_data.get("vlans", []):
            self.vlan_tree.insert("", "end", values=(v["id"], v["name"]))
        snmp = self.template_data.get("snmp", {})
        for k, var in self.snmp_vars.items():
            var.set(str(snmp.get(k, "")))

    def _collect_template_from_ui(self):
        vlans = []
        for item in self.vlan_tree.get_children():
            vid, vname = self.vlan_tree.item(item, "values")
            vlans.append({"id": int(vid), "name": str(vname)})
        snmp = {k: var.get().strip() for k, var in self.snmp_vars.items()}
        snmp["version"] = "v2c"
        return {"vlans": vlans, "snmp": snmp}

    def _refresh_devices_tree(self, results_map=None):
        results_map = results_map or {}
        for item in self.dev_tree.get_children():
            self.dev_tree.delete(item)
        for d in self.devices:
            res = results_map.get(d["hostname"], {})
            status = res.get("status", "OFFLINE (sim)" if d.get("simulate_offline") else "READY")
            vlans = ",".join(str(x) for x in res.get("verified_vlans", [])) or "—"
            dur = f"{res['duration_sec']} с" if "duration_sec" in res else "—"
            self.dev_tree.insert(
                "",
                "end",
                values=(
                    d["hostname"],
                    d["ip"],
                    d["vendor"],
                    d.get("model", ""),
                    d["transport"],
                    d.get("port", 22),
                    status,
                    vlans,
                    dur,
                ),
            )

    def _add_vlan(self):
        try:
            vid = int(self.new_vlan_id.get().strip())
        except ValueError:
            messagebox.showerror("Ошибка", "VLAN ID должен быть числом (1..4094)")
            return
        vname = self.new_vlan_name.get().strip()
        if not vname:
            messagebox.showerror("Ошибка", "Введите имя VLAN")
            return
        self.vlan_tree.insert("", "end", values=(vid, vname))
        self.new_vlan_id.delete(0, "end")
        self.new_vlan_name.delete(0, "end")

    def _del_vlan(self):
        for sel in self.vlan_tree.selection():
            self.vlan_tree.delete(sel)

    def _save_template(self):
        tpl = self._collect_template_from_ui()
        errs = engine.validate_template(tpl)
        if errs:
            messagebox.showerror("Ошибка валидации", "\n".join(errs))
            return
        self.template_data = tpl
        with open(os.path.join(BASE_DIR, "template.yaml"), "w", encoding="utf-8") as f:
            f.write(dump_template_yaml(tpl))
        self._append_log("[INFO] Шаблон template.yaml сохранён.\n")

    def _save_inventory(self):
        with open(os.path.join(BASE_DIR, "inventory.yaml"), "w", encoding="utf-8") as f:
            f.write(dump_inventory_yaml(self.devices))
        self._append_log("[INFO] Инвентарь inventory.yaml сохранён.\n")

    def _del_device(self):
        sel = self.dev_tree.selection()
        if not sel:
            return
        host = self.dev_tree.item(sel[0], "values")[0]
        self.devices = [d for d in self.devices if d["hostname"] != host]
        self._refresh_devices_tree()

    def _add_device_dialog(self):
        self._open_device_editor(None)

    def _edit_selected_device(self, _event=None):
        sel = self.dev_tree.selection()
        if not sel:
            return
        host = self.dev_tree.item(sel[0], "values")[0]
        dev = next((d for d in self.devices if d["hostname"] == host), None)
        if dev:
            self._open_device_editor(dev)

    def _open_device_editor(self, dev):
        win = tk.Toplevel(self)
        win.title("Редактирование узла" if dev else "Новый коммутатор")
        win.geometry("360x290")
        win.transient(self)
        win.grab_set()

        vars_map = {
            "hostname": tk.StringVar(value=dev["hostname"] if dev else "SW-NEW-01"),
            "ip": tk.StringVar(value=dev["ip"] if dev else "10.20.1.20"),
            "vendor": tk.StringVar(value=dev["vendor"] if dev else "eltex"),
            "model": tk.StringVar(value=dev.get("model", "") if dev else "MES2324"),
            "transport": tk.StringVar(value=dev["transport"] if dev else "ssh"),
            "port": tk.StringVar(value=str(dev.get("port", 22)) if dev else "22"),
        }
        offline_var = tk.BooleanVar(value=bool(dev.get("simulate_offline")) if dev else False)

        frm = ttk.Frame(win, padding=14)
        frm.pack(fill="both", expand=True)

        labels = [("Hostname:", "hostname", None), ("IP / Console Host:", "ip", None), ("Вендор:", "vendor", VENDORS),
                  ("Модель:", "model", None), ("Транспорт:", "transport", TRANSPORTS), ("Порт:", "port", None)]
        for i, (lbl, key, choices) in enumerate(labels):
            ttk.Label(frm, text=lbl).grid(row=i, column=0, sticky="w", pady=4)
            if choices:
                ttk.Combobox(frm, textvariable=vars_map[key], values=choices, state="readonly", width=22).grid(row=i, column=1, sticky="ew")
            else:
                ttk.Entry(frm, textvariable=vars_map[key], width=25).grid(row=i, column=1, sticky="ew")

        ttk.Checkbutton(frm, text="Simulate Offline (для теста отказоустойчивости)", variable=offline_var).grid(
            row=len(labels), column=0, columnspan=2, sticky="w", pady=6
        )

        def save():
            new_dev = {
                "hostname": vars_map["hostname"].get().strip(),
                "ip": vars_map["ip"].get().strip(),
                "vendor": vars_map["vendor"].get().strip().lower(),
                "model": vars_map["model"].get().strip(),
                "transport": vars_map["transport"].get().strip().lower(),
                "port": int(vars_map["port"].get().strip() or 22),
                "simulate_offline": offline_var.get(),
            }
            if dev:
                dev.update(new_dev)
            else:
                self.devices.append(new_dev)
            self._refresh_devices_tree()
            win.destroy()

        ttk.Button(frm, text="Сохранить", style="Primary.TButton", command=save).grid(row=len(labels) + 1, column=0, columnspan=2, pady=8)

    def _launch_gns3(self):
        url = self.gns3_url_var.get().strip()
        self._append_log("[GNS3] Запуск GNS3, открытие проекта и старт узлов...\n")

        def worker():
            try:
                info = bootstrap_gns3(base_url=url, start_nodes=True)
                self.after(0, self._on_gns3_ready, info)
            except Exception as exc:
                self.after(0, lambda: messagebox.showerror("Ошибка автозапуска GNS3", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_gns3_ready(self, info):
        proj = info["project"]
        imported = info["devices"]
        if imported:
            self.devices = imported
            self.mode_var.set("gns3")
            self._refresh_devices_tree()
        self._append_log(
            f"[GNS3 v{info['version']}] Проект '{proj.get('name')}' открыт, запущено узлов: {len(imported)}.\n"
        )

    def _import_gns3(self):
        url = self.gns3_url_var.get().strip()
        try:
            client = GNS3Client(url)
            ver = client.get_version()
            proj = client.get_opened_project()
            if not proj:
                messagebox.showinfo("GNS3", "В GNS3 нет открытых проектов. Откройте проект в GNS3 и повторите.")
                return
            nodes = client.list_nodes(proj["project_id"])
            imported = nodes_to_inventory(nodes)
            if not imported:
                messagebox.showinfo("GNS3", f"В проекте '{proj['name']}' не найдено коммутаторов с Telnet-консолью.")
                return
            self.devices = imported
            self.mode_var.set("gns3")
            self._refresh_devices_tree()
            self._append_log(
                f"[GNS3 v{ver.get('version', '?')}] Импортировано {len(imported)} узлов из проекта '{proj['name']}'.\n"
            )
        except Exception as exc:
            messagebox.showerror("Ошибка GNS3", str(exc))

    def _preview_cli(self):
        tpl = self._collect_template_from_ui()
        errs = engine.validate_template(tpl)
        if errs:
            messagebox.showerror("Ошибка шаблона", "\n".join(errs))
            return
        self.cli_text.delete("1.0", "end")
        seen_vendors = set()
        for d in self.devices:
            v = d["vendor"].lower()
            if v in seen_vendors:
                continue
            seen_vendors.add(v)
            try:
                cmds = engine.render_commands(v, tpl, BASE_DIR)
                self.cli_text.insert("end", f"=== {v.upper()} (пример: {d['hostname']}) ===\n")
                self.cli_text.insert("end", "\n".join(cmds) + "\n\n")
            except Exception as exc:
                self.cli_text.insert("end", f"=== {v.upper()} ERROR: {exc} ===\n\n")

    def _append_log(self, text):
        self.log_text.insert("end", text)
        self.log_text.see("end")

    def _start_run(self, devices_override=None):
        if self.running:
            return
        tpl = self._collect_template_from_ui()
        self.running = True
        self.run_btn.configure(state="disabled")
        self.log_text.delete("1.0", "end")
        self._preview_cli()

        mode = self.mode_var.get()
        dry_run = self.dry_run_var.get()
        pilot = self.pilot_var.get() if devices_override is None else False
        gns3_url = self.gns3_url_var.get().strip()
        devices_copy = list(devices_override) if devices_override is not None else list(self.devices)

        def worker():
            stream = _StdoutRedirect(lambda s: self.after(0, self._append_log, s))
            old_stdout = sys.stdout
            sys.stdout = stream
            try:
                report = engine.execute_run(
                    base_dir=BASE_DIR,
                    mode=mode,
                    dry_run=dry_run,
                    show_cli=False,
                    pilot=pilot,
                    workers=4,
                    gns3_url=gns3_url,
                    template_override=tpl,
                    devices_override=devices_copy,
                )
                self.after(0, self._on_run_success, report)
            except Exception as exc:
                self.after(0, self._on_run_error, str(exc))
            finally:
                sys.stdout = old_stdout

        threading.Thread(target=worker, daemon=True).start()

    def _run_preflight(self):
        mode = self.mode_var.get()
        devices_copy = list(self.devices)
        self._append_log(f"[PRE-FLIGHT] Проверка доступности {len(devices_copy)} узлов (режим {mode})...\n")

        def worker():
            res = engine.preflight_check(devices_copy, mode=mode)
            self.after(0, self._on_preflight_done, res)

        threading.Thread(target=worker, daemon=True).start()

    def _on_preflight_done(self, preflight_res):
        com_ports = preflight_res.get("com_ports", [])
        dev_map = preflight_res.get("devices", {})
        for host, info in dev_map.items():
            self.results_map[host] = {
                "hostname": host,
                "status": info["status"],
                "reason": info["detail"],
                "verified_vlans": [],
            }
        self._refresh_devices_tree(self.results_map)
        online_cnt = sum(1 for v in dev_map.values() if v["online"])
        offline_cnt = len(dev_map) - online_cnt
        com_str = ", ".join(com_ports) if com_ports else "не обнаружены"
        self._append_log(
            f"[PRE-FLIGHT] Готово: ONLINE={online_cnt}, OFFLINE={offline_cnt} | COM-порты ПК: {com_str}\n"
        )

    def _run_selected_device(self):
        sel = self.dev_tree.selection()
        if not sel:
            messagebox.showinfo("Выбор узла", "Выберите коммутатор в таблице, чтобы настроить его отдельно.")
            return
        host = self.dev_tree.item(sel[0], "values")[0]
        dev = next((d for d in self.devices if d["hostname"] == host), None)
        if dev:
            self._start_run(devices_override=[dev])

    def _term_print(self, text):
        self.term_output.insert("end", text)
        self.term_output.see("end")

    def _exec_embedded_cli(self, _event=None):
        raw = self.term_entry.get().strip()
        if not raw:
            return
        self.term_entry.delete(0, "end")
        self._term_print(f"net-auto> {raw}\n")

        try:
            parts = shlex.split(raw)
        except ValueError as exc:
            self._term_print(f"[ERROR] {exc}\n")
            return

        cmd = parts[0].lower()
        args = parts[1:]

        if cmd == "help":
            self._term_print(
                "Доступные команды:\n"
                "  scan                     - Pre-flight проверка доступности узлов и COM-портов\n"
                "  run [--mode lab|gns3|real|mock] [--dry-run] [--pilot] [--limit X] - запуск настройки\n"
                "  show cli                 - вывести сгенерированный CLI для текущих устройств\n"
                "  gns3 list                - показать проекты и узлы GNS3\n"
                "  clear                    - очистить консоль\n"
            )
            return
        if cmd == "clear":
            self.term_output.delete("1.0", "end")
            return
        if cmd == "scan":
            res = engine.preflight_check(self.devices, mode=self.mode_var.get())
            self._on_preflight_done(res)
            self._term_print(f"COM-порты: {res['com_ports'] or 'нет'}\n")
            for h, info in res["devices"].items():
                self._term_print(f"  {h:<22} [{info['status']}] {info['detail']}\n")
            return
        if cmd == "show" and args and args[0].lower() == "cli":
            tpl = self._collect_template_from_ui()
            for d in self.devices:
                cmds = engine.render_commands(d["vendor"], tpl, BASE_DIR)
                self._term_print(f"--- {d['hostname']} ({d['vendor']}) ---\n" + "\n".join(cmds) + "\n")
            return
        if cmd == "gns3" and args and args[0].lower() == "list":
            try:
                client = GNS3Client(self.gns3_url_var.get().strip())
                for p in client.list_projects():
                    self._term_print(f"  [{p.get('status')}] {p.get('name')} ({p.get('project_id')})\n")
            except Exception as exc:
                self._term_print(f"[ERROR] {exc}\n")
            return
        if cmd == "run":
            mode = self.mode_var.get()
            dry = "--dry-run" in args
            pilot = "--pilot" in args
            limit = None
            if "--mode" in args:
                idx = args.index("--mode")
                if idx + 1 < len(args):
                    mode = args[idx + 1]
            if "--limit" in args:
                idx = args.index("--limit")
                if idx + 1 < len(args):
                    limit = args[idx + 1]
            tpl = self._collect_template_from_ui()
            devices_copy = list(self.devices)

            def cli_worker():
                stream = _StdoutRedirect(lambda s: self.after(0, self._term_print, s))
                old_stdout = sys.stdout
                sys.stdout = stream
                try:
                    rep = engine.execute_run(
                        base_dir=BASE_DIR,
                        mode=mode,
                        dry_run=dry,
                        pilot=pilot,
                        limit=limit,
                        gns3_url=self.gns3_url_var.get().strip(),
                        template_override=tpl,
                        devices_override=devices_copy,
                    )
                    self.after(0, self._on_run_success, rep)
                except Exception as exc:
                    self.after(0, self._term_print, f"[ERROR] {exc}\n")
                finally:
                    sys.stdout = old_stdout

            threading.Thread(target=cli_worker, daemon=True).start()
            return

        self._term_print(f"Неизвестная команда '{cmd}'. Введите 'help'.\n")

    def _on_run_success(self, report):
        self.running = False
        self.run_btn.configure(state="normal")
        self.results_map = {r["hostname"]: r for r in report.get("results", [])}
        self._refresh_devices_tree(self.results_map)
        children = self.dev_tree.get_children()
        if children:
            self.dev_tree.selection_set(children[0])
            self._show_device_diff(self.dev_tree.item(children[0], "values")[0])
        s = report["summary"]
        target_txt = "ЦЕЛЬ (< 2 мин) ВЫПОЛНЕНА" if s["under_2_min_target_met"] else "ПРЕВЫШЕН ЛИМИТ 2 МИН"
        self.bench_label.configure(
            text=(
                f"Режим: {report['mode']}\n"
                f"Успешно: {s['success']} / {s['total_devices']} | Ошибок: {s['errors']}\n"
                f"Время NET-AUTO: {s['total_time_sec']} с\n"
                f"Оценка ручной настройки (~8 мин/устройство): {s['manual_baseline_est_min']} мин\n"
                f"Ускорение: {s['speedup_factor']}x | Статус: {target_txt}"
            )
        )

    def _on_device_select(self, _event=None):
        sel = self.dev_tree.selection()
        if not sel:
            return
        host = self.dev_tree.item(sel[0], "values")[0]
        self._show_device_diff(host)

    def _show_device_diff(self, host):
        res = self.results_map.get(host)
        for box in (self.before_text, self.diff_cli_text, self.after_text):
            box.delete("1.0", "end")
        if not res:
            self.before_text.insert("end", "Нажмите 'Запустить настройку', чтобы увидеть состояние ДО.")
            return
        self.before_text.insert("end", res.get("before_show") or "Нет данных (узел недоступен или режим dry-run)")
        self.diff_cli_text.insert("end", "\n".join(res.get("commands", [])) or "—")
        self.after_text.insert("end", res.get("after_show") or res.get("reason", "—"))

    def _preset_lab_error(self):
        self.template_data = engine.load_yaml_file(os.path.join(BASE_DIR, "labs", "lab3_validation_error", "template_bad.yaml"))
        self._refresh_template_ui()
        self.mode_var.set("lab")
        self.dry_run_var.set(True)
        self.pilot_var.set(False)
        self.bottom_tabs.select(1)
        self._start_run()

    def _preset_lab_pilot(self):
        self.template_data = engine.load_yaml_file(os.path.join(BASE_DIR, "labs", "lab1_pilot", "template.yaml"))
        inv = engine.load_yaml_file(os.path.join(BASE_DIR, "labs", "lab1_pilot", "inventory.yaml"))
        self.devices = inv.get("devices", [])
        self.results_map = {}
        self._refresh_template_ui()
        self._refresh_devices_tree()
        self.mode_var.set("lab")
        self.dry_run_var.set(True)
        self.pilot_var.set(True)
        self.bottom_tabs.select(0)
        self._start_run()

    def _preset_lab_full(self):
        self.template_data = engine.load_yaml_file(os.path.join(BASE_DIR, "template.yaml"))
        inv = engine.load_yaml_file(os.path.join(BASE_DIR, "inventory.yaml"))
        self.devices = inv.get("devices", [])
        self.results_map = {}
        self._refresh_template_ui()
        self._refresh_devices_tree()
        self.mode_var.set("lab")
        self.dry_run_var.set(False)
        self.pilot_var.set(False)
        self.bottom_tabs.select(0)
        self._start_run()

    def _on_run_error(self, err_msg):
        self.running = False
        self.run_btn.configure(state="normal")
        self._append_log(f"\n[FATAL] {err_msg}\n")
        messagebox.showerror("Ошибка выполнения", err_msg)

    def _open_html_report(self):
        html_path = os.path.join(BASE_DIR, "report.html")
        if os.path.exists(html_path):
            webbrowser.open(f"file:///{html_path.replace(os.sep, '/')}")
        else:
            messagebox.showinfo("Отчёт", "Сначала запустите настройку, чтобы сформировать report.html.")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        engine.main()
    else:
        app = NetAutoGUI()
        app.mainloop()
