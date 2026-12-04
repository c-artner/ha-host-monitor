"""Gemeinsame Hilfen fuer die Tests.

Die Tests laufen ohne MQTT-Broker, Docker und Home Assistant. Fehlen paho-mqtt oder psutil, werden
minimale Platzhalter-Module eingesetzt (das Script ruft sie in den getesteten Funktionen nicht auf).
"""
import importlib.util
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "ha_host_monitor.py"

# Variablen, die das Script beim Import liest. Sie werden entfernt, damit die Standardwerte gelten.
CONFIG_VARS = [
    "MQTT_BROKER", "MQTT_PORT", "MQTT_USER", "MQTT_PASSWORD", "MQTT_CLIENT_ID", "NODE_ID",
    "DEVICE_NAME", "DEVICE_MODEL", "DEVICE_MANUFACTURER", "DM_SERVICE", "PUBLISH_INTERVAL",
    "POWER_DELAY_MIN", "DIUN_TOPIC", "DOCKER_PRUNE", "STATE_DIRECTORY",
]


def _stub_missing_modules():
    try:
        import paho.mqtt.client  # noqa: F401
    except ImportError:
        paho, mqtt, client = (types.ModuleType(n) for n in ("paho", "paho.mqtt", "paho.mqtt.client"))
        paho.mqtt, mqtt.client = mqtt, client
        sys.modules.update({"paho": paho, "paho.mqtt": mqtt, "paho.mqtt.client": client})
    try:
        import psutil  # noqa: F401
    except ImportError:
        sys.modules["psutil"] = types.ModuleType("psutil")


def load_module():
    """Laedt ha_host_monitor.py frisch (eigener Zustand, eigenes Statusverzeichnis)."""
    _stub_missing_modules()
    state_dir = tempfile.mkdtemp(prefix="ha-host-monitor-test-")
    with mock.patch.dict(os.environ, {"STATE_DIRECTORY": state_dir}):
        for name in CONFIG_VARS:
            if name != "STATE_DIRECTORY":
                os.environ.pop(name, None)
        spec = importlib.util.spec_from_file_location("ha_host_monitor_under_test", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class FakeClient:
    """Ersatz fuer den paho-Client: merkt sich alles, was veroeffentlicht oder abonniert wird."""

    def __init__(self):
        self.published = []  # (topic, payload)
        self.subscriptions = []

    def publish(self, topic, payload=None, **kwargs):
        self.published.append((topic, payload))

    def subscribe(self, topics):
        self.subscriptions = topics

    def last(self, topic):
        for t, p in reversed(self.published):
            if t == topic:
                return p
        return None

    def last_json(self, topic):
        payload = self.last(topic)
        return json.loads(payload) if payload else None

    def cleared(self, topic):
        """True, wenn auf dem Topic eine leere (loeschende) Nachricht gesendet wurde."""
        return any(t == topic and not p for t, p in self.published)


class Proc:
    """Ersatz fuer subprocess.CompletedProcess."""

    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


class Message:
    """Ersatz fuer eine MQTT-Nachricht."""

    def __init__(self, topic, payload, retain=False):
        self.topic = topic
        self.payload = payload if isinstance(payload, bytes) else payload.encode()
        self.retain = retain


def valid_subscription_filter(topic_filter):
    """MQTT-Regel: '+' und '#' muessen eine ganze Ebene sein, '#' nur als letzte."""
    levels = topic_filter.split("/")
    for i, level in enumerate(levels):
        if "#" in level and (level != "#" or i != len(levels) - 1):
            return False
        if "+" in level and level != "+":
            return False
    return bool(topic_filter)


class MonitorTestCase(unittest.TestCase):
    """Basisklasse: frisches Modul, FakeClient und ein Statusverzeichnis pro Test."""

    def setUp(self):
        self.mon = load_module()
        self.client = FakeClient()
        self.mon.get_gui_state = lambda: "OFF"  # braucht sonst systemctl
        self.mon.SHUTDOWN_SCHEDULE_FILE = os.path.join(self.mon.STATE_DIR, "scheduled")
