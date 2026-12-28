import json
import os
import shutil
import tempfile
from unittest.mock import patch

import requests
from odoo.addons.runbot.tests.common import RunbotCase
from odoo.tests import tagged

from ..models.runbot_build import DELETE_FAILED, NIGHTLY_TRIGGER

TOKEN = "ghp_not_a_real_token"
API = "https://api.example.com/repos/base/odoo"
UPLOAD = "https://uploads.example.com/repos/base/odoo/releases/7/assets"


def _response(status, payload=None):
    response = requests.Response()
    response.status_code = status
    response.reason = f"GitHub says {status}"
    response._content = json.dumps(payload or {}).encode()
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
        nightly = self.Trigger.create(
            {
                "name": NIGHTLY_TRIGGER,
                "repo_ids": [(4, self.repo_odoo.id)],
                "config_id": self.default_config.id,
                "project_id": self.project.id,
            }
        )
        # A fetch build of 19.0 uploads to the release of its target version, base-20.0.
        params = self.base_params.copy({"version_id": self.Version._get("19.0"), "trigger_id": nightly.id})
        # The fetch build of the nightly chain: below the build that the nightly trigger starts.
        self.build = self.Build.create({"params_id": params.id})._add_child({})
        self.build.local_result = "ok"
        self.zip_path = self.build._path("logs", f"{self.build.dest}-upgraded.zip")
        # RunbotCase makes every path exist; the dump here is a real file.
        self.stop_patcher("file_exist")
        self.stop_patcher("isfile")
        os.makedirs(os.path.dirname(self.zip_path))
        self.origin_zip_path = self.build._path("logs", f"{self.build.dest}-origin.zip")
        for path in (self.zip_path, self.origin_zip_path):
            with open(path, "wb") as dump:
                dump.write(b"zip")

    def _upload(self, *responses):
        """Run the upload against GitHub answering ``responses`` in order; return the calls."""
        calls = []
        answers = iter(responses)

        def request(method, url, **kwargs):
            calls.append((method, url, kwargs))
            return next(answers)

        with (
            patch.object(requests.Session, "request", side_effect=request),
            patch("odoo.addons.runbot_upgrade.models.runbot_build.DUMP_RELEASE_REPO", "base/odoo"),
        ):
            self.result = self.build._upload_dump_to_release()
        self.messages = self.build.log_ids.mapped("message")
        return calls

    def test_replaces_the_dumps_of_earlier_builds_only(self):
        release = _release(
            [
                {"id": 70, "name": "base-20.0-1.zip"},
                {"id": 71, "name": "notes.txt"},
                {"id": 72, "name": "base-20.0-1.zip.bak"},
                {"id": 73, "name": "base-20.0-1-origin.zip"},
            ]
        )
        one_dump = [_response(200, release), _response(201), _response(204)]
        calls = self._upload(*one_dump, *one_dump)
        self.assertTrue(self.result)
        self.assertEqual(
            [(method, url) for method, url, _kwargs in calls],
            [
                ("GET", f"{API}/releases/tags/base-20.0"),
                ("POST", UPLOAD),
                ("DELETE", f"{API}/releases/assets/70"),
                ("GET", f"{API}/releases/tags/base-20.0"),
                ("POST", UPLOAD),
                ("DELETE", f"{API}/releases/assets/73"),
            ],
        )
        uploads = [
            (kwargs["params"]["name"], kwargs["data"].name) for method, _url, kwargs in calls if method == "POST"
        ]
        self.assertEqual(
            uploads,
            [
                (f"base-20.0-{self.build.id}.zip", self.zip_path),
                (f"base-20.0-{self.build.id}-origin.zip", self.origin_zip_path),
            ],
        )
        self.assertEqual(calls[1][2]["headers"], {"Content-Type": "application/zip"})

    def test_missing_origin_dump_keeps_the_upgraded_one_and_the_build_green(self):
        os.remove(self.origin_zip_path)
        release = _release([{"id": 73, "name": "base-20.0-1-origin.zip"}])
        calls = self._upload(_response(200, release), _response(201), _response(200, release))
        self.assertFalse(self.result)
        self.assertEqual([method for method, _url, _kwargs in calls], ["GET", "POST", "GET"])
        self.assertTrue(any(m.startswith("Dump uploaded") for m in self.messages))
        # The prefix that notify-nightly-ko looks for.
        self.assertTrue(
            any(m.startswith(f"Could not upload base-20.0-{self.build.id}-origin.zip") for m in self.messages)
        )
        self.assertEqual((self.build.local_result, set(self.build.log_ids.mapped("level"))), ("ok", {"INFO"}))

    def test_creates_the_release_when_missing(self):
        calls = self._upload(
            _response(404),
            _response(201, _release([])),
            _response(201),
            _response(200, _release([])),
            _response(201),
        )
        self.assertTrue(self.result)
        self.assertEqual(calls[1][:2], ("POST", f"{API}/releases"))
        self.assertEqual(calls[1][2]["json"], {"tag_name": "base-20.0", "name": "base-20.0", "prerelease": True})
        self.assertEqual(calls[2][:2], ("POST", UPLOAD))

    def test_rejected_upload_keeps_the_build_green_and_the_previous_dump(self):
        calls = self._upload(
            _response(200, _release([{"id": 70, "name": "base-20.0-1.zip"}])),
            # A body that echoes the token across the 300-character cut, so the log must hide all of it.
            _response(403, {"message": f"{'x' * 250} Resource not accessible by {TOKEN}"}),
        )
        self.assertFalse(self.result)
        # The origin dump is not uploaded either: the release keeps the earlier pair.
        self.assertEqual([method for method, _url, _kwargs in calls], ["GET", "POST"])
        self.assertEqual(self.build.local_result, "ok")
        self.assertEqual(set(self.build.log_ids.mapped("level")), {"INFO"})
        self.assertTrue(any("Contents: write" in m and "***" in m for m in self.messages), self.messages)
        self.assertFalse([m for m in self.messages if TOKEN[:5] in m], self.messages)

    def test_failed_cleanup_reports_how_many_dumps_are_left(self):
        calls = self._upload(
            _response(200, _release([{"id": 70, "name": "base-20.0-1.zip"}, {"id": 72, "name": "base-20.0-2.zip"}])),
            _response(201),
            _response(404),
            _response(204),
            _response(200, _release([])),
            _response(201),
        )
        self.assertTrue(self.result)
        # One failed delete does not stop the others.
        self.assertEqual([url for method, url, _kwargs in calls if method == "DELETE"][-1], f"{API}/releases/assets/72")
        self.assertTrue(any(m.startswith("Dump uploaded") for m in self.messages))
        left = [m for m in self.messages if m.startswith(f"{DELETE_FAILED}: 1 left")]
        self.assertTrue(left and "base-20.0-1.zip" in left[0], self.messages)
        self.assertEqual((self.build.local_result, set(self.build.log_ids.mapped("level"))), ("ok", {"INFO"}))
        self.assertFalse([m for m in self.messages if "Contents: write" in m])

    def test_nothing_to_upload_unless_the_build_is_green(self):
        self.build.local_result = "ko"
        self.assertEqual(self._upload(), [])
        self.assertFalse(self.result)
        self.assertEqual(self.messages, ["Nothing uploaded: the build is ko"])

    def test_the_step_calls_the_upload(self):
        step = self.env.ref("runbot_upgrade.build_config_step_upload_dump_release")
        with patch.object(type(self.build), "_upload_dump_to_release", autospec=True) as upload:
            step._run_python(self.build)
        upload.assert_called_once_with(self.build)

    def test_nothing_to_upload_out_of_the_nightly(self):
        orchestrator = self.Build.create({"params_id": self.base_params.id})
        self.build.write({"parent_id": orchestrator.id})
        self.assertEqual(self._upload(), [])
        self.assertFalse(self.result)
        self.assertEqual(self.messages, ["Nothing uploaded: not the nightly"])

    def test_nothing_to_upload_without_the_dump(self):
        os.remove(self.zip_path)
        self.assertEqual(self._upload(), [])
        self.assertFalse(self.result)
