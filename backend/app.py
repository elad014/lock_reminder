from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

APP_DIR = Path(__file__).resolve().parent
INDEX_PATH = APP_DIR / "static" / "index.html"
LOGIN_PATH = APP_DIR / "static" / "login.html"
DOORS_IMAGE_PATH = APP_DIR / "images.png"
SESSION_COOKIE = "site_session"
SESSION_TTL_SECONDS = 60 * 60 * 24 * 7
CHALLENGE_TTL_SECONDS = 300
CHALLENGE_PREFIX = b"challenge:"
PUBLIC_PATHS = {"/login", "/health"}
FALLBACK_LATITUDE = 32.0841
FALLBACK_LONGITUDE = 34.8878
FALLBACK_PLACE = "Petah Tikva"
STATUS_POLL_SECONDS = 30

load_dotenv(APP_DIR / ".env")
logger = logging.getLogger(__name__)

app = FastAPI(title="Lock reminder", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
PASSWORD_HASH = hashlib.sha256(os.environ.pop("SITE_PASSWORD", "").encode("utf-8")).digest()
SESSION_FERNET = Fernet(
    base64.urlsafe_b64encode(hashlib.sha256(os.environ.get("SESSION_SECRET", "").encode("utf-8")).digest())
)


@dataclass
class Place:
    name: str
    latitude: float
    longitude: float


@dataclass
class PageSnapshot:
    mode: str
    unix_time: int
    timezone_name: str
    place: Place | None
    temp: int | None


class PageController:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._mode = "idle"
        self._temp: int | None = None
        self._place: Place | None = None
        self._listeners: list[asyncio.Queue[str]] = []

    def add_listener(self, queue: asyncio.Queue[str]) -> None:
        with self._lock:
            self._listeners.append(queue)

    def remove_listener(self, queue: asyncio.Queue[str]) -> None:
        with self._lock:
            if queue in self._listeners:
                self._listeners.remove(queue)

    def apply_database_row(self, raw_status: str | None, temp: int | None) -> None:
        mode = mode_for_status(raw_status)
        with self._lock:
            mode_changed = self._mode != mode
            temp_changed = self._temp != temp
            self._mode = mode
            self._temp = temp
        if mode_changed:
            logger.info("Page mode set to %s", mode)
        if temp_changed:
            logger.info("Page temp set to %s", temp)
        if mode_changed or temp_changed:
            self.publish()

    def remember_temp(self, temp: int) -> None:
        with self._lock:
            changed = self._temp != temp
            self._temp = temp
        if changed:
            logger.info("Page temp set to %s", temp)
            self.publish()

    def publish(self) -> None:
        payload = json.dumps(snapshot_payload(self.snapshot()))
        with self._lock:
            listeners = list(self._listeners)
        for queue in listeners:
            queue.put_nowait(payload)

    def snapshot(self) -> PageSnapshot:
        now = clock_now()
        with self._lock:
            mode = self._mode
            temp = self._temp
        place = self._current_place() if mode == "automate" else None
        return PageSnapshot(
            mode=mode,
            unix_time=int(now.timestamp()),
            timezone_name=clock_zone_name(),
            place=place,
            temp=temp,
        )

    def _current_place(self) -> Place:
        with self._lock:
            if self._place is not None:
                return self._place
        place = load_place()
        with self._lock:
            self._place = place
        return place


controller = PageController()
used_challenges: dict[str, float] = {}
used_challenges_lock = threading.Lock()


def require_configured_secrets() -> None:
    empty_hash = hashlib.sha256(b"").digest()
    if PASSWORD_HASH == empty_hash:
        raise RuntimeError("Set SITE_PASSWORD in the env file before starting.")
    if not os.environ.get("SESSION_SECRET", "").strip():
        raise RuntimeError("Set SESSION_SECRET in the env file before starting.")
    database_url()


def issue_login_challenge() -> str:
    return SESSION_FERNET.encrypt(CHALLENGE_PREFIX + secrets.token_bytes(16)).decode("ascii")


def challenge_is_valid(challenge: str) -> bool:
    try:
        payload = SESSION_FERNET.decrypt(challenge.encode("ascii"), ttl=CHALLENGE_TTL_SECONDS)
    except (InvalidToken, ValueError, UnicodeError):
        return False
    return payload.startswith(CHALLENGE_PREFIX)


def consume_challenge(challenge: str) -> bool:
    now = time.monotonic()
    with used_challenges_lock:
        for key, expires_at in list(used_challenges.items()):
            if expires_at <= now:
                del used_challenges[key]
        if challenge in used_challenges:
            return False
        used_challenges[challenge] = now + CHALLENGE_TTL_SECONDS
    return True


def proof_matches(challenge: str, proof: str) -> bool:
    expected = hmac.new(PASSWORD_HASH, challenge.encode("ascii"), hashlib.sha256).hexdigest()
    return secrets.compare_digest(expected.encode("ascii"), proof.strip().lower().encode("utf-8"))


def issue_session_token() -> str:
    return SESSION_FERNET.encrypt(b"ok").decode("ascii")


def session_is_valid(token: str) -> bool:
    try:
        payload = SESSION_FERNET.decrypt(token.encode("ascii"), ttl=SESSION_TTL_SECONDS)
    except (InvalidToken, ValueError, UnicodeError):
        return False
    return payload == b"ok"


def cookie_is_secure(request: Request) -> bool:
    forced = os.environ.get("COOKIE_SECURE", "").strip().lower()
    if forced in {"1", "true", "yes"}:
        return True
    if forced in {"0", "false", "no"}:
        return False
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    return request.url.scheme == "https" or forwarded == "https"


def session_request(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE, "")
    return bool(token) and session_is_valid(token)


def login_markup(failed: bool) -> str:
    page = LOGIN_PATH.read_text(encoding="utf-8")
    message = "Wrong password." if failed else ""
    return page.replace("<!-- message -->", message).replace("__CHALLENGE__", issue_login_challenge())


def clock_zone_name() -> str:
    return os.environ.get("CLOCK_TIMEZONE", "Asia/Jerusalem").strip() or "Asia/Jerusalem"


def clock_now() -> datetime:
    try:
        return datetime.now(ZoneInfo(clock_zone_name()))
    except ZoneInfoNotFoundError:
        return datetime.now()


def load_place() -> Place:
    configured = place_from_env()
    if configured is not None:
        return configured
    return Place(FALLBACK_PLACE, FALLBACK_LATITUDE, FALLBACK_LONGITUDE)


def place_from_env() -> Place | None:
    latitude_text = os.environ.get("WEATHER_LATITUDE", "").strip()
    longitude_text = os.environ.get("WEATHER_LONGITUDE", "").strip()
    if not latitude_text or not longitude_text:
        return None
    try:
        latitude = float(latitude_text)
        longitude = float(longitude_text)
    except ValueError:
        return None
    place_name = os.environ.get("WEATHER_PLACE", "").strip() or FALLBACK_PLACE
    return Place(place_name, latitude, longitude)


def database_url() -> str:
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("Set DATABASE_URL in the env file before starting.")
    return url


def mode_for_status(raw_value: str | None) -> str:
    if raw_value is None:
        return "idle"
    command = raw_value.strip().lower()
    if command == "automate":
        return "automate"
    if command == "mellon":
        return "mellon"
    return "idle"


def database_temp(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        return None
    if number != number or number in {float("inf"), float("-inf")}:
        return None
    return int(round(number))


def read_database_row() -> tuple[str | None, int | None]:
    with psycopg.connect(database_url(), connect_timeout=10) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT status, temp FROM state LIMIT 1")
            row = cursor.fetchone()
    if row is None:
        return None, None
    status = row[0] if isinstance(row[0], str) else None
    return status, database_temp(row[1])


def set_click_flag() -> bool:
    with psycopg.connect(database_url(), connect_timeout=10) as connection:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE state SET click = 1 WHERE ctid = (SELECT ctid FROM state LIMIT 1)")
            return cursor.rowcount == 1


def temp_from_payload(payload: Any) -> int:
    if not isinstance(payload, dict):
        raise ValueError("temp")
    value = payload.get("temp")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("temp")
    number = float(value)
    if number != number or number in {float("inf"), float("-inf")}:
        raise ValueError("temp")
    return int(round(number))


def set_state_temp(temp: int) -> bool:
    with psycopg.connect(database_url(), connect_timeout=10) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE state SET temp = %s WHERE ctid = (SELECT ctid FROM state LIMIT 1)",
                (temp,),
            )
            return cursor.rowcount == 1


async def refresh_page_from_database() -> None:
    try:
        status, temp = await asyncio.to_thread(read_database_row)
    except (psycopg.Error, OSError) as error:
        logger.warning("Could not read the status: %s", error)
        return
    controller.apply_database_row(status, temp)


async def watch_database_status(stop: asyncio.Event) -> None:
    while not stop.is_set():
        await refresh_page_from_database()
        try:
            await asyncio.wait_for(stop.wait(), STATUS_POLL_SECONDS)
        except TimeoutError:
            continue


@asynccontextmanager
async def app_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    stop = asyncio.Event()
    watcher = asyncio.create_task(watch_database_status(stop))
    try:
        yield
    finally:
        stop.set()
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher


app.router.lifespan_context = app_lifespan


def snapshot_payload(snapshot: PageSnapshot) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "mode": snapshot.mode,
        "unix": snapshot.unix_time,
        "timezone": snapshot.timezone_name,
        "temp": snapshot.temp,
    }
    if snapshot.place is not None:
        payload["place"] = {
            "name": snapshot.place.name,
            "latitude": snapshot.place.latitude,
            "longitude": snapshot.place.longitude,
        }
    return payload


@app.get("/health")
def health() -> dict[str, bool]:
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
def login_page() -> HTMLResponse:
    return HTMLResponse(login_markup(False))


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request) -> Response:
    raw_body = (await request.body()).decode("utf-8")
    fields = parse_qs(raw_body)
    challenge = fields.get("challenge", [""])[0]
    proof = fields.get("proof", [""])[0]
    if not challenge_is_valid(challenge) or not consume_challenge(challenge) or not proof_matches(challenge, proof):
        return HTMLResponse(login_markup(True), status_code=401)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        issue_session_token(),
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=cookie_is_secure(request),
        samesite="lax",
        path="/",
    )
    return response


@app.get("/")
async def main_page() -> HTMLResponse:
    await refresh_page_from_database()
    page = INDEX_PATH.read_text(encoding="utf-8")
    payload = json.dumps(snapshot_payload(controller.snapshot())).replace("<", "\\u003c")
    return HTMLResponse(page.replace("/*STATE*/null", payload))


@app.post("/click")
async def mark_click() -> JSONResponse:
    try:
        updated = await asyncio.to_thread(set_click_flag)
    except (psycopg.Error, OSError):
        logger.warning("Could not set click")
        raise HTTPException(status_code=503, detail="Could not set click") from None
    if not updated:
        raise HTTPException(status_code=404, detail="No state row")
    return JSONResponse({"click": 1})


@app.post("/temp")
async def update_temp(request: Request) -> JSONResponse:
    try:
        payload = json.loads((await request.body()).decode("utf-8"))
        temp = temp_from_payload(payload)
    except (json.JSONDecodeError, UnicodeError, ValueError):
        raise HTTPException(status_code=400, detail="temp must be a number") from None
    try:
        updated = await asyncio.to_thread(set_state_temp, temp)
    except (psycopg.Error, OSError):
        logger.warning("Could not set temp")
        raise HTTPException(status_code=503, detail="Could not set temp") from None
    if not updated:
        raise HTTPException(status_code=404, detail="No state row")
    controller.remember_temp(temp)
    return JSONResponse({"temp": temp})


@app.get("/state")
async def page_state() -> JSONResponse:
    await refresh_page_from_database()
    return JSONResponse(snapshot_payload(controller.snapshot()))


@app.get("/updates")
async def page_updates(request: Request) -> StreamingResponse:
    queue: asyncio.Queue[str] = asyncio.Queue()
    controller.add_listener(queue)

    async def events() -> AsyncIterator[str]:
        try:
            yield "retry: 600000\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=60)
                except TimeoutError:
                    continue
                yield "data: " + payload + "\n\n"
        finally:
            controller.remove_listener(queue)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/media/doors")
def doors_image() -> FileResponse:
    if not DOORS_IMAGE_PATH.is_file():
        raise HTTPException(status_code=404, detail="Image is missing")
    media_type = "image/png" if DOORS_IMAGE_PATH.suffix.lower() == ".png" else "image/jpeg"
    return FileResponse(DOORS_IMAGE_PATH, media_type=media_type)


@app.middleware("http")
async def require_password(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    if request.url.path in PUBLIC_PATHS or (request.method == "POST" and request.url.path == "/temp"):
        return await call_next(request)
    if session_request(request):
        return await call_next(request)
    if request.method == "GET" and request.url.path == "/":
        return RedirectResponse("/login", status_code=303)
    return JSONResponse({"detail": "Unauthorized"}, status_code=401)


require_configured_secrets()
