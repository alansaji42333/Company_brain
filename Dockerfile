# The screens are not committed to git (static/assets is ignored), so the
# image builds them. VITE_* values are baked in at build time, not read at
# startup: pass them as build args (Render and Railway do this automatically
# for environment variables of the same name).
FROM node:22-slim AS frontend

ARG VITE_AUTH0_DOMAIN=""
ARG VITE_AUTH0_CLIENT_ID=""
ARG VITE_AUTH0_AUDIENCE=""
ARG VITE_GOOGLE_CLIENT_ID=""

WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build


FROM python:3.11-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt


FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

WORKDIR /app

RUN useradd -m -u 1000 appuser

COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

RUN mkdir -p /app/data/skills

COPY . .
COPY --from=frontend /src/static ./static

RUN chown -R appuser:appuser /app && chmod +x scripts/entrypoint.sh

USER appuser

# Fetch the tokenizer and the 80 MB embedding model now. Otherwise every new
# container downloads them during its first sync or chat, with all workers
# writing to the same file at once.
ENV TIKTOKEN_CACHE_DIR=/home/appuser/.cache/tiktoken
RUN python -c "import tiktoken; tiktoken.get_encoding('cl100k_base'); from chromadb.utils.embedding_functions import DefaultEmbeddingFunction; DefaultEmbeddingFunction()(['ready'])"

EXPOSE 8000

ENTRYPOINT ["scripts/entrypoint.sh"]