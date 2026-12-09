# Переиспользованный код

## DeviceIngineering/wb-mcp-server

- Источник: https://github.com/DeviceIngineering/wb-mcp-server
- Версия исходника: commit `b0e208318d5099a7d429d7e4bcf745352ca20771`.
- Исходный файл: `wb_mcp/client.py`.
- Лицензия MIT: [полный текст](third_party/wb-mcp-server/LICENSE).
- Copyright (c) 2026 DeviceIngineering.

В `src/integrations/wildberries/client.py` адаптировано формирование запросов
`finance_sales_reports_list`, `finance_sales_report_detailed`,
`finance_sales_report_by_id`, `stats_orders`, `stats_sales` и идея общей отправки
запросов с ограниченными повторами временных ошибок.

Добавлены собственные: подменяемый транспорт, точный разбор JSON, сохранение
статусов HTTP, полная пагинация с пределами, локальная проверка контрактов и
сохранение страниц. Из исходного проекта не включены MCP-сервер, интерфейс,
хранилище токенов, операции записи и остальные категории API.

## Документация Wildberries

В `src/integrations/wildberries/assets/openapi/` сохранены официальные публичные
схемы финансов и отчётов. URL и SHA-256 исходных файлов указаны в `contracts.json`.
Этот файл содержит разрешённые локальные ссылки и извлечённые схемы пяти методов;
описания и примеры удалены, ограничения типов и обязательности сохранены.
Синтетический набор `demo.json` создан в этом проекте и не содержит данных кабинета.
