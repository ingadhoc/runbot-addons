##############################################################################
# For copyright and license notices, see __manifest__.py file in module root
# directory
##############################################################################

from odoo import fields, models


class Repository(models.Model):
    _inherit = "runbot_merge.repository"

    group_id = fields.Many2one(default=lambda self: self.env.ref("runbot_merge_ux.group_viewer"))
