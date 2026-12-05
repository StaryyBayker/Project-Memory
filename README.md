# Project Memory Portable 1.0.0

Локальные записи о разработке для человека и ИИ-агента: задачи, ревизии,
результаты проверок и инструкции для следующей сессии.

Это универсальный архив исходников версии 1.0.0. Точные байты кода, схем
и тестов сохранены. Для новой установки используйте 1.1.0.

Для исторической установки 1.0.0 извлеките архив в пустой каталог
и выполните из его корня с Python 3.10+ и SQLite FTS5:

    python -B tools/project_memory_portable.py init --name "My Project"
    python -B tools/project_memory.py validate
    python -B tools/model_router.py validate
    python -B tools/development_analytics.py validate

Для существующей установки используйте пакет обновления 1.1.0.
