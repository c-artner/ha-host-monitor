#!/usr/bin/env python3
"""
Linux-Host (Ubuntu) -> Home Assistant ueber MQTT (Auto-Discovery)

- Sendet Systemwerte (CPU, GPU, NPU, RAM, Disk, Docker, IPs, Updates ...)
- Button 1: apt update + upgrade (haelt Pakete mit neuen Abhaengigkeiten zurueck)
- Button 2: apt update + full-upgrade (installiert/entfernt Abhaengigkeiten)
- Status: meldet, wenn ein Full-Upgrade zusaetzliche Pakete bringen wuerde
- Schalter: GNOME-Desktop an/aus (graphical.target <-> multi-user.target)
- Buttons: Neustart / Herunterfahren (mit Verzoegerung) und Abbrechen
- Update-Entity "Systempakete" und Sensoren: Sicherheits-/Kernel-/sonstige Updates mit Versionen
- Sensor "Letztes Update": Zeitpunkt, Ergebnis, Dauer, Paketzahl und apt-Ausgabe
- Diun-Bruecke: liest Diun-Meldungen (MQTT), ordnet sie Compose-Containern zu und
  legt pro Service eine HA-Update-Entity an; "Installieren" fuehrt
  'docker compose pull' + 'up -d --no-deps <service>' aus

Voraussetzungen: paho-mqtt >= 2.0, psutil, optional docker
Laeuft als systemd-Dienst unter root (kein sudo noetig).
Konfiguration ueber Umgebungsvariablen (siehe unten).
"""
import datetime
import glob
import json
import logging
import os
import platform
import re
import signal
import socket
import subprocess
import threading
import time

import paho.mqtt.client as mqtt
import psutil

try:
    import docker
except ImportError:
    docker = None

# --------------------------------------------------------------------------
# Konfiguration
# --------------------------------------------------------------------------
MQTT_BROKER = os.environ.get("MQTT_BROKER", "homeassistant.local")  # Adresse des MQTT-Brokers
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ.get("MQTT_USER")
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD")
MQTT_CLIENT_ID = os.environ.get("MQTT_CLIENT_ID", "ha_host_monitor")  # pro Host eindeutig

NODE_ID = os.environ.get("NODE_ID", "linux_host")  # pro Host eindeutig (Topics, unique_ids)
DEVICE_NAME = os.environ.get("DEVICE_NAME", "Linux Host")
DEVICE_MODEL = os.environ.get("DEVICE_MODEL", "Linux Server")
DEVICE_MANUFACTURER = os.environ.get("DEVICE_MANUFACTURER", "Linux")

DISCOVERY_PREFIX = "homeassistant"
DM_SERVICE = os.environ.get("DM_SERVICE", "gdm3")  # Display-Manager-Dienst
PUBLISH_INTERVAL = int(os.environ.get("PUBLISH_INTERVAL", "10"))
UPDATE_CHECK_INTERVAL = 1800  # Sekunden zwischen Zaehlungen verfuegbarer Updates

DIUN_TOPIC = os.environ.get("DIUN_TOPIC", "docker/diun")  # muss zu DIUN_NOTIF_MQTT_TOPIC passen
DOCKER_SYNC_INTERVAL = 300  # Sekunden zwischen Container-Abgleichen
DOCKER_PRUNE = os.environ.get("DOCKER_PRUNE", "false").lower() == "true"  # alte Images nach Update loeschen
STATE_DIR = os.environ.get("STATE_DIRECTORY", "/var/lib/ha-host-monitor")  # von systemd (StateDirectory=)
POWER_DELAY_MIN = int(os.environ.get("POWER_DELAY_MIN", "1"))  # Minuten bis Neustart/Herunterfahren
MAX_LISTED = 40  # Pakete pro Kategorie, die als Attribut in HA sichtbar sind
LOG_LINES = 40  # Zeilen der apt-Ausgabe, die in HA sichtbar bleiben
SHUTDOWN_SCHEDULE_FILE = "/run/systemd/shutdown/scheduled"  # von systemd bei 'shutdown +N' angelegt

STATE_TOPIC = f"system/{NODE_ID}/status"
AVAIL_TOPIC = f"system/{NODE_ID}/availability"
GUI_STATE_TOPIC = f"system/{NODE_ID}/gui_state"
UPDATE_STATE_TOPIC = f"system/{NODE_ID}/update_state"
CMD_GUI_TOPIC = f"system/{NODE_ID}/cmd/gui"
CMD_UPDATE_TOPIC = f"system/{NODE_ID}/cmd/update"
CMD_FULL_UPDATE_TOPIC = f"system/{NODE_ID}/cmd/full_update"
CMD_REBOOT_TOPIC = f"system/{NODE_ID}/cmd/reboot"
CMD_SHUTDOWN_TOPIC = f"system/{NODE_ID}/cmd/shutdown"
CMD_POWER_CANCEL_TOPIC = f"system/{NODE_ID}/cmd/power_cancel"
POWER_STATE_TOPIC = f"system/{NODE_ID}/power_state"
LAST_UPDATE_TOPIC = f"system/{NODE_ID}/last_update"
UPDATES_TOPIC = f"system/{NODE_ID}/updates"  # Updates nach Kategorie (JSON)
SYSTEM_UPDATE_STATE_TOPIC = f"system/{NODE_ID}/system_update/state"  # HA-Update-Entity
CMD_SYSTEM_INSTALL_TOPIC = f"system/{NODE_ID}/cmd/system_install"
HA_STATUS_TOPIC = f"{DISCOVERY_PREFIX}/status"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ha-host-monitor")

stop_event = threading.Event()
_update_lock = threading.Lock()
_gui_lock = threading.Lock()
_update_status = "idle"
_last_update = {}  # Ergebnis des letzten System-Updates (wird in STATE_DIR gespeichert)
_power_error = ""  # '' | 'error_blocked' | 'error' - letzter fehlgeschlagener Neustart/Shutdown-Versuch
_docker_client = None
_upd_cache = {"ts": 0.0, "count": None, "groups": {}, "extra": [], "extra_detail": [], "remove": []}
_last_system_payload = ""  # zuletzt gemeldeter Stand der System-Update-Entity

_ent_lock = threading.RLock()
_docker_update_lock = threading.Lock()
_docker_entities = {}  # key -> Infos zu Compose-Service/Image
_pending = {}  # key -> ausstehendes Image-Update laut Diun (wird in STATE_DIR gespeichert)
_installing = set()
_published_keys = set()  # Container-Entities, die laut Broker (retained Discovery) bereits in HA existieren
_missing = {}  # key -> Anzahl aufeinanderfolgender Abgleiche, in denen der Container fehlte


# --------------------------------------------------------------------------
# Hilfsfunktionen
# --------------------------------------------------------------------------
def run(cmd, timeout=60, env=None):
    """Fuehrt einen Befehl aus, loggt Fehler, wirft keine Exception."""
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.error("%s: %s", " ".join(cmd), exc)
        return None
    if res.returncode != 0:
        log.error("%s fehlgeschlagen (rc=%s): %s", " ".join(cmd), res.returncode, res.stderr.strip()[-500:])
    return res


def get_ip_string():
    """IPv4-Adressen der physischen Schnittstellen (ohne lo, Docker, veth ...)."""
    skip = ("lo", "docker", "br-", "veth", "virbr")
    ips = []
    for iface, addrs in psutil.net_if_addrs().items():
        if iface.startswith(skip):
            continue
        for addr in addrs:
            if addr.family == socket.AF_INET:
                ips.append(f"{iface}: {addr.address}")
    return " | ".join(ips) if ips else "unbekannt"


def get_gpu_usage():
    """GPU-Auslastung einer AMD-GPU (amdgpu sysfs). card-Index kann variieren."""
    for path in sorted(glob.glob("/sys/class/drm/card*/device/gpu_busy_percent")):
        try:
            with open(path) as f:
                return float(f.read().strip())
        except (OSError, ValueError):
            continue
    return None


def get_cpu_temp():
    """CPU-Temperatur (k10temp, Tctl)."""
    try:
        temps = psutil.sensors_temperatures().get("k10temp", [])
        for t in temps:
            if t.label in ("Tctl", "Tdie") or not t.label:
                return round(t.current, 1)
        if temps:
            return round(temps[0].current, 1)
    except Exception:
        pass
    return None


def get_npu_status():
    """
    Treiberstatus der AMD XDNA NPU. Der Treiber (amdxdna) liefert keine
    einfache Last in sysfs - hier wird nur geprueft, ob Device/Modul da ist.
    """
    if os.path.exists("/dev/accel/accel0"):
        return "Treiber aktiv"
    try:
        with open("/proc/modules") as f:
            if any(line.startswith("amdxdna ") for line in f):
                return "Modul geladen"
    except OSError:
        pass
    return "Nicht verfuegbar"


def get_docker_status():
    """(laufend, gesamt) oder (None, None). Client wird bei Fehlern neu aufgebaut."""
    global _docker_client
    if docker is None:
        return None, None
    try:
        if _docker_client is None:
            _docker_client = docker.from_env()
        containers = _docker_client.containers.list(all=True)
        running = sum(1 for c in containers if c.status == "running")
        return running, len(containers)
    except Exception:
        _docker_client = None
        return None, None


def get_uptime_hours():
    return round((time.time() - psutil.boot_time()) / 3600, 1)


def reboot_required():
    return os.path.exists("/var/run/reboot-required")


def get_power_state():
    """'reboot' / 'poweroff' (von systemd eingeplant), 'error_blocked' / 'error' (Versuch fehlgeschlagen) oder 'none'."""
    state = _systemd_power_state()
    return state if state != "none" else (_power_error or "none")


def _systemd_power_state():
    """'reboot' / 'poweroff', wenn systemd gerade einen Neustart/Shutdown eingeplant hat, sonst 'none'."""
    try:
        with open(SHUTDOWN_SCHEDULE_FILE) as f:
            for line in f:
                if line.startswith("MODE="):
                    mode = line.strip().split("=", 1)[1]
                    return mode if mode in ("reboot", "poweroff") else "poweroff"
    except OSError:
        pass
    return "none"


def get_gui_state():
    try:
        res = subprocess.run(["systemctl", "is-active", "--quiet", DM_SERVICE], timeout=10)
        return "ON" if res.returncode == 0 else "OFF"
    except (OSError, subprocess.TimeoutExpired):
        return "OFF"


_INST_RE = re.compile(r"^Inst (\S+)(?: \[([^\]]+)\])? \((\S+)(?: (.*?))?(?: \[[^\]]*\])?\)")
_KERNEL_RE = re.compile(
    r"^linux-(?:(?:image|headers|modules|modules-extra|tools|buildinfo|cloud-tools|source)-|generic|lowlatency|oem|virtual)")


def _simulate(subcmd):
    """Simuliert apt-get <subcmd>; liefert (Inst-Pakete als Dicts, Remv-Paketnamen) oder None."""
    res = run(["apt-get", "-s", subcmd], timeout=120)
    if not res or res.returncode != 0:
        return None
    inst, remv = [], []
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        if parts[0] == "Inst":
            m = _INST_RE.match(line)
            inst.append({"name": parts[1], "old": (m.group(2) or "") if m else "",
                         "new": m.group(3) if m else "", "security": bool(m and "-security" in (m.group(4) or ""))})
        elif parts[0] == "Remv":
            remv.append(parts[1])
    return inst, remv


def describe_package(pkg):
    """'gdm3: 50.1-0ubuntu0.1 -> 50.3-0ubuntu0.2' (bzw. '(neu)' bei neu installierten Paketen)."""
    if not pkg["old"]:
        return f"{pkg['name']} (neu)"
    return f"{pkg['name']}: {pkg['old']} → {pkg['new']}"


def group_updates(pkgs):
    """Ordnet Pakete einer Kategorie zu: Kernel, Sicherheit (ohne Kernel) oder Sonstige."""
    groups = {"security": [], "kernel": [], "other": []}
    for pkg in pkgs:
        if _KERNEL_RE.match(pkg["name"]):
            groups["kernel"].append(describe_package(pkg) + (" [Sicherheit]" if pkg["security"] else ""))
        elif pkg["security"]:
            groups["security"].append(describe_package(pkg))
        else:
            groups["other"].append(describe_package(pkg))
    return {k: sorted(v) for k, v in groups.items()}


def get_update_info():
    """
    Gecachte Update-Infos (nur Simulation, aendert nichts):
    - count:  Pakete, die ein normales 'upgrade' installiert
    - groups: diese Pakete nach Kategorie (security / kernel / other) mit Versionen
    - extra:  zusaetzliche Pakete, die erst 'full-upgrade' installiert
              (zurueckgehaltene Updates / neue Abhaengigkeiten, z.B. Kernel)
    - remove: Pakete, die 'full-upgrade' entfernen wuerde
    """
    if time.time() - _upd_cache["ts"] < UPDATE_CHECK_INTERVAL:
        return _upd_cache
    _upd_cache["ts"] = time.time()
    normal = _simulate("upgrade")
    full = _simulate("full-upgrade")
    if normal is not None:
        _upd_cache["count"] = len(normal[0])
        _upd_cache["groups"] = group_updates(normal[0])
    if normal is not None and full is not None:
        known = {p["name"] for p in normal[0]}
        extra = [p for p in full[0] if p["name"] not in known]
        _upd_cache["extra"] = sorted({p["name"] for p in extra})
        _upd_cache["extra_detail"] = sorted(describe_package(p) for p in extra)
        _upd_cache["remove"] = sorted(set(full[1]))
    return _upd_cache


def collect_state():
    running, total = get_docker_status()
    upd = get_update_info()
    return {
        "cpu_percent": psutil.cpu_percent(interval=None),
        "cpu_temp": get_cpu_temp(),
        "gpu_percent": get_gpu_usage(),
        "npu_status": get_npu_status(),
        "memory_percent": psutil.virtual_memory().percent,
        "disk_percent": psutil.disk_usage("/").percent,
        "uptime_hours": get_uptime_hours(),
        "docker_running": running,
        "docker_total": total,
        "ip_addresses": get_ip_string(),
        "updates_available": upd["count"],
        "full_upgrade_extra": len(upd["extra"]),
        "full_upgrade_extra_packages": upd["extra"][:50],
        "full_upgrade_removals": upd["remove"][:50],
        "reboot_required": "ON" if reboot_required() else "OFF",
        "docker_updates_pending": len(_pending),
        "docker_updates_pending_list": pending_services(),
    }


# --------------------------------------------------------------------------
# Befehle (laufen in eigenen Threads, damit der MQTT-Loop nie blockiert)
# --------------------------------------------------------------------------
def set_update_status(client, status):
    global _update_status
    _update_status = status
    client.publish(UPDATE_STATE_TOPIC, status, qos=1, retain=True)
    publish_system_update(client)  # 'in_progress' der Update-Entity aktualisieren


def _os_name():
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return platform.system()


def _capped(items):
    if len(items) <= MAX_LISTED:
        return list(items)
    return list(items[:MAX_LISTED]) + [f"... und {len(items) - MAX_LISTED} weitere"]


def publish_system_update(client, force=False):
    """Meldet verfuegbare System-Updates nach Kategorie (Sensoren + HA-Update-Entity). Nutzt nur den Cache."""
    global _last_system_payload
    if _upd_cache["count"] is None:
        return  # noch keine Simulation gelaufen
    groups = {k: _upd_cache["groups"].get(k, []) for k in ("security", "kernel", "other")}
    extra, remove, total = _upd_cache["extra_detail"], _upd_cache["remove"], _upd_cache["count"]
    listing = {
        "total": total, "security": len(groups["security"]), "kernel": len(groups["kernel"]),
        "other": len(groups["other"]), "full_upgrade_extra": len(extra), "removals": len(remove),
        "packages": {k: _capped(v) for k, v in groups.items()},
        "full_upgrade_packages": _capped(extra), "removal_packages": _capped(remove),
    }
    os_name = _os_name()
    installed = f"{os_name} · Kernel {platform.release()}"
    bits = ([f"{total} Updates"] if total else []) + ([f"{len(extra)} nur mit Full-Upgrade"] if extra else [])
    latest = f"{os_name} · {' + '.join(bits)}" if bits else installed
    summary = []
    if total:
        names = (("security", "Sicherheit"), ("kernel", "Kernel"), ("other", "Sonstige"))
        cats = ", ".join(f"{listing[k]} {label}" for k, label in names if listing[k])
        summary.append(f"{total} Updates" + (f": {cats}" if cats else ""))
    if extra:
        summary.append(f"Full-Upgrade bringt {len(extra)} weitere Pakete")
    if remove:
        summary.append(f"entfernt {len(remove)} Pakete")
    if reboot_required():
        summary.append("Neustart erforderlich")
    state = {
        "installed_version": installed, "latest_version": latest, "title": "Systempakete (apt)",
        "in_progress": _update_status in ("running", "running_full"),
        "release_summary": (". ".join(summary) or "System ist aktuell")[:255],
    }
    payload = json.dumps([listing, state], sort_keys=True)
    if payload == _last_system_payload and not force:
        return
    _last_system_payload = payload
    client.publish(UPDATES_TOPIC, json.dumps(listing), qos=1, retain=True)
    client.publish(SYSTEM_UPDATE_STATE_TOPIC, json.dumps(state), qos=1, retain=True)


def install_system_updates(client):
    """Install-Button der Update-Entity: 'upgrade'; 'full-upgrade', wenn nur dieses noch etwas bringt."""
    run_update(client, full=not _upd_cache["count"] and bool(_upd_cache["extra"]))


_SUMMARY_RE = re.compile(r"\d+ (?:upgraded|aktualisiert).*")


def _last_update_file():
    return os.path.join(STATE_DIR, "last_update.json")


def load_last_update():
    try:
        with open(_last_update_file()) as f:
            data = json.load(f)
        if isinstance(data, dict):
            _last_update.update(data)
    except (OSError, ValueError):
        pass


def save_last_update(client, record):
    _last_update.clear()
    _last_update.update(record)
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = _last_update_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_last_update, f)
        os.replace(tmp, _last_update_file())
    except OSError as exc:
        log.error("Konnte %s nicht speichern: %s", _last_update_file(), exc)
    publish_last_update(client)


def publish_last_update(client):
    if _last_update:
        client.publish(LAST_UPDATE_TOPIC, json.dumps(_last_update), qos=1, retain=True)


def run_update(client, full=False):
    """apt update + upgrade (full=False) bzw. full-upgrade (full=True)."""
    if not _update_lock.acquire(blocking=False):
        log.warning("Update laeuft bereits - Befehl ignoriert.")
        return
    started = time.time()
    mode = "full-upgrade" if full else "upgrade"
    tail, summary = [], ""
    try:
        set_update_status(client, "running_full" if full else "running")
        log.info("Starte System-Update (%s) ...", mode)
        env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
        apt = ["apt-get", "-y", "-o", "DPkg::Lock::Timeout=300", "-o", "Dpkg::Options::=--force-confold"]
        ok = True
        for step in (["update"], [mode]):
            res = run(apt + step, timeout=3600, env=env)
            tail.append(f"$ apt-get {' '.join(step)}")
            if not res:
                tail.append("Befehl konnte nicht ausgefuehrt werden oder Zeitlimit ueberschritten.")
                ok = False
                break
            out = (res.stdout or "") + (res.stderr or "")
            tail += [line.rstrip()[:200] for line in out.splitlines() if line.strip()]
            match = _SUMMARY_RE.search(res.stdout or "")
            if match and step[0] != "update":
                summary = match.group(0).strip()
            if res.returncode != 0:
                ok = False
                break
        _upd_cache["ts"] = 0.0  # Simulation neu erzwingen
        if not ok:
            status = "failed"
        else:
            extra = len(get_update_info()["extra"])  # nach dem Update neu berechnet
            if extra:
                status = "done_full_upgrade_available"
                log.info("%d Pakete wuerden erst ein Full-Upgrade installieren.", extra)
            elif reboot_required():
                status = "done_reboot_required"
            else:
                status = "done"
        save_last_update(client, {
            "time": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "mode": mode, "result": "ok" if ok else "failed",
            "duration_s": int(time.time() - started), "summary": summary,
            "log": "\n".join(tail[-LOG_LINES:]),
        })
        set_update_status(client, status)
        log.info("Update beendet: %s", status)
    except Exception:
        log.exception("Update-Fehler")
        set_update_status(client, "failed")
    finally:
        _update_lock.release()


def set_gui(client, enable):
    if not _gui_lock.acquire(blocking=False):
        log.warning("GUI-Umschaltung laeuft bereits - Befehl ignoriert.")
        return
    try:
        target = "graphical.target" if enable else "multi-user.target"
        log.info("Wechsle zu %s", target)
        run(["systemctl", "set-default", target])  # dauerhaft (Reboot-fest)
        run(["systemctl", "isolate", target])  # sofort
    finally:
        _gui_lock.release()
        client.publish(GUI_STATE_TOPIC, get_gui_state(), qos=1, retain=True)


def schedule_power(client, mode):
    """Plant Neustart ('reboot') oder Herunterfahren ('poweroff') in POWER_DELAY_MIN Minuten ein."""
    global _power_error
    if _update_lock.locked() or _docker_update_lock.locked():
        log.warning("Update laeuft - %s nicht eingeplant.", mode)
        _power_error = "error"
        client.publish(POWER_STATE_TOPIC, get_power_state(), qos=1, retain=True)
        return
    flag, text = ("-r", "Neustart") if mode == "reboot" else ("-P", "Herunterfahren")
    log.info("%s in %d Min eingeplant.", text, POWER_DELAY_MIN)
    res = run(["shutdown", flag, f"+{POWER_DELAY_MIN}", f"{text} ueber Home Assistant angefordert"])
    if not res or res.returncode != 0:
        err = ((res.stderr if res else "") or "").lower()
        _power_error = "error_blocked" if "inhibitor" in err else "error"
    else:
        _power_error = ""
    client.publish(POWER_STATE_TOPIC, get_power_state(), qos=1, retain=True)


def cancel_power(client):
    global _power_error
    log.info("Geplanten Neustart/Shutdown abbrechen.")
    _power_error = ""  # Fehleranzeige zuruecksetzen
    run(["shutdown", "-c"])
    client.publish(POWER_STATE_TOPIC, get_power_state(), qos=1, retain=True)


# --------------------------------------------------------------------------
# Home Assistant Discovery
# --------------------------------------------------------------------------
DEVICE = {"identifiers": [NODE_ID], "name": DEVICE_NAME, "manufacturer": DEVICE_MANUFACTURER, "model": DEVICE_MODEL}
COMMON = {"availability_topic": AVAIL_TOPIC, "device": DEVICE, "has_entity_name": True}

SENSORS = [
    dict(key="cpu_percent", name="CPU Auslastung", unit="%", icon="mdi:cpu-64-bit", state_class="measurement"),
    dict(key="cpu_temp", name="CPU Temperatur", unit="°C", device_class="temperature", state_class="measurement"),
    dict(key="gpu_percent", name="GPU Auslastung (AMD)", unit="%", icon="mdi:expansion-card", state_class="measurement"),
    dict(key="npu_status", name="NPU Treiber (AMD XDNA)", icon="mdi:chip"),
    dict(key="memory_percent", name="RAM Auslastung", unit="%", icon="mdi:memory", state_class="measurement"),
    dict(key="disk_percent", name="Systemplatte belegt", unit="%", icon="mdi:harddisk", state_class="measurement"),
    dict(key="uptime_hours", name="Uptime", unit="h", icon="mdi:clock-outline", state_class="measurement"),
    dict(key="docker_running", name="Docker Container aktiv", icon="mdi:docker", state_class="measurement"),
    dict(key="docker_total", name="Docker Container gesamt", icon="mdi:docker", state_class="measurement"),
    dict(key="updates_available", name="Verfuegbare Updates", icon="mdi:package-up", state_class="measurement"),
    dict(key="full_upgrade_extra", name="Zusaetzlich mit Full-Upgrade", icon="mdi:package-variant-plus",
         state_class="measurement",
         attr_template="{{ {'packages': value_json.full_upgrade_extra_packages, "
                       "'removals': value_json.full_upgrade_removals} | tojson }}"),
    dict(key="updates_security", name="Sicherheitsupdates", icon="mdi:shield-alert", state_class="measurement",
         state_topic=UPDATES_TOPIC, value_template="{{ value_json.security }}",
         attr_template="{{ {'packages': value_json.packages.security} | tojson }}"),
    dict(key="updates_kernel", name="Kernel-Updates", icon="mdi:linux", state_class="measurement",
         state_topic=UPDATES_TOPIC, value_template="{{ value_json.kernel }}",
         attr_template="{{ {'packages': value_json.packages.kernel} | tojson }}"),
    dict(key="updates_other", name="Sonstige Updates", icon="mdi:package-variant", state_class="measurement",
         state_topic=UPDATES_TOPIC, value_template="{{ value_json.other }}",
         attr_template="{{ {'packages': value_json.packages.other} | tojson }}"),
    dict(key="docker_updates_pending", name="Docker Image-Updates ausstehend", icon="mdi:docker",
         state_class="measurement",
         attr_template="{{ {'services': value_json.docker_updates_pending_list} | tojson }}"),
    dict(key="ip_addresses", name="IP Adressen", icon="mdi:ip-network", entity_category="diagnostic"),
    dict(key="update_status", name="Update Status", icon="mdi:update", state_topic=UPDATE_STATE_TOPIC),
    dict(key="last_update", name="Letztes Update", icon="mdi:history", device_class="timestamp",
         state_topic=LAST_UPDATE_TOPIC, value_template="{{ value_json.time }}", attr_topic=LAST_UPDATE_TOPIC),
    dict(key="power_state", name="Geplante Aktion", icon="mdi:power", state_topic=POWER_STATE_TOPIC,
         value_template="{{ {'none': 'keine', 'reboot': 'Neustart', 'poweroff': 'Herunterfahren', "
                        "'error_blocked': 'Fehler: durch Sperre blockiert', "
                        "'error': 'Fehler: nicht eingeplant'}.get(value, value) }}"),
]


def publish_discovery(client):
    for s in SENSORS:
        payload = {"name": s["name"], "unique_id": f"{NODE_ID}_{s['key']}", **COMMON}
        if "state_topic" in s:
            payload["state_topic"] = s["state_topic"]
        else:
            payload["state_topic"] = STATE_TOPIC
            payload["value_template"] = "{{ value_json." + s["key"] + " }}"
        if "value_template" in s:
            payload["value_template"] = s["value_template"]
        if "attr_topic" in s:  # ganzes JSON-Objekt als Attribute
            payload["json_attributes_topic"] = s["attr_topic"]
        if "attr_template" in s:  # Listen als Entity-Attribute
            payload["json_attributes_topic"] = s.get("state_topic", STATE_TOPIC)
            payload["json_attributes_template"] = s["attr_template"]
        for src, dst in (("unit", "unit_of_measurement"), ("device_class", "device_class"),
                         ("state_class", "state_class"), ("icon", "icon"),
                         ("entity_category", "entity_category")):
            if src in s:
                payload[dst] = s[src]
        client.publish(f"{DISCOVERY_PREFIX}/sensor/{NODE_ID}_{s['key']}/config", json.dumps(payload), qos=1, retain=True)

    reboot = {
        "name": "Neustart erforderlich", "unique_id": f"{NODE_ID}_reboot_required",
        "state_topic": STATE_TOPIC, "value_template": "{{ value_json.reboot_required }}",
        "payload_on": "ON", "payload_off": "OFF", "icon": "mdi:restart-alert", **COMMON,
    }
    client.publish(f"{DISCOVERY_PREFIX}/binary_sensor/{NODE_ID}_reboot_required/config", json.dumps(reboot), qos=1, retain=True)

    switch = {
        "name": "GNOME Desktop", "unique_id": f"{NODE_ID}_gui_switch",
        "command_topic": CMD_GUI_TOPIC, "state_topic": GUI_STATE_TOPIC,
        "payload_on": "ON", "payload_off": "OFF", "icon": "mdi:monitor-dashboard", **COMMON,
    }
    client.publish(f"{DISCOVERY_PREFIX}/switch/{NODE_ID}_gui_switch/config", json.dumps(switch), qos=1, retain=True)

    button = {
        "name": "System Updates starten", "unique_id": f"{NODE_ID}_update_button",
        "command_topic": CMD_UPDATE_TOPIC, "payload_press": "PRESS", "icon": "mdi:system-update", **COMMON,
    }
    client.publish(f"{DISCOVERY_PREFIX}/button/{NODE_ID}_update_button/config", json.dumps(button), qos=1, retain=True)

    full_button = {
        "name": "Full-Upgrade starten", "unique_id": f"{NODE_ID}_full_update_button",
        "command_topic": CMD_FULL_UPDATE_TOPIC, "payload_press": "PRESS", "icon": "mdi:package-up", **COMMON,
    }
    client.publish(f"{DISCOVERY_PREFIX}/button/{NODE_ID}_full_update_button/config", json.dumps(full_button), qos=1, retain=True)

    for key, name, topic, icon, dev_class in (
        ("reboot_button", f"Neustart (in {POWER_DELAY_MIN} Min)", CMD_REBOOT_TOPIC, "mdi:restart", "restart"),
        ("shutdown_button", f"Herunterfahren (in {POWER_DELAY_MIN} Min)", CMD_SHUTDOWN_TOPIC, "mdi:power", None),
        ("power_cancel_button", "Neustart/Herunterfahren abbrechen", CMD_POWER_CANCEL_TOPIC, "mdi:cancel", None),
    ):
        power_button = {
            "name": name, "unique_id": f"{NODE_ID}_{key}",
            "command_topic": topic, "payload_press": "PRESS", "icon": icon, **COMMON,
        }
        if dev_class:
            power_button["device_class"] = dev_class
        client.publish(f"{DISCOVERY_PREFIX}/button/{NODE_ID}_{key}/config", json.dumps(power_button), qos=1, retain=True)

    system_update = {
        "name": "Systempakete", "unique_id": f"{NODE_ID}_system_update",
        "state_topic": SYSTEM_UPDATE_STATE_TOPIC, "command_topic": CMD_SYSTEM_INSTALL_TOPIC,
        "payload_install": "INSTALL", "json_attributes_topic": UPDATES_TOPIC, "icon": "mdi:ubuntu", **COMMON,
    }
    client.publish(f"{DISCOVERY_PREFIX}/update/{NODE_ID}_system_update/config", json.dumps(system_update), qos=1, retain=True)

    # Update-Entities der Docker-Container (Discovery + Status erneut senden)
    sync_docker_entities(client, republish=True)


def publish_online_and_states(client):
    client.publish(AVAIL_TOPIC, "online", qos=1, retain=True)
    client.publish(GUI_STATE_TOPIC, get_gui_state(), qos=1, retain=True)
    client.publish(UPDATE_STATE_TOPIC, _update_status, qos=1, retain=True)
    client.publish(POWER_STATE_TOPIC, get_power_state(), qos=1, retain=True)
    publish_last_update(client)
    publish_system_update(client, force=True)


# --------------------------------------------------------------------------
# Docker-Container-Updates: Diun -> MQTT -> Home Assistant "update"-Entities
# --------------------------------------------------------------------------
DOCKER_PREFIX = f"system/{NODE_ID}/docker"


def norm_image(ref):
    """Vereinheitlicht Image-Referenzen, z.B. 'docker.io/library/nginx' -> 'nginx:latest'."""
    ref = (ref or "").strip().split("@")[0]
    name, tag = ref, "latest"
    if ":" in ref.rsplit("/", 1)[-1]:
        name, tag = ref.rsplit(":", 1)
    for prefix in ("docker.io/", "index.docker.io/", "registry-1.docker.io/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    if name.startswith("library/"):
        name = name[len("library/"):]
    return f"{name}:{tag}"


def slug(text):
    return re.sub(r"[^a-z0-9_]+", "_", text.lower()).strip("_")


def short_digest(digest):
    return (digest or "").split(":")[-1][:12]


def fmt_date(iso, with_time=False):
    """'2026-12-02T14:05:33.1Z' (UTC) -> '02.12.2026' bzw. '02.12.2026 15:05' (Ortszeit); '' bei ungueltiger Eingabe."""
    try:
        dt = datetime.datetime.strptime((iso or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return ""
    dt = dt.replace(tzinfo=datetime.timezone.utc).astimezone()
    return dt.strftime("%d.%m.%Y %H:%M" if with_time else "%d.%m.%Y")


def version_label(tag, created, digest):
    """Lesbare Versionsangabe, z.B. 'latest · 21.11.2026 (cb79972)'."""
    label = " · ".join(p for p in (tag, fmt_date(created)) if p)
    short = short_digest(digest)[:7]
    return f"{label} ({short})" if short else label


def _pending_file():
    return os.path.join(STATE_DIR, "docker_pending.json")


def load_pending():
    try:
        with open(_pending_file()) as f:
            data = json.load(f)
        if isinstance(data, dict):
            _pending.update(data)
    except (OSError, ValueError):
        pass


def save_pending():
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        tmp = _pending_file() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(_pending, f)
        os.replace(tmp, _pending_file())
    except OSError as exc:
        log.error("Konnte %s nicht speichern: %s", _pending_file(), exc)


def pending_services():
    with _ent_lock:
        return sorted(_docker_entities[k]["service"] if k in _docker_entities else k for k in _pending)


def publish_container_discovery(client, key):
    with _ent_lock:
        ent = _docker_entities.get(key)
    if not ent:
        return
    payload = {
        "name": f"Docker {ent['service']}", "unique_id": f"{NODE_ID}_dkr_{key}",
        "state_topic": f"{DOCKER_PREFIX}/{key}/state",
        "command_topic": f"{DOCKER_PREFIX}/{key}/install", "payload_install": "INSTALL",
        "icon": "mdi:docker", **COMMON,
    }
    client.publish(f"{DISCOVERY_PREFIX}/update/{NODE_ID}_dkr_{key}/config", json.dumps(payload), qos=1, retain=True)
    with _ent_lock:
        _published_keys.add(key)  # merken, damit die Entity spaeter wieder entfernt werden kann


def publish_container_state(client, key):
    with _ent_lock:
        ent = _docker_entities.get(key)
        pend = _pending.get(key)
    if not ent:
        return
    if pend:
        latest = version_label(ent["tag"], pend.get("created"), pend.get("digest") or pend.get("latest"))
        summary = [f"Neues Image vom {fmt_date(pend.get('created'), True)}" if fmt_date(pend.get("created"))
                   else "Neues Image verfuegbar"]
    else:
        latest = ent["installed"]
        summary = [f"Image vom {fmt_date(ent.get('created'))}"] if fmt_date(ent.get("created")) else []
    if ent.get("version"):
        summary.append(f"installierte App-Version: {ent['version']}")
    payload = {
        "installed_version": ent["installed"], "latest_version": latest,
        "title": ent["service"], "in_progress": key in _installing,
    }
    if summary:
        payload["release_summary"] = ". ".join(summary)[:255]
    release_url = ent.get("release_url") or (pend or {}).get("hub_link")
    if release_url:
        payload["release_url"] = release_url
    client.publish(f"{DOCKER_PREFIX}/{key}/state", json.dumps(payload), qos=1, retain=True)


def remove_container_entity(client, key):
    """Entfernt die Update-Entity eines nicht mehr vorhandenen Containers aus HA."""
    log.info("Container %s existiert nicht mehr - entferne Entity aus Home Assistant.", key)
    client.publish(f"{DISCOVERY_PREFIX}/update/{NODE_ID}_dkr_{key}/config", None, qos=1, retain=True)
    client.publish(f"{DOCKER_PREFIX}/{key}/state", None, qos=1, retain=True)
    with _ent_lock:
        _pending.pop(key, None)
        _published_keys.discard(key)
        _missing.pop(key, None)
    save_pending()


def sync_docker_entities(client, republish=False):
    """Liest die laufenden Compose-Container und legt pro Service eine Update-Entity an."""
    global _docker_client
    if docker is None:
        return
    try:
        if _docker_client is None:
            _docker_client = docker.from_env()
        containers = _docker_client.containers.list(all=True)
    except Exception as exc:
        _docker_client = None
        log.warning("Docker nicht erreichbar: %s", exc)
        if republish:  # bekannte Entities trotzdem neu melden (z.B. nach HA-Neustart)
            with _ent_lock:
                keys = list(_docker_entities)
            for key in keys:
                publish_container_discovery(client, key)
                publish_container_state(client, key)
        return

    found = {}
    for c in containers:
        lb = c.labels or {}
        project = lb.get("com.docker.compose.project")
        service = lb.get("com.docker.compose.service")
        workdir = lb.get("com.docker.compose.project.working_dir")
        if not (project and service and workdir) or lb.get("com.docker.compose.oneoff") == "True":
            continue  # kein Compose-Container -> nicht per Compose aktualisierbar
        image = norm_image(c.attrs.get("Config", {}).get("Image"))
        img_labels, created = {}, ""
        try:
            img = c.image
            repo_digests = [d.split("@")[-1] for d in (img.attrs.get("RepoDigests") or [])]
            img_id = img.id
            img_labels = (img.attrs.get("Config") or {}).get("Labels") or {}
            created = img.attrs.get("Created") or ""
        except Exception:
            repo_digests, img_id = [], c.attrs.get("Image", "")
        tag = image.rsplit(":", 1)[-1]
        # Link zu den Versionshinweisen: Quell-Repository laut Image-Label (GitHub -> Releases-Seite)
        src = (img_labels.get("org.opencontainers.image.source") or "").strip().removesuffix(".git").rstrip("/")
        release_url = (src + "/releases" if "github.com/" in src else src) if src.startswith("http") else ""
        found[slug(f"{project}_{service}")] = {
            "project": project, "service": service, "workdir": workdir,
            "config_files": [f for f in lb.get("com.docker.compose.project.config_files", "").split(",") if f],
            "image": image, "tag": tag, "repo_digests": repo_digests,
            "version": (img_labels.get("org.opencontainers.image.version") or "").strip(),
            "created": created, "release_url": release_url,
            # Registry-Digest (wie bei Diun), damit installierte und neue Version vergleichbar sind
            "installed": version_label(tag, created, repo_digests[0] if repo_digests else img_id),
        }

    with _ent_lock:
        new_keys = [k for k in found if k not in _docker_entities]
        # Entities, die HA kennt (oder die wir kannten), deren Container aber fehlt. Erst nach zwei
        # Abgleichen in Folge entfernen, damit ein kurzes Neuerzeugen beim Update nichts loescht.
        stale = []
        for key in (set(_docker_entities) | set(_published_keys)) - set(found):
            _missing[key] = _missing.get(key, 0) + 1
            if _missing[key] >= 2:
                stale.append(key)
        for key in found:
            _missing.pop(key, None)
        _docker_entities.clear()
        _docker_entities.update(found)
    for key in stale:
        remove_container_entity(client, key)
    for key in found:
        if republish or key in new_keys:
            publish_container_discovery(client, key)
        publish_container_state(client, key)


def handle_diun(client, raw):
    """Verarbeitet eine Diun-Meldung (JSON) und markiert passende Container als 'Update verfuegbar'."""
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("Diun: ungueltiges JSON ignoriert.")
        return
    image = norm_image(data.get("image"))
    digest = data.get("digest") or ""
    if data.get("status") != "update":
        log.info("Diun-Meldung ignoriert (status=%s, image=%s)", data.get("status"), image)
        return

    def matching():
        with _ent_lock:
            return [k for k, e in _docker_entities.items() if e["image"] == image]

    keys = matching()
    if not keys:
        sync_docker_entities(client)  # evtl. neu gestarteter Container
        keys = matching()
    if not keys:
        log.info("Diun: kein Compose-Container fuer %s gefunden.", image)
        return

    for key in keys:
        with _ent_lock:
            if digest and digest in _docker_entities[key]["repo_digests"]:
                continue  # lokal bereits auf diesem Stand
            _pending[key] = {"latest": short_digest(digest) or "?", "digest": digest,
                             "created": data.get("created", ""), "hub_link": data.get("hub_link", ""),
                             "image": image, "ts": int(time.time())}
        save_pending()
        publish_container_state(client, key)
        log.info("Update verfuegbar: %s (%s)", key, image)


def update_container(client, key):
    """docker compose pull + up -d --no-deps fuer genau einen Service."""
    with _ent_lock:
        ent = dict(_docker_entities.get(key) or {})
    if not ent:
        log.warning("Unbekannter Container-Key: %s", key)
        return
    if not _docker_update_lock.acquire(blocking=False):
        log.warning("Es laeuft bereits ein Docker-Update - Befehl fuer %s ignoriert.", key)
        return
    try:
        _installing.add(key)
        publish_container_state(client, key)
        base = ["docker", "compose", "--project-name", ent["project"], "--project-directory", ent["workdir"]]
        for f in ent["config_files"]:
            base += ["-f", f]
        service = ent["service"]
        log.info("Aktualisiere Docker-Service %s ...", service)
        ok = True
        for step, timeout in ((["pull", service], 3600), (["up", "-d", "--no-deps", service], 900)):
            res = run(base + step, timeout=timeout)
            if not res or res.returncode != 0:
                ok = False
                break
        if ok:
            with _ent_lock:
                _pending.pop(key, None)
            save_pending()
            if DOCKER_PRUNE:
                run(["docker", "image", "prune", "-f"], timeout=300)
        log.info("Docker-Update %s: %s", service, "OK" if ok else "FEHLER")
    except Exception:
        log.exception("Docker-Update-Fehler")
    finally:
        _installing.discard(key)
        _docker_update_lock.release()
        sync_docker_entities(client)  # neue Image-ID / Status uebernehmen


# --------------------------------------------------------------------------
# MQTT Callbacks (paho-mqtt 2.x)
# --------------------------------------------------------------------------
def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        log.error("MQTT-Verbindung abgelehnt: %s", reason_code)
        return
    log.info("Mit MQTT-Broker verbunden.")
    client.subscribe([
        (CMD_GUI_TOPIC, 1), (CMD_UPDATE_TOPIC, 1), (CMD_FULL_UPDATE_TOPIC, 1), (HA_STATUS_TOPIC, 1),
        (CMD_REBOOT_TOPIC, 1), (CMD_SHUTDOWN_TOPIC, 1), (CMD_POWER_CANCEL_TOPIC, 1),
        (CMD_SYSTEM_INSTALL_TOPIC, 1),
        (DIUN_TOPIC, 1), (f"{DOCKER_PREFIX}/+/install", 1),
        (f"{DISCOVERY_PREFIX}/update/+/config", 1),  # bereits angelegte Container-Entities (Filter in on_message)
    ])
    publish_discovery(client)
    publish_online_and_states(client)


def on_disconnect(client, userdata, flags, reason_code, properties):
    if not stop_event.is_set():
        log.warning("MQTT-Verbindung getrennt (%s) - versuche Reconnect.", reason_code)


def on_message(client, userdata, msg):
    payload = msg.payload.decode("utf-8", errors="replace").strip().upper()

    if msg.topic == HA_STATUS_TOPIC:
        # Home Assistant wurde neu gestartet -> Discovery erneut senden
        if payload == "ONLINE":
            publish_discovery(client)
            publish_online_and_states(client)
        return

    if msg.topic.startswith(f"{DISCOVERY_PREFIX}/update/") and msg.topic.endswith("/config"):
        entity_prefix = f"{DISCOVERY_PREFIX}/update/{NODE_ID}_dkr_"
        if msg.topic.startswith(entity_prefix):  # nur eigene Container-Entities, andere Geraete ignorieren
            key = msg.topic[len(entity_prefix):-len("/config")]
            with _ent_lock:  # merkt sich, was HA schon kennt, damit Altlasten (z.B. mcpo) bereinigt werden
                if msg.payload:
                    _published_keys.add(key)
                else:
                    _published_keys.discard(key)
        return

    if msg.topic == DIUN_TOPIC:  # Meldung von Diun (JSON, daher Originalpayload)
        threading.Thread(target=handle_diun, args=(client, msg.payload), daemon=True).start()
        return

    if msg.retain:  # retained Befehle nie ausfuehren (z.B. nach Reconnect)
        log.warning("Retained Befehl auf %s ignoriert.", msg.topic)
        return

    log.info("Befehl auf %s: %s", msg.topic, payload)
    if msg.topic.startswith(DOCKER_PREFIX + "/") and msg.topic.endswith("/install"):
        key = msg.topic[len(DOCKER_PREFIX) + 1:-len("/install")]
        if payload == "INSTALL":
            threading.Thread(target=update_container, args=(client, key), daemon=True).start()
    elif msg.topic == CMD_SYSTEM_INSTALL_TOPIC and payload == "INSTALL":
        threading.Thread(target=install_system_updates, args=(client,), daemon=True).start()
    elif msg.topic == CMD_GUI_TOPIC and payload in ("ON", "OFF"):
        threading.Thread(target=set_gui, args=(client, payload == "ON"), daemon=True).start()
    elif msg.topic == CMD_UPDATE_TOPIC and payload == "PRESS":
        threading.Thread(target=run_update, args=(client, False), daemon=True).start()
    elif msg.topic == CMD_FULL_UPDATE_TOPIC and payload == "PRESS":
        threading.Thread(target=run_update, args=(client, True), daemon=True).start()
    elif msg.topic == CMD_REBOOT_TOPIC and payload == "PRESS":
        threading.Thread(target=schedule_power, args=(client, "reboot"), daemon=True).start()
    elif msg.topic == CMD_SHUTDOWN_TOPIC and payload == "PRESS":
        threading.Thread(target=schedule_power, args=(client, "poweroff"), daemon=True).start()
    elif msg.topic == CMD_POWER_CANCEL_TOPIC and payload == "PRESS":
        threading.Thread(target=cancel_power, args=(client,), daemon=True).start()


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=MQTT_CLIENT_ID)
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
    client.will_set(AVAIL_TOPIC, "offline", qos=1, retain=True)  # Last Will
    client.reconnect_delay_set(min_delay=1, max_delay=60)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop_event.set())

    load_pending()  # ausstehende Docker-Updates aus der letzten Sitzung (vor dem Connect)
    load_last_update()  # Ergebnis des letzten System-Updates

    # connect_async: Script startet auch, wenn der Broker (noch) nicht erreichbar ist
    client.connect_async(MQTT_BROKER, MQTT_PORT, keepalive=60)
    client.loop_start()

    psutil.cpu_percent(interval=None)  # Messung initialisieren
    last_docker_sync = time.time()

    while not stop_event.is_set():
        try:
            if client.is_connected():
                client.publish(STATE_TOPIC, json.dumps(collect_state()), qos=1)
                publish_system_update(client)  # nur bei Aenderung
                client.publish(GUI_STATE_TOPIC, get_gui_state(), qos=1, retain=True)
                client.publish(POWER_STATE_TOPIC, get_power_state(), qos=1, retain=True)
                if time.time() - last_docker_sync >= DOCKER_SYNC_INTERVAL:
                    last_docker_sync = time.time()
                    sync_docker_entities(client)
        except Exception:
            log.exception("Fehler beim Sammeln/Senden der Werte")
        stop_event.wait(PUBLISH_INTERVAL)

    if client.is_connected():
        client.publish(AVAIL_TOPIC, "offline", qos=1, retain=True).wait_for_publish(timeout=5)
    client.loop_stop()
    client.disconnect()


if __name__ == "__main__":
    main()
