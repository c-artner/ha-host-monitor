"""Tests fuer Abonnements, Befehlsverarbeitung (on_message) und die Discovery-Konfiguration."""
import json
import unittest
from unittest import mock

from helpers import Message, MonitorTestCase, valid_subscription_filter


class ReasonCode:
    def __init__(self, failure=False):
        self.is_failure = failure


class SyncThread:
    """Fuehrt den Thread-Ziel sofort und synchron aus (damit der Test das Ergebnis sehen kann)."""

    started = []

    def __init__(self, target=None, args=(), daemon=None, **kwargs):
        self.target, self.args = target, args

    def start(self):
        SyncThread.started.append((self.target.__name__, self.args[1:]))
        self.target(*self.args)


class Subscriptions(MonitorTestCase):
    def setUp(self):
        super().setUp()
        self.mon.publish_discovery = lambda c: None
        self.mon.publish_online_and_states = lambda c: None

    def test_alle_filter_sind_gueltig(self):
        self.mon.on_connect(self.client, None, {}, ReasonCode(), None)
        self.assertTrue(self.client.subscriptions)
        for topic, qos in self.client.subscriptions:
            self.assertTrue(valid_subscription_filter(topic), topic)

    def test_wichtige_topics_sind_abonniert(self):
        self.mon.on_connect(self.client, None, {}, ReasonCode(), None)
        topics = {t for t, _ in self.client.subscriptions}
        for expected in (self.mon.CMD_GUI_TOPIC, self.mon.CMD_UPDATE_TOPIC, self.mon.CMD_FULL_UPDATE_TOPIC,
                         self.mon.CMD_REBOOT_TOPIC, self.mon.CMD_SHUTDOWN_TOPIC,
                         self.mon.CMD_POWER_CANCEL_TOPIC, self.mon.HA_STATUS_TOPIC, self.mon.DIUN_TOPIC):
            self.assertIn(expected, topics)

    def test_abgelehnte_verbindung_abonniert_nichts(self):
        self.mon.on_connect(self.client, None, {}, ReasonCode(failure=True), None)
        self.assertEqual(self.client.subscriptions, [])


class Commands(MonitorTestCase):
    def setUp(self):
        super().setUp()
        SyncThread.started = []
        patcher = mock.patch.object(self.mon.threading, "Thread", SyncThread)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.seen = []
        for name in ("run_update", "set_gui", "schedule_power", "cancel_power", "update_container", "handle_diun"):
            setattr(self.mon, name, self._recorder(name))
        self.mon.publish_discovery = lambda c: self.seen.append(("publish_discovery",))
        self.mon.publish_online_and_states = lambda c: self.seen.append(("publish_online_and_states",))

    def _recorder(self, name):
        def rec(client, *args):
            self.seen.append((name,) + args)
        rec.__name__ = name
        return rec

    def send(self, topic, payload, retain=False):
        self.mon.on_message(self.client, None, Message(topic, payload, retain))

    def test_update_buttons(self):
        self.send(self.mon.CMD_UPDATE_TOPIC, "PRESS")
        self.send(self.mon.CMD_FULL_UPDATE_TOPIC, "PRESS")
        self.assertEqual(self.seen, [("run_update", False), ("run_update", True)])

    def test_power_buttons(self):
        self.send(self.mon.CMD_REBOOT_TOPIC, "PRESS")
        self.send(self.mon.CMD_SHUTDOWN_TOPIC, "PRESS")
        self.send(self.mon.CMD_POWER_CANCEL_TOPIC, "PRESS")
        self.assertEqual(self.seen, [("schedule_power", "reboot"), ("schedule_power", "poweroff"), ("cancel_power",)])

    def test_gui_schalter(self):
        self.send(self.mon.CMD_GUI_TOPIC, "ON")
        self.send(self.mon.CMD_GUI_TOPIC, "off")
        self.assertEqual(self.seen, [("set_gui", True), ("set_gui", False)])

    def test_unbekannte_payload_wird_ignoriert(self):
        self.send(self.mon.CMD_UPDATE_TOPIC, "irgendwas")
        self.send(self.mon.CMD_GUI_TOPIC, "TOGGLE")
        self.send(self.mon.CMD_REBOOT_TOPIC, "")
        self.assertEqual(self.seen, [])

    def test_retained_befehle_werden_nie_ausgefuehrt(self):
        for topic, payload in ((self.mon.CMD_REBOOT_TOPIC, "PRESS"), (self.mon.CMD_UPDATE_TOPIC, "PRESS"),
                               (self.mon.CMD_GUI_TOPIC, "ON")):
            self.send(topic, payload, retain=True)
        self.assertEqual(self.seen, [])

    def test_docker_install_button(self):
        self.send(f"{self.mon.DOCKER_PREFIX}/stack_web/install", "INSTALL")
        self.assertEqual(self.seen, [("update_container", "stack_web")])

    def test_docker_install_retained_oder_falsche_payload(self):
        self.send(f"{self.mon.DOCKER_PREFIX}/stack_web/install", "INSTALL", retain=True)
        self.send(f"{self.mon.DOCKER_PREFIX}/stack_web/install", "NOPE")
        self.assertEqual(self.seen, [])

    def test_diun_meldung_geht_als_originalpayload_weiter(self):
        raw = json.dumps({"status": "update", "image": "x"})
        self.send(self.mon.DIUN_TOPIC, raw)
        self.assertEqual(self.seen, [("handle_diun", raw.encode())])

    def test_diun_meldung_auch_wenn_retained(self):
        self.send(self.mon.DIUN_TOPIC, "{}", retain=True)
        self.assertEqual(len(self.seen), 1)

    def test_ha_neustart_sendet_discovery_neu(self):
        self.send(self.mon.HA_STATUS_TOPIC, "online")
        self.assertEqual(self.seen, [("publish_discovery",), ("publish_online_and_states",)])

    def test_ha_offline_tut_nichts(self):
        self.send(self.mon.HA_STATUS_TOPIC, "offline")
        self.assertEqual(self.seen, [])

    def test_retained_discovery_eigener_entities_wird_gemerkt(self):
        topic = f"homeassistant/update/{self.mon.NODE_ID}_dkr_stack_old/config"
        self.send(topic, '{"name": "x"}', retain=True)
        self.assertIn("stack_old", self.mon._published_keys)
        self.send(topic, "", retain=True)
        self.assertNotIn("stack_old", self.mon._published_keys)

    def test_fremde_discovery_wird_ignoriert(self):
        self.send("homeassistant/update/anderer_host_dkr_stack_x/config", '{"name": "x"}', retain=True)
        self.assertEqual(self.mon._published_keys, set())
        self.assertEqual(self.seen, [])


class Discovery(MonitorTestCase):
    def setUp(self):
        super().setUp()
        self.mon.get_update_info = lambda: {"count": 0, "extra": [], "remove": []}
        self.mon.publish_discovery(self.client)
        self.configs = {t: json.loads(p) for t, p in self.client.published
                        if t.startswith("homeassistant/") and t.endswith("/config") and p}

    def test_discovery_wurde_gesendet(self):
        self.assertGreater(len(self.configs), 10)

    def test_unique_ids_sind_eindeutig_und_tragen_node_id(self):
        ids = [c["unique_id"] for c in self.configs.values()]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(i.startswith(self.mon.NODE_ID) for i in ids))

    def test_alle_entities_gehoeren_zum_selben_geraet(self):
        for cfg in self.configs.values():
            self.assertEqual(cfg["device"]["identifiers"], [self.mon.NODE_ID])
            self.assertEqual(cfg["availability_topic"], self.mon.AVAIL_TOPIC)

    def test_befehls_topics_stimmen_mit_den_abonnements_ueberein(self):
        commands = {c["command_topic"] for c in self.configs.values() if "command_topic" in c}
        for topic in (self.mon.CMD_GUI_TOPIC, self.mon.CMD_UPDATE_TOPIC, self.mon.CMD_FULL_UPDATE_TOPIC,
                      self.mon.CMD_REBOOT_TOPIC, self.mon.CMD_SHUTDOWN_TOPIC, self.mon.CMD_POWER_CANCEL_TOPIC):
            self.assertIn(topic, commands)

    def test_topics_der_standardwerte(self):
        self.assertEqual(self.mon.NODE_ID, "linux_host")
        self.assertEqual(self.mon.STATE_TOPIC, "system/linux_host/status")
        self.assertEqual(self.mon.DIUN_TOPIC, "docker/diun")


if __name__ == "__main__":
    unittest.main()
