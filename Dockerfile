FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8001 \
    PRESENTATION_ARTIFACT_DIR=/app/artifacts

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
COPY backend/requirements.txt ./backend/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

# Optional: clone PPT Master into /app/ppt-master at build time if PPT_MASTER_REPO is provided.
ARG PPT_MASTER_REPO=""
RUN if [ -n "$PPT_MASTER_REPO" ]; then \
      git clone --depth 1 "$PPT_MASTER_REPO" /app/ppt-master && \
      pip install --no-cache-dir PyYAML skia-pathops; \
    fi

COPY backend ./backend
COPY frontend ./frontend
COPY docs ./docs
COPY ingestion.py speech_to_presentation.py ./

RUN mkdir -p /app/artifacts

EXPOSE 8001

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"PORT\", \"8001\")}/health?quick=1', timeout=3)"

CMD ["python", "ingestion.py"]
