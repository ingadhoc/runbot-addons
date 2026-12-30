import json
from contextlib import contextmanager
from unittest.mock import patch

import requests
from odoo import fields
from odoo.addons.runbot.tests.common import RunbotCase

from ..models.runbot_upgrade_request import HELD_BUILD

HOST = "host.runbot.com"
ODOO_HOST = "upgrade-42.odoo.com"
ODOO_TOKEN = "not-a-real-odoo-token"


def odoo_response(payload, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    return response


class UpgradeQueueCase(RunbotCase):
    def setUp(self):
        super().setUp()
        self.Request = self.env["runbot.upgrade.request"]
        self.cron = self.env.ref("runbot_upgrade.ir_cron_process_odoo_queue")
        if not self.env["runbot.host"]._get_host(HOST):
            self.env["runbot.host"].create({"name": HOST})

    def _root(self, **values):
        """A build started by a batch, like the origin build of the nightly or a PR's orchestrator."""
        build = self.Build.create({"params_id": self.base_params.id, "host": HOST, "local_state": "testing", **values})
        self.env["runbot.batch.slot"].create(
            {
                "batch_id": self.dev_batch.id,
                "build_id": build.id,
                "params_id": build.params_id.id,
                "trigger_id": self.trigger_server.id,
                "link_type": "created",
            }
        )
        return build

    def _held_child(self, build):
        return build._add_child(dict(HELD_BUILD))

    def _chain_child(self, origin):
        """A held build of the chain of ``origin``, where the steps leave it."""
        return origin._add_child(
            {
                "config_data": {**origin.params_id.config_data, "origin_build_id": origin.id},
                "parent_id": origin._odoo_chain_parent().id,
                **HELD_BUILD,
            }
        )

    def _queue(self, origin):
        """Queue the build ``origin`` with its send build."""
        request = self.Request._enqueue(origin)
        if request.state == "queued":
            request.send_build_id = self._chain_child(origin)
        return request

    def _to_processing(self, request, minutes_ago=1):
        """The request was sent to upgrade.odoo.com ``minutes_ago`` and its fetch build waits."""
        request.write(
            {
                "state": "processing",
                "sent_date": fields.Datetime.subtract(fields.Datetime.now(), minutes=minutes_ago),
                "odoo_request_id": "4242",
                "odoo_host": ODOO_HOST,
                "odoo_token": ODOO_TOKEN,
                "fetch_build_id": self._chain_child(request.origin_build_id).id,
            }
        )
        return request.fetch_build_id

    def _to_assign(self):
        priority_builds, normal_builds, scheduled_builds, _waiting_builds = self.Runbot._get_build_to_assign()
        return priority_builds | normal_builds | scheduled_builds

    @contextmanager
    def _odoo_answers(self, *answers):
        """upgrade.odoo.com answers ``answers`` in order: a payload, or an exception to raise. Yield the calls."""
        calls = []
        pending = iter(answers)

        def post(url, **kwargs):
            calls.append((url, kwargs))
            answer = next(pending)
            if isinstance(answer, Exception):
                raise answer
            return odoo_response(answer)

        with patch("odoo.addons.runbot_upgrade.models.runbot_upgrade_request.requests.post", side_effect=post):
            yield calls

    def _messages(self, build):
        return build.log_ids.mapped("message")
