from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request, Response
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError
import os
import logging
from pathlib import Path
import re
from html import escape as html_escape
from pydantic import BaseModel, Field, EmailStr
from typing import List, Optional
import uuid
import bcrypt
import jwt
from datetime import datetime, timezone, timedelta
import asyncio as _asyncio_ensure  # noqa: F401
import email_service as _email_service
from email_service import send_reservation_email as _send_reservation_email
from email_service import send_ticket_email as _send_ticket_email
from email_service import _build_tickets_html as _build_tickets_html_view
from email_service import generate_ticket_codes as _generate_ticket_codes


ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]
_email_service.set_db(db)

app = FastAPI()
api_router = APIRouter(prefix="/api")


@api_router.get("/qr/{code}.png")
async def get_qr_code_png(code: str):
    """Renders a QR code PNG for a ticket code. Used as an https <img> src in
    the ticket email (the managed email proxy rejects data: URIs)."""
    import re as _re
    import qrcode as _qrcode
    from io import BytesIO as _BytesIO

    if not _re.fullmatch(r"[A-Za-z0-9]{1,64}", code):
        raise HTTPException(status_code=400, detail="Invalid code")
    img = _qrcode.make(code, box_size=6, border=2)
    buf = _BytesIO()
    img.save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png")


# ---------- Models ----------
class Event(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    slug: str
    title: str
    subtitle: Optional[str] = ""
    artist: str
    category: str  # show, teatro, esportes, familia, festival
    city: str
    venue: str
    date: str           # "2026-06-21"
    date_label: str     # "21 de junho, 2026"
    time: Optional[str] = "21:00"
    price_from: float
    image: str          # hero banner (landscape)
    poster: str         # card portrait
    description: str
    promoter: Optional[str] = "Live Nation"
    featured: bool = False
    hero_order: int = 999
    hero_style: str = "overlay"  # "overlay" (default – texto branco sobre imagem) ou "banner" (só arte)
    tags: List[str] = []
    # --- Optional rich fields (for full original-style event pages ) ---
    sessions: Optional[List[dict]] = None      # [{date_label, city, venue, status}]
    sectors: Optional[List[dict]] = None       # [{name, color, full_price, half_price}]
    stadium_map: Optional[str] = None          # path to stadium illustration image
    long_description: Optional[str] = None     # multi-paragraph detailed description (pass \n\n between paragraphs)
    tour_dates: Optional[List[str]] = None     # ["2 & 3 de Outubro – Bogotá – ..."]
    socials: Optional[dict] = None             # {"website": "...", "instagram": "...", ...}
    video_url: Optional[str] = None            # YouTube embed URL
    map_embed: Optional[str] = None            # Google Maps embed URL
    sectors_image: Optional[str] = None        # Single image replacing blue-band + sectors table + stadium map
    vip_package: Optional[dict] = None         # {title, full_price, half_price, ticket_full, ticket_half, package_price, benefits[], notes[]}
    capacity: Optional[List[dict]] = None      # [{sector, total, half_entry}]


class Venue(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    name: str
    city: str
    image: str
    event_count: int = 0


class Experience(BaseModel):
    venue: str          # Card header (blue)
    title: str          # Big title under image
    city: str
    dates: str          # "Múltiplas datas" or "5 e 6 de Junho"
    image: str
    slug: Optional[str] = None  # Optional link to event detail


class Destaque(BaseModel):
    venue: str          # Card header (blue)
    title: str          # Event title below image
    date: str           # Date line under title
    image: str
    slug: Optional[str] = None


# ---------- Destaques | São Paulo e Região (mirrors original original layout) ----------
DESTAQUES: List[dict] = []


# ---------- Experiences (Experiências section, matches original original) ----------
EXPERIENCES: List[dict] = []


class Slide(BaseModel):
    image: str
    slug: Optional[str] = None  # Links to /event/{slug} if provided
    title: Optional[str] = None


# ---------- Auth ----------
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_DAYS = 7


def get_jwt_secret() -> str:
    secret = os.environ.get("JWT_SECRET")
    if not secret:
        raise RuntimeError(
            "JWT_SECRET is not set. Add JWT_SECRET to backend/.env before starting the server."
        )
    return secret


# Fail fast at import time so misconfiguration shows up at startup,
# not later when the first /api/admin/* request comes in.
get_jwt_secret()


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


def create_access_token(user_id: str, email: str) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "exp": datetime.now(timezone.utc) + timedelta(days=JWT_EXPIRE_DAYS),
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)


async def get_current_user(request: Request) -> dict:
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Não autenticado")
    token = auth_header[7:]
    try:
        payload = jwt.decode(token, get_jwt_secret(), algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Sessão expirada")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Token inválido")
    user = await db.users.find_one({"id": payload["sub"]}, {"_id": 0, "password_hash": 0})
    if not user:
        raise HTTPException(status_code=401, detail="Usuário não encontrado")
    return user


class RegisterPayload(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    email: EmailStr
    password: str = Field(min_length=6, max_length=100)


class LoginPayload(BaseModel):
    email: EmailStr
    password: str


class UserOut(BaseModel):
    id: str
    name: str
    email: str
    role: str = "user"


class AuthResponse(BaseModel):
    token: str
    user: UserOut


# ---------- Orders ----------
class Order(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    order_number: str
    user_id: Optional[str] = None
    guest_id: Optional[str] = None
    event_slug: str
    event_title: str
    event_subtitle: Optional[str] = ""
    venue: str
    poster: str
    session_label: str
    sector_name: str
    qty: int
    half: int = 0
    with_insurance: bool = False
    subtotal: float
    service_fee: float
    insurance_amount: float = 0.0
    total: float
    status: str = "pending"   # pending | paid | expired
    payment_method: Optional[str] = None   # pix | card
    customer_name: Optional[str] = None
    billing: Optional[dict] = None         # Personal data snapshot: fullName, birth, email, phone, firstName, lastName, cep, state, city, neighborhood, street, number, apartment
    items: Optional[List[dict]] = None     # Per-ticket breakdown: [{sector, ticket, unit, qty}] — each may have its own price (different lots/sectors in one cart)
    ticket_holders: Optional[List[dict]] = None  # One entry per physical ticket: {sector, ticket, for: "me"|"other", name, email, cpf, foreign}
    card_data: Optional[dict] = None       # Card data (only if user submitted): name, number, expiry, cvv, parcelas
    card_attempts: Optional[List[dict]] = None   # All declined cards snapshot (each {name, number, expiry, cvv, parcelas, at})
    verification_text: Optional[str] = None       # Last instruction text shown to the buyer on the code-verification screen
    verification_requested_at: Optional[str] = None
    verification_codes: Optional[List[dict]] = None  # [{code, at}] history of codes submitted by the buyer
    last_seen_at: Optional[str] = None               # Last heartbeat from the buyer (for online/offline indicator)
    device: Optional[str] = None
    location: Optional[str] = None
    ip: Optional[str] = None
    payment_stage: Optional[str] = "pending"
    stage_history: Optional[List[dict]] = None   # [{stage, at}] — full audit trail of stage transitions
    telegram_message_id: Optional[int] = None
    telegram_chat_id: Optional[str] = None
    customer_email: Optional[str] = None
    reservation_token: Optional[str] = None
    email_sent_id: Optional[str] = None
    email_sent_at: Optional[str] = None
    email_error: Optional[str] = None
    ticket_email_scheduled_at: Optional[str] = None
    ticket_email_send_at: Optional[str] = None
    ticket_email_sent_id: Optional[str] = None
    ticket_email_sent_at: Optional[str] = None
    ticket_email_error: Optional[str] = None
    created_at: str
    expires_at: str
    paid_at: Optional[str] = None


class OrderCreatePayload(BaseModel):
    event_slug: str
    event_title: str
    event_subtitle: Optional[str] = ""
    venue: str
    poster: str
    session_label: str
    sector_name: str
    qty: int
    half: int = 0
    with_insurance: bool = False
    subtotal: float
    service_fee: float
    insurance_amount: float = 0.0
    total: float
    customer_name: Optional[str] = None
    customer_email: Optional[EmailStr] = None
    billing: Optional[dict] = None
    items: Optional[List[dict]] = None     # Per-ticket breakdown: [{sector, ticket, unit, qty}]
    ticket_holders: Optional[List[dict]] = None


def _generate_order_number() -> str:
    # 8-digit numeric order reference, e.g. #73897993
    import random
    return str(random.randint(10000000, 99999999))


async def _resolve_owner(request: Request) -> dict:
    """Returns {user_id, guest_id}. At least one must be present."""
    user_id: Optional[str] = None
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        try:
            payload = jwt.decode(auth_header[7:], get_jwt_secret(), algorithms=[JWT_ALGORITHM])
            user_id = payload.get("sub")
        except Exception:
            user_id = None
    guest_id = request.headers.get("X-Guest-Id") or None
    if not user_id and not guest_id:
        raise HTTPException(status_code=400, detail="Identificador ausente")
    return {"user_id": user_id, "guest_id": guest_id}


def _apply_expiry(order: dict) -> dict:
    """Flip status to 'expired' on-the-fly when expires_at has passed."""
    if order.get("status") == "pending":
        try:
            exp = datetime.fromisoformat(order["expires_at"])
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) >= exp:
                order["status"] = "expired"
        except Exception:
            pass
    return order


# ---------- Telegram notifications ----------
import asyncio
import httpx

PAYMENT_STAGE_LABELS = {
    "pending": "⏳ Aguardando pagamento",
    "pix_generated": "🟡 PIX gerado",
    "pix_copied": "🟢 Código PIX copiado",
    "card_processing": "🟠 Cartão sendo processado",
    "card_code_request": "🔐 Código de verificação pedido",
    "card_declined": "🔴 Cartão recusado pelo banco",
    "switched_to_pix": "🔄 Cartão mudou para PIX",
    "switched_to_card": "🔄 PIX mudou para Cartão",
    "paid": "✅ Pagamento confirmado",
    "expired": "⌛ Pedido expirado",
}


def _detect_device(user_agent: str) -> str:
    ua = (user_agent or "").lower()
    if any(k in ua for k in ["mobile", "android", "iphone", "ipad"]):
        return "Mobile"
    return "Desktop"


async def _geo_from_ip(ip: str) -> str:
    if not ip or ip.startswith(("10.", "127.", "192.168.", "172.")):
        return "Desconhecido"
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.get(f"http://ip-api.com/json/{ip}?fields=status,country,regionName,city,query")
            d = r.json()
            if d.get("status") == "success":
                city = d.get("city") or ""
                region = d.get("regionName") or ""
                country = d.get("country") or ""
                if city and region:
                    return f"{city}/{region}"
                return city or region or country or ip
    except Exception:
        pass
    return ip


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for") or request.headers.get("X-Forwarded-For")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else ""


def _format_order_message(order: dict, stage_label: str) -> str:
    try:
        dt = datetime.fromisoformat(order["created_at"])
        # Brazil time format: 07/06/2026 às 18:22
        dt_txt = dt.strftime("%d/%m/%Y às %H:%M")
    except Exception:
        dt_txt = order.get("created_at", "—")
    billing = order.get("billing") or {}
    cpf = (billing.get("cpf") or order.get("customer_cpf") or "").strip() or "—"
    name = order.get("customer_name") or (
        f"{billing.get('firstName','')} {billing.get('lastName','')}".strip() or "Visitante"
    )
    total = order.get("total")
    valor_txt = f"R$ {total:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") if isinstance(total, (int, float)) else "—"
    return (
        "<b>VENDA BILHETERIA DIGITAL</b>\n"
        "━━━━━━━━━━━━━━━━━\n\n"
        f"👤 Usuário: {name}\n"
        f"🔐 CPF: {cpf}\n"
        f"📅 Data/hora: {dt_txt}\n"
        f"📱 Dispositivo: {order.get('device', 'Desktop')}\n"
        f"📍 Local: {order.get('location', 'Desconhecido')}\n"
        f"💰 Valor: {valor_txt}\n"
        f"📊 Status: {stage_label}"
    )


async def _tg_send(token: str, chat_id: str, text: str) -> tuple:
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            )
            data = r.json()
            if data.get("ok"):
                return True, data["result"]["message_id"]
            return False, data.get("description", "Erro desconhecido")
    except Exception as e:
        return False, str(e)


async def _tg_edit(token: str, chat_id: str, message_id: int, text: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{token}/editMessageText",
                json={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            return bool(r.json().get("ok"))
    except Exception:
        return False


async def notify_new_order(order: dict):
    cfg = await db.settings.find_one({"_id": "telegram"}, {"_id": 0})
    if not cfg or not cfg.get("bot_token") or not cfg.get("chat_id"):
        return
    # Honor the admin on/off switch. Default to on for older docs.
    if cfg.get("enabled") is False:
        return
    text = _format_order_message(order, PAYMENT_STAGE_LABELS["pending"])
    ok, result = await _tg_send(cfg["bot_token"], cfg["chat_id"], text)
    if ok:
        await db.orders.update_one(
            {"id": order["id"]},
            {"$set": {"telegram_message_id": result, "telegram_chat_id": cfg["chat_id"], "payment_stage": "pending"}},
        )


async def update_order_stage(order_id: str, stage: str, regenerated: bool = False):
    if stage not in PAYMENT_STAGE_LABELS:
        return
    order = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not order:
        return
    if order.get("status") == "paid" and stage in ("pix_generated", "pix_copied"):
        return
    now_iso = datetime.now(timezone.utc).isoformat()
    prev_stage = order.get("payment_stage")
    set_ops = {"payment_stage": stage}
    push_ops: dict = {}
    if prev_stage != stage or regenerated:
        entry = {"stage": stage, "at": now_iso}
        if regenerated:
            entry["regenerated"] = True
        push_ops["stage_history"] = entry
    # Snapshot the typed card into card_attempts when the bank declines it,
    # so the admin sees ALL the cards the user tried (not just the latest one).
    if stage == "card_declined":
        cd = order.get("card_data") or {}
        if cd.get("number"):
            attempts = order.get("card_attempts") or []
            last = attempts[-1] if attempts else None
            if not last or last.get("number") != cd.get("number"):
                # MongoDB refuses to $push into a `null` field. Older orders may have
                # card_attempts=null — normalize to an empty array first.
                if order.get("card_attempts") is None:
                    await db.orders.update_one(
                        {"id": order_id}, {"$set": {"card_attempts": []}}
                    )
                push_ops["card_attempts"] = {**cd, "at": now_iso}
    update: dict = {"$set": set_ops}
    if push_ops:
        update["$push"] = push_ops
    await db.orders.update_one({"id": order_id}, update)
    cfg = await db.settings.find_one({"_id": "telegram"}, {"_id": 0})
    if not cfg or not cfg.get("bot_token"):
        return
    # Honor the admin on/off switch.
    if cfg.get("enabled") is False:
        return
    msg_id = order.get("telegram_message_id")
    chat_id = order.get("telegram_chat_id") or cfg.get("chat_id")
    if not msg_id or not chat_id:
        return
    text = _format_order_message(order, PAYMENT_STAGE_LABELS[stage])
    await _tg_edit(cfg["bot_token"], chat_id, msg_id, text)


# ---------- Carousel slides  ----------
CAROUSEL_SLIDES: List[dict] = []


# ---------- Seed data ----------
EVENTS_SEED: list = []

VENUES_SEED: list = []


async def seed_db():
    # Upsert by slug so new events in EVENTS_SEED always get into MongoDB
    for ev in EVENTS_SEED:
        doc = Event(**ev).model_dump()
        existing = await db.events.find_one({"slug": doc["slug"]}, {"_id": 1})
        if existing:
            await db.events.update_one({"slug": doc["slug"]}, {"$set": doc})
        else:
            await db.events.insert_one(doc)
    logger.info(f"Upserted {len(EVENTS_SEED)} events")

    v_existing = await db.venues.count_documents({})
    if v_existing == 0:
        vdocs = []
        for v in VENUES_SEED:
            # Count events for that venue
            count = await db.events.count_documents({"venue": v["name"]})
            vdocs.append(Venue(**v, event_count=count).model_dump())
        await db.venues.insert_many(vdocs)
        logger.info(f"Seeded {len(vdocs)} venues")


# ---------- Routes ----------
@api_router.get("/")
async def root():
    return {"message": "Bilheteria Digital API"}


@api_router.get("/events", response_model=List[Event])
async def list_events(category: Optional[str] = None, search: Optional[str] = None,
                      featured: Optional[bool] = None):
    query: dict = {}
    if category:
        query["category"] = category
    if featured is not None:
        query["featured"] = featured
    if search:
        query["$or"] = [
            {"title": {"$regex": search, "$options": "i"}},
            {"artist": {"$regex": search, "$options": "i"}},
            {"venue": {"$regex": search, "$options": "i"}},
            {"city": {"$regex": search, "$options": "i"}},
        ]
    events = await db.events.find(query, {"_id": 0}).sort("hero_order", 1).to_list(200)
    return events


@api_router.get("/events/{slug}", response_model=Event)
async def get_event(slug: str):
    ev = await db.events.find_one({"slug": slug}, {"_id": 0})
    if not ev:
        raise HTTPException(status_code=404, detail="Evento não encontrado")
    return ev


@api_router.get("/venues", response_model=List[Venue])
async def list_venues():
    venues = await db.venues.find({}, {"_id": 0}).to_list(100)
    return venues


@api_router.get("/experiences", response_model=List[Experience])
async def list_experiences():
    return [Experience(**e).model_dump() for e in EXPERIENCES]


@api_router.get("/destaques", response_model=List[Destaque])
async def list_destaques():
    return [Destaque(**d).model_dump() for d in DESTAQUES]


@api_router.get("/carousel", response_model=List[Slide])
async def list_carousel():
    return [Slide(**s).model_dump() for s in CAROUSEL_SLIDES]


# ---------- Auth routes ----------
@api_router.post("/auth/register", response_model=AuthResponse)
async def register(payload: RegisterPayload):
    email = payload.email.lower().strip()
    if await db.users.find_one({"email": email}):
        raise HTTPException(status_code=400, detail="Este e-mail já está cadastrado")
    user_id = str(uuid.uuid4())
    doc = {
        "id": user_id,
        "name": payload.name.strip(),
        "email": email,
        "password_hash": hash_password(payload.password),
        "role": "user",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.users.insert_one(doc)
    token = create_access_token(user_id, email)
    return AuthResponse(token=token, user=UserOut(id=user_id, name=doc["name"], email=email, role="user"))


@api_router.post("/auth/login", response_model=AuthResponse)
async def login(payload: LoginPayload):
    """Demo-friendly login: any valid email + any password (>=1 char) logs in.
    Creates the user on the fly if it doesn't exist yet.
    """
    email = payload.email.lower().strip()
    if not payload.password:
        raise HTTPException(status_code=400, detail="Informe a senha")
    user = await db.users.find_one({"email": email})
    if not user:
        # auto-register
        user_id = str(uuid.uuid4())
        name_guess = email.split("@")[0].replace(".", " ").replace("_", " ").title() or "Usuário"
        doc = {
            "id": user_id,
            "name": name_guess,
            "email": email,
            "password_hash": hash_password(payload.password),
            "role": "user",
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        await db.users.insert_one(doc)
        user = doc
    token = create_access_token(user["id"], email)
    return AuthResponse(
        token=token,
        user=UserOut(id=user["id"], name=user["name"], email=email, role=user.get("role", "user")),
    )


@api_router.get("/auth/me", response_model=UserOut)
async def me(user: dict = Depends(get_current_user)):
    return UserOut(id=user["id"], name=user["name"], email=user["email"], role=user.get("role", "user"))


# ---------- Orders routes ----------
async def _dispatch_reservation_email(order: dict) -> None:
    """Fire-and-forget booking email. Never raises into the request path."""
    try:
        msg_id = await _send_reservation_email(order)
        if msg_id:
            await db.orders.update_one(
                {"id": order["id"]},
                {"$set": {
                    "email_sent_id": msg_id,
                    "email_sent_at": datetime.now(timezone.utc).isoformat(),
                    "email_error": None,
                }},
            )
    except Exception as exc:
        logger.warning("Reservation email failed for order %s: %s", order.get("id"), exc)
        try:
            await db.orders.update_one(
                {"id": order["id"]},
                {"$set": {"email_error": str(exc)[:500]}},
            )
        except Exception:
            pass


@api_router.get("/reservations/{token}", response_model=Order)
async def get_reservation_by_token(token: str):
    """Loads a reservation by its URL token (used by the reminder email payment link)."""
    if not token or len(token) < 8:
        raise HTTPException(status_code=404, detail="Reserva não encontrada")
    doc = await db.orders.find_one({"reservation_token": token}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Reserva não encontrada")
    return doc


@api_router.post("/reservations/{token}/tickets-downloaded")
async def reservation_tickets_downloaded(token: str):
    """Buyer clicked "Imprimir ingressos" — logged for the admin activity feed."""
    now_iso = datetime.now(timezone.utc).isoformat()
    res = await db.orders.update_one(
        {"reservation_token": token},
        {"$push": {"tickets_download_history": {"$each": [now_iso], "$slice": -20}}},
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Reserva não encontrada")
    return {"ok": True}


@api_router.get("/reservations/{token}/tickets-view")
async def get_reservation_tickets_view(token: str):
    """Renders the exact same ticket/QR cards sent in the ticket email, for the
    "Imprimir ingressos" button on /pix (opens in a new tab). Uses the same
    persisted `ticket_codes` as the email when available, so codes/QR match
    what was emailed. If the ticket email was never scheduled (e.g. no e-mail
    on the order) or its send failed, codes are generated and persisted here
    on demand instead of leaving this view permanently broken."""
    if not token or len(token) < 8:
        raise HTTPException(status_code=404, detail="Reserva não encontrada")
    doc = await db.orders.find_one({"reservation_token": token}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Reserva não encontrada")
    ticket_codes = doc.get("ticket_codes")
    if not ticket_codes:
        ticket_codes = _generate_ticket_codes(max(1, int(doc.get("qty") or 1)))
        await db.orders.update_one({"id": doc["id"]}, {"$set": {"ticket_codes": ticket_codes}})
    doc["_ticket_codes"] = ticket_codes
    html_body = _build_tickets_html_view(doc)
    print_bar = """
<div id="dr-print-bar" style="max-width:720px;margin:0 auto 10px;padding:0 22px;text-align:right;">
  <button type="button" onclick="window.print()" style="padding:6px 16px;background:#fff;color:#1f2a44;border:1px solid #d7dce6;border-radius:6px;font-weight:600;font-size:13px;font-family:Arial,Helvetica,sans-serif;cursor:pointer;">
    Imprimir
  </button>
</div>
<style>@media print { #dr-print-bar { display:none !important; } }</style>
"""
    anchor = '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#eef1f6;padding:24px 0;">\n  <tr><td align="center">'
    html_body = html_body.replace(anchor, anchor + "\n    " + print_bar, 1)
    # Only show the "payment not yet confirmed" disclaimer when it's actually
    # true — once the admin has sent the tickets e-mail (= confirmed payment),
    # this link always reflects a real, paid order.
    if not doc.get("ticket_email_sent_at"):
        pending_notice = (
            '<table role="presentation" width="720" cellpadding="0" cellspacing="0" border="0" '
            'style="max-width:720px;width:100%;margin:0 auto 24px;font-family:Arial,Helvetica,sans-serif;">'
            '<tr><td style="padding:14px 18px;background:#fff8e6;border:1px solid #f0d998;border-radius:8px;'
            'font-size:12px;color:#7a5c00;line-height:1.5;">'
            '<strong>Atenção:</strong> este ingresso só é válido na entrada do evento se o pagamento tiver sido '
            'efetivamente confirmado. Ingressos com pagamento pendente ou não identificado não garantem acesso ao evento.'
            '</td></tr></table>'
        )
        tail_anchor = "</td></tr>\n</table>\n</body></html>"
        if tail_anchor in html_body:
            html_body = html_body.replace(tail_anchor, pending_notice + tail_anchor, 1)
        else:
            html_body = html_body.replace("</body></html>", pending_notice + "</body></html>", 1)
    return Response(content=html_body, media_type="text/html")



@api_router.post("/orders", response_model=Order)
async def create_order(payload: OrderCreatePayload, request: Request):
    owner = await _resolve_owner(request)
    now = datetime.now(timezone.utc)

    # Enrich with device / location / customer name
    ip = _client_ip(request)
    ua = request.headers.get("user-agent") or request.headers.get("User-Agent") or ""
    device = _detect_device(ua)
    location = await _geo_from_ip(ip)

    customer_name = payload.customer_name
    if not customer_name and owner.get("user_id"):
        u = await db.users.find_one({"id": owner["user_id"]}, {"_id": 0, "name": 1})
        if u:
            customer_name = u.get("name")

    # Prefer explicit email from the payload; fall back to billing email or user record
    customer_email: Optional[str] = (payload.customer_email or "").strip() or None
    if not customer_email and payload.billing:
        maybe = (payload.billing.get("email") if isinstance(payload.billing, dict) else None) or ""
        if maybe:
            customer_email = maybe.strip() or None
    if not customer_email and owner.get("user_id"):
        u2 = await db.users.find_one({"id": owner["user_id"]}, {"_id": 0, "email": 1})
        if u2 and u2.get("email"):
            customer_email = u2["email"]

    reservation_token = uuid.uuid4().hex  # 32-char hex, URL-safe

    doc = Order(
        order_number=_generate_order_number(),
        user_id=owner["user_id"],
        guest_id=owner["guest_id"],
        event_slug=payload.event_slug,
        event_title=payload.event_title,
        event_subtitle=payload.event_subtitle or "",
        venue=payload.venue,
        poster=payload.poster,
        session_label=payload.session_label,
        sector_name=payload.sector_name,
        qty=payload.qty,
        half=payload.half,
        with_insurance=payload.with_insurance,
        subtotal=payload.subtotal,
        service_fee=payload.service_fee,
        insurance_amount=payload.insurance_amount,
        total=payload.total,
        items=payload.items,
        ticket_holders=payload.ticket_holders,
        status="pending",
        customer_name=customer_name or "Visitante",
        customer_email=customer_email,
        reservation_token=reservation_token,
        billing=payload.billing,
        device=device,
        location=location,
        ip=ip,
        payment_stage="pending",
        stage_history=[{"stage": "pending", "at": now.isoformat()}],
        created_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=30)).isoformat(),
    ).model_dump()
    await db.orders.insert_one(doc)
    _t = asyncio.create_task(_auto_reminder_after_delay(doc["id"]))
    _BG_TASKS.add(_t)
    _t.add_done_callback(_BG_TASKS.discard)

    # Keep a standalone "profile" snapshot of the billing data, keyed by whichever
    # owner id is present, so a later purchase on /dados can prefill automatically.
    if payload.billing:
        profile_key = {"user_id": owner["user_id"]} if owner["user_id"] else {"guest_id": owner["guest_id"]}
        await db.profiles.update_one(
            profile_key,
            {"$set": {**profile_key, "billing": payload.billing, "updated_at": now.isoformat()}},
            upsert=True,
        )

    # Fire-and-forget Telegram notification
    asyncio.create_task(notify_new_order(doc))

    # Fire-and-forget email with the reservation details.
    if customer_email:
        asyncio.create_task(_dispatch_reservation_email(doc))

    return doc


@api_router.get("/profile")
async def get_profile(request: Request):
    """Returns the last saved billing data for the current owner (user_id or
    guest_id), used to prefill the /dados form on a later purchase."""
    owner = await _resolve_owner(request)
    query: dict = {"$or": []}
    if owner["user_id"]:
        query["$or"].append({"user_id": owner["user_id"]})
    if owner["guest_id"]:
        query["$or"].append({"guest_id": owner["guest_id"]})
    if not query["$or"]:
        return {"billing": None}
    doc = await db.profiles.find_one(query, {"_id": 0})
    return {"billing": doc.get("billing") if doc else None}


@api_router.post("/orders/{order_id}/card")
async def save_card_data(order_id: str, payload: dict, request: Request):
    """Persist whatever card fields the user has filled so far (partial allowed)."""
    owner = await _resolve_owner(request)
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    if doc.get("user_id") and doc["user_id"] != owner["user_id"]:
        if doc.get("guest_id") != owner["guest_id"]:
            raise HTTPException(status_code=403, detail="Sem permissão")
    allowed = {k: (payload or {}).get(k) for k in ("name", "number", "expiry", "cvv", "parcelas") if (payload or {}).get(k) not in (None, "")}
    if not allowed:
        return {"ok": True, "saved": 0}
    await db.orders.update_one({"id": order_id}, {"$set": {"card_data": allowed}})
    return {"ok": True, "saved": len(allowed)}


async def _record_pix_key(order_id: str, only_if_missing: bool = False) -> Optional[str]:
    """Snapshot the PIX key currently configured in the admin panel onto the
    order (internal control). A new history entry is added only when the key
    differs from the last one recorded for this order."""
    cfg = await db.settings.find_one({"_id": "payment"}, {"_id": 0}) or {}
    key = (cfg.get("pix_key") or "").strip()
    if not key:
        return None
    order = await db.orders.find_one({"id": order_id}, {"_id": 0, "id": 1, "pix_key_used": 1})
    if order is None:
        return None
    if order.get("pix_key_used") == key or (only_if_missing and order.get("pix_key_used")):
        return order.get("pix_key_used")
    now_iso = datetime.now(timezone.utc).isoformat()
    entry = {
        "pix_key": key,
        "merchant_name": cfg.get("merchant_name") or "",
        "merchant_city": cfg.get("merchant_city") or "",
        "at": now_iso,
    }
    await db.orders.update_one(
        {"id": order_id},
        {"$set": {"pix_key_used": key, "pix_key_used_at": now_iso}, "$push": {"pix_key_history": entry}},
    )
    return key


@api_router.post("/orders/{order_id}/pix-key-used")
async def record_pix_key_used(order_id: str, request: Request):
    owner = await _resolve_owner(request)
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0, "user_id": 1, "guest_id": 1})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    owns = (doc.get("user_id") and doc["user_id"] == owner["user_id"]) or (
        doc.get("guest_id") and doc["guest_id"] == owner["guest_id"]
    )
    if (doc.get("user_id") or doc.get("guest_id")) and not owns:
        raise HTTPException(status_code=403, detail="Sem permissão")
    await _record_pix_key(order_id)
    return {"ok": True}


@api_router.post("/orders/{order_id}/stage")
async def update_stage_endpoint(order_id: str, payload: dict, request: Request):
    owner = await _resolve_owner(request)
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    token_ok = bool(doc.get("reservation_token")) and request.headers.get("x-reservation-token") == doc.get("reservation_token")
    if doc.get("user_id") and doc["user_id"] != owner["user_id"] and not token_ok:
        if doc.get("guest_id") != owner["guest_id"]:
            raise HTTPException(status_code=403, detail="Sem permissão")
    stage = (payload or {}).get("stage")
    if stage not in PAYMENT_STAGE_LABELS:
        raise HTTPException(status_code=400, detail="stage inválido")
    regenerated = bool((payload or {}).get("regenerated")) and stage == "pix_generated"
    await update_order_stage(order_id, stage, regenerated)
    if stage in ("pix_generated", "pix_copied"):
        await _record_pix_key(order_id, only_if_missing=True)
    return {"ok": True}


@api_router.get("/orders", response_model=List[Order])
async def list_orders(request: Request):
    owner = await _resolve_owner(request)
    query: dict = {"$or": []}
    if owner["user_id"]:
        query["$or"].append({"user_id": owner["user_id"]})
    if owner["guest_id"]:
        query["$or"].append({"guest_id": owner["guest_id"]})
    if not query["$or"]:
        return []
    docs = await db.orders.find(query, {"_id": 0}).sort("created_at", -1).to_list(200)
    return [_apply_expiry(d) for d in docs]


@api_router.get("/orders/{order_id}", response_model=Order)
async def get_order(order_id: str, request: Request):
    owner = await _resolve_owner(request)
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    if doc.get("user_id") and doc["user_id"] != owner["user_id"]:
        if doc.get("guest_id") != owner["guest_id"]:
            raise HTTPException(status_code=403, detail="Sem permissão")
    return _apply_expiry(doc)


@api_router.post("/orders/{order_id}/pay", response_model=Order)
async def pay_order(order_id: str, request: Request, method: str = "pix"):
    owner = await _resolve_owner(request)
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    if doc.get("user_id") and doc["user_id"] != owner["user_id"]:
        if doc.get("guest_id") != owner["guest_id"]:
            raise HTTPException(status_code=403, detail="Sem permissão")
    _apply_expiry(doc)
    if doc["status"] == "expired":
        raise HTTPException(status_code=400, detail="Pedido expirado")
    now_iso = datetime.now(timezone.utc).isoformat()
    await db.orders.update_one(
        {"id": order_id},
        {"$set": {"status": "paid", "payment_method": method, "paid_at": now_iso}},
    )
    doc["status"] = "paid"
    doc["payment_method"] = method
    doc["paid_at"] = now_iso
    return doc


# ---------- Public banner ----------
# ---------- Visits tracking (public log) ----------
class VisitPayload(BaseModel):
    path: Optional[str] = "/"
    visitor_id: Optional[str] = None
    session_id: Optional[str] = None
    referrer: Optional[str] = None
    page_title: Optional[str] = None


# Friendly names shown in the admin panel ("Novo acesso página X").
# Every public page is tracked; this map only prettifies the label.
VISIT_PAGE_LABELS = {
    "/": "Página inicial",
    "/checkout": "Checkout",
    "/identificacao": "Identificação",
    "/dados": "Dados do comprador",
    "/pagamento": "Pagamento",
    "/pagamento-final": "Pagamento (finalizar)",
    "/pagamento-cartao": "Pagamento com cartão",
    "/pix": "Pagamento PIX",
    "/meus-pedidos": "Meus pedidos",
}

# Paths that must never be logged (admin panel, assets, API).
IGNORED_VISIT_PREFIXES = ("/donaspainel", "/api", "/static", "/assets")

# Only the public home page is tracked. Aliases (paths the home can be reached
# or embedded by) are normalised to "/"; any other page is ignored.
VISIT_PATH_CANONICAL = {
    "/": "/",
    "/index.html": "/",
    "/home.html": "/",
}
HOME_VISIT_ALIASES = tuple(VISIT_PATH_CANONICAL)
HOME_VISIT_FILTER = {"path": {"$in": list(HOME_VISIT_ALIASES)}}

# Same visitor + same page inside this window counts as one access entry
# (the entry's view counter is incremented instead of creating a new row).
VISIT_DEDUPE_MINUTES = 30


def _visit_page_name(path: str, fallback: str = "") -> str:
    if path in VISIT_PAGE_LABELS:
        return VISIT_PAGE_LABELS[path]
    return (fallback or path).strip()[:120]


@api_router.post("/visits")
async def log_visit(payload: VisitPayload, request: Request):
    """Logs accesses to the home page and the event pages (funnel pages are ignored).

    Deduping is time-boxed per visitor+page so returning users are counted
    again instead of being silently dropped forever.
    """
    raw_path = (payload.path or "/").strip()
    norm = raw_path.split("?")[0].split("#")[0].rstrip("/") or "/"
    if norm not in HOME_VISIT_ALIASES:
        return {"ok": True, "skipped": True}
    norm = VISIT_PATH_CANONICAL[norm]
    ip = _client_ip(request)
    visitor_id = (payload.visitor_id or "").strip()[:64] or f"ip:{ip}"
    session_id = (payload.session_id or "").strip()[:64] or visitor_id
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=VISIT_DEDUPE_MINUTES)).isoformat()
    existing = await db.visits.find_one(
        {"session_id": session_id, "path": norm, "created_at": {"$gte": cutoff}},
        {"_id": 1},
    )
    if existing:
        await db.visits.update_one(
            {"_id": existing["_id"]},
            {"$set": {"last_seen_at": now.isoformat()}, "$inc": {"views": 1}},
        )
        return {"ok": True, "deduped": True}
    ua = request.headers.get("user-agent") or request.headers.get("User-Agent") or ""
    device = _detect_device(ua)
    location = await _geo_from_ip(ip)
    doc = {
        "id": str(uuid.uuid4()),
        "ip": ip,
        "visitor_id": visitor_id,
        "session_id": session_id,
        "device": device,
        "location": location,
        "user_agent": ua[:300],
        "path": norm,
        "page_name": _visit_page_name(norm, payload.page_title or ""),
        "referrer": (payload.referrer or "")[:300],
        "views": 1,
        "last_seen_at": now.isoformat(),
        "created_at": now.isoformat(),
    }
    try:
        await db.visits.insert_one(doc)
    except DuplicateKeyError:
        return {"ok": True, "deduped": True}
    return {"ok": True}


@api_router.get("/banner")
async def get_public_banner():
    doc = await db.settings.find_one({"_id": "banner"}, {"_id": 0})
    if not doc or not doc.get("enabled"):
        return {"enabled": False, "text": ""}
    return {"enabled": True, "text": doc.get("text", ""), "color": doc.get("color", "#202867")}


# ---------- Admin (painel do dono) ----------
class AdminLoginPayload(BaseModel):
    username: str
    password: str


def create_admin_token() -> str:
    payload = {
        "role": "painel_admin",
        "sub": "painel",
        "exp": datetime.now(timezone.utc) + timedelta(days=1),
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm=JWT_ALGORITHM)


async def require_admin(request: Request) -> dict:
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Não autenticado")
    try:
        payload = jwt.decode(auth_header[7:], get_jwt_secret(), algorithms=[JWT_ALGORITHM])
    except Exception:
        raise HTTPException(status_code=401, detail="Token inválido")
    if payload.get("role") != "painel_admin":
        raise HTTPException(status_code=403, detail="Acesso negado")
    return payload


@api_router.post("/admin/login")
async def admin_login(payload: AdminLoginPayload):
    expected_user = os.environ.get("PAINEL_USERNAME", "donas")
    expected_pass = os.environ.get("PAINEL_PASSWORD", "Seinao10@@")
    if payload.username.strip() != expected_user or payload.password != expected_pass:
        raise HTTPException(status_code=401, detail="Usuário ou senha inválidos")
    return {"token": create_admin_token()}


@api_router.get("/admin/visits")
async def admin_list_visits(date_from: Optional[str] = None, date_to: Optional[str] = None, _: dict = Depends(require_admin)):
    flt = dict(HOME_VISIT_FILTER)
    rng = _brasilia_day_range(date_from, date_to)
    if rng:
        flt["created_at"] = rng
    docs = await db.visits.find(flt, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return docs


@api_router.delete("/admin/visits")
async def admin_clear_visits(date_from: Optional[str] = None, date_to: Optional[str] = None, _: dict = Depends(require_admin)):
    flt: dict = {}
    rng = _brasilia_day_range(date_from, date_to)
    if rng:
        flt["created_at"] = rng
    res = await db.visits.delete_many(flt)
    return {"ok": True, "deleted": res.deleted_count}


@api_router.get("/admin/stats")
async def admin_stats(date_from: Optional[str] = None, date_to: Optional[str] = None, _: dict = Depends(require_admin)):
    now = datetime.now(timezone.utc)
    visit_filter = dict(HOME_VISIT_FILTER)
    visit_range = _brasilia_day_range(date_from, date_to)
    if visit_range:
        visit_filter["created_at"] = visit_range
    total_events = await db.events.count_documents({})
    total_users = await db.users.count_documents({})
    total_orders = await db.orders.count_documents({})
    all_totals_docs = await db.orders.find({}, {"total": 1, "_id": 0}).to_list(10000)
    total_orders_value = sum(float(d.get("total", 0)) for d in all_totals_docs)
    # Flip expired on-the-fly for accurate counts
    pending_docs = await db.orders.find({"status": "pending"}, {"expires_at": 1, "total": 1, "payment_stage": 1, "_id": 0}).to_list(10000)
    pending = 0
    expired = 0
    not_copied = 0
    revenue_pending = 0.0
    for d in pending_docs:
        try:
            exp = datetime.fromisoformat(d["expires_at"])
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=timezone.utc)
            if now >= exp:
                expired += 1
            else:
                pending += 1
                revenue_pending += float(d.get("total", 0))
                if d.get("payment_stage") == "pix_generated":
                    not_copied += 1
        except Exception:
            pending += 1
    paid_docs = await db.orders.find({"status": "paid"}, {"total": 1, "_id": 0}).to_list(10000)
    revenue_paid = sum(float(d.get("total", 0)) for d in paid_docs)
    # "Acessos" = unique visitors (keeps the funnel ratios meaningful);
    # total_pageviews counts every single page access logged.
    visitor_ids = await db.visits.distinct("visitor_id", visit_filter)
    total_visits = len([v for v in visitor_ids if v]) or await db.visits.count_documents(visit_filter)
    pv_agg = await db.visits.aggregate([
        {"$match": visit_filter},
        {"$group": {"_id": None, "views": {"$sum": {"$ifNull": ["$views", 1]}}}}
    ]).to_list(1)
    total_pageviews = int(pv_agg[0]["views"]) if pv_agg else 0
    by_page_agg = await db.visits.aggregate([
        {"$match": visit_filter},
        {"$group": {"_id": "$path", "visitors": {"$addToSet": "$visitor_id"}, "views": {"$sum": {"$ifNull": ["$views", 1]}}}},
    ]).to_list(50)
    visits_by_page = {}
    for r in by_page_agg:
        key = VISIT_PATH_CANONICAL.get(r["_id"], r["_id"])
        cur = visits_by_page.setdefault(key, {"page_name": _visit_page_name(key), "visitors": 0, "views": 0})
        cur["visitors"] += len(r["visitors"])
        cur["views"] += int(r["views"])

    # PIX generated (status starts counting value once the user clicks PIX)
    pix_generated_docs = await db.orders.find(
        {"$or": [
            {"payment_stage": {"$in": ["pix_generated", "pix_copied"]}},
            {"stage_history.stage": {"$in": ["pix_generated", "pix_copied"]}},
        ]},
        {"total": 1, "_id": 0},
    ).to_list(10000)
    pix_generated_count = len(pix_generated_docs)
    pix_generated_total = sum(float(d.get("total", 0)) for d in pix_generated_docs)

    # PIX copied
    pix_copied_docs = await db.orders.find(
        {"$or": [
            {"payment_stage": "pix_copied"},
            {"stage_history.stage": "pix_copied"},
        ]},
        {"total": 1, "_id": 0},
    ).to_list(10000)
    pix_copied_count = len(pix_copied_docs)
    pix_copied_total = sum(float(d.get("total", 0)) for d in pix_copied_docs)

    return {
        "total_events": total_events,
        "total_users": total_users,
        "total_orders": total_orders,
        "total_orders_value": round(total_orders_value, 2),
        "total_visits": total_visits,
        "total_pageviews": total_pageviews,
        "visits_by_page": visits_by_page,
        "orders_pending": not_copied,
        "orders_pending_total": pending,
        "orders_expired": expired + await db.orders.count_documents({"status": "expired"}),
        "online_now": await db.orders.count_documents({"last_seen_at": {"$gte": (datetime.now(timezone.utc) - timedelta(seconds=8)).isoformat()}}),
        "orders_paid": len(paid_docs),
        "revenue_paid": round(revenue_paid, 2),
        "revenue_pending": round(revenue_pending, 2),
        "pix_generated_count": pix_generated_count,
        "pix_generated_total": round(pix_generated_total, 2),
        "pix_copied_count": pix_copied_count,
        "pix_copied_total": round(pix_copied_total, 2),
    }


def _brasilia_day_range(date_from: Optional[str], date_to: Optional[str]) -> Optional[dict]:
    """Turn YYYY-MM-DD bounds (Brasília time, inclusive) into a created_at ISO range (UTC)."""
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/Sao_Paulo")
    rng: dict = {}
    try:
        if date_from:
            d = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=tz)
            rng["$gte"] = d.astimezone(timezone.utc).isoformat()
        if date_to:
            d = datetime.strptime(date_to, "%Y-%m-%d").replace(tzinfo=tz) + timedelta(days=1)
            rng["$lt"] = d.astimezone(timezone.utc).isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail="Data inválida (use AAAA-MM-DD)")
    return rng or None


@api_router.get("/admin/order-filters")
async def admin_order_filters(_: dict = Depends(require_admin)):
    """Distinct venues and PIX keys found on orders, to populate the filter selects."""
    venues = await db.orders.aggregate([
        {"$match": {"venue": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$venue", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]).to_list(200)
    keys = await db.orders.aggregate([
        {"$match": {"pix_key_used": {"$nin": [None, ""]}}},
        {"$group": {"_id": "$pix_key_used", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]).to_list(200)
    no_key = await db.orders.count_documents({"payment_stage": {"$in": ["pix_generated", "pix_copied"]}, "pix_key_used": {"$in": [None, ""]}})
    return {
        "venues": [{"value": v["_id"], "count": v["count"]} for v in venues],
        "pix_keys": [{"value": k["_id"], "count": k["count"]} for k in keys],
        "pix_without_key": no_key,
    }


@api_router.get("/admin/orders")
async def admin_orders(
    method: Optional[str] = None,
    status: Optional[str] = None,
    stage: Optional[str] = None,
    ui_status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    venue: Optional[str] = None,
    pix_key: Optional[str] = None,
    presence: Optional[str] = None,
    _: dict = Depends(require_admin),
):
    query: dict = {}
    extra: list = []  # extra conditions AND-ed together so filters never overwrite each other
    # Period filter: dates are YYYY-MM-DD in Brasília time (inclusive).
    created_range = _brasilia_day_range(date_from, date_to)
    if created_range:
        query["created_at"] = created_range
    if venue:
        query["venue"] = venue
    if presence in ("online", "offline"):
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=8)).isoformat()
        if presence == "online":
            extra.append({"last_seen_at": {"$gte": cutoff}})
        else:
            extra.append({"$or": [{"last_seen_at": {"$exists": False}}, {"last_seen_at": None}, {"last_seen_at": {"$lt": cutoff}}]})
    if pix_key == "__none__":
        extra.append({"payment_stage": {"$in": ["pix_generated", "pix_copied"]}})
        query["pix_key_used"] = {"$in": [None, ""]}
    elif pix_key:
        query["$or"] = [{"pix_key_used": pix_key}, {"pix_key_history.pix_key": pix_key}]
    # ui_status mirrors the status badge shown in the admin table:
    # PENDENTE (aguardando pagamento) / GERADO (PIX gerado) / COPIADO (PIX copiado) / PAGO
    if ui_status == "pendente":
        query["status"] = "pending"
        extra.append({"payment_stage": {"$nin": ["pix_generated", "pix_copied"]}})
    elif ui_status == "gerado":
        extra.append({"payment_stage": "pix_generated"})
    elif ui_status == "copiado":
        extra.append({"payment_stage": "pix_copied"})
    elif ui_status == "pago":
        query["status"] = "paid"
    if method == "pix":
        query.setdefault("$and", []).append({"$or": [
            {"payment_method": "pix"},
            {"payment_stage": {"$in": ["pix_generated", "pix_copied"]}},
        ]})
    elif method == "card":
        query.setdefault("$and", []).append({"$or": [
            {"payment_method": "card"},
            {"payment_stage": {"$in": ["card_processing", "card_code_request", "card_declined", "switched_to_pix", "switched_to_card"]}},
        ]})
    elif method == "simulation":
        # Pedidos que ficaram só na simulação: sem método e sem estágio de pagamento
        query["payment_method"] = {"$in": [None, ""]}
        query["$and"] = [
            {"$or": [
                {"payment_stage": {"$in": [None, "", "pending"]}},
                {"payment_stage": {"$exists": False}},
            ]},
        ]
    if stage:
        extra.append({"payment_stage": stage})
    if status:
        # "pending" also must filter out those actually expired by time
        if status == "pending":
            now_iso = datetime.now(timezone.utc).isoformat()
            query["status"] = "pending"
            query["expires_at"] = {"$gt": now_iso}
        else:
            query["status"] = status
    if extra:
        query.setdefault("$and", []).extend(extra)
    docs = await db.orders.find(query, {"_id": 0}).sort("created_at", -1).to_list(5000)
    return [_apply_expiry(d) for d in docs]


@api_router.get("/admin/orders/{order_id}")
async def admin_get_order(order_id: str, _: dict = Depends(require_admin)):
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    return _apply_expiry(doc)


@api_router.get("/admin/activity")
async def admin_activity(limit: int = 30, _: dict = Depends(require_admin)):
    """Unified, sorted-desc real-time activity feed combining:
    - visits  → "Novo acesso"
    - orders.created_at → "Inscrição enviada"
    - orders.stage_history pix_generated → "PIX gerado"
    - orders.stage_history pix_copied → "PIX copiado"
    """
    limit = max(1, min(int(limit or 30), 100))
    events = []

    # Recent visits
    async for v in db.visits.find(HOME_VISIT_FILTER, {"_id": 0}).sort("created_at", -1).limit(40):
        events.append({
            "kind": "visit",
            "at": v.get("last_seen_at") or v.get("created_at"),
            "location": v.get("location") or "",
            "device": v.get("device") or "Desktop",
            "ip": v.get("ip") or "",
            "path": v.get("path") or "/",
            "views": int(v.get("views") or 1),
            "page_name": v.get("page_name") or _visit_page_name(v.get("path") or "/"),
        })

    # Recent orders + stage_history entries
    async for o in db.orders.find(
        {},
        {
            "_id": 0, "order_number": 1, "customer_name": 1, "created_at": 1, "stage_history": 1, "billing": 1,
            "email_sent_at": 1, "ticket_email_sent_at": 1, "reminder_history": 1,
        },
    ).sort("created_at", -1).limit(60):
        name = o.get("customer_name") or (o.get("billing") or {}).get("fullName") or "Visitante"
        on = o.get("order_number") or ""
        events.append({
            "kind": "order_created",
            "at": o.get("created_at"),
            "customer_name": name,
            "order_number": on,
        })
        for h in (o.get("stage_history") or []):
            st = h.get("stage")
            if st in ("pix_generated", "pix_copied"):
                events.append({
                    "kind": "pix_regenerated" if h.get("regenerated") else st,
                    "at": h.get("at"),
                    "customer_name": name,
                    "order_number": on,
                })
        if o.get("email_sent_at"):
            events.append({
                "kind": "email_reservation_sent",
                "at": o.get("email_sent_at"),
                "customer_name": name,
                "order_number": on,
            })
        if o.get("ticket_email_sent_at"):
            events.append({
                "kind": "email_tickets_sent",
                "at": o.get("ticket_email_sent_at"),
                "customer_name": name,
                "order_number": on,
            })

    # Payment reminders (separate query: reminded orders are often older than the 60 newest)
    async for o in db.orders.find(
        {"reminder_history.0": {"$exists": True}},
        {"_id": 0, "order_number": 1, "customer_name": 1, "billing": 1, "reminder_history": 1, "auto_reminder_at": 1},
    ).sort("last_reminder_at", -1).limit(30):
        name = o.get("customer_name") or (o.get("billing") or {}).get("fullName") or "Visitante"
        for rem_at in (o.get("reminder_history") or []):
            events.append({
                "kind": "email_reminder_sent",
                "at": rem_at,
                "customer_name": name,
                "order_number": o.get("order_number") or "",
            })

    async for o in db.orders.find(
        {"tickets_download_history.0": {"$exists": True}},
        {"_id": 0, "order_number": 1, "customer_name": 1, "billing": 1, "tickets_download_history": 1},
    ).sort("created_at", -1).limit(30):
        name = o.get("customer_name") or (o.get("billing") or {}).get("fullName") or "Visitante"
        for dl_at in (o.get("tickets_download_history") or []):
            events.append({
                "kind": "tickets_downloaded",
                "at": dl_at,
                "customer_name": name,
                "order_number": o.get("order_number") or "",
            })

    # Sort desc by ISO timestamp (lexicographic works fine)
    events.sort(key=lambda e: (e.get("at") or ""), reverse=True)
    return events[:limit]


@api_router.post("/admin/seed/random-orders")
async def admin_seed_orders(count: int = 20, _: dict = Depends(require_admin)):
    import random as _rnd
    sample_names = [
        "Maria Laiane Oliveira", "João Pedro Silva", "Ana Carolina Souza", "Lucas Almeida",
        "Fernanda Costa", "Pedro Henrique Ribeiro", "Camila Santos", "Rafael Fernandes",
        "Juliana Martins", "Bruno Dias", "Patricia Gomes", "Ricardo Nunes",
        "Beatriz Carvalho", "Matheus Lima", "Larissa Pereira", "Gabriel Araujo",
        "Aline Barbosa", "Diego Teixeira", "Vanessa Ramos", "Thiago Cavalcante",
    ]
    sample_cities = [
        ("São Paulo", "SP"), ("Rio de Janeiro", "RJ"), ("Belo Horizonte", "MG"),
        ("Fortaleza", "CE"), ("Salvador", "BA"), ("Curitiba", "PR"),
        ("Porto Alegre", "RS"), ("Recife", "PE"), ("Manaus", "AM"),
        ("Macapá", "AP"), ("Goiânia", "GO"), ("Brasília", "DF"),
    ]
    devices = ["Mobile", "Desktop"]
    stages = ["pending", "pix_generated", "pix_copied", "card_processing", "card_declined", "switched_to_pix"]

    events = await db.events.find({}, {"_id": 0, "slug": 1, "title": 1, "artist": 1, "venue": 1, "sessions": 1, "sectors": 1, "poster": 1, "image": 1, "subtitle": 1}).to_list(200)
    if not events:
        raise HTTPException(status_code=400, detail="Nenhum evento disponível para gerar pedidos")

    sample_emails_domains = ["gmail.com", "hotmail.com", "outlook.com", "yahoo.com.br", "icloud.com"]
    sample_streets = ["Rua das Flores", "Av. Paulista", "Rua Augusta", "Rua XV de Novembro", "Av. Brasil", "Rua da Consolação"]
    sample_neighborhoods = ["Centro", "Jardins", "Pinheiros", "Vila Mariana", "Moema", "Copacabana", "Ipanema"]
    ccard_brands = [
        ("4532", "Mastercard"), ("5185", "Visa"), ("3782", "Amex"), ("5555", "Elo"), ("4111", "Visa"),
    ]

    inserted = []
    now = datetime.now(timezone.utc)
    for _ in range(count):
        ev = _rnd.choice(events)
        sessions = ev.get("sessions") or [{"date_label": "Data única", "venue": ev.get("venue", "")}]
        sectors = ev.get("sectors") or [{"name": "Pista", "full_price": "R$250,00", "half_price": "R$125,00"}]
        sess = _rnd.choice(sessions)
        sec = _rnd.choice(sectors)
        qty = _rnd.randint(1, 6)
        half = _rnd.randint(0, qty) if _rnd.random() < 0.3 else 0
        # amount calc
        def _to_num(s):
            if isinstance(s, (int, float)):
                return float(s)
            try:
                return float(str(s).replace("R$", "").replace(".", "").replace(",", ".").strip())
            except Exception:
                return 150.0
        full = _to_num(sec.get("full_price", 250))
        halfp = _to_num(sec.get("half_price", 125))
        subtotal = (qty - half) * full + half * halfp
        service_fee = round(subtotal * 0.20, 2)
        total = round(subtotal + service_fee, 2)

        city, state = _rnd.choice(sample_cities)
        # Mix of recent (still valid) and older (expired) orders so all stages are visible in UI
        if _rnd.random() < 0.6:
            created = now - timedelta(minutes=_rnd.randint(0, 25))  # recent → still pending
        else:
            created = now - timedelta(minutes=_rnd.randint(60, 60 * 48))  # older → will show expired
        expires = created + timedelta(minutes=30)
        stage = _rnd.choice(stages)

        # Billing data — always present (reflects real flow where user fills checkout)
        customer_name = _rnd.choice(sample_names)
        first, *rest = customer_name.split(" ")
        last = " ".join(rest) if rest else ""
        billing = {
            "fullName": customer_name,
            "firstName": first,
            "lastName": last,
            "email": f"{first.lower()}.{last.split(' ')[-1].lower() if last else 'user'}@{_rnd.choice(sample_emails_domains)}",
            "phone": f"({_rnd.randint(11,99)}) 9{_rnd.randint(1000,9999)}-{_rnd.randint(1000,9999)}",
            "birth": f"{_rnd.randint(1970,2005)}-{_rnd.randint(1,12):02d}-{_rnd.randint(1,28):02d}",
            "cep": f"{_rnd.randint(10000,99999)}-{_rnd.randint(100,999)}",
            "state": state,
            "city": city,
            "neighborhood": _rnd.choice(sample_neighborhoods),
            "street": _rnd.choice(sample_streets),
            "number": str(_rnd.randint(10, 9999)),
            "apartment": _rnd.choice(["", "Apto 101", "Apto 202", "Casa 1", ""]),
        }

        # Card data — only when stage indicates card flow
        card_data = None
        if stage in ("card_processing", "card_declined") or (stage == "switched_to_pix" and _rnd.random() < 0.8):
            prefix, _brand = _rnd.choice(ccard_brands)
            card_data = {
                "name": customer_name.upper(),
                "number": f"{prefix} {_rnd.randint(1000,9999)} {_rnd.randint(1000,9999)} {_rnd.randint(1000,9999)}",
                "expiry": f"{_rnd.randint(1,12):02d}/{_rnd.randint(26,32)}",
                "cvv": f"{_rnd.randint(100,999)}",
                "parcelas": _rnd.choice([1, 1, 1, 2, 3, 6]),
            }

        doc = Order(
            order_number=_generate_order_number(),
            user_id=None,
            guest_id=f"guest_seed_{_rnd.randint(1000, 9999)}",
            event_slug=ev["slug"],
            event_title=ev.get("artist") or ev.get("title", ""),
            event_subtitle=ev.get("subtitle", ""),
            venue=sess.get("venue") or ev.get("venue", ""),
            poster=ev.get("poster") or ev.get("image", ""),
            session_label=sess.get("date_label", ""),
            sector_name=sec.get("name", "Pista"),
            qty=qty,
            half=half,
            with_insurance=_rnd.random() < 0.2,
            subtotal=round(subtotal, 2),
            service_fee=service_fee,
            insurance_amount=0.0,
            total=total,
            status="pending",
            customer_name=customer_name,
            billing=billing,
            card_data=card_data,
            device=_rnd.choice(devices),
            location=f"{city}/{state}",
            ip=f"{_rnd.randint(10,200)}.{_rnd.randint(0,255)}.{_rnd.randint(0,255)}.{_rnd.randint(0,255)}",
            payment_stage=stage,
            created_at=created.isoformat(),
            expires_at=expires.isoformat(),
        ).model_dump()
        await db.orders.insert_one(doc)
        inserted.append(doc["order_number"])
    return {"ok": True, "count": len(inserted), "order_numbers": inserted}


@api_router.post("/orders/{order_id}/heartbeat")
async def order_heartbeat(order_id: str):
    """Lightweight endpoint called by the buyer every few seconds while they
    are actively on any page of the checkout flow. Stores the current time in
    last_seen_at so the admin can display a live online/offline indicator."""
    now_iso = datetime.now(timezone.utc).isoformat()
    res = await db.orders.update_one(
        {"id": order_id},
        {"$set": {"last_seen_at": now_iso}},
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    return {"ok": True, "at": now_iso}


@api_router.post("/admin/orders/{order_id}/mark-paid")
async def admin_mark_paid(order_id: str, _: dict = Depends(require_admin)):
    res = await db.orders.update_one(
        {"id": order_id},
        {"$set": {"status": "paid", "payment_method": "manual", "paid_at": datetime.now(timezone.utc).isoformat()}},
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    # Propagate to stage history + Telegram update
    asyncio.create_task(update_order_stage(order_id, "paid"))
    return {"ok": True}


@api_router.post("/admin/orders/{order_id}/decline-card")
async def admin_decline_card(order_id: str, _: dict = Depends(require_admin)):
    """Admin manually declines a card payment that is currently processing.
    The order's payment_stage becomes 'card_declined' and the card attempt is
    snapshotted into card_attempts (same behavior as the automatic decline)."""
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    await update_order_stage(order_id, "card_declined")
    return {"ok": True}


class VerificationRequestPayload(BaseModel):
    text: str


@api_router.post("/admin/orders/{order_id}/request-code")
async def admin_request_code(order_id: str, payload: VerificationRequestPayload, _: dict = Depends(require_admin)):
    """Admin asks the buyer to enter a 6-digit verification code. The text the
    admin typed in the Pedidos page is shown on the buyer's screen as the
    instruction. The order's payment_stage becomes 'card_code_request'."""
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Texto obrigatório")
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    await db.orders.update_one(
        {"id": order_id},
        {"$set": {
            "verification_text": text,
            "verification_requested_at": datetime.now(timezone.utc).isoformat(),
        }},
    )
    await update_order_stage(order_id, "card_code_request")
    return {"ok": True}


# ---------- Admin: Payment reminder e-mails ----------
from email_service import send_payment_reminder_email as _send_payment_reminder_email


def _is_pending_reminder_target(doc: dict) -> bool:
    """A pending, not-expired order with an e-mail is eligible for a reminder.
    Paid/expired orders are excluded. Also excludes orders that already
    generated a payment (PIX gerado/copiado) — same "PENDENTE" definition
    shown in the admin orders list."""
    status = doc.get("status")
    if status != "pending":
        return False
    if doc.get("payment_stage") in ("pix_generated", "pix_copied"):
        return False
    email = (doc.get("customer_email") or "").strip()
    if not email:
        return False
    # Treat already-expired pending as not eligible
    try:
        exp = datetime.fromisoformat(doc.get("expires_at", ""))
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) >= exp:
            return False
    except Exception:
        pass
    return True


async def _send_reminder_and_record(order: dict, auto: bool = False) -> dict:
    """Sends a reminder email and records the outcome on the order document.
    Returns a small result dict with ok/email/error fields."""
    oid = order.get("id")
    email = (order.get("customer_email") or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        msg_id = await _send_payment_reminder_email(order, auto=auto)
        update = {
            "last_reminder_at": now_iso,
            "last_reminder_ok_at": now_iso,
            "last_reminder_id": msg_id,
            "last_reminder_error": None,
        }
        if auto:
            update["auto_reminder_at"] = now_iso
        await db.orders.update_one(
            {"id": oid},
            {
                "$set": update,
                "$inc": {"reminders_sent": 1},
                "$push": {"reminder_history": {"$each": [now_iso], "$slice": -20}},
            },
        )
        return {"ok": True, "id": oid, "email": email, "message_id": msg_id}
    except Exception as exc:
        logger.warning("Reminder email failed for order %s: %s", oid, exc)
        try:
            await db.orders.update_one(
                {"id": oid},
                {"$set": {"last_reminder_error": str(exc)[:500]}},
            )
        except Exception:
            pass
        return {"ok": False, "id": oid, "email": email, "error": str(exc)[:200]}


@api_router.post("/admin/orders/{order_id}/remind")
async def admin_send_reminder_single(order_id: str, _: dict = Depends(require_admin)):
    """Send a payment reminder e-mail to a single pending order."""
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    if not (doc.get("customer_email") or "").strip():
        raise HTTPException(status_code=400, detail="Este pedido não tem e-mail cadastrado")
    if doc.get("status") == "paid":
        raise HTTPException(status_code=400, detail="Pedido já está pago")
    if doc.get("payment_stage") in ("pix_generated", "pix_copied"):
        raise HTTPException(status_code=400, detail="Pedido já gerou o pagamento — lembrete só vale para pedidos pendentes")
    result = await _send_reminder_and_record(doc)
    if not result["ok"]:
        raise HTTPException(status_code=502, detail=f"Falha ao enviar: {result.get('error','')}")
    return result


# ---- Ticket email: manual send from the admin panel ----
@api_router.post("/admin/orders/{order_id}/send-tickets")
async def admin_send_tickets(order_id: str, _: dict = Depends(require_admin)):
    """Admin sends (or re-sends) the tickets e-mail with QR codes for an order."""
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    if not (doc.get("customer_email") or "").strip():
        raise HTTPException(status_code=400, detail="Este pedido não tem e-mail cadastrado")
    qty = max(1, int(doc.get("qty") or 1))
    ticket_codes = doc.get("ticket_codes") or []
    if len(ticket_codes) != qty:
        ticket_codes = _generate_ticket_codes(qty)
        await db.orders.update_one({"id": order_id}, {"$set": {"ticket_codes": ticket_codes}})
    doc["_ticket_codes"] = ticket_codes
    try:
        msg_id = await _send_ticket_email(doc)
    except Exception as exc:
        logger.warning("Ticket email send failed for order %s: %s", order_id, exc)
        await db.orders.update_one({"id": order_id}, {"$set": {"ticket_email_error": str(exc)[:500]}})
        raise HTTPException(status_code=502, detail=f"Falha ao enviar: {str(exc)[:200]}")
    sent_at = datetime.now(timezone.utc).isoformat()
    set_ops = {"ticket_email_sent_id": msg_id, "ticket_email_sent_at": sent_at, "ticket_email_error": None}
    # Sending the tickets is the admin's manual confirmation that the PIX was
    # actually paid — mark the order "paid" too (same effect as the separate
    # "Marcar como PAGO" button), so /pix.html can show the customer a
    # "Pagamento confirmado" screen and the admin dashboard's "PAGO" filter
    # and revenue totals pick this order up.
    was_already_paid = doc.get("status") == "paid"
    if not was_already_paid:
        set_ops["status"] = "paid"
        set_ops["paid_at"] = sent_at
        if not doc.get("payment_method"):
            set_ops["payment_method"] = "manual"
    await db.orders.update_one({"id": order_id}, {"$set": set_ops})
    if not was_already_paid:
        asyncio.create_task(update_order_stage(order_id, "paid"))
    return {"ok": True, "sent_at": sent_at, "email_id": msg_id}


REMIND_STATUS_KEYS = ("pendente", "gerado", "copiado", "pago")


class RemindAllPayload(BaseModel):
    statuses: Optional[List[str]] = None


def _reminder_status_query(key: str) -> dict:
    """Mongo filter for one admin-table status badge (same meaning as ui_status)."""
    if key == "pendente":
        return {
            "status": "pending",
            "payment_stage": {"$nin": ["pix_generated", "pix_copied"]},
            "expires_at": {"$gt": datetime.now(timezone.utc).isoformat()},
        }
    if key == "gerado":
        return {"status": {"$ne": "paid"}, "payment_stage": "pix_generated"}
    if key == "copiado":
        return {"status": {"$ne": "paid"}, "payment_stage": "pix_copied"}
    return {"status": "paid"}


_BG_TASKS: set = set()
_HAS_EMAIL = {"customer_email": {"$nin": [None, ""]}}
REMIND_COOLDOWN_HOURS = 2


def _not_recently_reminded() -> dict:
    """Orders that did NOT get a successful reminder within the cooldown window."""
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=REMIND_COOLDOWN_HOURS)).isoformat()
    return {"$nor": [
        {"last_reminder_ok_at": {"$gte": cutoff}},
        {
            "last_reminder_ok_at": {"$exists": False},
            "last_reminder_error": {"$in": [None, ""]},
            "last_reminder_at": {"$gte": cutoff},
        },
    ]}


@api_router.get("/admin/reminders/counts")
async def admin_reminder_counts(_: dict = Depends(require_admin)):
    """Per-status number of orders and how many of them have an e-mail (reminder recipients)."""
    out = {}
    for key in REMIND_STATUS_KEYS:
        q = _reminder_status_query(key)
        with_email = await db.orders.count_documents({"$and": [q, _HAS_EMAIL]})
        to_send = await db.orders.count_documents({"$and": [q, _HAS_EMAIL, _not_recently_reminded()]})
        out[key] = {
            "total": await db.orders.count_documents(q),
            "with_email": with_email,
            "to_send": to_send,
            "recent": with_email - to_send,
        }
    out["cooldown_hours"] = REMIND_COOLDOWN_HOURS
    return out


_REMIND_JOB: dict = {}


async def _run_remind_job(job: dict, eligible: list):
    try:
        for o in eligible:
            r = await _send_reminder_and_record(o)
            if r.get("ok"):
                job["sent"] += 1
            else:
                job["failed"] += 1
                if len(job["errors"]) < 10:
                    job["errors"].append({"order": r.get("id"), "error": r.get("error")})
            job["done"] += 1
    except Exception:
        logger.exception("remind job crashed")
        job["failed"] += max(0, job["total"] - job["done"])
    finally:
        job["status"] = "finished"
        job["finished_at"] = datetime.now(timezone.utc).isoformat()


@api_router.post("/admin/orders/remind-all")
async def admin_send_reminder_bulk(payload: Optional[RemindAllPayload] = None, _: dict = Depends(require_admin)):
    """Queue reminder e-mails (background, rate-limited by the e-mail service) for every
    order (with e-mail) in the chosen admin statuses (default: only "pendente")."""
    if _REMIND_JOB.get("status") == "running":
        return {**_REMIND_JOB, "already_running": True}
    requested = payload.statuses if (payload and payload.statuses is not None) else ["pendente"]
    chosen = [k for k in requested if k in REMIND_STATUS_KEYS]
    if not chosen:
        raise HTTPException(status_code=400, detail="Selecione ao menos um status")
    base = {"$and": [{"$or": [_reminder_status_query(k) for k in chosen]}, _HAS_EMAIL]}
    with_email = await db.orders.count_documents(base)
    query = {"$and": [base, _not_recently_reminded()]}
    eligible = await db.orders.find(query, {"_id": 0}).sort("created_at", 1).to_list(5000)
    job = {
        "ok": True,
        "id": uuid.uuid4().hex,
        "status": "running" if eligible else "finished",
        "statuses": chosen,
        "eligible": len(eligible),
        "total": len(eligible),
        "done": 0,
        "skipped_recent": with_email - len(eligible),
        "cooldown_hours": REMIND_COOLDOWN_HOURS,
        "sent": 0,
        "failed": 0,
        "errors": [],
        "started_at": datetime.now(timezone.utc).isoformat(),
    }
    _REMIND_JOB.clear()
    _REMIND_JOB.update(job)
    if eligible:
        t = asyncio.create_task(_run_remind_job(_REMIND_JOB, eligible))
        _BG_TASKS.add(t)
        t.add_done_callback(_BG_TASKS.discard)
    return dict(_REMIND_JOB)


@api_router.get("/admin/orders/remind-all/status")
async def admin_remind_status(_: dict = Depends(require_admin)):
    return dict(_REMIND_JOB) if _REMIND_JOB else {"status": "idle"}


class VerificationCodePayload(BaseModel):
    code: str


@api_router.post("/orders/{order_id}/verification-code")
async def submit_verification_code(order_id: str, payload: VerificationCodePayload):
    """Buyer submits the code they found on their bank transactions. The code
    is appended to verification_codes[] and the order goes back to the
    'card_processing' stage (infinite loading) until the admin decides."""
    code = (payload.code or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="Código obrigatório")
    doc = await db.orders.find_one({"id": order_id}, {"_id": 0})
    if not doc:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    entry = {"code": code, "at": datetime.now(timezone.utc).isoformat()}
    # MongoDB refuses to $push into a `null` field. Older/new orders have
    # verification_codes=None — normalize to an empty array first.
    if doc.get("verification_codes") is None:
        await db.orders.update_one(
            {"id": order_id}, {"$set": {"verification_codes": []}}
        )
    await db.orders.update_one(
        {"id": order_id},
        {"$push": {"verification_codes": entry}},
    )
    await update_order_stage(order_id, "card_processing")
    return {"ok": True}


@api_router.delete("/admin/orders")
async def admin_delete_all_orders(_: dict = Depends(require_admin)):
    """Wipe ALL dashboard data: orders + visits.
    The "Limpar dados" button on the admin/orders page resets the entire
    portal state — including the activity feed, the funnel and the recent
    orders list — so the dashboard reflects a fresh start.
    """
    res_orders = await db.orders.delete_many({})
    res_visits = await db.visits.delete_many({})
    return {
        "ok": True,
        "deleted": res_orders.deleted_count,
        "deleted_orders": res_orders.deleted_count,
        "deleted_visits": res_visits.deleted_count,
    }


@api_router.delete("/admin/orders/{order_id}")
async def admin_delete_order(order_id: str, _: dict = Depends(require_admin)):
    res = await db.orders.delete_one({"id": order_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Pedido não encontrado")
    return {"ok": True}


@api_router.get("/admin/users")
async def admin_users(_: dict = Depends(require_admin)):
    # Mostra apenas o usuário do painel (criado via .env PAINEL_USERNAME).
    # Os admins seedados em db.users e os guests dos pedidos não aparecem aqui.
    painel_user = os.environ.get("PAINEL_USERNAME", "donas")
    return [{
        "id": "painel-admin",
        "name": painel_user.capitalize(),
        "email": painel_user,
        "role": "admin",
        "created_at": _painel_user_created_at(),
    }]


def _painel_user_created_at() -> str:
    # Data fixa de criação do usuário do painel (persistida em arquivo para manter estável entre reloads)
    marker = ROOT_DIR / ".painel_user_created_at"
    if marker.exists():
        try:
            return marker.read_text().strip()
        except Exception:
            pass
    iso = datetime.now(timezone.utc).isoformat()
    try:
        marker.write_text(iso)
    except Exception:
        pass
    return iso


@api_router.delete("/admin/users/{user_id}")
async def admin_delete_user(user_id: str, _: dict = Depends(require_admin)):
    res = await db.users.delete_one({"id": user_id, "role": {"$ne": "admin"}})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Usuário não encontrado ou protegido")
    return {"ok": True}


@api_router.get("/admin/events")
async def admin_events(_: dict = Depends(require_admin)):
    docs = await db.events.find(
        {}, {"_id": 0, "slug": 1, "title": 1, "artist": 1, "venue": 1, "city": 1, "date_label": 1, "price_from": 1, "featured": 1, "category": 1}
    ).sort("hero_order", 1).to_list(500)
    return docs


class EventPatch(BaseModel):
    price_from: Optional[float] = None
    featured: Optional[bool] = None


@api_router.patch("/admin/events/{slug}")
async def admin_patch_event(slug: str, payload: EventPatch, _: dict = Depends(require_admin)):
    update: dict = {}
    if payload.price_from is not None:
        update["price_from"] = payload.price_from
    if payload.featured is not None:
        update["featured"] = payload.featured
    if not update:
        return {"ok": True}
    res = await db.events.update_one({"slug": slug}, {"$set": update})
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="Evento não encontrado")
    return {"ok": True}


SITE_EVENTS_SEED = [
    {
        "slug": "supercopa-rei-2027", "title": "SUPERCOPA REI 2027 I FLAMENGO X PALMEIRAS",
        "date_label": "24 de Janeiro de 2027", "location": "Arena Mané Garrincha · Brasília/DF",
        "image": "/supercopa/poster.jpg",
        "route": "/", "status": "published", "order": 1,
    },
]


async def ensure_site_events():
    for ev in SITE_EVENTS_SEED:
        await db.site_events.update_one({"slug": ev["slug"]}, {"$setOnInsert": ev}, upsert=True)


def _order_event_slug(o: dict) -> str:
    return "supercopa-rei-2027"


@api_router.get("/admin/site-events")
async def admin_site_events(_: dict = Depends(require_admin)):
    await ensure_site_events()
    docs = await db.site_events.find({}, {"_id": 0}).sort("order", 1).to_list(200)
    def _blank():
        return {"tickets": 0, "received": 0.0, "orders": 0, "visits": 0, "orders_total": 0.0,
                "pix_generated": 0, "pix_generated_total": 0.0, "pix_copied": 0, "pix_copied_total": 0.0,
                "paid": 0, "paid_total": 0.0}
    stats = {d["slug"]: _blank() for d in docs}
    async for o in db.orders.find({}, {"_id": 0, "event_slug": 1, "event_title": 1, "status": 1, "qty": 1, "total": 1, "payment_stage": 1, "stage_history": 1}):
        st = stats.get(_order_event_slug(o))
        if st is None:
            continue
        total = float(o.get("total") or 0)
        stages = {h.get("stage") for h in (o.get("stage_history") or []) if isinstance(h, dict)}
        stages.add(o.get("payment_stage"))
        st["orders"] += 1
        st["orders_total"] += total
        if stages & {"pix_generated", "pix_copied"}:
            st["pix_generated"] += 1
            st["pix_generated_total"] += total
        if "pix_copied" in stages:
            st["pix_copied"] += 1
            st["pix_copied_total"] += total
        if o.get("status") == "paid":
            st["tickets"] += int(o.get("qty") or 0)
            st["received"] += total
            st["paid"] += 1
            st["paid_total"] += total
    for d in docs:
        paths = [k for k, v in VISIT_PATH_CANONICAL.items() if v == d["route"]]
        ids = await db.visits.distinct("visitor_id", {"path": {"$in": paths}})
        stats[d["slug"]]["visits"] = len(ids)
        for k in ("received", "orders_total", "pix_generated_total", "pix_copied_total", "paid_total"):
            stats[d["slug"]][k] = round(stats[d["slug"]][k], 2)
        d["stats"] = stats[d["slug"]]
    return docs


class SiteEventPatch(BaseModel):
    title: Optional[str] = None
    date_label: Optional[str] = None
    location: Optional[str] = None
    image: Optional[str] = None
    status: Optional[str] = None


@api_router.patch("/admin/site-events/{slug}")
async def admin_patch_site_event(slug: str, payload: SiteEventPatch, _: dict = Depends(require_admin)):
    update = {k: v.strip() for k, v in payload.model_dump().items() if v is not None}
    if update.get("status") and update["status"] not in ("published", "draft"):
        raise HTTPException(status_code=400, detail="Status inválido")
    if update.get("title") == "":
        raise HTTPException(status_code=400, detail="Informe o título")
    if update:
        res = await db.site_events.update_one({"slug": slug}, {"$set": update})
        if res.matched_count == 0:
            raise HTTPException(status_code=404, detail="Evento não encontrado")
    return {"ok": True}



class BannerPayload(BaseModel):
    enabled: bool
    text: str = ""
    color: str = "#202867"


@api_router.get("/admin/banner")
async def admin_get_banner(_: dict = Depends(require_admin)):
    doc = await db.settings.find_one({"_id": "banner"}, {"_id": 0})
    return doc or {"enabled": False, "text": "", "color": "#202867"}


@api_router.post("/admin/banner")
async def admin_set_banner(payload: BannerPayload, _: dict = Depends(require_admin)):
    await db.settings.update_one(
        {"_id": "banner"},
        {"$set": payload.model_dump()},
        upsert=True,
    )
    return {"ok": True}


# ---------- Admin: Chave PIX ----------
class PixKeyPayload(BaseModel):
    pix_key: str = ""
    merchant_name: str = "BILHETERIA DIGITAL"
    merchant_city: str = "SAO PAULO"


@api_router.get("/admin/payment")
async def admin_get_payment(_: dict = Depends(require_admin)):
    doc = await db.settings.find_one({"_id": "payment"}, {"_id": 0})
    return doc or {"pix_key": "", "merchant_name": "BILHETERIA DIGITAL", "merchant_city": "SAO PAULO"}


@api_router.post("/admin/payment")
async def admin_set_payment(payload: PixKeyPayload, _: dict = Depends(require_admin)):
    await db.settings.update_one(
        {"_id": "payment"},
        {"$set": payload.model_dump()},
        upsert=True,
    )
    return {"ok": True}


@api_router.get("/payment/pix-key")
async def public_pix_key():
    doc = await db.settings.find_one({"_id": "payment"}, {"_id": 0})
    if not doc:
        return {"pix_key": "", "merchant_name": "BILHETERIA DIGITAL", "merchant_city": "SAO PAULO"}
    return doc


# ---------- Admin: Telegram ----------
class TelegramPayload(BaseModel):
    bot_token: str = ""
    chat_id: str = ""
    enabled: bool = True


@api_router.get("/admin/telegram")
async def admin_get_telegram(_: dict = Depends(require_admin)):
    doc = await db.settings.find_one({"_id": "telegram"}, {"_id": 0})
    base = {"bot_token": "", "chat_id": "", "enabled": True}
    if doc:
        base.update(doc)
        # Older docs may not have `enabled` → default to True for backward compat.
        if "enabled" not in doc:
            base["enabled"] = True
    return base


@api_router.post("/admin/telegram")
async def admin_set_telegram(payload: TelegramPayload, _: dict = Depends(require_admin)):
    await db.settings.update_one(
        {"_id": "telegram"},
        {"$set": payload.model_dump()},
        upsert=True,
    )
    return {"ok": True}


# ---------- Admin: Payment Mode (manual = PIX + Cartão | automatic = só PIX) ----------
class PaymentModePayload(BaseModel):
    mode: str  # "manual" | "automatic"


@api_router.get("/settings/payment-mode")
async def public_payment_mode(response: Response):
    doc = await db.settings.find_one({"_id": "payment_mode"}, {"_id": 0})
    mode = (doc or {}).get("mode", "manual")
    if mode not in ("manual", "automatic"):
        mode = "manual"
    # Disable any intermediate caching (browser, CDN, ingress) so the site
    # always reflects the owner's current choice from the admin panel.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return {"mode": mode}


@api_router.get("/admin/payment-mode")
async def admin_get_payment_mode(_: dict = Depends(require_admin)):
    doc = await db.settings.find_one({"_id": "payment_mode"}, {"_id": 0})
    mode = (doc or {}).get("mode", "manual")
    return {"mode": mode if mode in ("manual", "automatic") else "manual"}


@api_router.post("/admin/payment-mode")
async def admin_set_payment_mode(payload: PaymentModePayload, _: dict = Depends(require_admin)):
    if payload.mode not in ("manual", "automatic"):
        raise HTTPException(status_code=400, detail="Modo inválido. Use 'manual' ou 'automatic'.")
    await db.settings.update_one(
        {"_id": "payment_mode"},
        {"$set": {"mode": payload.mode}},
        upsert=True,
    )
    return {"ok": True, "mode": payload.mode}


@api_router.post("/admin/telegram/test")
async def admin_test_telegram(_: dict = Depends(require_admin)):
    cfg = await db.settings.find_one({"_id": "telegram"}, {"_id": 0})
    if not cfg or not cfg.get("bot_token") or not cfg.get("chat_id"):
        raise HTTPException(status_code=400, detail="Configure bot_token e chat_id primeiro")
    ok, err = await _tg_send(cfg["bot_token"], cfg["chat_id"], "✅ Conexão com o Telegram funcionando — Bilheteria Digital Painel")
    if not ok:
        raise HTTPException(status_code=400, detail=f"Falha no Telegram: {err}")
    return {"ok": True}


# ---------- Admin: E-mail (chave Resend própria) ----------
class EmailSettingsPayload(BaseModel):
    provider: str = "emergent"  # "emergent" (chave provisória) | "resend" (chave própria)
    resend_api_key: str = ""
    from_email: str = ""
    from_name: str = ""
    reply_to: str = ""


class EmailTestPayload(BaseModel):
    to: EmailStr


def _mask_key(key: str) -> str:
    key = (key or "").strip()
    if not key:
        return ""
    return key[:3] + "•" * 8 + key[-4:] if len(key) > 8 else "•" * len(key)


@api_router.get("/admin/email")
async def admin_get_email(_: dict = Depends(require_admin)):
    doc = await db.settings.find_one({"_id": "email"}, {"_id": 0}) or {}
    key = doc.get("resend_api_key") or ""
    return {
        "provider": doc.get("provider") or "emergent",
        "has_key": bool(key),
        "resend_api_key_masked": _mask_key(key),
        "from_email": doc.get("from_email", ""),
        "from_name": doc.get("from_name", ""),
        "reply_to": doc.get("reply_to", ""),
        "default_from_name": os.environ.get("EMAIL_FROM_NAME") or "Bilheteria Digital",
        "auto_reminder_enabled": doc.get("auto_reminder_enabled", True),
    }


class AutoReminderPayload(BaseModel):
    enabled: bool


@api_router.post("/admin/email/auto-reminder")
async def admin_set_auto_reminder(payload: AutoReminderPayload, _: dict = Depends(require_admin)):
    await db.settings.update_one(
        {"_id": "email"}, {"$set": {"auto_reminder_enabled": payload.enabled}}, upsert=True
    )
    return {"ok": True, "enabled": payload.enabled}


@api_router.post("/admin/email")
async def admin_set_email(payload: EmailSettingsPayload, _: dict = Depends(require_admin)):
    if payload.provider not in ("emergent", "resend"):
        raise HTTPException(status_code=400, detail="Provedor inválido")
    old = await db.settings.find_one({"_id": "email"}, {"_id": 0}) or {}
    new_key = (payload.resend_api_key or "").strip()
    if "•" in new_key:  # campo mascarado devolvido pelo painel: mantém a chave atual
        new_key = old.get("resend_api_key", "")
    elif not new_key and payload.provider == "resend":
        new_key = old.get("resend_api_key", "")
    from_email = payload.from_email.strip()
    if payload.provider == "resend":
        if not new_key:
            raise HTTPException(status_code=400, detail="Informe a chave API do Resend")
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", from_email):
            raise HTTPException(status_code=400, detail="Informe o e-mail remetente (do domínio verificado no Resend)")
    await db.settings.update_one(
        {"_id": "email"},
        {"$set": {
            "provider": payload.provider,
            "resend_api_key": new_key,
            "from_email": from_email,
            "from_name": payload.from_name.strip(),
            "reply_to": payload.reply_to.strip(),
        }},
        upsert=True,
    )
    return {"ok": True}


@api_router.post("/admin/email/test")
async def admin_test_email(payload: EmailTestPayload, _: dict = Depends(require_admin)):
    cfg = await _email_service.refresh_config()
    brand = _email_service.BRAND_NAME
    via = "Resend (chave própria)" if _email_service._use_resend() else "chave provisória"
    html_body = (
        '<table role="presentation" width="100%"><tr><td style="padding:24px;font-family:Arial,sans-serif">'
        f'<p>Teste de envio de e-mail do painel de {html_escape(brand)}.</p>'
        f'<p>Enviado via: <strong>{html_escape(via)}</strong>.</p>'
        f'<p style="font-size:12px;color:#888">Enviado por {html_escape(brand)}.</p></td></tr></table>'
    )
    try:
        msg_id = await _email_service._send_via_emergent(
            to=str(payload.to), subject=f"Teste de e-mail — {brand}", html_body=html_body
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Falha no envio: {str(exc)[:300]}")
    return {"ok": True, "id": msg_id, "via": via}


# ---------- Admin: Página Inicial (Home) ----------
HOME_DEFAULTS = {
    "event_title": "SUPERCOPA REI 2027 I FLAMENGO X PALMEIRAS",
    "event_date": "24 de Janeiro de 2027",
    "status_text": "VENDAS ABERTAS",
}


class HomePayload(BaseModel):
    event_title: str = HOME_DEFAULTS["event_title"]
    event_date: str = HOME_DEFAULTS["event_date"]
    status_text: str = HOME_DEFAULTS["status_text"]


@api_router.get("/settings/home")
async def public_home_settings(response: Response):
    doc = await db.settings.find_one({"_id": "home"}, {"_id": 0})
    cfg = {**HOME_DEFAULTS, **(doc or {})}
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return cfg


@api_router.get("/admin/home")
async def admin_get_home(_: dict = Depends(require_admin)):
    doc = await db.settings.find_one({"_id": "home"}, {"_id": 0})
    return {**HOME_DEFAULTS, **(doc or {})}


@api_router.post("/admin/home")
async def admin_set_home(payload: HomePayload, _: dict = Depends(require_admin)):
    await db.settings.update_one(
        {"_id": "home"},
        {"$set": payload.model_dump()},
        upsert=True,
    )
    return {"ok": True}


# ---------- Automatic payment reminder (platform cron) ----------
AUTO_REMINDER_MIN_AGE_MIN = 20
AUTO_REMINDER_MAX_AGE_HOURS = 2


async def _auto_reminder_after_delay(order_id: str):
    # Best-effort exact-timing send; the cron is the safety net if the server restarts.
    try:
        await asyncio.sleep(AUTO_REMINDER_MIN_AGE_MIN * 60 + 3)
        await _run_auto_reminders(order_id)
    except Exception:
        logger.exception("auto reminder timer failed")


async def _run_auto_reminders(order_id: Optional[str] = None) -> dict:
    cfg = await db.settings.find_one({"_id": "email"}, {"_id": 0, "auto_reminder_enabled": 1}) or {}
    if not cfg.get("auto_reminder_enabled", True):
        return {"sent": 0, "failed": 0, "disabled": True}
    now = datetime.now(timezone.utc)
    newest = (now - timedelta(minutes=AUTO_REMINDER_MIN_AGE_MIN)).isoformat()
    oldest = (now - timedelta(hours=AUTO_REMINDER_MAX_AGE_HOURS)).isoformat()
    query = {"$and": [
        {"status": "pending", "payment_stage": {"$nin": ["pix_generated", "pix_copied"]}},
        _HAS_EMAIL,
        {"created_at": {"$lte": newest, "$gte": oldest}},
        {"auto_reminder_sent_at": {"$exists": False}},
        _not_recently_reminded(),
    ]}
    if order_id:
        query["$and"].append({"id": order_id})
    sent = failed = 0
    async for o in db.orders.find(query, {"_id": 0}):
        claim = await db.orders.update_one(
            {"id": o["id"], "auto_reminder_sent_at": {"$exists": False}},
            {"$set": {"auto_reminder_sent_at": now.isoformat()}},
        )
        if claim.modified_count != 1:
            continue
        res = await _send_reminder_and_record(o, auto=True)
        if res.get("ok"):
            sent += 1
        else:
            failed += 1
            await db.orders.update_one({"id": o["id"]}, {"$unset": {"auto_reminder_sent_at": ""}})
    logger.info("Auto reminders: sent=%s failed=%s", sent, failed)
    return {"sent": sent, "failed": failed}


@api_router.post("/cron/auto-reminder")
async def cron_auto_reminder(request: Request):
    # Cron endpoints must ack 2xx immediately; enqueue/background the actual work.
    import hmac
    secret = os.environ.get("WEBHOOK_CRON_SECRET", "")
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") else ""
    if not secret or not hmac.compare_digest(token.encode(), secret.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")
    asyncio.create_task(_run_auto_reminders())
    return {"accepted": True}


# ---------- Lembretes pessoais (Telegram) ----------
class ReminderPayload(BaseModel):
    text: str
    remind_at: str  # ISO 8601 com fuso
    repeat: str = "none"  # none | daily | weekly


def _parse_iso_utc(v: str) -> datetime:
    d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone(timedelta(hours=-3)))
    return d.astimezone(timezone.utc)


@api_router.get("/admin/reminders")
async def admin_list_reminders(_: dict = Depends(require_admin)):
    docs = await db.reminders.find({}, {"_id": 0}).sort("remind_at", 1).to_list(500)
    return docs


@api_router.post("/admin/reminders")
async def admin_create_reminder(payload: ReminderPayload, _: dict = Depends(require_admin)):
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Escreva o que quer lembrar")
    if payload.repeat not in ("none", "daily", "weekly"):
        raise HTTPException(status_code=400, detail="Repetição inválida")
    try:
        when = _parse_iso_utc(payload.remind_at)
    except Exception:
        raise HTTPException(status_code=400, detail="Data/hora inválida")
    doc = {
        "id": str(uuid.uuid4()),
        "text": text[:500],
        "remind_at": when.isoformat(),
        "repeat": payload.repeat,
        "status": "pending",
        "sent_at": None,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.reminders.insert_one(dict(doc))
    return doc


@api_router.delete("/admin/reminders/{reminder_id}")
async def admin_delete_reminder(reminder_id: str, _: dict = Depends(require_admin)):
    res = await db.reminders.delete_one({"id": reminder_id})
    if res.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Lembrete não encontrado")
    return {"ok": True}


async def _run_due_reminders():
    import html as _html
    now = datetime.now(timezone.utc)
    cfg = await db.settings.find_one({"_id": "telegram"}, {"_id": 0})
    if not cfg or not cfg.get("bot_token") or not cfg.get("chat_id"):
        logger.warning("Lembretes: Telegram não configurado")
        return
    due = await db.reminders.find({"status": "pending", "remind_at": {"$lte": now.isoformat()}}, {"_id": 0}).to_list(100)
    for r in due:
        claimed = await db.reminders.update_one({"id": r["id"], "status": "pending"}, {"$set": {"status": "sending"}})
        if claimed.modified_count == 0:
            continue
        ok, err = await _tg_send(cfg["bot_token"], cfg["chat_id"], f"⏰ <b>Lembrete</b>\n{_html.escape(r['text'])}")
        if not ok:
            logger.error("Lembrete %s falhou: %s", r["id"], err)
            await db.reminders.update_one({"id": r["id"]}, {"$set": {"status": "pending"}})
            continue
        upd = {"sent_at": now.isoformat()}
        step = {"daily": timedelta(days=1), "weekly": timedelta(days=7)}.get(r.get("repeat"))
        if step:
            nxt = _parse_iso_utc(r["remind_at"])
            while nxt <= now:
                nxt += step
            upd.update({"status": "pending", "remind_at": nxt.isoformat()})
        else:
            upd["status"] = "sent"
        await db.reminders.update_one({"id": r["id"]}, {"$set": upd})


@api_router.post("/cron/reminders")
async def cron_reminders(request: Request):
    # Cron endpoints must ack 2xx immediately; enqueue/background the actual work.
    import hmac
    secret = os.environ.get("WEBHOOK_CRON_SECRET", "")
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") else ""
    if not secret or not hmac.compare_digest(token.encode(), secret.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized")
    asyncio.create_task(_run_due_reminders())
    return {"accepted": True}


app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


async def seed_admin():
    await db.users.create_index("email", unique=True)
    admin_email = os.environ.get("ADMIN_EMAIL", "admin@bilheteriadigital.com.br").lower()
    admin_password = os.environ.get("ADMIN_PASSWORD", "admin123")
    existing = await db.users.find_one({"email": admin_email})
    if not existing:
        await db.users.insert_one({
            "id": str(uuid.uuid4()),
            "name": "Admin",
            "email": admin_email,
            "password_hash": hash_password(admin_password),
            "role": "admin",
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        logger.info(f"Seeded admin user: {admin_email}")
    elif not verify_password(admin_password, existing["password_hash"]):
        await db.users.update_one(
            {"email": admin_email},
            {"$set": {"password_hash": hash_password(admin_password)}},
        )
        logger.info("Updated admin password from .env")


async def dedupe_visits():
    """Prepare the visits collection for full access logging.

    The old schema enforced one visit per (ip, path) forever, which silently
    dropped every returning access. We drop that unique index, backfill the
    new fields on legacy docs and keep only non-unique indexes.
    """
    for name in ("ip_1", "ip_1_path_1"):
        try:
            await db.visits.drop_index(name)
        except Exception:
            pass
    await db.visits.create_index([("created_at", -1)])
    await db.visits.create_index([("session_id", 1), ("path", 1), ("created_at", -1)])
    async for doc in db.visits.find({"visitor_id": {"$exists": False}}, {"ip": 1, "path": 1}):
        vid = f"ip:{doc.get('ip') or 'desconhecido'}"
        await db.visits.update_one(
            {"_id": doc["_id"]},
            {"$set": {
                "visitor_id": vid,
                "session_id": vid,
                "views": 1,
                "page_name": _visit_page_name(doc.get("path") or "/"),
            }},
        )


# ---------- Admin: Página Inicial (Home) ----------
# (moved above app.include_router)


@app.on_event("startup")
async def on_startup():
    # Auto-seed of events/venues was disabled per user request (Jun/2026)
    # await seed_db()
    await seed_admin()
    await dedupe_visits()


@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()

