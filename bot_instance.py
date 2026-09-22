# bot_instance.py
"""
Синглтон MaxBot.

Использование:
    from bot_instance import get_bot, set_bot

    bot = MaxBot(token=MAX_TOKEN)
    set_bot(bot)
    ...
    bot = get_bot()  # везде в хэндлерах
"""
from max_api import MaxBot

_bot: MaxBot = None


def set_bot(bot: MaxBot) -> None:
    global _bot
    _bot = bot


def get_bot() -> MaxBot:
    if _bot is None:
        raise RuntimeError("MaxBot не инициализирован. Вызови set_bot() в main.py")
    return _bot
