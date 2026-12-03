# Atlas — single-container Slim Core: holographic HUD (/hud/) + zero-key voice.
# Build:  docker compose build
# Run:    docker compose up -d   ->  https://<IP>:8109/hud/
FROM python:3.12-slim

# Minimal system runtime: curl (healthcheck / model download), ffmpeg (audio), CA certs.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Slim Core + zero-key voice stack (SenseVoiceSmall ASR via sherpa-onnx int8 + free Edge-TTS).
RUN pip install --no-cache-dir \
    "fastapi>=0.115" \
    "uvicorn[standard]>=0.30" \
    "httpx>=0.27" \
    "pydantic>=2.7" \
    "PyYAML>=6" \
    "websockets>=12" \
    "cryptography>=42" \
    "Pillow>=10.0" \
    "sqlite-vec>=0.1.6" \
    "edge-tts>=6.1" \
    "numpy>=1.26" \
    "sherpa-onnx>=1.10"

WORKDIR /app
COPY . /app

RUN chmod +x /app/deploy/docker-entrypoint.sh

EXPOSE 8109

# Self-signed HTTPS is the compose default; probe both schemes.
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD curl -ksSf http://127.0.0.1:8109/health/live || curl -ksSf https://127.0.0.1:8109/health/live || exit 1

ENTRYPOINT ["/app/deploy/docker-entrypoint.sh"]