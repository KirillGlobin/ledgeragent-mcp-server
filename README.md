# LedgerAgent MCP Server

Локальный Python-коннектор Model Context Protocol для 1С:Бухгалтерии 3.0. Версия 0.3.65. Соединяет AI-агента с [расширением LedgerAgent](https://github.com/KirillGlobin/ledgeragent-1c-extension) через HTTP API.

## Особенности
- 28 инструментов MCP, 37 типов документов, 66 видов печатных форм, 18 режимов отчётов (стендовая версия).
- Типизированные параметры, контроль доступа, ограничения времени ответа, проверка HTTP-ответов, работа с PDF/XML.
- Учётные данные хранятся вне аргументов инструмента; для Windows предоставлена обёртка, использующая защищённый профиль пользователя.

## Запуск
1. Установите готовое CFE из [репозитория расширения](https://github.com/KirillGlobin/ledgeragent-1c-extension/tree/main/release) на тестовой копии БП.
2. Создайте окружение: `python -m venv .venv`; установите `python -m pip install -r connector/requirements.lock.txt`, используя Python из этого окружения.
3. На Windows: `powershell -File ledger-agent.ps1 -Action configure`. Укажите адрес публикации и выделенную учётную запись в локальном профиле. Данные не должны попадать в git.
4. Запустите `powershell -File ledger-agent.ps1 -Action check`, затем `powershell -File ledger-agent.ps1 -Action serve` через MCP-клиент (stdio).

Подробно: [INSTALL](INSTALL.md), [возможности](CAPABILITIES.md), [каталог схем](catalog/DOCUMENTS.md), [приёмка](VERIFICATION.md). Стендовые результаты относятся к версии 0.3.65, а не произвольной рабочей базе.

Локальные тесты с синтетическими фикстурами: `python -m unittest discover -s tests`.

## Проверка публичного снимка
`python -m unittest discover -s tests` — 5/5 тестов прошли на локальном HTTP-стенде с синтетическими фикстурами, без боевой 1С. Исторический протокол стендовой приёмки 0.3.65 приложен отдельно.
