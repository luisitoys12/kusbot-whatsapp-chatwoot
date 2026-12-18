"""
Peticiones de canciones y dedicatorias para la radio (SQLite, stdlib).

Flujo:
    - El bot detecta una petición en la respuesta del LLM mediante un marcador oculto
      [[PETICION]]{json}[[/PETICION]]; el marcador se quita antes de enviar a Chatwoot.
    - Las peticiones se guardan en /data/peticiones.db (o PETICIONES_DB_PATH).
    - Los locutores abren GET /peticiones/<token>?estado=todas y pueden cambiar el
      estado con POST /peticiones/<token>/estado (formulario HTML o JSON).

Estados:
    - pendiente (inicial)
    - tocada
    - cancelada
"""

import hmac
import html
import json
import logging
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/peticiones", tags=["peticiones"])

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

MARKER_START = "[[PETICION]]"
MARKER_END = "[[/PETICION]]"

ESTADOS: Dict[str, str] = {
    "pendiente": "Pendiente",
    "tocada": "Tocada",
    "cancelada": "Cancelada",
}

FILTROS: List[Tuple[str, str]] = [
    ("pendiente", "Pendientes"),
    ("tocada", "Tocadas"),
    ("cancelada", "Canceladas"),
    ("todas", "Todas"),
]

MAX_CANCION = 200
MAX_ARTISTA = 200
MAX_DEDICATORIA = 500
MAX_SOLICITANTE = 120
MAX_TELEFONO = 40
MAX_IDS = 80

_FILTRO_DEFAULT = "pendiente"
_REFRESH_SECONDS = 30

_MARKER_RE = re.compile(r"\[\[PETICION\]\](.*?)\[\[/PETICION\]\]", re.IGNORECASE | re.DOTALL)
_UNCLOSED_MARKER_RE = re.compile(r"\[\[PETICION\]\].*$", re.IGNORECASE | re.DOTALL)
_ANY_MARKER_RE = re.compile(r"\[\[/?PETICION\]\]", re.IGNORECASE)


class PeticionError(ValueError):
    """Error de validación de una petición."""


# ======== CONFIGURACIÓN / BASE DE DATOS ========
def token_configurado() -> bool:
    return bool(os.getenv("PETICIONES_TOKEN", "").strip())


def _token() -> str:
    return os.getenv("PETICIONES_TOKEN", "").strip()


def _db_path() -> Path:
    """Ruta de la base de peticiones.

    Si PETICIONES_DB_PATH no está definido, se deriva de DB_PATH:
    /data/kusbot.db -> /data/peticiones.db (misma carpeta, compatible con la app vieja).
    """
    explicit = os.getenv("PETICIONES_DB_PATH", "").strip()
    if explicit:
        base = explicit
    else:
        main_db = os.getenv("DB_PATH", "data/kusbot.db").strip() or "data/kusbot.db"
        base = str(Path(main_db).parent / "peticiones.db")
    path = Path(base)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path()), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Crea la tabla de peticiones si no existe (sin tocar bases viejas compatibles)."""
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS peticiones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cancion TEXT NOT NULL,
                artista TEXT NOT NULL DEFAULT '',
                dedicatoria TEXT NOT NULL DEFAULT '',
                solicitante TEXT NOT NULL DEFAULT '',
                telefono TEXT NOT NULL DEFAULT '',
                conversacion_id TEXT NOT NULL DEFAULT '',
                chatwoot_message_id TEXT,
                estado TEXT NOT NULL DEFAULT 'pendiente',
                creado_en TEXT NOT NULL,
                actualizado_en TEXT NOT NULL
            )
            """
        )
        # Compatibilidad con una base /data/peticiones.db creada por una versión vieja:
        # solo agregamos las columnas que falten (nunca borramos ni renombramos nada).
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(peticiones)").fetchall()}
        column_defs = {
            "cancion": "TEXT NOT NULL DEFAULT ''",
            "artista": "TEXT NOT NULL DEFAULT ''",
            "dedicatoria": "TEXT NOT NULL DEFAULT ''",
            "solicitante": "TEXT NOT NULL DEFAULT ''",
            "telefono": "TEXT NOT NULL DEFAULT ''",
            "conversacion_id": "TEXT NOT NULL DEFAULT ''",
            "chatwoot_message_id": "TEXT",
            "estado": "TEXT NOT NULL DEFAULT 'pendiente'",
            "creado_en": "TEXT NOT NULL DEFAULT ''",
            "actualizado_en": "TEXT NOT NULL DEFAULT ''",
        }
        for name, definition in column_defs.items():
            if name not in existing:
                try:
                    conn.execute(f"ALTER TABLE peticiones ADD COLUMN {name} {definition}")
                except sqlite3.OperationalError:
                    # Si la tabla vieja tiene una columna con ese nombre en otra variante,
                    # seguimos; las consultas normales reportarán el problema.
                    logger.warning(f"No se pudo agregar la columna '{name}' a peticiones")
        try:
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_peticiones_mensaje "
                "ON peticiones(chatwoot_message_id) WHERE chatwoot_message_id IS NOT NULL AND chatwoot_message_id <> ''"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_peticiones_estado ON peticiones(estado)")
        except sqlite3.OperationalError:
            logger.warning("No se pudieron crear los índices de peticiones")


# ======== VALIDACIÓN / DATOS ========
def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _clean_str(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    # Los campos de una petición son de una línea (evita saltos raros en el HTML/log).
    text = re.sub(r"\s+", " ", text)
    return text[:max_len].strip()


def validate_peticion(data: Dict[str, Any]) -> Dict[str, Any]:
    """Valida y normaliza los datos extraídos del LLM. Lanza PeticionError si no hay canción."""
    if not isinstance(data, dict):
        raise PeticionError("Datos de petición inválidos")
    cancion = _clean_str(data.get("cancion"), MAX_CANCION)
    if not cancion:
        raise PeticionError("La canción es obligatoria")
    return {
        "cancion": cancion,
        "artista": _clean_str(data.get("artista"), MAX_ARTISTA),
        "dedicatoria": _clean_str(data.get("dedicatoria"), MAX_DEDICATORIA),
        "solicitante": _clean_str(data.get("solicitante"), MAX_SOLICITANTE),
        "estado": "pendiente",
    }


def _normalize_estado_filtro(raw: Any, default: str = _FILTRO_DEFAULT) -> str:
    value = str(raw or "").strip().lower()
    aliases = {
        "": default,
        "todas": "todas",
        "todo": "todas",
        "all": "todas",
        "pendientes": "pendiente",
        "pendiente": "pendiente",
        "pending": "pendiente",
        "tocadas": "tocada",
        "tocada": "tocada",
        "played": "tocada",
        "atendida": "tocada",
        "atendidas": "tocada",
        "canceladas": "cancelada",
        "cancelada": "cancelada",
        "cancelled": "cancelada",
        "canceled": "cancelada",
    }
    return aliases.get(value, default)


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    item = dict(row)
    # Compatibilidad con filas viejas que no tengan alguna columna nueva.
    for key in ("cancion", "artista", "dedicatoria", "solicitante", "telefono", "conversacion_id", "chatwoot_message_id", "creado_en", "actualizado_en"):
        if item.get(key) is None:
            item[key] = ""
    if not item.get("estado"):
        item["estado"] = "pendiente"
    return item


def _get_by_message_id(message_id: str) -> Optional[Dict[str, Any]]:
    if not message_id:
        return None
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM peticiones WHERE chatwoot_message_id = ? LIMIT 1",
            (message_id,),
        ).fetchone()
    return _row_to_dict(row) if row else None


def get_peticion(peticion_id: int) -> Optional[Dict[str, Any]]:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM peticiones WHERE id = ?", (peticion_id,)).fetchone()
    return _row_to_dict(row) if row else None


def registrar_peticion(
    data: Dict[str, Any],
    *,
    contacto_nombre: str = "",
    telefono: str = "",
    conversacion_id: str = "",
    chatwoot_message_id: str = "",
) -> Tuple[Dict[str, Any], bool]:
    """Guarda una petición. Devuelve (petición, creada). Deduplica por mensaje de Chatwoot."""
    clean = validate_peticion(data)
    message_id = _clean_str(chatwoot_message_id, MAX_IDS)
    existing = _get_by_message_id(message_id)
    if existing:
        logger.info(f"Petición duplicada ignorada (mensaje {message_id}): #{existing['id']}")
        return existing, False

    now = _now_iso()
    solicitante = clean["solicitante"] or _clean_str(contacto_nombre, MAX_SOLICITANTE) or "Oyente"
    params = (
        clean["cancion"],
        clean["artista"],
        clean["dedicatoria"],
        solicitante,
        _clean_str(telefono, MAX_TELEFONO),
        _clean_str(conversacion_id, MAX_IDS),
        message_id or None,
        "pendiente",
        now,
        now,
    )
    try:
        with _connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO peticiones (
                    cancion, artista, dedicatoria, solicitante, telefono,
                    conversacion_id, chatwoot_message_id, estado, creado_en, actualizado_en
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                params,
            )
            new_id = int(cur.lastrowid)
    except sqlite3.IntegrityError:
        # Otro proceso pudo insertar el mismo mensaje al mismo tiempo.
        existing = _get_by_message_id(message_id)
        if existing:
            logger.info(f"Petición duplicada ignorada (mensaje {message_id}): #{existing['id']}")
            return existing, False
        raise

    peticion = get_peticion(new_id)
    assert peticion is not None
    detalle_artista = f" de {peticion['artista']}" if peticion["artista"] else ""
    detalle_dedicatoria = f" con dedicatoria: {peticion['dedicatoria']}" if peticion["dedicatoria"] else ""
    logger.info(
        f"Petición registrada #{new_id}: Canción {peticion['cancion']}{detalle_artista}{detalle_dedicatoria}"
    )
    return peticion, True


def list_peticiones(estado: Optional[str] = None, limit: int = 300) -> List[Dict[str, Any]]:
    filtro = _normalize_estado_filtro(estado, default="todas")
    query = "SELECT * FROM peticiones"
    params: List[Any] = []
    if filtro in ESTADOS:
        query += " WHERE estado = ?"
        params.append(filtro)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 1000)))
    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [_row_to_dict(row) for row in rows]


def count_by_estado() -> Dict[str, int]:
    counts = {key: 0 for key in ESTADOS}
    counts["todas"] = 0
    with _connect() as conn:
        rows = conn.execute("SELECT estado, COUNT(*) AS total FROM peticiones GROUP BY estado").fetchall()
    for row in rows:
        estado = str(row["estado"] or "").strip().lower() or "pendiente"
        total = int(row["total"] or 0)
        counts["todas"] += total
        if estado in ESTADOS:
            counts[estado] += total
    return counts


def update_estado(peticion_id: int, estado: str) -> Optional[Dict[str, Any]]:
    nuevo = str(estado or "").strip().lower()
    if nuevo not in ESTADOS:
        raise PeticionError("Estado inválido. Opciones: " + ", ".join(ESTADOS.keys()))
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE peticiones SET estado = ?, actualizado_en = ? WHERE id = ?",
            (nuevo, _now_iso(), peticion_id),
        )
        if cur.rowcount == 0:
            return None
    return get_peticion(peticion_id)


# ======== EXTRACCIÓN DEL MARCADOR DEL LLM ========
def _normalize_llm_peticion(obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not isinstance(obj, dict):
        return None
    def pick(*keys: str) -> Any:
        for key in keys:
            if key in obj and obj[key] not in (None, ""):
                return obj[key]
        return ""
    candidate = {
        "cancion": pick("cancion", "canción", "song", "titulo", "título", "tema", "title"),
        "artista": pick("artista", "artist", "interprete", "intérprete"),
        "dedicatoria": pick("dedicatoria", "dedication", "para"),
        "solicitante": pick("solicitante", "requester", "nombre"),
    }
    try:
        return validate_peticion(candidate)
    except PeticionError:
        return None


def _parse_marker_json(raw: str) -> Optional[Dict[str, Any]]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end < start:
        return None
    try:
        obj = json.loads(text[start:end + 1])
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return _normalize_llm_peticion(obj)


def extract_peticion(text: str) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Separa el marcador oculto de la respuesta del LLM.

    Devuelve (texto_limpio_para_el_cliente, peticion_o_None). Siempre elimina los
    marcadores (aunque el JSON sea inválido) para que nunca lleguen al usuario.
    """
    if not text:
        return "", None

    peticion: Optional[Dict[str, Any]] = None
    had_marker = bool(_MARKER_RE.search(text) or _UNCLOSED_MARKER_RE.search(text))
    for match in _MARKER_RE.finditer(text):
        candidate = _parse_marker_json(match.group(1))
        if candidate is not None:
            peticion = candidate
            break
        logger.warning("Marcador de petición con JSON inválido; se descarta")

    clean = _MARKER_RE.sub("", text)
    clean = _UNCLOSED_MARKER_RE.sub("", clean)
    clean = _ANY_MARKER_RE.sub("", clean)
    clean = re.sub(r"[ \t]+\n", "\n", clean)
    clean = re.sub(r"\n{2,}", "\n", clean)
    clean = clean.strip()

    if had_marker and peticion is None:
        logger.warning("La respuesta traía marcador de petición pero no se pudo interpretar")
    return clean, peticion


# ======== VISTA HTML (TOKEN) ========
def _headers_privados() -> Dict[str, str]:
    return {
        "Cache-Control": "no-store",
        "Pragma": "no-cache",
        "X-Robots-Tag": "noindex, nofollow",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
    }


def _read_template(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


def _format_fecha(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return text[:19].replace("T", " ")


def _chatwoot_conversation_url(conversation_id: str) -> str:
    if not conversation_id:
        return ""
    base = os.getenv("CHATWOOT_URL", "").strip().rstrip("/")
    account = os.getenv("CHATWOOT_ACCOUNT_ID", "").strip()
    if not base or not account:
        return ""
    return f"{base}/app/accounts/{quote(account, safe='')}/conversations/{quote(conversation_id, safe='')}"


def _render_tabs(base_url: str, filtro: str, counts: Dict[str, int]) -> str:
    parts: List[str] = []
    for key, label in FILTROS:
        active = " active" if filtro == key else ""
        href = f"{base_url}?estado={quote(key, safe='')}"
        parts.append(
            f'<a class="tab{active}" href="{html.escape(href, quote=True)}">'
            f'{html.escape(label)} <span class="count">{counts.get(key, 0)}</span></a>'
        )
    return "".join(parts)


def _render_cards(items: List[Dict[str, Any]], action_url: str, filtro: str) -> str:
    if not items:
        return (
            '<div class="empty">'
            '<div class="empty-icon">🎵</div>'
            '<h2>No hay peticiones en esta vista</h2>'
            '<p>Cuando un oyente pida una canción o dedicatoria por WhatsApp, aparecerá aquí automáticamente.</p>'
            '</div>'
        )

    parts: List[str] = []
    for item in items:
        estado = str(item.get("estado") or "pendiente").strip().lower()
        badge_class = estado if estado in ESTADOS else "otro"
        badge_label = ESTADOS.get(estado, estado or "Pendiente")
        cancion = html.escape(str(item.get("cancion") or ""), quote=True)
        artista = html.escape(str(item.get("artista") or ""), quote=True)
        dedicatoria = html.escape(str(item.get("dedicatoria") or ""), quote=True)
        solicitante = html.escape(str(item.get("solicitante") or "") or "Oyente", quote=True)
        telefono = html.escape(str(item.get("telefono") or ""), quote=True)
        conversacion_id = str(item.get("conversacion_id") or "").strip()
        fecha = html.escape(_format_fecha(item.get("creado_en")), quote=True)
        item_id = int(item.get("id") or 0)
        item_id_attr = html.escape(str(item_id), quote=True)
        accion_attr = html.escape(action_url, quote=True)
        filtro_attr = html.escape(filtro, quote=True)

        artist_html = f'<p class="artist">de {artista}</p>' if artista else '<p class="artist muted">Artista no especificado</p>'
        dedication_html = (
            f'<p class="dedication"><span>Dedicatoria</span> {dedicatoria}</p>'
            if dedicatoria
            else ""
        )

        meta_parts: List[str] = []
        meta_parts.append(
            f'<div><dt>Solicitante</dt><dd>{solicitante}'
            + (f'<span class="phone"> · {telefono}</span>' if telefono else "")
            + "</dd></div>"
        )
        if conversacion_id:
            link = _chatwoot_conversation_url(conversacion_id)
            conv_label = f"Conversación #{html.escape(conversacion_id, quote=True)}"
            if link:
                meta_parts.append(
                    f'<div><dt>Chat</dt><dd><a class="link" href="{html.escape(link, quote=True)}" '
                    f'target="_blank" rel="noopener noreferrer">{conv_label} ↗</a></dd></div>'
                )
            else:
                meta_parts.append(f"<div><dt>Chat</dt><dd>{conv_label}</dd></div>")
        if fecha:
            meta_parts.append(f"<div><dt>Registrada</dt><dd>{fecha}</dd></div>")

        if estado == "pendiente" or estado not in ESTADOS:
            buttons = (
                f'<button class="btn primary" type="submit" name="estado" value="tocada">✓ Marcar tocada</button>'
                f'<button class="btn danger" type="submit" name="estado" value="cancelada">✕ Cancelar</button>'
            )
        else:
            buttons = (
                f'<button class="btn subtle" type="submit" name="estado" value="pendiente">↺ Reabrir como pendiente</button>'
            )

        parts.append(
            f'''
            <article class="card estado-{html.escape(estado, quote=True)}">
              <div class="card-head">
                <div class="id-badge">#{item_id_attr}</div>
                <span class="status {badge_class}">{html.escape(badge_label)}</span>
              </div>
              <h2 class="song">{cancion}</h2>
              {artist_html}
              {dedication_html}
              <dl class="meta">{''.join(meta_parts)}</dl>
              <form class="actions" method="post" action="{accion_attr}">
                <input type="hidden" name="id" value="{item_id_attr}">
                <input type="hidden" name="filtro" value="{filtro_attr}">
                {buttons}
              </form>
            </article>
            '''
        )
    return "\n".join(parts)


def _render_page(token: str, filtro: str) -> str:
    base_url = f"/peticiones/{quote(token, safe='')}"
    action_url = f"{base_url}/estado"
    counts = count_by_estado()
    items = list_peticiones(filtro if filtro in ESTADOS else None)
    page = _read_template("peticiones.html")
    replacements = {
        "{{TABS}}": _render_tabs(base_url, filtro, counts),
        "{{CARDS}}": _render_cards(items, action_url, filtro),
        "{{TOTAL}}": str(counts.get("todas", 0)),
        "{{PENDIENTES}}": str(counts.get("pendiente", 0)),
        "{{REFRESH_HREF}}": html.escape(f"{base_url}?estado={quote(filtro, safe='')}", quote=True),
        "{{REFRESH_SECONDS}}": str(_REFRESH_SECONDS),
    }
    for key, value in replacements.items():
        page = page.replace(key, value)
    return page


def _error_page(title: str, message: str) -> str:
    return (
        '<!DOCTYPE html><html lang="es"><head><meta charset="UTF-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex,nofollow">'
        f"<title>KusBot · {html.escape(title)}</title>"
        "<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b1220;color:#e8eef8;"
        "font-family:system-ui,-apple-system,'Segoe UI',Roboto,Arial,sans-serif;padding:24px}"
        ".box{max-width:520px;background:#121b2e;border:1px solid #24314d;border-radius:16px;padding:28px;text-align:center}"
        "h1{margin:0 0 10px;font-size:22px}p{margin:0;color:#93a3bd;line-height:1.5}</style></head><body>"
        f'<div class="box"><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p></div></body></html>'
    )


def _token_ok(token: str) -> bool:
    expected = _token()
    if not expected:
        return False
    return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))


def _wants_json(request: Request) -> bool:
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    accept = (request.headers.get("accept") or "").lower()
    return ctype == "application/json" or ("application/json" in accept and "text/html" not in accept)


@router.get("/{token}", response_class=HTMLResponse)
async def peticiones_page(token: str, request: Request, estado: str = _FILTRO_DEFAULT):
    if not token_configurado():
        return HTMLResponse(
            _error_page("Peticiones deshabilitado", "Configura PETICIONES_TOKEN en las variables de entorno del servicio."),
            status_code=503,
            headers=_headers_privados(),
        )
    if not _token_ok(token):
        return HTMLResponse(
            _error_page("Página no encontrada", "El enlace de peticiones no es válido."),
            status_code=404,
            headers=_headers_privados(),
        )

    filtro = _normalize_estado_filtro(estado, default=_FILTRO_DEFAULT)
    try:
        page = _render_page(token, filtro)
    except Exception as e:
        logger.error(f"Error renderizando peticiones: {e}")
        return HTMLResponse(
            _error_page("Error temporal", "No se pudieron cargar las peticiones. Intenta de nuevo en unos segundos."),
            status_code=500,
            headers=_headers_privados(),
        )
    return HTMLResponse(page, headers=_headers_privados())


@router.post("/{token}/estado")
async def peticiones_estado(token: str, request: Request):
    if not token_configurado():
        raise HTTPException(status_code=503, detail="Peticiones deshabilitado: configura PETICIONES_TOKEN")
    if not _token_ok(token):
        raise HTTPException(status_code=404, detail="No encontrado")

    wants_json = _wants_json(request)
    raw_body = await request.body()
    filtro = "todas"
    try:
        if wants_json:
            try:
                payload = json.loads(raw_body.decode("utf-8") if raw_body else "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise HTTPException(status_code=400, detail="JSON inválido")
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="Cuerpo JSON inválido")
            id_raw = payload.get("id", payload.get("peticion_id"))
            estado_raw = payload.get("estado", payload.get("status", ""))
        else:
            text = raw_body.decode("utf-8", errors="replace")
            form = parse_qs(text, keep_blank_values=True)
            def first(*names: str) -> str:
                for name in names:
                    values = form.get(name)
                    if values:
                        return values[0]
                return ""
            id_raw = first("id", "peticion_id")
            estado_raw = first("estado", "status")
            filtro = _normalize_estado_filtro(first("filtro"), default="todas")
    except HTTPException:
        raise

    try:
        peticion_id = int(str(id_raw).strip())
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="id de petición inválido")

    try:
        peticion = update_estado(peticion_id, str(estado_raw or ""))
    except PeticionError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if not peticion:
        raise HTTPException(status_code=404, detail="Petición no encontrada")

    logger.info(f"Petición #{peticion_id} actualizada a estado '{peticion['estado']}'")
    if wants_json:
        return JSONResponse({"ok": True, "peticion": peticion})
    url = f"/peticiones/{quote(token, safe='')}?estado={quote(filtro, safe='')}"
    return RedirectResponse(url=url, status_code=303)
