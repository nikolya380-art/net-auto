#!/usr/bin/env python3
"""
Клиент интеграции NET-AUTO с GNS3 Server REST API (v2) и Telnet-консолью узлов.
Работает на стандартной библиотеке Python (без внешних пакетов).
"""

import base64
import json
import socket
import time
import urllib.error
import urllib.request


VENDOR_KEYWORDS = (
    ("eltex", ("eltex", "mes")),
    ("zelax", ("zelax", "mm-")),
    ("str", ("str", "huawei", "vrp")),
    ("signaltek", ("signaltek", "sg-")),
    ("aksten", ("aksten", "dlink", "d-link")),
    ("cisco", ("cisco", "ios", "iou", "catalyst", "c2960", "c3725", "vios")),
)


class GNS3Client:
    """Обёртка над GNS3 Server REST API v2 (по умолчанию http://localhost:3080)."""

    def __init__(self, base_url="http://localhost:3080", timeout=5.0, username=None, password=None):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.username = username
        self.password = password

    def _request(self, path, method="GET", data=None):
        url = f"{self.base_url}/v2{path}"
        body = json.dumps(data).encode("utf-8") if data is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        if self.username is not None and self.password is not None:
            token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"GNS3 API HTTP {exc.code}: {exc.reason} ({url})") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Не удалось подключиться к GNS3 ({self.base_url}): {exc.reason}") from exc

    def get_version(self):
        return self._request("/version")

    def list_projects(self):
        return self._request("/projects")

    def get_opened_project(self, project_name_or_id=None):
        projects = self.list_projects()
        if project_name_or_id:
            for p in projects:
                if p.get("project_id") == project_name_or_id or p.get("name") == project_name_or_id:
                    return p
            raise ValueError(f"Проект GNS3 '{project_name_or_id}' не найден")

        for p in projects:
            if p.get("status") == "opened":
                return p
        return projects[0] if projects else None

    def open_project(self, project_id):
        return self._request(f"/projects/{project_id}/open", method="POST", data={})

    def list_nodes(self, project_id):
        return self._request(f"/projects/{project_id}/nodes")

    def start_node(self, project_id, node_id):
        return self._request(f"/projects/{project_id}/nodes/{node_id}/start", method="POST", data={})

    def start_all_nodes(self, project_id):
        return self._request(f"/projects/{project_id}/nodes/start", method="POST", data={})


def detect_vendor(node_name, properties=None):
    """Автоматическое определение вендора по имени узла и свойствам GNS3."""
    props_str = json.dumps(properties or {}, ensure_ascii=False).lower()
    haystack = f"{node_name.lower()} {props_str}"
    for vendor, keywords in VENDOR_KEYWORDS:
        if any(kw in haystack for kw in keywords):
            return vendor
    return "cisco"


def nodes_to_inventory(nodes):
    """Преобразование списка узлов GNS3 в формат devices для NET-AUTO."""
    devices = []
    skip_types = {"cloud", "nat", "ethernet_hub", "frame_relay_switch", "atm_switch", "vpcs"}
    for n in nodes:
        ntype = n.get("node_type", "").lower()
        if ntype in skip_types:
            continue
        console_port = n.get("console")
        console_type = (n.get("console_type") or "telnet").lower()
        if not console_port or console_type != "telnet":
            continue

        props = n.get("properties") or {}
        vendor = detect_vendor(n.get("name", ""), props)
        model = props.get("platform") or ntype.upper()
        devices.append({
            "hostname": n.get("name", f"GNS3-{console_port}"),
            "ip": n.get("console_host") or "127.0.0.1",
            "vendor": vendor,
            "model": str(model),
            "transport": "telnet",
            "port": int(console_port),
            "gns3_node_id": n.get("node_id", ""),
            "simulate_offline": n.get("status") != "started",
        })
    return devices


def _strip_telnet_iac(data):
    """Удаление управляющих последовательностей Telnet IAC (0xFF ...) из потока байт."""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b == 255:  # IAC
            if i + 1 < n and data[i + 1] in (251, 252, 253, 254):  # WILL/WONT/DO/DONT
                i += 3
                continue
            if i + 1 < n and data[i + 1] == 250:  # SB ... SE
                j = i + 2
                while j + 1 < n and not (data[j] == 255 and data[j + 1] == 240):
                    j += 1
                i = j + 2
                continue
            i += 2
            continue
        out.append(b)
        i += 1
    return out.decode("utf-8", errors="replace")


def _read_console(sock, timeout=1.5):
    sock.settimeout(timeout)
    chunks = []
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        try:
            raw = sock.recv(4096)
        except socket.timeout:
            break
        if not raw:
            break
        text = _strip_telnet_iac(raw)
        chunks.append(text)
        # Если консоль ждёт нажатия пробела при --More--
        if "--More--" in text or "---- More ----" in text:
            sock.sendall(b" ")
            continue
        if text.rstrip().endswith(("#", ">")):
            break
    return "".join(chunks)


def run_gns3_console_session(device, commands, template_data, verify_fn, show_cmds, dry_run=False):
    """Подключение к Telnet-консоли узла GNS3, применение CLI и сверка show."""
    t0 = time.perf_counter()
    hostname = device["hostname"]
    host = device["ip"]
    port = int(device["port"])

    if dry_run:
        return {
            "hostname": hostname,
            "ip": host,
            "vendor": device["vendor"].upper(),
            "model": device.get("model", "GNS3"),
            "transport": "GNS3-TELNET",
            "status": "DRY_RUN_OK",
            "reason": "YAML провалидирован, CLI для GNS3 сгенерирован (dry-run)",
            "commands_count": len(commands),
            "verified_vlans": [v["id"] for v in template_data.get("vlans", [])],
            "snmp_verified": True,
            "duration_sec": round(time.perf_counter() - t0, 3),
        }

    if device.get("simulate_offline"):
        return {
            "hostname": hostname,
            "ip": host,
            "vendor": device["vendor"].upper(),
            "model": device.get("model", "GNS3"),
            "transport": "GNS3-TELNET",
            "status": "ERROR",
            "reason": f"Узел в GNS3 остановлен (stopped) или недоступен на {host}:{port}",
            "commands_count": len(commands),
            "verified_vlans": [],
            "snmp_verified": False,
            "duration_sec": round(time.perf_counter() - t0, 3),
        }

    with socket.create_connection((host, port), timeout=5.0) as sock:
        # Пробуждаем консоль (Enter) и отключаем пагинацию если возможно
        sock.sendall(b"\r\n")
        _read_console(sock, timeout=1.0)
        sock.sendall(b"enable\r\n")
        _read_console(sock, timeout=0.6)
        sock.sendall(b"terminal length 0\r\n")
        _read_console(sock, timeout=0.6)

        for cmd in commands:
            sock.sendall((cmd + "\r\n").encode("utf-8"))
            _read_console(sock, timeout=0.5)

        show_vlan_cmd, show_snmp_cmd = show_cmds
        sock.sendall((show_vlan_cmd + "\r\n").encode("utf-8"))
        show_vlan_out = _read_console(sock, timeout=1.5)

        sock.sendall((show_snmp_cmd + "\r\n").encode("utf-8"))
        show_snmp_out = _read_console(sock, timeout=1.5)

    verified_vlans, missing_vlans, snmp_ok = verify_fn(show_vlan_out, show_snmp_out, template_data)
    ok = (not missing_vlans) and snmp_ok
    reason = (
        f"Применено в GNS3 ({host}:{port}); сверка '{show_vlan_cmd}' и '{show_snmp_cmd}' пройдена"
        if ok
        else f"GNS3 сверка: missing_vlans={missing_vlans}, snmp_ok={snmp_ok}"
    )

    return {
        "hostname": hostname,
        "ip": host,
        "vendor": device["vendor"].upper(),
        "model": device.get("model", "GNS3"),
        "transport": "GNS3-TELNET",
        "status": "OK" if ok else "ERROR",
        "reason": reason,
        "commands_count": len(commands),
        "verified_vlans": verified_vlans,
        "snmp_verified": snmp_ok,
        "duration_sec": round(time.perf_counter() - t0, 3),
    }
