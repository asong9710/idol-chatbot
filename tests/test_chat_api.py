from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.services import chat as chat_service
from tests.conftest import FakeAgent

PostRequest = Callable[[TestClient, str, dict[str, str] | None], Any]


def _post_sync(client: TestClient, idol_id: str, headers: dict[str, str] | None) -> Any:
    return client.post(
        f"/idols/{idol_id}/messages",
        headers=headers,
        json={"content": "안녕"},
    )


def _post_stream(client: TestClient, idol_id: str, headers: dict[str, str] | None) -> Any:
    return client.post(
        f"/idols/{idol_id}/messages/stream",
        headers=headers,
        json={"content": "안녕"},
    )


@pytest.mark.parametrize("post_request", [_post_sync, _post_stream], ids=["sync", "stream"])
def test_chat_without_authentication_is_rejected_before_agent_call(
    client: TestClient, fake_agent: FakeAgent, post_request: PostRequest
) -> None:
    response = post_request(client, "1", None)

    assert response.status_code == 401
    assert fake_agent.invoke_calls == 0
    assert fake_agent.astream_calls == 0


@pytest.mark.parametrize("token", ["not-a-token", "revoked-fan-token"], ids=["invalid", "revoked"])
@pytest.mark.parametrize("post_request", [_post_sync, _post_stream], ids=["sync", "stream"])
def test_invalid_or_revoked_token_is_rejected_before_agent_call(
    client: TestClient,
    fake_agent: FakeAgent,
    post_request: PostRequest,
    token: str,
) -> None:
    response = post_request(client, "1", {"Authorization": f"Bearer {token}"})

    assert response.status_code == 401
    assert fake_agent.invoke_calls == 0
    assert fake_agent.astream_calls == 0


@pytest.mark.parametrize("post_request", [_post_sync, _post_stream], ids=["sync", "stream"])
def test_authenticated_chat_without_service_api_key_is_rejected_before_agent_call(
    client: TestClient, fake_agent: FakeAgent, post_request: PostRequest
) -> None:
    response = post_request(client, "1", {"Authorization": "Bearer valid-fan-one-token"})

    assert response.status_code == 401
    assert fake_agent.invoke_calls == 0
    assert fake_agent.astream_calls == 0


@pytest.mark.parametrize("post_request", [_post_sync, _post_stream], ids=["sync", "stream"])
def test_missing_idol_is_rejected_before_agent_call(
    client: TestClient, fake_agent: FakeAgent, fan_one_headers: dict[str, str], post_request: PostRequest
) -> None:
    response = post_request(client, "999", fan_one_headers)

    assert response.status_code == 404
    assert fake_agent.invoke_calls == 0
    assert fake_agent.astream_calls == 0


@pytest.mark.parametrize("content", ["", "   "], ids=["empty", "whitespace"])
@pytest.mark.parametrize("path", ["/idols/1/messages", "/idols/1/messages/stream"], ids=["sync", "stream"])
def test_empty_message_is_rejected_before_agent_call(
    client: TestClient, fake_agent: FakeAgent, fan_one_headers: dict[str, str], path: str, content: str
) -> None:
    response = client.post(path, headers=fan_one_headers, json={"content": content})

    assert response.status_code == 422
    assert fake_agent.invoke_calls == 0
    assert fake_agent.astream_calls == 0


def test_sync_chat_is_returned_and_saved_only_for_requesting_fan(
    client: TestClient, fan_one_headers: dict[str, str], fan_two_headers: dict[str, str]
) -> None:
    first_response = client.post("/idols/1/messages", headers=fan_one_headers, json={"content": "안녕"})
    second_response = client.post("/idols/1/messages", headers=fan_one_headers, json={"content": "오늘 기분 어때?"})

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert client.get("/idols/1/messages", headers=fan_one_headers).json() == [
        {"role": "user", "content": "안녕", "image_url": None},
        {"role": "assistant", "content": "안녕, 반가워!", "image_url": None},
        {"role": "user", "content": "오늘 기분 어때?", "image_url": None},
        {"role": "assistant", "content": "안녕, 반가워!", "image_url": None},
    ]
    assert client.get("/idols/1/messages", headers=fan_two_headers).json() == []


def test_get_messages_returns_empty_list_for_fan_without_conversation(
    client: TestClient, fan_one_headers: dict[str, str]
) -> None:
    response = client.get("/idols/1/messages", headers=fan_one_headers)

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize(
    ("headers", "idol_id", "status_code"),
    [
        (None, "1", 401),
        ({"Authorization": "Bearer valid-fan-one-token"}, "999", 404),
    ],
    ids=["unauthenticated", "missing-idol"],
)
def test_get_messages_rejects_unauthenticated_or_missing_idol(
    client: TestClient, headers: dict[str, str] | None, idol_id: str, status_code: int
) -> None:
    response = client.get(f"/idols/{idol_id}/messages", headers=headers)

    assert response.status_code == status_code


def test_streaming_greeting_sends_tokens_then_done_and_saves_turn(
    client: TestClient, fan_one_headers: dict[str, str]
) -> None:
    response = client.post("/idols/1/messages/stream", headers=fan_one_headers, json={"content": "안녕"})
    events = read_sse_events(response.text)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert [event for event, _ in events] == ["token", "token", "done"]
    assert "".join(payload["text"] for event, payload in events if event == "token") == "안녕, 반가워!"
    assert events[-1] == ("done", {"image_url": None})
    assert client.get("/idols/1/messages", headers=fan_one_headers).json() == [
        {"role": "user", "content": "안녕", "image_url": None},
        {"role": "assistant", "content": "안녕, 반가워!", "image_url": None},
    ]


@pytest.mark.parametrize("photo_url", ["/photos/test.png", None], ids=["success", "failure"])
def test_streaming_photo_sends_progress_in_order_and_reports_photo_result(
    client: TestClient,
    fake_agent: FakeAgent,
    fan_one_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    photo_url: str | None,
) -> None:
    import asyncio

    fake_agent.photo_statuses = True
    fake_agent.photo_url = photo_url
    original_sleep = asyncio.sleep

    async def quick_sleep(seconds: float) -> None:
        if seconds >= 10:
            await asyncio.Event().wait()
        else:
            await original_sleep(0)

    monkeypatch.setattr(
        chat_service,
        "PHOTO_STEPS",
        (
            (0, "사진 찍을 만한 장소를 찾고 있습니다"),
            (0, "포즈를 취하고 있습니다"),
            (0, "사진을 찍고 있습니다"),
            (0, "마음에 드는 사진을 고르고 있습니다"),
        ),
    )
    monkeypatch.setattr(chat_service.asyncio, "sleep", quick_sleep)
    monkeypatch.setattr(chat_service.random, "uniform", lambda *_args: 10.0)

    response = client.post("/idols/1/messages/stream", headers=fan_one_headers, json={"content": "사진 부탁해"})
    events = read_sse_events(response.text)

    assert response.status_code == 200
    assert [payload["text"] for event, payload in events if event == "status"] == [
        "사진 찍을 만한 장소를 찾고 있습니다",
        "포즈를 취하고 있습니다",
        "사진을 찍고 있습니다",
        "마음에 드는 사진을 고르고 있습니다",
    ]
    assert events[-1] == ("done", {"image_url": photo_url})
    assert client.get("/idols/1/messages", headers=fan_one_headers).json() == [
        {"role": "user", "content": "사진 부탁해", "image_url": None},
        {"role": "assistant", "content": "안녕, 반가워!", "image_url": photo_url},
    ]


def test_sync_model_failure_returns_503_without_saving_turn(
    client: TestClient, fake_agent: FakeAgent, fan_one_headers: dict[str, str]
) -> None:
    fake_agent.invoke_error = True

    response = client.post("/idols/1/messages", headers=fan_one_headers, json={"content": "안녕"})

    assert response.status_code == 503
    assert client.get("/idols/1/messages", headers=fan_one_headers).json() == []


def test_stream_model_failure_finishes_without_saving_turn(
    client: TestClient, fake_agent: FakeAgent, fan_one_headers: dict[str, str]
) -> None:
    fake_agent.stream_error = True

    response = client.post("/idols/1/messages/stream", headers=fan_one_headers, json={"content": "안녕"})
    events = read_sse_events(response.text)

    assert response.status_code == 200
    assert events == [("done", {"image_url": None})]
    assert client.get("/idols/1/messages", headers=fan_one_headers).json() == []


def read_sse_events(body: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    for block in body.strip().split("\n\n"):
        fields = dict(line.split(": ", maxsplit=1) for line in block.splitlines() if ": " in line)
        if "event" in fields and "data" in fields:
            import json

            events.append((fields["event"], json.loads(fields["data"])))
    return events
