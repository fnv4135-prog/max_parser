# utils/delete_utils.py
"""
Удаление сообщений бота в чате администратора.

В MAX:
  - message_id называется mid, тип int (в API передаётся как строка в path)
  - DELETE /messages/{messageId}
  - Ошибки игнорируем — сообщение могло быть уже удалено
"""
import asyncio
import logging
from typing import List, Optional, Union

log = logging.getLogger(__name__)


async def delete_message(bot, message_id: Union[str, int], delay: int = 0) -> None:
    """
    Удаляет одно сообщение через заданную задержку (секунд).

    bot        — MaxBot instance
    message_id — mid сообщения (строка или int)
    delay      — задержка в секундах перед удалением (0 = немедленно)
    """
    if delay > 0:
        await asyncio.sleep(delay)
    if not message_id:
        return
    try:
        await bot.delete_message(str(message_id))
    except Exception:
        pass  # сообщение уже удалено или недоступно — не критично


async def delete_messages(bot, message_ids: List[Union[str, int]], delay: int = 0) -> None:
    """
    Удаляет список сообщений через заданную задержку.
    Удаляет последовательно — MAX не имеет batch-delete.
    """
    if delay > 0:
        await asyncio.sleep(delay)
    for mid in message_ids:
        if mid:
            try:
                await bot.delete_message(str(mid))
            except Exception:
                pass


def delete_message_later(bot, message_id: Union[str, int], delay: int = 15) -> None:
    """
    Безопасно планирует удаление сообщения через delay секунд.
    Не вызывает ошибок, если event loop не активен.
    """
    if not message_id:
        return
    async def _del():
        await asyncio.sleep(delay)
        try:
            await bot.delete_message(str(message_id))
        except Exception:
            pass
    try:
        asyncio.create_task(_del())
    except RuntimeError:
        pass