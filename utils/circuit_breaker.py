"""
circuit_breaker.py — защита от бесконечных запросов при блокировке API.

Паттерн Circuit Breaker (автомат-предохранитель):
  CLOSED    → нормальная работа, запросы идут
  OPEN      → API заблокирован, запросы не отправляются
  HALF_OPEN → пауза истекла, пробуем один тестовый запрос

Пороги (по умолчанию):
  - 5 ошибок подряд → OPEN
  - Пауза: 3ч → 6ч → 12ч → 24ч (потолок)
  - Успешный запрос → сброс в CLOSED, пауза обратно к 3ч
  - pause_until: сразу OPEN до известного времени, без счёта ошибок (#22) -
    когда API сам сказал, когда можно снова (суточная квота VK, а дальше
    FloodWait Telegram с точным числом секунд, #38)
"""

import logging
from datetime import datetime, timedelta
from utils import clock

log = logging.getLogger(__name__)

# Настройки по умолчанию
DEFAULT_THRESHOLD = 5         # ошибок подряд до срабатывания
DEFAULT_INITIAL_PAUSE = 10800 # 3 часа в секундах
DEFAULT_MAX_PAUSE = 86400     # 24 часа — потолок


def _duration(seconds: int) -> str:
    """Пауза для лога: часы у парсеров, минуты у ИИ-фильтра ("0ч" вводило бы в заблуждение)."""
    return f"{seconds // 3600}ч" if seconds >= 3600 else f"{seconds // 60}мин"


class CircuitBreaker:
    def __init__(self, db, threshold: int = DEFAULT_THRESHOLD,
                 initial_pause: int = DEFAULT_INITIAL_PAUSE,
                 max_pause: int = DEFAULT_MAX_PAUSE):
        self.db = db
        self.threshold = threshold
        self.initial_pause = initial_pause
        self.max_pause = max_pause

    def is_open(self, source_type: str, quiet: bool = False) -> bool:
        """Проверить, заблокирован ли парсинг для данного типа источника.

        Возвращает True — парсить нельзя (пауза активна).
        Возвращает False — можно парсить (либо CLOSED, либо пауза истекла).
        quiet=True - не писать в лог строку "OPEN" на каждую проверку: для частых
        вызовов (ИИ-фильтр, на каждый пост), где открытие и сброс и так видны.
        """
        state = self.db.get_circuit_breaker_state(source_type)

        if state["state"] == "closed":
            return False

        if state["state"] == "open" and state["resume_at"]:
            resume_at = datetime.strptime(state["resume_at"][:19], "%Y-%m-%d %H:%M:%S")
            if clock.utc_now() < resume_at:
                remaining = (resume_at - clock.utc_now()).total_seconds()
                if quiet:
                    return True
                log.info(
                    f"[CIRCUIT BREAKER] {source_type}: OPEN, "
                    f"возобновление через {int(remaining // 3600)}ч {int(remaining % 3600 // 60)}мин"
                )
                return True
            # Пауза истекла — переходим в half_open
            log.info(f"[CIRCUIT BREAKER] {source_type}: пауза истекла, пробуем (HALF_OPEN)")
            self.db.update_circuit_breaker(
                source_type=source_type,
                state="half_open",
                consecutive_errors=state["consecutive_errors"],
                pause_seconds=state["pause_seconds"],
                opened_at=state["opened_at"],
                resume_at=state["resume_at"],
            )
            return False

        # half_open — пропускаем для тестового запроса
        return False

    def record_error(self, source_type: str, error_code: int = None) -> bool:
        """Зафиксировать ошибку API. Возвращает True если circuit breaker сработал.

        При достижении порога (5 ошибок подряд) — переход в OPEN.
        При ошибке в HALF_OPEN — обратно в OPEN с удвоенной паузой.
        """
        state = self.db.get_circuit_breaker_state(source_type)
        errors = state["consecutive_errors"] + 1

        # Если мы в HALF_OPEN и тестовый запрос провалился — удваиваем паузу
        if state["state"] == "half_open":
            new_pause = min(state["pause_seconds"] * 2, self.max_pause)
            now = clock.utc_now()
            resume_at = now + timedelta(seconds=new_pause)
            self.db.update_circuit_breaker(
                source_type=source_type,
                state="open",
                consecutive_errors=errors,
                pause_seconds=new_pause,
                opened_at=now.strftime("%Y-%m-%d %H:%M:%S"),
                resume_at=resume_at.strftime("%Y-%m-%d %H:%M:%S"),
            )
            log.critical(
                f"[CIRCUIT BREAKER] {source_type}: тестовый запрос провалился "
                f"(error={error_code}), OPEN на {_duration(new_pause)}"
            )
            return True

        # Обычный режим (CLOSED) — считаем ошибки
        if errors >= self.threshold:
            pause = state["pause_seconds"] if state["opened_at"] else self.initial_pause
            now = clock.utc_now()
            resume_at = now + timedelta(seconds=pause)
            self.db.update_circuit_breaker(
                source_type=source_type,
                state="open",
                consecutive_errors=errors,
                pause_seconds=pause,
                opened_at=now.strftime("%Y-%m-%d %H:%M:%S"),
                resume_at=resume_at.strftime("%Y-%m-%d %H:%M:%S"),
            )
            log.critical(
                f"[CIRCUIT BREAKER] {source_type}: {errors} ошибок подряд "
                f"(error={error_code}), OPEN на {_duration(pause)}"
            )
            return True

        # Ещё не достигли порога — просто обновляем счётчик
        self.db.update_circuit_breaker(
            source_type=source_type,
            state="closed",
            consecutive_errors=errors,
            pause_seconds=state["pause_seconds"],
        )
        return False

    def pause_until(self, source_type: str, resume_at: datetime, reason: str) -> None:
        """Сразу OPEN до resume_at (UTC без tzinfo, как всё время бота, docs/time.md).

        Для ошибок, после которых известно, когда API снова ответит: ждать
        5 ошибок подряд незачем. После паузы - обычный HALF_OPEN: если
        тестовый запрос не пройдёт, record_error откроет снова на удвоенную
        обычную паузу (pause_seconds не меняется)."""
        state = self.db.get_circuit_breaker_state(source_type)
        self.db.update_circuit_breaker(
            source_type=source_type,
            state="open",
            consecutive_errors=state["consecutive_errors"] + 1,
            pause_seconds=state["pause_seconds"],
            opened_at=clock.utc_now().strftime("%Y-%m-%d %H:%M:%S"),
            resume_at=resume_at.strftime("%Y-%m-%d %H:%M:%S"),
        )
        log.critical(f"[CIRCUIT BREAKER] {source_type}: {reason}, OPEN до {resume_at:%Y-%m-%d %H:%M}")

    def record_success(self, source_type: str) -> None:
        """Зафиксировать успешный запрос. Сброс в CLOSED, пауза к initial_pause."""
        state = self.db.get_circuit_breaker_state(source_type)
        if state["consecutive_errors"] > 0 or state["state"] != "closed":
            log.info(
                f"[CIRCUIT BREAKER] {source_type}: успех, сброс "
                f"(было {state['consecutive_errors']} ошибок, состояние={state['state']})"
            )
            self.db.update_circuit_breaker(
                source_type=source_type,
                state="closed",
                consecutive_errors=0,
                pause_seconds=self.initial_pause,
                opened_at=None,
                resume_at=None,
            )
