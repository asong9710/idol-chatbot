import json
from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langchain.messages import AIMessage
from langchain.tools import ToolRuntime

from app.agents import photos as photo_generation
from app.agents import tools as agent_tools
from app.agents.context import AgentContext
from app.core.config import Settings
from app.core.dependencies import get_settings
from app.db import database
from app.db.messages import all_messages, save_turn
from app.main import app as application
from tests.conftest import TEST_MANAGER_PASSWORD, FakeAgent

LEGACY_MANAGER_PASSWORD = "manager1234"


def test_manager_account_uses_new_password_after_database_reinitialization(client: TestClient) -> None:
    database.initialize_database(LEGACY_MANAGER_PASSWORD)
    database.initialize_database(TEST_MANAGER_PASSWORD)

    old_login = client.post("/auth/login", json={"username": "manager", "password": LEGACY_MANAGER_PASSWORD})
    new_login = client.post("/auth/login", json={"username": "manager", "password": TEST_MANAGER_PASSWORD})

    assert old_login.status_code == 401
    assert new_login.status_code == 200


def test_manager_schedule_without_service_api_key_is_rejected(client: TestClient) -> None:
    database.initialize_database(TEST_MANAGER_PASSWORD)
    login = client.post("/auth/login", json={"username": "manager", "password": TEST_MANAGER_PASSWORD})
    manager_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    connection = database.connect()
    try:
        count_before = connection.execute("SELECT count(*) FROM schedules").fetchone()[0]
    finally:
        connection.close()

    response = client.post(
        "/manager/schedules",
        headers=manager_headers,
        json={
            "idol_id": 1,
            "title": "키 없는 일정",
            "kind": "라이브 방송",
            "starts_at": "2037-04-22T21:00:00+09:00",
        },
    )

    connection = database.connect()
    try:
        count_after = connection.execute("SELECT count(*) FROM schedules").fetchone()[0]
    finally:
        connection.close()
    assert response.status_code == 401
    assert count_after == count_before


def test_member_and_messages_survive_database_reinitialization(test_db: Path) -> None:
    connection = database.connect()
    try:
        user_id = connection.execute("SELECT id FROM users WHERE username = 'fan_one'").fetchone()[0]
        save_turn(
            connection,
            user_id,
            1,
            "대화를 저장해 줘",
            "저장했어.",
            None,
            datetime.fromisoformat("2026-12-30T12:00:00+09:00"),
        )
    finally:
        connection.close()

    database.initialize_database(TEST_MANAGER_PASSWORD)

    connection = database.connect()
    try:
        member = connection.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
        messages = all_messages(connection, user_id, 1)
    finally:
        connection.close()
    assert member["username"] == "fan_one"
    assert messages == [
        {"role": "user", "content": "대화를 저장해 줘", "image_url": None},
        {"role": "assistant", "content": "저장했어.", "image_url": None},
    ]


def test_application_startup_initializes_database_before_loading_agents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "startup-idol.sqlite")
    application.dependency_overrides[get_settings] = lambda: Settings(
        upstage_api_key="test-upstage-key",
        manager_password=TEST_MANAGER_PASSWORD,
        service_api_key="test-service-api-key",
    )
    try:
        with TestClient(application):
            connection = database.connect()
            try:
                idols = connection.execute("SELECT count(*) FROM idols").fetchone()[0]
            finally:
                connection.close()
    finally:
        application.dependency_overrides.clear()

    assert idols > 0


def test_photo_request_without_codex_returns_a_chat_answer(
    client: TestClient,
    fake_agent: FakeAgent,
    fan_one_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(photo_generation.shutil, "which", lambda _name: None)

    def invoke_with_photo(_state: dict, *, context: AgentContext) -> dict[str, list[AIMessage]]:
        runtime = ToolRuntime(
            state={},
            context=context,
            config={},
            stream_writer=lambda _data: None,
            tool_call_id="test-photo-call",
            store=None,
        )
        tool_result = agent_tools.send_photo.func("달빛 라디오 부스에서 웃는 모습", runtime)
        assert json.loads(tool_result)["ok"] is False
        fake_agent.invoke_calls += 1
        return {"messages": [AIMessage(content="사진은 만들지 못했지만 여기서 이야기 나눌 수 있어.")]}

    monkeypatch.setattr(fake_agent, "invoke", invoke_with_photo)
    response = client.post(
        "/idols/1/messages",
        headers=fan_one_headers,
        json={"content": "사진 부탁해"},
    )

    assert response.status_code == 200
    assert response.json() == {"reply": "사진은 만들지 못했지만 여기서 이야기 나눌 수 있어.", "image_url": None}
    assert client.get("/idols/1/messages", headers=fan_one_headers).json() == [
        {"role": "user", "content": "사진 부탁해", "image_url": None},
        {"role": "assistant", "content": "사진은 만들지 못했지만 여기서 이야기 나눌 수 있어.", "image_url": None},
    ]
