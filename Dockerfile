# syntax=docker/dockerfile:1
# KusBot - Agente IA para WhatsApp (Chatwoot + Azure AI Foundry)
# Imagen lista para desplegar en Easypanel (tipo de build: Dockerfile).
# - Escucha en 0.0.0.0:$PORT (por defecto 8000)
# - Guarda la base SQLite del panel en el volumen persistente /data (DB_PATH=/data/kusbot.db)
# - Usuario sin privilegios y healthcheck contra GET /

FROM python:3.11-slim

# ffmpeg: conversion de notas de voz (Opus/OGG -> MP3)
# tzdata: fecha local correcta para la vigencia de promociones del panel
# libcap2-bin: permite al usuario sin privilegios abrir tambien el puerto 80 (ver run.py)
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    tzdata \
    libcap2-bin \
    && rm -rf /var/lib/apt/lists/*

# Variables de entorno de la imagen (Easypanel las puede sobrescribir desde su panel)
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=America/Mexico_City \
    PORT=8000 \
    DB_PATH=/data/kusbot.db \
    FORWARDED_ALLOW_IPS=*

# Directorio de trabajo
WORKDIR /app

# Instalar dependencias primero para aprovechar la cache de capas
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Usuario sin privilegios y volumen persistente de la base de datos
RUN groupadd --gid 10001 kusbot \
    && useradd --uid 10001 --gid kusbot --no-create-home --shell /usr/sbin/nologin kusbot \
    && mkdir -p /data \
    && chown -R kusbot:kusbot /data

# Codigo de la aplicacion, plantillas del panel y calendario de contenido
COPY --chown=kusbot:kusbot main.py content_store.py panel.py peticiones.py run.py ./
COPY --chown=kusbot:kusbot templates ./templates
COPY --chown=kusbot:kusbot plan-marketing-semana.md ./

# Permite que el usuario sin privilegios kusbot escuche tambien en el puerto 80.
# run.py intenta abrir PORT (8000) y EXTRA_PORT (80); si el 80 falla, sigue en 8000.
RUN setcap 'cap_net_bind_service=+ep' /usr/local/bin/python3.11

USER kusbot

# En Easypanel: monta un volumen persistente en /data (la base vive en /data/kusbot.db)
VOLUME ["/data"]

# Puertos del contenedor (el dominio de Easypanel puede apuntar al 8000 o al 80)
EXPOSE 8000 80

# Healthcheck usando solo la libreria estandar de Python
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/' % os.getenv('PORT', '8000'), timeout=4)" || exit 1

# Arranque: run.py abre PORT (8000) y EXTRA_PORT (80) con uvicorn y --proxy-headers.
CMD ["python", "run.py"]
