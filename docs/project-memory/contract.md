# Контракт Project Memory v1 и интеграции

Схема: [task.schema.json](task.schema.json). Исполнимый валидатор —
`tools/project_memory.py:Memory.validate_record`; он дополнительно проверяет
пути, privacy patterns и ссылки evidence. Формат — UTF-8 JSON, без внешних
сервисов. Номер схемы обязателен; неизвестная версия отклоняется, а не
«исправляется» автоматически. JSON с повторяющимися ключами недопустим.

## Идентичность и хранение

`task_id = PM-YYYYMMDD-12hex` создаётся один раз (дата события + случайный UUID
suffix), не меняется при переименовании задачи или смене модели. `origin_key`
— уникальный ключ импорта/задачи, например существующий `IDENTITY-01`.
Одинаковый ключ запрещает дублирование; одинаковый симптом не запрещает новую
задачу. Создатель сначала выполняет поиск.

`tasks/<task_id>/<revision:06d>.json` — полный неизменяемый снимок. Первая
ревизия имеет `previous_sha256: null`; последующие содержат SHA-256 точных
байтов предыдущей. `created_at` неизменяем; `updated_at` выставляет writer,
UTC ISO 8601 с timezone. `occurred_on` — дата события, независимо от импорта.
Пропущенная ревизия, неверный SHA или конфликт одинакового номера — ошибка.
Ревизии не являются цифровой подписью; от злонамеренной переписи всей цепочки
защищает только отдельная доверенная история/backup.

## Поля записи

| Поле | Смысл |
| --- | --- |
| `status`, `title`, `summary`, `problem` | Жизненный цикл, компактная суть и исходный симптом |
| `root_cause`, `claims` | `{text, state, confidence, evidence}`; state: confirmed/hypothesis/refuted/superseded; confidence: high/medium/low; evidence: массив E-ID |
| `attempts` | `{approach, outcome, reason, evidence}`; outcome: failed/rejected/succeeded/not_tested. «Не пробовали» отличается от неудачи |
| `solution`, `limitations`, `recheck` | Что изменили и почему, оставшиеся границы, что проверить при повторном симптоме |
| `evidence` | `{id, path, sha256, kind, note}`; kinds: code/test/report/document; только repo-relative пути без `..`, runtime и секретов |
| `checks` | `{command, result, environment, evidence}`; result: passed/failed/skipped/not_run/historical; окружение и дата проверки должны быть описаны |
| `files`, `components`, `tags` | Связь с кодом и поисковые признаки; строки без пользовательских данных |
| `related` | `{task_id, type, reason}`; type: related_to/supersedes/recurrence_of. Связь направленная, reason обязателен |
| `git` | `{base_commit, commits, worktree_note}`; только полные SHA или null для base. Commits — доказанные commits изменения; base — исходный ref, не подтверждение исправления |
| `checkpoint` | `{summary, next_steps, questions}`; последнее существенное состояние и точные действия для продолжения |
| `assessment` | `{complexity, risk, basis}`; unknown/low/medium/high. Экспертная оценка с причиной, не измеренная метрика |
| `extensions` | Объект для будущих namespaced данных; остальная структура закрыта для неизвестных полей |

`confirmed` означает подтверждение в указанной области evidence, не вечную
истину. Историческая запись должна прямо обозначать это в тексте и `checks`.
Изменение статуса знания создаёт новую ревизию, сохраняя опровергнутые попытки.
Для `supersedes` указать заменённую задачу и объяснить границы отмены; сам факт
связи не переписывает её историю. Непроверенные сведения не повышать до high.

## Обмен с Model Router и Development Analytics

```powershell
python tools/project_memory.py export
python tools/project_memory.py context "тема" --limit 5
python tools/project_memory.py show TASK_ID --revision 2
```

`export` возвращает `{schema_version: 1, kind: "project-memory.tasks", tasks: [...]}`
с последними снимками. Для обычного восстановления контекста использовать
ограниченный `context/search/show`, не полный экспорт. CLI печатает только JSON,
ошибки — JSON в stderr; exit 0 — успех, 1 — ошибки validate, 2 — отказ команды.
`validate.warnings` и `summaries[].stale` не являются успешной проверкой продукта.

Router получает task_id/revision, assessment с basis, компоненты,
attempts, checks и связанные задачи. Он должен учитывать свежесть evidence,
unknown и историческую область проверок. Совпадение терминов не разрешает
автоматически повторить старое действие или выбрать «победившую» модель.

Router сохраняет run snapshots, не меняя старые ревизии задач.
Ниже минимальный envelope run этапа 2 (полный исполнимый контракт — Router):

```json
{
  "schema_version": 1,
  "kind": "development.run",
  "run_id": "UUID",
  "task_id": "PM-YYYYMMDD-12hex",
  "task_revision": 2,
  "model": null,
  "reasoning_effort": null,
  "started_at": "UTC ISO 8601",
  "finished_at": null,
  "outcome": "unknown",
  "metrics": {"tokens": null, "duration_seconds": null, "cost": null},
  "evidence": []
}
```

Неизвестные модель/токены/стоимость остаются null; их нельзя выводить из названия
чата, времени файла или успешного теста. `run_id` обеспечивает идемпотентность
snapshots, task_id связывает несколько моделей с одной задачей, task_revision
фиксирует известный им контекст. События и короткие ссылки на snapshots хранятся
в `extensions["development_analytics.v1"]`, оценки Router — в
`extensions["model_router.v1"]`. Extension не меняет семантику базовых полей.

Реализованный [Model Router v1](../model-router/README.md) хранит рекомендации
и последние snapshots runs в `extensions["model_router.v1"]` через тот же writer,
lock и expected revision. При завершении running run новая PM-ревизия сохраняет
старый снимок в истории. [Development Analytics v1](../development-analytics/README.md)
сохраняет в `development_analytics.v1` append-only события: ссылки на snapshots,
quality observations, measurement, profile и account quota. Отдельной истории
задач нет; PM writer валидирует extension, provenance, контекст и неизменность
опубликованных событий. Запись Router run и ссылки Analytics атомарна.

Старые snapshots доступны через read-through без миграции; явный `migrate` добавляет
только детерминированные ссылки новой PM-ревизией, сохраняя старые байты. Новые
Router decisions v2 включают advisory feedback; decisions v1/runs v1 читаются.
Неизвестные версии отклоняются, метрики с неизвестным provenance не становятся
измерениями. Отчёт по запросу: `python tools/project_memory.py analytics`.
Схема событий, privacy/retention и источники метрик описаны в Analytics. Ядро PM v1
не выбирает модель, не запускает фоновый мониторинг, телеметрию, сетевой обмен
или расписание сводок. Схема базовой записи и старые ревизии не изменены.

Общий writer также защищает Router от обхода через обычный `save`: опубликованные
decisions дополняются, runs не удаляются, terminal run неизменяем, identity/model
незавершённого run сохраняются. Неизвестный `model_router.*` namespace отклоняется.
Это проверка сохранности истории без каталога и рекурсивного обхода связанных задач;
полную семантику decisions и ссылок проверяет также `model_router.py validate`.

## Границы надёжности

OS lock + optimistic revision защищают одну общую файловую систему от
параллельной записи; Git merge между worktree требует разрешения конфликтов.
После сбоя до atomic replace предыдущая ревизия остаётся полной. После replace
опубликована новая полная ревизия; при потерянном ответе сначала `show`, затем
повтор с актуальным expected revision. Старая expected revision не дублирует запись.

Файлы месячной сводки и manifest публикуются отдельно; прерывание между ними
обнаруживается SHA/отсутствующим manifest и устраняется повтором `summary`.
Индекс — транзакционная производная, повреждение устраняется `reindex`.
История не защищена от потери диска до Git commit/внешней резервной копии;
автосохранение означает только явный checkpoint после этапа, не запись каждого
токена модели. Существующий механизм backup данных бота не расширяется.
