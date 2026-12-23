"""Keep personal details out of our own log files.

"Customer phone numbers leak into logs" is one of the problems this platform exists to
solve, so it must not do the same. Instead of trusting every programmer to remember it
at every log line, we clean ALL log lines at the one place they are created.
"""

import logging

from tomato.guardrails.pii import Redactor

_original = logging.getLogRecordFactory()
_formatter = logging.Formatter()


def _clean_record(*args, **kwargs) -> logging.LogRecord:
    record = _original(*args, **kwargs)
    if record.name == "uvicorn.access":     # "GET /healthz 200": no message texts in there,
        return record                       # and uvicorn needs its parts in their raw form
    redactor = Redactor()
    try:
        record.msg, record.args = redactor.text(record.getMessage()), ()
    except Exception:  # noqa: BLE001        # a badly written log line must not crash a request
        return record
    if record.exc_info and record.exc_info[0]:
        record.exc_text = redactor.text(_formatter.formatException(record.exc_info))
    return record


def hide_personal_details_in_logs() -> None:
    logging.setLogRecordFactory(_clean_record)
