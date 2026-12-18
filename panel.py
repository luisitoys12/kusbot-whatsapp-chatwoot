"""
Panel de administración de contenido para KusBot.

Permite cargar promociones, campañas de marketing, avisos, noticias y programación
que el bot usa como contexto vigente al responder los mensajes que llegan por el
webhook de Chatwoot.

Rutas principales:
    GET  /panel                      -> interfaz del panel (requiere sesión)
    GET  /panel/login                -> formulario de acceso
    POST /panel/login                -> inicia sesión (cookie firmada)
    POST /panel/logout               -> cierra sesión
    GET  /panel/api/meta             -> categorías y fecha de hoy
    GET  /panel/api/items            -> lista de publicaciones
    POST /panel/api/items            -> crea publicación
    PUT  /panel/api/items/{id}       -> actualiza publicación
    DELETE /panel/api/items/{id}     -> elimina publicación

Autenticación:
    - Navegador: cookie HttpOnly firmada (se obtiene en /panel/login con ADMIN_PASSWORD).
    - Scripts/curl: header "X-Admin-Token: <ADMIN_PASSWORD>".
"""

import hashlib
import hmac
import html
import os
import time
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

import content_store

router = APIRouter(prefix="/panel", tags=["panel"])

COOKIE_NAME = "kusbot_panel"
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


# ======== CONFIGURACIÓN / SESIÓN ========
def admin_password() -> str:
    return os.getenv("ADMIN_PASSWORD", "")


def _session_hours() -> float:
    try:
        return max(0.1, float(os.getenv("PANEL_SESSION_HOURS", "12")))
    except ValueError:
        return 12.0


def _cookie_secure() -> bool:
    return os.getenv("PANEL_COOKIE_SECURE", "false").strip().lower() in ("1", "true", "yes", "si", "sí")


def _signing_key() -> bytes:
    secret = os.getenv("ADMIN_SESSION_SECRET", "") or admin_password()
    return hashlib.sha256(("kusbot-panel:" + secret).encode("utf-8")).digest()


def _make_session_token() -> str:
    expiry = int(time.time() + _session_hours() * 3600)
    signature = hmac.new(_signing_key(), f"panel:{expiry}".encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{expiry}.{signature}"


def _verify_session_token(token: str) -> bool:
    try:
        expiry_raw, signature = token.split(".", 1)
        expiry = int(expiry_raw)
    except (ValueError, AttributeError):
        return False
    if expiry < int(time.time()):
        return False
    expected = hmac.new(_signing_key(), f"panel:{expiry}".encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def _cookie_authenticated(request: Request) -> bool:
    token = request.cookies.get(COOKIE_NAME, "")
    return bool(token) and _verify_session_token(token)


def require_api_auth(request: Request) -> None:
    """Autoriza llamadas al API del panel (token por header o cookie de sesión)."""
    password = admin_password()
    if not password:
        raise HTTPException(
            status_code=503,
            detail="Panel deshabilitado: configura ADMIN_PASSWORD en el archivo .env",
        )

    header_token = request.headers.get("X-Admin-Token")
    if header_token is not None:
        if hmac.compare_digest(header_token.encode("utf-8"), password.encode("utf-8")):
            return
        raise HTTPException(status_code=401, detail="Token de administración inválido")

    if not _cookie_authenticated(request):
        raise HTTPException(status_code=401, detail="No autenticado")

    # Protección CSRF básica: las mutaciones con cookie exigen un header que un
    # formulario cross-site no puede enviar.
    if request.method.upper() not in ("GET", "HEAD", "OPTIONS"):
        if request.headers.get("X-Requested-With") != "panel":
            raise HTTPException(status_code=403, detail="Solicitud no permitida")


# ======== MODELOS ========
class ItemPayload(BaseModel):
    category: str
    title: str
    body: str
    valid_from: Optional[str] = None
    valid_until: Optional[str] = None
    active: bool = True


# ======== VISTAS HTML ========
def _read_template(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


def _render_login(error: str = "", disabled: bool = False) -> str:
    page = _read_template("login.html")
    error_html = ""
    if disabled:
        error_html = (
            '<div class="alert">Panel deshabilitado: configura <code>ADMIN_PASSWORD</code> '
            "en el archivo <code>.env</code> y reinicia el servidor.</div>"
        )
    elif error:
        error_html = f'<div class="alert">{html.escape(error)}</div>'
    return page.replace("<!--ERROR-->", error_html)


@router.get("", response_class=HTMLResponse)
async def panel_home(request: Request):
    if not admin_password():
        return HTMLResponse(_render_login(disabled=True), status_code=503)
    if not _cookie_authenticated(request):
        return RedirectResponse(url="/panel/login", status_code=303)
    return HTMLResponse(_read_template("panel.html"))


@router.get("/login", response_class=HTMLResponse)
async def panel_login_form(request: Request):
    if not admin_password():
        return HTMLResponse(_render_login(disabled=True), status_code=503)
    if _cookie_authenticated(request):
        return RedirectResponse(url="/panel", status_code=303)
    return HTMLResponse(_render_login())


@router.post("/login")
async def panel_login(request: Request):
    password = admin_password()
    if not password:
        return HTMLResponse(_render_login(disabled=True), status_code=503)

    raw_body = (await request.body()).decode("utf-8", errors="replace")
    form = parse_qs(raw_body)
    provided = (form.get("password") or [""])[0]

    if not hmac.compare_digest(provided.encode("utf-8"), password.encode("utf-8")):
        return HTMLResponse(_render_login(error="Contraseña incorrecta. Inténtalo de nuevo."), status_code=401)

    response = RedirectResponse(url="/panel", status_code=303)
    response.set_cookie(
        key=COOKIE_NAME,
        value=_make_session_token(),
        max_age=int(_session_hours() * 3600),
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(),
        path="/panel",
    )
    return response


@router.post("/logout")
async def panel_logout():
    response = RedirectResponse(url="/panel/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/panel")
    return response


# ======== API JSON ========
@router.get("/api/meta")
async def api_meta(_: None = Depends(require_api_auth)):
    return {
        "categories": [{"key": key, "label": label} for key, label in content_store.CATEGORIES.items()],
        "today": date.today().isoformat(),
        "max_title": content_store.MAX_TITLE,
        "max_body": content_store.MAX_BODY,
    }


@router.get("/api/items")
async def api_list_items(
    category: Optional[str] = None,
    active: Optional[bool] = None,
    _: None = Depends(require_api_auth),
):
    if category and category not in content_store.CATEGORIES:
        raise HTTPException(status_code=422, detail="Categoría inválida")
    items = content_store.list_items(category=category, active=active)
    return {"items": items, "total": len(items)}


@router.post("/api/items", status_code=201)
async def api_create_item(payload: ItemPayload, _: None = Depends(require_api_auth)):
    try:
        item = content_store.create_item(payload.model_dump())
    except content_store.ContentError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return item


@router.put("/api/items/{item_id}")
async def api_update_item(item_id: int, payload: ItemPayload, _: None = Depends(require_api_auth)):
    try:
        item = content_store.update_item(item_id, payload.model_dump())
    except content_store.ContentError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not item:
        raise HTTPException(status_code=404, detail="Publicación no encontrada")
    return item


@router.delete("/api/items/{item_id}")
async def api_delete_item(item_id: int, _: None = Depends(require_api_auth)):
    if not content_store.delete_item(item_id):
        raise HTTPException(status_code=404, detail="Publicación no encontrada")
    return {"deleted": True, "id": item_id}
