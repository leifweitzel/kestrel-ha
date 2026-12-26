ARG BUILD_FROM
FROM $BUILD_FROM

RUN apk add --no-cache python3 py3-numpy tzdata ffmpeg

COPY run.sh /run.sh
COPY archiv.py /app/archiv.py
COPY web /app/web
RUN chmod a+x /run.sh

CMD [ "/run.sh" ]
