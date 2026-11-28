FROM python:3.11-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# netcat for wait-for-db healthchecking; ffmpeg for HLS transcoding (without it every
# upload fails processing)
RUN apt-get update \
    && apt-get install -y --no-install-recommends netcat-openbsd ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source code
COPY . .

# Grant execution permissions
RUN chmod +x entrypoint.sh

# Run application through helper entrypoint
ENTRYPOINT ["./entrypoint.sh"]
