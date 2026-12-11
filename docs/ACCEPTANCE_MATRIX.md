# Матрица приёмки R01–R13

Для каждого требования: шаги, ожидаемый результат, автотест, владелец исправления, известные ограничения.
Владелец исправления — тот, кто чинит, если тест падает (У1–У4).

## R01. Регистрация через помощника

- **Шаги**: `/start` → «Начать регистрацию» → имя → регион/населённый пункт → дата рождения → интересы → помощь → проверка → два согласия → «Отправить анкету».
- **Ожидаемо**: анкета сохранена, статус `pending`, рабочее меню недоступно до допуска; прерывание можно продолжить через `/start`; повторный `/start` не создаёт второй профиль.
- **Автотесты**: `tests/test_registration.py::test_registration_creates_draft`, `test_duplicate_registration_is_prevented`, `test_profile_is_saved`, `test_incomplete_registration_is_rejected`, `test_missing_consent_is_rejected`; `tests/test_bot.py::test_registration_resume_validate_edit_and_review`, `test_registration_accepts_russian_text_and_edits_existing_draft`.
- **Владелец**: У3 + У2.

## R02. Согласие родителя

- **Шаги**: несовершеннолетний 12–15 лет → «Ссылка для родителя» → родитель с другого аккаунта → три подтверждения → координатор проверяет → отдельно подтверждает анкету.
- **Ожидаемо**: до подтверждения доступа нет; отказ и отзыв блокируют; смена версии требует переоформления.
- **Автотесты**: `tests/test_parental.py::test_pending_has_no_access`, `test_verified_evidence_and_admission`, `test_revocation_blocks_access`, `test_child_cannot_submit_form`, `test_token_single_use`, `test_expired_token_invalid`, `test_parent_cannot_review_own_form`, `test_token_not_stored_in_plaintext`; `tests/test_bot.py::test_parental_review_before_minor_admission`.
- **Владелец**: У2 + У3.
- **Ограничение**: электронная форма — не доказательство родства; координатор проверяет отдельно.

## R03. Личное меню

- **Шаги**: `/start` от допущенного участника.
- **Ожидаемо**: 7 пунктов, пустые состояния объясняют, что делать.
- **Автотесты**: `tests/test_bot.py::test_menu_empty_states_and_form_cancellation`.
- **Владелец**: У3.

## R04. Полномочия

- **Шаги**: самоназначение, подмена `actor_id`, чужие профили; координатор выдаёт/отзывает роли.
- **Ожидаемо**: самоназначение запрещено, подмена отклоняется, отзыв прекращает доступ, чужие данные закрыты.
- **Автотесты**: `tests/test_authorization.py`, `tests/test_scopes.py`, `tests/test_gateway.py::test_forged_actor_rejected`, `test_participant_cannot_approve_other_registration`, `test_participant_cannot_grant_coordinator_role`, `test_revoked_access_is_not_cached`; `tests/test_chat_access.py::test_role_revocation`, `test_consent_withdrawal`; `tests/test_bot.py::test_another_sender_and_revoked_sender_cannot_use_buttons`.
- **Владелец**: У2.

## R05. Четыре типа чатов

- **Шаги**: привязка координационного, территориального, профильного и рабочего чата; «Доступные чаты» у участника.
- **Ожидаемо**: видны только разрешённые; ссылка с заявкой; после архивации ссылка не выдаётся.
- **Автотесты**: `tests/test_chat_access.py`; `tests/test_chats_archive.py::test_join_url_is_not_issued_for_archived_chat`, `test_join_requests_are_declined_after_archive_starts`; `tests/test_bot.py::test_invitation_access_and_inbox`.
- **Владелец**: У2 + У4.

## R06. Предложение мероприятия

- **Шаги**: «Предложить мероприятие» → название, место, дата со смещением, территория, тема, цель, помощь → «Подтвердить».
- **Ожидаемо**: в очереди координатора; повтор кнопкой не создаёт дубль; просроченная кнопка даёт «кнопка устарела».
- **Автотесты**: `tests/test_events.py`; `tests/test_bot.py::test_proposal_participation_tasks_and_report`, `test_menu_empty_states_and_form_cancellation`.
- **Владелец**: У1 + У3.

## R07. Ровно один главный ответственный

- **Шаги**: утверждение с назначением; передача ответственности.
- **Ожидаемо**: ровно один `owner_id`; передача атомарна; прежний теряет управление.
- **Автотесты**: `tests/test_participation.py::test_transfer_is_atomic_and_previous_owner_loses_management`, `test_concurrent_transfers_do_not_overwrite_the_winner`, `test_invalid_and_stale_transfer_leave_owner_unchanged`.
- **Владелец**: У1.

## R08. Подготовка, чат, задания, помощь

- **Шаги**: приглашение, приём заявок, назначение заданий; подбор помощников.
- **Ожидаемо**: участники входят по правилам; задания — только активным; подбор фильтрует по территории/интересам/помощи.
- **Автотесты**: `tests/test_participation.py::test_candidates_filter_admission_territory_interests_and_help`, `test_removal_revokes_reading_and_reapplication_requires_invitation`; `tests/test_tasks.py::test_assignment_requires_active_membership_and_valid_deadline`.
- **Владелец**: У1.

## R09. Задания и статусы

- **Шаги**: «Выполняется» / «Выполнено» / «Нужна помощь» (с пояснением).
- **Ожидаемо**: только текущий исполнитель; `needs_help` создаёт обращение; закрытое задание не переоткрывается.
- **Автотесты**: `tests/test_tasks.py::test_statuses_help_and_notifications`, `test_only_executor_can_report_and_only_own_tasks_are_visible`, `test_stale_concurrent_status_does_not_overwrite`, `test_reassignment_removes_previous_executor_access_and_clears_help`.
- **Владелец**: У1.

## R10. Напоминания и просрочки

- **Шаги**: `due_soon` за 24 ч, `overdue` после срока, повтор ответственного каждые 12 ч.
- **Ожидаемо**: рестарт не теряет; повторы не меняют бизнес-состояние; закрытое задание не напоминает; часовой пояс UTC.
- **Автотесты**: `tests/test_chats_reminders.py`; `tests/test_chats_config.py::BackgroundSettingsTest`.
- **Владелец**: У4.
- **Ограничение**: если процесс не работал всё окно `due_soon`, но срок впереди — уходит одно запоздавшее `due_soon`.

## R11. Отчёт и архив

- **Шаги**: отчёт (текст + 0–5 фото) → «Завершить» → доставка → архивация рабочего чата.
- **Ожидаемо**: без отчёта нельзя завершить; открытые задания требуют решения; доставка и архив подтверждаются отдельно; архив без доставки запрещён; история сохраняется, новые заявки отклоняются.
- **Автотесты**: `tests/test_tasks.py::test_completion_requires_report_and_explicit_resolution_of_open_tasks`, `test_completion_without_integration_is_closed_and_finished_tasks_stay_done`, `test_failure_during_completion_rolls_back_tasks_event_and_effects`; `tests/test_chats_delivery.py`; `tests/test_chats_archive.py`; `tests/test_bot.py::test_proposal_participation_tasks_and_report`, `test_report_without_photos_keeps_text_after_conflict`.
- **Владелец**: У4 + У1 + У3.
- **Ограничение**: Telegram не архивирует супергруппу целиком; `sendMessage`/`sendPhoto` не идемпотентны.

## R12. Координация получает только итоги и важные проблемы

- **Шаги**: обычный прогресс не уходит в координацию; идут `event.problem_reported` и `event.completed`.
- **Ожидаемо**: `task.changed` не отправляется в координацию; личные и рабочие чаты не используются.
- **Автотесты**: `tests/test_chats_delivery.py::test_does_not_send_task_changed_to_coordination`, `test_does_not_send_to_private_or_event_chats`; `tests/test_tasks.py::test_explicit_problem_escalates_but_ordinary_progress_does_not`, `test_statuses_help_and_notifications`.
- **Владелец**: У4.

## R13. Автономность без внешнего ядра

- **Шаги**: запуск без ядра; полный цикл проходит.
- **Ожидаемо**: регистрация и допуск без ядра; граница будущей интеграции — `ExternalIdentityService` за флагом.
- **Автотесты**: `tests/test_identity_integration.py::test_autonomous_work_without_external_identity`, `test_u1_event_workflow_with_u2_identity`, `test_external_linking_disabled_by_default`; `tests/test_integration.py::test_public_example_runs_in_a_separate_process_and_persists_workflow`.
- **Владелец**: У1 + У2.

## Сводка пробелов (закрыть в T23/T24)

- Двойные запросы на `approve`/`invite`/`assign`/`complete` покрыты не все.
- Полный сквозной сценарий с рестартами и недоступностью платформы — частично.
- Рестарт `ReminderScheduler` — не покрыт.