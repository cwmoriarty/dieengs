FROM python:3.12-slim

LABEL org.opencontainers.image.title="DieEngs BLE Bridge" \
      org.opencontainers.image.description="Two-way Bluetooth LE to HTTP and MQTT bridge" \
      org.opencontainers.image.source="https://github.com/cwmoriarty/dieengs" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DIEENGS_HOST=0.0.0.0 \
    DIEENGS_PORT=8000

WORKDIR /app

COPY pyproject.toml ./
RUN python -c "import pathlib, subprocess, sys, tomllib; data = tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8')); deps = data.get('build-system', {}).get('requires', []) + data['project']['dependencies']; subprocess.check_call([sys.executable, '-m', 'pip', 'install', '--no-cache-dir', *deps])"

COPY api ./api
COPY core ./core
COPY drivers ./drivers
COPY mqtt ./mqtt
COPY ui ./ui
COPY LICENSE THIRD_PARTY_LICENSES.md app.py cli.py config.py devices.yaml devices.example.yaml ./

RUN pip install --no-cache-dir --no-deps --no-build-isolation . && \
    python cli.py validate-drivers

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; port = os.getenv('DIEENGS_PORT', '8000'); urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=3)"]

CMD ["sh", "-c", "exec uvicorn app:app --host \"${DIEENGS_HOST:-0.0.0.0}\" --port \"${DIEENGS_PORT:-8000}\""]
