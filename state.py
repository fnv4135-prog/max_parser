# state.py
"""
FSM-состояния и глобальный кэш пользовательских сессий.

Вместо aiogram FSM используем простые словари: {user_id: value}.
FSM-состояние — это просто строка вида "ClassName:state_name".

Использование:
    from state import user_state, PostEditStates

    # Установить состояние
    user_state[user_id] = PostEditStates.waiting_text

    # Проверить
    if user_state.get(user_id) == PostEditStates.waiting_text:
        ...

    # Сбросить
    user_state.pop(user_id, None)
"""
from collections.abc import MutableMapping
from typing import Dict, List, Optional, Set


# ---------------------------------------------------------------------------
# FSM-состояния (строковые константы, сгруппированные по классу)
# ---------------------------------------------------------------------------

class SourceStates:
    waiting_type  = "SourceStates:waiting_type"    # Выбор типа источника (VK/TG/RSS)
    waiting_value = "SourceStates:waiting_value"   # Ввод значения (ссылка/id)


class ChannelStates:
    waiting_username  = "ChannelStates:waiting_username"   # username канала
    waiting_signature = "ChannelStates:waiting_signature"  # подпись канала


class PostEditStates:
    waiting_text      = "PostEditStates:waiting_text"       # Новый текст поста
    waiting_time      = "PostEditStates:waiting_time"       # Время отложенной публикации
    waiting_image     = "PostEditStates:waiting_image"      # Новое фото/видео
    waiting_signature = "PostEditStates:waiting_signature"  # Подпись перед публикацией


class ScheduleEditStates:
    waiting_new_time = "ScheduleEditStates:waiting_new_time"  # Новое время отложки


class FolderStates:
    waiting_name      = "FolderStates:waiting_name"       # Название нового города
    waiting_edit_name = "FolderStates:waiting_edit_name"  # Новое название города


class StopWordStates:
    waiting_add = "StopWordStates:waiting_add"


class UrgentStates:
    waiting_edit_text = "UrgentStates:waiting_edit_text"  # Редактирование текста срочного поста
    waiting_words     = "UrgentStates:waiting_words"      # Срочные слова или исключения: добавить


class AiFilterStates:
    waiting_city   = "AiFilterStates:waiting_city"     # Название города для модели
    waiting_region = "AiFilterStates:waiting_region"   # Название нового региона
    waiting_words  = "AiFilterStates:waiting_words"    # Слова региона: добавить или убрать


class AutopilotStates:
    waiting_slots     = "AutopilotStates:waiting_slots"      # Ввод слотов времени
    waiting_posts_per_day = "AutopilotStates:waiting_posts_per_day"  # Кол-во постов в день
    waiting_plan_time = "AutopilotStates:waiting_plan_time"  # Время формирования плана
    waiting_edit_text = "AutopilotStates:waiting_edit_text"  # Редактирование текста поста


class AdStates:
    waiting_text     = "AdStates:waiting_text"      # Текст рекламы
    waiting_media    = "AdStates:waiting_media"     # Медиа для рекламы
    waiting_city     = "AdStates:waiting_city"      # Выбор города
    waiting_channels = "AdStates:waiting_channels"  # Выбор каналов


# ---------------------------------------------------------------------------
# Глобальное хранилище состояний
# user_state[user_id] = "ClassName:state_name"  или None (нет состояния)
# ---------------------------------------------------------------------------

user_state: Dict[int, Optional[str]] = {}


def get_state(user_id: int) -> Optional[str]:
    """Возвращает текущее FSM-состояние пользователя или None."""
    return user_state.get(user_id)


def set_state(user_id: int, state: str) -> None:
    """Устанавливает FSM-состояние."""
    user_state[user_id] = state


def clear_state(user_id: int) -> None:
    """Сбрасывает FSM-состояние."""
    user_state.pop(user_id, None)


def in_state(user_id: int, state: str) -> bool:
    """Проверяет, находится ли пользователь в конкретном состоянии."""
    return user_state.get(user_id) == state


# ---------------------------------------------------------------------------
# Кэш постов и навигация
# ---------------------------------------------------------------------------

# Список постов для текущей сессии пользователя (пагинация)
user_posts_cache: Dict[int, List[dict]] = {}

# Текущая страница в списке постов
user_pages: Dict[int, int] = {}

# Текущий открытый пост
user_current_post: Dict[int, dict] = {}

# Выбранные каналы для публикации (set из строковых chat_id)
user_selected_channels: Dict[int, Set[str]] = {}

# Отредактированный текст (до подтверждения)
user_edited_text: Dict[int, str] = {}

# Выбранная папка (город) для публикации
user_selected_folder_for_publish: Dict[int, int] = {}

# Кастомная подпись для текущего поста
user_custom_signature: Dict[int, str] = {}

# Фильтр по источнику: "vk" | "telegram" | "rss" | "all"
user_source_filter: Dict[int, str] = {}

# message_id предпросмотров (фото + кнопки) — для cleanup
# В MAX mid — строка, поэтому List[str]
user_preview_msg_ids: Dict[int, List[str]] = {}

# message_id текущего списка постов / главного меню
user_list_msg_id: Dict[int, Optional[str]] = {}

class _ScreenStore(MutableMapping):
    """Рабочий экран админа (главное меню и всё, во что оно превратилось):
    {админ: номер сообщения}. Хранится в базе (bot_messages, ключ
    screen:<админ>, #81, срочные 1.1), а не в памяти: перезапуск бота не
    оставляет второе, старое меню. Новый экран новым сообщением -
    handlers/_kb.set_screen: старый удаляется."""

    @staticmethod
    def _key(user_id) -> str:
        return f"screen:{user_id}"

    def __getitem__(self, user_id):
        from database import db
        saved = db.get_bot_message(self._key(user_id))
        if not saved:
            raise KeyError(user_id)
        return saved['message_id']

    def __setitem__(self, user_id, mid) -> None:
        from database import db
        if mid:
            db.save_bot_message(self._key(user_id), user_id, mid)
        else:
            db.delete_bot_message(self._key(user_id))

    def __delitem__(self, user_id) -> None:
        from database import db
        if db.get_bot_message(self._key(user_id)) is None:
            raise KeyError(user_id)
        db.delete_bot_message(self._key(user_id))

    def __iter__(self):
        from database import db
        return iter(db.bot_message_owners("screen:"))

    def __len__(self) -> int:
        return len(list(iter(self)))


# message_id единственного «главного» сообщения бота (для переиспользования)
user_main_msg_id = _ScreenStore()

# ---------------------------------------------------------------------------
# mid сообщения рекламного FSM (переиспользуем одно сообщение)
user_ad_msg_id: Dict[int, Optional[str]] = {}

# Временные данные для AdStates FSM
# ---------------------------------------------------------------------------

# Данные рекламного поста, собираемые по шагам FSM
# {user_id: {"text": str, "media": [...], "folder_id": int, "channels": [...], "time": str}}
user_ad_data: Dict[int, dict] = {}

# ---------------------------------------------------------------------------
# Вспомогательные данные для ScheduleEditStates
# ---------------------------------------------------------------------------

# {user_id: scheduled_post_id} — какой отложенный пост редактируем
user_editing_scheduled_id: Dict[int, int] = {}
user_editing_urgent_id: Dict[int, dict] = {}
# Экран «Срочные слова» (1.1): что ждём от админа ({'kind', 'mid'}) и
# разобранные слова до «Сохранить» ({'token', 'kind', 'words'}).
user_urgent_words_input: Dict[int, dict] = {}
user_urgent_words_pending: Dict[int, dict] = {}
# Экраны ИИ-фильтра (#26): что ждём от владельца ({'folder_id', 'region_id',
# 'kind', 'add', 'mid'}) и разобранные слова до "Сохранить" ({'region_id',
# 'kind', 'add', 'words', 'version', 'folder_id'}).
user_ai_input: Dict[int, dict] = {}
user_ai_pending: Dict[int, dict] = {}

# ---------------------------------------------------------------------------
# Вспомогательные данные для SourceStates / ChannelStates / FolderStates
# ---------------------------------------------------------------------------

# {user_id: folder_id} — в какой город добавляем источник или канал
user_target_folder: Dict[int, int] = {}

# {user_id: source_type} — тип источника "vk"|"telegram"|"rss"
user_source_type: Dict[int, str] = {}

# {user_id: channel_id} — канал, для которого редактируем подпись
user_editing_channel: Dict[int, str] = {}

# {user_id: folder_id} — город, который переименовываем
user_editing_folder: Dict[int, int] = {}

# {user_id: folder_id} — город для которого настраиваем автопилот
user_autopilot_folder: Dict[int, int] = {}

# ---------------------------------------------------------------------------
# Временные данные для PostEditStates.waiting_time
# Хранит всё что нужно для создания отложенного поста,
# пока пользователь вводит время.
# Аналог FSMContext.update_data() из aiogram.
# {user_id: {"post_id": int, "channel_ids": [...], "edited_text": str,
#            "image_url": str, "media_urls": str, "folder_id": int}}
# ---------------------------------------------------------------------------
user_pending_schedule: Dict[int, dict] = {}

# ---------------------------------------------------------------------------
# Временный буфер медиа при замене фото/видео в посте (PostEditStates.waiting_image)
# Накапливает вложения пока пользователь не нажмёт «Готово».
# {user_id: [{"type": "image"|"video", "token": str}, ...]}
# ---------------------------------------------------------------------------
user_pending_media: Dict[int, list] = {}
