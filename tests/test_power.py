"""Tests fuer Neustart, Herunterfahren und Abbrechen."""
import unittest

from helpers import MonitorTestCase, Proc


class PowerTests(MonitorTestCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.result = Proc(0)
        self.mon.run = self._run

    def _run(self, cmd, timeout=60, env=None):
        self.calls.append(cmd)
        return self.result

    def _schedule_file(self, content):
        with open(self.mon.SHUTDOWN_SCHEDULE_FILE, "w") as f:
            f.write(content)

    def state(self):
        return self.client.last(self.mon.POWER_STATE_TOPIC)

    def test_neustart_wird_mit_verzoegerung_eingeplant(self):
        self._schedule_file("USEC=1\nMODE=reboot\n")
        self.mon.schedule_power(self.client, "reboot")
        self.assertEqual(self.calls[-1][:3], ["shutdown", "-r", "+1"])
        self.assertEqual(self.state(), "reboot")

    def test_herunterfahren(self):
        self._schedule_file("USEC=1\nMODE=poweroff\n")
        self.mon.schedule_power(self.client, "poweroff")
        self.assertEqual(self.calls[-1][:3], ["shutdown", "-P", "+1"])
        self.assertEqual(self.state(), "poweroff")

    def test_verzoegerung_ist_einstellbar(self):
        self.mon.POWER_DELAY_MIN = 5
        self.mon.schedule_power(self.client, "reboot")
        self.assertEqual(self.calls[-1][2], "+5")

    def test_sperre_wird_als_fehler_gemeldet(self):
        self.result = Proc(1, "", "Failed to schedule shutdown: Operation denied due to active block inhibitor")
        self.mon.schedule_power(self.client, "reboot")
        self.assertEqual(self.state(), "error_blocked")

    def test_anderer_fehler(self):
        self.result = Proc(1, "", "etwas anderes")
        self.mon.schedule_power(self.client, "reboot")
        self.assertEqual(self.state(), "error")

    def test_befehl_nicht_ausfuehrbar(self):
        self.mon.run = lambda cmd, timeout=60, env=None: None  # z.B. Zeitlimit
        self.mon.schedule_power(self.client, "poweroff")
        self.assertEqual(self.state(), "error")

    def test_erfolg_loescht_fehler(self):
        self.result = Proc(1, "", "inhibitor")
        self.mon.schedule_power(self.client, "reboot")
        self.result = Proc(0)
        self.mon.schedule_power(self.client, "reboot")
        self.assertEqual(self.state(), "none")

    def test_abbrechen_loescht_fehler_und_ruft_shutdown_c(self):
        self.result = Proc(1, "", "inhibitor")
        self.mon.schedule_power(self.client, "reboot")
        self.result = Proc(0)
        self.calls.clear()
        self.mon.cancel_power(self.client)
        self.assertEqual(self.calls, [["shutdown", "-c"]])
        self.assertEqual(self.state(), "none")

    def test_waehrend_system_update_abgelehnt(self):
        self.mon._update_lock.acquire()
        try:
            self.mon.schedule_power(self.client, "reboot")
        finally:
            self.mon._update_lock.release()
        self.assertEqual(self.calls, [])
        self.assertEqual(self.state(), "error")

    def test_waehrend_docker_update_abgelehnt(self):
        self.mon._docker_update_lock.acquire()
        try:
            self.mon.schedule_power(self.client, "poweroff")
        finally:
            self.mon._docker_update_lock.release()
        self.assertEqual(self.calls, [])


class SystemdState(MonitorTestCase):
    def _write(self, content):
        with open(self.mon.SHUTDOWN_SCHEDULE_FILE, "w") as f:
            f.write(content)

    def test_keine_datei(self):
        self.assertEqual(self.mon.get_power_state(), "none")

    def test_reboot(self):
        self._write("USEC=1\nWARN_WALL=1\nMODE=reboot\n")
        self.assertEqual(self.mon.get_power_state(), "reboot")

    def test_poweroff(self):
        self._write("USEC=1\nMODE=poweroff\n")
        self.assertEqual(self.mon.get_power_state(), "poweroff")

    def test_systemd_plan_hat_vorrang_vor_fehler(self):
        self.mon._power_error = "error_blocked"
        self._write("MODE=reboot\n")
        self.assertEqual(self.mon.get_power_state(), "reboot")

    def test_fehler_bleibt_ohne_plan_stehen(self):
        self.mon._power_error = "error_blocked"
        self.assertEqual(self.mon.get_power_state(), "error_blocked")


if __name__ == "__main__":
    unittest.main()
