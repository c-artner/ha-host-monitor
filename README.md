# ha-host-monitor

> Monitor and control an Ubuntu mini PC from Home Assistant over MQTT: system sensors, apt updates,
> reboot/shutdown buttons, a GNOME on/off switch and one-click Docker Compose image updates driven by
> [Diun](https://crazymax.dev/diun/). A single Python script, no extra services.

Ein einzelnes Python-Script, das einen Ubuntu-Server oder Mini-PC per **MQTT Auto-Discovery** in
Home Assistant einbindet. Es meldet Systemwerte, startet Updates, schaltet die Desktop-Umgebung um
und aktualisiert Docker-Compose-Dienste nach Bestätigung in Home Assistant.

> **Status:** Entwickelt und im Einsatz auf Ubuntu 26.04 LTS mit einem AMD-Ryzen-Mini-PC und
> Home Assistant auf einem Raspberry Pi. Andere Systeme sind ungetestet. Das Script läuft als `root`
> und führt `apt-get`, `systemctl`, `shutdown` und `docker compose` aus. Nutzung auf eigene Gefahr,
> bitte vorher die Abschnitte [Sicherheit](#sicherheit) und [Grenzen](#grenzen) lesen.

## Funktionen

| Bereich | Was es tut |
|---|---|
| **Sensoren** | CPU-Last und -Temperatur, GPU-Last (AMD `amdgpu`), NPU-Treiberstatus (AMD XDNA), RAM, Systemplatte, Uptime, IP-Adressen, Docker-Container (aktiv/gesamt) |
| **System-Updates** | Button „System Updates starten“ (`apt update` + `upgrade`), Button „Full-Upgrade starten“ (`full-upgrade`) |
| **Update-Hinweise** | Anzahl verfügbarer Updates, zusätzliche Pakete, die erst ein Full-Upgrade installiert (mit Paketliste und Entfernungen als Attribute), „Neustart erforderlich“ |
| **System-Update-Entity** | Update-Entity „Systempakete“ mit installierter Version (Ubuntu-Release, Kernel) und Anzahl offener Updates, Zusammenfassung nach Kategorie und „Installieren“-Button. Sensoren „Sicherheitsupdates“, „Kernel-Updates“ und „Sonstige Updates“ listen die Pakete mit alter und neuer Version als Attribut |
| **Update-Protokoll** | Sensor „Letztes Update“: Zeitpunkt, Ergebnis, Dauer, Zusammenfassung und die letzten 40 Zeilen der apt-Ausgabe |
| **Energie** | Buttons „Neustart“ und „Herunterfahren“ (mit Verzögerung, Standard 1 Minute) und „Abbrechen“; Sensor „Geplante Aktion“ inklusive Fehleranzeige |
| **Desktop-Schalter** | Schaltet GNOME (`gdm3`) per `graphical.target` ↔ `multi-user.target` um, dauerhaft und sofort (Headless-Betrieb) |
| **Docker-Updates** | Pro Docker-Compose-Dienst eine `update`-Entity. Diun meldet neue Images, Home Assistant zeigt „Update verfügbar“, „Installieren“ führt `docker compose pull` und `up -d --no-deps <dienst>` aus |
| **Verfügbarkeit** | Last-Will-Nachricht, automatischer Reconnect, Discovery wird nach einem Home-Assistant-Neustart erneut gesendet |

## Architektur

```
 ┌────────────────────┐  MQTT   ┌──────────────┐  MQTT   ┌──────────────────┐
 │ Diun (Container)   │ ──────► │ MQTT-Broker  │ ◄────── │ Home Assistant   │
 │ meldet neue Images │         │ (Mosquitto)  │ ──────► │ Entities, Buttons│
 └────────────────────┘         └──────▲───────┘         └──────────────────┘
                                       │ MQTT
                              ┌────────┴─────────┐
                              │ ha_host_monitor  │  läuft als root-systemd-Dienst
                              │ (dieses Script)  │  auf dem Linux-Host
                              └──────────────────┘
```

Das Script holt nichts bei Diun ab. Diun veröffentlicht seine Meldungen auf dem Broker, das Script
hört auf demselben Topic mit und ordnet sie den laufenden Compose-Containern zu.

## Voraussetzungen

- Ubuntu (getestet: 26.04 LTS), `systemd`, `apt`
- Python 3.10 oder neuer mit `python3-venv` (verwendet: 3.14)
- MQTT-Broker mit eingerichteter MQTT-Integration in Home Assistant
- Optional für Docker-Updates: Docker mit dem Compose-Plugin (`docker compose version` muss funktionieren)
  und [Diun](https://crazymax.dev/diun/) mit MQTT-Benachrichtigung

## Installation

```bash
# 1. Abhängigkeiten und Dateien
sudo apt install python3-venv
sudo mkdir -p /opt/ha-host-monitor
sudo install -m 644 ha_host_monitor.py /opt/ha-host-monitor/
sudo python3 -m venv /opt/ha-host-monitor/venv
sudo /opt/ha-host-monitor/venv/bin/pip install -r requirements.txt

# 2. Konfiguration (Zugangsdaten nur für root lesbar)
sudo install -m 600 examples/ha-host-monitor.env.example /etc/ha-host-monitor.env
sudo nano /etc/ha-host-monitor.env

# 3. Dienst
sudo install -m 644 examples/ha-host-monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ha-host-monitor
sudo journalctl -u ha-host-monitor -f      # erwartet: "Mit MQTT-Broker verbunden."
```

Nach einer Änderung am Script: Datei erneut mit `install` kopieren und
`sudo systemctl restart ha-host-monitor`.

Der Dienst hängt bewusst an `multi-user.target`. Würde er an `graphical.target` hängen, würde der
Wechsel in den Headless-Modus (`systemctl isolate multi-user.target`) ihn selbst beenden.

## Konfiguration

Alles läuft über Umgebungsvariablen (siehe [`examples/ha-host-monitor.env.example`](examples/ha-host-monitor.env.example)).

| Variable | Standard | Bedeutung |
|---|---|---|
| `MQTT_BROKER` | `homeassistant.local` | Adresse des MQTT-Brokers |
| `MQTT_PORT` | `1883` | Port |
| `MQTT_USER`, `MQTT_PASSWORD` | – | Zugangsdaten (empfohlen: eigener Benutzer) |
| `MQTT_CLIENT_ID` | `ha_host_monitor` | **Pro Host eindeutig**, sonst trennen sich Hosts gegenseitig |
| `NODE_ID` | `linux_host` | **Pro Host eindeutig.** Bestimmt Topics und `unique_id`s |
| `DEVICE_NAME` | `Linux Host` | Gerätename in Home Assistant (bestimmt auch die Entity-IDs) |
| `DEVICE_MODEL` | `Linux Server` | Modellangabe im Gerät |
| `DEVICE_MANUFACTURER` | `Linux` | Herstellerangabe im Gerät |
| `DM_SERVICE` | `gdm3` | Display-Manager-Dienst für den Desktop-Schalter |
| `PUBLISH_INTERVAL` | `10` | Sekunden zwischen den Sensor-Meldungen |
| `POWER_DELAY_MIN` | `1` | Minuten Verzögerung bei Neustart und Herunterfahren |
| `DIUN_TOPIC` | `docker/diun` | Topic, auf dem Diun meldet (`DIUN_NOTIF_MQTT_TOPIC`) |
| `DOCKER_PRUNE` | `false` | `true`: nach einem Docker-Update alte Images löschen |
| `STATE_DIRECTORY` | `/var/lib/ha-host-monitor` | Wird von systemd (`StateDirectory=`) gesetzt |

## Entities in Home Assistant

Die Entity-IDs entstehen aus `DEVICE_NAME` und dem Entity-Namen, zum Beispiel
`button.linux_host_neustart_in_1_min`. Die Sensoren werden nach dem Start automatisch angelegt.

| Typ | Name |
|---|---|
| Sensor | CPU Auslastung, CPU Temperatur, GPU Auslastung (AMD), NPU Treiber (AMD XDNA), RAM Auslastung, Systemplatte belegt, Uptime, IP Adressen, Docker Container aktiv / gesamt |
| Sensor | Sicherheitsupdates, Kernel-Updates, Sonstige Updates (Attribut `packages` mit Versionen) |
| Sensor | Verfügbare Updates, Zusätzlich mit Full-Upgrade, Update Status, Letztes Update, Docker Image-Updates ausstehend, Geplante Aktion |
| Binärsensor | Neustart erforderlich |
| Schalter | GNOME Desktop |
| Button | System Updates starten, Full-Upgrade starten, Neustart (in 1 Min), Herunterfahren (in 1 Min), Neustart/Herunterfahren abbrechen |
| Update | Systempakete (apt) |
| Update | Docker `<dienst>` (eine pro Compose-Dienst) |

<img width="331" height="640" alt="grafik" src="https://github.com/user-attachments/assets/4c3cc3ec-2391-41a1-b8f4-1930ef2abbef" />

<img width="331" height="796" alt="grafik" src="https://github.com/user-attachments/assets/49c7b095-f894-4a46-a9ba-1450f8dd1e25" />

<img width="334" height="101" alt="grafik" src="https://github.com/user-attachments/assets/7ba50692-51ef-4a59-b6e7-3995cef6f6fc" />


**Systempakete** zeigt „Update verfügbar“, sobald `apt` Updates bereithält. Die Kategorien stammen aus der
apt-Simulation: *Sicherheit* (Paket kommt aus einem `-security`-Repository, ohne Kernel), *Kernel* (`linux-image-*`,
`linux-headers-*`, `linux-generic` …, mit Hinweis `[Sicherheit]`) und *Sonstige*. „Installieren“ startet das normale
Upgrade; bringt nur noch ein Full-Upgrade etwas, startet es dieses. Die Liste wird alle 30 Minuten aktualisiert
und zeigt je Kategorie höchstens 40 Pakete.

<img width="464" height="243" alt="grafik" src="https://github.com/user-attachments/assets/32fbf370-4c69-492d-9aa7-7e09548d9f23" />


**Update Status** hat die Werte `idle`, `running`, `running_full`, `done`, `failed`,
`done_full_upgrade_available` und `done_reboot_required`.
**Geplante Aktion** zeigt `keine`, `Neustart`, `Herunterfahren` oder eine Fehlermeldung, wenn systemd
den Neustart ablehnt (zum Beispiel wegen einer aktiven Inhibitor-Sperre).

## Docker-Updates mit Diun

<img width="464" height="243" alt="grafik" src="https://github.com/user-attachments/assets/0759f1cc-430e-4291-86cb-37a030c761f5" />


1. Diun zum Compose-Projekt hinzufügen, siehe [`examples/docker-compose.diun.yml`](examples/docker-compose.diun.yml).
2. `DIUN_NOTIF_MQTT_TOPIC` muss zu `DIUN_TOPIC` des Scripts passen. Beide müssen denselben Broker nutzen.
3. Das Script legt für jeden laufenden Compose-Dienst eine Update-Entity an. Meldet Diun ein neues
   Image, wechselt sie auf „Update verfügbar“. „Installieren“ aktualisiert genau diesen Dienst.

Die Anzeige zeigt Image-Tag, Baudatum und gekürzten Digest (`latest · 21.11.2026 (cb79972)`).
Als Link „Versionshinweise lesen“ dient das Quell-Repository aus dem Image-Label
`org.opencontainers.image.source` (bei GitHub die Releases-Seite), sonst der Link von Diun.
Die MQTT-Update-Entity kennt nur einen kurzen Infotext (höchstens 255 Zeichen) und einen Link, keine
ausführlichen Versionshinweise und keinen Backup-Schalter.

Gut zu wissen:

- **Nur Compose-Container.** Das Script liest Projekt, Compose-Datei und Dienstnamen aus den
  Compose-Labels. Container, die anders gestartet wurden, bekommen keine Update-Entity.
- **Nur Änderungen am selben Tag.** Diun meldet, wenn sich der Digest eines Tags ändert (`latest`,
  `main`, `stable`, `release`). Bei fest angepinnten Versionen (`v1.2.3`) gibt es keine Meldung. Dort
  musst du den Tag in der Compose-Datei selbst anheben.
- **Der erste Lauf meldet nichts.** Beim ersten Durchlauf registriert Diun alle Images als „neu“.
  Das Script wertet nur die Meldung `update` aus. Bereits veraltete Images musst du einmal von Hand
  aktualisieren.
- **Meldungen kommen nur einmal.** Läuft das Script oder die Verbindung gerade nicht, geht die
  Meldung verloren. Ein häufiger Grund für „Aktuell“ trotz vorhandenem Update.
- **Entfernte Container** verschwinden nach etwa zehn Minuten (zwei Abgleiche) automatisch aus
  Home Assistant.
- **Zeitplan:** `DIUN_WATCH_SCHEDULE=0 */6 * * *` heißt „um 0, 6, 12 und 18 Uhr“.

## Sicherheit

- Das Script läuft als `root`. Installiere es in ein Verzeichnis, das nur `root` ändern darf
  (zum Beispiel `/opt/ha-host-monitor`). Lege es nicht in ein Verzeichnis, das dein normaler Benutzer
  beschreiben kann und von dem aus der Dienst startet.
- Wer auf `system/<NODE_ID>/cmd/#` und `<DIUN_TOPIC>` schreiben darf, kann Updates, Neustarts und
  Docker-Installationen auslösen. Nutze einen eigenen MQTT-Benutzer pro Gerät und beschränke die Rechte
  per ACL.
- Zugangsdaten gehören in `/etc/ha-host-monitor.env` (`chmod 600`), nie in das Repository.
- Schalte in den Dashboards für Neustart, Herunterfahren und Full-Upgrade eine Bestätigung ein, siehe
  [`docs/home-assistant-examples.md`](docs/home-assistant-examples.md).
- Retained Befehle werden ignoriert, damit nach einem Reconnect nichts versehentlich ausgelöst wird.

## Grenzen

- **Nur apt-basierte Systeme.** Die Update-Funktionen nutzen `apt-get`.
- **GPU- und NPU-Sensoren** lesen AMD-spezifische Quellen (`amdgpu`-sysfs, `/dev/accel`, Modul
  `amdxdna`). Auf anderer Hardware liefern sie keinen Wert.
- **Der NPU-Sensor** zeigt nur, ob Treiber oder Modul vorhanden sind, keine Auslastung.
- **Neustart und Herunterfahren** nutzen `shutdown +N`. Hält ein Programm eine blockierende
  Inhibitor-Sperre (prüfbar mit `systemd-inhibit --list`), lehnt systemd den Befehl ab.
  Der Sensor „Geplante Aktion“ zeigt das dann an.
- **Während eines laufenden Updates** werden Neustart und Herunterfahren abgelehnt. Andere
  Paketvorgänge außerhalb des Scripts erkennt es nicht.
- **Der Desktop-Schalter beendet die laufende GNOME-Sitzung.** Nicht gespeicherte Arbeit geht verloren.
- **Speicher der Grafik** wird von `docker stats` und Container-Limits nicht erfasst. Bei einer iGPU
  mit gemeinsamem Arbeitsspeicher kann ein geladenes Modell mehrere GB belegen.
- **Mehrere Hosts:** Setze für jeden Host eigene Werte für `NODE_ID` und `MQTT_CLIENT_ID`.

## Fehlersuche

```bash
sudo journalctl -u ha-host-monitor -n 50            # Log des Dienstes
sudo systemctl status ha-host-monitor
```

| Problem | Ursache und Lösung |
|---|---|
| `ensurepip is not available` | `sudo apt install python3-venv`, venv neu anlegen |
| Verbindung abgelehnt | Benutzer oder Passwort falsch, oder der Benutzer darf nicht auf `system/#` und `homeassistant/#` schreiben |
| Gerät erscheint nicht in Home Assistant | Prüfen, ob Discovery-Nachrichten auf `homeassistant/#` ankommen und die MQTT-Integration eingerichtet ist |
| Diun startet nicht, `field not found, node: watch` | Ungültige Umgebungsvariable, zum Beispiel `DIUN_PROVIDERS_DOCKER_WATCH`. Richtig ist `DIUN_PROVIDERS_DOCKER_WATCHBYDEFAULT=true` |
| Alle Docker-Updates stehen auf „Aktuell“ | Diun läuft nicht oder meldet an einen anderen Broker oder ein anderes Topic. `docker logs diun` prüfen |
| Neustart wird nicht eingeplant | Sensor „Geplante Aktion“ zeigt den Grund. `systemd-inhibit --list` zeigt, wer blockiert |
| Entity eines entfernten Containers bleibt | Container existiert noch (`docker ps -a`), oder die Entity muss in Home Assistant unter Entitäten gelöscht werden |

## Anpassen

Das Script ist bewusst eine einzige Datei ohne Framework. Sensoren stehen in der Liste `SENSORS`,
Buttons und Schalter in `publish_discovery`, die Befehle in `on_message`. Bevor du eigene
Abonnements ergänzt: MQTT-Platzhalter `+` und `#` müssen eine ganze Topic-Ebene ausmachen.

## Tests

Die Tests brauchen weder MQTT-Broker noch Docker oder Home Assistant, nur Python 3.9+ (Standardbibliothek):

```bash
python3 -m unittest discover -s tests -v
```

Sie decken Update-Ablauf (apt), Neustart/Herunterfahren, Docker-/Diun-Brücke, Befehlsverarbeitung,
Discovery und die Gültigkeit der MQTT-Abonnements ab. Neue Funktionen bitte mit einem Test ergänzen.

## Lizenz

[MIT](LICENSE)
