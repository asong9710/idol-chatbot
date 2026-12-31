import hmac
import sqlite3
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Path, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.agents.factory import AgentGraph, build_agents
from app.core.config import Settings
from app.core.security import hash_access_token
from app.db.auth import get_user_by_access_token
from app.db.database import connect, initialize_database
from app.db.idols import get_idol, list_idols


def get_db() -> Iterator[sqlite3.Connection]:
    connection = connect()
    try:
        yield connection
    finally:
        connection.close()


bearer_scheme = HTTPBearer(auto_error=False)
Db = Annotated[sqlite3.Connection, Depends(get_db)]


def get_current_user(
    connection: Db,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> dict:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="인증이 필요합니다",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user = get_user_by_access_token(connection, hash_access_token(credentials.credentials))
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="토큰이 유효하지 않습니다",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


CurrentUser = Annotated[dict, Depends(get_current_user)]


def get_existing_idol(connection: Db, idol_id: Annotated[int, Path(ge=1)]) -> dict:
    """아이돌을 찾아 돌려줍니다. 없으면 404 입니다.

    SSE 라우트는 이벤트를 보내기 시작하면 상태 코드를 바꿀 수 없으므로,
    라우트 본문보다 먼저 도는 의존성에서 확인합니다.
    """
    idol = get_idol(connection, idol_id)
    if idol is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="아이돌을 찾을 수 없습니다")
    return idol


ExistingIdol = Annotated[dict, Depends(get_existing_idol)]


def require_manager(user: CurrentUser) -> None:
    if user["role"] != "manager":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="매니저 권한이 필요합니다")


def get_settings() -> Settings:
    return Settings(**{})


SettingsDep = Annotated[Settings, Depends(get_settings, scope="lifespan")]


def require_service_api_key(
    settings: SettingsDep,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> None:
    expected = settings.service_api_key
    if expected is None or x_api_key is None or not hmac.compare_digest(x_api_key, expected.get_secret_value()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="서비스 API 키가 필요합니다")


def get_agent_registry(settings: SettingsDep) -> dict[int, AgentGraph]:
    initialize_database(settings.manager_password.get_secret_value())
    connection = connect()
    try:
        profiles = [get_idol(connection, item["id"]) for item in list_idols(connection)]
    finally:
        connection.close()
    return build_agents(settings, [profile for profile in profiles if profile is not None])


AgentRegistry = Annotated[dict[int, AgentGraph], Depends(get_agent_registry, scope="lifespan")]
