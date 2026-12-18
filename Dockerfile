# Dockerfile para EducaBot - Agente IA WhatsApp
# Basado en python:3.11-slim con ffmpeg para conversión de audio

FROM python:3.11-slim

# Instalar ffmpeg (necesario para convertir notas de voz Opus/OGG a MP3)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Variables de entorno para Python
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# Directorio de trabajo
WORKDIR /app

# Copiar e instalar dependencias
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copiar código de la aplicación
COPY main.py .

# Puerto (se sobrescribe con variable de entorno PORT en runtime)
EXPOSE 8000

# Comando de arranque
CMD ["sh", "-c", "uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000}"]