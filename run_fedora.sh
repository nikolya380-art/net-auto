#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"

echo "=== Запуск NET-AUTO v0.2 (Fedora Linux) ==="
python3 engine.py --mode lab --show-cli
echo ""
echo "Для запуска GUI выполните: python3 gui.py"
cat report.json
