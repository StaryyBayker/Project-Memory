# Project Memory Portable

Локальная память разработки: история задач и решений, ревизии, доказательства
проверок и следующий шаг. Человек или ИИ-агент может продолжить работу после
смены чата или устройства, прочитав сохранённое состояние проекта.

## Скачать и установить

Откройте [GitHub Releases](https://github.com/StaryyBayker/Project-Memory/releases) и раздел **Assets** внизу выбранной версии. [Актуальный релиз](https://github.com/StaryyBayker/Project-Memory/releases/latest).

| Комплект | Для чего |
| --- | --- |
| [Полная версия 1.1.0](https://github.com/StaryyBayker/Project-Memory/releases/download/v1.1.0/project-memory-portable-1.1.0.zip) | Новая установка |
| [Обновление с 1.0.0](https://github.com/StaryyBayker/Project-Memory/releases/download/v1.1.0/project-memory-portable-1.1.0-update-from-1.0.0.zip) | Сохраняет UUID и историю существующей установки |
| [Исходники 1.0.0](https://github.com/StaryyBayker/Project-Memory/releases/download/v1.0.0/project-memory-portable-1.0.0-source.zip) | Историческая универсальная версия |

У каждого ZIP есть соседний файл SHA-256. В полном архиве есть инструкция
для пользователя и готовый запрос для ИИ-агента. Требуются Python 3.10+,
SQLite FTS5 и локальная файловая система с поддержкой жёстких ссылок.

- [Обновление и откат](docs/project-memory/PORTABLE.md)
- [Формат Project Memory и CAS](docs/project-memory/contract.md)
- [Что изменилось в 1.1.0](CHANGELOG.md)
- [Как использовался ИИ](AI_DISCLOSURE.md)

## Разработка

- tools/ — Project Memory, CAS, Model Router, Analytics, установщик и сборщик.
- docs/ — инструкции, форматы и нейтральные примеры.
- tests/ — изолированные тесты.
- releases/ — архивы исходников, установочный пакет и обновление.

    python -B -m unittest discover -s tests
    python -B tools/build_pm_kit.py --baseline releases/1.0.0/project-memory-portable-1.0.0-source.zip --out build

Каждая установка хранит свой UUID, историю и снимки в каталоге своего проекта.
