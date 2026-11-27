import json
import re
import time
from socket import timeout as SocketTimeout
from typing import Callable, Optional, Type, TypeVar
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


class ModelRequestError(ValueError):
    pass


class Gemini:
    def __init__(self, api_key: str, model: str):
        if not api_key:
            raise ValueError("Укажите GEMINI_API_KEY в .env или в переменных окружения")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
            raise ValueError("Укажите имя модели Gemini без префикса models/")
        self.api_key = api_key
        self.name = model

    def ask(
        self, instruction: str, data: dict, schema: Type[T], thinking_level: Optional[str] = None,
    ) -> T:
        generation_config = {
            "responseMimeType": "application/json",
            "responseJsonSchema": schema.model_json_schema(),
        }
        if thinking_level:
            generation_config["thinkingConfig"] = {"thinkingLevel": thinking_level}
        request = Request(
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.name}:generateContent",
            data=json.dumps({
                "systemInstruction": {"parts": [{"text": instruction}]},
                "contents": [{"role": "user", "parts": [
                    {"text": json.dumps(data, ensure_ascii=False)}
                ]}],
                "generationConfig": generation_config,
            }, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key},
            method="POST",
        )
        for attempt in range(3):
            try:
                with urlopen(request, timeout=90) as response:
                    payload = json.load(response)
                break
            except HTTPError as exc:
                if exc.code in {429, 500, 502, 503, 504} and attempt < 2:
                    time.sleep(2 ** (attempt + 1))
                    continue
                hint = {
                    400: "Проверьте ключ и доступность структурированных ответов у этой модели.",
                    401: "Проверьте API-ключ.",
                    403: "Проверьте разрешения API-ключа.",
                    404: "Укажите доступную модель в GEMINI_MODEL и начните новый аудит.",
                    429: "Проверьте лимиты или повторите запуск позже.",
                }.get(exc.code, "")
                raise ModelRequestError(
                    f"Gemini API вернул HTTP {exc.code} для модели {self.name}. {hint}".rstrip()
                ) from exc
            except (URLError, TimeoutError, SocketTimeout) as exc:
                if attempt < 2:
                    time.sleep(2 ** (attempt + 1))
                    continue
                if isinstance(exc, (TimeoutError, SocketTimeout)):
                    raise ModelRequestError("Gemini API не ответил вовремя после трёх попыток") from exc
                raise ModelRequestError("Не удалось подключиться к Gemini API") from exc

        candidates = payload.get("candidates", [])
        if not candidates or candidates[0].get("finishReason") != "STOP":
            reason = candidates[0].get("finishReason") if candidates else "пустой ответ"
            raise ModelRequestError(f"Gemini не завершил генерацию ({reason})")
        parts = candidates[0].get("content", {}).get("parts", [])
        result = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        return schema.model_validate_json(result)


def checked_call(
    model: Gemini, instruction: str, data: dict, schema: Type[T],
    validate: Callable[[T], None], thinking_level: Optional[str] = None,
) -> T:
    try:
        result = model.ask(instruction, data, schema, thinking_level)
        validate(result)
    except ModelRequestError:
        raise
    except ValidationError:
        result = model.ask(
            instruction + " Верни полный JSON по заданной схеме.", data, schema, thinking_level,
        )
        validate(result)
    except ValueError as exc:
        result = model.ask(
            instruction + f" Исправь ошибку проверки предыдущего ответа: {exc}",
            data, schema, thinking_level,
        )
        validate(result)
    return result
