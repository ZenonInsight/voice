FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        libgomp1 \
        libglib2.0-0 \
        libsndfile1 \
        curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

COPY . .

# Ensure Python output is flushed immediately (visible in Docker/Coolify logs)
ENV PYTHONUNBUFFERED=1

EXPOSE 8000

RUN chmod +x start.sh

# All credentials come from VPS/Coolify environment variables — no .env needed
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -f http://localhost:8000/ || exit 1

CMD ["bash", "start.sh"]
