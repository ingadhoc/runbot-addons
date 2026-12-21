from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    # The data file is noupdate: the cron renamed to ir_cron_sync_provider_data leaves the old one behind.
    old_cron = env.ref("runbot_ux.ir_cron_fetch_auto_install_data", raise_if_not_found=False)
    if old_cron:
        # Unlinking a cron keeps its server action (_inherits); the action goes after, as its FK is restrict.
        action = old_cron.ir_actions_server_id
        old_cron.unlink()
        action.unlink()
