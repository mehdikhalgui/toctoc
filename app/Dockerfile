FROM python:3.14-slim-trixie AS python

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

FROM livekit/livekit-server:v1.14.0 AS livekit

FROM ghcr.io/home-assistant/base-debian:trixie
ENV S6_KILL_GRACETIME=12000 S6_SERVICES_GRACETIME=12000
RUN apt-get update && apt-get install -y --no-install-recommends libstdc++6 libglib2.0-0 libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=python /usr/local /usr/local
COPY --from=livekit /livekit-server /usr/local/bin/livekit-server
WORKDIR /app
COPY bridge.py app.py manager.py ./
COPY rootfs /
RUN sed -i 's/\r$//' /etc/cont-init.d/00-toctoc.sh /etc/services.d/*/run \
    && chmod +x /etc/cont-init.d/00-toctoc.sh /etc/services.d/*/run \
    && python -c "import aiohttp, aiortc, av, livekit, numpy"
