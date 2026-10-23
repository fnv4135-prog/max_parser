# max_parser: эксплуатация

Как бот работает на сервере: где он, какие у него настройки, по какому
расписанию идут задачи, как выкатывать и когда можно перезапускать. Доступ к
серверу и снимки базы общие для обоих ботов: `bots-core/docs/server.md`,
`bots-core/docs/backups.md`. Логи - `docs/logging.md`, время в коде -
`docs/time.md`, подключение ядра - `docs/bots_core.md`.

## Где

- Папка `/root/bots/max_parser`, сервис systemd `max_news_parser`
  (`max_news_parser.service` в репозитории), Python 3.12 в `venv/`.
- База `data/news.db` (SQLite, режим WAL). В диагностике - только чтение:
  `sqlite3.connect('file:data/news.db?mode=ro', uri=True)`.
- Диагностический скрипт из `/tmp`:
  `cd /root/bots/max_parser && PYTHONPATH=. venv/bin/python /tmp/x.py`
  (Python ищет модули рядом со скриптом, а не в текущей папке).
- `tg_identity` - из `/root/bots/shared` (вне git, #8).
- Ollama с моделью `qwen3:4b` - на том же сервере (запасная модель ИИ-фильтра
  и модель срочных).
- Часы сервера - `systemd-timesyncd`. Серверы времени Ubuntu с этого сервера
  не отвечают (порт 123 к ним закрыт), и 22.10 часы спешили на 200 с: это
  показал `[MAX_DELAY]` - у всех событий одна и та же «задержка». Серверы
  времени заданы отдельным файлом `/etc/systemd/timesyncd.conf.d/servers.conf`
  (`time.cloudflare.com ntp1.vniiftri.ru pool.ntp.org`, отвечают с сервера,
  23.10). Проверка: `timedatectl status` - `System clock synchronized: yes`.
  От точных часов зависит сверка доставки с каналом (`scheduler/delivery.py`).

## Настройки в `.env`

`.env` читается один раз при старте (`load_dotenv` в `config.py` и
`main.py`): **после любой правки - перезапуск**, в том числе для переключателей
и `ADMIN_NOTICES`. Права файла `600`.

Значения не печатаются. Какие имена заданы: `cut -d= -f1 .env`. Значения
переключателей (секретов среди них нет):
`grep -E '^(VIDEO_FOLDERS|VK_VIDEO_FOLDERS|PHOTO_PRELOAD_FOLDERS|AI_API_FOLDERS|ADMIN_NOTICES)=' .env`.

| Имя | Что |
|---|---|
| `MAX_TOKEN` | токен бота MAX (секрет) |
| `WEBHOOK_URL`, `WEBHOOK_SECRET` | приём обновлений MAX вебхуком (секрет - второе) |
| `VK_TOKEN`, `VK_TOKEN_2` | ключи VK API (секрет) |
| `TG_API_ID`, `TG_API_HASH`, `TG_PHONE` | аккаунт Telegram для чтения каналов (секрет), общий с news_parser |
| `POLZA_API_KEY` | ключ polza.ai для ИИ-фильтра (секрет). Дневной лимит задан на ключе в кабинете polza.ai (с 14.10.2026 - 100 руб.), бот сам расход не ограничивает |
| `ADMIN_ID` | админы через запятую, первый - главный; новый админ должен нажать /start |
| `ADMIN_NOTICES` | `1` - сводка «План на сегодня» и уведомление о срочных (#107); пусто - не отправляются и не правятся |

Переключатели по папкам: `"1,3"` - эти папки, `"*"` - все, пусто или нет
строки - ни одной (`config.folder_switch`).

| Имя | Что |
|---|---|
| `VIDEO_FOLDERS` | в каких папках прикреплять видео из VK и Telegram (#96); где выключено, пост берётся без видео. Пока строки нет, читается старое имя `VK_VIDEO_FOLDERS` (#24) |
| `PHOTO_PRELOAD_FOLDERS` | фото загружаются в MAX заранее (#60); пусто - стоп-кран, фото уходят ссылкой |
| `AI_API_FOLDERS` | где ИИ-фильтр спрашивает внешнюю модель (#105; с 14.10.2026 - `*`); пусто - всё через qwen. Срочные всегда на qwen (`API_SOURCES` в `utils/ai_filter.py`) |

Правка `.env`: снимок `cp -p .env /root/backups/max_parser/env_ГГГГММДД_before_ЧТО`,
точечный `sed -i` по одной строке, `grep` этой строки, `stat -c %a .env` =
`600`, перезапуск в окне. Секреты не печатаются и не вставляются в команды:
новый секрет вводится через `read -rs` отдельной вставкой.

Города с ИИ-фильтром - не настройка, а код: `ENABLED_FOLDER_IDS` в
`utils/ai_filter.py`, вместе с городом, регионом и словами своего региона
(`FOLDER_CITIES`, `FOLDER_REGIONS`, `REGION_MARKERS`).

## Расписание (UTC)

Задачи APScheduler - `setup_scheduler` в `scheduler/jobs.py`.

| Задача | Когда | Что |
|---|---|---|
| `parse_vk`, `parse_tg` | cron :30 каждого часа (`misfire_grace_time` 300 с) | сбор: Telegram обычно до ~:40, VK до ~:55 |
| `check_sched` | раз в минуту | доставка наступивших слотов, повторы и продолжение брошенных (`scheduler/delivery.py`, #81) |
| `autopilot_planner` | раз в минуту | план городов, у которых настало `plan_time` (МСК); не добран из-за ИИ - повтор через 30 мин (#118); что построено и когда повтор - в базе (`plan_state`) |
| `cleanup` | раз в час | посты, медиа, журналы (сроки ниже) |
| `cleanup_channel_messages` | cron 02:05 (`misfire_grace_time` 3600 с) | удаляет из каналов сообщения старше 14 дней (#109) |
| `vacuum` | cron, вс 04:00 | сжатие базы |
| `ai_pool_log`, `urgent_log` | раз в час | строки `[AI_POOL]` и `[URGENT]` |
| `check_urgent` | раз в 5 минут | уведомление о срочных (только при `ADMIN_NOTICES=1`) |
| `media_preload` | раз в 120 с | медиа плана и пула заранее (#48, фото - #60) |

Не по расписанию, а постоянными задачами asyncio: доливка пула ИИ
(`ai_pool_worker`, #23, #111) и проверка срочных (`urgent_worker`, #23).

Сроки хранения (`database.py`, `cleanup_old_posts`):

| Что | Срок |
|---|---|
| опубликованные посты, `post_history`, завершённые слоты (`sent`, `failed`, `missed`, `cancelled`) | 3 дня |
| неопубликованные посты | 7 дней |
| журнал удалений `post_deletions`, отпечатки повторов, отвергнутые на входе | 30 дней (`POST_MEMORY_DAYS`) |
| копии постов, убранных админом (`removed_by_admin`, #121) | 14 дней |
| сообщения в каналах MAX | 14 дней (`CHANNEL_MESSAGE_RETENTION_DAYS`) |
| логи | 14 дней, ротация в 00:00 UTC (`docs/logging.md`) |

## Выкатка

1. PR влит, CI зелёный. На компьютере после `git pull` - хеш дерева `main`:
   `git rev-parse "HEAD^{tree}"`.
2. Код на сервер, с проверкой, что там ничего не правили руками:
   `cd /root/bots/max_parser && if git diff --quiet && git diff --cached --quiet; then git pull && git rev-parse "HEAD^{tree}"; else echo DIRTY; fi` -
   хеш должен совпасть с шагом 1; `DIRTY` - остановиться и разобраться.
3. Изменился `requirements.txt` (новая зависимость или метка bots-core) -
   `venv/bin/pip install -r requirements.txt`.
4. Меняются данные или схема - снимок базы (`bots-core/docs/backups.md`).
   Новая таблица создаётся сама при старте (`CREATE TABLE IF NOT EXISTS`),
   схема сверяется тестом с `tests/data/schema.txt`.
5. Перезапуск - только в окне с :55 до :30 следующего часа (сбор стартует в
   :30). Команда сама проверяет минуту:
   `cd /root/bots/max_parser && m=$(date -u +%M) && if [ "$m" -ge 55 ] || [ "$m" -lt 30 ]; then systemctl restart max_news_parser && sleep 10 && systemctl status max_news_parser --no-pager -n 0; else echo "НЕ СЕЙЧАС: минута $m, окно с 55 до 30"; fi`
6. Проверка после старта: `grep "Планировщик запущен" logs/bot.log | tail -1`
   с временем только что, ошибок `[ERROR]` после него нет.
7. То, что видят подписчики, - сначала на тестовом канале (Великий Новгород,
   папка `1`), первая публикация глазами, потом все города.

Правка промпта ИИ-фильтра выкатывается иначе: после `git pull` (шаг 2) и до
перезапуска - прогон набора размеченных постов на сервере. Бот работает со
старым промптом в памяти, скрипт берёт новый с диска:
`cd /root/bots/max_parser && (set -a; . ./.env; set +a; venv/bin/python scripts/ai_filter_check.py --model google/gemini-2.5-flash) 2>&1 | grep -vE "^ok "`.
Перезапуск - если не хуже прошлого прогона по рекламе и новостям (#123).

## Ежедневная проверка

Раз в день, одним запуском, только чтение (база `mode=ro`, логи):

    cd /root/bots/max_parser && venv/bin/python scripts/daily_check.py

Без числа - последние 24 часа, `scripts/daily_check.py 48` - 48. Разделы:
перезапуски и ошибки по видам; доставка - слоты по состоянию, не
доставленные, пропущенные после простоя и частичные с причиной, повторы и
сверки с каналом; задержка событий MAX (`[MAX_DELAY]`); циклы сбора и
зависания; ИИ-фильтр по городам; строки с признаками мусора после очистки.

Админам о недоставке не пишется - это зона владельца (#81): узнаём здесь.
Что смотреть:
- `failed` и `missed` - по причине в строке. Сеть или MAX 5xx три минуты
  подряд - сбой MAX; `missed` - бот стоял дольше 15 мин во время слота.
- «ждут отправки с прошедшим временем» больше 0 после проверки в xx:05 -
  задача `check_sched` не идёт: искать в разделе 1.
- `[SCHED_RESUME]` - перезапуск пришёлся на отправку; сверка решила, слать
  ли заново.
- `failed` с причиной `unknown: ...` - попытки кончились, а исход последней
  неизвестен (срок, обрыв): пост, возможно, в канале. Он отмечен
  опубликованным, повторно план его не возьмёт. Посмотреть канал глазами.

## Выгрузка сырых текстов постов

Для замера очистителя перед выпуском (`bots-core/scripts/cleaner_diff.py`) и
ежемесячной проверки подписей (`bots-core/docs/maintenance.md`). Только чтение
базы; в файле тексты постов - удалить после разбора:

```
cd /root/bots/max_parser && venv/bin/python -c "import sqlite3,json,gzip;c=sqlite3.connect('file:data/news.db?mode=ro',uri=True);f=gzip.open('/tmp/max_raw.jsonl.gz','wt',encoding='utf-8');n=0
for i,pid,fid,src,name,t in c.execute(\"SELECT id,post_id,folder_id,source,source_name,text_raw FROM posts WHERE text_raw<>''\"):
 f.write(json.dumps({'id':i,'post_id':pid,'folder_id':fid,'source':src,'source_name':name,'text':t},ensure_ascii=False)+'\n');n+=1
f.close();print(n)"
```

Источник поста скрипты ядра берут из `post_id` (`tg_<канал>_<номер>`,
`vk_<группа>_<номер>`) и `source_name`.

## MAX: ограничения, которые надо знать

- Не больше 30 запросов в секунду (бот держит 28, `max_api/transport.py`).
- Текст и подпись к медиа - не больше 4000 единиц UTF-16 отправляемой строки,
  теги считаются (`utils/message_text.py`).
- Каждая правка сообщения бота приходит получателю пушем: частые правки
  «живых» сводок недопустимы (#107).
- Видео до 250 МБ; после загрузки MAX его обрабатывает, и сообщение с ним
  может получить `attachment.not.ready` - бот повторяет до 30 с
  (`NOT_READY_WAITS`, `max_api/transport.py`); загрузка файла - до 300 с.
- MAX может принять фото по ссылке при загрузке и отказать при отправке
  сообщения (`[400] proto.payload: Failed to upload image.`, #112): бот
  повторяет раз и ставит в слот другой пост.
- Правка сообщения с добавлением медиа у части клиентов MAX может не
  отрисоваться, хотя API ответил «ок» (Казань 13.10.2026; решение - обновить
  приложение, код не менялся).
