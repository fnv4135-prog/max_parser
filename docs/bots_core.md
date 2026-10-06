# bots-core: общее ядро

`fnv4135-prog/bots-core` (приватный) - общий код max_parser и news_parser:
очиститель текста (`bots_core.cleaner`), дальше ИИ-фильтр. Редакционная
политика и правила ядра - в его репозитории, здесь только подключение.

## Подключение

Строка в `requirements.txt` с меткой версии:

    bots-core @ git+ssh://git@github.com/fnv4135-prog/bots-core.git@v0.2.0

- `utils/text_cleaner.py` - только старый путь импорта; правила и их тесты
  меняются в bots-core.
- `tests/test_bots_core.py` проверяет, что установлена именно эта версия:
  если на сервере сделали `git pull`, но не `pip install`, тест это покажет.

## Доступ: два ключа только на чтение

У GitHub один deploy-ключ нельзя добавить в два репозитория, поэтому у
bots-core свои ключи, отдельно для сервера и для CI. Оба - в bots-core,
Settings -> Deploy keys, **без** «Allow write access».

| Где | Ключ | Как git его находит |
|---|---|---|
| Сервер | `/root/.ssh/bots_core_deploy` | алиас `github-bots-core` в `/root/.ssh/config` + `url.insteadOf` в `git config --global` |
| CI max_parser | секрет `BOTS_CORE_DEPLOY_KEY` | `GIT_SSH_COMMAND` в шаге CI |

Адрес в `requirements.txt` обычный (`github.com`), чтобы строка была одна для
сервера и CI. На сервере `insteadOf` подменяет его на алиас: без этого ssh
предложил бы GitHub ключ max_parser (`github-max`), и доступ к bots-core был бы
закрыт.

## Обновление ядра

Отдельный PR: сменить метку в `requirements.txt`, CI должен пройти. На
сервере после `git pull`:

    venv/bin/pip install -r requirements.txt

потом перезапуск. Версия ядра у max_parser и news_parser обновляется
независимо.
