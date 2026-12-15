#!/usr/bin/env python3
"""
Виртуальный стенд коммутаторов (TCP/CLI эмулятор для NET-AUTO).
Поднимает локальные TCP-серверы на 127.0.0.1 для каждого вендора:
Eltex, Zelax, STR, Aksten, Signaltek, Cisco.
"""

import re
import socketserver
import threading


VENDOR_SHOW_COMMANDS = {
    "eltex": ("show vlan", "show snmp"),
    "zelax": ("show vlan", "show snmp"),
    "str": ("display vlan", "display snmp-agent"),
    "aksten": ("show vlan", "show snmp"),
    "signaltek": ("show vlan", "show snmp"),
    "cisco": ("show vlan brief", "show snmp"),
}


class VirtualSwitch:
    """Модель состояния и CLI-парсера виртуального коммутатора."""

    def __init__(self, hostname, vendor):
        self.hostname = hostname
        self.vendor = vendor.lower()
        self.vlans = {1: "default"}
        self.current_vlan = None
        self.in_vlan_db = False
        self.snmp = {
            "community_ro": None,
            "trap_server": None,
            "location": None,
            "contact": None,
        }
        self.saved = False
        self.lock = threading.Lock()

    def prompt(self):
        if self.vendor == "str":
            return f"<{self.hostname}> "
        return f"{self.hostname}# "

    def handle_command(self, raw_cmd):
        cmd = raw_cmd.strip()
        if not cmd:
            return ""

        with self.lock:
            low = cmd.lower()

            # Выход из сессии
            if low in ("quit_session", "logout"):
                return "Bye."

            # Просмотр VLAN
            if low in ("show vlan", "show vlan brief", "display vlan"):
                return self._format_show_vlan()

            # Просмотр SNMP
            if low in ("show snmp", "display snmp-agent"):
                return self._format_show_snmp()

            # Навигация по режимам
            if low in ("configure terminal", "configure", "system-view", "config"):
                self.current_vlan = None
                self.in_vlan_db = False
                return ""
            if low == "vlan database":
                self.in_vlan_db = True
                return ""
            if low in ("exit", "quit", "end"):
                if self.current_vlan is not None:
                    self.current_vlan = None
                elif self.in_vlan_db:
                    self.in_vlan_db = False
                return ""
            if low == "commit":
                return "Commit complete."
            if low in ("write memory", "save config", "save force", "save"):
                self.saved = True
                return "Configuration saved."

            # Парсинг VLAN команд разных вендоров
            # 1) Zelax: vlan <id> name <name>
            m = re.match(r"^vlan\s+(\d+)\s+name\s+(\S+)$", cmd, re.IGNORECASE)
            if m:
                vid, vname = int(m.group(1)), m.group(2)
                self.vlans[vid] = vname
                return ""

            # 2) Aksten: create vlan <name> tag <id>
            m = re.match(r"^create\s+vlan\s+(\S+)\s+tag\s+(\d+)$", cmd, re.IGNORECASE)
            if m:
                vname, vid = m.group(1), int(m.group(2))
                self.vlans[vid] = vname
                return ""

            # 3) Eltex / Cisco / Signaltek / STR: vlan <id> или interface vlan <id>
            m = re.match(r"^(?:interface\s+)?vlan\s+(\d+)$", cmd, re.IGNORECASE)
            if m:
                vid = int(m.group(1))
                self.current_vlan = vid
                if vid not in self.vlans:
                    self.vlans[vid] = f"VLAN{vid:04d}"
                return ""

            # 4) name <name> или description <name> внутри VLAN
            m = re.match(r"^(?:name|description)\s+(\S+)$", cmd, re.IGNORECASE)
            if m and self.current_vlan is not None:
                self.vlans[self.current_vlan] = m.group(1)
                return ""

            # Парсинг SNMP команд разных вендоров
            # Community
            m = re.search(
                r"(?:snmp-server\s+community|snmp\s+community|snmp-agent\s+community\s+read|create\s+snmp\s+community)\s+(\S+)",
                cmd,
                re.IGNORECASE,
            )
            if m:
                self.snmp["community_ro"] = m.group(1)
                return ""

            # Trap server
            m = re.search(
                r"(?:snmp-server\s+host|snmp\s+trap-receiver|udp-domain|create\s+snmp\s+host)\s+(\d+\.\d+\.\d+\.\d+)",
                cmd,
                re.IGNORECASE,
            )
            if m:
                self.snmp["trap_server"] = m.group(1)
                return ""

            # Location
            m = re.search(
                r"(?:location|syslocation|system_location)\s+\"?([^\"]+)\"?",
                cmd,
                re.IGNORECASE,
            )
            if m:
                self.snmp["location"] = m.group(1).strip()
                return ""

            # Contact
            m = re.search(
                r"(?:contact|syscontact)\s+\"?([^\"]+)\"?",
                cmd,
                re.IGNORECASE,
            )
            if m:
                self.snmp["contact"] = m.group(1).strip()
                return ""

            return ""

    def _format_show_vlan(self):
        lines = [
            f"--- {self.hostname} ({self.vendor.upper()}) VLAN Table ---",
            "VID   Name                             Status",
            "----  -------------------------------  --------",
        ]
        for vid in sorted(self.vlans):
            lines.append(f"{vid:<4}  {self.vlans[vid]:<31}  active")
        return "\n".join(lines)

    def _format_show_snmp(self):
        return (
            f"--- {self.hostname} ({self.vendor.upper()}) SNMP Status ---\n"
            f"Community RO : {self.snmp['community_ro'] or 'unset'}\n"
            f"Version      : v2c\n"
            f"Trap Server  : {self.snmp['trap_server'] or 'unset'}\n"
            f"Location     : {self.snmp['location'] or 'unset'}\n"
            f"Contact      : {self.snmp['contact'] or 'unset'}\n"
            f"Saved        : {self.saved}"
        )


class _SwitchTCPHandler(socketserver.StreamRequestHandler):
    """Обработчик TCP-сессии с эмуляцией CLI-приглашения."""

    def handle(self):
        switch = self.server.switch
        try:
            banner = f"\nWelcome to {switch.hostname} ({switch.vendor.upper()} Virtual Switch)\n{switch.prompt()}"
            self.wfile.write(banner.encode("utf-8"))
            self.wfile.flush()

            while True:
                raw = self.rfile.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if line.lower() == "__close__":
                    break
                out = switch.handle_command(line)
                resp = (out + "\n" if out else "") + switch.prompt()
                self.wfile.write(resp.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class _ThreadingSwitchServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, handler_cls, switch):
        self.switch = switch
        super().__init__(server_address, handler_cls)


class LabEnvironment:
    """Контекстный менеджер, поднимающий стенд из виртуальных коммутаторов."""

    def __init__(self, devices):
        self.devices = devices
        self.servers = {}
        self.ports = {}
        self.switches = {}

    def __enter__(self):
        for dev in self.devices:
            if dev.get("simulate_offline"):
                continue
            hostname = dev["hostname"]
            sw = VirtualSwitch(hostname, dev["vendor"])
            srv = _ThreadingSwitchServer(("127.0.0.1", 0), _SwitchTCPHandler, sw)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            self.servers[hostname] = srv
            self.ports[hostname] = port
            self.switches[hostname] = sw
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        for srv in self.servers.values():
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        self.servers.clear()
        self.ports.clear()
