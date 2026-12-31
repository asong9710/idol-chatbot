import logging
import os
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api.auth import router as auth_router
from app.api.chat import router as chat_router
from app.api.idols import router as idols_router
from app.api.manager import router as manager_router
from app.api.memos import router as memos_router
from app.api.schedules import router as schedules_router
from app.db.database import BASE_DIR, PERSISTENT_DIR

logging.basicConfig(level=logging.INFO)


PERSISTENT_DIR.mkdir(parents=True, exist_ok=True)
app = FastAPI(title="버추얼 아이돌 API")
app.include_router(idols_router)
app.include_router(schedules_router)
app.include_router(auth_router)
app.include_router(memos_router)
app.include_router(manager_router)
app.include_router(chat_router)
app.mount("/profiles", StaticFiles(directory=Path(BASE_DIR / "data" / "profiles")), name="profiles")
photos_dir = PERSISTENT_DIR / "photos"
photos_dir.mkdir(parents=True, exist_ok=True)
app.mount("/photos", StaticFiles(directory=photos_dir), name="photos")


@app.get("/health", tags=["상태"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/version", tags=["상태"])
def version() -> dict[str, str]:
    return {"git_sha": os.environ.get("GIT_SHA", "unknown"), "deployed_at": os.environ.get("DEPLOYED_AT", "unknown")}
