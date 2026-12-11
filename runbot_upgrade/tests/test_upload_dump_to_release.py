import json
import os
import shutil
import tempfile
from unittest.mock import patch

import requests
from odoo.addons.runbot.tests.common import RunbotCase
from odoo.tests import tagged

TOKEN = "ghp_not_a_real_token"
API = "https://api.example.com/repos/base/odoo"
UPLOAD = "https://uploads.example.com/repos/base/odoo/releases/7/assets"


def _response(status, payload=None, headers=None):
    response = requests.Response()
    response.status_code = status
    response.reason = f"GitHub says {status}"
    response._content = json.dumps(payload or {}).encode()
    response.headers.update(headers or {})
    return response


def _release(assets):
    return {"id": 7, "upload_url": UPLOAD + "{?name,label}", "assets": assets}


@tagged("-at_install", "post_install")
class TestUploadDumpToRelease(RunbotCase):
    def setUp(self):
        super().setUp()
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        self.start_patcher("runbot_root", "odoo.addons.runbot.models.runbot.Runbot._root", root)
        self.remote_odoo.token = TOKEN
        self.build = self.Build.create({"params_id": self.base_params.id})
        self.build.local_result = "ok"
        self.zip_path = self.build._path("logs", f"{self.build.dest}-upgraded.zip")
        # RunbotCase makes every path exist; the dump here is a real file.
        self.stop_patcher("file_exist")
        self.stop_patcher("isfile")
        os.makedirs(os.path.dirname(self.zip_path))
        with open(self.zip_path, "wb") as dump:
            dump.write(b"zip")

    def _upload(self, *responses):
        """Run the upload against GitHub answering ``responses`` in order; return the calls."""
        calls = []
        answers = iter(responses)

        def request(method, url, **kwargs):
            calls.append((method, url, kwargs))
            return next(answers)

        with patch.object(requests.Session, "request", side_effect=request):
            self.result = self.build._upload_dump_to_release("base/odoo", "base-20.0")
        self.messages = self.build.log_ids.mapped("message")
        return calls

    def test_replaces_the_assets_of_earlier_builds(self):
        calls = self._upload(
            _response(200, _release([{"id": 70, "name": "base-20.0-1.zip"}])),
            _response(201),
            _response(204),
        )
        self.assertTrue(self.result)
        self.assertEqual(
            [(method, url) for method, url, _kwargs in calls],
            [("GET", f"{API}/releases/tags/base-20.0"), ("POST", UPLOAD), ("DELETE", f"{API}/releases/assets/70")],
        )
        upload = calls[1][2]
        self.assertEqual(upload["params"], {"name": f"base-20.0-{self.build.id}.zip"})
        self.assertEqual(upload["headers"], {"Content-Type": "application/zip"})

    def test_creates_the_release_when_missing(self):
        calls = self._upload(_response(404), _response(201, _release([])), _response(201))
        self.assertTrue(self.result)
        self.assertEqual(calls[1][:2], ("POST", f"{API}/releases"))
        self.assertEqual(calls[1][2]["json"], {"tag_name": "base-20.0", "name": "base-20.0", "prerelease": True})
        self.assertEqual(calls[2][:2], ("POST", UPLOAD))

    def test_rejected_upload_keeps_the_build_green_and_the_previous_dump(self):
        calls = self._upload(
            _response(200, _release([{"id": 70, "name": "base-20.0-1.zip"}])),
            # A body that echoes the token, so the log must hide it.
            _response(403, {"message": f"Resource not accessible by {TOKEN}"}),
        )
        self.assertFalse(self.result)
        self.assertNotIn("DELETE", [method for method, _url, _kwargs in calls])
        self.assertEqual(self.build.local_result, "ok")
        self.assertEqual(set(self.build.log_ids.mapped("level")), {"INFO"})
        self.assertTrue(any("Contents: write" in m and "***" in m for m in self.messages), self.messages)
        self.assertFalse([m for m in self.messages if TOKEN in m])

    def test_failed_cleanup_still_reports_the_upload(self):
        self._upload(
            _response(200, _release([{"id": 70, "name": "base-20.0-1.zip"}])),
            _response(201),
            _response(404),
        )
        self.assertTrue(self.result)
        self.assertTrue(any(m.startswith("Dump uploaded") and "not all deleted" in m for m in self.messages))
        self.assertFalse([m for m in self.messages if "Contents: write" in m])

    def test_nothing_to_upload_without_the_dump(self):
        os.remove(self.zip_path)
        self.assertEqual(self._upload(), [])
        self.assertFalse(self.result)
