"""Tests fuer System-Updates (apt), Update-Status und das Update-Protokoll."""
import json
import os
import unittest

from helpers import MonitorTestCase, Proc

SUMMARY = "3 upgraded, 11 newly installed, 0 to remove and 0 not upgraded."


class UpdateTests(MonitorTestCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.fail_upgrade = False
        self.extra_for_full = False
        self.reboot = False
        self.mon.run = self._run
        self.mon.reboot_required = lambda: self.reboot

    def _run(self, cmd, timeout=60, env=None):
        self.calls.append(cmd)
        if cmd[:2] == ["apt-get", "-s"]:  # Simulation fuer die Update-Zaehlung
            out = "Inst a [1] (2)\n"
            if cmd[2] == "full-upgrade" and self.extra_for_full:
                out += "Inst linux-image-7 (new)\n"
            return Proc(0, out)
        if cmd[0] == "apt-get" and "update" in cmd:
            return Proc(0, "Hit:1 http://archive\nReading package lists...\n")
        if cmd[0] == "apt-get":
            if self.fail_upgrade:
                return Proc(100, "", "E: Unable to lock\n")
            return Proc(0, "Reading...\n" + "zeile\n" * 60 + SUMMARY + "\n")
        return Proc(0)

    def status(self):
        return self.client.last(self.mon.UPDATE_STATE_TOPIC)

    def record(self):
        return self.client.last_json(self.mon.LAST_UPDATE_TOPIC)

    def test_normales_upgrade_ruft_update_und_upgrade(self):
        self.mon.run_update(self.client, False)
        steps = [c[-1] for c in self.calls if c[0] == "apt-get" and "-y" in c]
        self.assertEqual(steps, ["update", "upgrade"])
        self.assertEqual(self.status(), "done")

    def test_full_upgrade_ruft_full_upgrade(self):
        self.mon.run_update(self.client, True)
        steps = [c[-1] for c in self.calls if c[0] == "apt-get" and "-y" in c]
        self.assertEqual(steps, ["update", "full-upgrade"])
        self.assertEqual(self.record()["mode"], "full-upgrade")

    def test_apt_laeuft_nicht_interaktiv(self):
        seen = {}

        def run(cmd, timeout=60, env=None):
            if "-y" in cmd:
                seen["env"] = env
            return self._run(cmd, timeout, env)

        self.mon.run = run
        self.mon.run_update(self.client, False)
        self.assertEqual(seen["env"]["DEBIAN_FRONTEND"], "noninteractive")

    def test_neustart_noetig(self):
        self.reboot = True
        self.mon.run_update(self.client, True)
        self.assertEqual(self.status(), "done_reboot_required")

    def test_full_upgrade_hinweis_hat_vorrang_vor_neustart(self):
        self.reboot = True
        self.extra_for_full = True
        self.mon.run_update(self.client, False)
        self.assertEqual(self.status(), "done_full_upgrade_available")

    def test_fehler(self):
        self.fail_upgrade = True
        self.mon.run_update(self.client, False)
        self.assertEqual(self.status(), "failed")
        rec = self.record()
        self.assertEqual(rec["result"], "failed")
        self.assertIn("Unable to lock", rec["log"])

    def test_befehl_nicht_ausfuehrbar_ist_fehler(self):
        self.mon.run = lambda cmd, timeout=60, env=None: None
        self.mon.run_update(self.client, False)
        self.assertEqual(self.status(), "failed")

    def test_protokoll_inhalt(self):
        self.mon.run_update(self.client, True)
        rec = self.record()
        self.assertEqual(rec["result"], "ok")
        self.assertEqual(rec["summary"], SUMMARY)
        self.assertIn("T", rec["time"])
        self.assertIsInstance(rec["duration_s"], int)

    def test_protokoll_ist_begrenzt(self):
        self.mon.run_update(self.client, False)
        lines = self.record()["log"].splitlines()
        self.assertLessEqual(len(lines), self.mon.LOG_LINES)
        self.assertIn(SUMMARY, lines[-1])

    def test_protokoll_ueberlebt_neustart(self):
        self.mon.run_update(self.client, False)
        self.assertTrue(os.path.exists(os.path.join(self.mon.STATE_DIR, "last_update.json")))
        self.mon._last_update.clear()
        self.mon.load_last_update()
        self.assertEqual(self.mon._last_update["result"], "ok")

    def test_zusammenfassung_auf_deutsch(self):
        match = self.mon._SUMMARY_RE.search("5 aktualisiert, 2 neu installiert, 0 zu entfernen")
        self.assertIsNotNone(match)

    def test_zweiter_start_waehrend_update_wird_ignoriert(self):
        self.mon._update_lock.acquire()
        try:
            self.mon.run_update(self.client, False)
        finally:
            self.mon._update_lock.release()
        self.assertEqual(self.calls, [])

    def test_status_laeuft_wird_gemeldet(self):
        states = []
        original = self.mon.set_update_status

        def spy(client, status):
            states.append(status)
            original(client, status)

        self.mon.set_update_status = spy
        self.mon.run_update(self.client, True)
        self.assertEqual(states[0], "running_full")
        self.assertEqual(states[-1], "done")


class UpdateInfo(MonitorTestCase):
    def test_zusaetzliche_pakete_und_entfernungen(self):
        def run(cmd, timeout=60, env=None):
            if cmd[2] == "upgrade":
                return Proc(0, "Inst a [1] (2)\nInst b [1] (2)\n")
            return Proc(0, "Inst a [1] (2)\nInst b [1] (2)\nInst kernel (new)\nRemv alt [1]\n")

        self.mon.run = run
        info = self.mon.get_update_info()
        self.assertEqual(info["count"], 2)
        self.assertEqual(info["extra"], ["kernel"])
        self.assertEqual(info["remove"], ["alt"])

    def test_ergebnis_wird_zwischengespeichert(self):
        calls = []
        self.mon.run = lambda cmd, timeout=60, env=None: (calls.append(cmd), Proc(0, "Inst a\n"))[1]
        self.mon.get_update_info()
        first = len(calls)
        self.mon.get_update_info()
        self.assertEqual(len(calls), first)

    def test_fehler_der_simulation_laesst_alte_werte(self):
        self.mon._upd_cache.update(count=7, extra=["x"], remove=[])
        self.mon.run = lambda cmd, timeout=60, env=None: Proc(100, "", "E: kaputt")
        info = self.mon.get_update_info()
        self.assertEqual(info["count"], 7)
        self.assertEqual(info["extra"], ["x"])


if __name__ == "__main__":
    unittest.main()
