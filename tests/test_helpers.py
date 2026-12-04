"""Tests fuer die reinen Hilfsfunktionen (Image-Namen, Datum, Versionsanzeige)."""
import datetime
import unittest

from helpers import MonitorTestCase, valid_subscription_filter


class ImageNames(MonitorTestCase):
    def test_docker_hub_prefix_wird_entfernt(self):
        self.assertEqual(self.mon.norm_image("docker.io/crazymax/diun:latest"), "crazymax/diun:latest")

    def test_library_prefix_wird_entfernt(self):
        self.assertEqual(self.mon.norm_image("docker.io/library/nginx:1.27"), "nginx:1.27")

    def test_ohne_tag_wird_latest(self):
        self.assertEqual(self.mon.norm_image("nginx"), "nginx:latest")

    def test_andere_registry_bleibt(self):
        ref = "ghcr.io/blakeblackshear/frigate:stable"
        self.assertEqual(self.mon.norm_image(ref), ref)

    def test_registry_mit_port(self):
        self.assertEqual(self.mon.norm_image("localhost:5000/foo"), "localhost:5000/foo:latest")
        self.assertEqual(self.mon.norm_image("localhost:5000/foo:1"), "localhost:5000/foo:1")

    def test_digest_wird_entfernt(self):
        self.assertEqual(self.mon.norm_image("ollama/ollama:latest@sha256:abc"), "ollama/ollama:latest")

    def test_leere_eingabe(self):
        self.assertEqual(self.mon.norm_image(None), ":latest")


class Slug(MonitorTestCase):
    def test_sonderzeichen(self):
        self.assertEqual(self.mon.slug("Ki-Server_Open WebUI"), "ki_server_open_webui")


class Dates(MonitorTestCase):
    @staticmethod
    def _local(iso_utc, fmt):
        dt = datetime.datetime.strptime(iso_utc, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone().strftime(fmt)

    def test_datum_in_ortszeit(self):
        self.assertEqual(self.mon.fmt_date("2026-11-21T10:22:33.123456789Z"),
                         self._local("2026-11-21T10:22:33", "%d.%m.%Y"))

    def test_datum_mit_uhrzeit(self):
        self.assertEqual(self.mon.fmt_date("2026-12-02T14:05:33Z", True),
                         self._local("2026-12-02T14:05:33", "%d.%m.%Y %H:%M"))

    def test_ungueltig(self):
        self.assertEqual(self.mon.fmt_date("kaputt"), "")
        self.assertEqual(self.mon.fmt_date(None), "")
        self.assertEqual(self.mon.fmt_date(""), "")


class VersionLabel(MonitorTestCase):
    def test_voll(self):
        label = self.mon.version_label("latest", "2026-11-21T12:00:00Z", "sha256:cb79972cb4b0aaaa")
        self.assertTrue(label.startswith("latest · "))
        self.assertTrue(label.endswith("(cb79972)"))

    def test_ohne_datum(self):
        self.assertEqual(self.mon.version_label("main", "", "sha256:abcdef123456"), "main (abcdef1)")

    def test_ohne_digest(self):
        self.assertNotIn("(", self.mon.version_label("stable", "", ""))

    def test_short_digest(self):
        self.assertEqual(self.mon.short_digest("sha256:0123456789abcdef"), "0123456789ab")
        self.assertEqual(self.mon.short_digest(None), "")


class TopicFilterValidator(unittest.TestCase):
    """Absicherung des Test-Helfers selbst (Regel aus der MQTT-Spezifikation)."""

    def test_gueltig(self):
        for f in ("a/b", "a/+/c", "a/#", "#", "homeassistant/update/+/config"):
            self.assertTrue(valid_subscription_filter(f), f)

    def test_ungueltig(self):
        for f in ("a/b_+/c", "a/#/c", "a/b#", "", "homeassistant/update/node_dkr_+/config"):
            self.assertFalse(valid_subscription_filter(f), f)


if __name__ == "__main__":
    unittest.main()
