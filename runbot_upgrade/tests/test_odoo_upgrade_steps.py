import json
import os
import re
import shutil
import tempfile

from odoo.tests import tagged

from ..models.runbot_build import NO_TURN
from .common import HOST, ODOO_HOST, ODOO_TOKEN, UpgradeQueueCase

CONTRACT = "not-a-real-contract"


@tagged("-at_install", "post_install")
class TestOdooUpgradeSteps(UpgradeQueueCase):
    def setUp(self):
        super().setUp()
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        self.start_patcher("runbot_root", "odoo.addons.runbot.models.runbot.Runbot._root", root)
        # RunbotCase makes every path exist; the files here are real.
        self.stop_patcher("file_exist")
        self.stop_patcher("isfile")
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("saas_provider_upgrade.upgrade_enterprise_code", CONTRACT)
        icp.set_param("saas_provider_upgrade.upgrade_ssh_key_pub", "ssh-ed25519 AAAA runbot")
        self.send_config = self.env.ref("runbot_upgrade.build_config_odoo_send")
        self.fetch_config = self.env.ref("runbot_upgrade.build_config_odoo_fetch")
        self.base_params.version_id = self.Version._get("19.0")

    def _write(self, build, path, content=""):
        path = build._path(path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))

    def _origin(self, **values):
        origin = self._root(**values)
        self.env["runbot.database"].create({"name": f"{origin.dest}-all", "build_id": origin.id})
        return origin

    def _queued(self, origin=None):
        """A Fase A that ran its queue step: the request and its held send build."""
        origin = origin or self._origin()
        self._write(origin, f"logs/{origin.dest}-origin.zip")
        self.assertEqual(origin._odoo_queue_results("queue.txt"), {})
        request = self.Request.search([("origin_build_id", "=", origin.id)])
        send = request.send_build_id
        send.local_state = "testing"
        # What the restore step leaves.
        self.env["runbot.database"].create({"name": f"{send.dest}-all", "build_id": send.id})
        return request

    def _sent(self):
        """A request sent by its send build, with the fetch build held."""
        request = self._queued()
        request.state = "sending"
        send = request.send_build_id
        self._write(
            send,
            "create_response.json",
            {"result": {"token": ODOO_TOKEN, "assigned_host_uri": ODOO_HOST, "request_id": 4242}},
        )
        self._write(send, "process_response.json", {"result": {}})
        self.assertEqual(send._odoo_send_results("send.txt"), {})
        request.fetch_build_id.local_state = "testing"
        return request

    def _errors(self, build):
        return build.log_ids.filtered(lambda log: log.level == "ERROR").mapped("message")

    def _cron_woken(self):
        return self.env["ir.cron.trigger"].search_count([("cron_id", "=", self.cron.id)])

    def test_queue_step_publishes_the_database_that_goes_to_odoo(self):
        origin = self._origin()
        params = origin._odoo_queue_docker_params("queue.txt")
        script = params["cmd"].cmd[0]
        self.assertIn(f"pg_dump --no-owner {origin.dest}-all > /tmp/origin/dump.sql", script)
        self.assertIn(f"/data/build/logs/{origin.dest}-origin.zip", script)
        self.assertTrue(script.startswith("set -e"))
        self.assertFalse(params.get("network_enabled"))
        origin.local_result = "ko"
        self.assertIsNone(origin._odoo_queue_docker_params("queue.txt"))

    def test_queue_step_creates_the_send_build_held_without_a_host(self):
        origin = self._origin(keep_host=True)
        request = self._queued(origin)
        send = request.send_build_id
        self.assertEqual(request.state, "queued")
        self.assertEqual((send.parent_id, send.config_id, send.orphan_result), (origin, self.send_config, False))
        self.assertEqual((send.host, send.keep_host), (False, False), "a parent that keeps its host does not hand it")
        self.assertEqual(
            send.params_id.config_data["dump_url"],
            f"https://{HOST}/runbot/static/build/{origin.dest}/logs/{origin.dest}-origin.zip",
        )
        self.assertFalse(send.params_id.reference_build_id)
        send.local_state = "pending"
        to_assign, waiting = self._to_assign()
        self.assertNotIn(send, to_assign)
        self.assertIn(send, waiting)

    def test_queue_step_without_the_zip_asks_for_no_turn(self):
        origin = self._origin()
        self.assertEqual(origin._odoo_queue_results("queue.txt"), {"local_result": "ko"})
        self.assertFalse(self.Request.search([("origin_build_id", "=", origin.id)]))
        self.assertIn(f"No se generó {origin.dest}-origin.zip", self._errors(origin)[0])

    def test_send_step_waits_for_its_turn(self):
        request = self._queued()
        send = request.send_build_id
        self.assertIsNone(send._odoo_send_docker_params("send.txt"))
        self.assertEqual(self._errors(send), [NO_TURN % send.id])
        self.assertEqual(send.local_result, "ko")
        self.assertEqual(send._odoo_send_results("send.txt"), {})
        self.assertEqual(request.state, "queued")

    def test_send_step_sends_on_its_turn_without_secrets_in_the_command(self):
        request = self._queued()
        request.state = "sending"
        send = request.send_build_id
        params = send._odoo_send_docker_params("send.txt")
        script = params["cmd"].cmd[0]
        self.assertIn("https://upgrade.odoo.com/upgrade/request/create", script)
        self.assertIn(f"--file /tmp/dump {send.dest}-all", script)
        self.assertIn('"target": "20.0"', script)
        self.assertNotIn(CONTRACT, script)
        self.assertNotIn("cat /data/build/create_response.json", script)
        self.assertEqual(script.count("curl -sS --connect-timeout 30 --max-time 120 "), script.count("curl -sS "))
        self.assertEqual(params["env_variables"], [f"UPGRADE_CONTRACT={CONTRACT}"])
        self.assertTrue(params["network_enabled"])

    def test_migration_drops_from_the_fase_a_the_steps_it_could_not_adopt(self):
        from odoo.modules.module import load_script
        from odoo.tools.misc import file_path

        old_send = self.Step.create({"name": "send-db-to-upgrade", "job_type": "python"})
        fase_a = self.Config.search([("name", "=", "Upgarde db")], limit=1) or self.Config.create(
            {"name": "Upgarde db"}
        )
        self.env["runbot.build.config.step.order"].create(
            {"config_id": fase_a.id, "step_id": old_send.id, "sequence": 28}
        )
        script = load_script(
            file_path("runbot_upgrade/migrations/19.0.1.1.0/post-migrate.py"), "runbot_upgrade_test_post_migrate"
        )
        script.migrate(self.env.cr, "19.0.1.0.0")
        steps = fase_a.step_order_ids.step_id
        self.assertNotIn("send-db-to-upgrade", steps.mapped("name"))
        self.assertIn(self.env.ref("runbot_upgrade.build_config_step_odoo_queue"), steps)

    def test_sent_request_waits_with_the_fetch_build_held(self):
        request = self._sent()
        send, fetch = request.send_build_id, request.fetch_build_id
        self.assertEqual(
            (request.state, request.odoo_request_id, request.odoo_host, request.odoo_token),
            ("processing", "4242", ODOO_HOST, ODOO_TOKEN),
        )
        self.assertTrue(request.sent_date)
        self.assertIn("Request 4242 enviado a upgrade.odoo.com", self._messages(send))
        self.assertFalse([m for m in self._messages(send) if ODOO_TOKEN in m])
        self.assertEqual(
            (fetch.parent_id, fetch.config_id, fetch.host, fetch.orphan_result), (send, self.fetch_config, False, False)
        )
        fetch.local_state = "pending"
        self.assertIn(fetch, self._to_assign()[1])

    def test_send_step_reports_the_error_of_odoo_and_frees_the_turn(self):
        cases = [
            ({}, None, "upgrade.odoo.com no respondió al crear el request"),
            (
                {"error": {"message": "Odoo Server Error", "data": {"message": "Invalid contract"}}},
                None,
                "upgrade.odoo.com rechazó el request: Invalid contract",
            ),
            (
                {"result": {"token": ODOO_TOKEN, "request_id": 4242}},
                None,
                "El request 4242 se creó pero la base no se terminó de subir",
            ),
            (
                {"result": {"token": ODOO_TOKEN, "request_id": 4242}},
                {"error": {"message": "busy"}},
                "upgrade.odoo.com no aceptó procesar el request 4242: busy",
            ),
        ]
        for create, process, error in cases:
            with self.subTest(error=error):
                request = self._queued()
                request.state = "sending"
                send = request.send_build_id
                if create:
                    self._write(send, "create_response.json", create)
                if process:
                    self._write(send, "process_response.json", process)
                triggers = self._cron_woken()
                self.assertEqual(send._odoo_send_results("send.txt"), {"local_result": "ko"})
                self.assertTrue(self._errors(send)[0].startswith(error), self._errors(send))
                self.assertEqual(request.state, "failed")
                self.assertTrue(request.reason.startswith(error))
                self.assertFalse(request.fetch_build_id)
                self.assertGreater(self._cron_woken(), triggers)

    def test_send_build_that_fails_before_sending_frees_the_turn(self):
        request = self._queued()
        request.state = "sending"
        send = request.send_build_id
        send.local_result = "ko"
        self.assertIsNone(send._odoo_send_docker_params("send.txt"))
        self.assertEqual(send._odoo_send_results("send.txt"), {})
        self.assertEqual(request.state, "failed")

    def test_fetch_step_waits_for_its_turn(self):
        request = self._sent()
        fetch = request.fetch_build_id
        self.assertIsNone(fetch._odoo_fetch_docker_params("fetch.txt"))
        self.assertEqual(self._errors(fetch), [NO_TURN % fetch.id])
        self.assertEqual(fetch._odoo_fetch_results("fetch.txt"), {})
        self.assertEqual(request.state, "processing")

    def test_fetch_step_brings_the_database_back_on_its_turn(self):
        request = self._sent()
        request.state = "fetching"
        fetch = request.fetch_build_id
        params = fetch._odoo_fetch_docker_params("fetch.txt")
        script = params["cmd"].cmd[0]
        self.assertIn('"https://$UPGRADE_HOST/upgrade/request/status"', script)
        self.assertNotIn("sleep", script, "one question per build: the cron did the waiting")
        self.assertEqual(script.count("curl -sS --connect-timeout 30 --max-time 120 "), script.count("curl -sS "))
        self.assertNotIn(ODOO_TOKEN, script)
        self.assertEqual(params["env_variables"], [f"UPGRADE_TOKEN={ODOO_TOKEN}", f"UPGRADE_HOST={ODOO_HOST}"])
        self._write(fetch, "status_response.json", {"result": {"status": "done"}})
        os.makedirs(fetch._path("logs", "upgraded.dump"))
        triggers = self._cron_woken()
        self.assertEqual(fetch._odoo_fetch_results("fetch.txt"), {})
        self.assertEqual((request.state, request.odoo_status), ("done", "done"))
        self.assertTrue(request.end_date)
        self.assertGreater(self._cron_woken(), triggers, "the next request gets the turn")

    def test_fetch_step_explains_why_there_is_no_dump(self):
        request = self._sent()
        request.state = "fetching"
        fetch = request.fetch_build_id
        log_path = fetch._path("logs", "get-db-from-odoo.txt")
        self._write(fetch, "status_response.json", {"result": {"status": "failed", "reason": "Error during upgrade"}})
        self._write(
            fetch,
            "logs/get-db-from-odoo.txt",
            "upgrade status: failed\nEl upgrade fallo (status 'failed'). Log en upgrade.log.\n",
        )
        self._write(fetch, "logs/upgrade.log", "INFO start\npsycopg2.errors.UniqueViolation: duplicate key value\n")
        self.assertEqual(fetch._odoo_fetch_results(log_path), {"local_result": "ko"})
        error = self._errors(fetch)[0]
        self.assertTrue(error.startswith("El upgrade fallo (status 'failed')"), error)
        self.assertIn("Causa: psycopg2.errors.UniqueViolation: duplicate key value", error)
        self.assertEqual((request.state, request.reason, request.odoo_status), ("failed", error, "failed"))

    def test_fetch_step_names_the_build_that_superseded_the_request(self):
        request = self._sent()
        other = self._root()
        other._log("send-db-to-upgrade", "Request 999 enviado a upgrade.odoo.com")
        request.state = "fetching"
        fetch = request.fetch_build_id
        self._write(
            fetch, "status_response.json", {"result": {"status": "cancelled", "reason": "Archived while in progress"}}
        )
        self.assertEqual(fetch._odoo_fetch_results("fetch.txt"), {"local_result": "ko"})
        error = self._errors(fetch)[0]
        self.assertIn(f"el build {other.id} (request 999) mandó otra base", error)
        self.assertIn("canceló el request 4242 (Archived while in progress)", error)
        self.assertEqual(request.state, "failed")

    def test_rebuild_of_the_fetch_build_reuses_the_downloaded_database(self):
        request = self._sent()
        request.state = "fetching"
        previous = request.fetch_build_id
        os.makedirs(previous._path("logs", "upgraded.dump"))
        previous._odoo_fetch_results("fetch.txt")
        previous.local_state = "done"
        rebuild = previous._rebuild()
        rebuild.write({"host": HOST, "local_state": "testing"})
        params = rebuild._odoo_fetch_docker_params("fetch.txt")
        script = params["cmd"].cmd[0]
        self.assertIn(f"-O {rebuild.dest}-upgraded.zip {previous._http_log_url()}{previous.dest}-upgraded.zip", script)
        self.assertNotIn("upgrade/request", script, "upgrade.odoo.com is not asked again")
        self.assertNotIn("env_variables", params)
        self.assertTrue(any("se reusa su base" in m for m in self._messages(rebuild)))
        self._write(rebuild, f"logs/{rebuild.dest}-upgraded.zip")
        self.assertEqual(rebuild._odoo_fetch_results("fetch.txt"), {})
        self.assertEqual((request.state, request.fetch_build_id), ("done", previous))
        os.remove(rebuild._path("logs", f"{rebuild.dest}-upgraded.zip"))
        self.assertEqual(rebuild._odoo_fetch_results("fetch.txt"), {"local_result": "ko"})
        self.assertIn(f"No se pudo reusar la base del build {previous.id}", self._errors(rebuild))

    def test_failed_request_is_not_reused(self):
        request = self._sent()
        request.state = "failed"
        request.fetch_build_id.local_state = "done"
        rebuild = request.fetch_build_id._rebuild()
        rebuild.write({"host": HOST, "local_state": "testing"})
        self.assertIsNone(rebuild._odoo_fetch_docker_params("fetch.txt"))
        self.assertEqual(self._errors(rebuild), [NO_TURN % rebuild.id])

    def test_normalize_step_makes_the_runbot_zip(self):
        request = self._sent()
        fetch = request.fetch_build_id
        params = fetch._normalize_dump_docker_params("normalize.txt")
        script = params["cmd"].cmd[0]
        self.assertIn(f"-d {fetch.dest}-upgraded /data/build/logs/upgraded.dump", script)
        self.assertIn(f"/data/build/logs/{fetch.dest}-upgraded.zip", script)
        self.assertEqual(fetch.database_ids.mapped("name"), [f"{fetch.dest}-upgraded"])
        self._write(fetch, f"logs/{fetch.dest}-upgraded.zip")
        self.assertEqual(fetch._normalize_dump_results("normalize.txt"), {})
        # A reused zip needs no normalization.
        self.assertIsNone(fetch._normalize_dump_docker_params("normalize.txt"))
        os.remove(fetch._path("logs", f"{fetch.dest}-upgraded.zip"))
        self.assertEqual(fetch._normalize_dump_results("normalize.txt"), {"local_result": "ko"})
        self.assertIn("No se generó el zip normalizado", self._errors(fetch))
        self.assertIsNone(fetch._normalize_dump_docker_params("normalize.txt"), "a ko build starts no container")

    def test_each_step_of_the_module_calls_a_method_that_exists(self):
        steps = self.env["ir.model.data"].search(
            [("module", "=", "runbot_upgrade"), ("model", "=", "runbot.build.config.step")]
        )
        self.assertTrue(steps)
        for step in self.Step.browse(steps.mapped("res_id")):
            for code in (step.python_code, step.python_result_code):
                for method in re.findall(r"build\.(\w+)\(", code or ""):
                    with self.subTest(step=step.name, method=method):
                        self.assertTrue(hasattr(self.Build, method))
            self.assertEqual(len((step.python_code or "").strip().splitlines()), 1, step.name)
