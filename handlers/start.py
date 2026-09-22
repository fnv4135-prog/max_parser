# handlers/start.py
import asyncio
import logging
from max_api import MaxDispatcher, inline_keyboard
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
        from database import Database as _DB
        _DB().save_admin_chat(user_id, chat_id)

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

    @dp.on_callback("menu_stopwords")
    async def cb_menu_stopwords(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        try:
            from handlers.stopwords import _sw_text, _sw_kb
            from database import Database as _DB
            words = _DB().get_stop_words()
            if msg_mid:
                await bot.edit_message(
                    msg_mid, _sw_text(words),
                    attachments=[inline_keyboard(_sw_kb(words))],
                    format="html",
                )
            await bot.answer_callback(cb_id)
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"[menu_stopwords] {e}", exc_info=True)
            await bot.answer_callback(cb_id, "Ошибка", notification=True)

    @dp.on_callback("menu_urgent")
    async def cb_menu_urgent(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id
        from handlers.urgent import _show_next_urgent, _ensure_defaults
        from database import Database as _DB
        _ensure_defaults()
        count = _DB().get_urgent_count()
        if count == 0:
            await bot.answer_callback(cb_id, "Нет срочных новостей", notification=True)
            return
        await bot.answer_callback(cb_id)
        await _show_next_urgent(bot, chat_id, msg_mid=msg_mid)

    @dp.on_callback("menu_today")
    async def cb_menu_today(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        import handlers.autopilot as _ap
        await _ap.cmd_today_cb(update, bot)

    @dp.on_callback("menu_autopilot")
    async def cb_menu_autopilot(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id): return
        cb_id   = bot.extract_callback_id(update)
        chat_id = bot.extract_chat_id(update) or user_id
        msg_mid = bot.extract_message_id(update)
        from database import Database as _DB
        from handlers._kb import build_list_kb, btn_close
        from handlers.autopilot import _cities_kb
        from max_api import inline_keyboard
        _db = _DB()
        folders = _db.get_folders()
        if not folders:
            await bot.answer_callback(cb_id, "Нет городов", notification=True)
            return
        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "<b>Автопилот</b>\n\nВыберите город для настройки:",
                    attachments=[inline_keyboard(_cities_kb(folders))],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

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
