FROM python:3.12-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg ca-certificates curl unzip && \
    curl -fsSL https://deno.land/install.sh | DENO_INSTALL=/usr/local sh && \
    curl -fsSL -L -o /usr/local/bin/bgutil-pot https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/v0.8.1/bgutil-pot-linux-x86_64 && \
    chmod +x /usr/local/bin/bgutil-pot && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -U pip "yt-dlp[default]" flask gunicorn && \
    SITE_DIR="$(python -c 'import site; print(site.getsitepackages()[0])')" && \
    curl -fsSL -L -o /tmp/bgutil-plugin.zip https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs/releases/download/v0.8.1/bgutil-ytdlp-pot-provider-rs.zip && \
    unzip -o /tmp/bgutil-plugin.zip -d "$SITE_DIR" && \
    rm -f /tmp/bgutil-plugin.zip

COPY app.py /app/app.py

RUN mkdir -p /tmp/yt_data && chmod -R 777 /tmp/yt_data /app

ENV HOME=/tmp
ENV PORT=7860
EXPOSE 7860

CMD ["sh", "-c", "/usr/local/bin/bgutil-pot server --host 127.0.0.1 --port 4416 >/tmp/bgutil.log 2>&1 & exec gunicorn -w 1 --threads 4 --timeout 0 -b 0.0.0.0:${PORT:-7860} app:app"]
