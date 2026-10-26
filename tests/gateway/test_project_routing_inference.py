from types import SimpleNamespace

import pytest

from gateway.project_routing_inference import CHOICE, GENERAL, infer_project
from tests.gateway.test_project_routing import event


def response(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


@pytest.mark.asyncio
async def test_inference_uses_registered_context_and_accepts_only_allowed_slug(tmp_path, monkeypatch):
    root = tmp_path / "trading"
    root.mkdir()
    (root / "README.md").write_text("Gold trading and XAUUSD strategy gates.")
    project = SimpleNamespace(slug="heisentick", name="HeisenTick", primary_path=str(root))
    seen = {}

    async def classify(**kwargs):
        seen.update(kwargs)
        return response("heisentick")

    monkeypatch.setattr("agent.auxiliary_client.async_call_llm", classify)
    assert await infer_project(event("are the XAUUSD gates done?"), [project], {"model_inference": True}) == "heisentick"
    assert "XAUUSD strategy gates" in seen["messages"][1]["content"]
    async def invent(**kwargs):
        return response("secret-project")
    monkeypatch.setattr("agent.auxiliary_client.async_call_llm", invent)
    assert await infer_project(event("do secret work"), [project], {"model_inference": True}) == GENERAL


@pytest.mark.asyncio
async def test_inference_general_cue_and_provider_failure_fail_open(monkeypatch):
    project = SimpleNamespace(slug="heisentick", name="HeisenTick", primary_path=None)
    async def fail(**kwargs):
        raise RuntimeError("capacity")
    monkeypatch.setattr("agent.auxiliary_client.async_call_llm", fail)
    config = {"model_inference": True}
    assert await infer_project(event("This is a general question"), [project], config) == GENERAL
    assert await infer_project(event("are the gates done?"), [project], config) == GENERAL


@pytest.mark.asyncio
async def test_inference_can_request_choice(monkeypatch):
    async def classify(**kwargs):
        return response(CHOICE)
    monkeypatch.setattr("agent.auxiliary_client.async_call_llm", classify)
    projects = [SimpleNamespace(slug="heisentick", name="HeisenTick", primary_path=None)]
    assert await infer_project(event("compare everything"), projects, {"model_inference": True}) == CHOICE
