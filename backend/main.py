import sqlite3
from contextlib import asynccontextmanager
from mimetypes import add_type
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .api import chat, logs, plans, profile
from .config import load_environment
from .db import HomeFitDB, RecordConflict, RecordNotFound


FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


def create_app(db: HomeFitDB | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        load_environment()
        app.state.db = db if db is not None else HomeFitDB()
        app.state.db.initialize()
        app.state.course_previews = {}
        app.state.course_preview_lock = Lock()
        yield

    application = FastAPI(title="HomeFit AI", version="0.1.0", lifespan=lifespan)
    application.include_router(chat.router)
    application.include_router(plans.router)
    application.include_router(profile.router)
    application.include_router(logs.router)
    # Windows registry entries can map .js to text/plain, which blocks browser modules.
    add_type("text/javascript", ".js")
    application.mount("/static", StaticFiles(directory=FRONTEND), name="static")

    @application.get("/", include_in_schema=False)
    def index():
        return FileResponse(FRONTEND / "index.html")

    @application.exception_handler(RecordNotFound)
    async def not_found(_request: Request, error: RecordNotFound):
        return JSONResponse(status_code=404, content={"detail": str(error), "code": "NOT_FOUND"})

    @application.exception_handler(RecordConflict)
    async def conflict(_request: Request, error: RecordConflict):
        return JSONResponse(status_code=409, content={"detail": str(error), "code": "CONFLICT"})

    @application.exception_handler(RequestValidationError)
    async def request_invalid(_request: Request, error: RequestValidationError):
        fields = [".".join(str(part) for part in item["loc"]) for item in error.errors()]
        return JSONResponse(
            status_code=422,
            content={"detail": "입력값을 확인해 주세요.", "code": "INVALID_INPUT", "fields": fields},
        )

    @application.exception_handler(ValueError)
    async def invalid_value(_request: Request, _error: ValueError):
        return JSONResponse(status_code=422, content={"detail": "입력값을 확인해 주세요.", "code": "INVALID_INPUT"})

    @application.exception_handler(sqlite3.Error)
    async def database_error(_request: Request, _error: sqlite3.Error):
        return JSONResponse(
            status_code=503, content={"detail": "일정과 대화를 저장하는 데이터베이스를 확인해 주세요."}
        )

    return application


app = create_app()
