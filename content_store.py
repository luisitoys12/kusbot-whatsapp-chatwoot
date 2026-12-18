"""
Almacén de contenido editable desde el panel de administración (SQLite, stdlib).

Guarda promociones, campañas de marketing, noticias/comunicados, programación y avisos
que el bot usa como contexto vigente al responder por WhatsApp/Chatwoot.
"""

import os
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

# Categorías disponibles (clave -> etiqueta visible)
CATEGORIES: Dict[str, str] = {
    "promocion": "Promoción",
    "marketing": "Campaña de marketing",
    "noticia": "Noticia / Comunicado",
    "programacion": "Programación",
    "aviso": "Aviso",
}

MAX_TITLE = 200
MAX_BODY = 4000

_DB_PATH_DEFAULT = os.getenv("DB_PATH", "data/kusbot.db")


class ContentError(ValueError):
    """Error de validación de un elemento de contenido."""


def _db_path() -> Path:
    raw = os.getenv("DB_PATH") or _DB_PATH_DEFAULT
    path = Path(raw)
    if not path.is_absolute():
        path = Path(__file__).resolve().parent / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path()), timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    """Crea la tabla de contenido si no existe."""
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS content_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                valid_from TEXT,
                valid_until TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )


def _now_iso() -> str:
    return date.today().isoformat() + "T00:00:00"


def _row_to_dict(row: sqlite3.Row, today: Optional[date] = None) -> Dict[str, Any]:
    item = dict(row)
    item["active"] = bool(item["active"])
    item["is_current"] = _is_current(item, today)
    return item


def _is_current(item: Dict[str, Any], today: Optional[date] = None) -> bool:
    """True si el elemento está activo y dentro de su vigencia (fechas inclusivas)."""
    if not item.get("active"):
        return False
    today = today or date.today()
    valid_from = item.get("valid_from")
    valid_until = item.get("valid_until")
    try:
        if valid_from and date.fromisoformat(valid_from) > today:
            return False
        if valid_until and date.fromisoformat(valid_until) < today:
            return False
    except ValueError:
        return False
    return True


def _clean_str(value: Any, max_len: int) -> str:
    if value is None:
        return ""
    return str(value).strip()[:max_len]


def _clean_date(value: Any, field_label: str) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise ContentError(f"{field_label} debe tener formato AAAA-MM-DD")


def validate_item(data: Dict[str, Any]) -> Dict[str, Any]:
    """Valida y normaliza los datos de un elemento. Lanza ContentError si algo está mal."""
    category = str(data.get("category") or "").strip().lower()
    if category not in CATEGORIES:
        raise ContentError("Categoría inválida. Opciones: " + ", ".join(CATEGORIES.keys()))

    title = _clean_str(data.get("title"), MAX_TITLE)
    if not title:
        raise ContentError("El título es obligatorio")

    body = _clean_str(data.get("body"), MAX_BODY)
    if not body:
        raise ContentError("El contenido es obligatorio")

    valid_from = _clean_date(data.get("valid_from"), "La vigencia desde")
    valid_until = _clean_date(data.get("valid_until"), "La vigencia hasta")
    if valid_from and valid_until and valid_from > valid_until:
        raise ContentError("La vigencia desde no puede ser posterior a la vigencia hasta")

    active_raw = data.get("active", True)
    if isinstance(active_raw, str):
        active = active_raw.strip().lower() in ("1", "true", "si", "sí", "on", "yes")
    else:
        active = bool(active_raw)

    return {
        "category": category,
        "title": title,
        "body": body,
        "valid_from": valid_from,
        "valid_until": valid_until,
        "active": active,
    }


def list_items(category: Optional[str] = None, active: Optional[bool] = None) -> List[Dict[str, Any]]:
    """Lista todos los elementos, opcionalmente filtrados por categoría y/o activo."""
    query = "SELECT * FROM content_items"
    clauses: List[str] = []
    params: List[Any] = []
    if category:
        clauses.append("category = ?")
        params.append(category.strip().lower())
    if active is not None:
        clauses.append("active = ?")
        params.append(1 if active else 0)
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY id DESC"

    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    today = date.today()
    return [_row_to_dict(row, today) for row in rows]


def get_item(item_id: int) -> Optional[Dict[str, Any]]:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM content_items WHERE id = ?", (item_id,)).fetchone()
    return _row_to_dict(row) if row else None


def create_item(data: Dict[str, Any]) -> Dict[str, Any]:
    clean = validate_item(data)
    now = _now_iso()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO content_items (category, title, body, valid_from, valid_until, active, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                clean["category"],
                clean["title"],
                clean["body"],
                clean["valid_from"],
                clean["valid_until"],
                1 if clean["active"] else 0,
                now,
                now,
            ),
        )
        new_id = cur.lastrowid
    item = get_item(int(new_id))
    assert item is not None
    return item


def update_item(item_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    existing = get_item(item_id)
    if not existing:
        return None
    merged = {
        "category": data.get("category", existing["category"]),
        "title": data.get("title", existing["title"]),
        "body": data.get("body", existing["body"]),
        "valid_from": data["valid_from"] if "valid_from" in data else existing["valid_from"],
        "valid_until": data["valid_until"] if "valid_until" in data else existing["valid_until"],
        "active": data.get("active", existing["active"]),
    }
    clean = validate_item(merged)
    now = _now_iso()
    with _connect() as conn:
        conn.execute(
            """
            UPDATE content_items
               SET category = ?, title = ?, body = ?, valid_from = ?, valid_until = ?, active = ?, updated_at = ?
             WHERE id = ?
            """,
            (
                clean["category"],
                clean["title"],
                clean["body"],
                clean["valid_from"],
                clean["valid_until"],
                1 if clean["active"] else 0,
                now,
                item_id,
            ),
        )
    return get_item(item_id)


def delete_item(item_id: int) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM content_items WHERE id = ?", (item_id,))
        return cur.rowcount > 0


def get_current_items(today: Optional[date] = None, limit: int = 30) -> List[Dict[str, Any]]:
    """Elementos activos y vigentes hoy (los que el bot debe conocer)."""
    today = today or date.today()
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM content_items WHERE active = 1 ORDER BY id DESC").fetchall()
    items = [_row_to_dict(row, today) for row in rows]
    current = [it for it in items if it["is_current"]]
    return current[:limit]
