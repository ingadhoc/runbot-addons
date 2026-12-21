import json
import logging

import requests
from odoo import fields, models

_logger = logging.getLogger(__name__)


class RunbotVersion(models.Model):
    _inherit = "runbot.version"

    modules_auto_install_enabled = fields.Text(
        readonly=True,
        help="Comma-separated modules forced to auto-install for this version. "
        "Synced daily from the provider (adhoc.module.module) and injected into "
        "each build's odoorc so builds match client bases.",
    )
    modules_auto_install_disabled = fields.Text(
        readonly=True,
        help="Comma-separated modules whose auto-install is disabled for this version. "
        "Synced daily from the provider (adhoc.module.module) and injected into "
        "each build's odoorc so builds match client bases.",
    )
    adhoc_modules_data = fields.Text(
        readonly=True,
        prefetch=False,
        help="JSON with the data of each module (support type, category, extra lines) for this "
        "version. Synced daily from the provider (adhoc.module.module) and written into each "
        "build so builds match client bases.",
    )

    def _cron_sync_provider_data(self):
        """Sync each version's auto-install policy and modules data from the
        provider. On error the previous value is kept."""
        provider_url = self.env["ir.config_parameter"].get_param("runbot_ux.provider_url")
        token = self.env["ir.config_parameter"].get_param("runbot_ux.provider_token")
        if not provider_url or not token:
            _logger.warning("runbot_ux: provider_url/token not configured; skipping provider sync")
            return

        for version in self.search([("name", "!=", "master")]):
            result = version._post_to_provider(provider_url, token)
            if result is not None:
                auto_install = result.get("auto_install", {})
                version.write(
                    {
                        "modules_auto_install_enabled": ",".join(auto_install.get("enabled", [])),
                        "modules_auto_install_disabled": ",".join(auto_install.get("disabled", [])),
                        "adhoc_modules_data": json.dumps(result.get("modules", {})),
                    }
                )

    def _post_to_provider(self, provider_url, token):
        """Return the provider data for this version, or None on error."""
        self.ensure_one()
        try:
            response = requests.post(
                provider_url.rstrip("/") + "/saas_provider/get_runbot_data",
                json={"jsonrpc": "2.0", "method": "call", "params": {"major_version": self.name}},
                headers={"token": token},
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            if "result" not in payload:
                raise ValueError(payload.get("error") or "no result in the response")
            result = payload["result"]
            if result.get("error"):
                raise ValueError(result["error"])
        except Exception as e:
            _logger.warning("runbot_ux: could not sync provider data for %s: %s", self.name, e)
            return None
        return result
