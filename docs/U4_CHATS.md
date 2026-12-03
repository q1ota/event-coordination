# У4. Адаптер Telegram-групп (T16)

У4 хранит привязку внутренних объектов к закрытым супергруппам Telegram и проверяет права бота перед записью в реестр. Личные диалоги и long polling остаются у У3. Этот модуль **не** вызывает `getUpdates` и не запускает второй поллер.

Приглашения, сверка членства, напоминания, доставка отчёта и архив мероприятия — задачи T17–T20. Методы ограничения участников в адаптере нужны для проверки D01; успешный bind не означает, что архив реализован.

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

Токен задаётся переменной окружения (по умолчанию `TELEGRAM_BOT_TOKEN`) либо локальным JSON с полем `telegram_token`. Файл с настоящим токеном храните как `u4.local.json` в корне репозитория или рядом со стендом и **не коммитьте**: это имя внесено в `.gitignore`. В Git остаётся только пример без секрета: `examples/u4_config.json` (имя переменной окружения).

## Настройка стенда

1. Создайте тестового бота через BotFather. Тот же токен, что у помощника У3: один бот, один процесс `getUpdates`.
2. Создайте закрытую супергруппу, добавьте бота администратором с правами из таблицы выше.
3. Узнайте `chat_id` супергруппы (отрицательное число вида `-100…`). В командах PowerShell передавайте его как `--chat-id=-1001234567890`, чтобы минус не разобрали как флаг.

```powershell
python -m event_coordination.chats --data-dir data/u3-demo init
$env:TELEGRAM_BOT_TOKEN = Read-Host "Токен тестового бота" -MaskInput
python -m event_coordination.chats --config examples/u4_config.json inspect --chat-id=-1001234567890
python -m event_coordination.chats --config examples/u4_config.json --data-dir data/u3-demo bind --kind coordination --scope-id "" --chat-id=-1001234567890
python -m event_coordination.chats --data-dir data/u3-demo list
```

Если токен удобнее держать в файле, создайте локальный `u4.local.json` с полем `telegram_token` и передайте `--config u4.local.json`. Этот файл не должен попадать в Git.

`inspect` только проверяет права. `bind` после успешной проверки записывает строку в `data/u3-demo/chats.sqlite`. Повтор той же пары `(kind, scope_id, chat_id)` обновляет заголовок и не создаёт вторую запись. Другой `chat_id` для того же объекта или тот же чат для другого объекта отклоняются.

Для территории, совета и мероприятия укажите внутренний ID области, не имя чата:

```powershell
python -m event_coordination.chats --data-dir data/u3-demo bind --kind territory --scope-id kazan --chat-id=-100111
python -m event_coordination.chats --data-dir data/u3-demo bind --kind council --scope-id education --chat-id=-100222
python -m event_coordination.chats --data-dir data/u3-demo bind --kind event --scope-id "<event-uuid>" --chat-id=-100333
```

Рабочий чат мероприятия привязывают после утверждения предложения в У1. Создание группы через Bot API в T16 не выполняется.

## Проверка D01 на тестовой группе

После `inspect` уполномоченный оператор может отдельно вызвать методы адаптера (не через CLI bind): `createChatInviteLink` со `creates_join_request=true`, `revokeChatInviteLink`, `banChatMember` / `unbanChatMember`, `restrictChatMember`. Результат каждой операции смотрят в Telegram. Ограничение отправки в группе — черновик будущей процедуры архива, а не закрытие T20.

Локальные автотесты подменяют Bot API и **не** обращаются к `api.telegram.org`.

```powershell
python -m unittest tests.test_chats_telegram tests.test_chats_bind -v
```

## Стык с У3

Помощник по-прежнему запускается `python -m event_coordination.bot` и обрабатывает только личные чаты. CLI У4 использует те же методы HTTP-клиента (`TelegramClient.call`) для `getChat` и соседних вызовов. Не запускайте второй long polling к тому же боту: Telegram вернёт 409.

Список чатов в меню У3 пока берётся из конфигурации У3, пока T17 не подключит реестр `chats.sqlite` как `ChatDirectory`.
