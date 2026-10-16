# max_parser

Новостной бот для мессенджера MAX. Собирает посты из VK и Telegram по городам,
очищает и отсеивает рекламу и повторы, проверяет ИИ-фильтром и по расписанию
публикует в каналы городов в MAX. Админ ведёт города, источники и план
публикаций прямо в боте; срочные новости показываются ему отдельным экраном.

Соседний бот **news_parser** делает то же для Telegram; общий код и общие
правила обоих - в репозитории **bots-core** (`github.com/fnv4135-prog/bots-core`,
приватный: без доступа к нему `pip install -r requirements.txt` не пройдёт).

## Как идёт пост

```
VK / Telegram -> сбор раз в час (:30 UTC) -> приём (возраст, повтор, текст, медиа)
  -> ИИ-фильтр (реклама, чужой регион) -> пул «Заменить» и план города (слоты)
  -> публикация в каналы MAX -> через 14 дней удаление из каналов
```

Подробно, со словарём: `bots-core/docs/architecture.md`.

## Документы

| Вопрос | Где |
|---|---|
| Как устроены боты, принципы, словарь | `bots-core/docs/architecture.md` |
| Что публикуем, что нет | `bots-core/docs/editorial_policy.md` |
| Как устроен max_parser сейчас, что открыто | `docs/architecture.md` |
| Сервер, настройки, расписание, выкатка, окно перезапуска | `docs/operations.md` |
| Логи | `docs/logging.md` |
| Время в коде | `docs/time.md` |
| Подключение ядра | `docs/bots_core.md` |
| Доступ к серверу, снимки базы | `bots-core/docs/server.md`, `bots-core/docs/backups.md` |
| Что делаем дальше | задачи GitHub (Issues) |

## Код

| Где | Что |
|---|---|
| `max_api/` | единственное место, которое знает MAX: транспорт, клиент, обновления, клавиатуры, текст |
| `handlers/` | экраны бота для админа |
| `scheduler/` | фоновые задачи и план публикаций |
| `parsers/` | чтение VK и Telegram (RSS выключен с 14.08.2026) |
| `utils/` | приём постов, ИИ-фильтр, медиа, часы, логи |
| `database.py` | база SQLite, весь SQL |
| `config.py` | настройки из `.env` |
| `scripts/` | разовые и диагностические скрипты |
| `deploy/`, `max_news_parser.service` | logrotate и юнит systemd |
| `tests/` | тесты (pytest) |

## Разработка

Python 3.12: `pip install -r requirements.txt -r requirements-dev.txt`,
`pytest`, `ruff check .`. Процесс: задача, ветка, PR в `main`, CI (ruff,
pytest, gitleaks), squash merge; сервер только делает `git pull`.
