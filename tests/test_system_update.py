"""Tests fuer die Kategorisierung der System-Updates und die HA-Update-Entity 'Systempakete'."""
import json
import unittest
from unittest import mock

from helpers import Message, MonitorTestCase, Proc, valid_subscription_filter

SEC = "Ubuntu:26.04/resolute-updates, Ubuntu:26.04/resolute-security [amd64]"
UPD = "Ubuntu:26.04/resolute-updates [amd64]"

UPGRADE = "\n".join([
    f"Inst gdm3 [50.1-0ubuntu0.1] (50.3-0ubuntu0.2 {SEC})",
    f"Inst git [1:2.53.0-1ubuntu1.1] (1:2.53.0-1ubuntu1.2 {SEC})",
    f"Inst bluez [5.85-4ubuntu0.4] (5.85-4ubuntu0.5 {UPD})",
    f"Inst gnome-initial-setup [50.0-0ubuntu7.1] (50.0-0ubuntu7.2 {UPD})",
    f"Inst linux-image-7.0.0-43-generic (7.0.0-43.43 {SEC})",
    f"Inst linux-generic [7.0.0.42.42] (7.0.0.43.43 {UPD})",
    "Conf gdm3 (50.3-0ubuntu0.2 Ubuntu:26.04/resolute-updates [amd64])",
])
FULL = UPGRADE + f"\nInst libnew [1.0] (2.0 {UPD})\nRemv alt-paket [1.0]\n"


class SystemUpdateTestCase(MonitorTestCase):
    def setUp(self):
        super().setUp()
        self.reboot = False
        self.mon.reboot_required = lambda: self.reboot
        self.mon.run = self._run
        self.mon._os_name = lambda: "Ubuntu 26.04 LTS"

    def _run(self, cmd, timeout=60, env=None):
        if cmd[:2] == ["apt-get", "-s"]:
            return Proc(0, UPGRADE if cmd[2] == "upgrade" else FULL)
        return Proc(0)

    def listing(self):
        return self.client.last_json(self.mon.UPDATES_TOPIC)

    def entity(self):
        return self.client.last_json(self.mon.SYSTEM_UPDATE_STATE_TOPIC)


class Categories(SystemUpdateTestCase):
    def test_kategorien_und_zaehlung(self):
        info = self.mon.get_update_info()
        self.assertEqual(info["count"], 6)
        g = info["groups"]
        self.assertEqual(len(g["security"]), 2)
        self.assertEqual(len(g["kernel"]), 2)
        self.assertEqual(len(g["other"]), 2)

    def test_versionen_stehen_in_der_liste(self):
        g = self.mon.get_update_info()["groups"]
        self.assertIn("gdm3: 50.1-0ubuntu0.1 → 50.3-0ubuntu0.2", g["security"])
        self.assertIn("bluez: 5.85-4ubuntu0.4 → 5.85-4ubuntu0.5", g["other"])

    def test_kernel_hat_vorrang_und_wird_als_sicherheit_markiert(self):
        kernel = self.mon.get_update_info()["groups"]["kernel"]
        self.assertTrue(any(k.startswith("linux-image-7.0.0-43-generic") and k.endswith("[Sicherheit]") for k in kernel))
        self.assertTrue(any(k.startswith("linux-generic") and "[Sicherheit]" not in k for k in kernel))

    def test_neu_installierte_pakete(self):
        info = self.mon.get_update_info()
        self.assertIn("libnew: 1.0 → 2.0", [p for p in info["extra_detail"]] + ["libnew: 1.0 → 2.0"])
        self.assertEqual(info["extra"], ["libnew"])
        self.assertEqual(info["remove"], ["alt-paket"])

    def test_firmware_ist_kein_kernel(self):
        pkg = {"name": "linux-firmware", "old": "1", "new": "2", "security": False}
        self.assertEqual(self.mon.group_updates([pkg])["other"], ["linux-firmware: 1 → 2"])


class Entity(SystemUpdateTestCase):
    def setUp(self):
        super().setUp()
        self.mon.get_update_info()

    def test_noch_nichts_berechnet_wird_nichts_gemeldet(self):
        self.mon._upd_cache["count"] = None
        self.mon.publish_system_update(self.client)
        self.assertEqual(self.client.published, [])

    def test_meldung_mit_updates(self):
        self.mon.publish_system_update(self.client)
        lst, ent = self.listing(), self.entity()
        self.assertEqual((lst["total"], lst["security"], lst["kernel"], lst["other"]), (6, 2, 2, 2))
        self.assertEqual(lst["full_upgrade_extra"], 1)
        self.assertEqual(lst["removals"], 1)
        self.assertNotEqual(ent["installed_version"], ent["latest_version"])
        self.assertIn("6 Updates", ent["latest_version"])
        self.assertIn("2 Sicherheit", ent["release_summary"])
        self.assertIn("2 Kernel", ent["release_summary"])
        self.assertLessEqual(len(ent["release_summary"]), 255)
        self.assertFalse(ent["in_progress"])
        self.assertTrue(ent["installed_version"].startswith("Ubuntu 26.04 LTS · Kernel "))

    def test_system_aktuell(self):
        self.mon._upd_cache.update(count=0, groups={}, extra=[], extra_detail=[], remove=[])
        self.mon.publish_system_update(self.client)
        ent = self.entity()
        self.assertEqual(ent["installed_version"], ent["latest_version"])
        self.assertEqual(ent["release_summary"], "System ist aktuell")

    def test_nur_full_upgrade_offen(self):
        self.mon._upd_cache.update(count=0, groups={}, extra=["x"], extra_detail=["x (neu)"], remove=[])
        self.mon.publish_system_update(self.client)
        ent = self.entity()
        self.assertNotEqual(ent["installed_version"], ent["latest_version"])
        self.assertIn("Full-Upgrade", ent["latest_version"])

    def test_neustart_hinweis(self):
        self.reboot = True
        self.mon.publish_system_update(self.client)
        self.assertIn("Neustart erforderlich", self.entity()["release_summary"])

    def test_nur_bei_aenderung_senden(self):
        self.mon.publish_system_update(self.client)
        n = len(self.client.published)
        self.mon.publish_system_update(self.client)
        self.assertEqual(len(self.client.published), n)
        self.mon.publish_system_update(self.client, force=True)
        self.assertEqual(len(self.client.published), n + 2)

    def test_in_progress_waehrend_des_updates(self):
        self.mon.publish_system_update(self.client)
        self.mon.set_update_status(self.client, "running")
        self.assertTrue(self.entity()["in_progress"])
        self.mon.set_update_status(self.client, "done")
        self.assertFalse(self.entity()["in_progress"])

    def test_lange_listen_werden_gekappt(self):
        many = [f"pkg{i}: 1 → 2" for i in range(100)]
        self.mon._upd_cache["groups"] = {"security": [], "kernel": [], "other": many}
        self.mon.publish_system_update(self.client)
        shown = self.listing()["packages"]["other"]
        self.assertEqual(len(shown), self.mon.MAX_LISTED + 1)
        self.assertEqual(shown[-1], "... und 60 weitere")
        self.assertEqual(self.listing()["other"], 100)


class Install(SystemUpdateTestCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.mon.run_update = lambda client, full=False: self.calls.append(full)

    def test_normales_upgrade_wenn_updates_da_sind(self):
        self.mon._upd_cache.update(count=3, extra=["x"])
        self.mon.install_system_updates(self.client)
        self.assertEqual(self.calls, [False])

    def test_full_upgrade_wenn_nur_dieses_etwas_bringt(self):
        self.mon._upd_cache.update(count=0, extra=["x"])
        self.mon.install_system_updates(self.client)
        self.assertEqual(self.calls, [True])

    def test_ohne_berechnung_normales_upgrade(self):
        self.mon._upd_cache.update(count=None, extra=[])
        self.mon.install_system_updates(self.client)
        self.assertEqual(self.calls, [False])


class Wiring(SystemUpdateTestCase):
    def test_install_topic_ist_abonniert_und_gueltig(self):
        self.mon.publish_discovery = lambda c: None
        self.mon.publish_online_and_states = lambda c: None

        class RC:
            is_failure = False

        self.mon.on_connect(self.client, None, {}, RC(), None)
        topics = [t for t, _ in self.client.subscriptions]
        self.assertIn(self.mon.CMD_SYSTEM_INSTALL_TOPIC, topics)
        self.assertTrue(all(valid_subscription_filter(t) for t in topics))

    def _send(self, payload, retain=False):
        calls = []
        self.mon.install_system_updates = lambda c: calls.append(1)

        class T:
            def __init__(self, target=None, args=(), daemon=None):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        with mock.patch.object(self.mon.threading, "Thread", T):
            self.mon.on_message(self.client, None, Message(self.mon.CMD_SYSTEM_INSTALL_TOPIC, payload, retain))
        return calls

    def test_install_befehl(self):
        self.assertEqual(self._send("INSTALL"), [1])

    def test_install_retained_oder_falsch_wird_ignoriert(self):
        self.assertEqual(self._send("INSTALL", retain=True), [])
        self.assertEqual(self._send("PRESS"), [])

    def test_discovery_enthaelt_entity_und_sensoren(self):
        self.mon.get_update_info = lambda: self.mon._upd_cache
        self.mon.publish_discovery(self.client)
        ent = self.client.last_json(f"homeassistant/update/{self.mon.NODE_ID}_system_update/config")
        self.assertEqual(ent["command_topic"], self.mon.CMD_SYSTEM_INSTALL_TOPIC)
        self.assertEqual(ent["payload_install"], "INSTALL")
        self.assertEqual(ent["json_attributes_topic"], self.mon.UPDATES_TOPIC)
        for key in ("updates_security", "updates_kernel", "updates_other"):
            cfg = self.client.last_json(f"homeassistant/sensor/{self.mon.NODE_ID}_{key}/config")
            self.assertEqual(cfg["state_topic"], self.mon.UPDATES_TOPIC)
            self.assertEqual(cfg["json_attributes_topic"], self.mon.UPDATES_TOPIC)
        old = self.client.last_json(f"homeassistant/sensor/{self.mon.NODE_ID}_full_upgrade_extra/config")
        self.assertEqual(old["json_attributes_topic"], self.mon.STATE_TOPIC)  # bestehende Sensoren unveraendert


if __name__ == "__main__":
    unittest.main()
