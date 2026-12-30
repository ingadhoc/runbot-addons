import json
import os
import re
import shutil
import tempfile
from unittest.mock import patch

import requests
from odoo import fields
from odoo.tests import tagged

from ..models.runbot_build import FASE_B_CONFIG, NIGHTLY_KO_WEBHOOK_PARAM, NIGHTLY_TRIGGER, NO_TURN
from ..models.runbot_upgrade_request import ODOO_TURN_LIMIT, ODOO_WAIT_LIMIT
from .common import HOST, ODOO_HOST, ODOO_TOKEN, UpgradeQueueCase, odoo_response

CONTRACT = "not-a-real-contract"


class OdooStepsCase(UpgradeQueueCase):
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

    def _run_queue_step(self, origin):
        """The request of an origin build that ran its queue step, with the send build held."""
        self._write(origin, f"logs/{origin.dest}-origin.zip")
        self.assertEqual(origin._odoo_queue_results("queue.txt"), {})
        return self.Request.search([("origin_build_id", "=", origin.id)])

    def _queued(self, origin=None):
        """A queued request whose send build already runs."""
        request = self._run_queue_step(origin or self._origin())
        send = request.send_build_id
        send.local_state = "testing"
        # What the restore step leaves.
        self.env["runbot.database"].create({"name": f"{send.dest}-all", "build_id": send.id})
        return request

    def _run_send_step(self):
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
        return request

    def _sent(self):
        """A sent request whose fetch build already runs."""
        request = self._run_send_step()
        request.fetch_build_id.local_state = "testing"
        return request

    def _errors(self, build):
        return build.log_ids.filtered(lambda log: log.level == "ERROR").mapped("message")

    def _cron_woken(self):
        return self.env["ir.cron.trigger"].search_count([("cron_id", "=", self.cron.id)])


@tagged("-at_install", "post_install")
class TestOdooUpgradeSteps(OdooStepsCase):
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
        request = self._run_queue_step(origin)
        send = request.send_build_id
        self.assertEqual((request.state, send.local_state), ("queued", "waiting"))
        self.assertEqual((send.parent_id, send.config_id, send.orphan_result), (origin, self.send_config, False))
        self.assertEqual((send.host, send.keep_host), (False, False), "a parent that keeps its host does not hand it")
        self.assertEqual(
            send.params_id.config_data["dump_url"],
            f"https://{HOST}/runbot/static/build/{origin.dest}/logs/{origin.dest}-origin.zip",
        )
        self.assertFalse(send.params_id.reference_build_id)
        self.assertNotIn(send, self._to_assign())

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

    def test_migration_drops_from_the_origin_build_the_steps_it_could_not_adopt(self):
        from odoo.modules.module import load_script
        from odoo.tools.misc import file_path

        old_send = self.Step.create({"name": "send-db-to-upgrade", "job_type": "python"})
        config = self.Config.search([("name", "=", "Upgarde db")], limit=1) or self.Config.create(
            {"name": "Upgarde db"}
        )
        self.env["runbot.build.config.step.order"].create(
            {"config_id": config.id, "step_id": old_send.id, "sequence": 28}
        )
        script = load_script(
            file_path("runbot_upgrade/migrations/19.0.1.1.0/post-migrate.py"), "runbot_upgrade_test_post_migrate"
        )
        script.migrate(self.env.cr, "19.0.1.0.0")
        steps = config.step_order_ids.step_id
        self.assertNotIn("send-db-to-upgrade", steps.mapped("name"))
        self.assertIn(self.env.ref("runbot_upgrade.build_config_step_odoo_queue"), steps)

    def test_sent_request_waits_with_the_fetch_build_held(self):
        request = self._run_send_step()
        send, fetch = request.send_build_id, request.fetch_build_id
        self.assertEqual(
            (request.state, request.odoo_request_id, request.odoo_host, request.odoo_token),
            ("processing", "4242", ODOO_HOST, ODOO_TOKEN),
        )
        self.assertTrue(request.sent_date)
        self.assertIn("Request 4242 enviado a upgrade.odoo.com", self._messages(send))
        self.assertFalse([m for m in self._messages(send) if ODOO_TOKEN in m])
        self.assertEqual(
            (fetch.parent_id, fetch.config_id, fetch.host, fetch.orphan_result),
            (request.origin_build_id, self.fetch_config, False, False),
        )
        self.assertEqual(fetch.local_state, "waiting")
        self.assertNotIn(fetch, self._to_assign())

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
        timed = script.count("curl -sS --connect-timeout 30 --max-time 120 ")
        log_download = script.count("curl -sS --connect-timeout 30 --speed-limit 1 --speed-time 60 ")
        self.assertEqual((timed + log_download, log_download), (script.count("curl -sS "), 1))
        self.assertNotIn(ODOO_TOKEN, script)
        self.assertEqual(params["env_variables"], [f"UPGRADE_TOKEN={ODOO_TOKEN}", f"UPGRADE_HOST={ODOO_HOST}"])
        self._write(fetch, "status_response.json", {"result": {"status": "done"}})
        os.makedirs(fetch._path("logs", "upgraded.dump"))
        triggers = self._cron_woken()
        self.assertEqual(fetch._odoo_fetch_results("fetch.txt"), {})
        self.assertEqual((request.state, request.odoo_status), ("done", "done"))
        self.assertTrue(request.end_date)
        self.assertGreater(self._cron_woken(), triggers, "the next request gets the turn")

    def test_fetch_step_brings_the_origin_zip_only_in_the_nightly(self):
        request = self._sent()
        request.state = "fetching"
        fetch = request.fetch_build_id
        origin = request.origin_build_id
        self.assertNotIn("-origin.zip", fetch._odoo_fetch_docker_params("fetch.txt")["cmd"].cmd[0])
        self.trigger_server.name = NIGHTLY_TRIGGER
        origin.params_id = origin.params_id.copy({"trigger_id": self.trigger_server.id})
        line = (
            f"-O /data/build/logs/{fetch.dest}-origin.zip {origin._http_log_url()}{origin.dest}-origin.zip"
            f" || {{ rm -f /data/build/logs/{fetch.dest}-origin.zip;"
        )
        script = fetch._odoo_fetch_docker_params("fetch.txt")["cmd"].cmd[0]
        self.assertIn(line, script)
        # A dead host must not hold the turn of upgrade.odoo.com.
        self.assertIn("wget -nv --timeout=60 --tries=3 ", script)
        # A Rebuild that reuses the upgraded database uploads the pair too.
        request.state = "done"
        fetch.local_state = "done"
        rebuild = fetch._rebuild()
        rebuild.write({"host": HOST, "local_state": "testing"})
        self.assertIn(
            f"{origin._http_log_url()}{origin.dest}-origin.zip",
            rebuild._odoo_fetch_docker_params("fetch.txt")["cmd"].cmd[0],
        )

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

    def test_fetch_build_of_a_chain_queued_before_finds_its_request(self):
        """Before, the fetch build hung from the send build, and later from the origin build."""
        for parent in ("send_build_id", "origin_build_id"):
            with self.subTest(parent=parent):
                request = self._queued()
                fetch = self._held_child(request[parent])
                request.write({"state": "processing", "fetch_build_id": fetch.id})
                self.assertEqual(fetch._get_odoo_fetch_request(), request)
                request.state = "done"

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


WEBHOOK = "https://hooks.example.com/web/hook/not-a-real-secret"


@tagged("-at_install", "post_install")
class TestFaseBSteps(OdooStepsCase):
    """The steps after the download: Fase B, canonical base, release and notice."""

    def setUp(self):
        super().setUp()
        self.nightly_trigger = self.Trigger.create(
            {
                "name": NIGHTLY_TRIGGER,
                "repo_ids": [(4, self.repo_odoo.id)],
                "config_id": self.default_config.id,
                "project_id": self.project.id,
            }
        )
        self.nightly_params = self.base_params.copy({"trigger_id": self.nightly_trigger.id})
        self.fase_b_config = self.Config.search([("name", "=", FASE_B_CONFIG)], limit=1) or self.Config.create(
            {"name": FASE_B_CONFIG}
        )
        self.normalize_step = self.env.ref("runbot_upgrade.build_config_step_normalize_dump")

    def _fetched(self, origin=None, request=None):
        """A chain whose fetch build brought the database back and normalized it."""
        request = request or self._queued(origin)
        request.state = "sending"
        send = request.send_build_id
        self._write(
            send,
            "create_response.json",
            {"result": {"token": ODOO_TOKEN, "assigned_host_uri": ODOO_HOST, "request_id": 4242}},
        )
        self._write(send, "process_response.json", {"result": {}})
        send._odoo_send_results("send.txt")
        request.state = "fetching"
        fetch = request.fetch_build_id
        fetch.write({"host": HOST, "local_state": "testing"})
        os.makedirs(fetch._path("logs", "upgraded.dump"))
        fetch._odoo_fetch_results("fetch.txt")
        self._write(fetch, f"logs/{fetch.dest}-upgraded.zip")
        return request

    def _fase_b(self, origin):
        return origin.children_ids.filtered(lambda build: build.config_id == self.fase_b_config)

    def _orchestrator(self):
        params = self.base_params.copy(
            {"version_id": self.Version._get("20.0").id, "config_data": {"db_name": "upgrading"}}
        )
        return self._root(params_id=params.id, local_state="done")

    def _pr_origin(self, orchestrator):
        origin = orchestrator._add_child({"version_id": self.Version._get("19.0").id, "config_data": {"origin": 1}})
        origin.write({"host": HOST, "local_state": "testing"})
        self.env["runbot.database"].create({"name": f"{origin.dest}-all", "build_id": origin.id})
        return origin

    def test_pr_chain_hangs_from_the_orchestrator(self):
        orchestrator = self._orchestrator()
        origin = self._pr_origin(orchestrator)
        request = self._run_queue_step(origin)
        origin.local_state = "done"
        orchestrator._update_globals()
        send = request.send_build_id
        self.assertEqual(orchestrator.children_ids, origin | send)
        self.assertEqual(orchestrator.global_state, "waiting", "the chain has not ended")
        request = self._fetched(origin, request)
        send.local_state = "done"
        fetch = request.fetch_build_id
        fetch._spawn_fase_b()
        fase_b = self._fase_b(orchestrator)
        self.assertEqual(len(fase_b), 1)
        self.assertEqual(orchestrator.children_ids, origin | send | fetch | fase_b)
        self.assertFalse(origin.children_ids)
        # The send and fetch builds run on the source version, the Fase B with the stack of the orchestrator.
        self.assertEqual((send | fetch).params_id.version_id, origin.params_id.version_id)
        self.assertEqual(fetch.params_id.config_data.dict, {"origin": 1, "origin_build_id": origin.id})
        self.assertEqual(
            (fase_b.orphan_result, fase_b.host, fase_b.version_id),
            (False, False, orchestrator.params_id.version_id),
        )
        self.assertEqual(
            fase_b.params_id.config_data.dict,
            {"db_name": "upgrading", "dump_build_id": fetch.id, "origin_build_id": origin.id},
        )
        self.assertTrue(any(m.startswith("Fase B creada") for m in self._messages(fetch)))
        fetch.local_state = "done"
        orchestrator._update_globals()
        self.assertEqual(orchestrator.global_state, "waiting", "the check waits for the Fase B")
        fase_b.write({"local_state": "done", "local_result": "ko"})
        orchestrator._update_globals()  # as the builder does on each loop
        self.assertEqual((orchestrator.global_state, orchestrator.global_result), ("done", "ko"))

    def test_pr_rebuild_of_the_fetch_build_finds_its_request(self):
        orchestrator = self._orchestrator()
        request = self._fetched(self._pr_origin(orchestrator))
        fetch = request.fetch_build_id
        fetch._spawn_fase_b()
        first = self._fase_b(orchestrator)
        # Another chain of the same orchestrator, and a Fase B without a chain.
        other = self._fetched(self._pr_origin(orchestrator))
        other.fetch_build_id._spawn_fase_b()
        others = self._fase_b(orchestrator) - first
        others |= orchestrator._add_child({"config_id": self.fase_b_config.id})
        fetch.local_state = "done"
        rebuild = fetch._rebuild()
        self.assertEqual(rebuild._get_odoo_fetch_request(), request)
        self._write(rebuild, f"logs/{rebuild.dest}-upgraded.zip")
        rebuild._spawn_fase_b()
        new = self._fase_b(orchestrator) - first - others
        self.assertEqual((first.orphan_result, new.orphan_result), (True, False))
        self.assertEqual(others.mapped("orphan_result"), [False, False])
        self.assertEqual(new.params_id.config_data["dump_build_id"], rebuild.id)

    def test_pr_rebuild_of_the_origin_build_drops_its_chain(self):
        orchestrator = self._orchestrator()
        old = self._pr_origin(orchestrator)
        request = self._fetched(old)
        old_fetch = request.fetch_build_id
        old_fetch._spawn_fase_b()
        chain = request.send_build_id | old_fetch | self._fase_b(orchestrator)
        (old | chain).write({"local_state": "done"})
        self._fase_b(orchestrator).local_result = "ko"
        orchestrator._update_globals()
        self.assertEqual(orchestrator.global_result, "ko")
        new = old._rebuild()
        self.assertEqual(set((old | chain).mapped("orphan_result")), {True})
        self.assertEqual((orchestrator.global_state, orchestrator.global_result), ("waiting", "ok"))
        # The chain of the old origin build ends late: its Fase B stays below it, where it does not count.
        old_fetch._spawn_fase_b()
        self.assertEqual(len(self._fase_b(old)), 1)
        self.assertEqual(orchestrator.children_ids, old | chain | new)
        for build in chain:
            self.assertTrue(build._rebuild().orphan_result, "only the new chain counts")

    def test_pr_rebuild_of_the_origin_build_kills_its_running_fase_b(self):
        orchestrator = self._orchestrator()
        origin = self._pr_origin(orchestrator)
        request = self._fetched(origin)
        request.fetch_build_id._spawn_fase_b()
        fase_b = self._fase_b(orchestrator)
        fase_b.write({"host": HOST, "local_state": "testing"})
        (origin | request.send_build_id | request.fetch_build_id).write({"local_state": "done"})
        origin._rebuild()
        self.assertTrue(fase_b.to_kill)

    def test_pr_rebuild_drops_a_fase_b_created_before_below_the_origin_build(self):
        orchestrator = self._orchestrator()
        origin = self._pr_origin(orchestrator)
        fetch = self._fetched(origin).fetch_build_id
        before = origin._add_child({"config_id": self.fase_b_config.id})
        fetch._spawn_fase_b()
        self.assertTrue(before.orphan_result)

    def test_pr_fase_b_needs_the_zip(self):
        orchestrator = self._root()
        origin = orchestrator._add_child({})
        origin.write({"host": HOST, "local_state": "testing"})
        self.env["runbot.database"].create({"name": f"{origin.dest}-all", "build_id": origin.id})
        fetch = self._fetched(origin).fetch_build_id
        os.remove(fetch._path("logs", f"{fetch.dest}-upgraded.zip"))
        fetch._spawn_fase_b()
        self.assertFalse(self._fase_b(orchestrator))
        self.assertEqual(fetch.local_result, "ko")

    def _nightly_fetch(self):
        """The fetch build of a nightly from 19.0, whose target trigger needs repo_odoo, with only a master branch, and
        repo_enterprise."""
        self.trigger_b = self.Trigger.create(
            {
                "name": "[20.0] Saas Upgrade",
                "repo_ids": [(4, self.repo_odoo.id)],
                "dependency_ids": [(4, self.repo_enterprise.id)],
                "config_id": self.default_config.id,
                "project_id": self.project.id,
            }
        )
        self.Version._get("20.0")
        origin = self._origin(params_id=self.nightly_params.copy({"version_id": self.Version._get("19.0").id}).id)
        return self._fetched(origin).fetch_build_id

    def _enterprise_branch(self, name, **values):
        head = self.Commit.create({"name": f"e{name}", "repo_id": self.repo_enterprise.id, "date": "2026-12-01"})
        return self.Branch.create(
            {"name": name, "remote_id": self.remote_enterprise.id, "is_pr": False, "head": head.id, **values}
        )

    def test_nightly_fase_b_is_an_orphan_on_the_target_version_with_the_branch_heads(self):
        self._enterprise_branch("19.0")
        self._enterprise_branch("master")
        self._enterprise_branch("20.0-a-dev-branch")
        branch = self._enterprise_branch("20.0")
        fetch = self._nightly_fetch()
        fetch._spawn_fase_b()
        fase_b = self._fase_b(fetch.parent_id)
        self.assertEqual(len(fase_b), 1, self._messages(fetch))
        self.assertEqual(
            (fase_b.config_id, fase_b.orphan_result, fase_b.version_id, fase_b.params_id.trigger_id),
            (self.fase_b_config, True, self.Version._get("20.0"), self.trigger_b),
        )
        self.assertEqual(fase_b.params_id.config_data["dump_build_id"], fetch.id)
        self.assertEqual(fase_b.params_id.commit_link_ids.commit_id, self.branch_odoo.head | branch.head)

    def test_nightly_without_fase_b_stays_green_and_tells_the_team(self):
        self.env["ir.config_parameter"].sudo().set_param(NIGHTLY_KO_WEBHOOK_PARAM, WEBHOOK)
        branch = self._enterprise_branch("20.0", alive=False)
        fetch = self._nightly_fetch()
        missing = f"Nightly: no se crea Fase B en 20.0, repos sin rama: {self.repo_enterprise.name}"
        crash = "Nightly: no se pudo crear la Fase B: ValueError('boom')"
        calls = self._notify(fetch, method="_spawn_fase_b")
        branch.alive = True
        with patch.object(self.env.registry["runbot.build"], "_add_child", side_effect=ValueError("boom")):
            calls += self._notify(fetch, method="_spawn_fase_b")
        self.assertEqual([kwargs["json"]["error"] for _url, kwargs in calls], [missing, crash])
        self.assertLessEqual({missing, crash}, set(self._messages(fetch)))
        self.assertFalse(self._fase_b(fetch.parent_id))
        self.assertEqual(fetch.local_result, "ok", "the canonical base stays green")

    def test_nightly_without_its_trigger_creates_no_fase_b(self):
        origin = self._origin(params_id=self.nightly_params.id)
        fetch = self._fetched(origin).fetch_build_id
        fetch._spawn_fase_b()
        self.assertFalse(self._fase_b(origin))
        self.assertEqual(fetch.local_result, "ok", "the canonical base stays green")
        self.assertTrue(any(m.startswith("Nightly: no se crea Fase B") for m in self._messages(fetch)))

    def _green(self, params, normalized=True, **values):
        build = self._root(params_id=params.id, local_state="done", **values)
        if normalized:
            self.env["runbot.build.job"].create(
                {"build_id": build.id, "config_step_id": self.normalize_step.id, "name": self.normalize_step.name}
            )
        return build

    def test_canonical_base_is_the_newest_build_that_normalized_its_dump(self):
        source = self.nightly_params.copy({"version_id": self.Version._get("19.0").id})
        old_fetch = self._green(source)
        fetch = self._green(source, job_end=fields.Datetime.subtract(fields.Datetime.now(), days=10))
        # The origin and send builds of the chain have no zip.
        self._green(source, normalized=False)
        self._green(source, normalized=False)
        fase_b = self._root(params_id=self.base_params.copy({"version_id": self.Version._get("20.0").id}).id)
        params = fase_b._restore_migration_docker_params("restore.txt")
        self.assertIn(
            f"wget --retry-on-host-error {fetch._http_log_url()}{fetch.dest}-upgraded.zip", params["cmd"].cmd[0]
        )
        self.assertIn(f"último build verde de {NIGHTLY_TRIGGER} en 19.0", self._messages(fase_b)[0])
        self.assertEqual(fetch.gc_delay, 10 + 30)
        self.assertNotEqual(old_fetch, fetch)
        self.assertEqual(fase_b.database_ids.mapped("name"), [f"{fase_b.dest}-upgrading"])

    def test_canonical_base_falls_back_to_any_chain(self):
        pr_fetch = self._green(self.base_params.copy({"version_id": self.Version._get("19.0").id}))
        fase_b = self._root(params_id=self.base_params.copy({"version_id": self.Version._get("20.0").id}).id)
        params = fase_b._restore_migration_docker_params("restore.txt")
        self.assertIn(f"{pr_fetch.dest}-upgraded.zip", params["cmd"].cmd[0])
        self.assertIn("última Fase A verde", self._messages(fase_b)[0])

    def test_fase_b_of_a_chain_restores_its_fetch_build(self):
        fetch = self._green(self.base_params, normalized=False)
        fase_b = self._root(params_id=self.base_params.copy({"config_data": {"dump_build_id": fetch.id}}).id)
        params = fase_b._restore_migration_docker_params("restore.txt")
        self.assertIn(f"{fetch.dest}-upgraded.zip", params["cmd"].cmd[0])
        self.assertEqual(fetch.gc_delay, 0, "only the canonical base is kept longer")
        self._write(fase_b, "logs/restore.txt", "### restore successful\n")
        self.assertEqual(fase_b._restore_migration_results(fase_b._path("logs", "restore.txt")), {})

    def test_fase_b_without_a_base_stops(self):
        fase_b = self._root(params_id=self.base_params.copy({"version_id": self.Version._get("20.0").id}).id)
        self.assertIsNone(fase_b._restore_migration_docker_params("restore.txt"))
        self.assertEqual((fase_b.local_state, fase_b.local_result), ("done", "ko"))

    def _notify(self, build, answer=200, method="_notify_nightly_ko"):
        calls = []

        def post(url, **kwargs):
            calls.append((url, kwargs))
            if isinstance(answer, Exception):
                raise answer
            return odoo_response({}, answer)

        with patch("odoo.addons.runbot_upgrade.models.runbot_build.requests.post", side_effect=post):
            getattr(build, method)()
        return calls

    def test_notice_names_the_build_of_the_chain_that_failed(self):
        self.env["ir.config_parameter"].sudo().set_param(NIGHTLY_KO_WEBHOOK_PARAM, WEBHOOK)
        origin = self._origin(params_id=self.nightly_params.copy({"version_id": self.Version._get("19.0").id}).id)
        request = self._fetched(origin)
        fase_b = request.fetch_build_id._add_child({"config_id": self.fase_b_config.id})
        for build, phase in [
            (origin, "Fase A"),
            (request.send_build_id, "Fase A, envío"),
            (request.fetch_build_id, "Fase A, bajada"),
            (fase_b, "Fase B"),
        ]:
            with self.subTest(phase=phase):
                build._log("test", f"boom in {phase}", level="ERROR")
                calls = self._notify(build)
                self.assertEqual(len(calls), 1)
                url, kwargs = calls[0]
                self.assertEqual(url, WEBHOOK)
                self.assertEqual(kwargs["json"]["phase"], phase)
                self.assertEqual(kwargs["json"]["error"], f"boom in {phase}")
                self.assertTrue(kwargs["json"]["build_url"].endswith(f"/runbot/build/{build.id}"))
                self.assertIn("Aviso al canal del equipo: HTTP 200", self._messages(build))

    def test_notice_needs_the_nightly_a_failure_and_the_parameter(self):
        origin = self._origin(params_id=self.nightly_params.id)
        self.assertEqual(self._notify(origin), [])
        self.assertIn("Nightly en ok: no se avisa", self._messages(origin))
        origin._log("test", "boom", level="ERROR")
        self.assertEqual(self._notify(origin), [])
        self.assertIn(f"Falta el parámetro {NIGHTLY_KO_WEBHOOK_PARAM}: no se avisa", self._messages(origin))
        self.env["ir.config_parameter"].sudo().set_param(NIGHTLY_KO_WEBHOOK_PARAM, WEBHOOK)
        pr_build = self._origin()
        pr_build._log("test", "boom", level="ERROR")
        self.assertEqual(self._notify(pr_build), [])
        self.assertIn("No es la nightly: no se avisa", self._messages(pr_build))

    def test_notice_of_a_green_build_that_could_not_upload_the_dump(self):
        self.env["ir.config_parameter"].sudo().set_param(NIGHTLY_KO_WEBHOOK_PARAM, WEBHOOK)
        origin = self._origin(params_id=self.nightly_params.id)
        origin._log("upload_dump_to_release", "Could not upload the dump to the release base-20.0")
        calls = self._notify(origin)
        self.assertEqual(calls[0][1]["json"]["error"], "Could not upload the dump to the release base-20.0")
        self.assertEqual(origin.local_result, "ok")

    def test_notice_never_logs_the_webhook(self):
        self.env["ir.config_parameter"].sudo().set_param(NIGHTLY_KO_WEBHOOK_PARAM, WEBHOOK)
        origin = self._origin(params_id=self.nightly_params.id)
        origin._log("test", "boom", level="ERROR")
        self._notify(origin, requests.ConnectionError(f"Max retries exceeded with url: {WEBHOOK}"))
        messages = self._messages(origin)
        self.assertTrue(any(m.startswith("No se pudo avisar al canal del equipo") for m in messages))
        self.assertFalse([m for m in messages if "not-a-real-secret" in m or "hooks.example.com/web" in m], messages)
        self.assertEqual(origin.local_result, "ko", "the notice changes nothing")

    def test_notice_of_a_nightly_request_cancelled_in_the_queue(self):
        self.env["ir.config_parameter"].sudo().set_param(NIGHTLY_KO_WEBHOOK_PARAM, WEBHOOK)
        self._queue(self._root())
        self.Request._cron_process_queue()
        late = self._queued(self._origin(params_id=self.nightly_params.id))
        late.send_build_id.local_state = "waiting"
        self.env.cr.execute(
            "UPDATE runbot_upgrade_request SET create_date = %s WHERE id = %s",
            [fields.Datetime.subtract(fields.Datetime.now(), seconds=ODOO_WAIT_LIMIT + 60), late.id],
        )
        late.invalidate_recordset(["create_date"])
        calls = []

        def post(url, **kwargs):
            calls.append((url, kwargs))
            return odoo_response({})

        with patch("odoo.addons.runbot_upgrade.models.runbot_build.requests.post", side_effect=post):
            self.Request._cron_process_queue()
        self.assertEqual(late.state, "cancelled")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["json"]["phase"], "Fase A, envío")
        self.assertIn("min en la fila de upgrade.odoo.com", calls[0][1]["json"]["error"])

    def test_notice_of_a_nightly_build_stuck_with_the_turn(self):
        self.env["ir.config_parameter"].sudo().set_param(NIGHTLY_KO_WEBHOOK_PARAM, WEBHOOK)
        request = self._queued(self._origin(params_id=self.nightly_params.id))
        self.Request._cron_process_queue()
        self.assertEqual(request.state, "sending")
        send = request.send_build_id
        send.write({"host": HOST, "local_state": "testing"})
        request.send_date = fields.Datetime.subtract(fields.Datetime.now(), seconds=ODOO_TURN_LIMIT + 60)
        calls = []

        def post(url, **kwargs):
            calls.append((url, kwargs))
            return odoo_response({})

        with patch("odoo.addons.runbot_upgrade.models.runbot_build.requests.post", side_effect=post):
            self.Request._cron_process_queue()
        self.assertEqual(request.state, "failed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["json"]["phase"], "Fase A, envío")
        self.assertIn("tuvo el turno más de", calls[0][1]["json"]["error"])
