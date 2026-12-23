"""How the gateway says no."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse


def openai_error(status: int, message: str, err_type: str, code: str | None = None,
                 headers: dict[str, str] | None = None, extra: dict | None = None) -> JSONResponse:
    """Errors in the same shape OpenAI uses, so existing SDKs show them properly."""
    error = {"message": message, "type": err_type, "code": code, **(extra or {})}
    return JSONResponse(status_code=status, content={"error": error}, headers=headers)


class Refusal(Exception):
    """One of the steps in chat.py said no. Raising this ends the request and carries the reply."""

    def __init__(self, status: int, message: str, err_type: str = "invalid_request_error",
                 code: str | None = None, headers: dict[str, str] | None = None,
                 extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.status, self.message, self.err_type = status, message, err_type
        self.code, self.headers, self.extra = code, headers or {}, extra

    def response(self, headers: dict[str, str]) -> JSONResponse:
        return openai_error(self.status, self.message, self.err_type, self.code,
                            {**headers, **self.headers}, self.extra)
