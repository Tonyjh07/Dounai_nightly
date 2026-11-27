FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    EMOTION_TTS_ROOT=/app \
    EMOTION_TTS_HOST=0.0.0.0 \
    EMOTION_TTS_PORT=8000 \
    EMOTION_TTS_DATA_DIR=/app/data

WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
COPY config ./config

RUN pip install . \
    && useradd --create-home --uid 10001 moodvoice \
    && mkdir -p /app/data \
    && chown -R moodvoice:moodvoice /app/data

USER moodvoice
VOLUME ["/app/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import json,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3); assert json.load(r)['status']=='ok'"

CMD ["moodvoice", "serve", "--host", "0.0.0.0", "--port", "8000"]
