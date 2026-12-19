from contextlib import asynccontextmanager
from pathlib import Path
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from core.config import settings
from core.database import init_db
from core.logger import get_logger
from core.router_registry import register_all_routes
from services.power_service import power_service

logger = get_logger("main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    ok, msg = power_service.enable_conservation_mode()
    logger.info("Core-VPS startup Conservation Mode check: %s (%s)", ok, msg)
    yield


app = FastAPI(title="Universal Personal VPS Core (Core-VPS)", version=settings.VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

REGISTERED_ROUTES = register_all_routes(app)


@app.get("/")
def root():
    return {
        "success": True,
        "data": {
            "service": "core-vps",
            "version": settings.VERSION,
            "registered_routes": REGISTERED_ROUTES,
            "dashboard_url": f"http://{settings.HOST}:{settings.PORT}/dashboard",
        },
        "message": f"Universal Personal VPS Core running (v{settings.VERSION})",
    }


@app.get("/dashboard")
def dashboard():
    index_path = Path(settings.DASHBOARD_DIR) / "index.html"
    if index_path.is_file():
        return FileResponse(str(index_path), media_type="text/html")
    return HTMLResponse("<h1>Core-VPS Dashboard not found</h1>", status_code=404)


if __name__ == "__main__":
    uvicorn.run("main:app", host=settings.HOST, port=settings.PORT, reload=False)
