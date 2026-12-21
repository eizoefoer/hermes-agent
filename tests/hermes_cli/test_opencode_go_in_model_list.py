"""Test that opencode-go appears in /model list when credentials are set."""

import pytest

from hermes_cli.model_switch import list_authenticated_providers


# Minimum set of models that must be present for opencode-go no matter
# whether the picker sourced its list from curated-only or curated+models.dev.
# The curated list in hermes_cli/models.py defines the floor; models.dev only
# ever adds names on top of it via _merge_with_models_dev.
_OPENCODE_GO_REQUIRED = {
    "kimi-k2.6",
    "kimi-k2.5",
    "glm-5.1",
    "glm-5",
    "mimo-v2-pro",
    "mimo-v2-omni",
    "minimax-m2.7",
    "minimax-m2.5",
}


@pytest.fixture(autouse=True)
def _stub_remote_catalogs(monkeypatch):
    monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda: {})
    monkeypatch.setattr("providers.base.ProviderProfile.fetch_models", lambda *_a, **_kw: None)
    monkeypatch.setattr("hermes_cli.models.get_curated_nous_model_ids", lambda: [])
    monkeypatch.setattr("hermes_cli.models.fetch_ollama_cloud_models", lambda: [])


@pytest.mark.parametrize("registry_available", [False, True])
def test_opencode_go_appears_when_api_key_set(monkeypatch, registry_available):
    """The keyed picker preserves the curated floor with or without registry data."""
    monkeypatch.setenv("OPENCODE_GO_API_KEY", "test-key")
    extra_model = "mimo-v2.5-pro"
    if registry_available:
        registry = {"opencode-go": {"models": {extra_model: {"tool_call": True}}}}
        monkeypatch.setattr("agent.models_dev.fetch_models_dev", lambda: registry)

    providers = list_authenticated_providers(current_provider="openrouter", max_models=50)

    # Find opencode-go in results
    opencode_go = next((p for p in providers if p["slug"] == "opencode-go"), None)

    assert opencode_go is not None, "opencode-go should appear when OPENCODE_GO_API_KEY is set"
    present = set(opencode_go["models"])
    missing = _OPENCODE_GO_REQUIRED - present
    assert not missing, (
        f"opencode-go picker should include the curated floor; missing: {sorted(missing)}. "
        f"Got: {opencode_go['models']}"
    )
    assert opencode_go["source"] == ("built-in" if registry_available else "hermes")
    if registry_available:
        assert extra_model in present


def test_opencode_go_not_appears_when_no_creds(monkeypatch):
    """opencode-go should not appear when no credentials are set."""
    monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
    providers = list_authenticated_providers(current_provider="openrouter")
    assert all(provider["slug"] != "opencode-go" for provider in providers)
