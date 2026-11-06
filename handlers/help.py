# handlers/help.py
import logging
from max_api import Markup, MaxDispatcher, Update
from handlers._kb import btn_callback, is_admin, open_menu

log = logging.getLogger(__name__)

_HELP_TEXT = Markup(
    "📖 <b>Инструкция по использованию бота</b>\n\n"
    "<b>Важно соблюдать этапность!</b> Если что-то не работает — проверьте предыдущие шаги.\n\n"
    "🔹 <b>1. Настройка городов</b>\n"
    "   • /cities → «➕ Добавить город» → введите название.\n\n"
    "🔹 <b>2. Добавление источников новостей</b>\n"
    "   • /sources → выберите город → «➕ Добавить источник» → тип (VK, Telegram, RSS).\n"
    "   • VK: ID группы, например <code>club215921691</code> или <code>novgorod_life</code>.\n"
    "   • Telegram: username канала, например <code>@novgorodtop</code>.\n"
    "   • RSS: URL ленты, например <code>https://news.yandex.ru/Novgorod.rss</code>.\n\n"
    "🔹 <b>3. Добавление каналов для публикации</b>\n"
    "   • /add_channel → выберите город → введите числовой chat_id канала MAX.\n"
    "   • Бот должен быть администратором канала.\n\n"
    "🔹 <b>4. Парсинг новостей</b>\n"
    "   • После добавления источников выполните /parse_now.\n"
    "   • Автопарсинг каждые 15 минут.\n\n"
    "🔹 <b>5. Просмотр и публикация постов</b>\n"
    "   • /posts → город → источник → пост.\n"
    "   • Редактирование текста, замена медиа, выбор каналов.\n"
    "   • Публикация сейчас или отложенная.\n\n"
    "🔹 <b>6. Рекламные сообщения</b>\n"
    "   • /ad → текст → медиа (или /skip) → город → каналы.\n\n"
    "🔹 <b>7. Подписи каналов</b>\n"
    "   • /channels → город → канал → «✏️ Изменить подпись».\n\n"
    "🔹 <b>8. Отложенные посты</b>\n"
    "   • /scheduled — список. Нажмите на пост чтобы отменить или изменить время.\n\n"
    "❓ <b>Частые ошибки</b>\n"
    "   • «Нет городов» → /cities → добавить.\n"
    "   • «Нет каналов» → /add_channel.\n"
    "   • «Нет постов» → /parse_now.\n\n"
    "📌 Вопросы — @NicholasBiz."
)


def register(dp: MaxDispatcher) -> None:

    @dp.on_message("/help")
    async def cmd_help(update: Update, bot) -> None:
        user_id = update.user_id
        if not user_id or not is_admin(user_id):
            return
        log.info(f"/help from user_id={user_id}")


        await open_menu(bot, update, user_id, _HELP_TEXT, [[btn_callback("◀ Главное меню", "back_to_main_menu")]])
