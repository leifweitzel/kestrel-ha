# ab 3.24 gibt es whisper.cpp als fertiges Paket
FROM alpine:3.25

RUN apk add --no-cache python3 py3-numpy tzdata ffmpeg whisper.cpp

ADD --checksum=sha256:ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb \
    https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small-q5_1.bin /app/modell.bin
COPY archiv.py /app/archiv.py
COPY web /app/web

CMD [ "python3", "-u", "/app/archiv.py" ]
