"""Settings are typed by people into web forms, and a copied key easily brings a space or a line break along."""

from tomato.config import Settings

KEYS = ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY")


def test_a_space_around_a_copied_key_does_no_harm(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", " key-one\n")
    monkeypatch.setenv("GEMINI_API_KEY", "key-two ")
    monkeypatch.setenv("OPENROUTER_API_KEY", "   ")
    for name in ("ADMIN_TOKEN", "TESTER_TOKEN", "VIEWER_TOKEN"):
        monkeypatch.setenv(name, f" {name.lower()} \n")
    settings = Settings()
    keys = {p.name: p.api_key for p in settings.providers() if p.kind != "mock"}
    assert keys == {"anthropic": "key-one", "gemini": "key-two"}      # only spaces is no key at all
    assert settings.gemini_api_key == "key-two"
    assert (settings.admin_token, settings.tester_token, settings.viewer_token) == (
        "admin_token", "tester_token", "viewer_token")


def test_keys_never_show_up_when_settings_are_printed(monkeypatch):
    for name in (*KEYS, "ADMIN_TOKEN", "TESTER_TOKEN", "VIEWER_TOKEN"):
        monkeypatch.setenv(name, "very-secret")
    settings = Settings()
    assert "very-secret" not in repr(settings) + repr(settings.providers())
