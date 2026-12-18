import requests
from odoo import api, fields, models

ODOO_WAIT_LIMIT = 60 * 60
# Estimated length of one pass through upgrade.odoo.com, to cut on arrival when the queue is too long.
ODOO_PASS_TIME = 20 * 60
# A normal upgrade takes 15 to 25 min: past this, the fetch build goes to see what happened.
ODOO_PROCESS_LIMIT = 45 * 60
ODOO_API_TIMEOUT = 30
# Past this, the build that holds the turn is taken as lost (a dead host, a stuck builder): it is longer than
# the longest step, get-db-from-odoo (2 h), plus the wait for a free slot.
ODOO_TURN_LIMIT = 3 * 60 * 60
ODOO_PENDING_STATUSES = ("pending", "progress")
# The request holds the turn in these states: its database is on its way to upgrade.odoo.com, there or back.
ACTIVE_STATES = ("sending", "processing", "fetching")
QUEUE_STATES = ("queued", *ACTIVE_STATES)
# A child copies the host of a parent that keeps it: the builds of the chain take any host.
ANY_HOST = {"host": False, "keep_host": False}
# A held build waits for its turn and takes no slot: runbot assigns only pending builds, and the parent of a waiting
# build has not ended.
HELD_BUILD = {**ANY_HOST, "local_state": "waiting", "global_state": "waiting"}
QUEUE_LOG = "queue-odoo-upgrade"
QUEUE_CRON = "runbot_upgrade.ir_cron_process_odoo_queue"


class RunbotUpgradeRequest(models.Model):
    """A turn at upgrade.odoo.com, which runs one request at a time: a new one archives the one in progress.

    The requests take the turn by order of arrival (``id``). The origin build prepares the database, the send build
    sends it, the fetch build brings it back and the Fase B tests it on the target version. The origin build creates
    the other three when it queues, as its children, held (HELD_BUILD): the cron makes the send and fetch builds
    pending, and the fetch build lets the Fase B go.
    """

    _name = "runbot.upgrade.request"
    _description = "Request to upgrade.odoo.com"
    _order = "id desc"

    origin_build_id = fields.Many2one("runbot.build", "Origin build", required=True, index=True, ondelete="cascade")
    send_build_id = fields.Many2one("runbot.build", "Send build", index="btree_not_null", ondelete="set null")
    fetch_build_id = fields.Many2one("runbot.build", "Fetch build", index="btree_not_null", ondelete="set null")
    fase_b_build_id = fields.Many2one("runbot.build", "Fase B build", index="btree_not_null", ondelete="set null")
    version_id = fields.Many2one(related="origin_build_id.version_id", store=True)
    state = fields.Selection(
        [
            ("queued", "Queued"),
            ("sending", "Sending"),
            ("processing", "Processing"),
            ("fetching", "Fetching"),
            ("done", "Done"),
            ("failed", "Failed"),
            ("cancelled", "Cancelled"),
        ],
        default="queued",
        required=True,
        index=True,
    )
    send_date = fields.Datetime("Turn given")
    sent_date = fields.Datetime("Sent")
    fetch_date = fields.Datetime("Fetch released")
    end_date = fields.Datetime("Ended")
    odoo_request_id = fields.Char("Odoo request")
    odoo_token = fields.Char("Odoo token", groups="base.group_system")
    odoo_host = fields.Char("Odoo host")
    odoo_status = fields.Char("Odoo status")
    last_check = fields.Datetime("Last check")
    reason = fields.Text()

    _one_active = models.UniqueIndex(
        "((true)) WHERE state IN ('sending', 'processing', 'fetching')",
        "upgrade.odoo.com runs one request at a time.",
    )

    @api.model
    def _get_queue(self):
        return self.search([("state", "in", QUEUE_STATES)], order="id")

    @api.model
    def _trigger_queue(self):
        self.env.ref(QUEUE_CRON).sudo()._trigger()

    @api.model
    def _enqueue(self, origin):
        """Put the build ``origin`` in the queue, or cut it on arrival if the requests ahead would not finish
        in ODOO_WAIT_LIMIT. Return the new request, queued or cancelled."""
        ahead = self._get_queue()
        names = ", ".join(str(build_id) for build_id in ahead.origin_build_id.ids)
        if len(ahead) * ODOO_PASS_TIME > ODOO_WAIT_LIMIT:
            message = (
                f"{len(ahead)} adelante en la fila de upgrade.odoo.com, no entran en {ODOO_WAIT_LIMIT // 60} min:"
                f" {names}. Relanzalo más tarde."
            )
            origin._log(QUEUE_LOG, message, level="ERROR")
            return self.create(
                {
                    "origin_build_id": origin.id,
                    "state": "cancelled",
                    "end_date": fields.Datetime.now(),
                    "reason": message,
                }
            )
        request = self.create({"origin_build_id": origin.id})
        if ahead:
            origin._log(QUEUE_LOG, f"Lugar {len(ahead) + 1} en la fila de upgrade.odoo.com, adelante: {names}")
        else:
            origin._log(QUEUE_LOG, "Lugar 1 en la fila de upgrade.odoo.com: no hay nadie adelante")
        if not ahead.filtered(lambda r: r.state in ACTIVE_STATES):
            self._trigger_queue()
        return request

    @api.model
    def _cron_process_queue(self):
        self._get_queue()._close_dropped_chains()
        for request in self.search([("state", "=", "processing")]):
            request._check_odoo_status()
        if not self.search_count([("state", "in", ACTIVE_STATES)]):
            self.search([("state", "=", "queued")], order="id", limit=1)._give_turn()
        self._cancel_late_requests()
        self._skip_dead_builds()

    def _close_dropped_chains(self):
        """Take out of the queue the requests whose chain nobody waits for: a Rebuild of the origin build or of a
        build above it, a Kill of the build that waits for the turn, of the fetch build or of one above them, a build
        that ended before the request moved on, or one that held the turn past ODOO_TURN_LIMIT."""
        now = fields.Datetime.now()
        for request in self:
            if request.state in ("processing", "fetching"):
                waiting = request.fetch_build_id
            else:
                waiting = request.send_build_id
            chain = request.origin_build_id.ancestors
            if any(chain.mapped("orphan_result")) or not chain[:1].slot_ids:
                request.write({"state": "cancelled", "end_date": now, "reason": "La Fase A se relanzó"})
                if waiting.local_state == "waiting":
                    waiting._skip()
            elif not waiting or waiting.local_state == "done":
                request.write(
                    {
                        "state": "failed",
                        "end_date": now,
                        "reason": f"El build {waiting.id} terminó sin que el pedido avanzara ({request.state})",
                    }
                )
            elif request._is_killed(waiting | request.fetch_build_id):
                reason = "Se mató el build desde runbot"
                request.write({"state": "cancelled", "end_date": now, "reason": reason})
                held = (waiting | request.fetch_build_id).filtered(lambda build: build.local_state == "waiting")
                held.write({"local_state": "done", "local_result": "killed"})
                if waiting.local_state != "done":
                    # The kill came while the cron gave the turn: runbot still saw a held build.
                    waiting._ask_kill(message=reason)
            elif request.state in ("sending", "fetching"):
                since = request.send_date if request.state == "sending" else request.fetch_date
                if since and (now - since).total_seconds() > ODOO_TURN_LIMIT:
                    reason = (
                        f"El build {waiting.id} tuvo el turno más de {ODOO_TURN_LIMIT // 3600} h sin terminar"
                        f" ({request.state}): se libera la fila"
                    )
                    request.write({"state": "failed", "end_date": now, "reason": reason})
                    waiting._log(QUEUE_LOG, reason, level="ERROR")
                    # Before the kill: a killed build is not ko, and it never runs its notify-nightly-ko step.
                    waiting._notify_nightly_ko()
                    waiting._ask_kill(message=reason)

    @api.model
    def _skip_dead_builds(self):
        """Skip the held builds that nothing will let go: the cron lets the send build go while the request is queued
        and the fetch build while it is processing, and the fetch build lets the Fase B go in its last step. A build
        left waiting keeps the origin build waiting, and the orchestrator above it. A skipped Fase B leaves the result
        of the origin build: the build that failed before it gives it."""
        held = self.search(
            [
                "|",
                "|",
                ("send_build_id.local_state", "=", "waiting"),
                ("fetch_build_id.local_state", "=", "waiting"),
                ("fase_b_build_id.local_state", "=", "waiting"),
            ]
        )
        dead = self.env["runbot.build"]
        for request in held:
            if request.state != "queued":
                dead |= request.send_build_id
            if request.state not in ("queued", "sending", "processing"):
                dead |= request.fetch_build_id
        dead = dead.filtered(lambda build: build.local_state == "waiting")
        dead._skip()
        fase_b = held.filtered(lambda request: request.fetch_build_id.local_state == "done").fase_b_build_id
        fase_b = fase_b.filtered(lambda build: build.local_state == "waiting")
        fase_b.orphan_result = True
        fase_b._skip()

    def _is_killed(self, build):
        """Whether someone killed ``build`` or one above it. Runbot kills only pending, testing and running
        builds: for a held one, all it leaves is the log entry. A kill older than the origin build does not count: the
        origin build was rebuilt later, below a killed build."""
        self.ensure_one()
        return bool(
            self.env["ir.logging"]
            .sudo()
            .search_count(
                [
                    ("build_id", "in", build.ancestors.ids),
                    ("func", "=", "_ask_kill"),
                    ("create_date", ">=", self.origin_build_id.create_date),
                ],
                limit=1,
            )
        )

    def _check_odoo_status(self):
        """Ask upgrade.odoo.com once how the request goes, and let the fetch build go when the request ended or
        has taken longer than ODOO_PROCESS_LIMIT."""
        self.ensure_one()
        now = fields.Datetime.now()
        token = self.sudo().odoo_token or ""
        values = {"last_check": now}
        status = False
        try:
            response = requests.post(
                f"https://{self.odoo_host}/upgrade/request/status",
                json={"jsonrpc": "2.0", "method": "not_used", "id": "not_used", "params": {"token": token}},
                timeout=ODOO_API_TIMEOUT,
            )
            response.raise_for_status()
            status = (response.json().get("result") or {}).get("status")
            if not status:
                raise ValueError("the answer has no status")
            values["odoo_status"] = status
        except Exception as e:
            reason = f"No se pudo consultar a upgrade.odoo.com: {e}"
            values["reason"] = reason.replace(token, "***") if token else reason
        late = self.sent_date and (now - self.sent_date).total_seconds() > ODOO_PROCESS_LIMIT
        if (status and status not in ODOO_PENDING_STATUSES) or late:
            values.update(state="fetching", fetch_date=now)
            if status and status not in ODOO_PENDING_STATUSES:
                message = f"upgrade.odoo.com terminó el pedido {self.odoo_request_id}: {status}"
            else:
                message = f"el pedido {self.odoo_request_id} pasó los {ODOO_PROCESS_LIMIT // 60} min ({status or 'sin respuesta'})"
            self.fetch_build_id._log(QUEUE_LOG, f"Turno de bajada: {message}")
            self.fetch_build_id.local_state = "pending"
        self.write(values)

    def _end(self, state, reason):
        """Take the request out of the queue and wake the cron to give the turn to the next one."""
        self.write({"state": state, "end_date": fields.Datetime.now(), "reason": reason or False})
        self._trigger_queue()

    def _give_turn(self):
        for request in self:
            now = fields.Datetime.now()
            request.write({"state": "sending", "send_date": now})
            waited = int((now - request.create_date).total_seconds() // 60)
            request.send_build_id._log(
                QUEUE_LOG, f"Turno de envío a upgrade.odoo.com después de {waited} min en la fila"
            )
            request.send_build_id.local_state = "pending"

    @api.model
    def _cancel_late_requests(self):
        """Cancel the requests queued for longer than ODOO_WAIT_LIMIT, with an error in their send build."""
        now = fields.Datetime.now()
        queue = self._get_queue()
        for request in queue.filtered(lambda r: r.state == "queued"):
            if (now - request.create_date).total_seconds() <= ODOO_WAIT_LIMIT:
                continue
            ahead = queue.filtered(lambda r: r.id < request.id and r.state in QUEUE_STATES)
            names = ", ".join(str(build_id) for build_id in ahead.origin_build_id.ids)
            message = (
                f"{ODOO_WAIT_LIMIT // 60} min en la fila de upgrade.odoo.com y siguen {len(ahead)} adelante: {names}."
                " Relanzalo más tarde."
            )
            request.write({"state": "cancelled", "end_date": now, "reason": message})
            build = request.send_build_id
            build._log(QUEUE_LOG, message, level="ERROR")
            if build.local_state == "waiting":
                build.local_state = "done"
            # The send build never runs its notify-nightly-ko step.
            build._notify_nightly_ko()
