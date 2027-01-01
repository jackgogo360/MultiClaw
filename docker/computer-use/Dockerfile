FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    HOME=/tmp \
    XDG_RUNTIME_DIR=/tmp/xdg

RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb \
    fluxbox \
    xdotool \
    x11-utils \
    scrot \
    chromium \
    mousepad \
    ca-certificates \
    fonts-noto-cjk \
    fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 10001 -s /bin/sh computer \
    && mkdir -p /opt/multiclaw /workspace \
    && chown -R computer:computer /opt/multiclaw /workspace

COPY computer_daemon.py /opt/multiclaw/computer_daemon.py
RUN chmod 0555 /opt/multiclaw/computer_daemon.py

USER computer
WORKDIR /workspace

ENTRYPOINT ["python3", "/opt/multiclaw/computer_daemon.py"]
