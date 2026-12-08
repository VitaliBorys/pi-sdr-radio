#!/usr/bin/env python3
"""
FM radio on an RTL-SDR stick, served over HTTP: MPD (or a phone, a PC)
plays it like internet radio. Runs as the systemd service fm-radio
(install.sh). Plain Python; numpy for stereo.

    RTL-SDR -> rtl_fm (FM demodulation, MPX at 171 kHz)
                 |-> redsea -> RDS: station name (PS), radiotext (RT)
                 '-> stereo.py (numpy): L/R from the 19 kHz pilot
                       -> sox: 15 kHz low-pass, 50 us de-emphasis, 48 kHz
                            -> HTTP audio/L16 -> listeners

HTTP on port 8001:
    /                a page for a phone or a PC: stations, now playing, play
    /fm              the audio stream (MPD: http://<this machine>:8001/fm)
    /fm.mp3?br=192   the same in MP3 (64..320 kbit/s), for phones and browsers;
    /fm.aac?br=128   AAC (64..256); /fm.flac lossless. Needs ffmpeg
    /tune?f=107.5    switch to 107.5 MHz (the stream goes on)
    /status          JSON: frequency, RDS (station, artist, title), scan progress
    /stations        JSON: the station list
    /scan            look for stations (~1 min); the list is saved to
                     ~/.config/fm-radio/stations.txt, "107.5 | Radio ZET" per
                     line: edit the names there, a new scan keeps them

The tuner only runs while someone listens to /fm; several can at once.
Without numpy (sudo apt install python3-numpy) the sound is mono.
"""

import collections
import json
import os
import re
import select
import shutil
import signal
import socket
import statistics
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

try:
    from stereo import StereoDecoder
except ImportError:              # no numpy: mono
    StereoDecoder = None

# Settings from the environment (the installer puts them in /etc/default/fm-radio).
PORT = int(os.environ.get("FM_PORT", "8001"))
BIND = os.environ.get("FM_BIND", "0.0.0.0")       # all interfaces: other machines listen
GAIN = float(os.environ.get("FM_GAIN", "30"))     # tuner gain, dB (rtl_test -t lists the steps)
# The MPD that plays our stream, as host or host:port; after a restart we ask
# it to play again if it was listening. Empty: don't.
MPD_ADDR = os.environ.get("FM_MPD", "127.0.0.1:6600")
MPX_RATE = 171000            # rtl_fm output: the whole FM baseband, as redsea wants it
AUDIO_RATE = 48000
DEFAULT_MHZ = 107.5
IDLE_STOP_S = 10             # tuner off this long after the last listener left
RETRY_S = 5                  # a listener without audio this long: start the tuner again
CONFIG = os.path.expanduser(os.environ.get("FM_CONFIG", "~/.config/fm-radio"))
STATE = os.path.join(CONFIG, "state.json")
STATIONS = os.path.join(CONFIG, "stations.txt")
SCAN_NAMES = os.path.join(CONFIG, "scan-names.json")   # what the last scan named them
CHUNK = 4096                 # bytes per read (audio, RDS)
MPX_CHUNK = 16384            # bytes per read from rtl_fm: ~48 ms, bigger FFTs for stereo
BUFFER_S = 5.0               # audio kept for a listener that falls behind
# A new listener first gets this much at once: the cushion that carries it
# over Wi-Fi hiccups (the stream comes in real time, so a player could never
# build one up by itself). It is also how much later than the air it plays.
# While the tuner runs, the last this-much is kept, so a new listener gets it
# at once; only after a start or a tune does it wait for it.
PREBUFFER_S = float(os.environ.get("FM_PREBUFFER", "2"))
# FM_DEBUG=1: every DEBUG_S, how much audio the tuner made (should be
# DEBUG_S seconds: less = its clock is slow) and, per listener, how far
# ahead of real time we have sent (its cushion), what waits in our queue
# (the network not taking it) and the longest send.
DEBUG = os.environ.get("FM_DEBUG", "") not in ("", "0")
DEBUG_S = 10

# Scan: a sweep of the band, then RDS on every peak for the station's name.
SCAN_BAND = "87.5M:108M:100k"
SCAN_SWEEP_S = 10            # rtl_power integration
SCAN_ABOVE_DB = 6            # a peak this much above the band's median is a station
SCAN_MAX = 30
SCAN_RDS_S = 12              # how long to listen for a station's name...
SCAN_MIN_S = 7               # ...at least (a name said in parts needs a whole cycle),
SCAN_NO_RDS_S = 3            # ...unless no RDS at all shows up by then
SCAN_PS_SURE = 4             # after SCAN_MIN_S: the same one name this many times, done

CHANNELS = 2 if StereoDecoder else 1
STREAM_PATH = f":{PORT}/fm"   # MPD's queue has http://<this machine>:<port>/fm
# A listener that takes nothing for this long is gone: a phone that lost its
# network or a laptop gone to sleep never says goodbye, and without this the
# tuner would run on for the 15-20 min Linux takes to give the connection up.
# Not shorter: MPD on a stalling Wi-Fi must ride out its stalls.
SEND_TIMEOUT_S = 60
RESUME_S = 8                 # after a restart: how long to see MPD come back

AUDIO_BYTES_S = AUDIO_RATE * 2 * CHANNELS
MIME = f"audio/L16;rate={AUDIO_RATE};channels={CHANNELS}"   # raw PCM, MPD's pcm decoder

# Compressed streams: one ffmpeg per listener, fed the same audio as /fm.
# (format, MIME, ffmpeg arguments for a bitrate in kbit/s, default, max)
CODECS = {
    "mp3": ("audio/mpeg", lambda br: ["-c:a", "libmp3lame", "-b:a", f"{br}k", "-f", "mp3"], 192, 320),
    "aac": ("audio/aac", lambda br: ["-c:a", "aac", "-b:a", f"{br}k", "-f", "adts"], 128, 256),
    "flac": ("audio/flac", lambda br: ["-c:a", "flac", "-compression_level", "5", "-f", "flac"], 0, 0),
}
WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
WEB_FILES = {"/": ("index.html", "text/html; charset=utf-8"),
             "/icon.png": ("icon.png", "image/png"),
             "/manifest.json": ("manifest.json", "application/manifest+json")}

# Radiotext often rotates "now playing", "next" and a slogan. Only the first
# is the song. RadioText+ (tags), when a station sends it, says it exactly.
NOW_PREFIX = re.compile(r"^\s*(teraz gramy|gramy|teraz|now playing|now|on air|słuchasz)\s*[:\-]\s*", re.I)
NEXT_PREFIX = re.compile(r"^\s*(zagramy|za chwilę|za chwile|next|coming up|potem|następnie)\b", re.I)


def log(*a):
    print("[fm-radio]", *a, flush=True)


def song_from_radiotext(text):
    """(artist, title) if the radiotext names the song now on air, else None."""
    if not text or NEXT_PREFIX.match(text):
        return None
    m = NOW_PREFIX.match(text)
    body = text[m.end():] if m else text
    if " - " in body:
        artist, title = body.split(" - ", 1)
        return artist.strip(), title.strip()
    return ("", body.strip()) if m else None


JUNK_PS = re.compile(r"^(\d{1,2}[:.]\d{2}|[\W\d_]*)$")          # a clock, or no letters
FREQ_PS = re.compile(r"^\d{2,3}([.,]\d{1,2})?\s*(fm|mhz)?$", re.I)  # "96.5FM": a fallback
DECOR = "-<>*=~_|#. "                                              # "> ESKA <", "-KOLOR-"


def station_name(names, texts=()):
    """A name from the station names (PS) heard during the scan, in order,
    and the radiotexts heard (they often spell the name out).
    - A name seen once may carry a bit error ("Warsza}b"): not trusted.
    - Clocks ("21:52") and names without letters are dropped; a frequency
      ("96.5FM") only if there is nothing else.
    - Two or three names in turn are one name said in parts ("RMF",
      "Classic"): joined in their cycle's order, started where the
      radiotext says ("RMF Classic"), else where we started hearing them.
    - More: scrolling text; the most frequent part."""
    names = [n.strip(DECOR) for n in names]
    names = [n for n in names if n and not JUNK_PS.match(n)]
    counts = {}
    for n in names:
        counts[n] = counts.get(n, 0) + 1
    sure = [n for n in dict.fromkeys(names) if counts[n] >= 2]   # first-seen order
    if any(not FREQ_PS.match(n) for n in sure):
        sure = [n for n in sure if not FREQ_PS.match(n)]
    if not sure:
        return names[0] if names else ""
    if len(sure) == 1:
        return sure[0]
    if len(sure) > 3:
        return max(sure, key=lambda n: counts[n])
    cycle = [n for i, n in enumerate(names) if n in sure and (i == 0 or names[i - 1] != n)]
    order = list(dict.fromkeys(cycle))
    rotations = [order[i:] + order[:i] for i in range(len(order))]
    flat = " ".join(t.lower() for t in texts)
    flat_ns = flat.replace(" ", "")
    for r in rotations:                          # the whole name in a radiotext
        if " ".join(r).lower().replace(" ", "") in flat_ns:
            return " ".join(r)[:24]
    found = [(flat.find(r[0].lower()), r) for r in rotations if r[0].lower() in flat]
    if found:                                    # else: the part the radiotext mentions first
        return " ".join(min(found)[1])[:24]
    return " ".join(order)[:24]


def load_stations():
    """[(mhz, name)] from stations.txt, in file order."""
    out = []
    try:
        with open(STATIONS, encoding="utf-8") as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                mhz, _, name = line.partition("|")
                try:
                    out.append((round(float(mhz), 2), name.strip()))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def save_stations(stations):
    os.makedirs(CONFIG, exist_ok=True)
    tmp = STATIONS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("# FM stations: MHz | name. Found by the scan; edit the names freely.\n")
        for mhz, name in stations:
            f.write(f"{mhz:.1f} | {name}\n")
    os.replace(tmp, STATIONS)


class Radio:
    def __init__(self):
        self.lock = threading.Lock()
        self.mhz = self._load()
        self.procs = []
        self.gen = 0                 # pipeline generation: old threads stop on change
        self.outs = []               # one buffer per listener: [deque, bytes, stats]
        self.recent = collections.deque()   # the last PREBUFFER_S of audio, for a new listener
        self.recent_bytes = 0
        self.made = 0                # audio bytes from sox since the last debug line
        self.audio_cv = threading.Condition()
        self.listeners = 0
        self.last_listener = time.monotonic()
        self.rds = {}
        self.song = ("", "")         # artist, title on air (RT+ or radiotext)
        self.scan = None             # progress while scanning
        self.decoder = None          # the stereo decoder of the running pipeline
        self.redsea = shutil.which("redsea")
        if not self.redsea:
            log("redsea not found: no RDS")
        if not StereoDecoder:
            log("numpy not found: mono")
        threading.Thread(target=self._idle_watch, daemon=True).start()
        if DEBUG:
            threading.Thread(target=self._debug, daemon=True).start()

    # --- state -----------------------------------------------------------
    def _load(self):
        try:
            with open(STATE) as f:
                state = json.load(f)
            self.was_listened = bool(state.get("listened"))
            return float(state["mhz"])
        except (OSError, ValueError, KeyError):
            self.was_listened = False
            return DEFAULT_MHZ

    def _save(self, listened=False):
        os.makedirs(CONFIG, exist_ok=True)
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"mhz": self.mhz, "listened": listened}, f)
        os.replace(tmp, STATE)

    def shutdown(self):
        """Stopping (systemctl stop/restart): remember whether MPD was
        listening, so the next start can bring it back."""
        with self.lock:
            listened = self.listeners > 0
        self._save(listened)
        self.stop()

    def resume_mpd(self):
        """At start: if MPD was listening when we stopped, its stream broke.
        If FM is still what it has, have it play again. MPD may still be
        "playing" for a while (with repeat on it keeps retrying while we were
        down), so for up to RESUME_S: if it hasn't connected to us, stop and
        play it."""
        if not self.was_listened or not MPD_ADDR:
            return
        self._save()
        host, _, port = MPD_ADDR.partition(":")
        try:
            with socket.create_connection((host, int(port or 6600)), timeout=5) as sock:
                f = sock.makefile("rw", encoding="utf-8", newline="\n")
                f.readline()                          # OK MPD ...

                def cmd(c):
                    f.write(c + "\n")
                    f.flush()
                    out = {}
                    for line in f:
                        line = line.rstrip("\n")
                        if line == "OK" or line.startswith("ACK"):
                            return out
                        k, _, v = line.partition(": ")
                        out.setdefault(k, v)
                    return out
                end = time.monotonic() + RESUME_S
                while time.monotonic() < end:
                    time.sleep(1)
                    if self.listeners:
                        return                        # it came back by itself
                    song = cmd("currentsong")
                    file = song.get("file", "")
                    if not (file.startswith("http") and file.endswith(STREAM_PATH)):
                        return                        # it plays something else now
                    if cmd("status").get("state") == "stop" or time.monotonic() > end - RESUME_S / 2:
                        cmd("stop")
                        cmd(f"play {song.get('Pos', 0)}")
                        log("MPD was listening before the restart: playing again")
                        return
        except OSError as exc:
            log(f"MPD: {exc}")

    def status(self):
        # The name from the station list: many stations rotate words in their
        # RDS name ("RMF" / "Classic"), which would make the screen flicker.
        name = dict(load_stations()).get(round(self.mhz, 2), "")
        with self.lock:
            return {"mhz": self.mhz, "running": bool(self.procs), "name": name,
                    "listeners": self.listeners,
                    "ps": self.rds.get("ps", "").strip(),
                    "rt": self.rds.get("radiotext", "").strip(),
                    "artist": self.song[0], "title": self.song[1],
                    "pi": self.rds.get("pi", ""), "scan": self.scan,
                    "stereo": bool(self.decoder and self.decoder.blend > 0.5),
                    "pilot": round(self.decoder.pilot, 4) if self.decoder else 0,
                    "snr": round(self.decoder.snr, 1) if self.decoder else 0,
                    "blend": round(self.decoder.blend, 2) if self.decoder else 0}

    # --- the pipeline ----------------------------------------------------
    def start(self):
        with self.lock:
            if self.procs or self.scan:
                return
            self.gen += 1
            gen = self.gen
            self.rds, self.song = {}, ("", "")
            rtl = subprocess.Popen(
                ["rtl_fm", "-M", "fm", "-l", "0", "-A", "std", "-s", str(MPX_RATE),
                 "-g", str(GAIN), "-f", f"{self.mhz}M", "-"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            # De-emphasis 50 us = a first-order low-pass at 3183 Hz; above 15 kHz
            # there's the 19 kHz pilot, stereo and RDS, not sound. The output is
            # big-endian, as audio/L16 is.
            ch = str(CHANNELS)
            sox = subprocess.Popen(
                ["sox", "-q", "-t", "raw", "-r", str(MPX_RATE), "-e", "signed", "-b", "16",
                 "-c", ch, "-", "-t", "raw", "-r", str(AUDIO_RATE), "-e", "signed",
                 "-b", "16", "-B", "-c", ch, "-", "sinc", "-15k", "lowpass", "-1", "3183"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.decoder = StereoDecoder(MPX_RATE) if StereoDecoder else None
            self.procs = [rtl, sox]
            red = None
            if self.redsea:
                red = subprocess.Popen([self.redsea, "-r", str(MPX_RATE)],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL)
                self.procs.append(red)
            log(f"tuner on, {self.mhz} MHz")
        threading.Thread(target=self._pump, args=(gen, rtl, sox, red), daemon=True).start()
        threading.Thread(target=self._stderr, args=(rtl,), daemon=True).start()
        threading.Thread(target=self._audio, args=(gen, sox), daemon=True).start()
        if red:
            threading.Thread(target=self._rds, args=(gen, red), daemon=True).start()

    def stop(self):
        with self.audio_cv:
            self.recent.clear()
            self.recent_bytes = 0
        with self.lock:
            procs, self.procs = self.procs, []
            self.gen += 1
            self.rds, self.song = {}, ("", "")
            self.decoder = None
        for p in procs:
            try:
                if p.stdin:
                    p.stdin.close()
            except OSError:
                pass
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()
        if procs:
            log("tuner off")

    def tune(self, mhz):
        with self.lock:
            self.mhz = mhz
            running = bool(self.procs)
        self._save()
        log(f"tune {mhz} MHz")
        if running:            # rtl_fm can't retune: restart it, the stream goes on
            self.stop()
            self.start()

    def _pump(self, gen, rtl, sox, red):
        """rtl_fm's MPX to the stereo decoder and sox (sound), and redsea (RDS)."""
        decoder = self.decoder
        said = False
        odd = b""                    # a read can end mid-sample
        while gen == self.gen:
            data = rtl.stdout.read(MPX_CHUNK)
            if not data:
                break
            data, odd = odd + data, b""
            if len(data) % 2:
                data, odd = data[:-1], data[-1:]
            sound = decoder.process(data) if decoder else data
            if decoder and not said and decoder.blend > 0.5:
                said = True
                log(f"stereo, pilot {decoder.pilot:.3f}, snr {decoder.snr:.1f} dB")
            for p, b in ((sox, sound), (red, data)):
                if p is None:
                    continue
                try:
                    p.stdin.write(b)
                    p.stdin.flush()
                except (BrokenPipeError, ValueError, OSError):
                    pass
        if gen == self.gen:
            # It died (stick unplugged or busy): clean up, so a listener starts
            # it again instead of waiting for audio that won't come.
            log(f"rtl_fm ended, exit code {rtl.wait()}")
            threading.Thread(target=self.stop, daemon=True).start()

    def _stderr(self, rtl):
        """rtl_fm's messages into our log (tuner, sample rate, errors)."""
        for line in rtl.stderr:
            line = line.decode(errors="replace").strip()
            if line:
                log("rtl_fm:", line)

    def _audio(self, gen, sox):
        """sox's 48 kHz audio into the buffer the HTTP listener reads."""
        limit = int(BUFFER_S * AUDIO_BYTES_S)
        keep = int(PREBUFFER_S * AUDIO_BYTES_S)
        with self.audio_cv:                      # a new pipeline: nothing of the old station
            self.recent.clear()
            self.recent_bytes = 0
        while gen == self.gen:
            data = sox.stdout.read(CHUNK)
            if not data:
                break
            with self.audio_cv:
                if gen != self.gen:
                    break
                self.made += len(data)
                self.recent.append(data)
                self.recent_bytes += len(data)
                while self.recent_bytes - len(self.recent[0]) >= keep:
                    self.recent_bytes -= len(self.recent.popleft())
                for out in self.outs:                    # every listener gets its copy
                    out[0].append(data)
                    out[1] += len(data)
                    out[2]["maxq"] = max(out[2]["maxq"], out[1])
                    while out[1] > limit:                # a slow listener: drop its oldest
                        n = len(out[0].popleft())
                        out[1] -= n
                        out[2]["dropped"] += n
                self.audio_cv.notify_all()

    def _debug(self):
        t = time.monotonic()
        while True:
            time.sleep(DEBUG_S)
            now = time.monotonic()
            with self.audio_cv:
                made, self.made = self.made, 0
                lines = []
                for i, out in enumerate(self.outs):
                    st = out[2]
                    ahead = st["sent"] / AUDIO_BYTES_S - (now - st["t0"]) if st["t0"] else 0
                    lines.append(f"listener {i + 1}: ahead {ahead:+.2f} s, queue max "
                                 f"{st['maxq'] / AUDIO_BYTES_S * 1000:.0f} ms, send max "
                                 f"{st['maxw'] * 1000:.0f} ms, dropped "
                                 f"{st['dropped'] / AUDIO_BYTES_S:.2f} s")
                    st["maxq"] = st["maxw"] = 0
            if made or lines:
                log(f"debug: tuner made {made / AUDIO_BYTES_S:.3f} s of audio in {now - t:.3f} s")
                for line in lines:
                    log("debug: " + line)
                d = self.decoder
                if d:
                    log(f"debug: pilot {d.pilot:.3f} steady {d.steady:.2f} "
                        f"snr {d.snr:.1f} dB blend {d.blend:.2f}")
            t = now

    def _rds(self, gen, red):
        """redsea prints one JSON object per RDS group: keep the latest fields,
        and the song on air from RadioText+ or the radiotext."""
        for line in red.stdout:
            if gen != self.gen:
                break
            try:
                g = json.loads(line)
            except ValueError:
                continue
            song = None
            tags = (g.get("radiotext_plus") or {}).get("tags") or []
            if tags:
                t = {x.get("content-type"): x.get("data", "") for x in tags}
                if t.get("item.title"):
                    song = (t.get("item.artist", "").strip(), t["item.title"].strip())
            elif "radiotext" in g:
                song = song_from_radiotext(g["radiotext"])
            with self.lock:
                if gen != self.gen:
                    break
                for k in ("pi", "ps", "radiotext", "prog_type"):
                    if k in g:
                        if k == "ps" and "ps" not in self.rds:     # once per tuning
                            log(f"station: {g[k].strip()}")
                        self.rds[k] = g[k]
                if song and song != self.song:
                    self.song = song
                    log(f"on air: {' - '.join(s for s in song if s)}")

    def _idle_watch(self):
        while True:
            time.sleep(1)
            with self.lock:
                idle = (self.procs and self.listeners == 0
                        and time.monotonic() - self.last_listener > IDLE_STOP_S)
            if idle:
                self.stop()

    # --- scan ------------------------------------------------------------
    def start_scan(self):
        with self.lock:
            if self.scan:
                return False
            self.scan = {"phase": "sweep", "step": 0, "of": 0, "mhz": 0}
        threading.Thread(target=self._scan, daemon=True).start()
        return True

    def _scan(self):
        self.stop()                  # one program at a time can use the stick
        try:
            peaks = self._sweep()
            log(f"scan: {len(peaks)} peaks")
            found = []               # (mhz, name, pi, power)
            for i, (mhz, power) in enumerate(peaks):
                with self.lock:
                    self.scan = {"phase": "rds", "step": i + 1, "of": len(peaks), "mhz": mhz}
                ps, pi = self._listen_rds(mhz)
                log(f"scan: {mhz} MHz {power:+.1f} dB  {ps or '-'}")
                # Without a name it isn't kept: every real station here sends
                # RDS, and a strong carrier without (106.9 next to 107.5) was
                # spill from a neighbour.
                if ps:
                    found.append((mhz, ps, pi, power))
            # The same station on two frequencies (107.5 and a far 107.8): the
            # stronger. Same name, not same PI: ESKA and ESKA2 shared one.
            best = {}
            for mhz, ps, pi, power in found:
                key = ps.lower()
                if key not in best or power > best[key][3]:
                    best[key] = (mhz, ps, pi, power)
            # A name edited by hand (not what the last scan gave) stays.
            old = dict(load_stations())
            try:
                with open(SCAN_NAMES) as f:
                    auto = {float(k): v for k, v in json.load(f).items()}
            except (OSError, ValueError):
                auto = {}
            named = {mhz: ps or f"{mhz:.1f} MHz" for mhz, ps, _, _ in best.values()}
            stations = sorted((mhz, old[mhz] if mhz in old and old[mhz] != auto.get(mhz, old[mhz])
                               else name) for mhz, name in named.items())
            if stations:
                save_stations(stations)
                with open(SCAN_NAMES, "w") as f:
                    json.dump({str(m): n for m, n in named.items()}, f, ensure_ascii=False)
            log(f"scan: {len(stations)} stations saved")
        except Exception as exc:
            log(f"scan failed: {exc}")
        finally:
            with self.lock:
                self.scan = None
                listening = self.listeners > 0
            if listening:
                self.start()

    def _sweep(self):
        """[(mhz, dB above the median)], strongest first, at most SCAN_MAX."""
        with tempfile.NamedTemporaryFile(suffix=".csv") as f:
            subprocess.run(["rtl_power", "-f", SCAN_BAND, "-g", str(GAIN), "-i", str(SCAN_SWEEP_S),
                            "-1", f.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=SCAN_SWEEP_S + 30, check=True)
            points = []
            for row in open(f.name):
                r = row.split(",")
                if len(r) < 7:
                    continue
                f0, step = float(r[2]), float(r[4])
                points += [((f0 + i * step) / 1e6, float(v)) for i, v in enumerate(r[6:])]
        if not points:
            return []
        floor = statistics.median(v for _, v in points)
        peaks = []
        for mhz, v in sorted(points, key=lambda p: -p[1]):
            if v - floor < SCAN_ABOVE_DB or len(peaks) >= SCAN_MAX:
                break
            mhz = round(mhz, 1)
            if all(abs(mhz - p) > 0.25 for p, _ in peaks):
                peaks.append((mhz, v - floor))
        return peaks

    def _listen_rds(self, mhz):
        """(station name, PI) heard on mhz within SCAN_RDS_S, or ("", "")."""
        if not self.redsea:
            return "", ""
        rtl = subprocess.Popen(["rtl_fm", "-M", "fm", "-l", "0", "-A", "std", "-s", str(MPX_RATE),
                                "-g", str(GAIN), "-f", f"{mhz}M", "-"],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        red = subprocess.Popen([self.redsea, "-r", str(MPX_RATE)], stdin=rtl.stdout,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        rtl.stdout.close()
        names, texts, pi = [], [], ""   # every station name and radiotext heard, in order
        t0 = time.monotonic()
        buf = b""
        try:
            while True:
                t = time.monotonic() - t0
                if t > SCAN_RDS_S or (t > SCAN_NO_RDS_S and not pi):
                    break
                if (t > SCAN_MIN_S and names and len(set(names)) == 1
                        and len(names) >= SCAN_PS_SURE):
                    break
                ready, _, _ = select.select([red.stdout], [], [], 0.5)
                if not ready:
                    continue
                chunk = os.read(red.stdout.fileno(), 4096)
                if not chunk:
                    break
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for line in lines:
                    try:
                        g = json.loads(line)
                    except ValueError:
                        continue
                    pi = g.get("pi", pi)
                    if g.get("ps", "").strip():
                        names.append(g["ps"].strip())
                    if g.get("radiotext", "").strip():
                        texts.append(g["radiotext"].strip())
        finally:
            for p in (red, rtl):
                p.terminate()
            for p in (red, rtl):
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
        return station_name(names, texts), pi

    # --- listeners -------------------------------------------------------
    def listen(self, write):
        """Send audio to one listener until it hangs up. Each listener has
        its own buffer, so MPD and a phone can listen at the same time."""
        out = [collections.deque(), 0,      # from now on, not old audio
               {"t0": 0.0, "sent": 0, "maxq": 0, "maxw": 0.0, "dropped": 0}]
        with self.audio_cv:
            out[0].extend(self.recent)      # the tuner runs: the cushion is there already
            out[1] = self.recent_bytes
            self.outs.append(out)
        with self.lock:
            self.listeners += 1
        self.start()
        last_audio = time.monotonic()
        prebuffer = int(PREBUFFER_S * AUDIO_BYTES_S)
        try:
            while True:
                with self.audio_cv:
                    # Until the cushion is there, wait for it (but not forever).
                    while prebuffer and out[1] < prebuffer and time.monotonic() - last_audio < RETRY_S:
                        self.audio_cv.wait(0.2)
                    prebuffer = 0
                    while not out[0]:
                        self.audio_cv.wait(1)
                        if time.monotonic() - last_audio > RETRY_S:
                            break
                    data = b"".join(out[0])
                    out[0].clear()
                    out[1] = 0
                if data:
                    last_audio = time.monotonic()
                    if not out[2]["t0"]:
                        out[2]["t0"] = last_audio    # ahead = sent - time since the first send
                    write(data)
                    out[2]["sent"] += len(data)
                    out[2]["maxw"] = max(out[2]["maxw"], time.monotonic() - last_audio)
                else:
                    self.start()            # the tuner died or the stick came back
                    last_audio = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with self.audio_cv:
                self.outs.remove(out)
            with self.lock:
                self.listeners -= 1
                self.last_listener = time.monotonic()


radio = Radio()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"     # no length, the stream ends when we close

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/fm" or url.path.startswith("/fm."):
            # A write stuck this long fails; and the kernel drops the
            # connection when what it sent goes unacknowledged this long (a
            # listener gone without a word), however big the send buffer.
            self.connection.settimeout(SEND_TIMEOUT_S)
            if hasattr(socket, "TCP_USER_TIMEOUT"):
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT,
                                           SEND_TIMEOUT_S * 1000)
        if url.path == "/fm":
            self.send_response(200)
            self.send_header("Content-Type", MIME)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("icy-name", "FM radio")
            self.end_headers()
            log("listener connected")
            radio.listen(lambda b: (self.wfile.write(b), self.wfile.flush()))
            log("listener left")
        elif url.path.startswith("/fm.") and url.path[4:] in CODECS:
            self._encoded(url.path[4:], parse_qs(url.query))
        elif url.path in WEB_FILES:
            self._file(*WEB_FILES[url.path])
        elif url.path == "/tune":
            try:
                mhz = round(float(parse_qs(url.query)["f"][0]), 2)
                if not 64 <= mhz <= 108:
                    raise ValueError
            except (KeyError, ValueError):
                self._json({"error": "f=MHz, 64..108"}, 400)
                return
            radio.tune(mhz)
            self._json(radio.status())
        elif url.path == "/status":
            self._json(radio.status())
        elif url.path == "/stations":
            self._json([{"mhz": m, "name": n} for m, n in load_stations()])
        elif url.path == "/scan":
            started = radio.start_scan()
            self._json({"started": started, **radio.status()})
        else:
            self._json({"error": "not found"}, 404)


    def do_HEAD(self):
        """Some players look before they listen: the type, no body."""
        path = urlparse(self.path).path
        mime = (MIME if path == "/fm" else
                CODECS[path[4:]][0] if path.startswith("/fm.") and path[4:] in CODECS else
                WEB_FILES[path][1] if path in WEB_FILES else None)
        self.send_response(200 if mime else 404)
        self.send_header("Content-Type", mime or "application/json")
        self.end_headers()

    def _file(self, name, mime):
        try:
            with open(os.path.join(WEB, name), "rb") as f:
                body = f.read()
        except OSError:
            self._json({"error": "not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _encoded(self, fmt, query):
        """The stream through ffmpeg: ours goes into its stdin, what it makes
        goes to the listener. Its own encoder per listener, so each picks a
        format and bitrate, and each gets the format's header from the start."""
        if not shutil.which("ffmpeg"):
            self._json({"error": "ffmpeg not installed: sudo apt install ffmpeg"}, 501)
            return
        mime, args, default, top = CODECS[fmt]
        try:
            br = int(query.get("br", [default])[0])
        except ValueError:
            br = default
        br = max(64, min(top, br)) if top else 0
        enc = subprocess.Popen(
            ["ffmpeg", "-loglevel", "error", "-f", "s16be", "-ar", str(AUDIO_RATE),
             "-ac", str(CHANNELS), "-i", "pipe:0", *args(br), "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("icy-name", "FM radio")
        self.end_headers()
        what = f"{fmt} {br} kbit/s" if br else fmt
        log(f"listener connected ({what})")

        def copy():
            """ffmpeg -> the listener; when either ends, the other is ended."""
            try:
                while True:
                    data = enc.stdout.read1(CHUNK)
                    if not data:
                        break
                    self.wfile.write(data)
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                enc.kill()               # radio.listen sees a broken pipe and leaves

        threading.Thread(target=copy, daemon=True).start()

        def feed(b):
            enc.stdin.write(b)
            enc.stdin.flush()
        try:
            radio.listen(feed)
        finally:
            enc.kill()
            try:
                enc.stdin.close()
            except OSError:              # it's gone with data unwritten: fine
                pass
            enc.wait()
        log(f"listener left ({what})")


def on_sigterm(*_):
    raise KeyboardInterrupt


def main():
    for tool in ("rtl_fm", "rtl_power", "sox"):
        if not shutil.which(tool):
            raise SystemExit(f"{tool} not found: sudo apt install rtl-sdr sox")
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    server.daemon_threads = True
    log(f"listening on {BIND}:{PORT}, {radio.mhz} MHz")
    # systemd stops us with SIGTERM: leave through the finally below.
    signal.signal(signal.SIGTERM, on_sigterm)
    threading.Thread(target=radio.resume_mpd, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        radio.shutdown()


if __name__ == "__main__":
    main()
