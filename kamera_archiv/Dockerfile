# ab 3.24 gibt es whisper.cpp als fertiges Paket
FROM alpine:3.25

RUN apk add --no-cache python3 py3-numpy tzdata ffmpeg whisper.cpp py3-onnxruntime

ADD --checksum=sha256:ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb \
    https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small-q5_1.bin /app/modell.bin
ADD --checksum=sha256:427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7 \
    https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_tiny.onnx /app/yolox_tiny.onnx
COPY archiv.py mensch.py /app/
COPY web /app/web

CMD [ "python3", "-u", "/app/archiv.py" ]
