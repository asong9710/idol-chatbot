import asyncio
import sqlite3
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain.messages import AIMessage, AIMessageChunk

from app.agents import tools as agent_tools
from app.agents.context import AgentContext
from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.manager import router as manager_router
from app.core.config import Settings
from app.core.dependencies import get_agent_registry, get_db, get_settings
from app.core.security import hash_access_token
from app.db import database
from app.db import photos as photos_db
from app.services import chat as chat_service

TEST_SERVICE_API_KEY = "test-service-api-key"
TEST_MANAGER_PASSWORD = "test-manager-password"


@dataclass
class FakeAgent:
    reply: str = "안녕, 반가워!"
    stream_parts: tuple[str, ...] = ("안녕, ", "반가워!")
    invoke_error: bool = False
    stream_error: bool = False
    photo_url: str | None = None
    photo_statuses: bool = False
    invoke_calls: int = 0
    astream_calls: int = 0

    def invoke(self, *_args: Any, **_kwargs: Any) -> dict[str, list[AIMessage]]:
        self.invoke_calls += 1
        if self.invoke_error:
            raise RuntimeError("모델 호출 실패")
        return {"messages": [AIMessage(content=self.reply)]}

    async def astream(self, *_args: Any, **kwargs: Any) -> AsyncIterator[tuple[str, Any]]:
        self.astream_calls += 1
        if self.stream_error:
            raise RuntimeError("스트림 모델 호출 실패")
        context: AgentContext = kwargs["context"]
        context.photo_url = self.photo_url
        if self.photo_statuses:
            yield "updates", {"model": {"messages": [SimpleNamespace(tool_calls=[{"name": "send_photo"}])]}}
            for _ in range(12):
                await _sleep_zero()
            yield "updates", {"tools": {}}
        for part in self.stream_parts:
            yield "messages", (AIMessageChunk(content=part), {"langgraph_node": "model"})


async def _sleep_zero() -> None:
    await asyncio.sleep(0)


@pytest.fixture
def fake_agent() -> FakeAgent:
    return FakeAgent()


@pytest.fixture(autouse=True)
def fixed_application_time(monkeypatch: pytest.MonkeyPatch) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return cls(2026, 12, 30, 12, 0, tzinfo=tz)

    monkeypatch.setattr(chat_service, "datetime", FixedDateTime)
    monkeypatch.setattr(agent_tools, "datetime", FixedDateTime)
    monkeypatch.setattr(photos_db, "datetime", FixedDateTime)


@pytest.fixture
def test_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "test-idol.sqlite"
    monkeypatch.setattr(database, "DB_PATH", db_path)
    database.initialize_database()
    connection = database.connect()
    try:
        for username, nickname in (("fan_one", "별빛팬"), ("fan_two", "달빛팬")):
            connection.execute(
                "INSERT INTO users (username, password_hash, nickname, role) VALUES (?, ?, ?, 'fan')",
                (username, "unused-in-chat-tests", nickname),
            )
        fan_one_id = connection.execute("SELECT id FROM users WHERE username = 'fan_one'").fetchone()[0]
        fan_two_id = connection.execute("SELECT id FROM users WHERE username = 'fan_two'").fetchone()[0]
        connection.executemany(
            "INSERT INTO access_tokens (token_hash, user_id, revoked_at) VALUES (?, ?, ?)",
            (
                (hash_access_token("valid-fan-one-token"), fan_one_id, None),
                (hash_access_token("valid-fan-two-token"), fan_two_id, None),
                (hash_access_token("revoked-fan-token"), fan_one_id, "2026-01-01T00:00:00+09:00"),
            ),
        )
        connection.commit()
    finally:
        connection.close()
    return db_path


@pytest.fixture
def client(test_db: Path, fake_agent: FakeAgent) -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(manager_router)
    app.include_router(chat_router)

    def override_db() -> Iterator[sqlite3.Connection]:
        connection = database.connect()
        try:
            yield connection
        finally:
            connection.close()

    def override_agent_registry() -> dict[int, FakeAgent]:
        return {idol_id: fake_agent for idol_id in (1, 4)}

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_agent_registry] = override_agent_registry
    app.dependency_overrides[get_settings] = lambda: Settings(
        upstage_api_key="test-upstage-key",
        manager_password=TEST_MANAGER_PASSWORD,
        service_api_key=TEST_SERVICE_API_KEY,
    )
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def fan_one_headers() -> dict[str, str]:
    return {"Authorization": "Bearer valid-fan-one-token", "X-API-Key": TEST_SERVICE_API_KEY}


@pytest.fixture
def fan_two_headers() -> dict[str, str]:
    return {"Authorization": "Bearer valid-fan-two-token", "X-API-Key": TEST_SERVICE_API_KEY}
