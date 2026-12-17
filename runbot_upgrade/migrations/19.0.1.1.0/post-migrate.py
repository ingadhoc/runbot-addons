from odoo import SUPERUSER_ID, api

FASE_A_CONFIG = "Upgarde db"
# Steps that leave the origin build: they go to the send and fetch builds, or have no use any more.
DROPPED_STEPS = [
    "runbot_upgrade.build_config_step_odoo_send",
    "runbot_upgrade.build_config_step_odoo_fetch",
    "runbot_upgrade.build_config_step_normalize_dump",
    "runbot_upgrade.build_config_step_upload_dump_release",
    "runbot_upgrade.build_config_step_spawn_fase_b",
]
DROPPED_STEP_NAMES = ["wait-odoo-turno"]
QUEUE_SEQUENCE = 102
NOTIFY_SEQUENCE = 110


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    config = env["runbot.build.config"].search([("name", "=", FASE_A_CONFIG)], limit=1)
    if not config:
        return
    dropped = env["runbot.build.config.step"].search([("name", "in", DROPPED_STEP_NAMES)])
    for xmlid in DROPPED_STEPS:
        dropped |= env.ref(xmlid)
    # A step that the pre-migrate could not adopt keeps its name: the origin build would send too.
    dropped |= (
        env["runbot.build.config.step"].with_context(active_test=False).search([("name", "in", dropped.mapped("name"))])
    )
    config.step_order_ids.filtered(lambda order: order.step_id in dropped).unlink()
    queue = env.ref("runbot_upgrade.build_config_step_odoo_queue")
    if queue not in config.step_order_ids.step_id:
        env["runbot.build.config.step.order"].create(
            {"config_id": config.id, "step_id": queue.id, "sequence": QUEUE_SEQUENCE}
        )
    notify = env.ref("runbot_upgrade.build_config_step_notify_nightly_ko")
    config.step_order_ids.filtered(lambda order: order.step_id == notify).sequence = NOTIFY_SEQUENCE
