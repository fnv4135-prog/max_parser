"""Часы бота: единственное место, где код узнаёт текущее время (#18).

Правило (docs/time.md):
- в коде и в базе время - UTC без tzinfo ("naive UTC"), в базе строкой
  'YYYY-MM-DD HH:MM:SS', как пишут CURRENT_TIMESTAMP и datetime('now');
- московское время - только для админа: то, что он вводит, и то, что видит;
- местное время сервера не используется нигде, поэтому смена пояса сервера
  ничего не сдвигает.

Тесты подменяют часы одним местом: monkeypatch.setattr(clock, "utc_now", ...).
Поэтому модули вызывают clock.utc_now(), а не импортируют функцию к себе.
"""
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

# Москва без перехода на летнее время с 2014 года (UTC+3); база поясов сама
# учтёт, если правило когда-нибудь изменится.
MSK = ZoneInfo("Europe/Moscow")
DB_FORMAT = "%Y-%m-%d %H:%M:%S"


def utc_now() -> datetime:
    """Сейчас, UTC без tzinfo."""
    return datetime.now(UTC).replace(tzinfo=None)


def to_utc(moment: datetime) -> datetime:
    """Любой datetime -> UTC без tzinfo. Без пояса - значит уже UTC (правило),
    с поясом (Telegram, RSS) - переводится."""
    if moment.tzinfo is None:
        return moment
    return moment.astimezone(UTC).replace(tzinfo=None)


def to_msk(utc: datetime) -> datetime:
    """UTC -> московское время без tzinfo, для показа админу."""
    return to_utc(utc).replace(tzinfo=UTC).astimezone(MSK).replace(tzinfo=None)


def msk_to_utc(msk: datetime) -> datetime:
    """Московское время, введённое админом, -> UTC без tzinfo."""
    return msk.replace(tzinfo=MSK).astimezone(UTC).replace(tzinfo=None)


def msk_now() -> datetime:
    """Сейчас по Москве, без tzinfo."""
    return to_msk(utc_now())


def msk_today() -> date:
    return msk_now().date()


def msk_day_bounds_utc(day: date) -> tuple[datetime, datetime]:
    """Московские сутки day -> [начало, конец) в UTC: для выборок "на дату"."""
    start = msk_to_utc(datetime(day.year, day.month, day.day))
    end = msk_to_utc(datetime.fromordinal(day.toordinal() + 1))
    return start, end


def from_timestamp(seconds: float) -> datetime:
    """Unix-время (VK, RSS) -> UTC без tzinfo."""
    return datetime.fromtimestamp(seconds, UTC).replace(tzinfo=None)


def to_db(moment: datetime) -> str:
    """datetime -> строка базы. database.py регистрирует её адаптером для
    datetime: любой datetime, переданный в запрос, пишется в этом формате
    (стандартный адаптер устарел в Python 3.12)."""
    return to_utc(moment).strftime(DB_FORMAT)
