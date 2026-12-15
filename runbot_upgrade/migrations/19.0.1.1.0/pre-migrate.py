import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

# Steps that runbot runs today as code written by hand, adopted with their ids so that configs and logs keep them.
ADOPTED_STEPS = {
    "build_config_step_odoo_send": "send-db-to-upgrade",
    "build_config_step_odoo_fetch": "get-db-from-odoo",
    "build_config_step_normalize_dump": "normalize-upgraded-dump",
    "build_config_step_spawn_fase_b": "spawn-fase-b",
    "build_config_step_restore_migration": "restore-migration",
    "build_config_step_notify_nightly_ko": "notify-nightly-ko",
}


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    model_data = env["ir.model.data"]
    for xmlid, name in ADOPTED_STEPS.items():
        if env.ref(f"runbot_upgrade.{xmlid}", raise_if_not_found=False):
            continue
        steps = env["runbot.build.config.step"].with_context(active_test=False).search([("name", "=", name)])
        if len(steps) != 1:
            _logger.warning("%s steps named %s: the module creates its own", len(steps), name)
            continue
        if model_data.search_count([("model", "=", steps._name), ("res_id", "=", steps.id)]):
            _logger.warning("The step %s (%s) already has an xmlid: the module creates its own", name, steps.id)
            continue
        model_data.create(
            {"module": "runbot_upgrade", "name": xmlid, "model": steps._name, "res_id": steps.id, "noupdate": False}
        )
        _logger.info("Step %s (%s) adopted as runbot_upgrade.%s", name, steps.id, xmlid)
