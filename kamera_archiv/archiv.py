"""Kamera-Archiv: Clips bei Bewegung, lokal mitgeschrieben, abrufbar nur im Heimnetz mit Passwort."""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import wave
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

DATA = Path(os.environ.get("ARCHIV_DATA", "/data"))
PUFFER = Path(os.environ.get("ARCHIV_PUFFER", "/tmp/puffer"))
WEB = Path(__file__).parent / "web"
HA_API = os.environ.get("HA_API", "http://supervisor/core/api")
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
PORT = int(os.environ.get("ARCHIV_PORT", "8766"))
CLIPS = DATA / "clips"
OPT = json.loads((DATA / "options.json").read_text())

BREITE, HOEHE, BILDER = 160, 90, 4
VORLAUF, NACHLAUF, MAX_CLIP = 7, 15, 600
SEGMENT = 4
MIN_FREI = 20 * 1024**3
RATE = 16000
MODELL = os.environ.get("ARCHIV_MODELL", "/app/modell.bin")
BEDARF = 600
# Grad: ab WARM keine neue Mitschrift, ab PAUSE anhalten, bis WEITER abgekuehlt ist, ab HEISS abbrechen
WARM, WEITER, PAUSE, HEISS = 75, 74, 78, 82


def log(*teile):
    print(datetime.now().strftime("%H:%M:%S"), *teile, flush=True)


# ---------- Home Assistant ----------

def ha(pfad, daten=None):
    anfrage = urllib.request.Request(
        f"{HA_API}/{pfad}",
        data=None if daten is None else json.dumps(daten).encode(),
        headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(anfrage, timeout=5) as antwort:
        return json.load(antwort)


# ---------- Bewegung ----------

def weich(bild, r):
    """Mittelwert ueber (2r+1) x (2r+1) Pixel."""
    k = 2 * r + 1
    summe = np.pad(np.pad(bild, r, mode="edge"), ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    return (summe[k:, k:] - summe[:-k, k:] - summe[k:, :-k] + summe[:-k, :-k]) / (k * k)


class Bewegung:
    """Vergleicht Kanten und Muster mit dem Bild vor einer Sekunde.

    Der Logarithmus minus seiner weichen Fassung laesst gleichmaessig helleres oder dunkleres Licht herausfallen.
    Ein Lichtwechsel ist nach einer Sekunde vorbei, ein Mensch bewegt sich weiter.
    """

    FENSTER, NOETIG = 12, 7
    KONTRAST, STUFEN = 0.10, 4.5  # noetige Aenderung: relativ und in Graustufen (gegen Bildrauschen)

    def __init__(self, empfindlichkeit):
        self.anteil = {1: 0.03, 2: 0.015, 3: 0.007, 4: 0.004, 5: 0.002}[empfindlichkeit]
        self.roh = []
        self.vorher = []
        self.treffer = []

    def pruefe(self, bild):
        self.roh = (self.roh + [bild.astype(np.float64)])[-2:]
        glatt = weich(sum(self.roh) / len(self.roh), 1)
        log_bild = np.log(glatt + 16)
        muster = log_bild - weich(log_bild, 5)
        self.vorher = (self.vorher + [(muster, glatt)])[-BILDER - 1:]
        if len(self.vorher) <= BILDER:
            return False
        altes_muster, altes_glatt = self.vorher[0]
        aenderung = np.abs(muster - altes_muster)
        anteil = float(((aenderung > self.KONTRAST) & (aenderung * (np.minimum(glatt, altes_glatt) + 16) > self.STUFEN)).mean())
        self.treffer = (self.treffer + [self.anteil <= anteil < 0.6])[-self.FENSTER:]
        return sum(self.treffer) >= self.NOETIG


# ---------- Aufnahme ----------

class Aufnahme:
    def __init__(self):
        self.zustand = "aus"
        self.ton = True
        self.prozess = None
        self.ereignis = None
        self.neu = threading.Event()
        self.frisch = threading.Event()
        self.fehler = 0

    def soll(self):
        """Schalter in HA. Unbekannt heisst: nichts Neues starten, Laufendes weiterlaufen lassen."""
        try:
            wert = ha(f"states/{OPT['schalter']}")["state"]
            return {"on": True, "off": False}.get(wert)
        except Exception:
            return None

    def befehl(self):
        """Ton zuerst oeffnen: so liegen Bild und Ton auf ca. 30 ms zusammen. Das Bild behaelt die Zeitstempel der Kamera, sonst ruckelt es."""
        video = json.loads(os.environ.get("ARCHIV_VIDEO", "null")) or [
            "-rtsp_transport", "tcp", "-timeout", "10000000", "-i", OPT["stream"]]
        audio = json.loads(os.environ.get("ARCHIV_AUDIO", "null")) or ["-f", "pulse", "-i", "default"]
        bild = "1:v" if self.ton else "0:v"
        befehl = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", *(audio if self.ton else []), *video,
                  "-map", bild, "-c:v", "copy"]
        if self.ton:
            # der voreingestellte AAC-Coder (nmr) von ffmpeg 9 haengt sich bei manchem Ton auf
            befehl += ["-map", "0:a", "-c:a", "aac", "-aac_coder", "fast", "-b:a", "64k", "-ac", "1", "-af", "aresample=async=1000"]
        befehl += ["-f", "segment", "-segment_time", str(SEGMENT), "-segment_format", "mpegts", "-strftime", "1",
                   str(PUFFER / "%Y%m%d-%H%M%S.ts"),
                   "-map", bild, "-vf", f"fps={BILDER},scale={BREITE}:{HOEHE}:flags=area,format=gray",
                   "-f", "rawvideo", "pipe:1"]
        return befehl

    def segmente(self):
        return [(datetime.strptime(p.stem, "%Y%m%d-%H%M%S").timestamp(), p) for p in sorted(PUFFER.glob("*.ts"))]

    def lauf(self):
        """Ein ffmpeg-Durchgang: Bilder pruefen, Puffer pflegen, Ereignisse schneiden."""
        for p in PUFFER.glob("*.ts"):
            p.unlink()
        self.prozess = subprocess.Popen(self.befehl(), stdout=subprocess.PIPE)
        beginn = self.letztes_bild = time.time()
        bewegung = Bewegung(OPT["empfindlichkeit"])
        groesse = BREITE * HOEHE
        letzte_pflege = 0
        while True:
            roh = self.prozess.stdout.read(groesse)
            if len(roh) < groesse:
                break
            jetzt = self.letztes_bild = time.time()
            if self.zustand not in ("bereit", "nimmt auf"):
                self.zustand = "bereit"
                log("Kamera laeuft", "mit Ton" if self.ton else "OHNE Ton")
            if jetzt - beginn > 60:
                self.fehler = 0
            # die ersten Sekunden regelt die Kamera die Belichtung ein
            if bewegung.pruefe(np.frombuffer(roh, np.uint8).reshape(HOEHE, BREITE)) and jetzt - beginn > 3:
                if self.ereignis is None:
                    self.ereignis = {"von": jetzt, "letzte": jetzt}
                    self.zustand = "nimmt auf"
                    log("Bewegung")
                self.ereignis["letzte"] = jetzt
            e = self.ereignis
            if e and (jetzt - e["letzte"] > NACHLAUF + SEGMENT + 1 or jetzt - e["von"] > MAX_CLIP):
                weiter = jetzt - e["letzte"] <= NACHLAUF
                bis = jetzt if weiter else e["letzte"] + NACHLAUF
                self.schneide(e["von"] - (0 if e.get("folge") else VORLAUF), bis, e["von"])
                self.ereignis = {"von": jetzt, "letzte": e["letzte"], "folge": True} if weiter else None
                self.zustand = "nimmt auf" if weiter else "bereit"
            if not self.ton and self.ereignis is None and jetzt - beginn > 300:
                log("Versuche wieder mit Ton")
                self.ton, self.fehler = True, 0
                self.prozess.terminate()
                break
            if self.ereignis is None and jetzt - letzte_pflege > SEGMENT:
                letzte_pflege = jetzt
                for start, p in self.segmente():
                    if start < jetzt - VORLAUF - 3 * SEGMENT:
                        p.unlink()
        self.prozess.wait()
        # Abbruch oder Ausschalten: Begonnenes noch sichern
        if self.ereignis:
            e, self.ereignis = self.ereignis, None
            self.schneide(e["von"] - VORLAUF, time.time(), e["von"], alles=True)

    def schneide(self, von, bis, bewegung, alles=False):
        segmente = self.segmente()
        fertig = segmente if alles else segmente[:-1]
        starts = [s for s, _ in segmente] + [time.time()]
        wahl = [(s, p) for i, (s, p) in enumerate(fertig) if starts[i + 1] > von and s < bis]
        if not wahl:
            return
        start = datetime.fromtimestamp(wahl[0][0])
        ordner = CLIPS / start.strftime("%Y-%m-%d")
        ordner.mkdir(parents=True, exist_ok=True)
        name = start.strftime("%H%M%S")
        while (ordner / f"{name}.json").exists():
            name = f"{int(name) + 1:06d}"
        teil = ordner / f"{name}.part"
        try:
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                            "-i", "concat:" + "|".join(str(p) for _, p in wahl),
                            "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(teil)], check=True, timeout=120)
            stelle = max(0, bewegung - wahl[0][0])
            for sekunde in (stelle, 0):
                subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-ss", f"{sekunde:.1f}",
                                "-i", str(teil), "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5",
                                str(ordner / f"{name}.jpg")], timeout=60)
                if (ordner / f"{name}.jpg").exists():
                    break
            teil.rename(ordner / f"{name}.mp4")
            dauer = starts[segmente.index(wahl[-1]) + 1] - wahl[0][0]
            speichere(ordner / f"{name}.json", {"start": start.isoformat(), "dauer": round(dauer), "ton": self.ton,
                                                "status": "neu" if OPT["nur_menschen"] else nach_pruefung(self.ton), "text": []})
            log(f"Clip {start:%H:%M:%S}, {dauer:.0f} s")
            self.frisch.set()
            self.neu.set()
        except Exception as fehler:
            log("Clip fehlgeschlagen:", fehler)
            teil.unlink(missing_ok=True)

    def ende(self, *_):
        """Beim Stoppen der App den laufenden Clip noch sichern."""
        self.schluss = True
        self.an = False
        if self.prozess and self.prozess.poll() is None:
            self.prozess.terminate()

    def start(self):
        threading.Thread(target=self.waechter, daemon=True).start()
        while not self.schluss:
            if not self.an:
                self.zustand = "aus"
                time.sleep(1)
                continue
            self.zustand = "verbindet"
            self.lauf()
            if self.an:
                self.zustand = "gestoert"
                self.fehler += 1
                if self.fehler == 4 and self.ton:
                    self.ton = False
                    log("Mikrofon oder Kamera macht Probleme, versuche es ohne Ton")
                elif self.fehler > 4 and self.fehler % 10 == 0:
                    self.ton = True
                time.sleep(min(60, 3 * self.fehler))

    an = False
    schluss = False
    beendet = None
    letztes_bild = 0

    def waechter(self):
        gemeldet = None
        while not self.schluss:
            soll = self.soll()
            if soll is not None and soll != self.an and not self.schluss:
                self.an = soll
                log("Aufnahme eingeschaltet" if soll else "Aufnahme ausgeschaltet")
                if soll:
                    self.fehler, self.ton = 0, True
                else:
                    brich_mitschrift_ab("ausgeschaltet")
            if not self.an and self.prozess and self.prozess.poll() is None:
                # einmal freundlich, damit das letzte Stueck noch geschrieben wird, dann hart
                if self.beendet is not self.prozess:
                    self.beendet, frist = self.prozess, time.time() + 8
                    self.prozess.terminate()
                elif time.time() > frist:
                    self.prozess.kill()
            elif self.an and self.prozess and self.prozess.poll() is None and time.time() - self.letztes_bild > 45:
                log("Seit 45 s kein Bild, starte neu")
                self.prozess.kill()
            bild = (self.zustand, self.ton, int(time.time() / 60))
            if bild != gemeldet:
                try:
                    ha("states/sensor.kamera_archiv", {"state": self.zustand, "attributes": {
                        "friendly_name": "Kamera-Archiv", "arbeitsspeicher_frei_mb": speicher_frei(), "temperatur": round(temperatur()), "icon": "mdi:cctv", "ton": self.ton}})
                    gemeldet = bild
                except Exception:
                    pass
            time.sleep(2)


# ---------- Menschen erkennen ----------

def nach_pruefung(ton):
    return "wartet" if ton and OPT["mitschrift"] else "ohne"


def menschen(aufnahme):
    """Neue Clips zuerst, dann einmalig der Altbestand. Ohne klares Ergebnis bleibt ein Clip erhalten."""
    if not OPT["nur_menschen"]:
        return
    versuche = {}
    while True:
        offen = []
        for meta in alle_clips():
            try:
                daten = json.loads(meta.read_text())
            except (OSError, ValueError):
                continue
            if daten["status"] == "neu":
                offen.insert(0, (meta, daten))
            elif "mensch" not in daten:
                offen.append((meta, daten))
        if offen and (offen[0][1]["status"] == "neu" or temperatur() < WARM and aufnahme.zustand != "nimmt auf"):
            meta, daten = offen[0]
            neu = daten["status"] == "neu"
            try:
                lauf = subprocess.run(["sh", "-c", 'echo 950 > /proc/self/oom_score_adj; exec nice -n 15 "$@"', "sh", "python3",
                                       str(Path(__file__).parent / "mensch.py"), str(meta.with_suffix(".mp4")), str(daten["dauer"])],
                                      capture_output=True, text=True, check=True, timeout=300)
                ergebnis = json.loads(lauf.stdout)
            except Exception as fehler:
                versuche[meta] = versuche.get(meta, 0) + 1
                if versuche[meta] < 3:
                    time.sleep(20)
                    continue
                log("Pruefung auf Menschen fehlgeschlagen, Clip bleibt:", meta.stem, type(fehler).__name__)
                ergebnis = {"mensch": True, "wert": None}
            with ABLAGE:
                if meta.exists():
                    daten = json.loads(meta.read_text())
                    daten.update(ergebnis)
                    if not ergebnis["mensch"]:
                        daten["status"] = "aussortiert"
                        if neu:
                            daten["weg_ab"] = (datetime.now() + timedelta(hours=24)).isoformat()
                    elif neu:
                        daten["status"] = nach_pruefung(daten["ton"])
                    speichere(meta, daten)
            if neu:
                log(f"Clip {meta.stem}: {'Mensch erkannt' if ergebnis['mensch'] else 'kein Mensch, aussortiert'} ({ergebnis['wert']})")
            aufnahme.neu.set()
            time.sleep(0 if neu else 3)
            continue
        aufnahme.frisch.wait(30)
        aufnahme.frisch.clear()


# ---------- Ablage ----------

ABLAGE = threading.Lock()


def speichere(pfad, daten):
    teil = pfad.with_suffix(".tmp")
    teil.write_text(json.dumps(daten, ensure_ascii=False))
    teil.rename(pfad)


def alle_clips():
    """Alle Metadateien; ein Tagesordner darf waehrenddessen verschwinden."""
    gefunden = []
    for ordner in list(CLIPS.iterdir()):
        try:
            gefunden += [p for p in ordner.iterdir() if p.suffix == ".json"]
        except (FileNotFoundError, NotADirectoryError):
            continue
    return sorted(gefunden)


def loesche(meta):
    for endung in (".mp4", ".jpg", ".json"):
        meta.with_suffix(endung).unlink(missing_ok=True)
    try:
        meta.parent.rmdir()
    except OSError:
        pass


def aufraeumen():
    while True:
        try:
            grenze = (datetime.now() - timedelta(days=OPT["tage"])).isoformat()
            for meta in alle_clips():
                if f"{meta.parent.name}T{meta.stem[:2]}:{meta.stem[2:4]}" < grenze or shutil.disk_usage(CLIPS).free < MIN_FREI:
                    loesche(meta)
                elif json.loads(meta.read_text()).get("weg_ab", "9") < datetime.now().isoformat():
                    loesche(meta)
            # Reste abgebrochener Schnitte
            for rest in [*CLIPS.glob("*/*.part"), *CLIPS.glob("*/*.tmp")]:
                if time.time() - rest.stat().st_mtime > 3600:
                    rest.unlink()
        except Exception as fehler:
            log("Aufraeumen:", fehler)
        time.sleep(1800)


# ---------- Mitschrift ----------

def sprechstellen(pcm):
    """Laute Abschnitte (Start, Ende in Samples), hoechstens 14 s lang; Stille geht nicht an die Erkennung."""
    fenster = RATE // 50
    n = len(pcm) // fenster
    if not n:
        return []
    pegel = np.sqrt((pcm[:n * fenster].reshape(n, fenster).astype(np.float32) ** 2).mean(axis=1))
    schwelle = max(150.0, 2.5 * float(np.percentile(pegel, 20)))
    laut = np.flatnonzero(pegel > schwelle)
    stellen = []
    for i in laut:
        if stellen and i - stellen[-1][1] < 40 and i - stellen[-1][0] < 670:
            stellen[-1][1] = i
        else:
            stellen.append([i, i])
    rand = 15
    return [(max(0, a - rand) * fenster, min(n, b + rand) * fenster) for a, b in stellen if b - a >= 10]


def speicher_frei():
    """Verfuegbarer Arbeitsspeicher des ganzen Geraets in MB."""
    return int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) // 1024


def temperatur():
    """Prozessortemperatur in Grad, 0 wenn nicht lesbar."""
    try:
        return int(Path(os.environ.get("ARCHIV_TEMP", "/sys/class/thermal/thermal_zone0/temp")).read_text()) / 1000
    except (OSError, ValueError):
        return 0


rechnet = None
abbruch = ""


def brich_mitschrift_ab(grund):
    global abbruch
    if rechnet and rechnet.poll() is None:
        abbruch = grund
        rechnet.kill()


def kuehle():
    """Haelt die Mitschrift bei Hitze an und laesst sie abgekuehlt weiterrechnen, ohne Fortschritt zu verlieren."""
    angehalten = None
    while True:
        prozess = rechnet
        if prozess and prozess.poll() is None:
            grad = temperatur()
            if grad >= HEISS:
                brich_mitschrift_ab(f"{grad:.0f} Grad")
            elif grad >= PAUSE and angehalten is not prozess:
                prozess.send_signal(signal.SIGSTOP)
                angehalten = prozess
            elif grad <= WEITER and angehalten is prozess:
                prozess.send_signal(signal.SIGCONT)
                angehalten = None
        time.sleep(0.5)


def erkenne(stuecke):
    """Alle Stuecke eines Clips in einem Lauf. Bei Speichermangel stirbt dieser Prozess vor allen anderen."""
    ordner = DATA / "mitschrift"
    shutil.rmtree(ordner, ignore_errors=True)
    ordner.mkdir()
    try:
        dateien = []
        for i, pcm in enumerate(stuecke):
            datei = ordner / f"{i:04d}.wav"
            with wave.open(str(datei), "wb") as ton:
                ton.setnchannels(1)
                ton.setsampwidth(2)
                ton.setframerate(RATE)
                ton.writeframes(pcm.tobytes())
            dateien.append(str(datei))
        # -ac 768 rechnet nur 15 s Fenster statt 30 s, darum sind die Stuecke hoechstens 14 s lang
        global rechnet, abbruch
        abbruch = ""
        rechnet = subprocess.Popen(["sh", "-c", 'echo 1000 > /proc/self/oom_score_adj; exec nice -n 19 "$@"', "sh", "whisper-cli",
                        "-m", MODELL, "-l", OPT["sprache"], "-t", "1", "-bs", "1", "-bo", "1", "-ac", "768", "-np", "-nt", "-otxt", *dateien],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            ergebnis = rechnet.wait(timeout=1800 + 600 * len(stuecke))
        except subprocess.TimeoutExpired:
            rechnet.kill()
            rechnet.wait()
            raise
        if ergebnis:
            raise subprocess.CalledProcessError(ergebnis, "whisper-cli")
        return [sauber(Path(d + ".txt").read_text(errors="replace")) for d in dateien]
    finally:
        shutil.rmtree(ordner, ignore_errors=True)


def sauber(text):
    """Geraeuschangaben und die typischen Erfindungen von Whisper bei Musik und Rauschen weglassen."""
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)|\*[^*]*\*|♪", " ", text)
    text = " ".join(text.split())
    return "" if re.search(r"Untertitel|Amara\.org|Copyright WDR|^Vielen Dank( fürs Zuschauen)?\.?$", text) or not re.search(r"\w", text) else text


def mitschrift(neu, aufnahme=None):
    if not OPT["mitschrift"]:
        return
    gemeldet = False
    pause = 600
    while True:
        for meta in alle_clips():
            try:
                daten = json.loads(meta.read_text())
                if daten["status"] != "wartet" or OPT["nur_menschen"] and "mensch" not in daten:
                    continue
                if aufnahme and aufnahme.zustand == "nimmt auf":
                    break  # erst aufnehmen, dann rechnen
                frei, grad = speicher_frei(), temperatur()
                if frei < BEDARF or grad >= WARM:
                    if not gemeldet:
                        log(f"Mitschrift wartet: {frei} MB frei, {grad:.0f} Grad")
                    gemeldet = True
                    break
                gemeldet, beginn = False, time.time()
                roh = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(meta.with_suffix(".mp4")),
                                      "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1"],
                                     stdout=subprocess.PIPE, check=True, timeout=300).stdout
                pcm = np.frombuffer(roh, np.int16)
                stellen = sprechstellen(pcm)
                texte = erkenne([pcm[a:b] for a, b in stellen]) if stellen else []
                text = [[round(a / RATE), t] for (a, _), t in zip(stellen, texte) if t]
                with ABLAGE:
                    if meta.exists():
                        speichere(meta, {**daten, "status": "fertig", "text": text})
                pause = 600
                log(f"Mitschrift {meta.stem}: {len(stellen)} Stellen in {time.time() - beginn:.0f} s")
            except FileNotFoundError:
                continue
            except subprocess.CalledProcessError as fehler:
                if fehler.returncode in (137, -9):
                    log(f"Mitschrift abgebrochen ({abbruch or 'Speichermangel'}), neuer Versuch in {pause // 60} Minuten")
                    time.sleep(pause)
                    pause = min(3600, pause * 2)
                    break
                log("Mitschrift fehlgeschlagen:", meta.stem, fehler.returncode)
                speichere(meta, {**daten, "status": "fehler"})
            except Exception as fehler:
                log("Mitschrift fehlgeschlagen:", meta.stem, fehler)
                if meta.exists():
                    speichere(meta, {**daten, "status": "fehler"})
        neu.wait(60)
        neu.clear()


# ---------- Archiv-Seite ----------

HEIMNETZE = [ipaddress.ip_network(n) for n in os.environ.get("ARCHIV_NETZE", "192.168.0.0/16").split(",")]
NAME = re.compile(r"^/clip/(\d{4}-\d\d-\d\d)/(\d{6})\.(mp4|jpg)$")
CLIP = re.compile(r"^/api/clip/(\d{4}-\d\d-\d\d)/(\d{6})$")
ARTEN = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".mp4": "video/mp4", ".jpg": "image/jpeg"}
versuche = {}


def schluessel():
    pfad = DATA / "geheim"
    if not pfad.exists():
        pfad.touch(mode=0o600)
        pfad.write_text(secrets.token_hex(32))
    # neues Passwort meldet alle Geraete ab
    return hashlib.sha256((pfad.read_text() + OPT.get("passwort", "")).encode()).digest()


def ausweis(ablauf):
    return f"{ablauf}.{hmac.new(schluessel(), str(ablauf).encode(), 'sha256').hexdigest()}"


class Seite(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120
    aufnahme = None

    def log_message(self, *_):
        pass

    def antwort(self, code, daten=b"", art="application/json", **kopf):
        if not isinstance(daten, bytes):
            daten = json.dumps(daten, ensure_ascii=False).encode()
        self.send_response(code)
        self.kopf(art)
        for name, wert in kopf.items():
            self.send_header(name.replace("_", "-"), wert)
        self.send_header("Content-Length", str(len(daten)))
        self.end_headers()
        self.wfile.write(daten)

    def kopf(self, art):
        self.send_header("Content-Type", art)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

    def erlaubt(self):
        """Nur Geraete aus dem Heimnetz, und nur ueber die Adresse selbst (gegen umgebogene Domains)."""
        ip = ipaddress.ip_address(self.client_address[0])
        if not any(ip in netz for netz in HEIMNETZE if netz.version == ip.version):
            return False
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return host in ("homeassistant.local", "homeassistant", "homeassistant.fritz.box")

    def angemeldet(self):
        keks = SimpleCookie(self.headers.get("Cookie") or "").get("archiv")
        if not keks or not OPT.get("passwort"):
            return False
        ablauf = keks.value.split(".")[0]
        return ablauf.isdigit() and int(ablauf) > time.time() and hmac.compare_digest(keks.value, ausweis(ablauf))

    def do_GET(self):
        self.bearbeite(self.hole)

    def do_POST(self):
        self.bearbeite(self.anmelden)

    def do_DELETE(self):
        self.bearbeite(self.entferne)

    def bearbeite(self, tat):
        try:
            if not self.erlaubt():
                self.close_connection = True
                return self.antwort(403, {"fehler": "Nur im Heimnetz"})
            tat(urlparse(self.path))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def hole(self, url):
        if url.path in ("/", "/seite.js", "/seite.css"):
            datei = WEB / {"/": "index.html"}.get(url.path, url.path[1:])
            return self.antwort(200, datei.read_bytes(), ARTEN[datei.suffix])
        if url.path == "/api/status":
            drin = self.angemeldet()
            return self.antwort(200, {"angemeldet": drin, "passwort": bool(OPT.get("passwort")),
                                      **({"zustand": self.aufnahme.zustand, "ton": self.aufnahme.ton, "tage": OPT["tage"]} if drin else {})})
        if not self.angemeldet():
            return self.antwort(401, {"fehler": "Nicht angemeldet"})
        if url.path == "/api/clips":
            frage = parse_qs(url.query)
            return self.antwort(200, self.liste(frage.get("tag", [""])[0], frage.get("q", [""])[0].strip().lower(), "alle" in frage))
        if m := NAME.match(url.path):
            return self.datei(CLIPS / m[1] / f"{m[2]}.{m[3]}")
        self.antwort(404, {"fehler": "Nicht gefunden"})

    def liste(self, tag, suche, alle=False):
        tage = sorted((p.name for p in CLIPS.iterdir() if p.is_dir()), reverse=True) if CLIPS.exists() else []
        wahl = tage if suche else [tag] if tag in tage else tage[:1]
        clips = []
        aussortiert = 0
        for t in wahl:
            for meta in sorted((CLIPS / t).glob("*.json"), reverse=True):
                try:
                    daten = json.loads(meta.read_text())
                except (OSError, ValueError):
                    continue
                if suche and suche not in " ".join(x for _, x in daten["text"]).lower():
                    continue
                if daten["status"] == "aussortiert":
                    aussortiert += 1
                    if not alle:
                        continue
                clips.append({"id": f"{t}/{meta.stem}", **daten})
                if len(clips) >= 1000:
                    break
        return {"tage": tage, "tag": None if suche else (wahl or [None])[0], "clips": clips, "aussortiert": aussortiert}

    def datei(self, pfad):
        try:
            datei = pfad.open("rb")
        except FileNotFoundError:
            return self.antwort(404, {"fehler": "Nicht gefunden"})
        with datei:
            groesse = os.fstat(datei.fileno()).st_size
            von, bis, code = 0, groesse - 1, 200
            if m := re.match(r"^bytes=(\d*)-(\d*)$", self.headers.get("Range") or ""):
                if m[1]:
                    von, bis = int(m[1]), min(int(m[2] or bis), bis)
                elif m[2]:
                    von = max(0, groesse - int(m[2]))
                if von > bis:
                    return self.antwort(416, Content_Range=f"bytes */{groesse}")
                code = 206
            self.send_response(code)
            self.kopf(ARTEN[pfad.suffix])
            self.send_header("Accept-Ranges", "bytes")
            if code == 206:
                self.send_header("Content-Range", f"bytes {von}-{bis}/{groesse}")
            self.send_header("Content-Length", str(bis - von + 1))
            self.end_headers()
            datei.seek(von)
            rest = bis - von + 1
            while rest > 0 and (stueck := datei.read(min(65536, rest))):
                self.wfile.write(stueck)
                rest -= len(stueck)

    def anmelden(self, url):
        laenge = int(self.headers.get("Content-Length") or 0)
        if url.path != "/api/anmelden" or not 0 <= laenge <= 1000:
            self.close_connection = True
            return self.antwort(404, {"fehler": "Nicht gefunden"})
        koerper = self.rfile.read(laenge)
        ip, jetzt = self.client_address[0], time.time()
        frisch = [t for t in versuche.get(ip, []) if jetzt - t < 300]
        if len(frisch) >= 5:
            return self.antwort(429, {"fehler": "Zu viele Versuche, bitte 5 Minuten warten"})
        try:
            eingabe = str(json.loads(koerper).get("passwort", ""))
        except (ValueError, AttributeError):
            eingabe = ""
        if not OPT.get("passwort") or not hmac.compare_digest(eingabe.encode(), OPT["passwort"].encode()):
            versuche[ip] = [*frisch, jetzt]
            return self.antwort(401, {"fehler": "Passwort stimmt nicht"})
        versuche.pop(ip, None)
        dauer = 60 * 86400
        self.antwort(200, {"ok": True}, Set_Cookie=f"archiv={ausweis(int(jetzt) + dauer)}; Max-Age={dauer}; Path=/; HttpOnly; SameSite=Strict")

    def entferne(self, url):
        if not self.angemeldet():
            return self.antwort(401, {"fehler": "Nicht angemeldet"})
        if not (m := CLIP.match(url.path)):
            return self.antwort(404, {"fehler": "Nicht gefunden"})
        loesche(CLIPS / m[1] / f"{m[2]}.json")
        self.antwort(200, {"ok": True})


class Server(ThreadingHTTPServer):
    def handle_error(self, anfrage, adresse):
        # abgebrochene Verbindungen sind normal (Handy gesperrt, Video weitergespult)
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(anfrage, adresse)


def main():
    try:
        # Bei Speichermangel soll es diese App treffen, nicht Musik oder Automationen
        Path("/proc/self/oom_score_adj").write_text("900")
    except OSError as fehler:
        log("OOM-Vorrang nicht gesetzt:", fehler)
    log(f"Freier Arbeitsspeicher: {speicher_frei()} MB")
    PUFFER.mkdir(parents=True, exist_ok=True)
    CLIPS.mkdir(parents=True, exist_ok=True)
    aufnahme = Aufnahme()
    Seite.aufnahme = aufnahme
    signal.signal(signal.SIGTERM, aufnahme.ende)
    threading.Thread(target=aufraeumen, daemon=True).start()
    threading.Thread(target=kuehle, daemon=True).start()
    threading.Thread(target=mitschrift, args=(aufnahme.neu, aufnahme), daemon=True).start()
    threading.Thread(target=menschen, args=(aufnahme,), daemon=True).start()
    server = Server(("0.0.0.0", PORT), Seite)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if not OPT.get("passwort"):
        log("Kein Passwort gesetzt: Die Archiv-Seite zeigt nichts, bis eins in den App-Optionen steht")
    if not OPT["stream"] or not OPT["schalter"]:
        log("stream und schalter muessen in den Optionen stehen")
        threading.Event().wait()
    aufnahme.start()


if __name__ == "__main__":
    main()
