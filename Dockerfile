FROM python:3.12-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates curl unzip && \
    curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -U pip "yt-dlp[default]" flask gunicorn

COPY app.py /app/app.py

RUN mkdir -p /tmp/yt_data && chmod -R 777 /tmp/yt_data /app

ENV HOME=/tmp
ENV PORT=7860
EXPOSE 7860

CMD ["sh", "-c", "gunicorn -w 1 --threads 4 --timeout 0 -b 0.0.0.0:${PORT:-7860} app:app"]
