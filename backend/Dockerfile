# AI DJ Studio — FastAPI Backend Container (Module 15 — REQ-011)
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

# Install Python dependencies first for layer caching
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /app/requirements.txt

# Copy backend source code and static audio assets directory
COPY app /app/app
COPY assets /app/assets
COPY migrations /app/migrations
COPY pytest.ini /app/pytest.ini

# Create non-root runtime user and ensure audio assets directory is writable for seed_data
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/assets/audio \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=3)" || exit 1

# Single Uvicorn worker matches the documented single-process RoomStateManager / SentimentEngine MVP boundary
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
