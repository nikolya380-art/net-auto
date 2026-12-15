#!/usr/bin/env python3
"""
Автозапуск GNS3 (C:\\Program Files\\GNS3\\gns3.exe), открытие проекта и старт узлов.
Можно использовать как отдельный скрипт (py gns3_launcher.py) или импортировать в engine.py / gui.py.
"""

import argparse
import os
import subprocess
import sys
import time

from gns3_client import GNS3Client, nodes_to_inventory

DEFAULT_GNS3_EXE_PATHS = [
    r"C:\Program Files\GNS3\gns3.exe",
    r"C:\Program Files (x86)\GNS3\gns3.exe",
]

DEFAULT_GNS3_SERVER_PATHS = [
    r"C:\Program Files\GNS3\gns3server.exe",
    r"C:\Program Files (x86)\GNS3\gns3server.exe",
]


def find_gns3_executable(headless=False):
    candidates = DEFAULT_GNS3_SERVER_PATHS if headless else DEFAULT_GNS3_EXE_PATHS
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def ensure_gns3_running(
    base_url="http://localhost:3080",
    headless=False,
    project_file=None,
    wait_sec=35,
    username=None,
    password=None,
):
    """Проверяет GNS3 API; если не запущен, стартует gns3.exe (или gns3server.exe) и ждёт готовности."""
    username = username or os.environ.get("GNS3_USER")
    password = password or os.environ.get("GNS3_PASS")
    client = GNS3Client(base_url, timeout=2.5, username=username, password=password)
    try:
        ver = client.get_version()
        return client, ver, False
    except RuntimeError as exc:
        if "HTTP 401" in str(exc):
            raise PermissionError(
                "GNS3 сервер требует авторизацию (HTTP 401). "
                "Передайте --gns3-user и --gns3-pass (или отключите пароль в GNS3: Edit -> Preferences -> Server -> Local server)."
            ) from exc
    except Exception:
        pass

    exe_path = find_gns3_executable(headless=headless)
    if not exe_path:
        raise FileNotFoundError(
            "Не найден исполняемый файл GNS3 в C:\\Program Files\\GNS3. Убедитесь, что GNS3 установлен."
        )

    cmd = [exe_path]
    if headless:
        cmd.append("--local")
    elif project_file and os.path.exists(project_file):
        cmd.append(project_file)

    subprocess.Popen(cmd, close_fds=True)

    deadline = time.perf_counter() + wait_sec
    last_err = None
    while time.perf_counter() < deadline:
        try:
            ver = client.get_version()
            return client, ver, True
        except RuntimeError as exc:
            if "HTTP 401" in str(exc):
                raise PermissionError(
                    "GNS3 сервер требует авторизацию (HTTP 401). "
                    "Передайте --gns3-user и --gns3-pass (или отключите пароль в GNS3: Edit -> Preferences -> Server -> Local server)."
                ) from exc
            last_err = exc
            time.sleep(1.0)
        except Exception as exc:
            last_err = exc
            time.sleep(1.0)

    raise TimeoutError(f"GNS3 не ответил на {base_url} за {wait_sec} с ({last_err})")


def open_and_start_project(
    base_url="http://localhost:3080",
    project_name_or_id=None,
    start_nodes=True,
    wait_boot_sec=2.0,
    username=None,
    password=None,
):
    """Открывает проект GNS3 (если закрыт) и запускает все его узлы."""
    username = username or os.environ.get("GNS3_USER")
    password = password or os.environ.get("GNS3_PASS")
    client = GNS3Client(base_url, timeout=10.0, username=username, password=password)
    projects = client.list_projects()
    if not projects:
        raise ValueError(
            "В GNS3 не найдено ни одного проекта. Создайте проект с коммутаторами в GNS3 хотя бы один раз."
        )

    target = None
    if project_name_or_id:
        for p in projects:
            if p.get("project_id") == project_name_or_id or p.get("name") == project_name_or_id:
                target = p
                break
        if not target:
            raise ValueError(f"Проект GNS3 '{project_name_or_id}' не найден.")
    else:
        target = next((p for p in projects if p.get("status") == "opened"), projects[0])

    pid = target["project_id"]
    if target.get("status") != "opened":
        target = client.open_project(pid)

    if start_nodes:
        try:
            client.start_all_nodes(pid)
        except Exception:
            for n in client.list_nodes(pid):
                if n.get("status") != "started":
                    try:
                        client.start_node(pid, n["node_id"])
                    except Exception:
                        pass
        if wait_boot_sec > 0:
            time.sleep(wait_boot_sec)

    nodes = client.list_nodes(pid)
    return target, nodes


def bootstrap_gns3(
    base_url="http://localhost:3080",
    project_name_or_id=None,
    project_file=None,
    headless=False,
    start_nodes=True,
    wait_sec=35,
    username=None,
    password=None,
):
    """Полный цикл: запуск GNS3 -> ожидание API -> открытие проекта -> старт узлов."""
    client, ver, launched = ensure_gns3_running(
        base_url=base_url,
        headless=headless,
        project_file=project_file,
        wait_sec=wait_sec,
        username=username,
        password=password,
    )
    project, nodes = open_and_start_project(
        base_url=base_url,
        project_name_or_id=project_name_or_id,
        start_nodes=start_nodes,
        username=username,
        password=password,
    )
    devices = nodes_to_inventory(nodes)
    return {
        "launched": launched,
        "version": ver.get("version", "?"),
        "project": project,
        "nodes": nodes,
        "devices": devices,
    }


def main():
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="Автозапуск GNS3, открытие проекта и старт коммутаторов")
    parser.add_argument("--gns3-url", default="http://localhost:3080", help="URL сервера GNS3")
    parser.add_argument("--gns3-user", help="Логин GNS3 Server (если включена авторизация)")
    parser.add_argument("--gns3-pass", help="Пароль GNS3 Server (если включена авторизация)")
    parser.add_argument("--project", help="Имя или ID проекта GNS3")
    parser.add_argument("--project-file", help="Путь к .gns3 файлу для открытия в GUI")
    parser.add_argument("--headless", action="store_true", help="Запустить только gns3server.exe без GUI")
    parser.add_argument("--no-start", action="store_true", help="Не запускать узлы автоматически")
    args = parser.parse_args()

    try:
        info = bootstrap_gns3(
            base_url=args.gns3_url,
            project_name_or_id=args.project,
            project_file=args.project_file,
            headless=args.headless,
            start_nodes=not args.no_start,
            username=args.gns3_user,
            password=args.gns3_pass,
        )
        proj = info["project"]
        print(f"[GNS3 v{info['version']}] Проект '{proj.get('name')}' открыт | Узлов с Telnet: {len(info['devices'])}")
        for d in info["devices"]:
            print(f"  - {d['hostname']} ({d['vendor']}) -> {d['ip']}:{d['port']}")
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
