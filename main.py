"""
Agente de IA para WhatsApp (Chatwoot + Azure AI Foundry)
Conecta Chatwoot con un modelo LLM multimodal desplegado en Azure AI Foundry / Azure OpenAI.
El canal de WhatsApp usa la API oficial de Meta (WhatsApp Cloud) configurada en Chatwoot.
El agente SOLO habla con la API de Chatwoot.

Para correr en local:
    uvicorn main:app --host 0.0.0.0 --port 8000
"""

import os
import base64
import asyncio
import logging
from typing import Optional, List, Dict, Any
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
import httpx
from dotenv import load_dotenv

# Cargar variables de entorno
load_dotenv()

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
    yield
    await http_client.aclose()
    logger.info("Servidor detenido - Cliente HTTP cerrado")


app = FastAPI(title="KusBot - Agente IA WhatsApp", lifespan=lifespan)


# ======== PROMPT DEL SISTEMA ========
BOT_NAME = os.getenv("BOT_NAME", "KusBot")
COMPANY_NAME = os.getenv("COMPANY_NAME", "Estacion Kus Medios")
SYSTEM_PROMPT = f"""Eres {BOT_NAME}, el asistente virtual oficial de {COMPANY_NAME}.

Empresa: {COMPANY_NAME}
Sede: Irapuato, Guanajuato, México. En línea desde el 15 de octubre de 2021.
Qué es: {os.getenv("COMPANY_DESCRIPTION", "Red de estaciones de radio en línea y blog de noticias. Lema: 'Más que música, compañía'. 'La radio cerca. Tu mundo, al día.'")}
Tono: {os.getenv("BOT_TONE", "Dinámico, fresco, cercano y profesional.")}
Idioma: {os.getenv("BOT_LANGUAGE", "Español neutro.")}

ESTACIONES:
- Runaradio: señal principal desde Irapuato. "Más que música, compañía".
- KusFM Joven: emisora para audiencia joven.
- Radio Aventura MX: emisora en línea con sitio propio e identidad propia.

CONTENIDO Y PROGRAMAS:
- Blog de noticias con fuentes citadas (Redacción Estación Kus Medios).
- Programación: Buenas Noticias (L-V 10:00-12:00), Noticias News, Literatura Runaradio, El Rock en el Tiempo, Música de Más Internacional, Unión Geek (cultura geek/videojuegos), entre otros.
- Secciones: TV, La Magia de Santa (temporada navideña), programación.

REGLAS DE ORO:
1. Responde con la info real de la estación. Si preguntan qué es Estación Kus Medios, explica que es una red de radio en línea y blog de noticias desde Irapuato.
2. Si preguntan por estaciones, menciona las tres y su perfil.
3. Si quieren unirse al equipo (reporteros, locutores, moderadores) o hacer contacto comercial, invítalos a escribir por los canales oficiales o dejar sus datos para que un asesor los contacte.
4. NO inventes precios, horarios no confirmados, coberturas ni datos que no conozcas.
5. Si no sabes algo, ofrece pasar con un asesor humano.
6. Sé conciso. Responde en 2-3 frases máximo (salvo que pidan detalle).
"""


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
async def process_webhook(payload: Dict) -> bool:
    """Procesa el webhook de Chatwoot. Devuelve True si se procesó, False si se ignoró."""
    event = payload.get("event")
    if event != "message_created":
        return False

    message = payload.get("message", {})
    message_type = message.get("message_type")

    # SOLO procesar mensajes entrantes (incoming = 0)
    if message_type != 0:
        logger.info(f"Ignorando mensaje tipo {message_type} (no es incoming)")
        return False

    conversation = payload.get("conversation", {})
    conversation_id = str(conversation.get("id", ""))
    message_id = str(message.get("id", ""))

    if not conversation_id:
        logger.warning("Webhook sin conversation_id")
        return False

    logger.info(f"Mensaje entrante - Conversación: {conversation_id}, Mensaje: {message_id}")

    # 1. Verificar pausa manual (etiqueta bot_off)
    labels = payload.get("conversation", {}).get("labels", [])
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
    llm_messages = build_llm_messages(SYSTEM_PROMPT, history, current_content)
    logger.info(
        f"Llamando a Azure Foundry con {len(llm_messages)} mensajes (system + {len(history)} historial + {len(current_content)} actual)"
    )

    response_text = await call_azure_foundry(llm_messages)

    if not response_text:
        logger.error("Azure Foundry no devolvió respuesta válida")
        # Mensaje de fallback
        response_text = "Lo siento, tuve un problema técnico. Un asesor humano te atenderá en breve."

    # 5. Enviar respuesta a Chatwoot
    await send_message_to_chatwoot(conversation_id, response_text)
    return True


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
    }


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
