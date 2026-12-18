# syntax=docker/dockerfile:1
# KusBot - Agente IA para WhatsApp (Chatwoot + Azure AI Foundry)
# Imagen lista para desplegar en Easypanel (tipo de build: Dockerfile).
# - Escucha en 0.0.0.0:$PORT (por defecto 8000)
# - Guarda la base SQLite del panel en el volumen persistente /data (DB_PATH=/data/kusbot.db)
# - Usuario sin privilegios y healthcheck contra GET /

FROM python:3.11-slim

# ffmpeg: conversion de notas de voz (Opus/OGG -> MP3)
# tzdata: fecha local correcta para la vigencia de promociones del panel
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    tzdata \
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
COPY --chown=kusbot:kusbot main.py content_store.py panel.py ./
COPY --chown=kusbot:kusbot templates ./templates
COPY --chown=kusbot:kusbot plan-marketing-semana.md ./

USER kusbot

# En Easypanel: monta un volumen persistente en /data (la base vive en /data/kusbot.db)
VOLUME ["/data"]

# Puerto del contenedor (en Easypanel configura el dominio apuntando al puerto 8000)
EXPOSE 8000

# Healthcheck usando solo la libreria estandar de Python
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/' % os.getenv('PORT', '8000'), timeout=4)" || exit 1

# Arranque: exec para que uvicorn reciba las senales de parada del contenedor
# --proxy-headers respeta X-Forwarded-* detras del proxy de Easypanel (Traefik)
CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers"]
