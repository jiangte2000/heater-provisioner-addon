ARG BUILD_FROM=ghcr.io/home-assistant/amd64-base-python:3.12-alpine3.20
FROM $BUILD_FROM

# Alpine packages belong to /usr/bin/python3, not the base image's /usr/local Python.
RUN apk add --no-cache \
    python3 \
    tzdata \
    ca-certificates \
    py3-flask \
    py3-requests \
    py3-pillow \
    py3-qrcode \
    py3-websocket-client

COPY run.sh /
COPY app.py adguard_connector.py network_control.py network_clients.py device_security.py /
# Fail the build if any runtime dependency or PNG encoder is unavailable.
RUN sed -i 's/\r$//' /run.sh && chmod a+x /run.sh \
    && /usr/bin/python3 -c "import flask, requests, qrcode, websocket; from io import BytesIO; from PIL import Image; qrcode.make('build-check').save(BytesIO(), format='PNG')" \
    && /usr/bin/python3 -m py_compile /app.py /adguard_connector.py /network_control.py /network_clients.py /device_security.py

CMD [ "/run.sh" ]
