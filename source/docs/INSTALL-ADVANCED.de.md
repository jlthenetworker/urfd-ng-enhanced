# urfd und tcd von Hand installieren

> **Nur Upstream-Referenz.** Pfade, Vorlagen und Dienste unten beschreiben nicht den nativen Enhanced-Installer. Siehe [Enhanced-Anleitung](../../docs/INSTALL-ENHANCED.md).

[English](INSTALL-ADVANCED.md) | **Deutsch**

Diese Anleitung ist für alle, die sich mit Linux auskennen und selbst einrichten wollen: den Reflektor in Docker ohne Setup-Script, den Reflektor ohne Docker, das Dashboard auf dem eigenen Webserver, den Transcoder allein. Einfacher geht es mit [`setup.sh`](../setup.sh), siehe [INSTALL.de.md](INSTALL.de.md); es erledigt die Docker-Schritte unten selbst.

## Inhalt

- [Überblick](#überblick)
- [Was gebaut wird](#was-gebaut-wird)
- [Reflektor in Docker](#reflektor-in-docker)
- [Reflektor ohne Docker](#reflektor-ohne-docker)
- [Dashboard ohne Docker](#dashboard-ohne-docker)
- [Transcoder](#transcoder)
- [Aktualisieren](#aktualisieren)

## Überblick

| | Docker (wie `setup.sh` es macht) | Ohne Docker |
|---|---|---|
| urfd, `inicheck`, `dbutil` | im Image `urfd`, gebaut aus dem Checkout | `/usr/local/bin`, aus `reflector/build.sh` |
| Konfiguration | `$URFD_DATA/config/` (Standard `/opt/urfd/config`), eingebunden als `/usr/local/etc/urfd` | `/usr/local/etc/urfd/` |
| Dashboard | im Container (nginx, Port 8363), Einstellungen in `[Dashboard]` von `urfd.ini` | eigener Webserver, z. B. `/var/www/urfd-dashboard` |
| Dienst | Container `urfd`, `restart: unless-stopped` | systemd-Unit `urfd` |
| tcd | Container `tcd` mit `$URFD_DATA/tcd/tcd.ini` (`docker/build.sh`, siehe [tcd in Docker](../tcd/README.de.md#tcd-in-docker)) | systemd-Unit `tcd`, aus `tcd/build.sh` |

Voraussetzungen: Debian 12, Ubuntu 22.04 oder neuer oder Raspberry Pi OS; x86_64, arm64 oder armhf. Die zu öffnenden Ports stehen in [INSTALL.de.md](INSTALL.de.md#ports).

Die Vorlagen in [`config/`](../config/) erklären jeden Schlüssel. Vor dem Start `urfd.ini` mit `inicheck -q urfd.ini` prüfen: Es zeigt Warnungen und Fehler und endet bei Fehlern mit einem Fehlercode.

## Was gebaut wird

Im Zweifel [`setup.sh`](../setup.sh) nehmen, siehe [INSTALL.de.md](INSTALL.de.md): Es fragt, was auf dieser Maschine läuft, und baut genau das. Der Rest dieses Abschnitts ist für die Einrichtung von Hand.

Es gibt drei Build-Scripts, eins je Betriebsart:

| Script | Baut | Läuft als | Konfiguration |
|---|---|---|---|
| `docker/build.sh` | urfd (mit Dashboard und den Plugins in `plugins/`) und/oder tcd (mit den Codec-Plugins in `tcd/plugins/`) als Images | Container `urfd` und `tcd` | `$URFD_DATA` (Standard `/opt/urfd`) |
| `reflector/build.sh` | urfd, `inicheck`, `dbutil` | systemd-Unit `urfd` | `/usr/local/etc/urfd/` |
| `tcd/build.sh` | tcd, `tcdmon`, die Codec-Plugins | systemd-Unit `tcd` | `/usr/local/etc/tcd.ini` |

`docker/build.sh` baut, wofür diese Maschine eine Konfiguration hat; `docker/build.sh urfd` oder `docker/build.sh tcd` baut nur dieses und startet es neu, wenn es läuft (mit `start` startet es), das andere läuft weiter.

| In `$URFD_DATA` | `docker/build.sh` baut und startet |
|---|---|
| `config/urfd.ini` | urfd |
| `tcd/tcd.ini` | tcd; mit `DeviceSerial` (außer `none`) oder ohne Codec-Plugin (eine `CodecPlugin`-Zeile außer den eigenen `op25` und `codec2` von tcd) nimmt es `docker-compose.tcd-sticks.yml` dazu, damit der Container die AMBE-Sticks bekommt |
| beides | beides |

Eine Reflektor-Maschine bekommt also `config/urfd.ini` ([Reflektor in Docker](#reflektor-in-docker)), eine Transcoder-Maschine nur `tcd/tcd.ini` ([tcd in Docker](../tcd/README.de.md#tcd-in-docker)), und `docker/build.sh start` baut auf jeder das Richtige. Anderes Datenverzeichnis: `URFD_DATA=/srv/urfd docker/build.sh start`.

Dasselbe mit `docker compose`, den Dienst selbst benannt (in `docker/`):

```bash
sudo docker compose build urfd && sudo docker compose up -d urfd                     # nur urfd
sudo docker compose --profile tcd build tcd && sudo docker compose --profile tcd up -d tcd   # tcd in Software
sudo docker compose -f docker-compose.yml -f docker-compose.tcd-sticks.yml --profile tcd up -d tcd   # tcd mit Sticks
```

tcd steht hinter dem Profil `tcd`, die Sticks-Datei muss von Hand angegeben werden. Neben tcd bekommt der urfd-Container `TCD_MONITOR_PORT=<MonitorHttpPort aus tcd.ini>` für `/tcd/` im Dashboard (Standard 8080; `docker/build.sh` liest ihn aus `tcd.ini`).

Jeden Teil nur auf eine Art betreiben: tcd entweder als Container oder mit `tcd/build.sh`, urfd entweder als Container oder mit `reflector/build.sh`. `tcd/build.sh` aktiviert seine systemd-Unit; auf einer Maschine mit dem tcd-Container startet dann beim nächsten Boot ein zweiter tcd. Rückgängig mit `sudo systemctl disable --now tcd`. Aktualisiert wird so, wie installiert wurde, siehe [Aktualisieren](#aktualisieren).

## Reflektor in Docker

Das Image wird aus dem Checkout gebaut; Konfiguration und Zustand liegen außerhalb in `$URFD_DATA`, ein `git pull` berührt sie also nie. Details zum Image: [docker/README.md](../docker/README.md).

```bash
git clone https://github.com/jcmerg/urfd-ng.git urfd
cd urfd

# Konfiguration; die Pfade in der Vorlage sind schon die im Container
sudo mkdir -p /opt/urfd/config
sudo cp config/urfd.ini config/urfd.interlink config/urfd.whitelist config/urfd.blacklist config/urfd.terminal /opt/urfd/config/

# urfd.ini enthält Passwörter
sudo chmod 600 /opt/urfd/config/urfd.ini
```

`/opt/urfd/config/urfd.ini` anpassen (mindestens `[Names]`, `[IP Addresses]`, `[Modules]`, `[Transcoder]`, und `[Dashboard]` für das Dashboard), dann bauen und starten:

```bash
sudo docker/build.sh start     # oder: cd docker && sudo docker compose build && sudo docker compose up -d
sudo docker exec urfd inicheck -q /usr/local/etc/urfd/urfd.ini
sudo docker logs -f urfd
```

Anderes Datenverzeichnis: `sudo URFD_DATA=/srv/urfd docker/build.sh start`, ebenso für `docker compose`. Der Container nutzt das Netz des Hosts, die Ports in `urfd.ini` sind also die Ports des Hosts; das Dashboard lauscht auf 8363.

Neu laden nach geänderten Zuordnungen oder Listen (was ein Neuladen umfasst: [Konfigurationsanleitung](CONFIGURATION.de.md#konfiguration-per-sighup-neu-laden)):

```bash
sudo docker exec urfd pkill -HUP -x urfd   # nicht docker kill -s HUP: das erreicht supervisord
sudo docker restart urfd                   # alles andere
```

## Reflektor ohne Docker

```bash
git clone https://github.com/jcmerg/urfd-ng.git urfd
cd urfd
sudo bash reflector/build.sh            # mit OpenDHT
sudo bash reflector/build.sh --no-dht   # wo es libopendht-dev nicht gibt
```

`build.sh` installiert die Pakete zum Bauen (`build-essential`, `nlohmann-json3-dev`, `libcurl4-gnutls-dev`, `libopus-dev`, `libssl-dev`, `libwebsockets-dev`, `libopendht-dev`, dazu `pkg-config`, `libsqlite3-dev`, `libmariadb-dev`, `libpq-dev` für die Zugangsdaten-Datenbank), baut als Besitzer des Checkouts und installiert `urfd`, `inicheck` und `dbutil` nach `/usr/local/bin` sowie die systemd-Unit `urfd` mit Echtzeit-Scheduling. Der erste Lauf legt die Vorlagen in `/usr/local/etc/urfd/` ab, mit Pfaden dorthin und `urfd.ini` nur für root lesbar; spätere Läufe behalten die Konfiguration.

Die Build-Optionen stehen in `reflector/urfd.mk`, beim ersten Bauen aus [`config/urfd.mk`](../config/urfd.mk) kopiert und danach behalten: `BINDIR`, `debug`, `DHT` und die Datenbank-Backends `CRED_*`. `build.sh` installiert nach `/usr/local/bin` und setzt `DHT` selbst (`--no-dht`), `BINDIR` und `DHT = false` dort gelten also für ein einfaches `make` / `make install`. Ohne DHT wird urfd ohne OpenDHT gebaut; es meldet dann beim Start `DHT: not built in`, und Interlinks brauchen eine IP in der Interlink-Datei. Das Docker-Image nimmt es aus `URFD_DHT=false` (`URFD_DHT=false docker/build.sh start`).

```bash
sudo nano /usr/local/etc/urfd/urfd.ini
sudo inicheck -q /usr/local/etc/urfd/urfd.ini
sudo systemctl start urfd
journalctl -u urfd -f
```

Neu laden: `sudo pkill -HUP -x urfd`, neu starten: `sudo systemctl restart urfd`. Entfernen: `cd reflector && sudo make uninstall`, danach `/usr/local/bin/inicheck`, `/usr/local/bin/dbutil` und `/usr/local/etc/urfd` löschen.

Von Hand, mit installierten Paketen:

```bash
cd urfd/reflector
cp ../config/urfd.mk .
make -j$(nproc)          # DHT=false ohne OpenDHT
sudo make install        # nur urfd und die Unit, und startet ihn; inicheck, dbutil und die Konfiguration vorher selbst kopieren
```

## Dashboard ohne Docker

Das Dashboard ist statisch (HTML, CSS, JavaScript) und bekommt alles über den WebSocket von urfd (`[WebSocket] Enable = true`, Loopback-Port 10102); jeder Webserver tut es also, der `/ws` dorthin weiterreicht. Reflektorliste und QuadNet-Seite brauchen zusätzlich die beiden Proxy-Abschnitte der mitgelieferten nginx-Konfiguration.

```bash
sudo apt install nginx
sudo cp -r ~/urfd/dashboard /var/www/urfd-dashboard

sudo cp ~/urfd/docker/nginx-dashboard.conf /etc/nginx/sites-available/urfd-dashboard.conf
# der Cache der Reflektorliste (proxy_cache_path): nginx legt nur sein letztes Verzeichnis an
sudo mkdir -p /var/cache/nginx
# der Resolver für Reflektorliste und QuadNet (die mit RESOLVER markierte Zeile): der dieses Systems (eine IPv6-Adresse in eckigen Klammern)
r=$(awk '/^nameserver/ { print $2; exit }' /etc/resolv.conf); case "$r" in *:*) r="[$r]";; "") r=127.0.0.53;; esac
sudo sed -i "/# RESOLVER/s|resolver [^ ]* |resolver $r |" /etc/nginx/sites-available/urfd-dashboard.conf
sudo ln -s /etc/nginx/sites-available/urfd-dashboard.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

Das Dashboard ist dann auf Port 8363; für einen anderen Port `listen` in der Konfiguration ändern oder es mit den Abschnitten `/ws`, `/xlxapi/reflectorlist` und `/quadnet/ics` hinter den vorhandenen Webserver stellen. Seine Einstellungen stehen in `[Dashboard]` in `urfd.ini` (Banner, Zeilen, IP-Adressen), siehe [WEBSOCKET.md](WEBSOCKET.md).

**Admin-Seite**: `[Admin] Enable = true` und `[Dashboard] Admin = true` in `urfd.ini` (urfd neu starten). Anmelden mit dem `[Admin] Password`; das Dashboard hält keine Kopie davon. Die Seite liegt hinter dem π-Symbol in der Fußzeile.

## Transcoder

tcd läuft nativ mit systemd (unten) oder in Docker ([tcd in Docker](../tcd/README.de.md#tcd-in-docker)), auf dem Rechner des Reflektors oder auf einem anderen; er verbindet sich mit dem `[Transcoder]`-Port des Reflektors (10100/tcp).

```bash
sudo bash tcd/build.sh
sudo nano /usr/local/etc/tcd.ini     # ServerAddress, Port, Password, Modules, Geräte
sudo systemctl start tcd
```

Die Module in `tcd.ini` müssen zu `[Transcoder] Modules` in `urfd.ini` passen, oder dort steht `auto`, dann entscheidet tcd allein (urfd 4.25.0). Läuft tcd auf einem anderen Rechner, dasselbe lange Zufallspasswort als `Password` in `tcd.ini` und in `[Transcoder]` von `urfd.ini` eintragen (nur Buchstaben und Ziffern: beide schneiden einen Wert bei `#` ab, tcd auch bei `=`): ohne Passwort kann jeder, der Port 10100 erreicht, die transcodierten Module übernehmen. Geräte, Verstärkungen, AGC und Monitoring: [tcd/README.de.md](../tcd/README.de.md).

## Aktualisieren

```bash
cd ~/urfd && git pull
```

| Installiert mit | Dann |
|---|---|
| `setup.sh` | `sudo ./setup.sh update` |
| Docker von Hand | `sudo docker/build.sh` (baut neu, startet einen laufenden Container neu) |
| `reflector/build.sh` | `sudo bash reflector/build.sh` (startet einen laufenden urfd nach Prüfung von `urfd.ini` neu) |
| Dashboard von Hand | `sudo cp -r ~/urfd/dashboard/. /var/www/urfd-dashboard/` (seine Einstellungen stehen in `urfd.ini`) |
| `tcd/build.sh` | `sudo bash tcd/build.sh` (startet einen laufenden tcd neu) |

Neue Schlüssel erscheinen in den Vorlagen in `config/` und `tcd/config/`; `inicheck -q` zeigt, was in `urfd.ini` fehlt oder falsch ist.
