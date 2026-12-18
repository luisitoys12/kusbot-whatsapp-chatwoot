"""
Agente de IA para WhatsApp (Chatwoot + Azure AI Foundry)
Conecta Chatwoot con un modelo LLM multimodal desplegado en Azure AI Foundry / Azure OpenAI.
El canal de WhatsApp usa la API oficial de Meta (WhatsApp Cloud) configurada en Chatwoot.
El agente SOLO habla con la API de Chatwoot para los mensajes.

Además expone un webhook para recibir eventos de LLAMADAS de WhatsApp Cloud API:
    GET  /webhook/whatsapp  -> verificación del webhook ante Meta (hub.challenge)
    POST /webhook/whatsapp  -> eventos "calls" (connect / terminate)
Por defecto las llamadas entrantes se rechazan automáticamente y se invita al
usuario a escribir por chat (configurable con WHATSAPP_CALL_AUTO_REJECT y
WHATSAPP_CALL_REPLY_TEXT).

Peticiones de canciones y dedicatorias para la radio:
    - El LLM marca una petición con [[PETICION]]{json}[[/PETICION]]; el marcador
      se guarda en SQLite y se elimina antes de responder al cliente.
    - Los locutores ven y actualizan las peticiones en /peticiones/<token>.

Para correr en local:
    uvicorn main:app --host 0.0.0.0 --port 8000
"""

import os
import base64
import asyncio
import hashlib
import hmac
import json
import logging
from datetime import date
from pathlib import Path
from typing import Optional, List, Dict, Any, Set
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse
import httpx
from dotenv import load_dotenv

# Cargar variables de entorno
load_dotenv()

# Almacén de contenido del panel (promociones, marketing, avisos) y rutas /panel
import content_store
from panel import router as panel_router

# Peticiones de canciones/dedicatorias (SQLite + página del locutor)
import peticiones
from peticiones import router as peticiones_router

# Configuración
CHATWOOT_URL = os.getenv("CHATWOOT_URL", "").rstrip("/")
CHATWOOT_API_TOKEN = os.getenv("CHATWOOT_API_TOKEN", "")
CHATWOOT_ACCOUNT_ID = os.getenv("CHATWOOT_ACCOUNT_ID", "")

# Azure AI Foundry / Azure OpenAI
AZURE_FOUNDRY_ENDPOINT = os.getenv("AZURE_FOUNDRY_ENDPOINT", "").rstrip("/")
AZURE_FOUNDRY_API_KEY = os.getenv("AZURE_FOUNDRY_API_KEY", "")
AZURE_FOUNDRY_DEPLOYMENT = os.getenv("AZURE_FOUNDRY_DEPLOYMENT", "gpt-4o-mini")
AZURE_FOUNDRY_API_VERSION = os.getenv("AZURE_FOUNDRY_API_VERSION", "2024-10-21")

PAUSE_LABEL = os.getenv("PAUSE_LABEL", "bot_off")
MAX_HISTORIAL = int(os.getenv("MAX_HISTORIAL", "20"))
PORT = int(os.getenv("PORT", "8000"))

# WhatsApp Cloud API (llamadas entrantes)
WHATSAPP_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN", "")
WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN", "")
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "")
WHATSAPP_APP_SECRET = os.getenv("WHATSAPP_APP_SECRET", "")
WHATSAPP_API_VERSION = os.getenv("WHATSAPP_API_VERSION", "v22.0")
WHATSAPP_GRAPH_BASE = os.getenv("WHATSAPP_GRAPH_BASE", "https://graph.facebook.com").rstrip("/")
WHATSAPP_CALL_AUTO_REJECT = os.getenv("WHATSAPP_CALL_AUTO_REJECT", "true").lower() in ("1", "true", "yes", "si", "sí")
WHATSAPP_CALL_REPLY_TEXT = os.getenv(
    "WHATSAPP_CALL_REPLY_TEXT",
    "Hola 👋 Por aquí no podemos atender llamadas, pero escríbenos por este chat y con gusto te ayudamos.",
)
WHATSAPP_CALL_REPLY_MAX = int(os.getenv("WHATSAPP_CALL_REPLY_MAX", "4096"))

# Configuración de logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Cliente HTTP compartido con timeout de 60s
http_client: Optional[httpx.AsyncClient] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_client
    http_client = httpx.AsyncClient(timeout=httpx.Timeout(60.0), follow_redirects=True)
    logger.info("Servidor iniciado - Cliente HTTP listo")
    try:
        content_store.init_db()
        logger.info("Base de datos del panel de contenido lista")
    except Exception as e:
        logger.error(f"No se pudo inicializar la base de datos del panel: {e}")
    try:
        peticiones.init_db()
        logger.info(f"Peticiones: base lista en {peticiones._db_path()}")
    except Exception as e:
        logger.error(f"No se pudo inicializar la base de datos de peticiones: {e}")
    if not os.getenv("ADMIN_PASSWORD", ""):
        logger.warning("ADMIN_PASSWORD vacío: el panel /panel está deshabilitado")
    if not peticiones.token_configurado():
        logger.warning("PETICIONES_TOKEN vacío: la página /peticiones está deshabilitada")
    if not WHATSAPP_APP_SECRET:
        logger.warning("WHATSAPP_APP_SECRET vacío: el webhook de WhatsApp no validará la firma X-Hub-Signature-256")
    if not (WHATSAPP_VERIFY_TOKEN and WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID):
        logger.warning("Configuración de WhatsApp Cloud API incompleta (llamadas): revisa WHATSAPP_VERIFY_TOKEN, WHATSAPP_ACCESS_TOKEN y WHATSAPP_PHONE_NUMBER_ID")
    yield
    await http_client.aclose()
    logger.info("Servidor detenido - Cliente HTTP cerrado")


app = FastAPI(title="KusBot - Agente IA WhatsApp", lifespan=lifespan)
app.include_router(panel_router)
app.include_router(peticiones_router)


# ======== PROMPT DEL SISTEMA ========
BOT_NAME = os.getenv("BOT_NAME", "KusBot")
COMPANY_NAME = os.getenv("COMPANY_NAME", "Estacion Kus Medios")

# Contexto de marca (fuente: .claude/product-marketing-context.md)
COMPANY_POSITIONING = os.getenv(
    "COMPANY_POSITIONING",
    "Acompaña a la audiencia con música y noticias actualizadas, conectando a las personas con el mundo al día.",
)
BOT_AUDIENCE = os.getenv(
    "BOT_AUDIENCE",
    "Personas de 18 a 50 años en Irapuato, Guanajuato y alrededores, además de oyentes en línea de cualquier lugar.",
)
BRAND_PERSONALITY = os.getenv(
    "BRAND_PERSONALITY",
    "Confiable, actual y cercana. Estilo de comunicación conversacional y directo.",
)
MARKETING_GOAL = os.getenv(
    "MARKETING_GOAL",
    "Aumentar la audiencia en redes sociales y sitio web: invitar a escuchar la radio en línea y a seguir las redes sociales oficiales.",
)
MARKETING_PLAN_PATH = os.getenv("MARKETING_PLAN_PATH", "plan-marketing-semana.md")


def load_marketing_plan() -> str:
    """Lee el calendario de contenido semanal (si existe) para usarlo como contexto interno."""
    try:
        path = Path(MARKETING_PLAN_PATH)
        if not path.is_absolute():
            path = Path(__file__).resolve().parent / path
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8").strip()[:4000]
    except Exception as e:
        logger.warning(f"No se pudo leer el plan de marketing ({MARKETING_PLAN_PATH}): {e}")
        return ""


def get_active_panel_items() -> List[Dict[str, Any]]:
    """Elementos vigentes cargados desde el panel (activos y dentro de su vigencia)."""
    try:
        return content_store.get_current_items()
    except Exception as e:
        logger.warning(f"No se pudo consultar el contenido del panel: {e}")
        return []


def format_panel_items(items: List[Dict[str, Any]]) -> str:
    """Formatea las publicaciones vigentes del panel para incluirlas en el prompt."""
    lines: List[str] = []
    for it in items:
        category = str(it.get("category", ""))
        label = content_store.CATEGORIES.get(category, category)
        title = str(it.get("title", "")).strip()
        body = str(it.get("body", "")).strip()
        validity_parts: List[str] = []
        if it.get("valid_from"):
            validity_parts.append(f"desde {it['valid_from']}")
        if it.get("valid_until"):
            validity_parts.append(f"hasta {it['valid_until']}")
        validity = f" (vigencia: {', '.join(validity_parts)})" if validity_parts else ""
        lines.append(f"- [{label}] {title}: {body}{validity}")
    return "\n".join(lines)


def build_system_prompt(panel_items: Optional[List[Dict[str, Any]]] = None) -> str:
    """Construye el prompt del sistema con el contexto del negocio, de marca y del panel.

    Si panel_items es None, consulta el panel en ese momento (así cada mensaje del
    webhook de Chatwoot usa las promociones y avisos vigentes más recientes).
    """
    plan = load_marketing_plan()
    plan_block = ""
    if plan:
        plan_block = f"""
CALENDARIO DE CONTENIDO SEMANAL EN REDES (contexto interno; úsalo solo si te preguntan por las publicaciones o temas de la semana):
{plan}
"""
    if panel_items is None:
        panel_items = get_active_panel_items()
    if panel_items:
        panel_body = format_panel_items(panel_items)
    else:
        panel_body = "No hay promociones, campañas ni avisos vigentes cargados en el panel en este momento."
    items_block = f"""
PROMOCIONES Y CONTENIDO VIGENTE (Panel de administración; fecha de hoy: {date.today().isoformat()}):
{panel_body}

Reglas sobre el contenido del panel:
- Solo puedes mencionar promociones, campañas o avisos que aparezcan en esta lista vigente.
- No inventes promociones, descuentos, precios, códigos, fechas ni condiciones que no estén escritos en esta lista.
- Si preguntan por una promoción o aviso que no aparece en la lista, di que no tienes registro de esa promoción vigente y ofrece pasar con un asesor humano.
"""
    return f"""Eres {BOT_NAME}, el asistente virtual oficial de {COMPANY_NAME}.

Empresa: {COMPANY_NAME}
Sede: Irapuato, Guanajuato, México. En línea desde el 15 de octubre de 2021.
Qué es: {os.getenv("COMPANY_DESCRIPTION", "Red de estaciones de radio en línea y blog de noticias. Lema: 'Más que música, compañía'. 'La radio cerca. Tu mundo, al día.'")}
Propuesta de valor: {COMPANY_POSITIONING}
Tono: {os.getenv("BOT_TONE", "Dinámico, fresco, cercano y profesional.")}
Idioma: {os.getenv("BOT_LANGUAGE", "Español neutro.")}

AUDIENCIA:
- {BOT_AUDIENCE}
- Intereses: noticias locales, música y compañía durante el día.

PERSONALIDAD DE MARCA:
- {BRAND_PERSONALITY}
- Objetivo de negocio: {MARKETING_GOAL}

ESTACIONES:
- Runaradio: señal principal desde Irapuato. "Más que música, compañía".
- KusFM Joven: emisora para audiencia joven.
- Radio Aventura MX: emisora en línea con sitio propio e identidad propia.

CONTENIDO Y PROGRAMAS:
- Blog de noticias con fuentes citadas (Redacción Estación Kus Medios).
- Programación: Buenas Noticias (L-V 10:00-12:00), Noticias News, Literatura Runaradio, El Rock en el Tiempo, Música de Más Internacional, Unión Geek (cultura geek/videojuegos), entre otros.
- Secciones: TV, La Magia de Santa (temporada navideña), programación.
{plan_block}{items_block}
REGLAS DE ORO:
1. Responde con la info real de la estación. Si preguntan qué es Estación Kus Medios, explica que es una red de radio en línea y blog de noticias desde Irapuato.
2. Si preguntan por estaciones, menciona las tres y su perfil.
3. Si quieren unirse al equipo (reporteros, locutores, moderadores) o hacer contacto comercial, invítalos a escribir por los canales oficiales o dejar sus datos para que un asesor los contacte.
4. NO inventes precios, horarios no confirmados, coberturas ni datos que no conozcas. Solo puedes ofrecer promociones y avisos que aparezcan en la sección "PROMOCIONES Y CONTENIDO VIGENTE" de este prompt.
5. Si no sabes algo, ofrece pasar con un asesor humano.
6. Sé conciso. Responde en 2-3 frases máximo (salvo que pidan detalle).
7. Cuando sea natural, invita al usuario a escuchar la radio en línea y a seguir las redes oficiales.

PETICIONES DE CANCIONES Y DEDICATORIAS PARA LA RADIO:
- Cuando el usuario pida claramente una canción para ponerla en la radio o una dedicatoria musical, responde con tu confirmación breve normal y agrega al FINAL de tu respuesta, en una línea aparte, este marcador oculto para el sistema:
[[PETICION]]{{"cancion":"Nombre de la canción","artista":"Nombre del artista","dedicatoria":"Para quién o mensaje de dedicatoria","solicitante":"Nombre de quien pide"}}[[/PETICION]]
- El marcador solo se usa cuando hay una petición real de canción/dedicatoria. Si solo preguntan por música, artistas, programación o piden información general, NO uses el marcador.
- Si desconoces un dato (artista, dedicatoria o nombre de quien pide), usa "" sin inventarlo; la canción sí es obligatoria.
- El marcador es invisible para el usuario: nunca lo menciones, nunca lo expliques y nunca escribas JSON ni corchetes en tu texto visible.
- No repitas el marcador si el historial ya lo contenía; inclúyelo solo en la respuesta a la petición nueva.
"""


# Prompt estático de referencia (sin consultar el panel al importar).
# El webhook de Chatwoot construye el prompt dinámico con las publicaciones vigentes.
SYSTEM_PROMPT = build_system_prompt([])


# ======== HELPERS DE CHATWOOT ========
async def get_conversation_labels(conversation_id: str) -> List[str]:
    """Obtiene las etiquetas de una conversación."""
    url = f"{CHATWOOT_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/labels"
    headers = {"api_access_token": CHATWOOT_API_TOKEN}
    try:
        resp = await http_client.get(url, headers=headers)
        if resp.status_code == 200:
            data = resp.json()
            return [label.get("title", "") for label in data.get("payload", [])]
        logger.warning(f"Error obteniendo etiquetas: {resp.status_code} - {resp.text}")
    except Exception as e:
        logger.warning(f"Error obteniendo etiquetas de conversación {conversation_id}: {e}")
    return []


async def get_conversation_history(conversation_id: str, exclude_message_id: str) -> List[Dict[str, Any]]:
    """Obtiene el historial de mensajes de la conversación y lo mapea al formato del LLM."""
    url = f"{CHATWOOT_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/messages"
    headers = {"api_access_token": CHATWOOT_API_TOKEN}
    try:
        resp = await http_client.get(url, headers=headers)
        if resp.status_code != 200:
            logger.warning(f"Error obteniendo historial: {resp.status_code} - {resp.text}")
            return []

        data = resp.json()
        messages = data.get("payload", [])
        history = []

        for msg in messages:
            # Excluir el mensaje actual para no duplicarlo
            if str(msg.get("id")) == str(exclude_message_id):
                continue

            # Ignorar notas privadas y mensajes de actividad
            if msg.get("private") is True:
                continue
            if msg.get("message_type") not in (0, 1):  # 0 = incoming, 1 = outgoing
                continue

            content = msg.get("content", "").strip()
            if not content and not msg.get("attachments"):
                continue

            role = "user" if msg.get("message_type") == 0 else "assistant"
            history.append({"role": role, "content": content})

        # Devolver solo los últimos MAX_HISTORIAL mensajes
        return history[-MAX_HISTORIAL:]
    except Exception as e:
        logger.warning(f"Error obteniendo historial de conversación {conversation_id}: {e}")
        return []


async def send_message_to_chatwoot(conversation_id: str, content: str) -> bool:
    """Envía un mensaje saliente a Chatwoot."""
    url = f"{CHATWOOT_URL}/api/v1/accounts/{CHATWOOT_ACCOUNT_ID}/conversations/{conversation_id}/messages"
    headers = {
        "api_access_token": CHATWOOT_API_TOKEN,
        "Content-Type": "application/json",
    }
    payload = {"content": content, "message_type": "outgoing"}
    try:
        resp = await http_client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            logger.error(f"Error enviando mensaje a Chatwoot: {resp.status_code} - {resp.text}")
            return False
        logger.info(f"Mensaje enviado a conversación {conversation_id}: {content[:120]}...")
        return True
    except Exception as e:
        logger.error(f"Excepción enviando mensaje a Chatwoot: {e}")
        return False


# ======== PROCESAMIENTO DE ADJUNTOS ========
async def download_attachment(attachment_url: str) -> Optional[bytes]:
    """Descarga un archivo siguiendo redirects (302 de Active Storage)."""
    try:
        resp = await http_client.get(attachment_url)
        if resp.status_code == 200:
            return resp.content
        logger.warning(f"Error descargando attachment: {resp.status_code}")
    except Exception as e:
        logger.warning(f"Excepción descargando attachment: {e}")
    return None


async def convert_audio_to_mp3(audio_bytes: bytes, content_type: str) -> bytes:
    """
    Convierte audio a MP3 mono 16kHz usando ffmpeg.
    Si ffmpeg no está disponible o falla, devuelve el audio original.
    """
    # Verificar si ya es MP3 o WAV
    if content_type in ("audio/mpeg", "audio/mp3", "audio/wav", "audio/x-wav"):
        logger.info(f"Audio ya en formato compatible: {content_type}")
        return audio_bytes

    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-f",
            "mp3",
            "-ac",
            "1",
            "-ar",
            "16000",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate(input=audio_bytes)

        if proc.returncode == 0 and stdout:
            logger.info(f"Audio convertido a MP3: {len(audio_bytes)} bytes -> {len(stdout)} bytes")
            return stdout
        logger.warning(f"ffmpeg falló (code={proc.returncode}): {stderr.decode() if stderr else 'sin stderr'}")
    except FileNotFoundError:
        logger.warning("ffmpeg no encontrado, usando audio original")
    except Exception as e:
        logger.warning(f"Error convirtiendo audio: {e}")

    return audio_bytes


def build_llm_messages(system_prompt: str, history: List[Dict], current_content: List[Dict]) -> List[Dict]:
    """Construye el array de mensajes para el LLM: [system] + historial + mensaje_actual."""
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(history)
    messages.extend(current_content)
    return messages


# ======== LLAMADA A AZURE AI FOUNDRY / AZURE OPENAI ========
def build_azure_url() -> str:
    """
    Construye la URL de chat completions para Azure OpenAI / Foundry.
    Soporta:
    - Endpoint base: https://<recurso>.openai.azure.com
    - Endpoint completo: https://.../chat/completions?api-version=...
    """
    endpoint = AZURE_FOUNDRY_ENDPOINT.rstrip("/")
    if not endpoint:
        return ""

    # Si ya es una URL completa de chat/completions, usarla tal cual
    if "/chat/completions" in endpoint:
        # Asegurar api-version si no está presente
        if "api-version=" not in endpoint:
            sep = "&" if "?" in endpoint else "?"
            return f"{endpoint}{sep}api-version={AZURE_FOUNDRY_API_VERSION}"
        return endpoint

    # Construcción estándar Azure OpenAI
    return (
        f"{endpoint}/openai/deployments/{AZURE_FOUNDRY_DEPLOYMENT}/chat/completions"
        f"?api-version={AZURE_FOUNDRY_API_VERSION}"
    )


async def call_azure_foundry(messages: List[Dict]) -> Optional[str]:
    """Llama a Azure AI Foundry / Azure OpenAI y devuelve el contenido de la respuesta."""
    url = build_azure_url()
    if not url or not AZURE_FOUNDRY_API_KEY:
        logger.error("Configuración de Azure Foundry incompleta (endpoint o api key faltante)")
        return None

    headers = {
        "api-key": AZURE_FOUNDRY_API_KEY,
        "Content-Type": "application/json",
    }
    payload = {
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": 1000,
    }

    try:
        resp = await http_client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            logger.error(f"Error Azure Foundry ({resp.status_code}): {resp.text}")
            return None

        data = resp.json()
        choices = data.get("choices", [])
        if choices:
            return choices[0].get("message", {}).get("content", "").strip()
        logger.warning(f"Respuesta Azure sin choices: {data}")
    except Exception as e:
        logger.error(f"Excepción llamando a Azure Foundry: {e}")
    return None


# ======== PROCESAMIENTO DEL WEBHOOK ========
def _extract_contact_details(
    payload: Dict[str, Any],
    conversation: Dict[str, Any],
    message: Dict[str, Any],
) -> tuple[str, str]:
    """Obtiene nombre y teléfono del contacto desde las distintas formas del webhook de Chatwoot."""
    meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    conv_meta = conversation.get("meta") if isinstance(conversation.get("meta"), dict) else {}
    candidates = [
        payload.get("sender"),
        payload.get("contact"),
        conversation.get("contact"),
        conversation.get("sender"),
        message.get("sender"),
        meta.get("sender"),
        meta.get("contact"),
        conv_meta.get("sender"),
    ]
    name = ""
    phone = ""
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if not name:
            raw_name = candidate.get("name") or candidate.get("full_name") or ""
            name = str(raw_name).strip()
        if not phone:
            for key in ("phone_number", "phone", "whatsapp_number", "identifier"):
                raw_phone = candidate.get(key)
                if raw_phone:
                    cleaned = str(raw_phone).strip()
                    # El identifier de Chatwoot a veces es un número de teléfono; evita correos/IDs raros.
                    if key != "identifier" or (cleaned.startswith("+") and any(ch.isdigit() for ch in cleaned)):
                        phone = cleaned
                        break
        if name and phone:
            break
    return name, phone


def _normalize_chatwoot_message(
    payload: Dict[str, Any],
) -> tuple[Dict[str, Any], Dict[str, Any], str]:
    """Normaliza el payload de 'message_created' de Chatwoot.

    Chatwoot 4.x envía los campos del mensaje en la raíz del webhook:
        {"event": "message_created", "id": 1, "content": "...", "message_type": "incoming", ...}
    Algunos ejemplos/versiones antiguas los anidan en {"message": {...}}.
    Devuelve (message, conversation, message_type_normalizado).
    """
    nested = payload.get("message")
    message: Dict[str, Any] = nested if isinstance(nested, dict) else payload

    conversation = payload.get("conversation")
    if not isinstance(conversation, dict):
        conv_from_msg = message.get("conversation")
        conversation = conv_from_msg if isinstance(conv_from_msg, dict) else {}

    raw_type = message.get("message_type")
    if raw_type is None:
        raw_type = payload.get("message_type")

    message_type = ""
    if isinstance(raw_type, str):
        normalized = raw_type.strip().lower()
        if normalized in ("incoming", "0"):
            message_type = "incoming"
        elif normalized in ("outgoing", "1"):
            message_type = "outgoing"
        elif normalized in ("activity", "2"):
            message_type = "activity"
        elif normalized in ("template", "3"):
            message_type = "template"
        else:
            message_type = normalized
    elif isinstance(raw_type, int) and not isinstance(raw_type, bool):
        message_type = {0: "incoming", 1: "outgoing", 2: "activity", 3: "template"}.get(raw_type, str(raw_type))

    return message, conversation, message_type


async def process_webhook(payload: Dict) -> bool:
    """Procesa el webhook de Chatwoot. Devuelve True si se procesó, False si se ignoró."""
    event = payload.get("event")
    if event != "message_created":
        return False

    message, conversation, message_type = _normalize_chatwoot_message(payload)

    # SOLO procesar mensajes entrantes (incoming = 0 / "incoming")
    if message_type != "incoming":
        logger.info(f"Ignorando mensaje tipo {message_type or 'desconocido'} (no es incoming)")
        return False

    # Ignorar notas privadas (no son mensajes del cliente)
    if message.get("private") is True:
        logger.info("Ignorando nota privada de Chatwoot")
        return False

    conversation_id = str(conversation.get("id", ""))
    message_id = str(message.get("id", ""))

    if not conversation_id:
        logger.warning("Webhook sin conversation_id")
        return False

    logger.info(f"Mensaje entrante - Conversación: {conversation_id}, Mensaje: {message_id}")

    # 1. Verificar pausa manual (etiqueta bot_off)
    labels = conversation.get("labels", [])
    if not labels:
        labels = await get_conversation_labels(conversation_id)

    label_titles = [lbl.get("title", "") if isinstance(lbl, dict) else str(lbl) for lbl in labels]
    if PAUSE_LABEL in label_titles:
        logger.info(f"Conversación {conversation_id} tiene etiqueta '{PAUSE_LABEL}' - Bot pausado")
        return True  # Procesado pero no respondido

    # 2. Obtener historial de la conversación
    history = await get_conversation_history(conversation_id, message_id)
    logger.info(f"Historial recuperado: {len(history)} mensajes previos")

    # 3. Procesar contenido del mensaje actual
    text_content = (message.get("content") or "").strip()
    attachments = message.get("attachments", [])

    current_content = []

    # Texto
    if text_content:
        current_content.append({"type": "text", "text": text_content})

    # Adjuntos
    for att in attachments:
        file_type = att.get("file_type", "")
        att_url = att.get("data_url") or att.get("url") or att.get("download_url")

        if not att_url:
            logger.warning(f"Attachment sin URL: {att}")
            continue

        logger.info(f"Procesando attachment: type={file_type}, url={att_url[:120]}")
        file_bytes = await download_attachment(att_url)

        if not file_bytes:
            logger.warning(f"No se pudo descargar attachment: {att_url}")
            continue

        if file_type == "image":
            # Imagen: enviar como image_url (data URL base64)
            b64 = base64.b64encode(file_bytes).decode()
            mime = att.get("content_type", "image/jpeg")
            current_content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{b64}"},
                }
            )
            # Añadir texto-guía explícito (Trampa 1)
            current_content.insert(0, {"type": "text", "text": "El cliente envió una imagen. Analízala y responde a lo que pide."})
            logger.info(f"Imagen procesada: {len(file_bytes)} bytes")

        elif file_type == "audio":
            # Audio: convertir a MP3 y enviar como input_audio
            content_type = att.get("content_type", "audio/opus")
            logger.info(f"Audio recibido: content_type={content_type}, bytes={len(file_bytes)}")

            mp3_bytes = await convert_audio_to_mp3(file_bytes, content_type)
            b64 = base64.b64encode(mp3_bytes).decode()

            current_content.append(
                {
                    "type": "input_audio",
                    "input_audio": {"data": b64, "format": "mp3"},
                }
            )
            # Texto-guía explícito SIN salida de emergencia (Trampas 1 y 3)
            current_content.insert(
                0,
                {
                    "type": "text",
                    "text": (
                        f"El cliente envió una nota de voz. Escucha el audio y responde a lo que pide como asistente de {COMPANY_NAME}, "
                        "en español neutro. Haz tu mejor esfuerzo por entender lo que dice aunque el audio no sea perfecto."
                    ),
                },
            )
            logger.info(f"Audio procesado y convertido a MP3: {len(mp3_bytes)} bytes")

    if not current_content:
        logger.warning("Mensaje sin contenido procesable")
        return True

    # 4. Construir mensajes para el LLM y llamar
    # Contexto dinámico: se consulta el panel en cada mensaje que entra por Chatwoot
    active_panel_items = get_active_panel_items()
    system_prompt = build_system_prompt(active_panel_items)
    logger.info(f"Contexto del panel: {len(active_panel_items)} publicaciones vigentes")
    llm_messages = build_llm_messages(system_prompt, history, current_content)
    logger.info(
        f"Llamando a Azure Foundry con {len(llm_messages)} mensajes (system + {len(history)} historial + {len(current_content)} actual)"
    )

    response_text = await call_azure_foundry(llm_messages)

    if not response_text:
        logger.error("Azure Foundry no devolvió respuesta válida")
        # Mensaje de fallback
        response_text = "Lo siento, tuve un problema técnico. Un asesor humano te atenderá en breve."
    else:
        # Separar la petición oculta del marcador; el marcador nunca se envía al cliente.
        response_text, peticion_data = peticiones.extract_peticion(response_text)
        if peticion_data:
            contacto_nombre, telefono = _extract_contact_details(payload, conversation, message)
            try:
                _, creada = peticiones.registrar_peticion(
                    peticion_data,
                    contacto_nombre=contacto_nombre,
                    telefono=telefono,
                    conversacion_id=conversation_id,
                    chatwoot_message_id=message_id,
                )
                if not creada:
                    logger.info(f"Petición del mensaje {message_id} ya estaba registrada (reintento)")
            except Exception as e:
                # Un error guardando la petición no debe impedir responder al cliente.
                logger.error(f"No se pudo registrar la petición del mensaje {message_id}: {e}")
            if not response_text:
                response_text = "¡Listo! Ya registramos tu petición para la radio. 🎵"
        if not response_text:
            response_text = "Lo siento, tuve un problema técnico. Un asesor humano te atenderá en breve."

    # 5. Enviar respuesta a Chatwoot
    await send_message_to_chatwoot(conversation_id, response_text)
    return True


# ======== WHATSAPP CLOUD API - LLAMADAS ENTRANTES ========
# Eventos de llamada (campo "calls" del webhook de Meta):
#   - "connect": un usuario de WhatsApp llama al número del negocio.
#       La API de Calling exige responder en 30-60 s con SDP/WebRTC para aceptar.
#       Como este bot es de texto/audio, por defecto se rechaza la llamada y se
#       invita al usuario a escribir por chat (ver WHATSAPP_CALL_AUTO_REJECT).
#   - "terminate": la llamada terminó (incluye estado y duración).
_SEEN_CALL_EVENTS: Set[str] = set()
_SEEN_CALL_EVENTS_MAX = 500


def verify_whatsapp_signature(raw_body: bytes, signature_header: Optional[str]) -> bool:
    """Valida X-Hub-Signature-256 de Meta usando WHATSAPP_APP_SECRET. Si no hay secret, no valida."""
    if not WHATSAPP_APP_SECRET:
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(WHATSAPP_APP_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


def _remember_call_event(key: str) -> bool:
    """Devuelve False si el evento ya se procesó (reintento de Meta)."""
    if key in _SEEN_CALL_EVENTS:
        return False
    if len(_SEEN_CALL_EVENTS) >= _SEEN_CALL_EVENTS_MAX:
        _SEEN_CALL_EVENTS.clear()
    _SEEN_CALL_EVENTS.add(key)
    return True


def _whatsapp_configured() -> bool:
    return bool(WHATSAPP_ACCESS_TOKEN and WHATSAPP_PHONE_NUMBER_ID)


async def _post_whatsapp_call_action(call_id: str, action: str) -> bool:
    """Llama a la Calls API de WhatsApp Cloud API con una acción (reject, terminate)."""
    if not _whatsapp_configured():
        logger.error("WhatsApp Cloud API incompleta (WHATSAPP_ACCESS_TOKEN / WHATSAPP_PHONE_NUMBER_ID)")
        return False
    url = f"{WHATSAPP_GRAPH_BASE}/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_NUMBER_ID}/calls"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {"messaging_product": "whatsapp", "call_id": call_id, "action": action}
    try:
        resp = await http_client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            logger.error(f"Error WhatsApp Calls API ({action}): {resp.status_code} - {resp.text}")
            return False
        logger.info(f"Llamada {call_id}: acción '{action}' aplicada")
        return True
    except Exception as e:
        logger.error(f"Excepción llamando a WhatsApp Calls API ({action}): {e}")
        return False


async def reject_whatsapp_call(call_id: str) -> bool:
    """Rechaza una llamada entrante de WhatsApp."""
    return await _post_whatsapp_call_action(call_id, "reject")


async def terminate_whatsapp_call(call_id: str) -> bool:
    """Termina una llamada activa de WhatsApp."""
    return await _post_whatsapp_call_action(call_id, "terminate")


async def send_whatsapp_text(to: str, text: str) -> bool:
    """Envía un mensaje de texto por WhatsApp Cloud API."""
    if not (_whatsapp_configured() and to and text):
        return False
    url = f"{WHATSAPP_GRAPH_BASE}/{WHATSAPP_API_VERSION}/{WHATSAPP_PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "text",
        "text": {"preview_url": False, "body": text[:WHATSAPP_CALL_REPLY_MAX]},
    }
    try:
        resp = await http_client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            logger.error(f"Error enviando WhatsApp a {to}: {resp.status_code} - {resp.text}")
            return False
        logger.info(f"Mensaje de WhatsApp enviado a {to}")
        return True
    except Exception as e:
        logger.error(f"Excepción enviando WhatsApp a {to}: {e}")
        return False


async def handle_whatsapp_call(call: Dict[str, Any], contact: Dict[str, Any]) -> bool:
    """Atiende un evento de llamada de WhatsApp Cloud API."""
    call_id = str(call.get("id") or "")
    event = str(call.get("event") or "")
    caller = str(call.get("from") or contact.get("wa_id") or "")
    profile_name = (contact.get("profile") or {}).get("name", "")

    if not call_id:
        logger.warning("Evento de llamada de WhatsApp sin id")
        return False

    if not _remember_call_event(f"{call_id}:{event}"):
        logger.info(f"Evento de llamada duplicado ignorado: {call_id} ({event})")
        return True

    if event == "connect":
        logger.info(
            f"📞 Llamada entrante de WhatsApp - caller={profile_name or 'Desconocido'} ({caller or 'sin número'}), "
            f"call_id={call_id}, dirección={call.get('direction', 'n/d')}"
        )
        if not WHATSAPP_CALL_AUTO_REJECT:
            logger.info(f"WHATSAPP_CALL_AUTO_REJECT desactivado: la llamada {call_id} no se atiende automáticamente")
            return True

        await reject_whatsapp_call(call_id)
        if WHATSAPP_CALL_REPLY_TEXT and caller:
            await send_whatsapp_text(caller, WHATSAPP_CALL_REPLY_TEXT)
        return True

    if event == "terminate":
        logger.info(
            f"📞 Llamada de WhatsApp terminada - call_id={call_id}, status={call.get('status', 'n/d')}, "
            f"duración={call.get('duration', 'n/d')}s"
        )
        return True

    logger.info(f"Evento de llamada de WhatsApp no manejado: {event} (call_id={call_id})")
    return True


async def process_whatsapp_webhook(payload: Dict[str, Any]) -> int:
    """Procesa el webhook de WhatsApp Cloud API. Devuelve el número de eventos de llamada procesados."""
    if payload.get("object") != "whatsapp_business_account":
        logger.info(f"Webhook WhatsApp ignorado (object={payload.get('object')})")
        return 0

    processed = 0
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            field = change.get("field", "")
            value = change.get("value", {}) or {}
            if field != "calls":
                # Los mensajes entrantes se atienden por el webhook de Chatwoot (/webhook)
                logger.info(f"Evento WhatsApp ignorado (field={field})")
                continue

            contacts = value.get("contacts", []) or []
            contact = contacts[0] if contacts else {}
            for call in value.get("calls", []) or []:
                if await handle_whatsapp_call(call, contact):
                    processed += 1
    return processed


# ======== ENDPOINTS ========
@app.get("/")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "ok",
        "bot": BOT_NAME,
        "company": COMPANY_NAME,
        "model": AZURE_FOUNDRY_DEPLOYMENT,
        "provider": "azure-foundry",
        "whatsapp_calls": {
            "webhook": "/webhook/whatsapp",
            "verified": bool(WHATSAPP_VERIFY_TOKEN),
            "api_configured": _whatsapp_configured(),
            "auto_reject": WHATSAPP_CALL_AUTO_REJECT,
        },
        "panel": {
            "url": "/panel",
            "enabled": bool(os.getenv("ADMIN_PASSWORD", "")),
        },
        "peticiones": {
            "enabled": peticiones.token_configurado(),
        },
    }


@app.get("/webhook/whatsapp")
async def whatsapp_verify(request: Request):
    """Verificación del webhook de WhatsApp Cloud API ante Meta (hub.challenge)."""
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token") or ""
    challenge = params.get("hub.challenge", "")

    if mode == "subscribe" and WHATSAPP_VERIFY_TOKEN and hmac.compare_digest(token, WHATSAPP_VERIFY_TOKEN):
        logger.info("Webhook de WhatsApp verificado por Meta")
        return PlainTextResponse(challenge, status_code=200)

    logger.warning("Verificación de webhook WhatsApp rechazada (token inválido o WHATSAPP_VERIFY_TOKEN no configurado)")
    return PlainTextResponse("Forbidden", status_code=403)


@app.post("/webhook/whatsapp")
async def whatsapp_webhook(request: Request):
    """Recibe eventos de WhatsApp Cloud API: llamadas (calls) y otros cambios."""
    raw_body = await request.body()

    if not verify_whatsapp_signature(raw_body, request.headers.get("X-Hub-Signature-256")):
        logger.warning("Firma X-Hub-Signature-256 inválida en webhook de WhatsApp")
        raise HTTPException(status_code=403, detail="Firma inválida")

    try:
        payload = json.loads(raw_body or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="JSON inválido")

    try:
        processed = await process_whatsapp_webhook(payload)
        return JSONResponse({"status": "processed" if processed else "ignored", "calls": processed})
    except Exception as e:
        logger.error(f"Error procesando webhook de WhatsApp: {e}")
        raise HTTPException(status_code=500, detail="Error interno")


@app.post("/webhook")
async def webhook(request: Request):
    """Endpoint para recibir webhooks de Chatwoot."""
    try:
        payload = await request.json()
        logger.debug(f"Webhook recibido: event={payload.get('event')}")

        processed = await process_webhook(payload)

        if processed:
            return JSONResponse({"status": "processed"})
        return JSONResponse({"status": "ignored"})
    except Exception as e:
        logger.error(f"Error procesando webhook: {e}")
        raise HTTPException(status_code=500, detail="Error interno")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=PORT)
