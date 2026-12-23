# syntax=docker/dockerfile:1
FROM python:3.11-slim-bookworm AS build
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake git
COPY backend/requirements.txt backend/constraints.txt /src/
# GGML_NATIVE=OFF keeps the image portable: it runs on CPUs other than the one that built it.
# On x86 it still uses AVX2, which every machine since about 2015 has.
RUN CMAKE_ARGS="-DGGML_NATIVE=OFF" pip install --no-cache-dir --prefix=/install -r /src/requirements.txt

FROM python:3.11-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 1000 app && mkdir -p /app/models /app/data && chown -R app /app
COPY --from=build /install /usr/local
WORKDIR /app
COPY --chown=app backend ./backend
COPY --chown=app frontend ./frontend
USER app
ENV HOST=0.0.0.0 PORT=8000 PYTHONUNBUFFERED=1
EXPOSE 8000
VOLUME ["/app/models", "/app/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=5m \
    CMD python -c "import os, urllib.request as u; u.urlopen(f'http://127.0.0.1:{os.environ[\"PORT\"]}/health', timeout=4)"
CMD ["python", "-m", "backend"]
