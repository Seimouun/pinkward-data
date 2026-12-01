# Pinkward-Server (Freunde, Online-Status, KI-Analyse). Gebaut aus dem Repo-Wurzelordner:
#   docker compose -f deploy/docker-compose.yml up -d --build
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pinkward_server/requirements.txt .
RUN pip install -r requirements.txt

COPY pinkward_server ./pinkward_server
RUN useradd --create-home server && mkdir -p /data && chown server /data
USER server

VOLUME ["/data"]
EXPOSE 8000
# Ein Worker: Online-Status und laufende KI-Analysen liegen im Speicher dieses Prozesses.
CMD ["uvicorn", "pinkward_server.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers"]
