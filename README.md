# KusBot — Agente IA de WhatsApp (Chatwoot + Azure AI Foundry)

Bot de atención para **Estación Kus Medios** construido con FastAPI. Recibe los mensajes entrantes de WhatsApp a través del webhook de **Chatwoot**, consulta el historial de la conversación, arma un **prompt dinámico** (contexto de marca + calendario semanal + publicaciones vigentes del panel) y responde con un modelo desplegado en **Azure AI Foundry / Azure OpenAI**.

Incluye además:

- **Panel de administración** (`/panel`) para cargar promociones, campañas de marketing, noticias, programación y avisos. Lo que esté **activo y vigente hoy** se inyecta automáticamente en el prompt de cada mensaje que llega por el webhook de Chatwoot.
- **Peticiones de canciones y dedicatorias** (`/peticiones/<token>`): cuando un oyente pide una canción por WhatsApp, el bot la guarda en SQLite y la muestra al locutor en una página con estados (pendiente, tocada, cancelada).
- **Webhook de llamadas de WhatsApp Cloud API** (`/webhook/whatsapp`) para recibir eventos de llamada (`connect` / `terminate`). Por defecto las llamadas entrantes se rechazan automáticamente y se invita al usuario a escribir por chat.
- **Dockerfile listo para Easypanel** (puertos 8000 y 80, volumen persistente `/data`, usuario sin privilegios y healthcheck).

---

## Flujo de un mensaje

1. Un cliente escribe por WhatsApp; Chatwoot lo recibe y envía un `POST /webhook` (evento `message_created`, `message_type: 0`).
2. El bot ignora lo que no sea mensaje entrante o que tenga la etiqueta de pausa (`PAUSE_LABEL`, por defecto `bot_off`).
3. Descarga adjuntos si los hay (imagen como `image_url`, audio convertido a MP3 con `ffmpeg` como `input_audio`).
4. **En cada mensaje** consulta SQLite (`content_store.get_current_items()`) y construye el prompt con:
   - Contexto del negocio y de marca (posicionamiento, audiencia, personalidad, objetivo de marketing).
   - Resumen del calendario semanal (`plan-marketing-semana.md`).
   - Bloque `PROMOCIONES Y CONTENIDO VIGENTE` con las publicaciones del panel activas y dentro de su vigencia, con la fecha de hoy.
   - Reglas para no inventar promociones, precios, códigos ni fechas que no estén en esa lista.
   - Reglas para detectar peticiones de canciones/dedicatorias y marcarlas con `[[PETICION]]{json}[[/PETICION]]`.
5. Llama a Azure AI Foundry y responde en la conversación de Chatwoot (`message_type: "outgoing"`).
6. Si la respuesta trae el marcador oculto `[[PETICION]]{json}[[/PETICION]]`:
   - Se valida la canción y se guarda en `peticiones.db` (deduplicada por `chatwoot_message_id`).
   - Se elimina el marcador (aunque el JSON sea inválido) para que nunca llegue al cliente.
   - Si el modelo respondió solo con el marcador, se envía una confirmación breve al oyente.

---

## Estructura del proyecto

| Archivo | Descripción |
| --- | --- |
| `main.py` | App FastAPI: webhook de Chatwoot (`/webhook`), llamadas de WhatsApp (`/webhook/whatsapp`), prompt dinámico, integración con Azure AI Foundry y Chatwoot. |
| `content_store.py` | Almacén SQLite (librería estándar) para el contenido del panel: validación, CRUD y consulta de elementos vigentes. |
| `panel.py` | Router `/panel`: login con cookie firmada, vistas HTML y API JSON de publicaciones. |
| `peticiones.py` | Módulo de peticiones: SQLite, validación, deduplicación, extracción del marcador del LLM y rutas `/peticiones/<token>`. |
| `run.py` | Arranque para Easypanel: escucha en `PORT` (8000) y en `EXTRA_PORT` (80) si el sistema lo permite. |
| `templates/panel.html` | Interfaz del panel (HTML/CSS/JS sin dependencias externas). |
| `templates/peticiones.html` | Página del locutor para ver y actualizar peticiones (HTML/CSS/JS sin dependencias externas). |
| `templates/login.html` | Formulario de acceso al panel. |
| `plan-marketing-semana.md` | Calendario semanal de contenido que se incluye como contexto interno del prompt. |
| `.env.example` | Plantilla documentada de variables de entorno (`.env` real no se versiona). |
| `Dockerfile` | Imagen de producción lista para Easypanel. |
| `.dockerignore` / `.gitignore` | Excluyen `.env`, `data/`, cachés, etc. |

---

## Variables de entorno

Copia `.env.example` a `.env` para desarrollo local o define estas variables en Easypanel.

### Negocio y marca

| Variable | Por defecto | Descripción |
| --- | --- | --- |
| `BOT_NAME` | `KusBot` | Nombre del asistente. |
| `COMPANY_NAME` | `Estacion Kus Medios` | Nombre de la empresa. |
| `COMPANY_DESCRIPTION` | (texto integrado) | Descripción del negocio que usa el prompt. |
| `BOT_TONE` | `Dinámico, fresco, cercano y profesional.` | Tono de comunicación. |
| `BOT_LANGUAGE` | `Español neutro.` | Idioma de respuesta. |
| `COMPANY_POSITIONING` | (texto integrado) | Propuesta de valor / posicionamiento. |
| `BOT_AUDIENCE` | (texto integrado) | Audiencia objetivo. |
| `BRAND_PERSONALITY` | (texto integrado) | Personalidad de marca. |
| `MARKETING_GOAL` | (texto integrado) | Objetivo de negocio/marketing. |
| `MARKETING_PLAN_PATH` | `plan-marketing-semana.md` | Ruta del calendario semanal (relativa a la raíz del proyecto). |

### Chatwoot

| Variable | Descripción |
| --- | --- |
| `CHATWOOT_URL` | URL base de tu Chatwoot, p. ej. `https://chatwoot.tudominio.com` (sin `/` final). |
| `CHATWOOT_API_TOKEN` | Token de acceso de un usuario/agente con permisos sobre la cuenta. |
| `CHATWOOT_ACCOUNT_ID` | ID numérico de la cuenta en Chatwoot. |
| `PAUSE_LABEL` | Etiqueta que pausa al bot en una conversación (por defecto `bot_off`). |
| `MAX_HISTORIAL` | Número máximo de mensajes previos que se envían al LLM (por defecto `20`). |

Configura el webhook de Chatwoot apuntando a `https://<tu-dominio>/webhook` y suscríbelo al evento **Mensaje creado** (`message_created`).

### Azure AI Foundry / Azure OpenAI

| Variable | Descripción |
| --- | --- |
| `AZURE_FOUNDRY_ENDPOINT` | Endpoint base del recurso, p. ej. `https://tu-recurso.openai.azure.com` (o URL completa `.../chat/completions?api-version=...`). |
| `AZURE_FOUNDRY_API_KEY` | API key del recurso. |
| `AZURE_FOUNDRY_DEPLOYMENT` | Nombre del despliegue del modelo (por defecto `gpt-4o-mini`). |
| `AZURE_FOUNDRY_API_VERSION` | Versión de API (por defecto `2024-10-21`). |

### Llamadas de WhatsApp Cloud API

| Variable | Descripción |
| --- | --- |
| `WHATSAPP_VERIFY_TOKEN` | Token secreto que tú eliges para verificar el webhook en Meta (`hub.verify_token`). |
| `WHATSAPP_ACCESS_TOKEN` | Token de acceso de WhatsApp Cloud API (Meta for Developers). |
| `WHATSAPP_PHONE_NUMBER_ID` | ID del número de WhatsApp Business (no es el número telefónico). |
| `WHATSAPP_APP_SECRET` | App Secret de la app de Meta. Si está presente, se valida la firma `X-Hub-Signature-256` en `POST /webhook/whatsapp`. |
| `WHATSAPP_API_VERSION` | Versión de Graph API (por defecto `v22.0`). |
| `WHATSAPP_CALL_AUTO_REJECT` | `true` para rechazar automáticamente llamadas entrantes (por defecto `true`). |
| `WHATSAPP_CALL_REPLY_TEXT` | Texto que se envía por WhatsApp al llamante tras rechazar la llamada (vacío = no enviar). |
| `WHATSAPP_CALL_REPLY_MAX` | Longitud máxima del texto de respuesta (por defecto `4096`). |

### Panel de administración y base de datos

| Variable | Por defecto | Descripción |
| --- | --- | --- |
| `ADMIN_PASSWORD` | (vacío) | Contraseña del panel. Si está vacía, `/panel` queda deshabilitado (HTTP 503). **Cámbiala en producción.** |
| `ADMIN_SESSION_SECRET` | (vacío) | Secreto opcional para firmar la cookie de sesión. Si está vacío se deriva de `ADMIN_PASSWORD`. |
| `PANEL_SESSION_HOURS` | `12` | Duración de la sesión del panel en horas. |
| `PANEL_COOKIE_SECURE` | `false` | Ponlo en `true` cuando publiques el panel detrás de HTTPS (recomendado en Easypanel). |
| `DB_PATH` | `data/kusbot.db` (local) | Ruta del archivo SQLite. **En la imagen Docker el valor por defecto es `/data/kusbot.db`** (volumen persistente). |

### Peticiones de canciones y dedicatorias

| Variable | Por defecto | Descripción |
| --- | --- | --- |
| `PETICIONES_TOKEN` | (vacío) | Token secreto del enlace de locutores (`/peticiones/<token>`). Si está vacío, la página queda deshabilitada (HTTP 503). |
| `PETICIONES_DB_PATH` | (opcional) | Ruta del archivo SQLite de peticiones. Si se omite, se usa la misma carpeta que `DB_PATH`: `/data/kusbot.db` → `/data/peticiones.db` (compatible con la app anterior). |

### Servidor

| Variable | Por defecto | Descripción |
| --- | --- | --- |
| `PORT` | `8000` | Puerto principal en el que escucha `uvicorn` dentro del contenedor. |
| `EXTRA_PORT` | `80` | Puerto extra que `run.py` intenta abrir además de `PORT` (útil si el dominio de Easypanel quedó apuntando al 80). Si no se puede abrir, el servicio sigue en `PORT`. Vacío lo desactiva. |

---

## Panel de administración (`/panel`)

- Abre `https://<tu-dominio>/panel` e inicia sesión con `ADMIN_PASSWORD`.
- Categorías disponibles: `promocion` (Promoción), `marketing` (Campaña de marketing), `noticia` (Noticia / Comunicado), `programacion` (Programación) y `aviso` (Aviso).
- Cada publicación tiene: categoría, título, contenido, `valid_from` / `valid_until` opcionales (formato `AAAA-MM-DD`, inclusivos) y un interruptor `active`.
- **Vigente hoy** = `active` es verdadero y la fecha de hoy está dentro de `valid_from`..`valid_until` (si una fecha está vacía, ese lado no caduca). Solo las publicaciones vigentes se incluyen en el prompt.
- Los cambios que hagas en el panel se aplican **al siguiente mensaje** que llegue por el webhook de Chatwoot; no hace falta reiniciar el servicio.

### Seguridad del panel

- La sesión usa una cookie `HttpOnly`, `SameSite=Lax`, firmada con HMAC-SHA256 y con caducidad (`PANEL_SESSION_HOURS`).
- Las mutaciones hechas con cookie exigen el header `X-Requested-With: panel` (protección CSRF básica).
- Para scripts/curl puedes autenticarte con el header `X-Admin-Token: <ADMIN_PASSWORD>` sin necesidad de cookie.
- En producción: usa una contraseña larga y única, define `ADMIN_SESSION_SECRET` con un valor aleatorio (p. ej. `openssl rand -hex 32`) y activa `PANEL_COOKIE_SECURE=true` bajo HTTPS.

### API JSON del panel

| Método | Ruta | Descripción |
| --- | --- | --- |
| `GET` | `/panel/api/meta` | Categorías disponibles, fecha de hoy y límites de longitud. |
| `GET` | `/panel/api/items` | Lista publicaciones. Filtros opcionales: `?category=promocion&active=true`. |
| `POST` | `/panel/api/items` | Crea una publicación (HTTP 201). |
| `PUT` | `/panel/api/items/{id}` | Actualiza una publicación (envía el objeto completo). |
| `DELETE` | `/panel/api/items/{id}` | Elimina una publicación. |

Ejemplo con curl:

```bash
# Crear una promoción vigente hoy y sin caducidad
curl -X POST "https://<tu-dominio>/panel/api/items" \
  -H "X-Admin-Token: <ADMIN_PASSWORD>" \
  -H "Content-Type: application/json" \
  -d '{
    "category": "promocion",
    "title": "20% de descuento en promoción de aniversario",
    "body": "Válido al escribirnos por WhatsApp mencionando el código ANIVERSARIO20.",
    "valid_from": null,
    "valid_until": null,
    "active": true
  }'

# Listar publicaciones
curl "https://<tu-dominio>/panel/api/items" -H "X-Admin-Token: <ADMIN_PASSWORD>"

# Editar (ID 1): desactivar
curl -X PUT "https://<tu-dominio>/panel/api/items/1" \
  -H "X-Admin-Token: <ADMIN_PASSWORD>" \
  -H "Content-Type: application/json" \
  -d '{
    "category": "promocion",
    "title": "20% de descuento en promoción de aniversario",
    "body": "Válido al escribirnos por WhatsApp mencionando el código ANIVERSARIO20.",
    "valid_from": null,
    "valid_until": null,
    "active": false
  }'

# Eliminar
curl -X DELETE "https://<tu-dominio>/panel/api/items/1" -H "X-Admin-Token: <ADMIN_PASSWORD>"
```

---

## Endpoints

| Método | Ruta | Uso |
| --- | --- | --- |
| `GET` | `/` | Healthcheck en JSON (incluye estado de WhatsApp, panel y peticiones). |
| `POST` | `/webhook` | Webhook de Chatwoot (mensajes entrantes). |
| `GET` | `/webhook/whatsapp` | Verificación del webhook de Meta (`hub.mode=subscribe`, `hub.verify_token`, `hub.challenge`). |
| `POST` | `/webhook/whatsapp` | Eventos de WhatsApp Cloud API; procesa el campo `calls` (`connect`, `terminate`). |
| `GET` | `/panel` | Panel de administración (requiere sesión). |
| `GET/POST` | `/panel/login`, `/panel/logout` | Inicio y cierre de sesión. |
| `*` | `/panel/api/...` | API JSON del panel. |
| `GET` | `/peticiones/<token>` | Página de peticiones para locutores. Filtro opcional `?estado=pendiente\|tocada\|cancelada\|todas` (por defecto `pendiente`). |
| `POST` | `/peticiones/<token>/estado` | Cambia el estado de una petición. Acepta formulario HTML (`id`, `estado`, `filtro`) o JSON (`{"id": 1, "estado": "tocada"}`). |

---

## Peticiones de canciones y dedicatorias

- El bot detecta una petición real de canción/dedicatoria en la conversación y responde al oyente de forma normal; internamente guarda la petición con canción, artista, dedicatoria, solicitante, teléfono (si Chatwoot lo envía), conversación y mensaje de origen.
- Los locutores abren `https://<tu-dominio>/peticiones/<PETICIONES_TOKEN>?estado=todas` para ver todas las peticiones. También hay pestañas para pendientes, tocadas y canceladas.
- La página se actualiza sola cada 30 segundos. Los botones **Marcar tocada**, **Cancelar** y **Reabrir como pendiente** envían el formulario y recargan la vista conservando el filtro.
- Si el enlace antiguo usaba un token fijo, basta con poner ese mismo valor en `PETICIONES_TOKEN` para que el enlace siga funcionando sin cambiar nada en el navegador de los locutores.
- La base de peticiones vive en `/data/peticiones.db` en producción (misma carpeta que `/data/kusbot.db`). Una base existente de la versión anterior se conserva: `init_db()` solo agrega las columnas que falten.
- Los endpoints de estado aceptan JSON o formulario; los errores de estado inválido devuelven 422 y una petición inexistente devuelve 404.

---

## Llamadas de WhatsApp

> Las llamadas entrantes llegan por el webhook de **WhatsApp Cloud API**, no por Chatwoot (Chatwoot no entrega eventos de llamada).

Configuración en Meta for Developers (app de WhatsApp Business):

1. URL de callback: `https://<tu-dominio>/webhook/whatsapp`
2. Verify token: el mismo valor de `WHATSAPP_VERIFY_TOKEN`.
3. En la suscripción del webhook, activa el campo **`calls`**.
4. Asegúrate de tener configurados `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID` y (recomendado) `WHATSAPP_APP_SECRET`.

Comportamiento:

- `GET /webhook/whatsapp` responde con el `hub.challenge` si el token coincide; si no, devuelve 403.
- `POST /webhook/whatsapp` valida `X-Hub-Signature-256` si `WHATSAPP_APP_SECRET` está definido.
- Al recibir `connect` y con `WHATSAPP_CALL_AUTO_REJECT=true`, el bot rechaza la llamada mediante la Calls API (`POST /{version}/{phone_number_id}/calls` con `action: "reject"`) y, si `WHATSAPP_CALL_REPLY_TEXT` no está vacío, envía al llamante un mensaje de texto de WhatsApp invitándolo a escribir por chat.
- Los eventos duplicados de Meta se ignoran en memoria (clave `call_id:event`). Esta deduplicación es por proceso, por lo que se recomienda **una sola réplica/worker**.
- Los eventos `terminate` solo se registran en el log (estado y duración).
- Los demás campos del webhook (por ejemplo `messages`) se ignoran: los mensajes entrantes se atienden por `/webhook` de Chatwoot.

**Limitación importante:** actualmente el bot **no contesta llamadas de voz con IA**. Para aceptar una llamada, la API de Calling de WhatsApp exige implementar un stack de medios WebRTC/SDP (negociación de audio en tiempo real) que está fuera del alcance de este servicio de texto. Por eso el comportamiento por defecto es rechazar y redirigir al chat.

---

## Ejecución local

Requisitos: Python 3.11+ y, para transcripción de notas de voz, `ffmpeg` instalado en el sistema.

```bash
python -m venv venv
# Windows: venv\Scripts\activate
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env   # edita .env con tus credenciales reales
uvicorn main:app --host 0.0.0.0 --port 8000
```

- Healthcheck: `http://localhost:8000/`
- Panel: `http://localhost:8000/panel`
- Peticiones: `http://localhost:8000/peticiones/<PETICIONES_TOKEN>`
- Las bases SQLite locales se crean en `data/kusbot.db` y `data/peticiones.db` (ignoradas por git).

---

## Despliegue en Easypanel

El proyecto ya está adaptado para Easypanel con el `Dockerfile` incluido.

### 1. Sube el código a GitHub

Easypanel construye desde un repositorio. Asegúrate de incluir todos los archivos de la aplicación:

```bash
git add main.py content_store.py panel.py peticiones.py run.py templates plan-marketing-semana.md Dockerfile .dockerignore .gitignore .env.example README.md
git commit -m "Integrar peticiones de canciones y radio en el bot"
git push origin main
```

> `.env` está en `.gitignore`: **no lo subas**. Los secretos se configuran en Easypanel.

### 2. Crea la app en Easypanel

1. En tu proyecto de Easypanel, pulsa **Create Service → App**.
2. **Source**: GitHub, repositorio `kusbot-whatsapp-chatwoot`, rama `main`.
3. **Build**: tipo **Dockerfile**, ruta `Dockerfile`.
4. **Ports / Domains**: añade tu dominio (por ejemplo `bot.tudominio.com`) apuntando al puerto **`8000`** y activa **HTTPS** (Let's Encrypt).
   - La imagen también intenta escuchar en el puerto `80` (ver `run.py` y `EXTRA_PORT`) para tolerar dominios que quedaron apuntando al 80 de una versión anterior. Aun así, lo recomendado es dejar el dominio en `8000` y no tener dos servicios con el mismo dominio.
5. **Volumes**: añade un volumen persistente con **Mount Path: `/data`**.
   - La imagen ya define `DB_PATH=/data/kusbot.db`, así que la base SQLite del panel (y `/data/peticiones.db` de las peticiones) queda en ese volumen y sobrevive a redeploys.
   - Si decides definir `DB_PATH` en las variables de entorno de Easypanel, usa `/data/kusbot.db` (no `data/kusbot.db`, que apuntaría al sistema de archivos efímero del contenedor).
6. **Environment**: agrega las variables de tu `.env` como variables de entorno de la app. Mínimo recomendado:

```env
# Negocio
BOT_NAME=KusBot
COMPANY_NAME=Estacion Kus Medios
BOT_TONE=Dinámico, fresco, cercano y profesional.
BOT_LANGUAGE=Español neutro.

# Chatwoot
CHATWOOT_URL=https://tu-chatwoot.ejemplo.com
CHATWOOT_API_TOKEN=...
CHATWOOT_ACCOUNT_ID=1
PAUSE_LABEL=bot_off
MAX_HISTORIAL=20

# Azure AI Foundry
AZURE_FOUNDRY_ENDPOINT=https://tu-recurso.openai.azure.com
AZURE_FOUNDRY_API_KEY=...
AZURE_FOUNDRY_DEPLOYMENT=gpt-4o-mini
AZURE_FOUNDRY_API_VERSION=2024-10-21

# WhatsApp Cloud API (llamadas)
WHATSAPP_VERIFY_TOKEN=...
WHATSAPP_ACCESS_TOKEN=...
WHATSAPP_PHONE_NUMBER_ID=...
WHATSAPP_APP_SECRET=...
WHATSAPP_API_VERSION=v22.0
WHATSAPP_CALL_AUTO_REJECT=true
WHATSAPP_CALL_REPLY_TEXT=Hola 👋 Por aquí no podemos atender llamadas, pero escríbenos por este chat y con gusto te ayudamos.

# Panel
ADMIN_PASSWORD=una_contrasena_larga_y_unica
ADMIN_SESSION_SECRET=un_valor_aleatorio_largo
PANEL_SESSION_HOURS=12
PANEL_COOKIE_SECURE=true

# Peticiones de canciones y dedicatorias (enlace de locutores)
PETICIONES_TOKEN=tu_token_secreto_para_peticiones

# Opcionales: COMPANY_DESCRIPTION, COMPANY_POSITIONING, BOT_AUDIENCE,
# BRAND_PERSONALITY, MARKETING_GOAL, MARKETING_PLAN_PATH, PETICIONES_DB_PATH
# No definas DB_PATH salvo que quieras sobrescribirlo (en el contenedor: /data/kusbot.db)
```

> En tu `.env` local usa `DB_PATH=data/kusbot.db` y `PANEL_COOKIE_SECURE=false` (HTTP local). En Easypanel usa `DB_PATH=/data/kusbot.db` y `PANEL_COOKIE_SECURE=true` (HTTPS).

7. Pulsa **Deploy** y espera a que el contenedor quede **running** (el healthcheck consulta `GET /`).

### 3. Verifica y conecta los webhooks

- `https://<tu-dominio>/` debe devolver JSON con `"status": "ok"`, `"panel": {"url": "/panel", "enabled": true}`, `"peticiones": {"enabled": true}` y el estado de `whatsapp_calls`.
- `https://<tu-dominio>/panel` debe mostrar el login del panel.
- `https://<tu-dominio>/peticiones/<PETICIONES_TOKEN>` debe mostrar la página de peticiones (con `?estado=todas` se ven todas). Si devuelve 503, falta `PETICIONES_TOKEN` en Environment.
- **Chatwoot**: configura el webhook en `https://<tu-dominio>/webhook` (evento *Mensaje creado*).
- **Meta (WhatsApp Cloud API)**: configura el callback en `https://<tu-dominio>/webhook/whatsapp` con tu `WHATSAPP_VERIFY_TOKEN` y suscribe el campo **`calls`**.

### Si el dominio da error 502 o el redeploy no responde

1. Revisa los logs del servicio: debe aparecer `KusBot escuchando en 0.0.0.0:8000` (y también `:80` si el contenedor pudo abrir el puerto extra).
2. En **Ports / Domains**, edita el dominio y verifica que el puerto interno sea **`8000`** (o `80` si usas el puerto extra). Si el dominio sigue apuntando al puerto viejo y no coincide con ningún puerto del contenedor, Easypanel devuelve 502.
3. Asegúrate de que exista **un solo servicio** con ese dominio y que no quede una app vieja escuchando en el puerto 80 ni dos servicios respondiendo el mismo webhook. Elimina o desactiva el servicio/ruta obsoleto antes de redeployar.
4. Confirma que las variables de entorno estén guardadas en **Environment** del servicio actual (no solo en tu `.env` local) y que el volumen esté montado en `/data`.
5. Vuelve a pulsar **Deploy** después de guardar cambios.

### Notas operativas de Easypanel

- **Una sola réplica**: SQLite y la deduplicación de eventos están pensadas para una instancia. No escales horizontalmente ni actives réplicas múltiples.
- **Zona horaria**: la imagen fija `TZ=America/Mexico_City` para que la vigencia de promociones use la fecha local de Irapuato. Puedes sobrescribirla en Easypanel si lo necesitas.
- **Puerto**: la imagen expone `8000` y `80`; `run.py` escucha en `PORT` (por defecto `8000`) e intenta abrir `EXTRA_PORT` (por defecto `80`). El dominio de Easypanel debe apuntar idealmente al `8000`, pero si quedó en `80` también responderá siempre que el contenedor pueda abrir ese puerto (la imagen otorga la capacidad `cap_net_bind_service` a Python para ello).
- **Proxy**: `run.py` arranca `uvicorn` con `--proxy-headers` y `FORWARDED_ALLOW_IPS=*` para respetar los encabezados del proxy de Easypanel (Traefik).
- **Actualizaciones**: haz commit y push a `main`; en Easypanel pulsa **Deploy** de nuevo. El volumen `/data` conserva las bases de datos.
- **Actualizar el calendario semanal**: edita `plan-marketing-semana.md` en el repo, haz push y redeploy.
- **Respaldos**: copia los archivos `/data/kusbot.db` (panel) y `/data/peticiones.db` (peticiones) desde el volumen para respaldar la información.
- **Archivos ignorados**: `.env`, `data/` y cachés no entran en la imagen (`.dockerignore`) ni en git (`.gitignore`).

---

## Notas y limitaciones

- El canal de mensajes es **Chatwoot**: este servicio no atiende mensajes directos de WhatsApp Cloud API (solo el campo `calls`). Si llega otro campo al webhook de WhatsApp, se ignora.
- Las llamadas no se responden con voz (requiere WebRTC/SDP); por defecto se rechazan y se redirige al chat.
- El bot solo debe ofrecer promociones/avisos que aparezcan en el bloque vigente del panel; el prompt se lo prohíbe explícitamente.
- La base de datos es SQLite local (sin dependencias externas); es adecuada para el volumen de escritura de un panel de administración y una sola instancia.
- No hay pruebas automatizadas dentro del repositorio; el healthcheck `/` y el login del panel permiten validar el despliegue rápidamente.
