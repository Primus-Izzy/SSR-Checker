# SSR Checker: Flask app + headless Chromium (installed by Playwright).
# Build:  docker build -t ssr-checker .
# Run:    docker run --rm -p 127.0.0.1:5000:5000 -v ssr-data:/data ssr-checker
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    SSR_DATA_DIR=/data \
    PYTHONPATH=/app/src

WORKDIR /app

COPY requirements.txt .
# libatomic1: needed by the Node runtime inside Playwright on the slim image.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && pip install -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 1000 app \
    && mkdir -p /data \
    && chown app:app /data

COPY --chown=app:app src ./src
COPY --chown=app:app examples ./examples
COPY --chown=app:app run.py ./

USER app
VOLUME /data
EXPOSE 5000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/health', timeout=4)"

# One worker: jobs run in threads of this process and are tracked in its memory.
# Scale the work with SSR_MAX_CONCURRENCY, not with more workers.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "8", "--timeout", "180", \
     "ssr_checker.web:create_app()"]
