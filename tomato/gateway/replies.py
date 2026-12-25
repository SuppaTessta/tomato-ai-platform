"""How the gateway says no."""

from __future__ import annotations

from typing import Any

from fastapi.responses import JSONResponse

from tomato.db import DATABASE_AWAY


def openai_error(
    status: int,
    message: str,
    err_type: str,
    code: str | None = None,
    headers: dict[str, str] | None = None,
    extra: dict | None = None,
    param: str | None = None,
) -> JSONResponse:
    """Errors in the same shape OpenAI uses, so existing SDKs show them properly. `param` is the field of
    the request that is wrong."""
    error = {"message": message, "type": err_type, "param": param, "code": code, **(extra or {})}
    return JSONResponse(status_code=status, content={"error": error}, headers=headers)


class Refusal(Exception):
    """One of the steps in chat.py said no. Raising this ends the request and carries the reply."""

    def __init__(
        self,
        status: int,
        message: str,
        err_type: str = "invalid_request_error",
        code: str | None = None,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
        param: str | None = None,
    ):
        super().__init__(message)
        self.status, self.message, self.err_type = status, message, err_type
        self.code, self.headers, self.extra, self.param = code, headers or {}, extra, param

    def response(self, headers: dict[str, str]) -> JSONResponse:
        return openai_error(
            self.status, self.message, self.err_type, self.code, {**headers, **self.headers}, self.extra, self.param
        )


def our_fault(e: Exception) -> Refusal:
    """Something broke on our side. 503 means "try again in a moment", 500 means "this is a bug"."""
    if isinstance(e, DATABASE_AWAY):
        return Refusal(
            503,
            "The gateway's database can't be reached. Please try again in a moment.",
            "server_error",
            "database_unavailable",
            {"Retry-After": "5"},
        )
    return Refusal(500, "Something went wrong inside the gateway.", "server_error", "internal_error")
