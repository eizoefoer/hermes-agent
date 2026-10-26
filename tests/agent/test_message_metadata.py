from agent.message_metadata import (
    DATA_USE,
    UNPRICED_REPLAY_FIELDS,
    append_message,
    data_use_requirement,
    lift_data_use,
    stamp_data_use,
    stamp_message_timestamp,
)


def test_data_use_metadata_is_durable_and_never_priced():
    message = {"role": "tool", "content": "result"}
    stamp_data_use(message, ["no_training"])
    assert message[DATA_USE] == ["no_training"]
    assert message["display_metadata"][DATA_USE] == ["no_training"]
    assert data_use_requirement([message]) == {"no_training"}
    replay = {"display_metadata": message["display_metadata"]}
    lift_data_use(replay)
    assert replay[DATA_USE] == ["no_training"]
    assert DATA_USE in UNPRICED_REPLAY_FIELDS


def test_stamp_preserves_source_timestamp(monkeypatch):
    monkeypatch.setattr("agent.message_metadata.wall_time", lambda: 999.0)
    message = {"role": "user", "content": "hello", "timestamp": 123.0}

    result = stamp_message_timestamp(message)

    assert result is message
    assert message["timestamp"] == 123.0


def test_append_stamps_same_mapping_at_append_time(monkeypatch):
    monkeypatch.setattr("agent.message_metadata.wall_time", lambda: 456.0)
    messages = []
    message = {"role": "tool", "content": "ok"}

    result = append_message(messages, message)

    assert result is message
    assert messages == [message]
    assert message["timestamp"] == 456.0
