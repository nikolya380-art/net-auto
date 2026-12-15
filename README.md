# NET-AUTO v0.2 (ВИШ РУТ)

Система автоматической мультивендорной настройки **VLAN** и **SNMP** на группе коммутаторов (**Eltex, Zelax, STR, Signaltek, Акстен Телеком, Cisco**) по единому YAML-шаблону. Поддерживает графический интерфейс (GUI), интеграцию с **GNS3**, локальный виртуальный TCP/CLI-стенд и реальное подключение через **Netmiko** (SSH / Telnet / Serial COM).

## Состав проекта
- `gui.py` - графическая панель управления на Tkinter (редактирование шаблона и инвентаря, импорт узлов из GNS3, запуск, предпросмотр CLI, бенчмарк).
- `engine.py` - ядро: парсинг и валидация YAML, рендеринг Jinja2-профилей, параллельное применение, сверка `show`, генерация `report.json` и `report.html`.
- `gns3_client.py` - клиент GNS3 REST API v2 (`http://localhost:3080`) и Telnet-консоли узлов GNS3.
- `lab_emulator.py` - локальный виртуальный TCP/CLI-стенд на 6 вендоров (для демонстрации без внешнего оборудования).
- `template.yaml` - единый шаблон параметров VLAN и SNMP.
- `inventory.yaml` - стенд из 9 коммутаторов (6 вендоров, транспорты SSH/Telnet/Serial, 1 имитация отказа).
- `profiles/*.j2` - шаблоны CLI-команд (`eltex.j2`, `zelax.j2`, `str.j2`, `signaltek.j2`, `aksten.j2`, `cisco.j2`).
- `tests/test_netauto.py` - протокол автоматических тестов (`unittest`).
- `run_gui.bat` / `run_windows.bat` / `run_fedora.sh` - скрипты запуска.

## Запуск GUI (Windows)
Двойной клик по **`run_gui.bat`** или в терминале:
```cmd
py gui.py
```

### Работа с GNS3 (`C:\Program Files\GNS3`)
1. Откройте ваш проект с коммутаторами в GNS3 и запустите узлы.
2. В `gui.py` нажмите **«Импорт из GNS3»** (по умолчанию `http://localhost:3080`) - узлы с Telnet-консолью автоматически попадут в таблицу, а вендор определится по имени/платформе (при необходимости измените вендора двойным кликом по строке).
3. Нажмите **«Запустить настройку»** в режиме `gns3` (или из консоли: `py engine.py --mode gns3`).

## Запуск из консоли (CLI)
- Локальный TCP/CLI-стенд (9 устройств): `py engine.py --mode lab --show-cli`
- Список проектов и узлов в GNS3: `py engine.py --gns3-list`
- Импорт узлов GNS3 в `inventory.yaml`: `py engine.py --gns3-import`
- Настройка всех коммутаторов в GNS3 (с автозапуском остановленных и маппингом вендоров): `py engine.py --mode gns3 --gns3-start --vendor-map Switch1=eltex Switch2=zelax`
- Пилотный тест на 1 узле: `py engine.py --mode lab --pilot`
- Безопасный предпросмотр: `py engine.py --dry-run`
- Свои файлы шаблона/инвентаря: `py engine.py --template my_tpl.yaml --inventory my_inv.yaml`
- Реальные коммутаторы (нужен `pip install netmiko`): `py engine.py --mode real`
- Автотесты: `py -m unittest discover -s tests -v`
