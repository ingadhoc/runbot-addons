import requests
from odoo import fields
from odoo.tests import tagged
from odoo.tools import mute_logger
from psycopg2 import IntegrityError

from ..models.runbot_upgrade_request import ODOO_PASS_TIME, ODOO_PROCESS_LIMIT, ODOO_TURN_LIMIT, ODOO_WAIT_LIMIT
from .common import HOST, ODOO_HOST, ODOO_TOKEN, UpgradeQueueCase


@tagged("-at_install", "post_install")
class TestOdooUpgradeRequest(UpgradeQueueCase):
    def test_queue_goes_by_order_of_arrival(self):
        first, second, third = (self._queue(self._root()) for _i in range(3))
        self.assertIn(
            f"Lugar 3 en la fila de upgrade.odoo.com, adelante: {first.origin_build_id.id}, {second.origin_build_id.id}",
            self._messages(third.origin_build_id),
        )
        self.assertTrue(
            self.env["ir.cron.trigger"].search([("cron_id", "=", self.cron.id)]), "the first one wakes the cron"
        )
        self.Request._cron_process_queue()
        self.assertEqual((first.state, second.state, third.state), ("sending", "queued", "queued"))
        self.assertTrue(any(m.startswith("Turno de envío") for m in self._messages(first.send_build_id)))
        first.state = "done"
        self.Request._cron_process_queue()
        self.assertEqual((second.state, third.state), ("sending", "queued"))
        second.state = "failed"
        self.Request._cron_process_queue()
        self.assertEqual(third.state, "sending")

    def test_one_request_holds_the_turn(self):
        holder, waiting = self._queue(self._root()), self._queue(self._root())
        self._to_processing(holder)
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.cr.savepoint():
            waiting.state = "sending"
            waiting.flush_recordset()
        with self._odoo_answers({"result": {"status": "progress"}}):
            self.Request._cron_process_queue()
        self.assertEqual((holder.state, waiting.state), ("processing", "queued"))

    def test_builds_wait_for_their_turn_without_a_host(self):
        request = self._queue(self._root())
        send = request.send_build_id
        to_assign, waiting = self._to_assign()
        self.assertEqual((send.local_state, send.host), ("pending", False))
        self.assertNotIn(send, to_assign)
        self.assertIn(send, waiting)
        request.state = "sending"
        self.assertIn(send, self._to_assign()[0])
        send.local_state = "testing"
        fetch = self._to_processing(request)
        to_assign, waiting = self._to_assign()
        self.assertNotIn(fetch, to_assign)
        self.assertIn(fetch, waiting)
        request.state = "fetching"
        self.assertIn(fetch, self._to_assign()[0])

    def test_cron_asks_upgrade_odoo_com_once_per_run(self):
        request = self._queue(self._root())
        fetch = self._to_processing(request)
        with self._odoo_answers({"result": {"status": "progress"}}) as calls:
            self.Request._cron_process_queue()
        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        self.assertEqual(url, f"https://{ODOO_HOST}/upgrade/request/status")
        self.assertEqual(kwargs["json"]["params"], {"token": ODOO_TOKEN})
        self.assertTrue(kwargs["timeout"])
        self.assertEqual((request.state, request.odoo_status, fetch.local_state), ("processing", "progress", "pending"))
        self.assertTrue(request.last_check)
        self.assertIn(fetch, self._to_assign()[1])

    def test_cron_lets_the_fetch_build_go_when_the_request_ends(self):
        for status in ("done", "failed"):
            with self.subTest(status=status):
                request = self._queue(self._root())
                fetch = self._to_processing(request)
                with self._odoo_answers({"result": {"status": status}}):
                    self.Request._cron_process_queue()
                self.assertEqual((request.state, request.odoo_status), ("fetching", status))
                self.assertTrue(request.fetch_date)
                self.assertIn(
                    f"Turno de bajada: upgrade.odoo.com terminó el pedido 4242: {status}", self._messages(fetch)
                )
                self.assertIn(fetch, self._to_assign()[0])
                request.state = "done"

    def test_cron_lets_the_fetch_build_go_after_the_process_limit(self):
        request = self._queue(self._root())
        fetch = self._to_processing(request, minutes_ago=ODOO_PROCESS_LIMIT // 60 + 1)
        with self._odoo_answers({"result": {"status": "progress"}}):
            self.Request._cron_process_queue()
        self.assertEqual(request.state, "fetching")
        self.assertTrue(any(f"pasó los {ODOO_PROCESS_LIMIT // 60} min" in m for m in self._messages(fetch)))

    def test_network_error_is_kept_and_asked_again(self):
        request = self._queue(self._root())
        fetch = self._to_processing(request)
        with self._odoo_answers(requests.ConnectionError(f"boom {ODOO_TOKEN}")):
            self.Request._cron_process_queue()
        self.assertEqual(request.state, "processing")
        self.assertIn("No se pudo consultar a upgrade.odoo.com", request.reason)
        self.assertNotIn(ODOO_TOKEN, request.reason)
        self.assertIn(fetch, self._to_assign()[1])
        with self._odoo_answers({"result": {"status": "done"}}):
            self.Request._cron_process_queue()
        self.assertEqual(request.state, "fetching")

    def test_cut_on_arrival_when_the_requests_ahead_do_not_fit(self):
        fit = ODOO_WAIT_LIMIT // ODOO_PASS_TIME
        for _i in range(fit):
            self._queue(self._root())
        self.assertEqual(self._queue(self._root()).state, "queued", f"{fit} ahead still fit")
        origin = self._root()
        request = self._queue(origin)
        self.assertEqual(request.state, "cancelled")
        self.assertFalse(request.send_build_id)
        self.assertEqual(origin.local_result, "ko")
        errors = origin.log_ids.filtered(lambda log: log.level == "ERROR").mapped("message")
        self.assertTrue(errors[0].startswith(f"{fit + 1} adelante en la fila"), errors)
        self.assertIn("Relanzalo más tarde", errors[0])

    def test_request_queued_past_the_wait_limit_is_cancelled(self):
        holder = self._queue(self._root())
        self.Request._cron_process_queue()
        late = self._queue(self._root())
        self.env.cr.execute(
            "UPDATE runbot_upgrade_request SET create_date = %s WHERE id = %s",
            [fields.Datetime.subtract(fields.Datetime.now(), seconds=ODOO_WAIT_LIMIT + 60), late.id],
        )
        late.invalidate_recordset(["create_date"])
        self.Request._cron_process_queue()
        self.assertEqual((holder.state, late.state), ("sending", "cancelled"))
        send = late.send_build_id
        self.assertEqual((send.local_state, send.local_result), ("done", "ko"))
        self.assertIn(
            f"{ODOO_WAIT_LIMIT // 60} min en la fila de upgrade.odoo.com y siguen 1 adelante:"
            f" {holder.origin_build_id.id}. Relanzalo más tarde.",
            self._messages(send),
        )

    def test_build_stuck_with_the_turn_frees_the_queue(self):
        for state in ("sending", "fetching"):
            with self.subTest(state=state):
                stuck = self._queue(self._root())
                self.Request._cron_process_queue()
                if state == "fetching":
                    self._to_processing(stuck)
                    stuck.state = "fetching"
                waiting = stuck.fetch_build_id if state == "fetching" else stuck.send_build_id
                waiting.write({"local_state": "testing", "host": HOST})
                after = self._queue(self._root())
                past = fields.Datetime.subtract(fields.Datetime.now(), seconds=ODOO_TURN_LIMIT - 60)
                stuck.write({"send_date": past, "fetch_date": past})
                self.Request._cron_process_queue()
                self.assertEqual((stuck.state, after.state), (state, "queued"), "still within the limit")
                past = fields.Datetime.subtract(fields.Datetime.now(), seconds=ODOO_TURN_LIMIT + 60)
                stuck.write({"send_date": past, "fetch_date": past})
                self.Request._cron_process_queue()
                self.assertEqual((stuck.state, after.state), ("failed", "sending"))
                self.assertEqual(waiting.local_result, "ko")
                self.assertTrue(
                    self.env["runbot.host.message"].search([("build_id", "=", waiting.id), ("message", "=", "kill")])
                )
                after.write({"state": "done", "end_date": fields.Datetime.now()})

    def test_dead_send_build_frees_the_queue(self):
        holder = self._queue(self._root())
        self.Request._cron_process_queue()
        dead = self._queue(self._root())
        dead.send_build_id.write({"local_state": "done", "local_result": "killed"})
        holder.send_build_id.write({"local_state": "done", "local_result": "ko"})
        self.Request._cron_process_queue()
        self.assertEqual((holder.state, dead.state), ("failed", "failed"))
        self.assertIn(str(dead.send_build_id.id), dead.reason)

    def test_rebuild_of_the_fase_a_cancels_its_request(self):
        orchestrator = self._root()
        origin = orchestrator._add_child({})
        request = self._queue(origin)
        origin.local_state = "done"
        origin._rebuild()
        self.Request._cron_process_queue()
        self.assertEqual(request.state, "cancelled")
        self.assertEqual(request.send_build_id.local_result, "skipped")

    def test_rebuild_of_the_root_cancels_its_request(self):
        origin = self._root()
        request = self._queue(origin)
        fetch = self._to_processing(request)
        origin.local_state = "done"
        origin._rebuild()
        with self._odoo_answers():
            self.Request._cron_process_queue()
        self.assertEqual(request.state, "cancelled")
        self.assertEqual((fetch.local_state, fetch.local_result), ("done", "skipped"))
