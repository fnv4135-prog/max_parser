# bots-core: общее ядро

`fnv4135-prog/bots-core` (приватный) - общий код max_parser и news_parser:
очиститель текста (`bots_core.cleaner`), поиск строк с признаками мусора
(`bots_core.leftovers`, с v0.5.0: раздел 6 `scripts/daily_check.py`), общие
книжки каналов Telegram и VK (`bots_core.tg_identity`, `bots_core.vk_identity`,
с v0.6.0; до этого `/root/bots/shared` вне git, #8), адрес источника из
любой формы записи (`bots_core.sources`, с v0.7.0: сбор, парсеры, экраны
источников), отпечатки поста и похожесть (`bots_core.prints`, с v0.9.0: повторы
на входе сбора и при записи поста, `database.py`) и сроки вызовов Telegram
(`bots_core.telegram`, с v0.6.0: `parsers/tg_parser.py`, цикл в
`scheduler/jobs.py`), дальше ИИ-фильтр. Ядро ставит Telethon диапазоном версий,
точная версия - в `requirements.txt` бота; snowballstemmer ядро фиксирует само
(другая версия режет слова иначе), в `requirements.txt` - та же версия. Редакционная политика и правила
ядра - в его репозитории, здесь только подключение.

## Подключение

Строка в `requirements.txt` с меткой версии:

    bots-core @ git+ssh://git@github.com/fnv4135-prog/bots-core.git@v0.9.0

- `utils/text_cleaner.py` - только старый путь импорта; правила и их тесты
  меняются в bots-core.
- `tests/test_bots_core.py` проверяет, что установлена именно эта версия:
  если на сервере сделали `git pull`, но не `pip install`, тест это покажет.

## Доступ

Ключи развёртывания (сервер и CI каждого бота, только чтение) общие для ботов
и описаны в README ядра, раздел «Доступ: ключи развёртывания только на чтение» (`bots-core/README.md`). У
max_parser:

- сервер: ключ `/root/.ssh/bots_core_deploy`, алиас `github-bots-core`
  (алиас самого max_parser - `github-max`);
- CI: секрет `BOTS_CORE_DEPLOY_KEY` в этом репозитории, используется в
  `.github/workflows/ci.yml`.

## Обновление ядра

Отдельный PR: сменить метку в `requirements.txt`, CI должен пройти. На
сервере после `git pull`:

    venv/bin/pip install -r requirements.txt

потом перезапуск. Версия ядра у max_parser и news_parser обновляется
независимо.
