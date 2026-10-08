"""Вызов внешней языковой модели по API, совместимому с OpenAI (#53).

Зачем. Локальная qwen3:4b плохо отличает новость от рекламы (комментарии #53).
Прежде чем менять модель в боте, сильные модели сравниваются с ней на наборе
реальных постов (scripts/ai_filter_check.py --model ...). Этот модуль - единственное
место, которое знает внешний API; бот позже будет звать его же.

Провайдер по умолчанию - polza.ai (оплата в рублях). Формат запроса и ответа -
стандартный chat/completions, поэтому base_url можно сменить без правки кода.

Ответ модели проверяется по той же JSON-схеме, что и у ollama (check_schema):
модель, которая не выдала нужные поля нужного типа, - это ошибка, а не
"пусть будет False". Любой сбой (сеть, обрыв, таймаут, HTTP-ошибка, ответ не по
схеме) - LlmApiError. Повторов нет: 429 (лимит) или 400 (модель не принимает
параметр reasoning) видны как ошибка, а не прячутся за повтором.
"""
import http.client
import json
import math
import urllib.error
import urllib.request
from dataclasses import dataclass

POLZA_BASE_URL = "https://polza.ai/api/v1"
TIMEOUT_SECONDS = 60
_ERROR_BODY_CHARS = 300      # сколько текста ошибки API показывать

_JSON_TYPES = {"boolean": bool, "string": str}   # типы полей наших схем ответа


class LlmApiError(Exception):
    """Модель не дала годного ответа: сеть, таймаут, HTTP-ошибка или ответ не по схеме."""


@dataclass
class Reply:
    data: dict                          # ответ модели, разобранный и проверенный по схеме
    cost_rub: float | None = None       # цена запроса, если провайдер её сообщил
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0           # "размышления" оплачиваются как ответ


def check_schema(data, schema: dict) -> None:
    """Плоская схема-объект: обязательные поля есть, нужного типа, строки не короче minLength."""
    if not isinstance(data, dict):
        raise LlmApiError(f"answer is not a JSON object: {type(data).__name__}")
    for name in schema.get("required", []):
        if name not in data:
            raise LlmApiError(f"answer has no field {name!r}")
        rule = schema["properties"][name]
        expected = _JSON_TYPES.get(rule.get("type"))
        if expected and not isinstance(data[name], expected):
            raise LlmApiError(f"field {name!r} has wrong type: {type(data[name]).__name__}")
        if isinstance(data[name], str) and len(data[name]) < rule.get("minLength", 0):
            raise LlmApiError(f"field {name!r} is shorter than {rule['minLength']}")


def _number(value) -> float | None:
    """Число из usage; непонятное значение - "нет числа", а не сбой годного ответа."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def complete_json(prompt: str, schema: dict, *, model: str, api_key: str,
                  base_url: str = POLZA_BASE_URL, timeout: float = TIMEOUT_SECONDS) -> Reply:
    """Блокирующий вызов: один промпт, ответ строго по схеме. Ошибки - LlmApiError."""
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {
            "type": "json_schema",
            # strict выключен: строгий режим у части провайдеров не принимает minLength;
            # соответствие схеме проверяем сами (check_schema)
            "json_schema": {"name": "verdict", "schema": schema, "strict": False},
        },
        "temperature": 0,
        # без "размышлений": классификации они не нужны, а платятся как ответ
        "reasoning": {"enabled": False},
    }
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read())
    except urllib.error.HTTPError as e:     # раньше OSError: HTTPError - его подкласс
        if e.code in (401, 403):
            # текст отказа в доступе не показываем: провайдер может повторить в нём ключ
            raise LlmApiError(f"HTTP {e.code}: access denied, check the API key") from e
        try:
            text = e.read().decode("utf-8", "replace")[:_ERROR_BODY_CHARS]
        except (OSError, http.client.HTTPException):
            text = "(no body)"
        raise LlmApiError(f"HTTP {e.code}: {text}") from e
    except (OSError, http.client.HTTPException) as e:
        # OSError: нет соединения, таймаут, обрыв во время чтения (URLError - тоже OSError);
        # HTTPException: сервер закрыл соединение или прислал тело короче обещанного
        raise LlmApiError(f"no answer: {type(e).__name__}: {e}") from e
    except ValueError as e:                 # JSONDecodeError и UnicodeDecodeError
        raise LlmApiError("response is not JSON") from e

    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise LlmApiError("response has no choices[0].message.content") from e
    try:
        data = json.loads(content)
    except (TypeError, json.JSONDecodeError) as e:
        raise LlmApiError(f"answer is not JSON: {str(content)[:_ERROR_BODY_CHARS]}") from e
    check_schema(data, schema)

    usage = body.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    return Reply(
        data=data,
        cost_rub=_number(usage.get("cost_rub")),
        prompt_tokens=int(_number(usage.get("prompt_tokens")) or 0),
        completion_tokens=int(_number(usage.get("completion_tokens")) or 0),
        reasoning_tokens=int(_number(details.get("reasoning_tokens")) or 0),
    )
