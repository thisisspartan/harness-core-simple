#!/usr/bin/env bash
# launch.sh — обёртка для harness-core-simple: бинарь 2.1.311 + ЭТОТ плагин + env локального сервера.
# От старого HARNESS-launch-tune311.sh намеренно НЕ наследуется: у простого харнесса нет
# merge-оверрайдов, trap-файлов и role-промпта — только бинарь, --plugin-dir и --settings.
# Запускать ВНУТРИ проекта (cd в проект, потом ~/.../launch.sh [claude аргументы]).
# Переопределения: CLAUDE_BIN=<бинарь>, SETTINGS=<settings.json>, HARNESS_MODEL/URL через свой settings.
# Локальные секреты/пути — в launch.env (не в git, см. launch.env.example): переменные из файла
# подхватываются только если не заданы в окружении, т.е. приоритет: env > launch.env > дефолт.
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
[ -f "$DIR/launch.env" ] && . "$DIR/launch.env"
CLAUDE_BIN="${CLAUDE_BIN:-claude}"
SETTINGS="${SETTINGS:-$DIR/settings.json}"
command -v "$CLAUDE_BIN" >/dev/null 2>&1 || [ -x "$CLAUDE_BIN" ] || { echo "launch: no binary $CLAUDE_BIN (set CLAUDE_BIN=...)" >&2; exit 1; }
# Канон для локальной Strata/Qwen3.8: cp v1/examples/strata.settings.example.json settings.json
# (131072, DISABLE_1M_CONTEXT, PCT_OVERRIDE=92, MAX_OUTPUT_TOKENS=8192, BASH_MAX_OUTPUT_LENGTH=8000,
#  ENABLE_TOOL_SEARCH=false, HARNESS_LOOP_SAME_N=3, bypassPermissions).
[ -f "$SETTINGS" ] || { echo "launch: no $SETTINGS (cp settings.example.json settings.json and fill it; for Strata/Qwen3.8 cp v1/examples/strata.settings.example.json settings.json)" >&2; exit 1; }
echo "launch: $CLAUDE_BIN  plugin=$DIR/v1  settings=$SETTINGS  cwd=$PWD"
exec "$CLAUDE_BIN" --plugin-dir "$DIR/v1" --settings "$SETTINGS" "$@"
