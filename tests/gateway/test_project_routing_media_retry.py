"""Ingress identity survives trusted STT, without accepting altered redeliveries."""
import pytest

from gateway.platforms.event import MessageType
from gateway.project_routing import route_inbound, route_of
from hermes_state_runtime import RuntimeStoreError
from tests.gateway.test_project_routing_contracts import idle

pytest_plugins = ['tests.gateway.test_project_routing_native']


def voice(r, tmp_path, mid=17):
    audio = tmp_path / 'voice.ogg'
    audio.write_bytes(b'fixture audio')
    ev = r.incoming('', mid)
    ev.message_type = MessageType.VOICE
    ev.media_urls, ev.media_types = [str(audio)], ['audio/ogg']
    return ev


@pytest.mark.asyncio
async def test_general_voice_survives_adapter_and_runner_admission(routed, tmp_path, monkeypatch):
    r = routed
    async def enrich(text, paths):
        return 'What can you help me with?', ['What can you help me with?']
    monkeypatch.setattr(r.runner, '_enrich_message_with_transcription', enrich)
    ev = voice(r, tmp_path)
    await r.adapter.handle_message(ev)
    await idle(r)
    assert len(r.calls) == len(r.sent) == 1
    assert 'What can you help me with?' in r.calls[0][0].text
    assert route_of(ev.source) is None
    assert 'admission_conflict' not in r.sent[0]['text']


@pytest.mark.asyncio
async def test_prepared_voice_retry_still_rejects_changed_text(routed, tmp_path, monkeypatch):
    r = routed
    async def enrich(text, paths):
        return 'A general question', ['A general question']
    monkeypatch.setattr(r.runner, '_enrich_message_with_transcription', enrich)
    ev = voice(r, tmp_path)
    await route_inbound(r.runner, r.authority, ev)
    await route_inbound(r.runner, r.authority, ev)
    ev.text = 'different authored content'
    with pytest.raises(RuntimeStoreError, match='admission_conflict'):
        await route_inbound(r.runner, r.authority, ev)


@pytest.mark.asyncio
async def test_prepared_voice_retry_still_rejects_changed_media(routed, tmp_path, monkeypatch):
    r = routed
    async def enrich(text, paths):
        return 'A general question', ['A general question']
    monkeypatch.setattr(r.runner, '_enrich_message_with_transcription', enrich)
    ev = voice(r, tmp_path)
    await route_inbound(r.runner, r.authority, ev)
    await route_inbound(r.runner, r.authority, ev)
    from pathlib import Path
    Path(ev.media_urls[0]).write_bytes(b'different audio')
    with pytest.raises(RuntimeStoreError, match='admission_conflict'):
        await route_inbound(r.runner, r.authority, ev)
