# handlers/start.py
import logging
from max_api import MaxDispatcher
from handlers._kb import is_admin, extract_mid, open_menu, show_main, main_menu_kb
from state import clear_state, user_posts_cache, user_pages, user_current_post, user_main_msg_id, \
    user_selected_channels, user_preview_msg_ids, user_list_msg_id

log = logging.getLogger(__name__)




def register(dp: MaxDispatcher) -> None:

    @dp.on_bot_started()
    async def on_bot_started(update: dict, bot) -> None:
        """Срабатывает когда пользователь впервые открывает бота."""
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        chat_id = bot.extract_chat_id(update) or user_id
        log.info(f"bot_started from user_id={user_id}")
        clear_state(user_id)
        await show_main(bot, update, user_id)

    @dp.on_message("/start")
    async def cmd_start(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        chat_id = bot.extract_chat_id(update) or user_id
        log.info(f"/start from user_id={user_id}")

        # Сброс FSM и кэша
        clear_state(user_id)
        user_posts_cache.pop(user_id, None)
        user_pages.pop(user_id, None)
        user_current_post.pop(user_id, None)
        user_selected_channels.pop(user_id, None)
        user_preview_msg_ids.pop(user_id, None)
        user_list_msg_id.pop(user_id, None)


        await show_main(bot, update, user_id)

    # ------------------------------------------------------------------
    # Кнопки главного меню — заменяют текстовые команды
    # ------------------------------------------------------------------

    @dp.on_callback("menu_cities")
    async def cb_menu_cities(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        from state import clear_state
        from database import Database
        from handlers.folders import _cities_kb
        clear_state(user_id)
        folders = Database().get_folders()
        text = "🏙 Список городов:" if folders else "📭 Нет городов. Нажмите «➕ Добавить город»:"
        await open_menu(bot, update, user_id, text, _cities_kb(folders))

    @dp.on_callback("menu_sources")
    async def cb_menu_sources(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        from state import clear_state
        from database import Database
        from handlers._kb import btn_cancel
        from handlers.sources import _sources_text, _sources_list_kb, _folders_kb as _src_folders_kb
        clear_state(user_id)
        db_ = Database()
        folders = db_.get_folders()
        if not folders:
            await open_menu(bot, update, user_id,
                "📭 Нет городов.", [[btn_cancel("cancel_sources")]])
            return
        if len(folders) == 1:
            sources = db_.get_sources_by_folder(folders[0]['id'])
            await open_menu(bot, update, user_id,
                _sources_text(folders[0], sources, 'all', 0),
                _sources_list_kb(sources, folders[0]['id']))
            return
        await open_menu(bot, update, user_id, "🏙 Выберите город:",
            _src_folders_kb(folders, "src_list_", "cancel_sources"))

    @dp.on_callback("menu_channels")
    async def cb_menu_channels(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        from state import clear_state
        from database import Database
        from handlers._kb import btn_cancel
        from handlers.publish_channels import _folders_kb as _ch_folders_kb, _channels_list_kb
        clear_state(user_id)
        db_ = Database()
        folders = db_.get_folders()
        if not folders:
            await open_menu(bot, update, user_id,
                "📭 Нет городов.", [[btn_cancel("cancel_channels")]])
            return
        if len(folders) == 1:
            folder = folders[0]
            channels = db_.get_publish_channels_by_folder(folder['id'])
            text = (f"📢 Каналы «{folder['name']}»:" if channels
                    else f"📭 В «{folder['name']}» нет каналов.")
            await open_menu(bot, update, user_id, text,
                _channels_list_kb(channels, folder['id']))
            return
        await open_menu(bot, update, user_id, "🏙 Выберите город:",
            _ch_folders_kb(folders, "ch_list_", "cancel_channels"))

    @dp.on_callback("menu_add_channel")
    async def cb_menu_add_channel(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        from state import clear_state
        from database import Database
        from handlers._kb import btn_cancel
        from handlers.publish_channels import _folders_kb as _ch_folders_kb
        clear_state(user_id)
        folders = Database().get_folders()
        if not folders:
            await open_menu(bot, update, user_id,
                "📭 Нет городов.", [[btn_cancel("cancel_add_channel")]])
            return
        await open_menu(bot, update, user_id,
            "🏙 Выберите город для добавления канала:",
            _ch_folders_kb(folders, "addch_city_", "cancel_add_channel"))

    @dp.on_callback("menu_ad")
    async def cb_menu_ad(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        from state import clear_state, set_state, AdStates, user_ad_data, user_ad_msg_id, user_main_msg_id
        from handlers._kb import btn_cancel
        clear_state(user_id)
        user_ad_data.pop(user_id, None)
        user_ad_msg_id.pop(user_id, None)
        set_state(user_id, AdStates.waiting_text)
        mid = await open_menu(bot, update, user_id,
            "📢 Отправьте текст рекламного сообщения.\n\n"
            "Поддерживается HTML-форматирование:\n"
            "• <b>жирный</b>, <i>курсив</i>\n"
            "• <a href=\"https://example.com\">ссылки</a>",
            [[btn_cancel("ad_cancel")]], fmt="html")
        if not mid:
            mid = user_main_msg_id.get(user_id)
        if mid:
            user_ad_msg_id[user_id] = mid

    @dp.on_callback("menu_scheduled")
    async def cb_menu_scheduled(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        try: await bot.answer_callback(bot.extract_callback_id(update))
        except Exception: pass
        from handlers.schedule import _show_scheduled_for_user
        await _show_scheduled_for_user(bot, update, user_id)

    @dp.on_callback("menu_parse_now")
    async def cb_menu_parse_now(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        import asyncio
        from scheduler.jobs import parse_vk_and_save, parse_telegram_and_save, parse_rss_and_save
        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try: await bot.edit_message(msg_mid, "🔄 Парсинг запущен...", attachments=[])
            except Exception: pass
        try: await bot.answer_callback(bot.extract_callback_id(update))
        except Exception: pass
        await asyncio.gather(
            parse_vk_and_save(), parse_telegram_and_save(), parse_rss_and_save()
        )
        await show_main(bot, update, user_id)

    @dp.on_callback("menu_help")
    async def cb_menu_help(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        from handlers.help import _HELP_TEXT
        from handlers._kb import btn_callback
        from max_api import inline_keyboard as _ik
        kb = [[btn_callback("◀ Главное меню", "back_to_main_menu")]]
        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try:
                await bot.edit_message(msg_mid, _HELP_TEXT, format="html",
                                       attachments=[_ik(kb)])
            except Exception:
                chat_id = bot.extract_chat_id(update) or user_id
                await bot.send_message(chat_id=chat_id, text=_HELP_TEXT,
                                       format="html", attachments=[_ik(kb)])
        try: await bot.answer_callback(bot.extract_callback_id(update))
        except Exception: pass

    @dp.on_callback("back_to_main_menu")
    async def cb_back_to_main_menu(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        await show_main(bot, update, user_id)

    @dp.on_callback("menu_posts")
    async def cb_menu_posts(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        try: await bot.answer_callback(bot.extract_callback_id(update))
        except Exception: pass
        from handlers.posts import _show_posts_for_user
        await _show_posts_for_user(bot, update, user_id)
