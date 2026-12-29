"""Prueft, ob ein Mensch zu sehen ist: im ganzen Clip oder laufend im ersten Bild genannter Dateien.

Eigener Prozess, damit der Speicher danach wieder frei ist.
"""
import json
import os
import subprocess
import sys

import numpy as np
import onnxruntime as ort

N = 416
MODELL = os.environ.get("ARCHIV_YOLOX", "/app/yolox_tiny.onnx")
SICHER, SCHWACH = 0.5, 0.35
HOECHSTENS = 40


def bilder(datei, filter_, *grenze):
    prozess = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-threads", "1", "-i", datei, "-an", *grenze, "-vf",
         f"{filter_}scale={N}:{N}:force_original_aspect_ratio=decrease,pad={N}:{N}:0:0:color=0x727272",
         "-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"], stdout=subprocess.PIPE)
    groesse = N * N * 3
    try:
        while len(roh := prozess.stdout.read(groesse)) == groesse:
            yield np.frombuffer(roh, np.uint8).reshape(N, N, 3).transpose(2, 0, 1)[None].astype(np.float32)
    finally:
        prozess.kill()
        prozess.wait()


def erkenner():
    o = ort.SessionOptions()
    o.intra_op_num_threads = 1
    o.enable_cpu_mem_arena = False
    netz = ort.InferenceSession(MODELL, o, providers=["CPUExecutionProvider"])
    eingang = netz.get_inputs()[0].name

    def wert(bild):
        aus = netz.run(None, {eingang: bild})[0][0]
        return float((aus[:, 4] * aus[:, 5]).max())  # Klasse 0 ist "person"
    return wert


def clip(datei, dauer):
    """Bilder alle 1,5 s, bei langen Clips entsprechend seltener."""
    werte = erkenner()
    schwach = gesehen = 0
    hoechster = 0.0
    for bild in bilder(datei, f"fps=1/{max(1.5, dauer / HOECHSTENS)},"):
        gesehen += 1
        wert = werte(bild)
        hoechster = max(hoechster, wert)
        schwach += wert >= SCHWACH
        if wert >= SICHER or schwach >= 3:
            print(json.dumps({"mensch": True, "wert": round(hoechster, 2)}))
            return
    if not gesehen:
        sys.exit("keine Bilder lesbar")
    print(json.dumps({"mensch": False, "wert": round(hoechster, 2)}))


def laufend():
    """Je Zeile eine Datei, je Antwort eine Zahl oder null."""
    werte = erkenner()
    for zeile in sys.stdin:
        wert = next((round(werte(b), 2) for b in bilder(zeile.strip(), "", "-frames:v", "1")), None)
        print(json.dumps(wert), flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "--laufend":
        laufend()
    else:
        clip(sys.argv[1], float(sys.argv[2]))
