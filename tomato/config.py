"""All settings come from environment variables.

Why environment variables? The same code runs on a laptop, in tests and on the
live server. Only the settings change (database address, API keys, flags), so we
keep them outside the code. Secrets never get committed to Git this way.

(Models and prices are NOT secrets and should be reviewed like code, so they
live in tomato/catalog.py instead.)
"""

import os
from dataclasses import dataclass, field

from tomato.catalog import CATALOG, Model


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _secret(name: str) -> str:
    """A key or password, without the spaces and line breaks that copying easily brings along."""
    return os.getenv(name, "").strip()


def _setting(name: str, default, kind=str):
    """A settings field read from the environment when Settings() is created."""
    return field(default_factory=lambda: kind(os.getenv(name, default)))


# This word instead of a key: our own stand-in plays the company (tools/pretend_ai.py). It takes no other key.
PRETEND = "pretend"


@dataclass(frozen=True)
class ProviderConfig:
    """One LLM company we can send requests to."""

    name: str  # short name used in routing and in the chaos header, e.g. "gemini"
    kind: str  # which adapter talks to it: "openai_compat", "anthropic" or "mock"
    base_url: str
    api_key: str = field(repr=False)  # repr=False: never print the key in logs
    models: tuple[Model, ...]

    @property
    def is_pretend(self) -> bool:
        return self.api_key == PRETEND


# name: (adapter, environment variable with the key, default address)
_REAL_PROVIDERS = {
    "anthropic": ("anthropic", "ANTHROPIC_API_KEY", "https://api.anthropic.com"),
    "gemini": ("openai_compat", "GEMINI_API_KEY", "https://generativelanguage.googleapis.com/v1beta/openai"),
    "openrouter": ("openai_compat", "OPENROUTER_API_KEY", "https://openrouter.ai/api/v1"),
}


@dataclass(frozen=True)
class Settings:
    database_url: str = _setting("DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato")
    redis_url: str = _setting("REDIS_URL", "redis://localhost:6379/0")
    # Test hooks (/api/eval/*) are only switched on when this flag is set.
    eval_hooks_enabled: bool = field(default_factory=lambda: _bool("EVAL_HOOKS_ENABLED"))
    # The mock providers are for local tests only. Never enable them on the live server.
    mock_provider_enabled: bool = field(default_factory=lambda: _bool("MOCK_PROVIDER_ENABLED"))
    admin_token: str = field(default_factory=lambda: _secret("ADMIN_TOKEN"), repr=False)
    # May look at everything, but can't change or create anything.
    viewer_token: str = field(default_factory=lambda: _secret("VIEWER_TOKEN"), repr=False)
    # May visitors come in and try things ("Try it without a key")? What they can do: control/access.py.
    guest_login: bool = field(default_factory=lambda: _bool("GUEST_LOGIN"))
    # Four example teams ask so many real questions per hour, so that a public demo has something to show
    # (workers/examples.py). 0 = none.
    examples_per_hour: int = _setting("EXAMPLES_PER_HOUR", "0", int)
    # How long traces are kept.
    trace_days: int = _setting("TRACE_DAYS", "60", int)
    traces_max: int = _setting("TRACES_MAX", "1000000", int)  # and never more than this many
    # The disk that Postgres writes to. When it is nearly full, no more traces are filed.
    data_disk: str = _setting("DATA_DISK", "/")
    # Visitors who open the dashboard within this many seconds share one report.
    report_seconds: float = _setting("REPORT_SECONDS", "5", float)
    # Providers charge in dollars, Tomato budgets in rupees. Rate of 22 Dec 2026.
    usd_inr: float = _setting("USD_INR", "92.4", float)

    # --- Protecting the bill ---
    # Rupees per month for everything together. A last safety net above the teams' budgets. 0 = none.
    platform_budget_inr: float = _setting("PLATFORM_BUDGET_INR", "2000", float)
    # Strangers can create teams: with the test hook, and as visitors. What such a team gets per month if
    # it asks for nothing, the most it can get, and what all of them together may spend in one day. So a
    # stranger with bad intentions can spoil one day, but not the whole month.
    eval_team_budget_inr: float = _setting("EVAL_TEAM_BUDGET_INR", "25", float)
    visitor_budget_inr: float = _setting("VISITOR_BUDGET_INR", "5", float)
    strangers_team_max_inr: float = _setting("STRANGERS_TEAM_MAX_INR", "100", float)
    strangers_day_inr: float = _setting("STRANGERS_DAY_INR", "150", float)
    # One single request can't become expensive: longest answer, and longest text we accept.
    max_output_tokens: int = _setting("MAX_OUTPUT_TOKENS", "4096", int)
    max_input_chars: int = _setting("MAX_INPUT_CHARS", "200000", int)

    # --- Evals (M6) ---
    # Where the eval runner and the refund agent find the gateway.
    gateway_url: str = _setting("GATEWAY_URL", "http://localhost:8000")
    control_url: str = _setting("CONTROL_URL", "http://localhost:8001")
    # Monthly budget of the team "Evals", so that a test run can't eat the whole bill.
    evals_budget_inr: float = _setting("EVALS_BUDGET_INR", "100", float)
    # The same for the team "Shadow tests": it pays for the candidate models and for the judge.
    shadows_budget_inr: float = _setting("SHADOWS_BUDGET_INR", "100", float)
    # The same for the refund agent, which strangers may try on the live page.
    agent_budget_inr: float = _setting("AGENT_BUDGET_INR", "200", float)

    # --- Semantic cache (M4) ---
    # The big switch for all teams. Each team has its own switch, threshold and time limit, too.
    cache_enabled: bool = field(default_factory=lambda: _bool("CACHE_ENABLED", True))
    embedding_model: str = _setting("EMBEDDING_MODEL", "gemini-embedding-2")
    gemini_api_key: str = field(default_factory=lambda: _secret("GEMINI_API_KEY"), repr=False)
    # Google offers embeddings only at its own address, not at the OpenAI-compatible one above.
    gemini_native_url: str = _setting("GEMINI_NATIVE_URL", "https://generativelanguage.googleapis.com/v1beta")

    # --- Resilience (M2) ---
    # Longest we wait for a complete (non-streaming) answer.
    provider_timeout_s: float = _setting("PROVIDER_TIMEOUT_S", "60", float)
    # Longest we wait for the first words, if another model can help. The executor knows when to wait longer.
    first_chunk_timeout_s: float = _setting("FIRST_CHUNK_TIMEOUT_S", "5", float)
    # Tries per provider before moving to the next one (1 = no retry).
    max_attempts_per_provider: int = _setting("MAX_ATTEMPTS_PER_PROVIDER", "2", int)
    # Wait before a retry: base * 2^attempt, plus random jitter, capped at max.
    backoff_base_ms: int = _setting("BACKOFF_BASE_MS", "200", int)
    backoff_max_ms: int = _setting("BACKOFF_MAX_MS", "2000", int)
    # Circuit breaker: open after N failures within window_s (gateway/breaker.py says when exactly),
    # stay open for the cooldown.
    cb_failure_threshold: int = _setting("CB_FAILURE_THRESHOLD", "5", int)
    cb_window_s: int = _setting("CB_WINDOW_S", "30", int)
    cb_cooldown_ms: int = _setting("CB_COOLDOWN_MS", "20000", int)

    def providers(self) -> list[ProviderConfig]:
        """The providers we can use: those with an API key set. A provider without
        a key is skipped, so the platform still starts when only some are available."""
        out = [
            ProviderConfig(name, kind, os.getenv(f"{name.upper()}_BASE_URL", url), key, CATALOG[name])
            for name, (kind, key_var, url) in _REAL_PROVIDERS.items()
            if (key := _secret(key_var))
        ]
        if self.mock_provider_enabled:
            out += [ProviderConfig(name, "mock", "", "", CATALOG[name]) for name in ("mock-a", "mock-b")]
        return out


def get_settings() -> Settings:
    return Settings()


def own_address() -> str | None:
    """Our public address. Railway and Render tell it to every program they run."""
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN")
    address = (
        os.getenv("PUBLIC_URL") or (f"https://{domain}" if domain else "") or os.getenv("RENDER_EXTERNAL_URL") or ""
    )
    return address.rstrip("/") or None
