"""Tests fuer die Docker-/Diun-Bruecke (Entities, Diun-Meldungen, Update-Button, Aufraeumen)."""
import json
import unittest

from helpers import MonitorTestCase, Proc

DIGEST_OLD = "sha256:" + "a" * 64
DIGEST_NEW = "sha256:" + "b" * 64


class FakeImage:
    def __init__(self, digest=DIGEST_OLD, created="2026-11-01T10:00:00Z", labels=None):
        self.id = "sha256:" + "f" * 64
        self.attrs = {"RepoDigests": [f"repo@{digest}"], "Created": created, "Config": {"Labels": labels or {}}}


class FakeContainer:
    def __init__(self, service="web", project="stack", image="nginx:1.27", oneoff=False, **img):
        self.labels = {
            "com.docker.compose.project": project,
            "com.docker.compose.service": service,
            "com.docker.compose.project.working_dir": "/srv/stack",
            "com.docker.compose.project.config_files": "/srv/stack/docker-compose.yml",
        }
        if oneoff:
            self.labels["com.docker.compose.oneoff"] = "True"
        self.attrs = {"Config": {"Image": image}, "Image": "sha256:" + "f" * 64}
        self.image = FakeImage(**img)


class FakeDocker:
    def __init__(self, containers):
        self.containers = self
        self._list = containers

    def list(self, all=False):
        return self._list


class FakeDockerModule:
    def __init__(self, client):
        self._client = client

    def from_env(self):
        return self._client


class DockerTestCase(MonitorTestCase):
    def setUp(self):
        super().setUp()
        self.mon.docker = None
        self.mon._docker_client = None

    def use_containers(self, *containers):
        self.fake = FakeDocker(list(containers))
        self.mon.docker = FakeDockerModule(self.fake)
        self.mon._docker_client = None

    def key(self, project="stack", service="web"):
        return self.mon.slug(f"{project}_{service}")

    def state_topic(self, key):
        return f"{self.mon.DOCKER_PREFIX}/{key}/state"

    def config_topic(self, key):
        return f"homeassistant/update/{self.mon.NODE_ID}_dkr_{key}/config"


class Sync(DockerTestCase):
    def test_compose_container_bekommt_entity(self):
        self.use_containers(FakeContainer())
        self.mon.sync_docker_entities(self.client)
        key = self.key()
        cfg = self.client.last_json(self.config_topic(key))
        self.assertEqual(cfg["unique_id"], f"{self.mon.NODE_ID}_dkr_{key}")
        self.assertEqual(cfg["payload_install"], "INSTALL")
        state = self.client.last_json(self.state_topic(key))
        self.assertEqual(state["title"], "web")
        self.assertEqual(state["installed_version"], state["latest_version"])
        self.assertIn("(aaaaaaa)", state["installed_version"])

    def test_container_ohne_compose_oder_oneoff_wird_ignoriert(self):
        plain = FakeContainer()
        plain.labels = {}
        self.use_containers(plain, FakeContainer(service="job", oneoff=True))
        self.mon.sync_docker_entities(self.client)
        self.assertEqual(self.client.published, [])

    def test_release_url_aus_image_label(self):
        labels = {"org.opencontainers.image.source": "https://github.com/foo/bar.git",
                  "org.opencontainers.image.version": "1.2.3"}
        self.use_containers(FakeContainer(labels=labels))
        self.mon.sync_docker_entities(self.client)
        state = self.client.last_json(self.state_topic(self.key()))
        self.assertEqual(state["release_url"], "https://github.com/foo/bar/releases")
        self.assertIn("1.2.3", state["release_summary"])

    def test_docker_nicht_erreichbar_meldet_bekannte_entities_erneut(self):
        self.use_containers(FakeContainer())
        self.mon.sync_docker_entities(self.client)
        self.client.published.clear()

        def boom(all=False):
            raise RuntimeError("daemon down")

        self.fake.list = boom
        self.mon.sync_docker_entities(self.client, republish=True)
        self.assertIsNotNone(self.client.last(self.config_topic(self.key())))

    def test_ohne_docker_modul_passiert_nichts(self):
        self.mon.sync_docker_entities(self.client)
        self.assertEqual(self.client.published, [])


class Cleanup(DockerTestCase):
    def test_fehlender_container_wird_erst_nach_zwei_abgleichen_entfernt(self):
        self.use_containers(FakeContainer())
        self.mon.sync_docker_entities(self.client)
        key = self.key()
        self.fake._list = []
        self.mon.sync_docker_entities(self.client)
        self.assertFalse(self.client.cleared(self.config_topic(key)))  # Karenzzeit
        self.mon.sync_docker_entities(self.client)
        self.assertTrue(self.client.cleared(self.config_topic(key)))
        self.assertTrue(self.client.cleared(self.state_topic(key)))

    def test_rueckkehr_innerhalb_der_karenzzeit_loescht_nichts(self):
        c = FakeContainer()
        self.use_containers(c)
        self.mon.sync_docker_entities(self.client)
        self.fake._list = []
        self.mon.sync_docker_entities(self.client)
        self.fake._list = [c]
        self.mon.sync_docker_entities(self.client)
        self.fake._list = []
        self.mon.sync_docker_entities(self.client)  # erst der erste fehlende Abgleich seit Rueckkehr
        self.assertFalse(self.client.cleared(self.config_topic(self.key())))

    def test_entity_bleibt_nach_einem_abgleich_vorgemerkt(self):
        """Regression: der Schluessel darf nicht nach einem Abgleich ohne Container vergessen werden."""
        self.use_containers(FakeContainer())
        self.mon.sync_docker_entities(self.client)
        self.fake._list = []
        for _ in range(3):
            self.mon.sync_docker_entities(self.client)
        self.assertTrue(self.client.cleared(self.config_topic(self.key())))

    def test_altlast_aus_retained_discovery_wird_entfernt(self):
        """Eine dem Broker bekannte Entity (z.B. entfernter Container 'mcpo') wird aufgeraeumt."""
        self.mon._published_keys.add("stack_mcpo")
        self.use_containers(FakeContainer())
        self.mon.sync_docker_entities(self.client)
        self.mon.sync_docker_entities(self.client)
        self.assertTrue(self.client.cleared(self.config_topic("stack_mcpo")))
        self.assertFalse(self.client.cleared(self.config_topic(self.key())))


class Diun(DockerTestCase):
    def setUp(self):
        super().setUp()
        self.use_containers(FakeContainer())
        self.mon.sync_docker_entities(self.client)
        self.client.published.clear()

    def msg(self, **kw):
        data = {"status": "update", "image": "docker.io/library/nginx:1.27", "digest": DIGEST_NEW,
                "created": "2026-12-02T14:05:33Z", "hub_link": "https://hub.docker.com/_/nginx"}
        data.update(kw)
        return json.dumps(data)

    def test_update_wird_als_verfuegbar_markiert(self):
        self.mon.handle_diun(self.client, self.msg())
        state = self.client.last_json(self.state_topic(self.key()))
        self.assertNotEqual(state["installed_version"], state["latest_version"])
        self.assertIn("(bbbbbbb)", state["latest_version"])
        self.assertEqual(state["release_url"], "https://hub.docker.com/_/nginx")
        self.assertIn(self.key(), self.mon._pending)

    def test_bytes_payload_wird_akzeptiert(self):
        self.mon.handle_diun(self.client, self.msg().encode())
        self.assertIn(self.key(), self.mon._pending)

    def test_status_new_wird_ignoriert(self):
        self.mon.handle_diun(self.client, self.msg(status="new"))
        self.assertEqual(self.mon._pending, {})

    def test_kaputtes_json_wird_ignoriert(self):
        self.mon.handle_diun(self.client, "{kaputt")
        self.assertEqual(self.mon._pending, {})

    def test_bereits_aktueller_digest_wird_ignoriert(self):
        self.mon.handle_diun(self.client, self.msg(digest=DIGEST_OLD))
        self.assertEqual(self.mon._pending, {})

    def test_unbekanntes_image_wird_ignoriert(self):
        self.mon.handle_diun(self.client, self.msg(image="ghcr.io/other/thing:latest"))
        self.assertEqual(self.mon._pending, {})

    def test_ausstehendes_update_wird_gespeichert_und_geladen(self):
        self.mon.handle_diun(self.client, self.msg())
        self.mon._pending.clear()
        self.mon.load_pending()
        self.assertIn(self.key(), self.mon._pending)

    def test_pending_services_listet_servicenamen(self):
        self.mon.handle_diun(self.client, self.msg())
        self.assertEqual(self.mon.pending_services(), ["web"])


class InstallButton(DockerTestCase):
    def setUp(self):
        super().setUp()
        self.use_containers(FakeContainer())
        self.mon.sync_docker_entities(self.client)
        self.mon._pending[self.key()] = {"digest": DIGEST_NEW, "created": "", "hub_link": ""}
        self.calls = []
        self.result = Proc(0)
        self.mon.run = self._run

    def _run(self, cmd, timeout=60, env=None):
        self.calls.append(cmd)
        return self.result

    def test_pull_und_up_nur_fuer_den_einen_service(self):
        self.mon.update_container(self.client, self.key())
        pull, up = self.calls[0], self.calls[1]
        self.assertEqual(pull[:6], ["docker", "compose", "--project-name", "stack", "--project-directory", "/srv/stack"])
        self.assertIn("-f", pull)
        self.assertEqual(pull[-2:], ["pull", "web"])
        self.assertEqual(up[-4:], ["up", "-d", "--no-deps", "web"])

    def test_erfolg_entfernt_ausstehendes_update(self):
        self.mon.update_container(self.client, self.key())
        self.assertNotIn(self.key(), self.mon._pending)

    def test_fehler_laesst_update_ausstehend_und_bricht_ab(self):
        self.result = Proc(1, "", "pull failed")
        self.mon.update_container(self.client, self.key())
        self.assertIn(self.key(), self.mon._pending)
        self.assertEqual(len(self.calls), 1)  # kein 'up' nach fehlgeschlagenem 'pull'

    def test_in_progress_wird_gemeldet_und_danach_zurueckgesetzt(self):
        self.client.published.clear()
        self.mon.update_container(self.client, self.key())
        states = [json.loads(p) for t, p in self.client.published if t == self.state_topic(self.key()) and p]
        self.assertTrue(states[0]["in_progress"])
        self.assertFalse(states[-1]["in_progress"])
        self.assertNotIn(self.key(), self.mon._installing)

    def test_prune_nur_wenn_aktiviert(self):
        self.mon.update_container(self.client, self.key())
        self.assertFalse(any(c[:3] == ["docker", "image", "prune"] for c in self.calls))
        self.calls.clear()
        self.mon.DOCKER_PRUNE = True
        self.mon._pending[self.key()] = {}
        self.mon.update_container(self.client, self.key())
        self.assertTrue(any(c[:3] == ["docker", "image", "prune"] for c in self.calls))

    def test_unbekannter_key(self):
        self.mon.update_container(self.client, "gibt_es_nicht")
        self.assertEqual(self.calls, [])

    def test_paralleles_update_wird_abgelehnt(self):
        self.mon._docker_update_lock.acquire()
        try:
            self.mon.update_container(self.client, self.key())
        finally:
            self.mon._docker_update_lock.release()
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
