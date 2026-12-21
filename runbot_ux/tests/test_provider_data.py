import configparser
import json
import os
import tempfile
from unittest.mock import MagicMock, patch

from odoo.addons.runbot.tests.common import RunbotCase
from odoo.tests import tagged

_PROVIDER_DATA = {
    "auto_install": {"enabled": ["mod_on"], "disabled": ["mod_off"]},
    "modules": {
        "categs_data": [{"name": "Categ"}, {"name": "Other categ"}],
        "modules_data": [
            {"name": "mod_on", "adhoc_category_name": "Categ", "support_type": "supported"},
            {"name": "p13n_other", "adhoc_category_name": "Other categ", "support_type": "supported"},
        ],
    },
}
# Only mod_on is in the build
_BUILD_MODULES_DATA = {
    "categs_data": [{"name": "Categ"}],
    "modules_data": [{"name": "mod_on", "adhoc_category_name": "Categ", "support_type": "supported"}],
}


@tagged("-at_install", "post_install")
class TestProviderData(RunbotCase):
    """Builds get the provider data of their version: auto-install lists and modules data."""

    def setUp(self):
        # RunbotCase patches os.mkdir, so the build dir is created before it starts
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        super().setUp()
        # RunbotCase makes os.path.exists always true; the data file is written only if missing
        self.stop_patcher("file_exist")
        params = self.env["ir.config_parameter"].sudo()
        params.set_param("runbot_ux.provider_url", "https://provider.example.com")
        params.set_param("runbot_ux.provider_token", "token")
        self.build = self.Build.create({"params_id": self.base_params.id})
        self.rc_path = os.path.join(self.tmp_dir.name, ".odoorc")
        with open(self.rc_path, "w") as rc_file:
            rc_file.write("[options]\nlog_handler = :INFO\n")
        self.startPatcher(
            patch.object(type(self.build), "_path", lambda build, *p: os.path.join(self.tmp_dir.name, *p))
        )
        self.startPatcher(
            patch.object(
                type(self.build),
                "_list_available_modules",
                lambda build: iter([(None, "", "mod_on", "__manifest__.py")]),
            )
        )

    def _sync(self, response):
        with patch("odoo.addons.runbot_ux.models.runbot_version.requests.post", return_value=response):
            self.Version._cron_sync_provider_data()

    def test_build_gets_the_provider_data_of_its_version(self):
        version = self.base_params.version_id
        with self.subTest("the cron keeps the provider data on the version"):
            self._sync(MagicMock(json=lambda: {"result": _PROVIDER_DATA}))
            self.assertEqual(version.modules_auto_install_enabled, "mod_on")
            self.assertEqual(json.loads(version.adhoc_modules_data), _PROVIDER_DATA["modules"])

        with self.subTest("the build gets the lists and the data of its own modules only"):
            self.build._inject_provider_config()
            parser = configparser.RawConfigParser()
            parser.read(self.rc_path)
            # base_params is a 13.0 version, which reads the flat [options] keys
            self.assertEqual(parser.get("options", "modules_auto_install_enabled"), "mod_on")
            self.assertEqual(parser.get("options", "modules_auto_install_disabled"), "mod_off")
            self.assertEqual(parser.get("options", "log_handler"), ":INFO")
            self.assertEqual(
                parser.get("saas_client_adhoc", "modules_data_file"), "/data/build/adhoc_modules_data.json"
            )
            with open(os.path.join(self.tmp_dir.name, "adhoc_modules_data.json")) as data_file:
                self.assertEqual(json.load(data_file), _BUILD_MODULES_DATA)

        for label, payload, message in (
            ("rejects the token", {"result": {"error": "Unauthorized"}}, "Unauthorized"),
            ("has an internal error", {"error": {"message": "Odoo Server Error"}}, "Odoo Server Error"),
        ):
            with self.subTest(f"if the provider {label}, the version keeps the last data"):
                with self.assertLogs("odoo.addons.runbot_ux.models.runbot_version", "WARNING") as logs:
                    self._sync(MagicMock(json=lambda payload=payload: payload))
                self.assertIn(message, logs.output[0])
                self.assertEqual(version.modules_auto_install_enabled, "mod_on")
                self.assertEqual(json.loads(version.adhoc_modules_data), _PROVIDER_DATA["modules"])
