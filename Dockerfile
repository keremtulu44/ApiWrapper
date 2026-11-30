# syntax=docker/dockerfile:1
# Taban imaj özeti sabittir: Python 3.12.16 · Debian trixie · OpenSSL 3.5.7.
# Etiketin ileride kayması ağ/TLS davranışını sessizce değiştirmesin.
FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DEBIAN_FRONTEND=noninteractive

WORKDIR /app

# Yalnız container HEALTHCHECK için curl gerekir. Hedef-site tarayıcı girişi ve
# reCAPTCHA kaldırıldığı için Chromium/Playwright ve ~20 GUI kütüphanesi yoktur.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Bağımlılık katmanı uygulama kodundan önce: kod değişiklikleri pip cache'ini bozmaz.
COPY pyproject.toml README.md requirements.lock ./
RUN mkdir -p app && touch app/__init__.py \
 && pip install --no-cache-dir -c requirements.lock ".[tokens]"

COPY app ./app
COPY scripts/verify_lock.py ./scripts/verify_lock.py
# Kilidin üretimde kullanılan alt kümesi ve kritik yorumlayıcı/TLS sürümü doğrulanır.
RUN pip install --no-cache-dir --no-deps . \
 && python scripts/verify_lock.py requirements.lock --subset \
      --expect-python 3.12.16 --expect-openssl 3.5.7

COPY config ./config

RUN useradd --create-home --uid 10001 appuser \
 && mkdir -p /app/.cache \
 && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS "http://127.0.0.1:${PORT:-8000}/healthz" || exit 1

# Tek worker bilinçlidir: süreç-içi provider cooldown/sayaçları ve otopilot durumu
# bölünmez. Render'ın verdiği PORT kullanılır.
CMD ["/bin/sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log --workers 1"]
