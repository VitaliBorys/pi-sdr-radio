# pi-sdr-radio

FM radio on an RTL-SDR stick, served over the network: stereo, RDS
(station name, the song on air), a station scan. The sound is an HTTP
stream, so [MPD](https://www.musicpd.org) — or a PC on the same network —
plays it like internet radio; a phone gets a page of its own, with the
stations and the song on air, in MP3, AAC or FLAC. Meant for a Raspberry Pi with the stick
where the reception is good (a window, a balcony), the speakers elsewhere.

It is the radio of [uno-q-mpd-spectrum](https://github.com/VitaliBorys/uno-q-mpd-spectrum)
(MPD on an Arduino UNO Q with a spectrum analyzer and a remote: an FM menu
with the stations, RDS on its screen), where it started out in
`tools/fm-radio`; that history came along.

```
RTL-SDR -> rtl_fm (FM demodulation, MPX at 171 kHz)
             |-> redsea -> RDS: station name, radiotext
             '-> stereo.py: left/right from the 19 kHz pilot (numpy)
                   -> sox: 15 kHz low-pass, 50 us de-emphasis, 48 kHz
                        -> http://<pi>:8001/fm (audio/L16) -> MPD, ...
```

The tuner runs only while someone listens, and stops 10 s after the last
listener leaves. Several can listen at once. Stereo when the station sends
a real pilot (not too weak, not too strong, steady) and the signal is
clean; a weak, hissy station is blended towards mono, as any tuner does.

Tested with an RTL-SDR Blog V3 (R820T2) on an Arduino UNO Q (Debian 13,
Cortex-A53); a Raspberry Pi 5 (Raspberry Pi OS Lite 64-bit) is next.

## Setup

```sh
sudo apt install git rtl-sdr sox python3-numpy ffmpeg   # ffmpeg: for the phone
git clone https://github.com/VitaliBorys/pi-sdr-radio.git ~/pi-sdr-radio
```

Plug in the stick and check it (log in again first if `usermod` added you
to `plugdev` – the installer does that too):

```sh
sudo usermod -aG plugdev $USER       # USB access to the stick
rtl_test -t                          # "Found Rafael Micro R820T tuner"
```

RDS needs redsea (not in Debian), built from source (a few minutes on a
Pi 5, ~10 on a UNO Q):

```sh
sudo apt install meson g++ pkg-config libliquid-dev libsndfile1-dev nlohmann-json3-dev
git clone https://github.com/windytan/redsea.git ~/redsea
cd ~/redsea && meson setup build && meson compile -C build && sudo meson install -C build
```

Without redsea the radio plays, just without names.

The service (`fm-radio`, as your user, from where you cloned it):

```sh
cd ~/pi-sdr-radio && sudo ./install.sh
journalctl -u fm-radio -f            # its log
```

Settings are in `/etc/default/fm-radio` (`sudo systemctl restart fm-radio`
after a change):

| Setting | Default | |
|---|---|---|
| `FM_PORT` | `8001` | HTTP port |
| `FM_GAIN` | `30` | tuner gain, dB |
| `FM_PREBUFFER` | `2` | seconds a new listener gets at once: its cushion against network hiccups (and its delay). While the tuner runs the last this-much is kept, so a listener joining a station already on air starts at once; after a start or a tune it waits for it |
| `FM_MPD` | `127.0.0.1:6600` | the MPD that plays the stream: after a restart of the service it is asked to play again if it was listening. Empty: off |
| `FM_DEBUG` | off | `1`: every 10 s in the log, the audio the tuner made, and per listener how far ahead of real time it is, the longest send and what was dropped: to tell a slow clock from a stalling network |
| `FM_CONFIG` | `~/.config/fm-radio` | station list, last frequency |

## HTTP

| Path | |
|---|---|
| `/` | the page for a phone or a PC (below) |
| `/fm` | the stream: raw PCM, `audio/L16;rate=48000;channels=2` (MPD's pcm decoder) |
| `/fm.mp3?br=192` | the same in MP3, 64–320 kbit/s (default 192): any player, any browser |
| `/fm.aac?br=128` | AAC (ADTS), 64–256 kbit/s (default 128) |
| `/fm.flac` | lossless FLAC, ~0.7–0.9 Mbit/s: VLC, MPD, Chrome and Firefox on a computer; not an iPhone (its browsers play FLAC files, not a FLAC stream), so the page offers no FLAC there |
| `/tune?f=107.5` | tune to 107.5 MHz; the stream goes on after a short gap |
| `/status` | JSON: `mhz`, `running`, `listeners`, `name` (from the station list), `ps` (RDS name), `rt` (radiotext), `artist`, `title`, `pi`, `stereo`, `pilot`, `snr` (pilot over the noise, dB), `blend` (0 mono .. 1 stereo), `scan` (progress or null) |
| `/stations` | JSON: `[{"mhz": 107.5, "name": "RadioZET"}, ...]` |
| `/scan` | look for stations, ~1–2 min: a sweep of the band (`rtl_power`), then 7–12 s on every peak for its RDS name. Only stations with a name are kept, one per name (the stronger frequency); clocks and decorations are cleaned from names, and names sent in parts are joined ("RMF Classic"). Stops the sound meanwhile |

The station list is `~/.config/fm-radio/stations.txt`, `107.5 | Radio ZET`
per line: rename or delete stations there; a new scan keeps names you
changed.

The song on air comes from RadioText+ when a station sends it, else from
the radiotext ("GRAMY: Artist - Title"; "next" and slogans are skipped).

## Listening

### On a phone

Open `http://<pi>:8001/` (by IP when away from home: the router's DNS name
isn't known through a VPN). On an iPhone: Share → Add to Home Screen, and
it opens like an app. The page has the stations, the song on air (RDS),
play, and the quality: MP3 128 for mobile data (~58 MB an hour), up to
FLAC at home, and a volume slider on a computer (an iPhone keeps volume to
its buttons). The lock screen shows the station and the song, and its
skip buttons change the station. If the connection breaks (a phone moving
between networks), the page connects again by itself.

A listener that takes nothing for 60 s (a phone gone out of range, a
laptop asleep) is dropped, so the tuner doesn't run on for nobody.

Each phone gets its own encoder (ffmpeg, a few % of a Pi 5 core), so each
picks its own format; but there is one tuner: changing the station on the
phone changes it for MPD at home too. Away from home, reach the Pi through
a VPN into the home network; don't open the port to the internet.

### HTTPS

The page works over plain HTTP; with HTTPS a browser stops calling it
insecure and offers to install it as an app. `https.sh` puts
[Caddy](https://caddyserver.com) in front of the service with a real Let's
Encrypt certificate for a free name at [dynv6](https://dynv6.com) (or
[deSEC](https://desec.io), when it takes new names again):

1. At dynv6.com: sign up, create a zone like `myradio.dynv6.net`, set its
   IPv4 address to the Pi's address *in the home network* (say
   192.168.0.229), and copy the HTTP token (Keys → HTTP Tokens).
2. Fix that address for the Pi in the router (a DHCP reservation).
3. `sudo ./https.sh myradio.dynv6.net` (asks for the token).

The certificate comes through DNS: nothing opens on the router, the Pi
stays out of reach from the internet. The name gives a home address, so it
works at home and through a VPN home, nowhere else. A router may refuse DNS
answers that point into the home network ("DNS rebinding protection"):
check first that `getent hosts 192-168-0-229.sslip.io` answers.

### MPD

```sh
curl "http://<pi>:8001/tune?f=107.5"
mpc clear; mpc add http://<pi>:8001/fm; mpc play     # on the MPD machine
curl http://<pi>:8001/status
```

Give the Pi a fixed address in the router (DHCP reservation): MPD and
Docker containers often can't resolve `.local` names.

## Notes

- Load: `rtl_fm` ~60 % of a Cortex-A53 core, the stereo decoder ~25 %,
  sox ~10 %, redsea ~7 %; much less on a Pi 5.
- Don't let `rtl_fm` resample to 48 kHz itself (`-r`): from a rate that
  isn't a whole multiple its resampler whistles (wide FM), and here it gave
  pure silence for narrow FM. sox resamples.
- One program at a time can use the stick (`usb_claim_interface error -6`
  = busy): stop the service for anything else (`sudo systemctl stop fm-radio`).
- Walkie-talkies (narrow FM, e.g. PMR446 channel 1), by hand:
  `rtl_fm -M fm -f 446.00625M -s 16k -l 50 -E pad -g 40 - | sox -t raw -r 16k
  -e signed -b 16 -c 1 - -t raw -r 48k - vol 3 | aplay -r 48000 -f S16_LE -t raw -c 1`
  (`-l` squelch, `-E pad` zeros while it is closed).
- While MPD is paused it keeps the connection, so the tuner keeps running.
- Over Wi-Fi a listener can stall for seconds (seen: a UNO Q on a DFS
  5 GHz channel, sends blocked up to 8 s). The queue per listener is 5 s;
  beyond that the oldest audio is dropped. A cable, or a non-DFS channel
  (36–48) on the router, fixes it; `FM_DEBUG=1` shows it.

## License

MIT.
