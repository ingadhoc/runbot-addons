from odoo import models


class Runbot(models.AbstractModel):
    _inherit = "runbot.runbot"

    def _get_build_to_assign(self):
        priority_builds, normal_builds, scheduled_builds, waiting_builds = super()._get_build_to_assign()
        # A pending build without a host takes no slot: the queue to upgrade.odoo.com lets it go on its turn.
        held = self.env["runbot.upgrade.request"].sudo()._get_held_builds()
        held &= priority_builds | normal_builds | scheduled_builds
        return priority_builds - held, normal_builds - held, scheduled_builds - held, waiting_builds | held
