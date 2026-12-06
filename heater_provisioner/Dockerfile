ARG BUILD_FROM
FROM $BUILD_FROM

RUN apk add --no-cache python3 py3-pip

RUN pip3 install --no-cache-dir --break-system-packages \
    flask \
    requests \
    qrcode[pil] \
    pillow

COPY run.sh /
COPY app.py /
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]
