# У4. Адаптер Telegram-групп (T16)

У4 хранит привязку внутренних объектов к закрытым супергруппам Telegram и проверяет права бота перед записью в реестр. Личные диалоги и long polling остаются у У3. Этот модуль **не** вызывает `getUpdates` и не запускает второй поллер.

Приглашения, сверка членства, напоминания, доставка отчёта и архив рабочего чата мероприятия уже работают. Telegram не даёт полноценного «архива группы»: У4 отзывает известные ссылки, отклоняет заявки и закрывает отправку сообщений через `setChatPermissions`. История сообщений не удаляется. Координационный чат платформы не архивируется.

## Что уже можно сделать

- Проверить бота (`getMe`) и супергруппу (`getChat`, `getChatAdministrators`, `getChatMember`).
- Вызвать групповые методы Bot API через существующий `TelegramClient.call` без внешних библиотек.
- Привязать `chat_id` к виду чата и области (`coordination` / `territory` / `council` / `event`).
- Повторить bind с теми же параметрами без дубля в `chats.sqlite`.

## Права бота

Координатор создаёт супергруппу вручную, добавляет бота и выдаёт ему права администратора:

| Право в Telegram | Зачем |
| --- | --- |
| Добавление участников / пригласительные ссылки (`can_invite_users`) | Ссылки с заявкой на вступление (T17) |
| Блокировка участников (`can_restrict_members`) | Удаление, запрет повторного входа, ограничение отправки (T17, проверка архива) |

Бот должен быть администратором супергруппы, не обычным участником. Базовая группа (не супергруппа) и канал не принимаются. Режим Privacy Mode в BotFather для рабочих групп удобнее отключить, но для администратора это не заменяет перечисленные права.

## Токен Telegram

Источники токена **различаются** у процесса помощника и у CLI У4. Реальный токен не храните в Git.

| Процесс | Откуда читается токен |
| --- | --- |
| `python -m event_coordination.bot` | Только переменная окружения `TELEGRAM_BOT_TOKEN`. Поля JSON `telegram_token` и `telegram_token_env` **не** используются. |
| `python -m event_coordination.chats` | Сначала переменная, имя которой задаёт `telegram_token_env` (по умолчанию `TELEGRAM_BOT_TOKEN`), затем поле `telegram_token` в локальном JSON. |

Файл с настоящим токеном для CLI храните как `u4.local.json` в корне репозитория или рядом со стендом и **не коммитьте**: это имя внесено в `.gitignore`. В Git остаётся только пример без секрета: `examples/u4_config.json` (имя переменной окружения). `examples/u3_config.json` токен не содержит.

## Настройка стенда

1. Создайте тестового бота через BotFather. Тот же токен, что у помощника У3: один бот, один процесс `getUpdates`.
2. Создайте закрытую супергруппу, добавьте бота администратором с правами из таблицы выше.
3. Узнайте `chat_id` супергруппы (отрицательное число вида `-100…`). В командах PowerShell передавайте его как `--chat-id=-1001234567890`, чтобы минус не разобрали как флаг.
4. Инициализируйте `chats.sqlite` (создаёт файл и применяет миграции схемы). Затем проверьте права и привяжите чат.

```powershell
python -m event_coordination.chats --data-dir data/u3-demo init
$env:TELEGRAM_BOT_TOKEN = Read-Host "Токен тестового бота" -MaskInput
python -m event_coordination.chats --config examples/u4_config.json inspect --chat-id=-1001234567890
python -m event_coordination.chats --config examples/u4_config.json --data-dir data/u3-demo bind --kind coordination --scope-id "" --chat-id=-1001234567890
python -m event_coordination.chats --data-dir data/u3-demo list
```

Если токен для CLI удобнее держать в файле, создайте локальный `u4.local.json` с полем `telegram_token` и передайте `--config u4.local.json`. Этот файл не должен попадать в Git.

`inspect` только проверяет права. `bind` после успешной проверки записывает строку в `data/u3-demo/chats.sqlite`. Повтор той же пары `(kind, scope_id, chat_id)` обновляет заголовок и не создаёт вторую запись. Другой `chat_id` для того же объекта или тот же чат для другого объекта отклоняются.

Для территории, совета и мероприятия укажите внутренний ID области, не имя чата:

```powershell
python -m event_coordination.chats --data-dir data/u3-demo bind --kind territory --scope-id kazan --chat-id=-100111
python -m event_coordination.chats --data-dir data/u3-demo bind --kind council --scope-id education --chat-id=-100222
python -m event_coordination.chats --data-dir data/u3-demo bind --kind event --scope-id "<event-uuid>" --chat-id=-100333
```

Рабочий чат мероприятия привязывают после утверждения предложения в У1. Создание группы через Bot API не выполняется.

После `bind` запустите (или перезапустите) процесс помощника: фоновые задачи У4 идут в том же процессе через `TickScheduler`, а не через второй `getUpdates`.

```powershell
python -m event_coordination.bot --config examples/u3_config.json --data-dir data/u3-demo --check-config
python -m event_coordination.bot --config examples/u3_config.json --data-dir data/u3-demo
```

## Команды CLI

Модуль `python -m event_coordination.chats` **не** запускает бота и **не** вызывает `getUpdates`. Обычный запуск — `python -m event_coordination.bot`. Команды ниже — инициализация, диагностика и ручное обслуживание.

Общие аргументы: `--data-dir` (по умолчанию `data`), `--config` (необязательный JSON; не кладите токен в Git).

| Команда | Назначение | Когда использовать |
| --- | --- | --- |
| `init` | Создать `chats.sqlite` и применить ещё не выполненные миграции. Telegram не вызывается. Повтор безопасен. | Первый запуск каталога данных и после обновления кода |
| `inspect --chat-id=-100…` | Проверить, что бот — администратор супергруппы с нужными правами. В реестр не пишет. | Диагностика перед `bind` |
| `bind --kind … --scope-id … --chat-id=-100…` | Повторить проверку прав и записать привязку. Для `coordination` `--scope-id` пустой. | Настройка стенда оператором |
| `list` | Показать привязки из `chats.sqlite`. | Диагностика |
| `reconcile` | Разовая сверка известных участников с доступом У2. `--interval N` повторяет в этом процессе каждые N секунд (`0` — один раз). | Ручное обслуживание; в штате делает `TickScheduler` |
| `remind` | Разовая отправка персональных напоминаний о сроках. | Ручное обслуживание |
| `deliver-reports` | Разовая доставка итогов в координационный чат. | Ручное обслуживание |
| `resolve-report-delivery --event-id <id> --retry` | Разрешить повтор незавершённых частей доставки со статусом `unknown`/`sending`. Уже подтверждённые фото не отправляются снова. Telegram не даёт ключ идемпотентности: если предыдущий `sendMessage`/`sendPhoto` уже прошёл, повтор **может создать дубль**. Перед запуском посмотрите координационный чат. | Ручное разрешение после сбоя |
| `resolve-report-delivery --event-id <id> --confirm` | Пометить доставку успешной **без отправки**. Наличие сообщения в чате **не** проверяется через Bot API: оператор должен сам посмотреть координационный чат. | Ручное разрешение, если сообщение уже видно |
| `archive-chats` | Разовая архивация рабочих чатов завершённых мероприятий. | Ручное обслуживание |

`--retry` и `--confirm` взаимоисключающие; нужен ровно один из них.

## Конфигурация процесса помощника

Интервалы У4 читает `python -m event_coordination.bot` из JSON (`examples/u3_config.json`). Отсутствующие ключи получают значения по умолчанию из кода. `0` для интервала отключает соответствующий `maybe_run`. Значение должно быть целым `>= 0` (для порогов напоминаний — см. таблицу).

| Параметр | Назначение | По умолчанию |
| --- | --- | --- |
| `reconcile_interval_seconds` | Пауза сверки членства | `3600` |
| `report_delivery_interval_seconds` | Пауза доставки итогов | `60` |
| `chat_archive_interval_seconds` | Пауза архива рабочего чата | `60` |
| `reminders.interval_seconds` | Пауза планировщика напоминаний | `60` |
| `reminders.due_soon_hours` | Окно «скоро срок» до дедлайна, часы, `>= 0` | `24` |
| `reminders.overdue_after_hours` | Сдвиг просрочки относительно дедлайна, часы, `>= 0` | `0` |
| `reminders.owner_repeat_hours` | Повтор ответственному после просрочки, часы, `>= 1` | `12` |
| `reminders.retry_base_seconds` | База экспоненциальной паузы повтора отправки, секунды, `>= 1` | `30` |

Эти ключи не читаются CLI У4 (кроме токена). Не добавляйте в JSON поля, которые код не использует. Токен бота в `u3_config.json` не задаётся.

Фоновые задачи запускает `TickScheduler` **в том же процессе**, что и единственный `getUpdates`. Ошибки long polling (429, 5xx, сеть) не останавливают tick. Второй polling не создаётся.

## Версия схемы `chats.sqlite`

Реестр версионируется через SQLite `PRAGMA user_version`. Текущая версия — `2`.

- Новый файл: применяется `schema.sql`, выставляется `user_version = 2`.
- Существующий файл версии `1`: в `invite_links` добавляется `creates_join_request`. Уже сохранённые ссылки получают `NULL` (неизвестно), не `1`. Адрес ссылки и остальные строки не меняются.
- Существующий файл без версии (`user_version = 0`, в том числе базы T16–T20 и R1–R3): создаются недостающие таблицы, расширяется CHECK `report_deliveries` (`sending` / `unknown`), добавляется `report_delivery_parts`. Затем применяется версия 2: у `invite_links` появляется `creates_join_request`, если колонки ещё нет. Строки не удаляются.
- Файл уже с актуальной версией: повторный `init` и открытие `ChatStore` ничего не меняют.
- Ошибка миграции откатывает транзакцию: `user_version` не повышается, частичные DDL не остаются.
- Файл с версией новее кода процесс не открывает и данные не трогает.

## Проверка D01 на тестовой группе

После `inspect` уполномоченный оператор может отдельно вызвать методы адаптера (не через CLI bind): `createChatInviteLink` со `creates_join_request=true`, `revokeChatInviteLink`, `banChatMember` / `unbanChatMember`, `restrictChatMember`. Результат каждой операции смотрят в Telegram.

Локальные автотесты подменяют Bot API и **не** обращаются к `api.telegram.org`.

```powershell
python -m unittest tests.test_chats_telegram tests.test_chats_bind -v
```

## Стык с У3

Помощник по-прежнему запускается `python -m event_coordination.bot` и обрабатывает только личные чаты. CLI У4 использует те же методы HTTP-клиента (`TelegramClient.call`) для `getChat` и соседних вызовов. Не запускайте второй long polling к тому же боту: Telegram вернёт 409.

Если в `data-dir/chats.sqlite` есть хотя бы одна привязка, бот берёт список чатов из реестра У4 (`BoundChatDirectory`) вместо JSON `ConfiguredChats`. Ссылка в меню выдаётся через `createChatInviteLink` с заявкой на вступление после повторной проверки `ChatAccessService`. Ссылка сохраняется и возвращается только если Telegram подтвердил `creates_join_request=true`. Иначе она пользователю не выдаётся и в `invite_links` не записывается. Пока привязок нет, стенд У3 продолжает использовать чаты из конфигурации.

Тот же процесс `getUpdates` принимает `chat_join_request` и передаёт заявку в `JoinRequestHandler`. Перед `approveChatJoinRequest` / `declineChatJoinRequest` доступ проверяется через `ChatAccessService.can_access_sender`. Неизвестный чат и отсутствие права дают отказ. Результат пишется в `join_requests`; успех фиксируется только после ответа Telegram. Повтор того же `update_id` не вызывает второй успешный approve.

Отзыв членства (`MembershipRevocation`) исключает пользователя через `banChatMember`, затем `unbanChatMember`, чтобы при восстановлении права в У2 можно было снова подать заявку. Пока У2 не даёт доступ, новая заявка отклоняется; старая успешная заявка не используется как разрешение. HTTP 400 считается «пользователь уже не в чате» только при документированном `USER_NOT_PARTICIPANT`. `USER_ADMIN_INVALID`, `CHAT_ADMIN_REQUIRED`, неизвестный 400 и 403 — не успех; в SQLite пишется `failed`.

Периодическая сверка (`MembershipReconciler`) сравнивает известных участников из журналов У4 (успешные заявки, отзывы, прошлые сверки) с `ChatAccessService`. Полный roster Telegram не запрашивается: неизвестные люди в группе не считаются нарушителями и не исключаются. Если доступ отозван, вызывается `MembershipRevocation`; при действующем праве ничего не делается. Координаторы и администраторы координационного чата не исключаются этой сверкой. Чат с записью архива в `chat_archives`, которую `archive_blocks_joins` считает блокирующей, не подвергается ban/unban: история должна оставаться доступной. Отсутствие записи архива не считается архивом. Ошибка проверки одного чата не останавливает остальные; сбой У2 внутри чата по-прежнему не применяет запланированные отзывы этого чата. Журнал `membership_reconciliations` хранит чат, Telegram ID, результат проверки, действие, статус и время.

Сверка запускается тем же процессом помощника из фонового `tick` (интервал `reconcile_interval_seconds`, по умолчанию 3600; `0` отключает). `tick` идёт в том же процессе независимо от успеха `getUpdates`. Второй polling не создаётся. Разовая сверка: `python -m event_coordination.chats --data-dir data/u3-demo reconcile`. Повтор с паузой в процессе У4 без `getUpdates`: `--interval 3600`.

Напоминания о сроках (`ReminderScheduler`) читают открытые задания из `events.sqlite` и пишут `reminder_jobs` в `chats.sqlite`. Сравнение сроков идёт в UTC. Пороги D05 задаются в конфигурации (`reminders.due_soon_hours` = 24, `overdue_after_hours` = 0, `owner_repeat_hours` = 12, `interval_seconds` = 60). Исполнителю уходит личное напоминание за 24 часа и уведомление сразу после срока; ответственному — повтор каждые 12 часов после просрочки. Если процесс не работал всё окно `due_soon`, но срок ещё впереди, при следующем запуске уходит одно запоздавшее `due_soon` (повтор уже успешного не шлётся). Если срок уже наступил, `due_soon` задним числом не отправляется — срабатывает `overdue`. Запрос помощи из outbox У1 (`task.help_requested`) доставляется ответственному в личные сообщения, не в координационный чат. Перед отправкой перечитываются задание, мероприятие и допуск У2; статусы У1 не меняются. Успех пишется только после `sendMessage`. Разовый запуск: `python -m event_coordination.chats --data-dir data/u3-demo remind`.

Доставка итогов (`ReportDeliveryService`) читает из outbox У1 только `event.completed` с `audience=report_delivery`. Сообщение `task.changed` в координацию не отправляется. Отчёт берётся из `BotStore.read_report(event_id)`, координационный чат — из реестра У4 (`kind=coordination`, пустой `scope_id`), того же источника, что и `BoundChatDirectory`. Текст уходит через `sendMessage`; при наличии Telegram `file_id` — через `sendPhoto` (подпись, если она укладывается в 1024 символа). Несколько фотографий отслеживаются по отдельности: подтверждённый `sendPhoto` не повторяется, если следующая фотография ещё не отправлена. Личные чаты участников и рабочие чаты мероприятия не используются.

Состояние отправки пишется в SQLite **до** вызова Telegram. Статусы `report_deliveries`: `pending` (ждёт отправки), `sending` (запрос начат), `succeeded` (Telegram подтвердил), `unknown` (процесс прервался после начала отправки, результат неизвестен), `failed` (ошибка, повтор безопасен: 429, 5xx, сеть). Успех с `message_id` Telegram фиксируется только после ответа Bot API; тогда же вызывается `acknowledge_message`. `unknown` **не** отправляется автоматически: Telegram не даёт idempotency key и не отдаёт историю сообщений бота, поэтому exactly-once не гарантируется. Компромисс: лучше ручная проверка, чем молчаливый дубль в координационном чате. Неопределённые записи не теряются.

Если отчёта ещё нет, событие outbox не подтверждается. HTTP 429 учитывает `retry_after`; прочие безопасные ошибки — экспоненциальная пауза до часа. Ошибка одного мероприятия не останавливает остальные. Повтор того же `(event_id, coordination_chat_id)` не создаёт вторую успешную отправку. После рестарта процесс читает `chats.sqlite`: `succeeded` не шлётся снова, `failed`/`pending` можно повторить, `sending` становится `unknown`. Оператор: `python -m event_coordination.chats --data-dir data/u3-demo resolve-report-delivery --event-id <id> --retry` или `--confirm` (см. таблицу команд: `--retry` может дать дубль; `--confirm` не проверяет чат через API).

Таблица `report_deliveries` в `chats.sqlite`: `event_id`, `outbox_message_id`, `coordination_chat_id`, `status`, `attempts`, `next_attempt_at`, `last_attempt_at`, `delivered_at`, `telegram_message_id`, `last_error`. Части отправки — `report_delivery_parts` (`position`, `kind` text/photo, `file_id`, `telegram_message_id`, `status`). Уникальный ключ `(event_id, coordination_chat_id)` не даёт второй доставки одного отчёта в тот же координационный чат.

`ReportDeliveryService.get` реализует `CompletionReader`: при подтверждённой отправке выставляет `CompletionEvidence.report_delivered` с тем же `report_id`, что в `BotStore`. Статус мероприятия У1 не меняется. Процесс помощника вызывает `maybe_run` из фонового `tick` (`report_delivery_interval_seconds`, по умолчанию 60; `0` отключает). Разовый запуск: `python -m event_coordination.chats --data-dir data/u3-demo deliver-reports`.

Архив рабочего чата (`ArchiveService`) начинается только после успешной доставки отчёта и только для привязки `kind=event` с `scope_id=event_id`. Координационный чат, территории и советы не трогаются. Если рабочего чата нет или отчёт ещё не доставлен, разрушительных вызовов нет.

Последовательность: повторная проверка готовности; отзыв известных invite-ссылок (`revokeChatInviteLink`, в том числе `invite_link` из `getChat` и ссылок, сохранённых при выдаче из `BoundChatDirectory`); отклонение известных незавершённых заявок (`declineChatJoinRequest`); запрет обычных сообщений через `setChatPermissions` (история не удаляется, участники не исключаются массово); отмена будущих `reminder_jobs` этого мероприятия без удаления уже отправленных. `exportChatInviteLink` не вызывается: он создал бы новую ссылку. `deleteChatHistory` не вызывается: такого гарантированного метода для супергруппы у бота нет.

Если у бота нет `can_restrict_members` или Telegram вернул 403, статус `awaiting_operator`, `chat_archived` не выставляется. HTTP 429 учитывает `retry_after`; уже подтверждённые шаги при повторе не выполняются заново. Ошибка одного мероприятия не останавливает остальные.

`JoinRequestHandler` отклоняет новые заявки, если архивация начата или завершена. `BoundChatDirectory.join_url` в этом состоянии не создаёт ссылок.

## Статусы архивации

Таблица `chat_archives`: `event_id`, `telegram_chat_id`, `status`, флаги шагов, `attempts`, `next_attempt_at`, `archived_at`, `last_error`. Уникальный ключ `(event_id, telegram_chat_id)`. `ArchiveService.get` выставляет `CompletionEvidence.chat_archived` только при `status=archived` и том же `report_id`. Статус мероприятия У1 не меняется: архив домена выполняется командой У1, когда есть и доставка, и `chat_archived`. Процесс помощника передаёт `ArchiveService` в `setup(..., delivery=...)` и вызывает его из того же `tick` (`chat_archive_interval_seconds`, по умолчанию 60). Разовый запуск: `python -m event_coordination.chats --data-dir data/u3-demo archive-chats`.

Ограничение SQL и код допускают все значения ниже. Текущий `ArchiveService` **не записывает** `in_progress`; если такая строка есть в старой базе, она сохраняется и обрабатывается как незавершённая работа.

| Статус | Кто выставляет | Поведение |
| --- | --- | --- |
| `pending` | `ensure_chat_archive` при постановке в очередь | Попадает в `due_chat_archives`, блокирует новые заявки |
| `in_progress` | Текущий код не записывает; допускается схемой для старых файлов | Как незавершённая работа: повтор в `due_chat_archives`, `archive_blocks_joins` = да |
| `partially_archived` | Повтор после части успешно подтверждённых шагов | Повтор незавершённых шагов, заявки блокируются |
| `awaiting_operator` | Нет права `can_restrict_members` или HTTP 403 | Ждёт оператора, заявки блокируются, `chat_archived` не выставляется |
| `failed` | Повтор, если ни один шаг ещё не подтверждён | Снова в очереди `due_chat_archives`. **Не** блокирует заявки (`archive_blocks_joins` = нет), пока статус снова не сменится |
| `archived` | Все шаги подтверждены | Терминальный успех, `chat_archived` = да, заявки блокируются |

После `bind` перезапустите процесс помощника, чтобы он подхватил реестр. Тот же `TelegramClient`, что обслуживает личные диалоги, передаётся в адаптер групп; отдельный `getUpdates` не запускается.
