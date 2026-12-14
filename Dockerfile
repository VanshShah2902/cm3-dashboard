# Cloud Run image for the CM3 dashboard.
#
# Mirrors the pattern campaign-dashboard already uses in this project:
# asia-south1, Cloud SQL reached through the connector rather than a
# public IP, and DATABASE_URL supplied from Secret Manager rather than
# baked in here. Nothing secret belongs in this file.
FROM python:3.11-slim

# psycopg2-binary ships its own libpq, so no build toolchain is needed.
# curl is kept only for the container healthcheck.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Requirements first so an unchanged dependency set reuses the layer.
# pandas and numpy are the slow part of the build and rarely move.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Cloud Run supplies PORT; 8080 is its default and the local fallback.
ENV PORT=8080
EXPOSE 8080

# --timeout 120 matches railway.toml. Two workers, as today, but note
# each carries its own in-memory cache -- which is one more reason the
# CM3 figures belong in Postgres rather than in process memory.
#
# --preload imports the app once before forking, so pandas and numpy are
# paid for a single time rather than per worker. That is most of the
# cold start on Cloud Run.
CMD exec gunicorn app:app \
      --bind 0.0.0.0:$PORT \
      --workers 2 \
      --threads 4 \
      --timeout 120 \
      --preload \
      --access-logfile - \
      --error-logfile -
