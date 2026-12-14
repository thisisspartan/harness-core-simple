<img width="1165" height="757" alt="image" src="https://github.com/user-attachments/assets/c9820045-23e7-4b68-a25e-bcb767f44a26" />

# harness-core-simple

Минимальный харнесс для Claude Code: **5 хуков, 1 субагент, 2 скилла**. Всё остальное — нативный Claude Code.
Идея харнесса — **focused context**: главный контекст модели должен содержать только цель, решение и доказательства, а не шум, историю и самоповторы.

## Что такое focused context

`focused context` — это не файл, а **состояние**: что в каждый момент лежит в главном контексте модели (цель, решение, доказательства — и не лежит шум). Его «пишет» сама модель, а харнесс только удерживает: kernel задаёт правила, digest выносит шум, loop_guard режет повторы, Concise режет болтовню.

`task.md` — один из инструментов, а не сам focused context. Пишет его **модель** по правилу kernel (перезаписывать на чекпоинтах, < 40 строк), а `start.py` на SessionStart **читает** его и вливает обратно — так состояние живёт между сессиями, не раздувая контекст.

```mermaid
flowchart LR
    subgraph main["Главный контекст (дорогой, ограниченный)"]
        SP[системный промпт] --- KER[kernel<br/>поведенческий контракт]
        T[task.md<br/>цель/статус/доказательства]
        W[рабочий ход: рассуждения,<br/>вызовы инструментов, доказательства]
    end
    NOISE["шум: логи, диффы, тест-выводы<br/>самоповторы, болтовня"] -. "не попадает" .-> main
    DIG[digest-субагент] -- "вердикт ≤20 строк" --> main
    LOOP[loop_guard] -- "блок повторов" --> main
    GATE[verify-гейт] -- "требует доказательства" --> main
```

## Анатомия: что из чего состоит

```mermaid
flowchart TD
    L[launch.sh] -- "--plugin-dir v1" --> P[harness-core v1]
    L -- "--settings settings.json" --> SET["дефолты:<br/>effortLevel medium · outputStyle Concise · language Russian"]
    P --> HK[hooks/hooks.json]
    HK --> S1[SessionStart → start.py]
    HK --> S2[PreToolUse → loop_guard.py]
    HK --> S3[PostToolBatch → bad_call.py]
    HK --> S4[PreCompact → precompact.py]
    HK --> S5[Stop → gate.py]
    P --> AG[agents/digest.md]
    P --> SK[skills: harness-init · rethink]
    P --> TP[templates: kernel.md · task.md]
    S1 -- печатает --> TP
    S5 -- запускает --> V[".harness/verify<br/>(скрипт проекта)"]
```

## Жизненный цикл сессии

```mermaid
flowchart TD
    A[Запуск: launch.sh] --> B["SessionStart → start.py<br/>kernel + .harness/task.md + live state"]
    B --> C[Работа агента]
    C --> D{"PreToolUse<br/>loop_guard.py"}
    D -- "повтор 8x / A-B цикл 3x" --> E[exit 2: вызов заблокирован]
    E --> C
    D -- ок --> C
    C --> PB{"PostToolBatch<br/>bad_call.py"}
    PB -- "отказ 2x подряд" --> HINT[hint: нативные инструменты и ключи]
    HINT --> C
    PB -- "отказ 6x подряд" --> STOP[exit 2: цикл остановлен]
    PB -- ок --> C
    C -. "перед компакцией" .-> PC["PreCompact → precompact.py<br/>брифинг task.md в stdout"]
    PC -. -> C
    C --> F{"Stop → gate.py<br/>run .harness/verify"}
    F -- "exit 0" --> G[Сессия завершена]
    F -- "fail, блок ≤3" --> C
    F -- "3 блока" --> H[Сдаётся: оператор решает]
```

## Примитивы под капотом

Правило эволюции: каждый hook обязан иметь измеренную причину существования, минимальный оверхед и тест на отсутствие ложных срабатываний.

### 1. kernel (`templates/kernel.md`) — контракт поведения
Инжектится в **каждый** SessionStart (startup, resume, clear, compact, fork) — переживает компакцию контекста. Правила: веди task.md; делегируй шум digest; сверяй покрытие; заканчивай доказательствами, а не мнением. Это единственный постоянный «расход» харнесса на токен — ~10 строк.

### 2. task.md — внешняя память состояния
Модель перезаписывает его на чекпоинтах (этап сделан, решение принято, перед длинной командой, перед стопом): goal, status, evidence, next step, open questions. < 40 строк. `start.py` печатает его целиком + строку state (ветка, dirty, последний гейт) — новая сессия стартует «в тему», а не с нуля.

### 3. loop_guard.py (PreToolUse) — анти-цикл
```mermaid
flowchart LR
    T[вызов инструмента] --> H["hash = tool_name + payload"]
    H --> R{тот же хеш<br/>8 раз подряд?}
    R -- да --> X["блок 1..2: exit 2 + stderr<br/>(no-op Edit: permissionDecision deny)"]
    H --> AB{3 цикла длины 2..4?<br/>A-B-A-B-A-B, A-B-C x3, ...}
    AB -- да --> X
    X --> C{3-й подряд блок<br/>того же цикла?}
    C -- да --> S["`continue: False` + deny<br/>state очищен"]
    R -- нет --> OK[пропустить, счётчик блоков сброс]
    AB -- нет --> OK
```
Хеширует `tool_name + payload`, поэтому Read разных диапазонов — не повтор. Пороги: `SAME_N=8` (в Strata-примере `HARNESS_LOOP_SAME_N=3`), `PAIR_CYCLES=3`, `PERIODS=(2,3,4)`, `CAP=max(SAME_N, PAIR_CYCLES*4)`; `STOP_BLOCKS=3` — на 3-м подряд заблокированном вызове гард останавливает цикл (`continue: False` + `permissionDecision: deny`) и чистит history/blocks. No-op `Edit` (`old_string == new_string`) считается отдельным ключом `noop:<hash>`: 1-й и 2-й — deny, 3-й подряд — остановка. Разрешённый вызов сбрасывает счётчик блоков. Пер-сессия и пер-агент.

### 4. bad_call.py (PostToolBatch) — guard неверных вызовов
Считает подряд идущие батчи с отклонёнными вызовами (`<tool_use_error>`: `No such tool`, `InputValidationError`, отказ permissions, плюс `EDIT_RE` — проваленный `Edit`: `String to replace not found` / `Found N matches of the string to replace` / `File has not been read yet`, тоже только внутри тега) плюс anchored-строку unwrapped-отказа разрешений (`Permission to use … has been denied.` — так 2.1.311 присылает deny без тега, замерено 14.12); bare-фраза в обычном выводе (например, нумерованный Read-вывод) не считает. Порог `HINT_AT=2` — подсказка с нативными инструментами и точными ключами схем; `STOP_AT=6` — exit 2, терминация цикла (замерено 14.12: `terminal_reason=hook_stopped`). State-файл изолирован по `(session_id, agent_id)` и очищается после стопа. Пауза из чистых `Read/Glob/Grep` стрик сохраняет, любая другая чистая работа — сбрасывает.

### 5. precompact.py (PreCompact) — брифинг перед сжатием
Перед авто- или ручной компакцией печатает в stdout plain-текст ≤4000 символов (правила саммари + `.harness/task.md` + `git status --short`) — саммаризатор входит в компакцию с актуальным состоянием. На диск не пишет ничего.

### 6. gate.py (Stop) — гейт результата
На попытке остановить сессию гоняет `.harness/verify` (bash-скрипт, которым владеет проект; exit 0 = пройдено). Провал — блок стопа с фидбеком, максимум 3 блока подряд, потом харнесс сдаётся. Обход: `HARNESS_GATE=0`. Смысл: «focused context» без гейта — просто аккуратность; гейт делает доказательства обязательными.

### 7. digest (субагент) — изолятор шума
Запускается в отдельном контексте: съедает `tail`/`grep`/тест-ран на тысячи строк, возвращает вердикт ≤20 строк + путь к сохранённому файлу. Главный контекст платит только за вердикт.

Замеренные факты о субагентах (Claude Code 2.1.311, payload-захват через logging-прокси, 2026-11-27):
- Субагент получает **только inline-инструменты** (`Bash`, `Read`): `ToolSearch` ему не выдаётся, а `Grep`/`Glob` в tst-режиме — deferred и до API субагента не доезжают. Поэтому в `digest.md` объявлены именно `Bash, Read`, а текстовые утилиты (`grep`/`sed`) работают через `Bash`.
- `model: inherit` — субагент идёт на той же модели, что и main; отдельной дешёвой модели нет. Алиасы `ANTHROPIC_DEFAULT_{HAIKU,SONNET,OPUS}_MODEL` / `CLAUDE_CODE_SUBAGENT_MODEL` в `settings.json` должны покрывать все имена, иначе субагент упрётся в неизвестную модель.
- На одном GPU (локальный сервер типа Strata) субагенты **не параллельны** — очередь плюс конкуренция за conversation-cache сервера: цепочка ходов субагента может вытеснить кэш основной сессии. «Параллельный рой» из kernel уместен только на облачном API.
- Payload субагента помечен `cc_is_subagent=true`; `effort` наследуется, CLAUDE.md в messages попадает, а outputStyle/kernel в system субагента — нет (у digest свой короткий system из `digest.md`).

### 8. harness-init — бутстрап проекта
`/harness-core:harness-init`: находит как проект проверяется → пишет исполняемый `.harness/verify` → task.md из шаблона → gitignore-записи → недеструктивный merge дефолтов в `.claude/settings.local.json`. Повторно — только отчёт различий, существующий verify не трогает.

### 9. rethink — адверсариальный режим по вызову
`/harness-core:rethink <идея>`: сверка с файлами (не с памятью) → настоящая цель vs предложенная реализация → критика → альтернативы → вердикт. `disable-model-invocation: true` — модель его не видит вообще (0 токенов до вызова), ничего не редактирует, ≤20 строк.

## Дефолты из коробки

```json
{ "effortLevel": "medium", "outputStyle": "Concise", "language": "Russian" }
```

`/harness-init` мержит их в `.claude/settings.local.json` проекта, значения оператора не перезаписывает. Тот же набор — в `settings.example.json` (для `launch.sh`): это общий шаблон (`http://127.0.0.1:8080`, `your-model-id`, `131072`), он не является профилем Strata.
Приоритеты: `--settings` (флаг `launch.sh`) > `.claude/settings.local.json` > `.claude/settings.json` > `~/.claude/settings.json`. Через `launch.sh` язык/стиль менять в его settings-файле.
Для локальной **Strata / Qwen3.8-Flash-Next** канонический конфиг — `cp v1/examples/strata.settings.example.json settings.json` (в нём уже `effortLevel: medium`, `131072`, `DISABLE_1M_CONTEXT`, `AUTOCOMPACT_PCT_OVERRIDE=70`, `ENABLE_TOOL_SEARCH=false`, `HARNESS_LOOP_SAME_N=3`, `defaultMode: bypassPermissions` и `permissions.deny` на 14 инструментов фона: `Workflow, ScheduleWakeup, ListAgents, ReportFindings, Cron*, EnterWorktree, ExitWorktree, Monitor, NotebookEdit, SendMessage, WebFetch, WebSearch`); общий шаблон для этой связки не подходит. Профиль модели — `v1/examples/strata-qwen38fn.model.example.json` (`Qwen4` в этом репо не описывается).

## Установка и запуск

```bash
# вариант 1: из коробки этого репо
cd /path/to/project && /path/to/harness-core-simple/launch.sh

# вариант 2: плагин в сессию
claude --plugin-dir /path/to/harness-core-simple/v1

# внутри проекта — поднять харнесс
/harness-core:harness-init
```

Требования: git, python3. Минимальная совместимая версия Claude Code — **2.1.311**: `hooks.json` использует `PostToolBatch`/`PreCompact`, и на 2.1.88 весь файл хуков не проходит регистрацию (`Registered 0 hooks` — плагин грузится, но guard'ы мертвы). Проверено на 2.1.311: `claude plugin validate`, юнит-тесты (`python3 -m unittest discover -s v1/tests`), live E2E (`v1/tests/e2e/run.sh`).
Kill switch гейта: `HARNESS_GATE=0`. Тесты: `python3 -m unittest discover -s v1/tests`.
