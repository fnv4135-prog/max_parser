# handlers/ad.py
"""
/ad — создание и публикация рекламных сообщений.

FSM-шаги:
  1. waiting_text    — ввод текста рекламы
  2. waiting_media   — приём фото/видео (до 10 шт.) или /skip
  3. waiting_city    — выбор города (callback-кнопки)
  4. waiting_channels — выбор каналов внутри города (toggle-кнопки)
  5. waiting_time    — ввод времени (только при отложенной публикации)

Данные между шагами хранятся в user_ad_data[user_id]:
  {
    "text":       str,           # текст рекламы (HTML)
    "media":      list[dict],    # [{"type": "image"|"video", "token": str}]
    "city_id":    int|"all",     # выбранный город
    "channels":   list[str],     # выбранные channel_id
    "channels_kb_mid": str,      # mid сообщения с toggle-кнопками (для перерисовки)
  }

Особенности MAX vs Telegram:
  - Нет caption_limit 1024: текст идёт целиком, лимит 4000 симв.
  - Нет send_media_group: все фото — список attachments в одном сообщении.
  - Входящее медиа: attachment.payload.token — можно переиспользовать
    без повторной загрузки.
  - edit_reply_markup не существует — перерисовываем через edit_message
    с тем же текстом и новой клавиатурой.
"""
import json
import logging
from datetime import datetime, timedelta

from max_api import MaxDispatcher, btn_callback, inline_keyboard, attachment_image, attachment_video
from handlers._kb import is_admin, extract_mid, build_list_kb, btn_cancel, open_menu, show_main, open_menu, show_main
from database import Database
from state import user_ad_msg_id
from state import (
    AdStates, set_state, clear_state, in_state,
    user_ad_data,
)
from utils.delete_utils import delete_message_later

log = logging.getLogger(__name__)
db = Database()

MAX_MEDIA = 10       # максимум файлов в рекламном посте
TEXT_LIMIT = 4000    # лимит MAX


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _ad_data(user_id: int) -> dict:
    """Возвращает текущие данные FSM рекламы, создаёт если нет."""
    if user_id not in user_ad_data:
        user_ad_data[user_id] = {"text": "", "media": [], "city_id": None, "channels": []}
    return user_ad_data[user_id]


def _build_city_kb(folders: list) -> list:
    items = [btn_callback(f['name'], f"ad_city|{f['id']}") for f in folders]
    extra = [
        btn_callback("📢 Все города", "ad_city|all"),
        btn_cancel("ad_cancel"),
    ]
    return build_list_kb(items, extra)


def _build_channels_kb(channels: list, selected: set) -> list:
    """Toggle-клавиатура выбора каналов. Выбранные помечаются ✅."""
    items = [
        btn_callback(
            f"{'✅' if ch['channel_id'] in selected else '⬜'} {ch['channel_name']}",
            f"ad_toggle|{ch['channel_id']}",
        )
        for ch in channels
    ]
    extra = [
        btn_callback("✅ Готово", "ad_channels_done"),
        btn_cancel("ad_cancel"),
    ]
    return build_list_kb(items, extra)


def _build_action_kb() -> list:
    return [
        [btn_callback("🚀 Опубликовать сейчас", "ad_publish_now")],
        [btn_callback("🕒 Отложить",             "ad_schedule")],
        [btn_cancel("ad_cancel")],
    ]


def _build_media_attachments(media: list) -> list:
    """
    Собирает список attachment-dict из сохранённых токенов.
    media = [{"type": "image"|"video", "token": str}, ...]
    """
    result = []
    for m in media:
        if m.get("type") == "video":
            result.append(attachment_video(m["token"]))
        else:
            result.append(attachment_image(m["token"]))
    return result


async def _send_ad_to_channel(bot, channel_id: str, text: str, media: list) -> None:
    """
    Публикует рекламу в один канал с его подписью.

    В MAX нет ограничения caption 1024 — текст + подпись
    идут целиком в поле text (лимит 4000).
    """
    signature = db.get_publish_channel_signature(channel_id)
    full_text  = text
    if signature:
        full_text = f"{text}\n\n{signature}"
    full_text = full_text[:TEXT_LIMIT]

    attachments = _build_media_attachments(media)

    await bot.send_message(
        chat_id=int(channel_id),
        text=full_text,
        attachments=attachments or None,
        format="html",
    )


# ---------------------------------------------------------------------------
# Регистрация
# ---------------------------------------------------------------------------

def register(dp: MaxDispatcher) -> None:

    # ------------------------------------------------------------------
    # /ad — старт
    # ------------------------------------------------------------------
    @dp.on_message("/ad")
    async def cmd_ad(update: dict, bot) -> None:
        @dp.on_message("/ad")
        async def cmd_ad(update: dict, bot) -> None:
            text = bot.extract_text(update).strip()
            if text != "/ad":
                return
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        chat_id = bot.extract_chat_id(update) or user_id
        log.info(f"/ad from user_id={user_id}")

        # Сбрасываем предыдущую сессию
        clear_state(user_id)
        user_ad_data.pop(user_id, None)

        user_ad_msg_id.pop(user_id, None)
        set_state(user_id, AdStates.waiting_text)
        mid = await open_menu(
            bot, update, user_id,
            "📢 Отправьте текст рекламного сообщения.\n\n"
            "Поддерживается HTML-форматирование:\n"
            "• <b>жирный</b>, <i>курсив</i>\n"
            "• <a href=\"https://example.com\">ссылки</a>",
            [[btn_cancel("ad_cancel")]],
            fmt="html",
        )
        # open_menu может вернуть None для callback — берём из user_main_msg_id
        if not mid:
            from state import user_main_msg_id
            mid = user_main_msg_id.get(user_id)
        if mid:
            user_ad_msg_id[user_id] = mid

    # ------------------------------------------------------------------
    # Отмена на любом шаге
    # ------------------------------------------------------------------
    @dp.on_callback("ad_cancel")
    async def cb_ad_cancel(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        clear_state(user_id)
        user_ad_data.pop(user_id, None)
        user_ad_msg_id.pop(user_id, None)
        await show_main(bot, update, user_id)

    # ------------------------------------------------------------------
    # FSM шаг 1: приём текста
    # ------------------------------------------------------------------
    @dp.on_message(None)
    async def fsm_ad_text(update: dict, bot):
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, AdStates.waiting_text):
            return

        text    = bot.extract_text(update).strip()
        cmd_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        if not text:
            await bot.send_message(chat_id=chat_id,
                                   text="❌ Текст не может быть пустым. Введите текст рекламы:")
            return True

        _ad_data(user_id)["text"] = text
        set_state(user_id, AdStates.waiting_media)

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        ad_mid = user_ad_msg_id.get(user_id)
        _media_text = (
            "📎 Прикрепите фото или видео (до 10 файлов).\n\n"
            "Отправляйте по одному — бот подтвердит каждый файл.\n"
            "Когда закончите, отправьте /done\n"
            "Если медиа не нужны — /skip"
        )
        if ad_mid:
            try:
                await bot.edit_message(ad_mid, _media_text,
                    attachments=[inline_keyboard([[btn_cancel("ad_cancel")]])])
            except Exception:
                ad_mid = None
        if not ad_mid:
            resp = await bot.send_message(chat_id=chat_id, text=_media_text,
                attachments=[inline_keyboard([[btn_cancel("ad_cancel")]])])
            user_ad_msg_id[user_id] = extract_mid(resp)
        return True

    # ------------------------------------------------------------------
    # FSM шаг 2: приём медиа или команды /done /skip
    # ------------------------------------------------------------------
    @dp.on_message(None)
    async def fsm_ad_media(update: dict, bot):
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, AdStates.waiting_media):
            return

        text    = bot.extract_text(update).strip()
        cmd_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        # /done или /skip — переходим к выбору города
        if text in ("/done", "/skip"):
            if cmd_mid:
                try: await bot.delete_message(cmd_mid)
                except Exception: pass
            await _ask_city(bot, chat_id, user_id)
            return True

        # Проверяем вложения в сообщении
        attachments = bot.extract_attachments(update)
        media_atts  = [a for a in attachments if a.get("type") in ("image", "video")]

        if not media_atts:
            # Текстовое сообщение без команды — подсказка
            await bot.send_message(
                chat_id=chat_id,
                text="📎 Отправьте фото или видео, затем /done (или /skip если медиа не нужны).",
            )
            return True

        data = _ad_data(user_id)
        for att in media_atts:
            if len(data["media"]) >= MAX_MEDIA:
                break
            token = (att.get("payload") or {}).get("token")
            if token:
                data["media"].append({
                    "type":  att["type"],   # "image" или "video"
                    "token": token,
                })

        count = len(data["media"])

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        if count >= MAX_MEDIA:
            # Достигли лимита — автоматически идём дальше
            await bot.send_message(chat_id=chat_id,
                                   text=f"✅ Принято {count}/{MAX_MEDIA}. Лимит достигнут.")
            await _ask_city(bot, chat_id, user_id)
        else:
            resp = await bot.send_message(
                chat_id=chat_id,
                text=f"✅ Принято {count}/{MAX_MEDIA}. Отправьте ещё или /done.",
            )
            # Автоудаляем подтверждение через 5 сек чтобы не засорять чат
            confirm_mid = extract_mid(resp)
            if confirm_mid:
                delete_message_later(bot, confirm_mid, delay=5)

        return True

    # ------------------------------------------------------------------
    # Вспомогательная: показать выбор города
    # ------------------------------------------------------------------
    async def _ask_city(bot, chat_id: int, user_id: int) -> None:
        folders = db.get_folders()
        if not folders:
            clear_state(user_id)
            user_ad_data.pop(user_id, None)
            await bot.send_message(
                chat_id=chat_id,
                text="📭 Нет добавленных городов. Сначала создайте город через /cities.",
            )
            return

        set_state(user_id, AdStates.waiting_city)
        ad_mid = user_ad_msg_id.get(user_id)
        if ad_mid:
            try:
                await bot.edit_message(ad_mid, "🏙 Выберите город для рекламы:",
                    attachments=[inline_keyboard(_build_city_kb(folders))])
            except Exception:
                ad_mid = None
        if not ad_mid:
            resp = await bot.send_message(chat_id=chat_id,
                text="🏙 Выберите город для рекламы:",
                attachments=[inline_keyboard(_build_city_kb(folders))])
            user_ad_msg_id[user_id] = extract_mid(resp)

    # ------------------------------------------------------------------
    # Шаг 3: выбор города
    # ------------------------------------------------------------------
    @dp.on_callback("ad_city|")
    async def cb_ad_city(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        raw_city = payload.split("|")[1]   # "all" или число

        if raw_city == "all":
            # Все каналы из всех городов — сразу выбираем все
            folders  = db.get_folders()
            all_chs  = []
            for f in folders:
                all_chs.extend(db.get_publish_channels_by_folder(f['id']))

            if not all_chs:
                await bot.answer_callback(
                    cb_id, "📭 Нет каналов ни в одном городе.", notification=True
                )
                return

            data = _ad_data(user_id)
            data["city_id"]  = "all"
            data["channels"] = [ch["channel_id"] for ch in all_chs]
            set_state(user_id, AdStates.waiting_channels)

            names = "\n".join(f"✅ {ch['channel_name']}" for ch in all_chs)
            if msg_mid:
                try:
                    await bot.edit_message(
                        msg_mid,
                        f"📢 Выбраны ВСЕ каналы ({len(all_chs)}):\n{names}\n\nНажмите «Готово»:",
                        attachments=[inline_keyboard([
                            [btn_callback("✅ Готово", "ad_channels_done")],
                            [btn_cancel("ad_cancel")],
                        ])],
                    )
                except Exception: pass

        else:
            city_id  = int(raw_city)
            channels = db.get_publish_channels_by_folder(city_id)

            if not channels:
                await bot.answer_callback(
                    cb_id,
                    "📭 В этом городе нет каналов. Добавьте через /add_channel.",
                    notification=True,
                )
                return

            data = _ad_data(user_id)
            data["city_id"]  = city_id
            data["channels"] = []  # пока пустой — пользователь выбирает toggle
            set_state(user_id, AdStates.waiting_channels)

            if msg_mid:
                try:
                    await bot.edit_message(
                        msg_mid,
                        "Выберите каналы для публикации (можно несколько):",
                        attachments=[inline_keyboard(
                            _build_channels_kb(channels, set())
                        )],
                    )
                except Exception: pass

        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Шаг 4: toggle канала
    # ------------------------------------------------------------------
    @dp.on_callback("ad_toggle|")
    async def cb_ad_toggle(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        payload = bot.extract_callback_data(update) or ""
        msg_mid = bot.extract_message_id(update)

        channel_id = payload.split("|")[1]
        data       = _ad_data(user_id)
        selected   = set(data.get("channels", []))

        if channel_id in selected:
            selected.discard(channel_id)
        else:
            selected.add(channel_id)
        data["channels"] = list(selected)

        # Перерисовываем клавиатуру с обновлёнными отметками
        city_id  = data.get("city_id")
        channels = db.get_publish_channels_by_folder(city_id) if isinstance(city_id, int) else []

        if msg_mid and channels:
            try:
                await bot.edit_message(
                    msg_mid,
                    "Выберите каналы для публикации (можно несколько):",
                    attachments=[inline_keyboard(
                        _build_channels_kb(channels, selected)
                    )],
                )
            except Exception: pass

        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Каналы выбраны — выбор действия
    # ------------------------------------------------------------------
    @dp.on_callback("ad_channels_done")
    async def cb_ad_channels_done(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        data     = _ad_data(user_id)
        selected = data.get("channels", [])

        if not selected:
            await bot.answer_callback(
                cb_id, "⚠️ Выберите хотя бы один канал.", notification=True
            )
            return

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    f"📢 Выбрано каналов: {len(selected)}\n\nВыберите действие:",
                    attachments=[inline_keyboard(_build_action_kb())],
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Опубликовать сейчас
    # ------------------------------------------------------------------
    @dp.on_callback("ad_publish_now")
    async def cb_ad_publish_now(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        data     = _ad_data(user_id)
        text     = data.get("text", "")
        media    = data.get("media", [])
        channels = data.get("channels", [])

        if not text or not channels:
            await bot.answer_callback(cb_id, "❌ Ошибка: данные утеряны.", notification=True)
            return

        clear_state(user_id)
        user_ad_data.pop(user_id, None)

        if msg_mid:
            try: await bot.edit_message(msg_mid, "⏳ Публикую...")
            except Exception: pass

        success, errors = [], []
        for ch_id in channels:
            try:
                await _send_ad_to_channel(bot, ch_id, text, media)
                success.append(ch_id)
            except Exception as e:
                errors.append(str(ch_id))

        result = f"✅ Реклама опубликована в {len(success)} канал(ов)."
        if errors:
            result += f"\n❌ Ошибки в каналах: {", ".join(errors)}"
        user_ad_msg_id.pop(user_id, None)
        from max_api import inline_keyboard as _ik
        from handlers._kb import btn_callback as _bc
        kb = [[_bc("◀ Главное меню", "back_to_main_menu")]]
        if msg_mid:
            try: await bot.edit_message(msg_mid, result, attachments=[_ik(kb)])
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # Отложить — запрос времени
    # ------------------------------------------------------------------
    @dp.on_callback("ad_schedule")
    async def cb_ad_schedule(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)

        set_state(user_id, AdStates.waiting_time)

        if msg_mid:
            try:
                await bot.edit_message(
                    msg_mid,
                    "⏰ Введите дату и время публикации:\n\n"
                    "Формат: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\n"
                    "Пример: <code>2026-05-01 15:30</code>\n\n"
                    "Время московское (UTC+3).",
                    attachments=[inline_keyboard([[btn_cancel("ad_cancel")]])],
                    format="html",
                )
            except Exception: pass
        await bot.answer_callback(cb_id)

    # ------------------------------------------------------------------
    # FSM шаг 5: приём времени отложенной рекламы
    # ------------------------------------------------------------------
    @dp.on_message(None)
    async def fsm_ad_time(update: dict, bot):
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        if not in_state(user_id, AdStates.waiting_time):
            return

        text    = bot.extract_text(update).strip()
        cmd_mid = bot.extract_message_id(update)
        chat_id = bot.extract_chat_id(update) or user_id

        try:
            scheduled_msk = datetime.strptime(text, "%Y-%m-%d %H:%M")
        except ValueError:
            await bot.send_message(
                chat_id=chat_id,
                text="❌ Неверный формат. Используйте: <code>ГГГГ-ММ-ДД ЧЧ:ММ</code>\n\n"
                     "Пример: <code>2026-05-01 15:30</code>",
                format="html",
            )
            return True

        now_msk = datetime.utcnow() + timedelta(hours=3)
        if scheduled_msk <= now_msk:
            await bot.send_message(
                chat_id=chat_id,
                text="❌ Время должно быть в будущем. Попробуйте ещё раз:",
            )
            return True

        scheduled_utc = scheduled_msk - timedelta(hours=3)

        data     = _ad_data(user_id)
        ad_text  = data.get("text", "")
        media    = data.get("media", [])
        channels = data.get("channels", [])
        city_id  = data.get("city_id")

        if not ad_text or not channels:
            await bot.send_message(
                chat_id=chat_id,
                text="❌ Ошибка: данные рекламы потеряны. Начните заново через /ad.",
            )
            clear_state(user_id)
            user_ad_data.pop(user_id, None)
            return True

        # Сериализуем медиа для хранения в БД
        # Формат: [{"type": "image"|"video", "file_id": token}]
        # (совместимо с jobs.py _send_scheduled_ad)
        media_json = json.dumps([
            {"type": m["type"], "file_id": m["token"]}
            for m in media
        ]) if media else None

        # Создаём запись в БД для каждого канала отдельно
        for ch_id in channels:
            signature  = db.get_publish_channel_signature(ch_id)
            final_text = ad_text
            if signature:
                final_text = f"{ad_text}\n\n{signature}"
            final_text = final_text[:TEXT_LIMIT]

            db.add_scheduled_post(
                post_id=-1,             # -1 = рекламный пост (нет в таблице posts)
                channel_ids=[ch_id],
                scheduled_at=scheduled_utc,
                text=final_text,
                image_url=None,
                signature=None,         # подпись уже добавлена в final_text
                is_ad=1,
                folder_id=city_id if isinstance(city_id, int) else None,
                media_list=media_json,
            )

        clear_state(user_id)
        user_ad_data.pop(user_id, None)

        if cmd_mid:
            try: await bot.delete_message(cmd_mid)
            except Exception: pass

        resp = await bot.send_message(
            chat_id=chat_id,
            text=(
                f"✅ Реклама запланирована!\n\n"
                f"📅 Время: {scheduled_msk.strftime('%Y-%m-%d %H:%M')} (МСК)\n"
                f"📢 Каналов: {len(channels)}"
            ),
            attachments=[inline_keyboard(
                [[btn_callback("❌ Закрыть", "ad_done")]]
            )],
        )
        return True

    # ------------------------------------------------------------------
    # Закрыть итоговое сообщение
    # ------------------------------------------------------------------
    @dp.on_callback("ad_done")
    async def cb_ad_done(update: dict, bot) -> None:
        user_id = bot.extract_user_id(update)
        if not user_id or not is_admin(user_id):
            return
        cb_id   = bot.extract_callback_id(update)
        msg_mid = bot.extract_message_id(update)
        if msg_mid:
            try: await bot.delete_message(msg_mid)
            except Exception: pass
        await bot.answer_callback(cb_id)
