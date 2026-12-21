"""All settings come from environment variables.

Why environment variables? The same code runs on a laptop, in tests and on the
AWS server. Only the settings change (database address, API keys, flags), so we
keep them outside the code. Secrets never get committed to Git this way.
"""

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ProviderConfig:
    """One LLM provider we can send requests to."""

    name: str            # short name used in routing and in the chaos header, e.g. "gemini"
    kind: str            # which adapter code talks to it: "openai_compat", "anthropic" or "mock"
    base_url: str
    api_key: str
    default_model: str   # model used when the client says "auto"
    # Price in rupees per 1 million tokens. Used for budgets and the "cheapest" policy.
    input_inr_per_m: float
    output_inr_per_m: float
    # Rough quality rank (higher is better), used by the "best quality" policy.
    quality: int


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=lambda: os.getenv(
        "DATABASE_URL", "postgresql://tomato:tomato@localhost:5432/tomato"))
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    # Test hooks (/api/eval/*) are only switched on when this flag is set.
    eval_hooks_enabled: bool = field(default_factory=lambda: _bool("EVAL_HOOKS_ENABLED"))
    # The mock provider is for local tests only. Never enable it on the live server.
    mock_provider_enabled: bool = field(default_factory=lambda: _bool("MOCK_PROVIDER_ENABLED"))
    # How long we wait for a provider before giving up (seconds).
    provider_timeout_s: float = field(default_factory=lambda: float(os.getenv("PROVIDER_TIMEOUT_S", "30")))
    admin_token: str = field(default_factory=lambda: os.getenv("ADMIN_TOKEN", ""))

    # --- Resilience (M2) ---
    # Tries per provider before moving to the next one (1 = no retry).
    max_attempts_per_provider: int = field(default_factory=lambda: int(os.getenv("MAX_ATTEMPTS_PER_PROVIDER", "2")))
    # Wait before a retry: base * 2^attempt, plus random jitter, capped at max.
    backoff_base_ms: int = field(default_factory=lambda: int(os.getenv("BACKOFF_BASE_MS", "200")))
    backoff_max_ms: int = field(default_factory=lambda: int(os.getenv("BACKOFF_MAX_MS", "2000")))
    # A streaming provider that sends nothing for this long is treated as failed.
    first_chunk_timeout_s: float = field(default_factory=lambda: float(os.getenv("FIRST_CHUNK_TIMEOUT_S", "15")))
    # Circuit breaker: open after N failures inside the window, stay open for cooldown.
    cb_failure_threshold: int = field(default_factory=lambda: int(os.getenv("CB_FAILURE_THRESHOLD", "5")))
    cb_window_s: int = field(default_factory=lambda: int(os.getenv("CB_WINDOW_S", "30")))
    cb_cooldown_ms: int = field(default_factory=lambda: int(os.getenv("CB_COOLDOWN_MS", "20000")))
    # Should chaos-header failures count towards the shared circuit breaker?
    # Off by default: a test request must not take a provider offline for every team.
    chaos_trips_breaker: bool = field(default_factory=lambda: _bool("CHAOS_TRIPS_BREAKER"))

    def providers(self) -> list[ProviderConfig]:
        """Build the list of providers that have an API key set.

        A provider without a key is simply skipped, so the platform still starts
        when only some keys are available.
        """
        out: list[ProviderConfig] = []
        if os.getenv("GEMINI_API_KEY"):
            out.append(ProviderConfig(
                name="gemini", kind="openai_compat",
                base_url=os.getenv("GEMINI_BASE_URL",
                                   "https://generativelanguage.googleapis.com/v1beta/openai"),
                api_key=os.environ["GEMINI_API_KEY"],
                default_model=os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
                input_inr_per_m=float(os.getenv("GEMINI_INR_IN_PER_M", "25")),
                output_inr_per_m=float(os.getenv("GEMINI_INR_OUT_PER_M", "210")),
                quality=int(os.getenv("GEMINI_QUALITY", "2")),
            ))
        if os.getenv("ANTHROPIC_API_KEY"):
            out.append(ProviderConfig(
                name="anthropic", kind="anthropic",
                base_url=os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
                api_key=os.environ["ANTHROPIC_API_KEY"],
                default_model=os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5"),
                input_inr_per_m=float(os.getenv("ANTHROPIC_INR_IN_PER_M", "85")),
                output_inr_per_m=float(os.getenv("ANTHROPIC_INR_OUT_PER_M", "420")),
                quality=int(os.getenv("ANTHROPIC_QUALITY", "3")),
            ))
        if os.getenv("OPENROUTER_API_KEY"):
            out.append(ProviderConfig(
                name="openrouter", kind="openai_compat",
                base_url=os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1"),
                api_key=os.environ["OPENROUTER_API_KEY"],
                default_model=os.getenv("OPENROUTER_MODEL", "openai/gpt-5-mini"),
                input_inr_per_m=float(os.getenv("OPENROUTER_INR_IN_PER_M", "25")),
                output_inr_per_m=float(os.getenv("OPENROUTER_INR_OUT_PER_M", "170")),
                quality=int(os.getenv("OPENROUTER_QUALITY", "2")),
            ))
        if self.mock_provider_enabled:
            # Two fake providers so routing and fallback can be tested without real keys.
            for name, price, quality in (("mock-a", 10.0, 1), ("mock-b", 20.0, 2)):
                out.append(ProviderConfig(
                    name=name, kind="mock", base_url="", api_key="",
                    default_model=f"{name}-model",
                    input_inr_per_m=price, output_inr_per_m=price * 4, quality=quality,
                ))
        return out


def get_settings() -> Settings:
    return Settings()
