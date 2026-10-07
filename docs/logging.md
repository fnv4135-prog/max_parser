# Логи

Настройка - `utils/logging_setup.py` (#14). Время в логе - UTC (`docs/time.md`).

| Файл | Что в нём | Кто пишет |
|---|---|---|
| `logs/bot.log` | всё от INFO | stdout бота, дописывает systemd (`max_news_parser.service`) |
| `logs/bot_error.log` | только WARNING и выше, плюс трассировка при падении | Python + stderr через systemd |

Журнал systemd (`journalctl`) логов бота не содержит.

## Ротация

logrotate, копия настройки - `deploy/logrotate.conf`: каждый день в 00:00 UTC,
14 дней, со второго дня - `.gz`. Значит, `bot.log` - сегодняшний день,
`bot.log.1` - вчера, `bot.log.2.gz` ... `bot.log.14.gz` - раньше.

Установка или смена (на сервере, из папки бота):

    cp -p /etc/logrotate.d/max_news_parser /root/backups/max_parser/logrotate_ГГГГММДД_before_ЧТО
    cp deploy/logrotate.conf /etc/logrotate.d/max_news_parser && logrotate -d /etc/logrotate.d/max_news_parser

`logrotate -d` только проверяет настройку, ничего не трогает.

## Что не пишется на INFO (замер 06.10)

| Логгер | Было строк за 16 ч | Почему тише |
|---|---|---|
| `[DEDUP]` на каждый повтор (`scheduler.jobs`) | 14 205 | DEBUG; число - `повторы=N` в строке `VK/Telegram готово` (#88: каждый пост посчитан один раз, по исходу - см. `utils/intake.py`) |
| `apscheduler.executors` | 5 127 | «Running job» на каждый запуск задачи |
| `telethon` | ~1 700 | подключения и паузы; FloodWait считается в `[TG_CYCLE] flood=` |
| `aiohttp.access` | 1 069 | каждый запрос MAX к вебхуку |

Предупреждения и ошибки этих логгеров остаются в обоих файлах.
«skipped: maximum number of running instances» от APScheduler оставлен: для
планировщика это единственный признак зависшего прохода.

## Чтение по времени

Сутки целиком - один файл. Промежуток через полночь - склеить файлы по порядку:

    zcat -f logs/bot.log.1 logs/bot.log | awk '$0 >= "2026-10-06 22:00" && $0 < "2026-10-07 02:00"'

Только ошибки и предупреждения за все 14 дней, от старых к новым (`-v` - чтобы
`.10.gz` шёл после `.9.gz`):

    zcat -f $(ls -rv logs/bot_error.log.*) logs/bot_error.log | less
