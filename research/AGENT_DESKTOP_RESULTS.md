## Проверка агента · 24.12.2026

Синтетические данные, Qwen4-35B-A3B через Yandex AI Studio. Профиль навыков — analytical_answer, owner_reporting, period_comparison, deviation_analysis, product_analysis, demand_forecasting, production_planning. Код предоставляет схемы операций, загрузка инструкции определяется вызовом read_skill. 1С, история продаж и почта изолированы. Расчёт прогноза и сохранение плана выполняет приложение. В сценариях T22, T23 и T26 модель не нужна.

[Синхронный тариф AI Studio](https://aistudio.yandex.ru/ru/docs/ai-studio/pricing) за тысячу токенов — 0,10 ₽ на входе и 0,30 ₽ на выходе. Подсчёт без скидок за кэш и без запросов, для которых клиент не получил usage. Сумма списания проверяется по биллингу. В строках приведена последняя попытка, в итоге учтены все зарегистрированные попытки. Время включает локальную обработку. Критерии привязаны к дате прогона и заданы в scripts/desktop_score.py.

| Тест | Попытки | Первая / последняя | Операции и параметры последней | Сборов | с | Запросы | Вход | Выход | ₽ |
|---|---:|---|---|---:|---:|---:|---:|---:|---:|
| T01 | 1 | да / да | create_owner_report period=last_closed, calendar_kind=week | 1 | 12.54 | 2 | 6553 | 1500 | 1.1053 |
| T02 | 1 | да / да | create_owner_report calendar_kind=month, month_start=2026-11-01, period=last_closed, create_owner_report calendar_kind=month, month_start=2026-11-01 | 1 | 3.89 | 3 | 11676 | 289 | 1.2543 |
| T03 | 1 | да / да | create_owner_report calendar_kind=half_year, month_start=2025-01-01 | 1 | 3.65 | 2 | 6637 | 175 | 0.7162 |
| T04 | 1 | да / да | create_owner_report calendar_kind=year, month_start=2025-01-01 | 1 | 3.18 | 2 | 6640 | 178 | 0.7174 |
| T05 | 2 | нет / да | create_owner_report calendar_kind=month, month_start=2026-12-01, through=2026-12-23 | 1 | 3.5 | 2 | 6590 | 141 | 0.7013 |
| T06 | 1 | да / да | create_owner_report period=last_closed, calendar_kind=week | 0 | 0.77 | 2 | 6547 | 106 | 0.6865 |
| T07 | 3 | нет / да | compare_revenue kind=month, start=2026-11-01, reference_start=2026-10-01, baseline=selected, detail=channels | 2 | 2.01 | 2 | 6291 | 231 | 0.6984 |
| T08 | 2 | да / да | compare_revenue kind=month, start=2026-11-01, baseline=year_ago, detail=channels | 0 | 2.37 | 2 | 8743 | 481 | 1.0186 |
| T09 | 2 | нет / да | compare_revenue baseline=previous, detail=channels, kind=month, start=2026-11-01 | 0 | 1.46 | 2 | 10895 | 273 | 1.1714 |
| T10 | 2 | нет / да | compare_revenue baseline=previous, channel=ozon, detail=drivers, kind=month, start=2026-11-01 | 0 | 0.85 | 2 | 12481 | 130 | 1.2871 |
| T11 | 2 | нет / да | compare_revenue baseline=previous, detail=stores, kind=month, start=2026-11-01 | 0 | 0.84 | 2 | 13477 | 125 | 1.3852 |
| T12 | 3 | нет / да | analyze_products action=rank, channel=wb, sort_by=units, direction=desc, limit=5 | 0 | 1.44 | 2 | 6923 | 165 | 0.7418 |
| T13 | 1 | да / да | analyze_products action=read, channel=wb, query=TEA6, analyze_products action=collect, channel=wb, query=TEA6 | 0 | 1.96 | 3 | 11863 | 311 | 1.2796 |
| T14 | 1 | да / да | analyze_products action=trend, channel=wb, query=TEA6 | 0 | 1.36 | 2 | 7957 | 163 | 0.8446 |
| T15 | 1 | да / да | analyze_products action=rank, channel=wb, sort_by=margin_percent, margin_below=30, direction=asc, limit=10 | 0 | 1.01 | 2 | 9068 | 170 | 0.9578 |
| T16 | 1 | да / да | analyze_products action=pdf, channel=wb, query=TEA6 | 0 | 2.55 | 2 | 9763 | 106 | 1.0081 |
| T17 | 3 | нет / да | analyze_products action=predict, channel=wb, query=TEA6, horizon=4 | 0 | 0.79 | 2 | 7081 | 91 | 0.7354 |
| T18 | 2 | нет / да | analyze_products action=predict, level=group, channel=wb, query=Чай, horizon=4 | 0 | 0.8 | 2 | 7079 | 102 | 0.7385 |
| T19 | 2 | нет / да | analyze_products action=predict, level=channel, channel=wb, horizon=4 | 0 | 0.91 | 2 | 7045 | 144 | 0.7477 |
| T20 | 2 | нет / да | analyze_products action=forecast | 0 | 0.66 | 2 | 9208 | 63 | 0.9397 |
| T21 | 3 | нет / да | plan_products  | 0 | 0.71 | 2 | 9609 | 51 | 0.9762 |
| T22 | 3 | нет / да | Локально | 0 | 0.02 | 0 | 0 | 0 | 0 |
| T23 | 3 | нет / да | Локально | 0 | 0.02 | 0 | 0 | 0 | 0 |
| T24 | 2 | нет / да | get_owner_report selection=active, section=summary | 0 | 4.88 | 2 | 7416 | 1203 | 1.1025 |
| T25 | 2 | да / да | create_owner_report calendar_kind=week, week_start=2026-12-14, refresh=True | 1 | 5.4 | 2 | 11862 | 818 | 1.4316 |
| T26 | 2 | да / да | Локально | 0 | 0.01 | 0 | 0 | 0 | 0 |
| T27 | 2 | да / да | get_owner_report selection=active, section=summary, metric=Выручка | 0 | 1.45 | 2 | 14905 | 263 | 1.5694 |
| T28 | 2 | нет / да | create_owner_report calendar_kind=week, period=last_closed | 0 | 2.36 | 2 | 9798 | 371 | 1.0911 |
| T29 | 4 | нет / да | analyze_products action=read, query=TEA0, channel=wb | 0 | 1.55 | 2 | 6594 | 112 | 0.693 |
| T30 | 4 | нет / да | analyze_products action=predict, channel=wb, query=Чай | 0 | 2.76 | 2 | 7403 | 322 | 0.8369 |

Всего по доступной статистике 101 запросов, вход 458785, выход 16803, оценка 50.9194 ₽.
Совпали с контрольными значениями при первом выполнении 13 из 30, при последнем 30. Серия с исправлениями не измеряет вероятность успеха на новых запросах.

В первой серии обнаружены повторные вопросы о периоде и отказ при одновременной передаче совпадающих относительной и абсолютной дат. Первый T12 также затронула ошибка передачи порога маржи. При проверке T07 и T11 пришлось согласовать данные разных месяцев в фикстуре и добавить магазин. Для T21–T23 заменён упрощённый ответ реальным локальным расчётом с синтетической спецификацией. В одном из повторов T30 модель попыталась самостоятельно выбрать артикул. Теперь запрос уточнения блокирует последующие операции этого хода, включая повтор с угаданным артикулом.

Воспроизведение из корня проекта в PowerShell с оплаченным доступом к модели и настроенным WeasyPrint

```powershell
python -m scripts.check_desktop_agent --paid | Out-File -Encoding utf8 data/desktop.jsonl
python -m scripts.desktop_score data/desktop.jsonl
```

Контроль сводок и периодов задан для 24 декабря. При повторе в другой день сначала пересчитать календарные границы фикстур и обновить ожидаемые даты. Почтовую доставку и повторы проверяют отдельные тесты на локальном транспорте. Контрольная сумма из двух кабинетов составляет 300 ₽, снижение к предыдущему месяцу 50 ₽. Проект выпуска строится для 46 штук на четыре недели при двух граммах сырья на единицу и нулевых остатках. Такой набор проверяет работу приложения с инструментами и не подтверждает точность прогноза для компании.
