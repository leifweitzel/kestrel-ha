"""Kamera-Archiv: Clips bei Bewegung, lokal mitgeschrieben, abrufbar nur im Heimnetz mit Passwort."""
import hashlib
import hmac
import ipaddress
import json
import os
import queue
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
from datetime import datetime, timedelta, timezone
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
LAUFEND = DATA / "laufend"
OPT = json.loads((DATA / "options.json").read_text())

BREITE, HOEHE, BILDER = 160, 90, 4
VORLAUF, NACHLAUF, MAX_CLIP = 7, 15, int(os.environ.get("ARCHIV_MAX_CLIP", "1800"))
# Ohne Bewegung alle BLICK Sekunden nachsehen, ob noch jemand da ist. Ende nach FEHLBLICKE leeren Bildern
# oder nach RUHE Sekunden ganz ohne Bewegung (jemand schlaeft, oder etwas sieht nur aus wie ein Mensch).
BLICK, FEHLBLICKE, RUHE = 10, 3, int(os.environ.get("ARCHIV_RUHE", "600"))
MENSCH_BLEIBT = 0.35
SEGMENT = 4
MIN_FREI = 20 * 1024**3
RATE = 16000
MODELL = os.environ.get("ARCHIV_MODELL", "/app/modell.bin")
BEDARF, BEDARF_AUFNAHME = 600, 900
# MB freier Auslagerungsspeicher: ist er voll, beendet der Kernel Prozesse, auch die Aufnahme
SWAP_START, SWAP_ENDE = 150, 40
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

class Blick:
    """Sieht in einem laufenden Ereignis nach, ob ein Mensch im Bild ist. Der Erkenner laeuft nur, solange er gebraucht wird."""

    def __init__(self):
        self.prozess = None

    def wert(self, datei):
        """Sicherheit 0 bis 1, None bei einem Fehler."""
        try:
            if not self.prozess or self.prozess.poll() is not None:
                self.prozess = subprocess.Popen(
                    ["sh", "-c", 'echo 950 > /proc/self/oom_score_adj; exec nice -n 10 "$@"', "sh", "python3",
                     str(Path(__file__).parent / "mensch.py"), "--laufend"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            waechter = threading.Timer(30, self.prozess.kill)
            waechter.start()
            try:
                self.prozess.stdin.write(f"{datei}\n")
                self.prozess.stdin.flush()
                return json.loads(self.prozess.stdout.readline())
            finally:
                waechter.cancel()
        except (OSError, ValueError):
            self.schluss()
            return None

    def schluss(self):
        if self.prozess:
            self.prozess.kill()
            self.prozess.communicate()
            self.prozess = None


class Aufnahme:
    def __init__(self):
        self.zustand = "aus"
        self.ton = True
        self.prozess = None
        self.ereignis = None
        self.neu = threading.Event()
        self.frisch = threading.Event()
        self.fehler = 0
        self.auftraege = queue.Queue()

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
        return [(datetime.strptime(p.stem, "%Y%m%d-%H%M%S").timestamp(), p) for p in sorted([*PUFFER.glob("*.ts"), *LAUFEND.glob("*.ts")], key=lambda p: p.name)]

    def lauf(self):
        """Ein ffmpeg-Durchgang: Bilder pruefen, Puffer pflegen, Ereignisse schneiden."""
        for _, p in self.segmente():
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
                    self.ereignis = {"von": jetzt, "letzte": jetzt, "mensch": 0, "leer": 0, "wert": 0}
                    self.zustand = "nimmt auf"
                    log("Bewegung")
                self.ereignis.update(letzte=jetzt, leer=0)
            e = self.ereignis
            if e and ((vorbei := self.vorbei(e, jetzt)) or jetzt - e["von"] > MAX_CLIP):
                bis = min(jetzt, max(e["letzte"], e["mensch"]) + NACHLAUF) if vorbei else jetzt
                self.schneide(e["von"] - (0 if e.get("folge") else VORLAUF), bis, e)
                weiter = not vorbei
                self.ereignis = {**e, "von": jetzt, "wert": 0, "folge": True} if weiter else None
                self.zustand = "nimmt auf" if weiter else "bereit"
            if not self.ton and self.ereignis is None and jetzt - beginn > 300:
                log("Versuche wieder mit Ton")
                self.ton, self.fehler = True, 0
                self.prozess.terminate()
                break
            if jetzt - letzte_pflege > SEGMENT:
                letzte_pflege = jetzt
                if self.ereignis:
                    self.lagere_aus()
                else:
                    for start, p in self.segmente():
                        if start < jetzt - VORLAUF - 3 * SEGMENT:
                            p.unlink()
        self.prozess.wait()
        # Abbruch oder Ausschalten: Begonnenes noch sichern
        if self.ereignis:
            e, self.ereignis = self.ereignis, None
            self.schneide(e["von"] - (0 if e.get("folge") else VORLAUF), time.time(), e, alles=True)

    def vorbei(self, e, jetzt):
        """Ein Ereignis endet erst, wenn sich nichts mehr bewegt und auch niemand mehr zu sehen ist."""
        ruhig = jetzt - e["letzte"]
        return ruhig > NACHLAUF + SEGMENT + 1 and (not OPT["nur_menschen"] or e["leer"] >= FEHLBLICKE or ruhig > RUHE)

    def lagere_aus(self):
        """Lange Aufnahmen sammeln sich auf der SSD, nicht im Arbeitsspeicher."""
        for _, p in self.segmente()[:-1]:
            if p.parent == PUFFER:
                try:
                    shutil.move(p, LAUFEND / p.name)
                except OSError as fehler:
                    log("Auslagern fehlgeschlagen:", fehler)
                    return

    def blicke(self):
        """Eigener Faden, damit das Lesen der Kamera nie auf die Erkennung wartet."""
        blick, zuletzt = Blick(), 0
        while not self.schluss:
            time.sleep(1)
            e, jetzt = self.ereignis, time.time()
            if e is None:
                blick.schluss()
                continue
            if jetzt - e["letzte"] < 6 or jetzt - zuletzt < BLICK:
                continue
            fertig = self.segmente()[:-1]
            if not fertig:
                continue
            zuletzt = jetzt
            pfad = fertig[-1][1]
            wert = blick.wert(pfad)
            if wert is None and not pfad.exists():
                wert = blick.wert(LAUFEND / pfad.name)  # wurde gerade ausgelagert
            # beim Teilen langer Aufnahmen gibt es inzwischen ein neues Ereignis
            e = self.ereignis
            if e is None:
                continue
            e["wert"] = max(e["wert"], wert or 0)
            if wert is not None and wert >= MENSCH_BLEIBT:
                e.update(mensch=jetzt, leer=0)
            else:
                e["leer"] += 1
        blick.schluss()

    def schneide(self, von, bis, e, alles=False):
        """Legt die Teile eines Clips beiseite; zusammengesetzt werden sie im Hintergrund."""
        segmente = self.segmente()
        fertig = segmente if alles else segmente[:-1]
        starts = [s for s, _ in segmente] + [time.time()]
        wahl = [(s, p) for i, (s, p) in enumerate(fertig) if starts[i + 1] > von and s < bis]
        if not wahl:
            return
        try:
            auftrag = LAUFEND / f"{wahl[0][0]:.0f}"
            auftrag.mkdir()
            for _, p in wahl:
                shutil.move(p, auftrag / p.name)
            speichere(auftrag / "auftrag.json", {"start": wahl[0][0], "dauer": starts[segmente.index(wahl[-1]) + 1] - wahl[0][0],
                                                 "stelle": max(0, e["von"] - wahl[0][0]), "ton": self.ton, "wert": e["wert"]})
            self.auftraege.put(auftrag)
        except OSError as fehler:
            log("Clip fehlgeschlagen:", fehler)

    def setze_zusammen(self):
        while True:
            auftrag = self.auftraege.get()
            try:
                self.clip(auftrag, json.loads((auftrag / "auftrag.json").read_text()))
            except Exception as fehler:
                log("Clip fehlgeschlagen:", fehler)
            shutil.rmtree(auftrag, ignore_errors=True)
            self.auftraege.task_done()

    def clip(self, auftrag, a):
        start = datetime.fromtimestamp(a["start"])
        ordner = CLIPS / start.strftime("%Y-%m-%d")
        ordner.mkdir(parents=True, exist_ok=True)
        name = start.strftime("%H%M%S")
        while (ordner / f"{name}.json").exists():
            name = f"{int(name) + 1:06d}"
        teil = ordner / f"{name}.part"
        subprocess.run(["nice", "-n", "5", "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                        "-i", "concat:" + "|".join(str(p) for p in sorted(auftrag.glob("*.ts"))),
                        "-c", "copy", "-metadata", f"creation_time={start.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}", "-movflags", "+faststart", "-f", "mp4", str(teil)], check=True, timeout=900)
        for sekunde in (a["stelle"], 0):
            subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-ss", f"{sekunde:.1f}",
                            "-i", str(teil), "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5",
                            str(ordner / f"{name}.jpg")], timeout=60)
            if (ordner / f"{name}.jpg").exists():
                break
        teil.rename(ordner / f"{name}.mp4")
        gesehen = OPT["nur_menschen"] and a["wert"] >= 0.5
        speichere(ordner / f"{name}.json", {
            "start": start.isoformat(), "dauer": round(a["dauer"]), "ton": a["ton"], "text": [],
            "status": "neu" if OPT["nur_menschen"] and not gesehen else nach_pruefung(a["ton"]),
            **({"mensch": True, "wert": a["wert"]} if gesehen else {})})
        log(f"Clip {start:%H:%M:%S}, {a['dauer']:.0f} s" + (f", Mensch gesehen ({a['wert']})" if gesehen else ""))
        self.frisch.set()
        self.neu.set()

    def rette(self):
        """Nach einem Absturz oder Stromausfall: begonnene Clips noch zusammensetzen."""
        for auftrag in sorted(p for p in LAUFEND.iterdir() if p.is_dir()):
            if (auftrag / "auftrag.json").exists():
                self.auftraege.put(auftrag)
            else:
                for p in auftrag.glob("*.ts"):
                    p.rename(LAUFEND / p.name)
                shutil.rmtree(auftrag, ignore_errors=True)
        lose = [x for x in self.segmente() if x[1].parent == LAUFEND]
        if lose:
            log("Rette eine unterbrochene Aufnahme")
            auftrag = LAUFEND / f"{lose[0][0]:.0f}"
            auftrag.mkdir()
            for _, p in lose:
                p.rename(auftrag / p.name)
            speichere(auftrag / "auftrag.json", {"start": lose[0][0], "dauer": lose[-1][0] + SEGMENT - lose[0][0], "stelle": 0, "ton": True, "wert": 0})
            self.auftraege.put(auftrag)

    def ende(self, *_):
        """Beim Stoppen der App den laufenden Clip noch sichern."""
        self.schluss = True
        self.an = False
        if self.prozess and self.prozess.poll() is None:
            self.prozess.terminate()

    def start(self):
        self.rette()
        for faden in (self.waechter, self.setze_zusammen, self.blicke):
            threading.Thread(target=faden, daemon=True).start()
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
        # was nicht mehr fertig wird, holt der naechste Start nach
        self.auftraege.join()
        for _, p in self.segmente():
            p.unlink(missing_ok=True)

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
                        "friendly_name": "Kamera-Archiv", "arbeitsspeicher_frei_mb": speicher_frei(), "auslagerung_frei_mb": swap_frei(), "temperatur": round(temperatur()), "icon": "mdi:cctv", "ton": self.ton}})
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
    with teil.open("w") as datei:
        datei.write(json.dumps(daten, ensure_ascii=False))
        datei.flush()
        os.fsync(datei.fileno())  # der Haken "Gesichert" soll auch einen Stromausfall ueberstehen
    teil.rename(pfad)


def aendere(meta, **neu):
    """Einzelne Angaben aendern, ohne gleichzeitige Aenderungen zu ueberschreiben. None entfernt eine Angabe."""
    with ABLAGE:
        if not meta.exists():
            return False
        daten = {**json.loads(meta.read_text()), **neu}
        speichere(meta, {k: v for k, v in daten.items() if v is not None})
        return True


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
                with ABLAGE:
                    try:
                        daten = json.loads(meta.read_text())
                    except (OSError, ValueError):
                        continue  # koennte gesichert sein
                    if daten.get("gesichert"):
                        continue
                    if (f"{meta.parent.name}T{meta.stem[:2]}:{meta.stem[2:4]}" < grenze or shutil.disk_usage(CLIPS).free < MIN_FREI
                            or daten.get("weg_ab", "9") < datetime.now().isoformat()):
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


def swap_frei():
    """Freier Auslagerungsspeicher in MB; ohne Auslagerung zaehlt er nicht."""
    werte = dict(re.findall(r"(Swap\w+):\s+(\d+)", Path(os.environ.get("ARCHIV_MEMINFO", "/proc/meminfo")).read_text()))
    return int(werte["SwapFree"]) // 1024 if int(werte["SwapTotal"]) else 99999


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
            if swap_frei() < SWAP_ENDE:
                brich_mitschrift_ab("Speicher wird knapp")
            elif grad >= HEISS:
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


def mitschrift_zeit(stunde=None):
    """Nachts ist der Pi frei; das Fenster darf ueber Mitternacht gehen."""
    von, bis = OPT.get("mitschrift_von", 0), OPT.get("mitschrift_bis", 0)
    stunde = datetime.now().hour if stunde is None else stunde
    return von == bis or (von <= stunde < bis if von < bis else stunde >= von or stunde < bis)


def mitschrift(neu, aufnahme=None):
    if not OPT["mitschrift"]:
        return
    gemeldet = False
    pause = 600
    while True:
        for meta in alle_clips():
            if not mitschrift_zeit():
                break
            try:
                daten = json.loads(meta.read_text())
                if daten["status"] != "wartet" or OPT["nur_menschen"] and "mensch" not in daten:
                    continue
                bedarf = BEDARF_AUFNAHME if aufnahme and aufnahme.zustand == "nimmt auf" else BEDARF
                frei, grad = speicher_frei(), temperatur()
                if frei < bedarf or grad >= WARM or swap_frei() < SWAP_START:
                    if not gemeldet:
                        log(f"Mitschrift wartet: {frei} MB frei, {swap_frei()} MB Auslagerung frei, {grad:.0f} Grad")
                    gemeldet = True
                    break
                gemeldet, beginn = False, time.time()
                roh = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(meta.with_suffix(".mp4")),
                                      "-vn", "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1"],
                                     stdout=subprocess.PIPE, check=True, timeout=300).stdout
                pcm = np.frombuffer(roh, np.int16)
                stellen = sprechstellen(pcm)
                # in Haeppchen, damit ein Abbruch bei langen Clips nicht alles kostet
                texte = daten.get("texte", [])
                while len(texte) < len(stellen) and mitschrift_zeit():
                    texte = texte + erkenne([pcm[a:b] for a, b in stellen[len(texte):len(texte) + 12]])
                    aendere(meta, texte=texte)
                if len(texte) < len(stellen):
                    break  # Morgen: der Rest folgt in der naechsten Nacht
                text = [[round(a / RATE), t] for (a, _), t in zip(stellen, texte) if t]
                aendere(meta, status="fertig", text=text, texte=None)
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
                aendere(meta, status="fehler", texte=None)
            except Exception as fehler:
                log("Mitschrift fehlgeschlagen:", meta.stem, fehler)
                aendere(meta, status="fehler", texte=None)
        neu.wait(60)
        neu.clear()


# ---------- Archiv-Seite ----------

HEIMNETZE = [ipaddress.ip_network(n) for n in os.environ.get("ARCHIV_NETZE", "192.168.0.0/16").split(",")]
NAME = re.compile(r"^/clip/(\d{4}-\d\d-\d\d)/(\d{6})\.(mp4|jpg)$")
CLIP = re.compile(r"^/api/clip/(\d{4}-\d\d-\d\d)/(\d{6})$")
LINK = re.compile(r"^/api/clip/(\d{4}-\d\d-\d\d/\d{6})/link$")
TEILEN = re.compile(r"^/teilen/(\d{1,12})\.([0-9a-f]{64})/(\d{4}-\d\d-\d\d/\d{6})\.mp4$")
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


def siegel(ablauf, clip):
    """Fuer den iPhone-Kurzbefehl, der die Anmeldung der Seite nicht kennt: gilt nur fuer einen Clip und kurze Zeit."""
    return hmac.new(schluessel(), f"teilen:{ablauf}:{clip}".encode(), "sha256").hexdigest()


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
        self.bearbeite(self.sichere if self.path.startswith("/api/clip/") else self.anmelden)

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
        if url.path in ("/", "/gesichert", "/seite.js", "/seite.css"):
            datei = WEB / {"/": "index.html", "/gesichert": "index.html"}.get(url.path, url.path[1:])
            return self.antwort(200, datei.read_bytes(), ARTEN[datei.suffix])
        if url.path == "/api/status":
            drin = self.angemeldet()
            return self.antwort(200, {"angemeldet": drin, "passwort": bool(OPT.get("passwort")),
                                      **({"tage": OPT["tage"]} if drin else {})})
        if m := TEILEN.match(url.path):
            if not OPT.get("passwort") or int(m[1]) < time.time() or not hmac.compare_digest(m[2], siegel(m[1], m[3])):
                return self.antwort(403, {"fehler": "Link abgelaufen"})
            return self.datei(CLIPS / f"{m[3]}.mp4", laden=True)
        if not self.angemeldet():
            return self.antwort(401, {"fehler": "Nicht angemeldet"})
        if m := LINK.match(url.path):
            ablauf = int(time.time()) + 7200
            return self.antwort(200, {"link": f"/teilen/{ablauf}.{siegel(ablauf, m[1])}/{m[1]}.mp4"})
        if url.path == "/api/clips":
            frage = parse_qs(url.query)
            return self.antwort(200, self.liste(frage.get("tag", [""])[0], frage.get("q", [""])[0].strip().lower(), "alle" in frage, "gesichert" in frage))
        if m := NAME.match(url.path):
            return self.datei(CLIPS / m[1] / f"{m[2]}.{m[3]}")
        self.antwort(404, {"fehler": "Nicht gefunden"})

    def liste(self, tag, suche, alle=False, gesichert=False):
        tage = sorted((p.name for p in CLIPS.iterdir() if p.is_dir()), reverse=True) if CLIPS.exists() else []
        wahl = tage if suche or gesichert else [tag] if tag in tage else tage[:1]
        clips = []
        aussortiert = 0
        for t in wahl:
            for meta in sorted((CLIPS / t).glob("*.json"), reverse=True):
                try:
                    daten = json.loads(meta.read_text())
                except (OSError, ValueError):
                    continue
                if gesichert and not daten.get("gesichert"):
                    continue
                if suche and suche not in " ".join(x for _, x in daten["text"]).lower():
                    continue
                if daten["status"] == "aussortiert" and not daten.get("gesichert"):
                    aussortiert += 1
                    if not alle:
                        continue
                daten.pop("texte", None)
                clips.append({"id": f"{t}/{meta.stem}", **daten})
                if len(clips) >= 1000:
                    break
        return {"tage": tage, "tag": None if suche or gesichert else (wahl or [None])[0], "clips": clips, "aussortiert": aussortiert}

    def datei(self, pfad, laden=False):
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
            if laden:
                self.send_header("Content-Disposition", f'attachment; filename="Kamera_{pfad.parent.name}_{pfad.stem}.mp4"')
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

    def sichere(self, url):
        """Haken setzen oder wegnehmen: Gesichertes wird nie von selbst geloescht."""
        laenge = int(self.headers.get("Content-Length") or 0)
        if not 0 <= laenge <= 1000:
            self.close_connection = True
            return self.antwort(400, {"fehler": "Ungueltig"})
        koerper = self.rfile.read(laenge)
        if not self.angemeldet():
            return self.antwort(401, {"fehler": "Nicht angemeldet"})
        try:
            wert = json.loads(koerper)["gesichert"]
        except (ValueError, KeyError, TypeError):
            wert = None
        if not isinstance(wert, bool):
            return self.antwort(400, {"fehler": "Ungueltig"})
        m = CLIP.match(url.path)
        if not m or not aendere(CLIPS / m[1] / f"{m[2]}.json", gesichert=wert or None):
            return self.antwort(404, {"fehler": "Nicht gefunden"})
        self.antwort(200, {"gesichert": wert})

    def entferne(self, url):
        if not self.angemeldet():
            return self.antwort(401, {"fehler": "Nicht angemeldet"})
        if not (m := CLIP.match(url.path)):
            return self.antwort(404, {"fehler": "Nicht gefunden"})
        with ABLAGE:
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
    LAUFEND.mkdir(parents=True, exist_ok=True)
    bestand, videos = alle_clips(), list(CLIPS.glob("*/*.mp4"))
    gesichert = sum('"gesichert": true' in p.read_text(errors="replace") for p in bestand)
    log(f"Archiv: {len(videos)} Videos ({sum(p.stat().st_size for p in videos) // 1024**2} MB), davon {gesichert} gesichert")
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
