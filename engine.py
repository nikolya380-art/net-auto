#!/usr/bin/env python3
"""
NET-AUTO MVP v0.2
Автоматическая мультивендорная настройка VLAN и SNMP на группе коммутаторов
по единому YAML-шаблону.

Поддерживает:
- Валидацию YAML-шаблона и инвентаря (FMEA-контроль перед запуском)
- Пилотный режим (--pilot) и предпросмотр (--dry-run)
- Режим виртуального TCP/CLI-стенда (--mode lab) без внешних зависимостей
- Реальный режим через Netmiko (--mode real) по SSH / Telnet / Serial (COM)
- Автоматическую сверку конфигурации через show-команды и отчёты JSON + HTML
"""

import argparse
import html
import ipaddress
import json
import os
import re
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from lab_emulator import LabEnvironment, VENDOR_SHOW_COMMANDS
from gns3_client import GNS3Client, nodes_to_inventory, run_gns3_console_session
from gns3_launcher import bootstrap_gns3


def _dump_inventory_yaml(devices):
    lines = ["# Список целевых коммутаторов (импортировано из GNS3)", "devices:"]
    for d in devices:
        lines.append(f'  - hostname: "{d["hostname"]}"')
        lines.append(f'    ip: "{d["ip"]}"')
        lines.append(f'    vendor: "{d["vendor"]}"')
        lines.append(f'    model: "{d.get("model", "")}"')
        lines.append(f'    transport: "{d["transport"]}"')
        lines.append(f'    port: {int(d.get("port", 22))}')
        offline_str = "true" if d.get("simulate_offline") else "false"
        lines.append(f"    simulate_offline: {offline_str}")
        lines.append("")
    return "\n".join(lines)


def handle_gns3_cli_commands(base_dir, gns3_url, gns3_project, do_list=False, do_import=False, vendor_map=None, gns3_user=None, gns3_pass=None):
    """CLI-команды для просмотра и импорта узлов из GNS3 без запуска GUI."""
    client = GNS3Client(
        gns3_url,
        username=gns3_user or os.environ.get("GNS3_USER"),
        password=gns3_pass or os.environ.get("GNS3_PASS"),
    )
    ver = client.get_version()
    projects = client.list_projects()
    print(f"GNS3 Server v{ver.get('version', '?')} ({gns3_url}) | Проектов: {len(projects)}")
    if do_list:
        for p in projects:
            print(f" - [{p.get('status', '?')}] {p.get('name')} (id={p.get('project_id')})")
            if p.get("status") == "opened" or (gns3_project and gns3_project in (p.get("name"), p.get("project_id"))):
                nodes = client.list_nodes(p["project_id"])
                devs = nodes_to_inventory(nodes)
                for d in devs:
                    state = "stopped" if d.get("simulate_offline") else "started"
                    print(f"     * {d['hostname']} | vendor={d['vendor']} | console={d['ip']}:{d['port']} | {state}")
    if do_import:
        proj = client.get_opened_project(gns3_project)
        if not proj:
            raise ValueError("В GNS3 нет открытых проектов для импорта.")
        devs = nodes_to_inventory(client.list_nodes(proj["project_id"]))
        if vendor_map:
            for d in devs:
                if d["hostname"] in vendor_map:
                    d["vendor"] = vendor_map[d["hostname"]].lower()
        inv_path = os.path.join(base_dir, "inventory.yaml")
        with open(inv_path, "w", encoding="utf-8") as f:
            f.write(_dump_inventory_yaml(devs))
        print(f"Импортировано {len(devs)} узлов из проекта '{proj['name']}' в {inv_path}")

try:
    import yaml
    HAS_YAML = True
except ImportError:
    HAS_YAML = False

try:
    from jinja2 import Template
    HAS_JINJA2 = True
except ImportError:
    HAS_JINJA2 = False

try:
    from netmiko import ConnectHandler
    HAS_NETMIKO = True
except ImportError:
    HAS_NETMIKO = False


NETMIKO_DEVICE_MAP = {
    ("cisco", "ssh"): "cisco_ios",
    ("cisco", "telnet"): "cisco_ios_telnet",
    ("cisco", "serial"): "cisco_ios_serial",
    ("eltex", "ssh"): "eltex",
    ("eltex", "telnet"): "eltex_telnet",
    ("zelax", "ssh"): "generic",
    ("zelax", "telnet"): "generic_telnet",
    ("zelax", "serial"): "generic_termserver_telnet",
    ("str", "ssh"): "huawei",
    ("str", "telnet"): "huawei_telnet",
    ("aksten", "ssh"): "dlink_ds",
    ("aksten", "telnet"): "dlink_ds_telnet",
    ("signaltek", "ssh"): "cisco_ios",
    ("signaltek", "telnet"): "cisco_ios_telnet",
}

SUPPORTED_TRANSPORTS = ("ssh", "telnet", "serial")


def _strip_yaml_comment(line):
    in_quote = None
    for idx, ch in enumerate(line):
        if ch in ('"', "'"):
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == "#" and in_quote is None:
            return line[:idx]
    return line


def _parse_scalar(val):
    val = val.strip()
    if not val:
        return ""
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"-?\d+", val):
        return int(val)
    return val


def parse_simple_yaml(raw_text):
    """Встроенный парсер YAML для структур вида template.yaml и inventory.yaml."""
    root = {}
    current_section = None
    current_list_item = None

    for raw_line in raw_text.splitlines():
        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip():
            continue

        indent = len(cleaned) - len(cleaned.lstrip(" "))
        stripped = cleaned.strip()

        if indent == 0 and stripped.endswith(":"):
            key = stripped[:-1].strip()
            root[key] = None
            current_section = key
            current_list_item = None
            continue

        if current_section is None:
            continue

        if stripped.startswith("- "):
            if root[current_section] is None:
                root[current_section] = []
            item_body = stripped[2:].strip()
            item = {}
            if ":" in item_body:
                k, v = item_body.split(":", 1)
                item[k.strip()] = _parse_scalar(v)
            root[current_section].append(item)
            current_list_item = item
            continue

        if ":" in stripped:
            k, v = stripped.split(":", 1)
            k, v = k.strip(), _parse_scalar(v)
            if current_list_item is not None and indent >= 4:
                current_list_item[k] = v
            else:
                if root[current_section] is None:
                    root[current_section] = {}
                root[current_section][k] = v
                current_list_item = None

    return root


def load_yaml_file(path):
    if not os.path.exists(path):
        raise FileNotFoundError(f"Файл конфигурации не найден: {path}")
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    if HAS_YAML:
        return yaml.safe_load(content)
    return parse_simple_yaml(content)


def validate_template(template_data):
    """Проверка корректности шаблона VLAN и SNMP (предотвращение массовых ошибок)."""
    errors = []
    if not isinstance(template_data, dict):
        return ["Шаблон должен быть YAML-словарём"]

    vlans = template_data.get("vlans")
    if not isinstance(vlans, list) or not vlans:
        errors.append("Секция 'vlans' должна содержать хотя бы один VLAN")
    else:
        seen_ids = set()
        for idx, v in enumerate(vlans, 1):
            vid = v.get("id")
            vname = str(v.get("name", "")).strip()
            if not isinstance(vid, int) or not (1 <= vid <= 4094):
                errors.append(f"VLAN #{idx}: некорректный ID '{vid}' (допустимо 1..4094)")
            elif vid in seen_ids:
                errors.append(f"VLAN #{idx}: дублирующийся ID {vid}")
            seen_ids.add(vid)

            if not vname or re.search(r"\s", vname):
                errors.append(f"VLAN #{idx} (id={vid}): имя '{vname}' не должно быть пустым или содержать пробелы")

    snmp = template_data.get("snmp")
    if not isinstance(snmp, dict):
        errors.append("Отсутствует секция 'snmp'")
    else:
        if not str(snmp.get("community_ro", "")).strip():
            errors.append("SNMP: не задан 'community_ro'")
        trap_ip = str(snmp.get("trap_server", "")).strip()
        try:
            ipaddress.ip_address(trap_ip)
        except ValueError:
            errors.append(f"SNMP: некорректный IP trap_server '{trap_ip}'")

    return errors


def validate_inventory(inventory_data, base_dir):
    """Проверка корректности списка устройств и наличия профилей вендоров."""
    errors = []
    if not isinstance(inventory_data, dict):
        return ["Инвентарь должен быть YAML-словарём"]

    devices = inventory_data.get("devices")
    if not isinstance(devices, list) or not devices:
        return ["Секция 'devices' пуста или отсутствует"]

    seen_hosts = set()
    for idx, dev in enumerate(devices, 1):
        host = str(dev.get("hostname", "")).strip()
        if not host:
            errors.append(f"Устройство #{idx}: пустой hostname")
        elif host in seen_hosts:
            errors.append(f"Устройство #{idx}: дублирующийся hostname '{host}'")
        seen_hosts.add(host)

        ip_str = str(dev.get("ip", "")).strip()
        try:
            ipaddress.ip_address(ip_str)
        except ValueError:
            errors.append(f"{host or idx}: некорректный IP '{ip_str}'")

        vendor = str(dev.get("vendor", "")).strip().lower()
        profile_path = os.path.join(base_dir, "profiles", f"{vendor}.j2")
        if not vendor or not os.path.exists(profile_path):
            errors.append(f"{host or idx}: не найден профиль вендора 'profiles/{vendor}.j2'")

        transport = str(dev.get("transport", "")).strip().lower()
        if transport not in SUPPORTED_TRANSPORTS:
            errors.append(f"{host or idx}: неподдерживаемый транспорт '{transport}' (ожидается {SUPPORTED_TRANSPORTS})")

    return errors


def render_fallback_j2(raw_text, context):
    """Легковесный рендер Jinja2-циклов и переменных без внешних пакетов."""
    def replace_loop(match):
        var_name = match.group(1)
        list_name = match.group(2)
        body = match.group(3)
        out = []
        for item in context.get(list_name, []):
            chunk = body
            for k, v in item.items():
                chunk = chunk.replace("{{ " + f"{var_name}.{k}" + " }}", str(v))
            out.append(chunk)
        return "".join(out)

    rendered = re.sub(
        r"\{% for (\w+) in (\w+) %\}(.*?)\{% endfor %\}",
        replace_loop,
        raw_text,
        flags=re.DOTALL,
    )
    snmp = context.get("snmp", {})
    for k, v in snmp.items():
        rendered = rendered.replace("{{ " + f"snmp.{k}" + " }}", str(v))
    return [line for line in rendered.strip().splitlines() if line.strip()]


def render_commands(vendor, template_data, base_dir):
    profile_path = os.path.join(base_dir, "profiles", f"{vendor.lower()}.j2")
    if not os.path.exists(profile_path):
        raise ValueError(f"Профиль синтаксиса для вендора '{vendor}' не найден ({profile_path})")

    with open(profile_path, "r", encoding="utf-8") as f:
        raw_j2 = f.read()

    if HAS_JINJA2:
        text = Template(raw_j2).render(**template_data)
        return [line for line in text.strip().splitlines() if line.strip()]
    return render_fallback_j2(raw_j2, template_data)


def verify_show_output(show_vlan_out, show_snmp_out, template_data):
    """Сверка фактического вывода show vlan и show snmp с целевым шаблоном."""
    verified_vlans = []
    missing_vlans = []
    for v in template_data.get("vlans", []):
        vid = v["id"]
        vname = v["name"]
        if re.search(rf"\b{vid}\b", show_vlan_out) and vname in show_vlan_out:
            verified_vlans.append(vid)
        else:
            missing_vlans.append(vid)

    snmp = template_data.get("snmp", {})
    comm_ok = snmp.get("community_ro", "") in show_snmp_out
    trap_ok = snmp.get("trap_server", "") in show_snmp_out
    snmp_ok = comm_ok and trap_ok
    return verified_vlans, missing_vlans, snmp_ok


def _read_until_prompt(sock, prompt_chars=("# ", "> "), timeout=3.0):
    sock.settimeout(timeout)
    chunks = []
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        try:
            data = sock.recv(4096)
        except socket.timeout:
            break
        if not data:
            break
        text = data.decode("utf-8", errors="replace")
        chunks.append(text)
        joined = "".join(chunks)
        if any(joined.rstrip(" ").endswith(p.strip()) for p in prompt_chars):
            break
    return "".join(chunks)


def run_lab_session(device, commands, template_data, lab_ports, dry_run=False):
    """Реальная TCP/CLI-сессия против виртуального стенда коммутаторов."""
    t0 = time.perf_counter()
    hostname = device["hostname"]
    vendor = device["vendor"].lower()
    transport = device["transport"].upper()

    if dry_run:
        time.sleep(0.05)
        return {
            "hostname": hostname,
            "ip": device["ip"],
            "vendor": vendor.upper(),
            "model": device["model"],
            "transport": transport,
            "status": "DRY_RUN_OK",
            "reason": "YAML провалидирован, CLI сгенерирован (dry-run)",
            "commands_count": len(commands),
            "verified_vlans": [v["id"] for v in template_data.get("vlans", [])],
            "snmp_verified": True,
            "duration_sec": round(time.perf_counter() - t0, 3),
        }

    port = lab_ports.get(hostname)
    if device.get("simulate_offline") or port is None:
        time.sleep(0.15)
        return {
            "hostname": hostname,
            "ip": device["ip"],
            "vendor": vendor.upper(),
            "model": device["model"],
            "transport": transport,
            "status": "ERROR",
            "reason": f"ConnectionTimeout: узел недоступен по {transport} ({device['ip']}:{device.get('port', 22)})",
            "commands_count": len(commands),
            "verified_vlans": [],
            "snmp_verified": False,
            "duration_sec": round(time.perf_counter() - t0, 3),
        }

    with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
        _read_until_prompt(sock)
        show_vlan_cmd, show_snmp_cmd = VENDOR_SHOW_COMMANDS.get(vendor, ("show vlan", "show snmp"))

        sock.sendall((show_vlan_cmd + "\n").encode("utf-8"))
        before_vlan_out = _read_until_prompt(sock)
        sock.sendall((show_snmp_cmd + "\n").encode("utf-8"))
        before_snmp_out = _read_until_prompt(sock)

        for cmd in commands:
            sock.sendall((cmd + "\n").encode("utf-8"))
            _read_until_prompt(sock)

        sock.sendall((show_vlan_cmd + "\n").encode("utf-8"))
        show_vlan_out = _read_until_prompt(sock)

        sock.sendall((show_snmp_cmd + "\n").encode("utf-8"))
        show_snmp_out = _read_until_prompt(sock)

        sock.sendall(b"__close__\n")

    verified_vlans, missing_vlans, snmp_ok = verify_show_output(show_vlan_out, show_snmp_out, template_data)
    ok = (not missing_vlans) and snmp_ok
    reason = (
        f"Применено по TCP-стенду ({transport}); сверка '{show_vlan_cmd}' и '{show_snmp_cmd}' пройдена"
        if ok
        else f"Ошибка сверки: missing_vlans={missing_vlans}, snmp_ok={snmp_ok}"
    )

    return {
        "hostname": hostname,
        "ip": device["ip"],
        "vendor": vendor.upper(),
        "model": device["model"],
        "transport": transport,
        "status": "OK" if ok else "ERROR",
        "reason": reason,
        "commands_count": len(commands),
        "commands": commands,
        "before_show": f"$ {show_vlan_cmd}\n{before_vlan_out.strip()}\n\n$ {show_snmp_cmd}\n{before_snmp_out.strip()}",
        "after_show": f"$ {show_vlan_cmd}\n{show_vlan_out.strip()}\n\n$ {show_snmp_cmd}\n{show_snmp_out.strip()}",
        "verified_vlans": verified_vlans,
        "snmp_verified": snmp_ok,
        "duration_sec": round(time.perf_counter() - t0, 3),
    }


def run_real_session(device, commands, template_data, dry_run=False):
    """Реальное подключение к физическому/GNS3/EVE-NG коммутатору через Netmiko."""
    t0 = time.perf_counter()
    hostname = device["hostname"]
    vendor = device["vendor"].lower()
    transport = device["transport"].lower()

    if dry_run:
        return {
            "hostname": hostname,
            "ip": device["ip"],
            "vendor": vendor.upper(),
            "model": device["model"],
            "transport": transport.upper(),
            "status": "DRY_RUN_OK",
            "reason": "YAML провалидирован, CLI сгенерирован (dry-run)",
            "commands_count": len(commands),
            "verified_vlans": [v["id"] for v in template_data.get("vlans", [])],
            "snmp_verified": True,
            "duration_sec": round(time.perf_counter() - t0, 3),
        }

    if not HAS_NETMIKO:
        raise RuntimeError("Пакет 'netmiko' не установлен. Установите: pip install netmiko")

    device_type = NETMIKO_DEVICE_MAP.get((vendor, transport))
    if not device_type:
        raise ValueError(f"Нет Netmiko-драйвера для ({vendor}, {transport})")

    username = device.get("username") or os.environ.get("NETAUTO_USER", "admin")
    password = device.get("password") or os.environ.get("NETAUTO_PASS", "admin")

    conn_params = {
        "device_type": device_type,
        "username": username,
        "password": password,
        "timeout": 10,
    }
    if transport == "serial":
        conn_params["serial_settings"] = {
            "port": device.get("serial_port", "COM1"),
            "baudrate": int(device.get("port", 9600)),
        }
    else:
        conn_params["host"] = device["ip"]
        conn_params["port"] = int(device.get("port", 22 if transport == "ssh" else 23))

    with ConnectHandler(**conn_params) as conn:
        conn.send_config_set(commands)
        try:
            conn.save_config()
        except NotImplementedError:
            pass
        show_vlan_cmd, show_snmp_cmd = VENDOR_SHOW_COMMANDS.get(vendor, ("show vlan", "show snmp"))
        show_vlan_out = conn.send_command(show_vlan_cmd)
        show_snmp_out = conn.send_command(show_snmp_cmd)

    verified_vlans, missing_vlans, snmp_ok = verify_show_output(show_vlan_out, show_snmp_out, template_data)
    ok = (not missing_vlans) and snmp_ok
    return {
        "hostname": hostname,
        "ip": device["ip"],
        "vendor": vendor.upper(),
        "model": device["model"],
        "transport": transport.upper(),
        "status": "OK" if ok else "ERROR",
        "reason": "Конфигурация применена и подтверждена show" if ok else f"Несоответствие show: {missing_vlans}",
        "commands_count": len(commands),
        "verified_vlans": verified_vlans,
        "snmp_verified": snmp_ok,
        "duration_sec": round(time.perf_counter() - t0, 3),
    }


def simulate_device_session(device, commands, template_data, dry_run=False):
    """Быстрая локальная имитация (режим --mode mock)."""
    t0 = time.perf_counter()
    time.sleep(0.15)
    if device.get("simulate_offline"):
        return {
            "hostname": device["hostname"],
            "ip": device["ip"],
            "vendor": device["vendor"].upper(),
            "model": device["model"],
            "transport": device["transport"].upper(),
            "status": "ERROR",
            "reason": "ConnectionTimeout: узел недоступен по " + device["transport"].upper(),
            "commands_count": len(commands),
            "verified_vlans": [],
            "snmp_verified": False,
            "duration_sec": round(time.perf_counter() - t0, 3),
        }
    if not dry_run:
        time.sleep(0.10)
    return {
        "hostname": device["hostname"],
        "ip": device["ip"],
        "vendor": device["vendor"].upper(),
        "model": device["model"],
        "transport": device["transport"].upper(),
        "status": "DRY_RUN_OK" if dry_run else "OK",
        "reason": "Сгенерировано и проверено (dry-run)" if dry_run else "Конфигурация применена, show vlan / show snmp совпали",
        "commands_count": len(commands),
        "verified_vlans": [v["id"] for v in template_data.get("vlans", [])],
        "snmp_verified": True,
        "duration_sec": round(time.perf_counter() - t0, 3),
    }


def write_html_report(report, html_path):
    """Формирование наглядного HTML-отчёта с блоком До / CLI / После для демонстрации."""
    summary = report["summary"]
    rows = []
    for idx, r in enumerate(report["results"]):
        badge_cls = "ok" if r["status"] in ("OK", "DRY_RUN_OK") else "err"
        vlans_str = ", ".join(str(v) for v in r.get("verified_vlans", [])) or "—"
        before_txt = html.escape(r.get("before_show") or "Нет данных (узел недоступен или режим dry-run)")
        cli_txt = html.escape("\n".join(r.get("commands", [])) or "—")
        after_txt = html.escape(r.get("after_show") or r.get("reason", "—"))
        open_attr = " open" if idx == 0 else ""

        rows.append(
            f"<tr>"
            f"<td><b>{html.escape(r['hostname'])}</b></td>"
            f"<td>{html.escape(r['ip'])}</td>"
            f"<td>{html.escape(r['vendor'])}</td>"
            f"<td>{html.escape(r.get('model', ''))}</td>"
            f"<td>{html.escape(r.get('transport', ''))}</td>"
            f"<td><span class='badge {badge_cls}'>{html.escape(r['status'])}</span></td>"
            f"<td>{html.escape(vlans_str)}</td>"
            f"<td>{'Да' if r.get('snmp_verified') else 'Нет'}</td>"
            f"<td>{r.get('duration_sec', 0)} с</td>"
            f"<td>{html.escape(r.get('reason', ''))}</td>"
            f"</tr>"
            f"<tr class='diff-row'><td colspan='10'>"
            f"<details{open_attr}><summary>Показать состояние ДО / CLI-команды / ПОСЛЕ для {html.escape(r['hostname'])} ({html.escape(r['vendor'])})</summary>"
            f"<div class='diff-grid'>"
            f"<div class='term before'><div class='term-title'>ДО (исходный коммутатор)</div><pre>{before_txt}</pre></div>"
            f"<div class='term cli'><div class='term-title'>Отправленный CLI ({r.get('commands_count', 0)} команд)</div><pre>{cli_txt}</pre></div>"
            f"<div class='term after'><div class='term-title'>ПОСЛЕ (сверка show)</div><pre>{after_txt}</pre></div>"
            f"</div></details></td></tr>"
        )

    doc = f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>NET-AUTO — Отчёт настройки коммутаторов (До / После)</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 24px; background: #f4f7fb; color: #16243d; }}
  h1 {{ margin-bottom: 4px; color: #0b3b8c; }}
  .meta {{ color: #4b5d7a; margin-bottom: 18px; }}
  .cards {{ display: flex; gap: 14px; flex-wrap: wrap; margin-bottom: 18px; }}
  .card {{ background: #fff; border-radius: 10px; padding: 14px 18px; box-shadow: 0 2px 6px rgba(0,0,0,.06); min-width: 165px; }}
  .card .label {{ font-size: 12px; color: #5b6d8a; text-transform: uppercase; }}
  .card .val {{ font-size: 24px; font-weight: 700; margin-top: 4px; color: #0b3b8c; }}
  .compare-box {{ display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-bottom: 20px; }}
  .cmp {{ background: #fff; border-radius: 10px; padding: 14px 18px; box-shadow: 0 2px 6px rgba(0,0,0,.06); border-left: 5px solid #cbd5e1; }}
  .cmp.manual {{ border-left-color: #dc2626; }}
  .cmp.auto {{ border-left-color: #16a34a; }}
  .cmp h3 {{ margin: 0 0 6px 0; font-size: 15px; }}
  .cmp ul {{ margin: 0; padding-left: 18px; font-size: 13px; color: #334155; }}
  table {{ width: 100%; border-collapse: collapse; background: #fff; border-radius: 10px; overflow: hidden; box-shadow: 0 2px 6px rgba(0,0,0,.06); }}
  th {{ background: #0b3b8c; color: #fff; text-align: left; padding: 10px 12px; font-size: 13px; }}
  td {{ padding: 10px 12px; border-bottom: 1px solid #e7edf6; font-size: 13px; }}
  .diff-row td {{ background: #f8fafc; padding: 6px 12px 10px 12px; }}
  details summary {{ cursor: pointer; font-weight: 600; color: #0b3b8c; font-size: 12.5px; }}
  .diff-grid {{ display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 10px; margin-top: 8px; }}
  .term {{ background: #0f172a; color: #e2e8f0; border-radius: 8px; padding: 10px; overflow-x: auto; }}
  .term-title {{ font-size: 11px; font-weight: 700; text-transform: uppercase; margin-bottom: 6px; color: #94a3b8; }}
  .term.before .term-title {{ color: #fca5a5; }}
  .term.cli .term-title {{ color: #93c5fd; }}
  .term.after .term-title {{ color: #86efac; }}
  .term pre {{ margin: 0; font-family: Consolas, monospace; font-size: 11.5px; white-space: pre-wrap; }}
  .badge {{ padding: 3px 8px; border-radius: 6px; font-weight: 600; font-size: 12px; }}
  .badge.ok {{ background: #dcfce7; color: #166534; }}
  .badge.err {{ background: #fee2e2; color: #991b1b; }}
</style>
</head>
<body>
  <h1>NET-AUTO — Наглядный отчёт (До / После)</h1>
  <div class="meta">Режим: <b>{html.escape(report['mode'])}</b> | Время: {html.escape(report['timestamp'])}</div>
  <div class="cards">
    <div class="card"><div class="label">Устройств</div><div class="val">{summary['total_devices']}</div></div>
    <div class="card"><div class="label">Успешно</div><div class="val">{summary['success']}</div></div>
    <div class="card"><div class="label">Ошибок</div><div class="val">{summary['errors']}</div></div>
    <div class="card"><div class="label">Время NET-AUTO</div><div class="val">{summary['total_time_sec']} с</div></div>
    <div class="card"><div class="label">Ручная оценка</div><div class="val">{summary['manual_baseline_est_min']} мин</div></div>
    <div class="card"><div class="label">Ускорение</div><div class="val">{summary['speedup_factor']}x</div></div>
  </div>
  <div class="compare-box">
    <div class="cmp manual">
      <h3>ДО (ручная настройка)</h3>
      <ul>
        <li>~{summary['manual_baseline_est_min']} мин на {summary['total_devices']} устройств (вход на каждый коммутатор отдельно)</li>
        <li>Разный синтаксис 6 вендоров вручную, высокий риск опечаток</li>
        <li>Нет автоматической сверки <code>show</code> и единого отчёта</li>
      </ul>
    </div>
    <div class="cmp auto">
      <h3>ПОСЛЕ (NET-AUTO)</h3>
      <ul>
        <li><b>{summary['total_time_sec']} с</b> на всю группу из единого YAML-шаблона</li>
        <li>Автогенерация CLI под Eltex, Zelax, STR, Signaltek, Aksten, Cisco</li>
        <li>Автосверка <code>show vlan</code> и <code>show snmp</code> + изоляция отказов</li>
      </ul>
    </div>
  </div>
  <table>
    <thead>
      <tr>
        <th>Узел</th><th>IP</th><th>Вендор</th><th>Модель</th><th>Транспорт</th>
        <th>Статус</th><th>VLAN</th><th>SNMP</th><th>Время</th><th>Детали</th>
      </tr>
    </thead>
    <tbody>
      {"".join(rows)}
    </tbody>
  </table>
</body>
</html>
"""
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(doc)


def list_available_com_ports():
    """Возвращает список доступных COM-портов на ПК (если установлен pyserial)."""
    try:
        from serial.tools import list_ports
        return [p.device for p in list_ports.comports()]
    except Exception:
        return []


def preflight_check(devices, mode="lab"):
    """
    Быстрая предпроверка доступности узлов (Pre-flight) без сканирования всей подсети.
    Проверяет только целевые IP/порты из списка устройств и локальные COM-порты.
    """
    com_ports = list_available_com_ports()

    def check_one(dev):
        host = dev["hostname"]
        ip = dev.get("ip", "")
        transport = str(dev.get("transport", "ssh")).lower()
        port = int(dev.get("port", 22 if transport == "ssh" else 23))

        if mode in ("lab", "mock"):
            online = not bool(dev.get("simulate_offline"))
            detail = "Виртуальный стенд готов" if online else "Узел офлайн (нужен кабель / ручная настройка)"
            return {"hostname": host, "online": online, "status": "ONLINE" if online else "OFFLINE", "detail": detail}

        if transport == "serial":
            com_dev = dev.get("serial_port", "COM1")
            online = com_dev in com_ports
            detail = f"Порт {com_dev} найден" if online else f"Порт {com_dev} не подключён (доступны: {com_ports or 'нет'})"
            return {"hostname": host, "online": online, "status": "ONLINE" if online else "OFFLINE", "detail": detail}

        if dev.get("simulate_offline"):
            return {"hostname": host, "online": False, "status": "OFFLINE", "detail": "Остановлен в GNS3 / simulate_offline"}

        try:
            with socket.create_connection((ip, port), timeout=1.0):
                return {"hostname": host, "online": True, "status": "ONLINE", "detail": f"TCP {ip}:{port} доступен"}
        except OSError:
            return {"hostname": host, "online": False, "status": "OFFLINE", "detail": f"TCP {ip}:{port} не отвечает (нужна ручная проверка)"}

    results = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for res in pool.map(check_one, devices):
            results[res["hostname"]] = res

    return {"com_ports": com_ports, "devices": results}


def execute_run(
    base_dir,
    mode="lab",
    dry_run=False,
    show_cli=False,
    pilot=False,
    limit=None,
    workers=4,
    gns3_url="http://localhost:3080",
    gns3_project=None,
    gns3_start=False,
    gns3_autostart=False,
    gns3_user=None,
    gns3_pass=None,
    vendor_map=None,
    template_path=None,
    inventory_path=None,
    template_override=None,
    devices_override=None,
):
    """Основной пайплайн: загрузка -> валидация -> рендер -> применение -> сверка -> отчёт."""
    tpl_file = template_path or os.path.join(base_dir, "template.yaml")
    inv_file = inventory_path or os.path.join(base_dir, "inventory.yaml")
    template_data = template_override if template_override is not None else load_yaml_file(tpl_file)
    if devices_override is not None:
        inventory_data = {"devices": devices_override}
    elif mode == "gns3":
        if gns3_autostart:
            info = bootstrap_gns3(
                base_url=gns3_url,
                project_name_or_id=gns3_project,
                start_nodes=True,
                username=gns3_user,
                password=gns3_pass,
            )
            gns3_devices = info["devices"]
            proj_name = info["project"].get("name")
        else:
            client = GNS3Client(
                gns3_url,
                username=gns3_user or os.environ.get("GNS3_USER"),
                password=gns3_pass or os.environ.get("GNS3_PASS"),
            )
            proj = client.get_opened_project(gns3_project)
            if not proj:
                raise ValueError("В GNS3 нет открытых или доступных проектов.")
            nodes = client.list_nodes(proj["project_id"])
            if gns3_start:
                started_any = False
                for n in nodes:
                    if n.get("status") != "started" and n.get("console_type") == "telnet":
                        client.start_node(proj["project_id"], n["node_id"])
                        started_any = True
                if started_any:
                    time.sleep(2.0)
                    nodes = client.list_nodes(proj["project_id"])
            gns3_devices = nodes_to_inventory(nodes)
            proj_name = proj.get("name")
        if vendor_map:
            for d in gns3_devices:
                if d["hostname"] in vendor_map:
                    d["vendor"] = vendor_map[d["hostname"]].lower()
        if not gns3_devices:
            raise ValueError(f"В проекте GNS3 '{proj_name}' не найдено коммутаторов с Telnet-консолью.")
        inventory_data = {"devices": gns3_devices}
    else:
        inventory_data = load_yaml_file(inv_file)

    tpl_errors = validate_template(template_data)
    inv_errors = validate_inventory(inventory_data, base_dir)
    if tpl_errors or inv_errors:
        raise ValueError("Ошибка валидации:\n - " + "\n - ".join(tpl_errors + inv_errors))

    devices = inventory_data.get("devices", [])
    if limit:
        q = limit.lower()
        devices = [d for d in devices if q in d["hostname"].lower() or q in d["vendor"].lower()]
    if pilot:
        online = [d for d in devices if not d.get("simulate_offline")]
        devices = online[:1] if online else devices[:1]

    if not devices:
        raise ValueError("Нет устройств, подходящих под фильтр.")

    mode_titles = {
        "lab": "TCP/CLI-СТЕНД (виртуальные коммутаторы)" if not dry_run else "DRY-RUN (предпросмотр)",
        "gns3": "GNS3 (Telnet-консоль узлов)" if not dry_run else "DRY-RUN (предпросмотр)",
        "real": "REAL (Netmiko SSH/Telnet/Serial)" if not dry_run else "DRY-RUN (предпросмотр)",
        "mock": "MOCK (быстрая эмуляция)" if not dry_run else "DRY-RUN (предпросмотр)",
    }
    mode_label = mode_titles[mode]

    print("=" * 78)
    print(f" NET-AUTO MVP v0.2 | Режим: {mode_label}" + (" | PILOT" if pilot else ""))
    print(f" Движок: Python {sys.version.split()[0]} | YAML: {'PyYAML' if HAS_YAML else 'built-in'} | Jinja2: {'Jinja2' if HAS_JINJA2 else 'built-in'} | Netmiko: {'OK' if HAS_NETMIKO else 'n/a'}")
    print("=" * 78)
    print(f" Загружено VLAN из шаблона: {[v['id'] for v in template_data['vlans']]}")
    print(f" SNMP Community: {template_data['snmp']['community_ro']} | Trap-сервер: {template_data['snmp']['trap_server']}")
    print("-" * 78)

    rendered_map = {}
    for dev in devices:
        cmds = render_commands(dev["vendor"], template_data, base_dir)
        rendered_map[dev["hostname"]] = cmds
        if show_cli:
            print(f"[{dev['hostname']}] ({dev['vendor'].upper()} / {dev['transport'].upper()}) CLI:")
            for c in cmds:
                print(f"    {c}")
            print("-" * 40)

    total_start = time.perf_counter()
    results_by_host = {}

    def process_device(dev, lab_ports=None):
        host = dev["hostname"]
        cmds = rendered_map[host]
        try:
            if mode == "lab":
                return run_lab_session(dev, cmds, template_data, lab_ports or {}, dry_run=dry_run)
            if mode == "gns3":
                show_cmds = VENDOR_SHOW_COMMANDS.get(dev["vendor"].lower(), ("show vlan", "show snmp"))
                return run_gns3_console_session(
                    dev, cmds, template_data, verify_show_output, show_cmds, dry_run=dry_run
                )
            if mode == "real":
                return run_real_session(dev, cmds, template_data, dry_run=dry_run)
            return simulate_device_session(dev, cmds, template_data, dry_run=dry_run)
        except Exception as exc:
            return {
                "hostname": host,
                "ip": dev["ip"],
                "vendor": dev["vendor"].upper(),
                "model": dev.get("model", ""),
                "transport": dev.get("transport", "").upper(),
                "status": "ERROR",
                "reason": str(exc),
                "commands_count": len(cmds),
                "verified_vlans": [],
                "snmp_verified": False,
                "duration_sec": 0.0,
            }

    if mode == "lab" and not dry_run:
        with LabEnvironment(devices) as lab:
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futures = {pool.submit(process_device, dev, lab.ports): dev for dev in devices}
                for fut in as_completed(futures):
                    res = fut.result()
                    results_by_host[res["hostname"]] = res
    else:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {pool.submit(process_device, dev): dev for dev in devices}
            for fut in as_completed(futures):
                res = fut.result()
                results_by_host[res["hostname"]] = res

    use_color = sys.stdout.isatty()
    results = [results_by_host[d["hostname"]] for d in devices]
    for idx, res in enumerate(results, 1):
        print(f"[{idx}/{len(results)}] {res['hostname']} ({res['ip']}) | {res['vendor']} | {res['transport']}")
        if res["status"] in ("OK", "DRY_RUN_OK"):
            tag = _c(f"[{res['status']}]", "32;1", use_color)
            print(f"    -> {tag} Команд: {res['commands_count']} | VLAN: {res['verified_vlans']} | SNMP: OK | {res['duration_sec']} с")
        else:
            tag = _c("[ERROR]", "31;1", use_color)
            print(f"    -> {tag} {res['reason']}")

    total_time = round(time.perf_counter() - total_start, 3)
    ok_count = sum(1 for r in results if r["status"] in ("OK", "DRY_RUN_OK"))
    err_count = len(results) - ok_count
    err_pct = round((err_count / len(devices)) * 100, 1) if devices else 0.0
    manual_est_min = len(devices) * 8
    speedup = round((manual_est_min * 60) / max(total_time, 0.01), 1)

    # Статистика по типам транспорта (SSH / TELNET / SERIAL)
    by_transport = {}
    for r in results:
        tr = r.get("transport", "UNKNOWN")
        slot = by_transport.setdefault(tr, {"total": 0, "ok": 0, "err": 0, "time": 0.0})
        slot["total"] += 1
        if r["status"] in ("OK", "DRY_RUN_OK"):
            slot["ok"] += 1
        else:
            slot["err"] += 1
        slot["time"] = round(slot["time"] + float(r.get("duration_sec", 0.0)), 3)

    print("-" * 78)
    print(" СВОДКА ПО ТИПАМ ПОДКЛЮЧЕНИЯ:")
    for tr, st in sorted(by_transport.items()):
        print(f"   - {tr:<8} | Всего: {st['total']} | OK: {st['ok']} | Сбой: {st['err']} | Сумм. время: {st['time']} с")

    report = {
        "project": "NET-AUTO",
        "mvp_version": "0.2",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "mode": mode_label,
        "summary": {
            "total_devices": len(devices),
            "success": ok_count,
            "errors": err_count,
            "error_rate_pct": err_pct,
            "total_time_sec": total_time,
            "manual_baseline_est_min": manual_est_min,
            "speedup_factor": speedup,
            "under_2_min_target_met": total_time <= 120.0,
            "by_transport": by_transport,
        },
        "results": results,
    }

    report_path = os.path.join(base_dir, "report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    html_path = os.path.join(base_dir, "report.html")
    write_html_report(report, html_path)

    print("=" * 78)
    print(f" ИТОГ: Успешно: {ok_count}/{len(devices)} | Со сбоем (требуют донастройки): {err_count} ({err_pct}%)")
    print(f" Время: {total_time} с (ручной расчёт ~{manual_est_min} мин, ускорение {speedup}x)")
    print(f" Отчёты: {report_path} | {html_path}")
    print("=" * 78)
    return report


def _enable_win_ansi():
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)
        except Exception:
            pass


def _c(text, code, use_color):
    return f"\033[{code}m{text}\033[0m" if use_color else str(text)


def get_app_dir():
    """Возвращает папку рядом с .exe (для флешки) или со скриптом."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def main():
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    _enable_win_ansi()

    parser = argparse.ArgumentParser(description="NET-AUTO MVP v0.2 — Мультивендорная настройка VLAN и SNMP")
    parser.add_argument("--mode", choices=["lab", "gns3", "real", "mock"], default="lab", help="Режим: lab (TCP-стенд), gns3 (GNS3 Telnet), real (Netmiko), mock")
    parser.add_argument("--gns3-url", default="http://localhost:3080", help="URL сервера GNS3 (по умолчанию http://localhost:3080)")
    parser.add_argument("--gns3-user", help="Логин GNS3 Server (если включена авторизация)")
    parser.add_argument("--gns3-pass", help="Пароль GNS3 Server (если включена авторизация)")
    parser.add_argument("--gns3-project", help="Имя или ID проекта GNS3 (по умолчанию открытый проект)")
    parser.add_argument("--gns3-list", action="store_true", help="Показать проекты и узлы в GNS3 и выйти")
    parser.add_argument("--gns3-import", action="store_true", help="Импортировать узлы из GNS3 в inventory.yaml и выйти")
    parser.add_argument("--gns3-start", action="store_true", help="Автоматически запустить остановленные узлы в GNS3 перед настройкой")
    parser.add_argument("--gns3-autostart", action="store_true", help="Автоматически запустить gns3.exe, открыть проект и стартовать узлы")
    parser.add_argument("--vendor-map", nargs="*", help="Переопределить вендора для узлов: HOST=VENDOR (например SW1=eltex)")
    parser.add_argument("--template", help="Путь к YAML-шаблону (по умолчанию template.yaml)")
    parser.add_argument("--inventory", help="Путь к YAML-инвентарю (по умолчанию inventory.yaml)")
    parser.add_argument("--dry-run", action="store_true", help="Режим предпросмотра без отправки команд на устройства")
    parser.add_argument("--show-cli", action="store_true", help="Показать сгенерированные CLI-команды для каждого узла")
    parser.add_argument("--pilot", action="store_true", help="Пилотный запуск только на 1 доступном коммутаторе")
    parser.add_argument("--limit", help="Фильтр устройств по имени или вендору")
    parser.add_argument("--workers", type=int, default=4, help="Число параллельных потоков (по умолчанию 4)")
    args = parser.parse_args()

    base_dir = get_app_dir()
    vendor_map = {}
    for item in args.vendor_map or []:
        if "=" in item:
            h, v = item.split("=", 1)
            vendor_map[h.strip()] = v.strip().lower()

    try:
        if args.gns3_list or args.gns3_import:
            handle_gns3_cli_commands(
                base_dir=base_dir,
                gns3_url=args.gns3_url,
                gns3_project=args.gns3_project,
                do_list=args.gns3_list,
                do_import=args.gns3_import,
                vendor_map=vendor_map,
                gns3_user=args.gns3_user,
                gns3_pass=args.gns3_pass,
            )
            return

        execute_run(
            base_dir=base_dir,
            mode=args.mode,
            dry_run=args.dry_run,
            show_cli=args.show_cli,
            pilot=args.pilot,
            limit=args.limit,
            workers=args.workers,
            gns3_url=args.gns3_url,
            gns3_project=args.gns3_project,
            gns3_start=args.gns3_start,
            gns3_autostart=args.gns3_autostart,
            gns3_user=args.gns3_user,
            gns3_pass=args.gns3_pass,
            vendor_map=vendor_map,
            template_path=args.template,
            inventory_path=args.inventory,
        )
    except Exception as exc:
        print(f"[FATAL] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
