"""
scheduler/delivery.py - доставка поста в каналы MAX, одна на все пути (#81).

Через неё уходят слоты плана и отложенные посты (check_scheduled_posts раз в
минуту), реклама, "Опубликовать сейчас" и срочные (publish_now, deliver_new).
Каждая отправка - строка scheduled_posts, её состояние - в базе (принцип 8
ядра):

    pending -> sending -> sent | failed
    pending -> missed      опоздал больше чем на LATE_MINUTES (простой бота)
    pending -> cancelled   убран админом или планом

- Слот забирается одной операцией (claim_slot) и перечитывается: пока шли
  предыдущие слоты, админ мог заменить пост или убрать слот (13.10).
- Канал, куда пост дошёл, пишется в слот сразу после ответа MAX
  (sent_channels): повтор и продолжение после перезапуска шлют только в
  остальные.
- Исход неизвестен (срок запроса, обрыв, 5xx: MAX мог создать сообщение) -
  канал попадает в unknown_channels, и перед повтором он сверяется: есть ли
  пост уже в канале (get_messages от времени слота). Слот, брошенный прошлым
  процессом, сверяется по всем оставшимся каналам. Не сверить - не слать:
  дубль в канале хуже. Явный отказ MAX (4xx) сверки не требует.
- Временные сбои (сеть, срок, 5xx, 429, видео не готово) - до MAX_TRIES
  попыток раз в минуту. Фото не скачалось у слота автопилота - в слот идёт
  другой пост города (#112). Остальное - итог failed с причиной в outcome.
- Итог каждого слота - в базе (status, outcome); ежедневная проверка
  (scripts/daily_check.py) показывает всё, что не sent.
"""
import html
import json
import logging
import re
from datetime import UTC, datetime, timedelta

from database import ORIGIN_NOW, ORIGIN_PLAN, db
from max_api import MaxAPIError, MaxNetworkError
from scheduler.autopilot_jobs import mark_hungry
from utils import ad_media, clock, media_items

log = logging.getLogger(__name__)

MAX_TRIES = 3                 # попыток на слот, включая первую
RETRY_SECONDS = 60            # пауза до повтора (задача идёт раз в минуту)
LATE_MINUTES = 15             # опоздавшая новость не уходит: missed
# Пост плана без вердикта (правка настроек фильтра сбросила) и без одобренной
# замены: слот ждёт, пока доливка его проверит, но не дольше UNCHECKED_WAIT.
UNCHECKED_WAIT = timedelta(minutes=30)
UNCHECKED_RETRY = timedelta(minutes=3)
RECONCILE_LEAD = timedelta(minutes=1)   # запас сверки по краям окна (часы бота и MAX)
RECONCILE_COUNT = 100         # сообщений канала на сверку (за минуты слота их единицы)
FINGERPRINT_CHARS = 60        # сколько букв и цифр начала текста сравнивает сверка

# Сколько других постов города пробовать в слот, если пост не ушёл из-за
# своего фото (#112).
SCHED_REPLACE_TRIES = 3

# Слоты, которые доставляет этот процесс прямо сейчас. Слот в sending, которого
# здесь нет, брошен прошлым процессом (перезапуск посреди отправки).
_inflight: set = set()
# Когда этот процесс начал доставлять. Опоздавшим (missed) считается слот, время
# которого прошло больше чем за LATE_MINUTES до этого: бот тогда не работал.
# Слот, который ждал за долгим проходом самой задачи, уходит (ревью 22.10:
# иначе сбой MAX на полчаса пометил бы missed слоты работающего бота).
_process_started: datetime | None = None


class Unverifiable(Exception):
    """Сверке не с чем сравнить: у поста нет текста. Слать заново нельзя -
    пост мог уже выйти."""


# ---------------------------------------------------------------------------
# Что и как отправляется
# ---------------------------------------------------------------------------

def error_kind(e: Exception) -> str:
    """media - MAX не скачал фото (#112); retry - временный сбой, стоит
    повторить; permanent - повтор не поможет."""
    from utils.post_sender import is_media_error
    if is_media_error(e):
        return "media"
    if isinstance(e, (MaxNetworkError, TimeoutError)):
        return "retry"
    if isinstance(e, MaxAPIError) and (e.status >= 500 or e.status == 429
                                       or e.code == "attachment.not.ready"):
        return "retry"
    return "permanent"


def _slot_post(sch: dict, post: dict | None) -> dict:
    """Что публиковать в слоте: текст слота (его правил админ) вместе со своей
    разметкой, иначе текст поста со своей - разметка относится только к своему
    тексту. Медиа - слота или поста; выбрал админ (media_pick, 1.1) - только
    выбранные, а не выбрал ни одного - пост уходит текстом."""
    if sch.get('text'):
        text, markup = sch['text'], sch.get('text_markup')
    else:
        text, markup = (post['text'], post.get('text_markup')) if post else ('', None)
    publish = {
        'id':         post['id'] if post else None,
        'text':       text,
        'text_markup': markup,
        'title':      (post.get('title') if post else None)
                      or (text.split('\n')[0][:100] if text else 'Новость'),
        'author':     post.get('author', '') if post else '',
        'image_url':  sch.get('image_url') or (post.get('image_url') if post else None),
        'media_urls': sch.get('media_list') or (post.get('media_urls') if post else None),
    }
    pick = media_items.load_pick(sch.get('media_pick'))
    if pick is not None:
        from utils.post_sender import get_media_urls
        publish['media_urls'] = media_items.apply_pick(get_media_urls(publish), pick)
        publish['image_url'] = None        # иначе пост без выбранных медиа ушёл бы с фото по ссылке
    return publish


async def _send_scheduled_ad(bot, channel_id: int, sch: dict) -> None:
    """
    Отправка рекламного поста в MAX.

    Реклама хранит готовые токены MAX, поэтому вложения собираются из них
    напрямую. Общий загрузчик новостей не подходит: он ищет файл на диске, и
    видео из рекламы у него пропадало (#35). Текст - простой текст, разметка и
    подпись канала по отдельности; HTML собирается здесь, как для новостей
    (utils/message_text.py, #92).
    """
    from utils.message_text import render, signature_after
    attachments = ad_media.to_attachments(ad_media.load(sch.get('media_list')))
    signature = sch.get('signature')
    await bot.send_message(
        chat_id=channel_id,
        text=render(sch.get('text'), sch.get('text_markup'), after=signature_after(signature)),
        attachments=attachments or None,
    )


async def _send_one(bot, channel_id, sch: dict, publish: dict) -> Exception | None:
    """Одна отправка в один канал: None - дошло, иначе ошибка."""
    from utils.post_sender import try_send_post
    try:
        if sch.get('is_ad'):
            await _send_scheduled_ad(bot, int(channel_id), sch)
            return None
        return await try_send_post(bot, int(channel_id), publish, signature=sch.get('signature'))
    except Exception as e:
        return e


async def _send_to_channels(bot, sch: dict, publish: dict, channel_ids: list) -> tuple:
    """Шлёт publish в каналы: (куда дошло, {канал: ошибка}). Дошедший канал
    пишется в слот сразу: перезапуск на следующем канале его не повторит."""
    sent, errors = [], {}
    for channel_id in channel_ids:
        error = await _send_one(bot, channel_id, sch, publish)
        if error is None:
            db.mark_slot_channel(sch['id'], channel_id)
            sent.append(channel_id)
        else:
            errors[channel_id] = error
            log.error(f"[SCHED] Ошибка поста id={sch['id']} post_id={publish.get('id')} "
                      f"канал={channel_id}: {type(error).__name__}: {error}")
    return sent, errors


def _record_sent(sch: dict, post: dict | None, sent: list, delivered: bool = False) -> None:
    """Учёт дошедшего: пост опубликован, история каналов. delivered - пост уже
    есть хотя бы в одном канале слота (в том числе с прошлой попытки или
    прошлого процесса): отметка "опубликован" повторяется, она безопасна, а
    потерянная - пост ушёл бы ещё раз в другой день."""
    if (sent or delivered) and post:
        db.mark_as_posted(post['id'])
    for channel_id in sent:
        db.add_to_history(post['id'] if post else sch.get('post_id'), channel_id)


# ---------------------------------------------------------------------------
# Сверка с каналом
# ---------------------------------------------------------------------------

def _fingerprint(text: str | None) -> str:
    """Начало текста - только буквы и цифры, без тегов и HTML-сущностей:
    разметка, пробелы, эмодзи и экранирование на сравнение не влияют, в каком
    бы виде MAX ни вернул текст. Нормализуются обе стороны одинаково."""
    plain = html.unescape(re.sub(r"<[^>]*>", "", text or ""))
    return re.sub(r"[\W_]+", "", plain.lower())[:FINGERPRINT_CHARS]


def _when(value) -> datetime:
    """Время из базы (строка UTC, docs/time.md) или datetime -> datetime UTC."""
    if isinstance(value, datetime):
        return clock.to_utc(value)
    return datetime.strptime(str(value)[:19].replace("T", " "), clock.DB_FORMAT)


def _ms(moment: datetime) -> int:
    return int(moment.replace(tzinfo=UTC).timestamp() * 1000)


async def _already_in_channel(bot, channel_id, text: str | None, since) -> bool:
    """Есть ли пост с этим текстом в канале с момента since. Ошибка запроса
    уходит вызывающему: не проверено - не шлём."""
    fingerprint = _fingerprint(text)
    if not fingerprint:
        raise Unverifiable("нет текста для сверки")
    resp = await bot.get_messages(int(channel_id), from_ms=_ms(clock.utc_now() + RECONCILE_LEAD),
                                  to_ms=_ms(_when(since) - RECONCILE_LEAD), count=RECONCILE_COUNT)
    for message in (resp or {}).get("messages", []):
        if _fingerprint((message.get("body") or {}).get("text")).startswith(fingerprint):
            return True
    return False


# ---------------------------------------------------------------------------
# Замена поста с битым фото (#112)
# ---------------------------------------------------------------------------

def _media_only_failure(publish: dict, sent: list, errors: dict) -> bool:
    """Пост не ушёл никуда, и все отказы - из-за его фото (#112). Частичная
    доставка, пост без медиа, отказ канала - не повод менять пост."""
    from utils.post_sender import get_media_urls
    return (not sent and bool(errors) and bool(get_media_urls(publish))
            and all(error_kind(e) == "media" for e in errors.values()))


def _edited_by_admin(sch: dict, post: dict | None) -> bool:
    """Текст слота правил админ или выбрал медиа (1.1): его работу на чужой
    пост не меняем. Свой текст у слота без поста - тоже правка: сравнить не с
    чем."""
    if sch.get('media_pick') is not None:
        return True
    if not sch.get('text'):
        return False
    if not post:
        return True
    return (sch['text'] != post.get('text')
            or (sch.get('text_markup') or None) != (post.get('text_markup') or None))


def _photo_hosts(publish: dict) -> set:
    """Хранилища фото поста: последние две части имени хоста ссылки
    (sun9-12.userapi.com -> userapi.com)."""
    from urllib.parse import urlsplit

    from utils import media_items
    from utils.post_sender import get_media_urls
    hosts = set()
    for item in get_media_urls(publish):
        source = media_items.source_of(item)
        if source and source.startswith(("http://", "https://")):
            host = urlsplit(source).hostname or ""
            hosts.add(".".join(host.split(".")[-2:]))
    return hosts


def _restore(sch: dict) -> None:
    """Замена не ушла: в слоте снова его пост - итог слота про него."""
    db.update_scheduled_post(sch['id'], post_id=sch.get('post_id'), text=sch.get('text'),
                             image_url=sch.get('image_url'), media_list=sch.get('media_list'),
                             text_markup=sch.get('text_markup'), media_pick=sch.get('media_pick'))


async def _replace_broken_post(bot, sch: dict, broken: dict) -> tuple:
    """Пост слота не ушёл из-за фото (#112): в слот идёт следующий пост города -
    тот же, что дала бы "Заменить" (в городе с ИИ-фильтром только одобренный:
    проверить на лету здесь нельзя). До SCHED_REPLACE_TRIES постов; кандидат
    каждый раз берётся заново, чтобы не отправить пост, который тем временем
    опубликовал админ или отклонил ИИ.

    Удаляется (broken_media) только тот не ушедший пост, фото которого лежит в
    том же хранилище, что и фото ушедшего: значит, MAX оттуда скачивает, а
    сломаны именно эти. Если не ушёл никто или ушёл пост из другого хранилища
    (или без фото), скорее всего недоступно хранилище или сам MAX - тогда не
    удаляется ничего, иначе сбой на полчаса стёр бы по четыре поста на слот.
    broken - то, что слот пытался отправить ('id' поста или None).

    Возвращает (каналы, куда ушла замена, {канал: ошибка} замены, осталась ли
    замена в слоте). Замена остаётся в слоте, если ушла хоть куда-то или её
    исход неизвестен (срок, обрыв, 5xx): дальше слот идёт обычным путём -
    повтор и сверка по её тексту (ревью 22.10). Иначе в слоте снова его пост."""
    folder_id = sch.get('folder_id')     # None (слот без города) - кандидатов нет
    filtered = db.is_ai_filtered(folder_id)
    failed = [broken]
    for _ in range(SCHED_REPLACE_TRIES):
        tried = {f['id'] for f in failed if f['id']}
        candidate = next((c for c in db.get_posts_for_replacement(
                              folder_id, limit=len(tried) + 1,
                              checked_only=filtered)
                          if c['id'] not in tried), None)
        if candidate is None:
            break
        publish = _slot_post({}, candidate)
        # Кандидат пишется в слот до отправки: перезапуск посреди замены сверит
        # каналы по его тексту и не отправит его второй раз (ревью 22.10).
        db.update_scheduled_post(
            sch['id'], post_id=candidate['id'], text=candidate.get('text'),
            image_url=candidate.get('image_url'), media_list=candidate.get('media_urls'),
            text_markup=candidate.get('text_markup'))
        sent, errors = await _send_to_channels(bot, sch, publish, sch['channel_ids'])
        if sent:
            proven = _photo_hosts(publish)
            deleted = [f['id'] for f in failed if f['id'] and _photo_hosts(f) & proven]
            # Пост уже в канале: учёт (_record_sent) должен пройти, даже если
            # уборка упала, иначе его опубликуют ещё раз.
            try:
                for post_id in deleted:          # до mark_as_posted: тот отдаёт посты города в другие слоты
                    db.delete_post(post_id, reason='broken_media')
            except Exception as e:
                log.error(f"[SCHED_REPLACE] слот id={sch['id']}: замена {candidate['id']} ушла, "
                          f"но битые посты не удалены: {e}")
            _record_sent(sch, candidate, sent)
            mark_hungry(folder_id)
            log.warning(f"[SCHED_REPLACE] слот id={sch['id']} город={folder_id}: пост {broken['id']} "
                        f"заменён на {candidate['id']}, каналов {len(sent)}/{len(sch['channel_ids'])}, "
                        f"не ушли {[f['id'] for f in failed]}, удалены с битым фото {deleted}")
            return sent, errors, True
        if not _media_only_failure(publish, sent, errors):
            from utils.post_sender import is_refusal
            unknown = not all(is_refusal(e) for e in errors.values())
            log.error(f"[SCHED_REPLACE] слот id={sch['id']} город={folder_id}: "
                      f"замена {candidate['id']} не ушла не из-за фото, дальше не пробуем"
                      f"{' - исход неизвестен, замена остаётся в слоте' if unknown else ''}")
            if not unknown:
                _restore(sch)
            return [], errors, unknown
        failed.append(publish)
    _restore(sch)
    log.error(f"[SCHED_REPLACE] слот id={sch['id']} город={folder_id}: не ушла ни одна замена, "
              f"посты {[f['id'] for f in failed]} не удалены - похоже на сбой хранилища фото или MAX")
    return [], {}, False


def _approved(post: dict) -> bool:
    """Модель проверила пост и не отклонила (вердикт по нынешним настройкам:
    правка настроек сбрасывает или пересчитывает вердикты, database.py)."""
    return bool(post.get('ai_model')) and not post.get('ai_reject_reason')


def _swap_unchecked(sch: dict, post: dict) -> dict | None:
    """Правило при отправке (#26): в городе с ИИ-фильтром пост плана без
    одобрения модели (_approved) в канал не идёт. Так бывает, если фильтр
    включили после того, как план собран, или правка настроек сбросила
    вердикт поста либо сделала его отказом: проверка на отправке закрывает
    все такие пути одним правилом. В слот ставится
    одобренный пост города - тот же, что дала бы "Заменить"; его нет -
    None, слот не отправляется. Текст, который правил админ, не трогается -
    это решение админа (вызывающий код проверяет)."""
    folder_id = sch.get('folder_id')
    candidate = next((c for c in db.get_posts_for_replacement(folder_id, limit=5, checked_only=True)
                      if c['id'] != post['id'] and c.get('text')), None)
    if candidate is None:
        return None
    db.update_scheduled_post(sch['id'], post_id=candidate['id'], text=candidate.get('text'),
                             image_url=candidate.get('image_url'), media_list=candidate.get('media_urls'),
                             text_markup=candidate.get('text_markup'))
    log.warning(f"[SCHED_UNCHECKED] слот id={sch['id']} город={folder_id}: пост {post['id']} не одобрен "
                f"ИИ-фильтром - в слот поставлен одобренный {candidate['id']}")
    return candidate


# ---------------------------------------------------------------------------
# Одна попытка слота
# ---------------------------------------------------------------------------

def _is_late(sch: dict) -> bool:
    """Новость опоздала: её время прошло больше чем за LATE_MINUTES до начала
    работы этого процесса - бот не работал. После простоя город не получает
    подряд всё, что должно было выйти. Реклама оплачена на время - уходит и с
    опозданием."""
    if sch.get('is_ad') or _process_started is None:
        return False
    return _when(sch['scheduled_at']) < _process_started - timedelta(minutes=LATE_MINUTES)


def _errors_text(errors: dict) -> str:
    return "; ".join(f"{ch}: {type(e).__name__}: {e}" for ch, e in errors.items())[:500]


async def _attempt(bot, sch: dict, resumed: bool = False) -> dict:
    """Попытка доставить слот в состоянии sending. Итог в базе; возвращает
    {'status', 'sent' (все каналы, где пост есть), 'errors'}."""
    slot_id = sch['id']
    _inflight.add(slot_id)
    try:
        return await _attempt_inner(bot, sch, resumed)
    finally:
        _inflight.discard(slot_id)


async def _attempt_inner(bot, sch: dict, resumed: bool) -> dict:
    from utils.post_sender import is_refusal
    slot_id = sch['id']
    now = clock.utc_now()
    post = (db.get_post_by_id(sch['post_id'])
            if sch.get('post_id') and not sch.get('is_ad') else None)
    publish = _slot_post(sch, post)
    done = [str(ch) for ch in sch.get('sent_channels') or []]
    if (sch.get('origin') == ORIGIN_PLAN and sch.get('attempts') and post and post.get('is_posted')
            and not done and not resumed):
        # Пока слот ждал повтора, пост опубликовали по кнопке: replace_scheduled_by_post
        # слот, ждущий повтора, не трогает (пост мог уже дойти). Слать второй раз нельзя.
        db.finish_slot(slot_id, "cancelled", "published elsewhere while waiting for a retry")
        log.warning(f"[SCHED] слот id={slot_id}: пост {post['id']} опубликован в другом месте, "
                    f"пока слот ждал повтора - не отправлен")
        return {"status": "cancelled", "sent": [], "errors": {}}
    unknown = {str(ch) for ch in sch.get('unknown_channels') or []}
    # #26: пост плана без одобрения модели в городе с фильтром в канал не
    # уходит - не проверен (фильтр включили после сборки плана, правка
    # настроек сбросила вердикт) или отклонён (правка слов региона).
    # Ещё ни разу не мог уйти - в слот ставится одобренный; мог уйти (исход
    # прошлой попытки неизвестен, слот брошен прошлым процессом) - заменять
    # нельзя, сверка решит: в канале - доставлен, нет - не шлём.
    hold_unchecked = False
    if (sch.get('origin') == ORIGIN_PLAN and not sch.get('is_ad') and post and not _approved(post)
            and not done and not _edited_by_admin(sch, post) and db.is_ai_filtered(sch.get('folder_id'))):
        if resumed or unknown:
            hold_unchecked = True
        else:
            swapped = _swap_unchecked(sch, post)
            if swapped is None:
                waited = clock.utc_now() - _when(sch['scheduled_at'])
                refilled = (db.get_autopilot_settings(sch.get('folder_id')) or {}).get('is_enabled')
                if not post.get('ai_model') and refilled and waited < UNCHECKED_WAIT:
                    # Вердикта нет - сбросила правка настроек, и пул ещё пуст: доливка
                    # (она работает в городах с автопилотом) проверит пост плана
                    # первым, ближайший слот - первым. Слот ждёт, не тратя попыток.
                    db.defer_slot(slot_id, clock.utc_now() + UNCHECKED_RETRY, "unchecked: waiting for a verdict")
                    mark_hungry(sch.get('folder_id'))
                    log.warning(f"[SCHED_UNCHECKED] слот id={slot_id}: пост {post['id']} ждёт вердикта ИИ-фильтра, "
                                f"одобренного на замену нет - повтор через {UNCHECKED_RETRY.seconds // 60} мин")
                    return {"status": "pending", "sent": [], "errors": {}}
                db.finish_slot(slot_id, "failed", "unchecked: no checked post to put instead")
                log.error(f"[SCHED_UNCHECKED] слот id={slot_id}: пост {post['id']} не одобрен ИИ-фильтром, "
                          f"одобренного на замену нет - слот не отправлен")
                return {"status": "failed", "sent": [], "errors": {}}
            sch, post = db.get_scheduled_by_id(slot_id), swapped
            publish = _slot_post(sch, post)
    todo = [ch for ch in sch['channel_ids'] if str(ch) not in done]
    errors: dict = {}
    reached: list = []
    unchecked: list = []          # сверка не прошла: исход по-прежнему неизвестен

    # Сверка: там, где исход прошлой попытки неизвестен, и везде, где слот
    # бросил прошлый процесс.
    for ch in [ch for ch in todo if resumed or str(ch) in unknown]:
        try:
            found = await _already_in_channel(bot, ch, publish['text'], sch['scheduled_at'])
        except Exception as e:
            errors[ch] = e
            unchecked.append(ch)
            log.error(f"[SCHED_RECONCILE] слот id={slot_id} канал={ch}: не проверить, "
                      f"есть ли пост в канале - не шлём: {type(e).__name__}: {e}")
            continue
        if found:
            db.mark_slot_channel(slot_id, ch)
            reached.append(ch)
            log.warning(f"[SCHED_RECONCILE] слот id={slot_id} канал={ch}: пост уже в канале, "
                        f"повторно не шлём")
    todo = [ch for ch in todo if ch not in reached and ch not in errors]

    if hold_unchecked and todo:
        if not reached:
            db.finish_slot(slot_id, "failed", "unchecked: not in the channel after an unknown outcome, not sent")
            log.error(f"[SCHED_UNCHECKED] слот id={slot_id}: пост {post['id']} не одобрен ИИ-фильтром, исход "
                      f"прошлой попытки неизвестен, в канале его нет - не отправлен")
            return {"status": "failed", "sent": [], "errors": {}}
        log.warning(f"[SCHED_UNCHECKED] слот id={slot_id}: пост {post['id']} не одобрен ИИ-фильтром, но уже "
                    f"в каналах {reached} - в остальные {todo} не шлём")
        todo = []

    late = _is_late(sch)
    if late:
        # Брошенный или ждавший повтора слот, время которого прошло до простоя:
        # дошедшее учтено сверкой, остальное не шлём.
        for ch in todo:
            errors[ch] = TimeoutError(f"опоздал больше чем на {LATE_MINUTES} мин (простой бота)")
        todo = []

    sent, send_errors = await _send_to_channels(bot, sch, publish, todo)
    errors.update(send_errors)
    delivered = done + [str(ch) for ch in reached + sent]
    _record_sent(sch, post, reached + sent, delivered=bool(delivered))
    total = len(sch['channel_ids'])

    if not errors:
        db.finish_slot(slot_id, "sent")
        if sch.get('attempts') or resumed:
            log.warning(f"[SCHED] слот id={slot_id} доставлен с попытки {(sch.get('attempts') or 0) + 1}"
                        f"{' после перезапуска' if resumed else ''}")
        return {"status": "sent", "sent": delivered, "errors": {}}

    # 13.10 (#112): MAX не смог скачать фото поста слота автопилота - слот не
    # теряется, в него идёт другой пост города. Текст, который правил админ,
    # и выбор админа (отложенный, "сейчас", реклама) не трогаем.
    note = ""
    if (sch.get('origin') == ORIGIN_PLAN and not sch.get('is_ad') and not delivered
            and _media_only_failure(publish, [], errors) and not _edited_by_admin(sch, post)):
        replaced, replace_errors, kept = await _replace_broken_post(bot, sch, publish)
        if kept:
            # Дальше - про замену: её каналы и её ошибки (частичная доставка,
            # неизвестный исход - повтор и сверка по её тексту).
            note = f"replaced: post {publish.get('id')} photo; "
            errors, unchecked = replace_errors, []
            delivered = [str(ch) for ch in replaced]
            if not errors:
                db.finish_slot(slot_id, "sent", note + "ok")
                return {"status": "sent", "sent": delivered, "errors": {}}

    retryable = [ch for ch, e in errors.items() if error_kind(e) == "retry"]
    attempts = (sch.get('attempts') or 0) + 1
    if retryable and attempts < MAX_TRIES and not late:
        # Неизвестен исход там, где MAX не ответил явным отказом: сеть, срок,
        # 5xx, не прошедшая сверка. Их сверят перед повтором.
        ambiguous = [ch for ch in retryable if ch in unchecked or not is_refusal(errors[ch])]
        db.retry_slot(slot_id, now + timedelta(seconds=RETRY_SECONDS), note + _errors_text(errors), ambiguous)
        log.warning(f"[SCHED_RETRY] слот id={slot_id}: попытка {attempts}/{MAX_TRIES} не удалась, "
                    f"каналов {len(delivered)}/{total}, повтор через {RETRY_SECONDS} с: {_errors_text(errors)}")
        return {"status": "pending", "sent": delivered, "errors": errors}

    outcome = note + _errors_text(errors)
    # Попытки кончились, а исход части каналов неизвестен: пост, возможно, в
    # канале. Он отмечается опубликованным - иначе план отдал бы его ещё раз
    # (ревью 22.10); в итоге слота - "unknown", ежедневная проверка покажет.
    unknown = [ch for ch, e in errors.items() if ch in unchecked or (error_kind(e) == "retry" and not is_refusal(e))]
    if unknown:
        outcome = f"unknown: {', '.join(str(ch) for ch in unknown)} may have the post; " + outcome
        current = db.get_post_by_id(db.get_scheduled_by_id(slot_id)['post_id'] or 0) if not sch.get('is_ad') else None
        if current:
            db.mark_as_posted(current['id'])
    if delivered:
        db.finish_slot(slot_id, "sent", "partial: " + outcome)
        log.error(f"[SCHED] слот id={slot_id} доставлен частично: {len(delivered)}/{total} каналов, "
                  f"попыток {attempts}: {outcome}")
        return {"status": "sent", "sent": delivered, "errors": errors}
    status = "missed" if late else "failed"
    db.finish_slot(slot_id, status, outcome)
    log.error(f"[SCHED] пост id={slot_id} НЕ ДОСТАВЛЕН ни в один из {total} каналов "
              f"(попыток {attempts}, итог {status}): {outcome}")
    return {"status": status, "sent": [], "errors": errors}


# ---------------------------------------------------------------------------
# Входы
# ---------------------------------------------------------------------------

async def deliver_due(bot) -> None:
    """Раз в минуту: продолжает брошенные прошлым процессом слоты, отправляет
    слоты, время которых наступило, опоздавшие после простоя помечает missed."""
    global _process_started
    if _process_started is None:
        _process_started = clock.utc_now()

    for listed in db.get_sending_slots():
        # Перечитывается: пока шли предыдущие, слот мог закончить тот, кто его
        # отправлял (publish_now).
        sch = db.get_scheduled_by_id(listed['id'])
        if sch['id'] in _inflight or sch['status'] != 'sending':
            continue
        log.warning(f"[SCHED_RESUME] слот id={sch['id']} остался в отправке от прошлого процесса "
                    f"(с {sch.get('sending_at')}): сверка с каналами и продолжение")
        await _attempt(bot, sch, resumed=True)

    now = clock.utc_now()
    for due in db.get_due_slots(now):
        if _is_late(due) and not due.get('sent_channels') and not due.get('unknown_channels'):
            # Не отправлялся ни в один канал наверняка: пропущен целиком.
            if db.miss_slot(due['id'], f"late: due {due['scheduled_at']}, bot back {_process_started:%Y-%m-%d %H:%M}"):
                log.warning(f"[SCHED_MISSED] слот id={due['id']} город={due.get('folder_id')} "
                            f"на {due['scheduled_at']} опоздал больше чем на {LATE_MINUTES} мин - не отправлен")
            continue
        # Защита от дублей и от правок админа: слот забирается одной операцией
        # и читается заново - пока отправлялись предыдущие слоты, "Заменить"
        # мог дать ему другой пост, а "Удалить" - убрать (13.10). Опоздавший
        # слот, уже дошедший в часть каналов, проходит сверку и закрывается.
        if not db.claim_slot(due['id'], now):
            log.info(f"[SCHED] слот id={due['id']} уже не ждёт отправки - пропускаем")
            continue
        await _attempt(bot, db.get_scheduled_by_id(due['id']))


async def deliver_new(bot, slot_id: int) -> dict:
    """Только что созданный слот "сейчас" - сразу в доставку. Между созданием
    и claim_slot нет await: минутная задача слот не перехватит. Если всё же
    перехватила (вызывающий успел что-то подождать после создания) - слот
    доставляет она, второй раз не шлём: итог "pending"."""
    if not db.claim_slot(slot_id, clock.utc_now()):
        log.warning(f"[SCHED] слот id={slot_id} уже доставляется - второй раз не шлём")
        return {"status": "pending", "sent": [], "errors": {}}
    return await _attempt(bot, db.get_scheduled_by_id(slot_id))


async def publish_now(bot, post: dict, targets: list, folder_id: int | None = None) -> dict:
    """Публикация по кнопке ("Опубликовать сейчас", срочные): та же доставка,
    что у плана, - сверка, повторы, итог в базе. targets - [(канал, подпись)];
    у каналов с разной подписью - свой слот. Возвращает {'sent': [...],
    'failed': [...], 'retrying': [...]} - каналы; retrying дойдут в следующие
    минуты (check_scheduled_posts). Выбор медиа админом - post['media_pick']
    (номера, None - все: utils/media_items.load_pick)."""
    by_signature: dict = {}
    for channel_id, signature in targets:
        by_signature.setdefault(signature, []).append(str(channel_id))
    media = post.get('media_urls')
    result = {"sent": [], "failed": [], "retrying": [], "already": False}
    # Пост уже опубликован или уходит прямо сейчас (второй админ, старый
    # экран, запоздавшее нажатие): второй раз не шлётся. Проверка и создание
    # слота ниже - без await между ними (ревью 23.10).
    stored = db.get_post_by_id(post['id'])
    if stored and (stored.get('is_posted') or db.is_post_publishing_now(post['id'])):
        log.warning(f"[SCHED] пост {post['id']} уже опубликован или публикуется - повторно не шлём")
        result["already"] = True
        return result
    for signature, channels in by_signature.items():
        slot_id = db.add_scheduled_post(
            post['id'], channels, clock.utc_now(), text=post.get('text'), image_url=post.get('image_url'),
            signature=signature, folder_id=folder_id if folder_id is not None else post.get('folder_id'),
            media_list=json.dumps(media) if isinstance(media, list) else media,
            text_markup=post.get('text_markup'), origin=ORIGIN_NOW, media_pick=post.get('media_pick'))
        outcome = await deliver_new(bot, slot_id)
        result["sent"] += outcome["sent"]
        rest = [ch for ch in channels if ch not in outcome["sent"]]
        result["retrying" if outcome["status"] == "pending" else "failed"] += rest
    return result
