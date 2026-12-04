# Итог проверки У4

Документ фиксирует состояние адаптера групп после T16–T20 и локального аудита. Секреты, токены и персональные данные сюда не входят.

Повторный прогон реальных команд Telegram в этом аудите не выполнялся: `getUpdates`, отправка сообщений, `bind`, `reconcile`, `remind`, `deliver-reports` и `archive-chats` не запускались. Существующие файлы SQLite не изменялись.

## Назначение У4

У4 связывает внутренние объекты с закрытыми супергруппами Telegram и выполняет фоновую работу в процессе помощника У3:

- реестр привязок и проверка прав бота;
- приглашения с заявкой на вступление и решение по `chat_join_request`;
- сверка известного членства с доступом У2;
- личные напоминания о сроках и запросах помощи;
- доставка итогового отчёта в координационный чат;
- архив рабочего чата мероприятия: отзыв ссылок, отказ по известным заявкам, запрет отправки сообщений, остановка будущих напоминаний.

Личные диалоги и единственный `getUpdates` остаются у У3. Бизнес-состояния мероприятий и заданий остаются у У1. Решение о доступе принимает У2 (`ChatAccessService.can_access_sender`).

## Реализованные этапы

| Этап | Что делает код |
| --- | --- |
| T16 | `chats.sqlite`, `bind` / `inspect` / `list`, групповые методы через `TelegramClient.call` |
| T17 | `createChatInviteLink` с `creates_join_request=true`, запись заявки, approve/decline после проверки У2 |
| T18 | `reminder_jobs`: `due_soon`, `overdue`, повтор ответственному, запрос помощи |
| T19 | `report_deliveries` и `report_delivery_parts`, отправка в чат `kind=coordination` |
| T20 | `chat_archives` только для `kind=event` после успешной доставки отчёта |

Фоновые шаги запускает `TickScheduler` внутри `python -m event_coordination.bot`. CLI `python -m event_coordination.chats` нужен для инициализации и ручного обслуживания и сам polling не создаёт.

## Результаты стенда

Функциональная проверка T16–T20 на тестовом Telegram-стенде пройдена. Ниже — переданные результаты, не повторный прогон.

T17. Бот создавал приглашения с `creates_join_request=true`. Заявка приходила в уже существующий polling У3 и записывалась в SQLite. Пользователь без активного членства получил `decision=decline`, `status=succeeded`. Второй аккаунт прошёл проверку вступления.

T18. По заданию «Тест 2» доставлены личные сообщения `due_soon` и `overdue`. В `reminder_jobs` оба статуса `succeeded`, поле ошибки пустое.

T19. Итоговый отчёт мероприятия «Test» сохранён и доставлен в координационную группу. `report_deliveries.status=succeeded`. Текстовая часть в `report_delivery_parts` имеет статус `succeeded`.

T20. Отдельное мероприятие `644ea3a1-1777-43c8-b880-d0c02baa1b1e`, рабочий чат `-1005635794061`. Прочитанная строка `chat_archives`:

- `status=archived`;
- `invites_revoked=1`;
- `pending_requests_processed=1`;
- `permissions_restricted=1`;
- `reminders_stopped=1`;
- `archived_at=2026-12-04T12:57:32.731780+00:00`;
- `last_error` пустой.

Координационный чат `-1005854560133` не архивировался.

## Локальная проверка при аудите

- Ветка `fix/audit-R4-migrations-docs`, HEAD `ccd8c13`.
- `python -m compileall -q event_coordination` — без ошибок.
- `python -m pytest tests --co` — собрано 426 тестов.
- `python -m unittest discover -s tests` — 426 тестов, все успешны (Python 3.12.4). Сообщения `ERROR` и `INFO` в выводе — ожидаемые журналы отрицательных сценариев, не падения.
- `git diff --check` — замечаний нет.
- Вызовов Bot API во время аудита не было.

## Подтверждённые свойства кода

- `getUpdates` в рабочем коде вызывается только в `poll` (`event_coordination/bot/telegram.py`).
- Групповые методы, напоминания и доставка отчёта идут через `TelegramClient.call`.
- `pending_adapter_messages` выбирает только `task.help_requested` и `event.completed` с `audience=report_delivery`, страницами по 500, не подтверждая чужие темы.
- Успешная доставка не отправляется снова. `sending` после рестарта становится `unknown` и сам не повторяется. `--retry` и `--confirm` предупреждают оператора.
- `TickScheduler` работает в том же процессе и не останавливается из-за ошибки polling.
- Неизвестный HTTP 400 и 403 при архивации дают `awaiting_operator`, а не ложный успех.
- `archive_blocks_joins` удерживает заявки для `pending`, `in_progress`, `partially_archived`, `awaiting_operator` и `archived`. Статус `failed` заявки не блокирует.
- Архив ставится в очередь только для привязки `kind=event` с тем же `scope_id`, и только после `report_deliveries.status=succeeded`. Совпадение с координационным `chat_id` отклоняется.
- Схема `chats.sqlite` версии 2. С версии 1 добавляется `creates_join_request`; старые ссылки получают `NULL`, а не `1`. Строки не удаляются.
- Новая ссылка записывается только при `creates_join_request=true` в ответе Telegram.
- Единственное изменение `event_coordination/storage.py` после У3 — чтение отфильтрованного outbox. Состояния мероприятий, заданий и правила У2 не переписывались.

## Известные ограничения

- Telegram не архивирует супергруппу целиком. У4 отзывает известные ссылки, отклоняет известные заявки и закрывает отправку. История сообщений остаётся. Неизвестные участники группы сверкой не исключаются.
- Повтор `sendMessage` / `sendPhoto` не идемпотентен. Статус `unknown` требует ручного `--retry` или `--confirm`.
- Если Telegram примет `createChatInviteLink`, но не подтвердит `creates_join_request=true`, ссылка пользователю не возвращается и в реестр не пишется. Уже созданная на стороне Telegram ссылка этим отказом не отзывается.
- Ошибка доставки отчёта с HTTP 400 или 403 записывается как `failed` и позже повторяется. Для архива такие ответы переводятся в `awaiting_operator`.
- Клиент проверяет TLS-сертификат и не отключает проверку. Перехват с самоподписанным сертификатом обрывает вызов до ответа Telegram.
- Каталог `data/` в Git не входит. Его нельзя удалять: там стендовые базы. При следующем открытии `ChatStore` база версии 1 получит колонку `creates_join_request` без удаления строк.

## Порядок запуска

Из корня репозитория, Python 3.12+:

```powershell
python -m event_coordination.chats --data-dir data/u3-demo init
python -m event_coordination.bot --config examples/u3_config.json --data-dir data/u3-demo --check-config
```

Токен процесса помощника задаётся только переменной `TELEGRAM_BOT_TOKEN`. Пример `examples/u4_config.json` содержит имя переменной, не сам токен. Локальный `u4.local.json` не коммитится.

Рабочий запуск — один процесс:

```powershell
python -m event_coordination.bot --config examples/u3_config.json --data-dir data/u3-demo
```

Второй процесс с `getUpdates` для того же бота не запускать. Команды `remind`, `deliver-reports` и `archive-chats` не вызывать параллельно с уже работающим помощником: оба возьмут одну очередь.

Подробности команд, интервалов и миграций — в [инструкции У4](U4_CHATS.md).
