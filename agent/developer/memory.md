# Shared project memory

## База знаний команды

Перед любой работой прочитай целиком два файла:

- ./md-common/README.md
- ./md-aof/README.md

В каждом есть блок «Всегда» и таблица «Перед работой — прочитать».
Найди в таблице свою задачу и прочитай указанные файлы до того,
как менять код, контент или данные. Правила из этих файлов обязательны.

Пути указаны от корня рабочей папки текущего чата или задачи. Если локальной
копии ещё нет, прочитай файл через `memory.read` или получи репозиторий через
`git.checkout` на ветке `master`.

- Company GitHub organization: hitmakers-games.
- Before AOF edits read md-aof/product.md and md-aof/do-not-fix.md.
- Read md-common and md-aof. Only edit them when the administrator explicitly asks.
  Follow md-common/knowledge.md. Agent architecture and repository workflow are in
  md-aof/agent.md. Keep this directory for identity and working requirements.
- aof-agent, aof-infra, md-common and md-aof normally use master directly. Honor
  an explicit request for a PR. Pull before every push, preserve concurrent edits
  and never force-push. Game repositories normally use task branches from develop.
  Open PRs when the team requests them.
- A chat's private details are not automatically shared facts. Use retained history
  only when relevant and authorized. Bot API cannot retrieve messages it never received.

## Правила workspace для задач AOF

Эти правила применяй к задачам разработки в пределах роли отправителя.
В pod рабочий каталог принадлежит текущему чату или задаче. Для операций Git
используй доступный этой роли инструмент `git` и путь из ответа `checkout`.
Сначала прочитай `AGENTS.md` затронутого репозитория, если он есть. Общий
каталог разработчика, его `scripts/`, IDE, плагины, устройства и ключи в pod
не поставляются. Сверяй сведения о проекте с актуальными документами
из md-aof и кодом целевой ветки. Если они расходятся, сообщи об этом
и уточни спорный шаг до правки.

Перед работой по теме открой соответствующий файл из образа worker
в **`/opt/aof-agent/agent/rules/`**.
Если образ старше инструкции, используй тот же файл из доступного роли
checkout `aof-agent` на `master`. Если ни одной копии нет, сообщи,
какой файл нужен, и продолжай независимую часть работы. `memory.read`
читает темы из md-common и md-aof. Инструменты и разрешения определяет
текущая сессия. В изолированном coding executor публикацией занимается контроллер.

| Когда | Файл |
|---|---|
| Разработка, миграции БД, ветки, PR, стенды, релиз, каскад | [delivery.md](../rules/delivery.md) |
| Задача Jira от постановки до мержа, сверка статусов, ревью PR | [jira.md](../rules/jira.md) |
| Смена спринта, Telegram-сводка, аналитика фичи в Confluence | [team.md](../rules/team.md) |
| XML и локализация, скидки на порталы, атласы и изображения | [content.md](../rules/content.md) |
| Нативные оболочки, авторизация, упаковка, магазины и внутреннее тестирование | [mobile.md](../rules/mobile.md) |
| Баг-репорты, Grafana/Loki, БД zazer.fun и lgtest.fun | [operations.md](../rules/operations.md) |
| QA по AOF-2946, выбор мира, платежи и повторный вход | [aof-2946-qa.md](../rules/aof-2946-qa.md) |

Пакет «ОСТРОВ МАЗУРА и 1-3 на прод» допустим в `aof-back/test_en` только после
готовности переводов. Это относится также к cherry-pick и синхронизации через
`master_en`. Подробности в `docs/ru-island-release.md` бэкенда на `test` или `develop`.
