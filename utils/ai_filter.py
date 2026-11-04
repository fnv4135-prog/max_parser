"""
Классификатор постов на рекламу и чужой регион.

Модели (#53). Основная - внешняя (API_MODEL через utils/llm_api.py, polza.ai) в
папках из переключателя AI_API_FOLDERS (.env), при заданном POLZA_API_KEY, для
источников из API_SOURCES (срочные пока на локальной).
Запасная и единственная в остальных папках - локальная MODEL (ollama). Если
внешняя не ответила, тот же пост в ту же секунду проверяет локальная
([AI_FALLBACK] в логе); после API_BREAKER_THRESHOLD ошибок подряд предохранитель
на время отправляет все проверки сразу к локальной. Пустой AI_API_FOLDERS -
стоп-кран: всё как до перехода. В posts.ai_model пишется модель, которая
ответила на самом деле.

Если не ответила ни одна модель (ollama недоступна, таймаут, невалидный ответ),
вердикта нет: classify_post возвращает passed=True без "model". С 14.10 ни
одно место не пропускает такой пост в канал: план и "Заменить" его не берут,
срочные и доливка пула ждут следующей попытки. Раньше план и "Заменить"
пропускали его без проверки (fail open), и так проходила реклама.
"""
import asyncio
import contextvars
import itertools
import json
import logging
import os
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from utils import llm_api
from utils.filter_settings import (MODE_AD_ONLY, MODE_REGION, MODEL_AD, MODEL_FOREIGN, FilterSettings, decide,
                                   find_marker)

log = logging.getLogger(__name__)

OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
MODEL = "qwen3:4b"
TIMEOUT_SECONDS = 90

API_MODEL = "google/gemini-2.5-flash"   # выбрана сравнением на наборе постов (#53, PR #104)
API_TIMEOUT_SECONDS = 12                # обычный ответ 2-4 с; дольше - отдаём запасной
API_SWITCH = "AI_API_FOLDERS"           # папки, где основная модель - внешняя
API_KEY_ENV = "POLZA_API_KEY"
# Источники, которые идут к внешней модели. Срочные пока проверяет локальная
# (решение 09.10, ради расходов): вернуть - добавить "срочные" сюда.
API_SOURCES = {"замена", "автопилот"}
API_BREAKER = "ai_api"                  # имя в таблице circuit_breaker_state
API_BREAKER_THRESHOLD = 5               # ошибок подряд до паузы
API_BREAKER_PAUSE = 600                 # 10 мин, при повторном сбое удваивается
API_BREAKER_MAX_PAUSE = 3600            # потолок паузы - 1 ч
# Какие города проверяются и что фильтр о них знает (регион, название,
# слова региона) - настройки в базе (#26, 04.11), их передают сюда
# (FilterSettings). Раньше это были константы здесь; как они выглядели на
# 04.11 - utils/ai_filter_seed.py.


def find_region_marker(text: str, settings: FilterSettings):
    """Найденное слово своего региона или None. Работает только в одну
    сторону: отменяет ошибочный отказ модели "чужой регион", но никогда не
    отклоняет пост сам. Модель систематически не связывает населённый пункт с
    регионом (отклоняла пост про Новгородскую областную думу), поэтому
    принадлежность региону страхуется словами."""
    return find_marker(text, settings.markers, settings.excludes)


RESPONSE_SCHEMA_AGGREGATOR = {
    "type": "object",
    "properties": {
        "reason": {"type": "string", "minLength": 1},
        "passed": {"type": "boolean"},
    },
    "required": ["reason", "passed"],
}

# Раздельные вердикты по рекламе и региону вместо одного общего passed -
# 14.08: обнаружено, что модель (qwen3:4b) надёжно узнаёт "регион = свой",
# только когда название региона/города буквально есть в тексте поста, а на
# одну лишь формулировку правила в промпте ("Владимир и область - один регион")
# полагаться нельзя - даёт REJECT даже когда в самом тексте написано
# "Во Владимирской области ...". Проверка буквального совпадения теперь
# страхуется в Python после ответа модели (см. classify_post), схема ответа
# под это разделена на два независимых поля.
RESPONSE_SCHEMA_CITY = {
    "type": "object",
    "properties": {
        "ad_reason": {"type": "string", "minLength": 1},
        "is_ad": {"type": "boolean"},
        "region_reason": {"type": "string", "minLength": 1},
        "is_wrong_region": {"type": "boolean"},
    },
    "required": ["ad_reason", "is_ad", "region_reason", "is_wrong_region"],
}

# Определение рекламы - одно на оба промпта (15.10). Раньше у городов и у ИЗБЫ
# были свои тексты, они разъехались: у ИЗБЫ не было даже нативной рекламы, и в
# канал прошло казино. Определение - через решающий вопрос и проверку, а не
# через перечень случаев: на перечне модель сравнивает пост с примерами по
# похожести, и каждый новый пункт смещал остальные (15.10: после пункта про
# казино стали проходить посты пабликов о себе). Виды рекламы - категории, не
# частные случаи. Правка определения - только с прогоном набора
# (scripts/ai_filter_check.py): не хуже по рекламе и по новостям.
AD_DEFINITION = """РЕКЛАМА. Главный вопрос: зачем существует этот пост? Реклама — если у поста
есть продвигаемая сторона (компания, магазин, сервис, бренд, блогер, паблик или
канал) и цель поста — привести ей покупателей, клиентов, подписчиков или внимание.
Пост без продвигаемой стороны — не реклама, даже если это не новость (фото,
зарисовка, совет, поздравление).

Проверка: замени название продвигаемой стороны на «одна компания». Если осталось
событие, важное читателю (новые правила, цены и тарифы, авария, рекорд, решение
суда), — это новость о компании. Если осталось только «одна компания хороша —
покупайте, приходите, подписывайтесь, участвуйте», — реклама.

Виды рекламы:
— прямая: призыв купить, заказать, записаться или прийти в коммерческое место;
скидки и акции продавца;
— нативная: компания, бренд или блогер сам рассказывает о себе — о своих рекордах,
новинках, акциях, фильмах, проектах, — даже если текст похож на новость или личную
историю;
— самопродвижение источника: паблик или канал зовёт подписаться, вступить, прислать
фото, посмотреть «самое интересное у нас», рассказывает о правилах группы;
— приглашение сыграть или получить выгоду: казино, ставки на спорт, коммерческие
лотереи и розыгрыши, бонусы, промокоды, «бесплатные спины», заработок, инвестиции и
криптовалюта с обещанием дохода;
— вакансии; афиши, анонсы и подборки фильмов, сериалов, музыки, концертов и платных
мероприятий («что посмотреть», «премьеры недели»).

Не реклама: новости о компаниях, где компания — участник события, а не рассказчик о
себе (цены, тарифы, правила, проверки, суды, аварии); решения, объявления, прямые
линии и бесплатные мероприятия властей и служб, городские праздники; происшествия,
суды, проверки; экономика — цены, тарифы, сборы, ключевая ставка, ставки по
кредитам и вкладам, выплаты, торги и аукционы; открытие школ, дорог, больниц, парков
и других общественных объектов (открытие магазина — новость, только если о нём пишет
не сам магазин); предупреждения о мошенниках; новости о казино, ставках, лотереях и
криптовалюте как о факте (облавы, суды, законы, налоги, крупный выигрыш); просьбы о
помощи, поиск людей и свидетелей; личные объявления без коммерции (потерялась
собака, ищу хозяев котёнку); фото, зарисовки и увлечения жителей; итоги официальных
конкурсов; ссылка на источник новости («пишет …», «сообщает …»).

Если в посте есть и событие, и продвижение, решай по главному герою: если это
продвигаемая сторона, рассказывающая о себе, — реклама."""

PROMPT_TEMPLATE_CITY = """Ты — классификатор новостных постов для городского Telegram/MAX-канала.

Город канала: {city}
Регион канала: {region}

Проверь пост по двум независимым критериям.

1. """ + AD_DEFINITION.replace("{", "{{").replace("}", "}}") + """

2. ЧУЖОЙ РЕГИОН — у поста есть явная тема (событие, новость, происшествие), и эта тема — конкретный другой регион России, международные события или общероссийская политика (не «{city}» и не «{region}» — это один и тот же регион). Для военных и военно-политических тем (боевые действия, поставки вооружений, международные военные новости) планка строже: считай чужим регионом, если событие не произошло непосредственно в «{city}» или «{region}» явно и конкретно — смысловой связи или упоминания региона рядом с темой недостаточно. Если пост — просто локальное фото или короткая бытовая зарисовка без выраженной темы и без упоминания других мест, это НЕ чужой регион, по умолчанию считай такой пост местным.

Текст поста:
\"\"\"
{text}
\"\"\"

Ответь JSON с четырьмя полями: ad_reason (короткая причина по критерию 1 одним предложением, не пустая), is_ad (true если пост реклама), region_reason (короткая причина по критерию 2 одним предложением, не пустая), is_wrong_region (true если пост про чужой регион)."""

PROMPT_TEMPLATE_AGGREGATOR = """Ты — классификатор новостных постов для Telegram/MAX-канала с федеральными и международными новостями. У канала нет привязки к городу или региону: проверяй только рекламу.

""" + AD_DEFINITION.replace("{", "{{").replace("}", "}}") + """

Текст поста:
\"\"\"
{text}
\"\"\"

Ответь JSON. passed=true, если пост можно публиковать, passed=false — если это реклама. В reason — короткая причина одним предложением, никогда не оставляй пустым."""


def city_prompt(text: str, settings: FilterSettings) -> str:
    """Промпт проверки поста городской папки. Один на бота (classify_post) и на
    прогон набора реальных постов (scripts/ai_filter_check.py), чтобы прогон
    проверял ровно то, что видит модель в работе. Регион передаём модели явно,
    не полагаемся на то, что она сама знает пару город-регион."""
    return PROMPT_TEMPLATE_CITY.format(city=settings.city, region=settings.region, text=text)


def aggregator_prompt(text: str) -> str:
    """Промпт папки-агрегатора (режим "только реклама"): только реклама."""
    return PROMPT_TEMPLATE_AGGREGATOR.format(text=text)


def ad_check(text: str, settings: FilterSettings) -> tuple:
    """(промпт, схема ответа) - как бот проверяет пост этой папки. Общий для
    бота и прогона набора (scripts/ai_filter_check.py)."""
    if settings.is_aggregator:
        return aggregator_prompt(text), RESPONSE_SCHEMA_AGGREGATOR
    return city_prompt(text, settings), RESPONSE_SCHEMA_CITY


def answer_is_ad(data: dict, settings: FilterSettings) -> bool:
    """Вердикт модели "реклама" по ответу на промпт этой папки."""
    if settings.is_aggregator:
        return not bool(data.get("passed", True))
    return bool(data.get("is_ad", False))


def _classify_sync(prompt: str, schema: dict) -> dict:
    """Блокирующий вызов к ollama. Не звать напрямую из async-кода бота -
    вызывается только из _queue_worker() через run_in_executor."""
    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "format": schema,
        "stream": False,
        "keep_alive": "10m",
        "think": False,
        "options": {"temperature": 0},
    }
    req = urllib.request.Request(
        OLLAMA_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
        data = json.loads(resp.read())
    return json.loads(data["message"]["content"])


# ---------------------------------------------------------------------------
# Приоритетная очередь на ollama
# ---------------------------------------------------------------------------
#
# 14.08: сначала был общий asyncio.Lock() - все вызовы (автопилот/срочные/замена)
# ждали строго в порядке прихода. Затем - приоритет по source (замена > автопилот
# > срочные), но выяснилось, что "автопилот" неоднороден: пока он реально
# заполняет пустые слоты плана - это высокий приоритет, а когда план уже собран
# и цикл просто доливает резерв про запас для будущей "Заменить" - это фоновая
# работа, которая не должна лезть впереди срочных. Поэтому источник "автопилот"
# теперь делится на два уровня через флаг background в classify_post(), который
# _build_plan выставляет на основе живого запроса к БД (see scheduler/autopilot_jobs.py),
# а не по счётчику needed, посчитанному один раз в начале - иначе при повторном
# ручном пересформировании того же города (уже бывало) счётчики двух параллельных
# запусков не знают друг о друге, а БД - общий источник правды для обоих.
#
#   0 - замена               (человек ждёт нажатия кнопки прямо сейчас)
#   1 - автопилот, слот       (реально заполняет пустой слот в плане)
#   2 - срочные
#   3 - автопилот, резерв     (слоты уже заполнены, доливает пул про запас - может
#                              подождать позади срочных)
# Меньшее число - выше приоритет, обрабатывается раньше.

_SOURCE_PRIORITY = {
    "замена": 0,
    "автопилот": 1,
    "срочные": 2,
}
_PRIORITY_AUTOPILOT_BACKGROUND = 3
_DEFAULT_PRIORITY = 1

# Сколько проверок модель сделала и сколько секунд они заняли вместе с ожиданием
# в очереди - для строки [AI_POOL] (среднее время проверки). take_latency()
# отдаёт накопленное и обнуляет.
_latency = {"count": 0, "seconds": 0.0}


def take_latency() -> tuple:
    count, seconds = _latency["count"], _latency["seconds"]
    _latency["count"], _latency["seconds"] = 0, 0.0
    return count, seconds


# Кто отвечал за час - для строки [AI_POOL]: внешняя модель, запасная вместо неё
# (сбой или пауза предохранителя), и сколько рублей стоили ответы внешней.
# api_seconds - время ответов внешней модели без ожидания в очереди (14.10).
_models = {"api": 0, "fallback": 0, "cost_rub": 0.0, "api_seconds": 0.0}


# С 14.10 внешнюю модель спрашивают несколько потоков сразу: предохранитель
# (прочитать состояние - записать в базу) меняется под _api_lock, счётчики
# часа - под своей: её берёт и event loop, а он не должен ждать базу.
_api_lock = threading.Lock()
_stats_lock = threading.Lock()


def _count(**add) -> None:
    with _stats_lock:
        for key, value in add.items():
            _models[key] = _models.get(key, 0) + value


def take_model_stats() -> dict:
    with _stats_lock:
        stats = {"api_seconds": 0.0, **_models}
        _models.update(api=0, fallback=0, cost_rub=0.0, api_seconds=0.0)
    return stats


_breaker = None


def _api_breaker():
    """Предохранитель внешней модели. Создаётся при первом вызове: модуль
    импортирует и скрипт проверки, которому база бота не нужна."""
    global _breaker
    if _breaker is None:
        from database import db
        from utils.circuit_breaker import CircuitBreaker
        _breaker = CircuitBreaker(db, threshold=API_BREAKER_THRESHOLD,
                                  initial_pause=API_BREAKER_PAUSE, max_pause=API_BREAKER_MAX_PAUSE)
    return _breaker


def _use_api(folder_id, source: str) -> bool:
    if source not in API_SOURCES:
        return False
    import config                          # загружает .env, в том числе ключ
    return bool(_api_key()) and config.folder_enabled(API_SWITCH, folder_id)


def _api_key() -> str:
    return (os.getenv(API_KEY_ENV) or "").strip()


def _breaker_call(method, *args, **kwargs):
    """Предохранитель пишет в базу. Его сбой (например, "database is locked") не
    должен лишать пост проверки: считаем предохранитель закрытым и идём дальше."""
    try:
        with _api_lock:
            return method(*args, **kwargs)
    except Exception as e:
        log.warning(f"[AI_FALLBACK] предохранитель {API_BREAKER} недоступен: {type(e).__name__}: {e}")
        return False


def _ask_api(prompt: str, schema: dict):
    """Ответ внешней модели или None - тогда пост проверяет локальная."""
    breaker = _api_breaker()
    if _breaker_call(breaker.is_open, API_BREAKER, quiet=True):
        _count(fallback=1)
        return None
    started = time.monotonic()
    try:
        reply = llm_api.complete_json(prompt, schema, model=API_MODEL, api_key=_api_key(),
                                      timeout=API_TIMEOUT_SECONDS)
    except Exception as e:
        # текст печатаем только у ошибок API: в тексте прочих могут быть данные
        # запроса, например ключ (ValueError заголовка HTTP)
        why = str(e) if isinstance(e, llm_api.LlmApiError) else type(e).__name__
        _breaker_call(breaker.record_error, API_BREAKER)
        _count(fallback=1)
        log.warning(f"[AI_FALLBACK] {API_MODEL}: {why} ({time.monotonic() - started:.1f}s); проверяет {MODEL}")
        return None
    took = time.monotonic() - started              # ответ модели, без учёта предохранителя
    _breaker_call(breaker.record_success, API_BREAKER)
    _count(api=1, cost_rub=reply.cost_rub or 0.0, api_seconds=took)
    return reply.data


def _classify_chain(prompt: str, schema: dict, use_api: bool) -> tuple:
    """(ответ, модель, которая ответила). Блокирующий, как _classify_sync:
    вызывается только из _queue_worker() через run_in_executor."""
    if use_api:
        data = _ask_api(prompt, schema)
        if data is not None:
            return data, API_MODEL
    return _classify_sync(prompt, schema), MODEL


_QUEUE: asyncio.PriorityQueue = asyncio.PriorityQueue()
_counter = itertools.count()  # разбивает равенство приоритетов, не даёт PriorityQueue
                               # пытаться сравнивать между собой сами Future/прочие объекты
_worker_task = None


def _priority_for(source: str, background: bool) -> int:
    if source == "автопилот" and background:
        return _PRIORITY_AUTOPILOT_BACKGROUND
    return _SOURCE_PRIORITY.get(source, _DEFAULT_PRIORITY)


async def _queue_worker():
    while True:
        _, _, prompt, schema, use_api, future = await _QUEUE.get()
        loop = asyncio.get_running_loop()
        try:
            result = await loop.run_in_executor(None, _classify_chain, prompt, schema, use_api)
            if not future.done():
                future.set_result(result)
        except Exception as e:
            if not future.done():
                future.set_exception(e)
        finally:
            _QUEUE.task_done()


# 14.10: внешняя модель - мимо очереди локальной. Очередь одна и исполнитель
# один, а локальная тратит на пост около 30 с: запрос к внешней ждал за пачкой
# срочных (до 50 с в логе при ответе за 3-5 с). Теперь до API_PARALLEL запросов
# к внешней идут сразу и параллельно; не ответила - пост встаёт в очередь
# локальной со своим приоритетом, как раньше.
API_PARALLEL = 4
_api_slots: dict = {}       # event loop -> его семафор (у тестов свой loop на каждый asyncio.run)
# Свои потоки: медленный ответ (таймаут urllib - на каждое чтение, не на весь
# запрос) не займёт общий пул, где работают база и локальная модель.
_api_pool = ThreadPoolExecutor(max_workers=API_PARALLEL, thread_name_prefix="ai-api")


def _api_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _api_slots:
        _api_slots.clear()
        _api_slots[loop] = asyncio.Semaphore(API_PARALLEL)
    return _api_slots[loop]


async def _ask_api_parallel(prompt: str, schema: dict):
    """_ask_api в потоке, не больше API_PARALLEL одновременно. None - пусть
    проверит локальная (непредвиденная ошибка - тоже)."""
    async with _api_semaphore():
        try:
            return await asyncio.get_running_loop().run_in_executor(_api_pool, _ask_api, prompt, schema)
        except Exception as e:
            _count(fallback=1)
            log.warning(f"[AI_FALLBACK] {API_MODEL}: {type(e).__name__}; проверяет {MODEL}")
            return None


async def _enqueue(prompt: str, schema: dict, source: str, background: bool,
                   use_api: bool) -> tuple:
    """(ответ, модель, которая ответила)."""
    global _worker_task
    if use_api:
        data = await _ask_api_parallel(prompt, schema)
        if data is not None:
            return data, API_MODEL
    if _worker_task is None or _worker_task.done():
        # Свой контекст: очередь живёт дольше нажатия админа, которое её
        # запустило, и не должна держать его (max_api/press.py, 23.10).
        _worker_task = asyncio.create_task(_queue_worker(), context=contextvars.Context())
    priority = _priority_for(source, background)
    loop = asyncio.get_running_loop()
    future = loop.create_future()
    await _QUEUE.put((priority, next(_counter), prompt, schema, False, future))
    return await future


async def classify_post(text: str, *, settings: FilterSettings, source: str = "",
                         post_id=None, background: bool = False) -> dict:
    """
    Возвращает {"passed": bool, "reason": str, "model": str, "says": (что
    ответила модель до поправки словами региона: MODEL_AD, MODEL_FOREIGN)}.
    Поля "model" и "says" есть только при
    успешной проверке (нет, если модели не ответили) - вызывающий код
    записывает вердикт через db.save_ai_verdict, отличая "проверен и прошёл"
    от "ещё не проверялся".

    settings - настройки фильтра города (db.ai_settings), прочитанные один раз
    на операцию: в режиме "только реклама" (агрегаторы без своего региона,
    например ИЗБА) проверяется только реклама. Иначе - реклама и чужой
    регион; отказ "чужой регион" отменяется, если в тексте есть слово своего
    региона (find_region_marker), что бы ни ответила модель.

    Все параметры кроме text - только по имени (после *).

    source - метка вызывающего места (автопилот/срочные/замена) - помимо лога,
    определяет приоритет в общей очереди к ollama, см. _SOURCE_PRIORITY выше.
    background - только для source="автопилот": True значит "план уже собран,
    это доливка резерва про запас", снижает приоритет ниже срочных (см. _priority_for).
    post_id - необязательный id поста, попадает только в лог, для быстрого поиска
    (grep по конкретному посту вместо сопоставления по времени и тексту).

    Безопасна для вызова из любого async-кода бота - блокирующие запросы идут
    в executor и не останавливают event loop: к внешней модели - сразу, до
    API_PARALLEL одновременно, к локальной - через общую приоритетную очередь. При любой ошибке (недоступность ollama, таймаут, битый JSON) -
    passed=True, reason="" без "model": вердикта нет. Без "model" пост не
    публикуется нигде: план и "Заменить" его не берут, срочные и доливка
    пула ждут.
    """
    if not text:
        return {"passed": True, "reason": ""}
    is_aggregator = settings.is_aggregator
    tag = f"[{source}] " if source else ""
    pid = f"post={post_id} " if post_id is not None else ""
    label = "агрегатор" if is_aggregator else settings.city
    try:
        t0 = time.monotonic()
        use_api = _use_api(settings.folder_id, source)
        # Тот же промпт, что у прогона набора (ad_check): бот и проверка не разъедутся.
        prompt, schema = ad_check(text, settings)
        if is_aggregator:
            raw, model = await _enqueue(prompt, schema, source, background, use_api)
            passed = bool(raw.get("passed", True))
            reason = raw.get("reason") or "(модель не дала причину)"
            says = () if passed else (MODEL_AD,)
            if not passed:
                reason = f"реклама: {reason}"
        else:
            raw, model = await _enqueue(prompt, schema, source, background, use_api)

            is_ad = answer_is_ad(raw, settings)
            is_wrong_region = bool(raw.get("is_wrong_region", False))
            ad_reason = raw.get("ad_reason") or "(модель не дала причину)"
            region_reason = raw.get("region_reason") or "(модель не дала причину)"

            # Страховка: если в тексте есть топоним своего региона - регион свой,
            # что бы модель ни ответила. Раньше сравнивалась подстрока в
            # именительном падеже с именем папки из БД - не срабатывало на 7 папках
            # из 12 ("Тюмень" не входит в "Тюмени", "Кемерово | Кузбасс" не входит
            # никуда) и наоборот ловило "Владимир Путин" как папку Владимир.
            says = tuple(k for k, on in ((MODEL_AD, is_ad), (MODEL_FOREIGN, is_wrong_region)) if on)
            marker = find_region_marker(text, settings) if is_wrong_region else None
            if marker:
                region_reason = f"топоним своего региона в тексте: {marker} ({region_reason})"
                is_wrong_region = False
            passed = decide(says, bool(marker))

            # Пометка в начале причины: по ней в базе и логах видно, за что отказ (#53)
            parts = []
            if is_ad:
                parts.append(f"реклама: {ad_reason}")
            if is_wrong_region:
                parts.append(f"чужой регион: {region_reason}")
            reason = "; ".join(parts) or "ок"

        elapsed = time.monotonic() - t0
        _latency["count"] += 1
        _latency["seconds"] += elapsed
        reason = f"{tag}{reason}"
        verdict = "OK" if passed else "REJECT"
        log.info(f"[AI-фильтр] {pid}{label}: {verdict} ({elapsed:.1f}s, {model}) - {reason}")
        return {"passed": passed, "reason": reason, "model": model, "says": says}
    except Exception as e:
        # Без вердикта пост не публикуется: план и "Заменить" его не берут,
        # срочные и доливка пула ждут (#81, 14.10).
        log.warning(f"[AI-фильтр] {pid}{tag}недоступен, вердикта нет ({label}): {e}")
        return {"passed": True, "reason": ""}


if __name__ == "__main__":
    # Ручная проверка модуля в изоляции, до того как его вызовет бот:
    # PYTHONPATH=. venv/bin/python utils/ai_filter.py
    async def _smoke_test():
        chel = FilterSettings(folder_id=4, mode=MODE_REGION, city="Челябинск", region="Челябинская область",
                              markers=("челябин", "миасс"))
        izba = FilterSettings(folder_id=14, mode=MODE_AD_ONLY)
        for text, settings, expected in (
                ("В Казани открылся новый торговый центр «Мега».", chel, "REJECT (чужой регион)"),
                ("В Челябинске отремонтировали мост через реку Миасс.", chel, "OK"),
                ("Скидка 50% на все товары в нашем магазине, спешите!", izba, "REJECT (реклама, агрегатор)"),
                ("Президент США встретился с делегацией из Китая.", izba, "OK (агрегатору регион не проверяем)")):
            print("ожидаем", expected + ":", await classify_post(text, settings=settings))

    asyncio.run(_smoke_test())
