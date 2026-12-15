import os
import re

from odoo import models
from odoo.addons.runbot.common import make_github_session

API_TIMEOUT = 30
# The step runs inside the builder loop: no other build of the host moves while it uploads.
UPLOAD_TIMEOUT = 120
DUMP_RELEASE_REPO = "ingadhoc/odoo-upgrade"
# notify-nightly-ko looks for this prefix: the dumps pile up in the release.
DELETE_FAILED = "Could not delete the earlier dumps"


class RunbotBuild(models.Model):
    _inherit = "runbot.build"

    def _upload_dump_to_release(self):
        """Upload logs/<dest>-upgraded.zip of a green Fase A to the GitHub release base-<target version> of
        DUMP_RELEASE_REPO, creating the release if needed, and delete the dumps of earlier builds.

        Called by the upload-dump-release step. It never raises and logs at INFO level:
        a WARNING would turn the build to warn, and Fase B only takes green builds.
        """
        self.ensure_one()
        func = "upload_dump_to_release"
        if self.local_result != "ok":
            self._log(func, f"Nothing uploaded: the build is {self.local_result}")
            return False
        version = self.params_id.version_id.name
        try:
            # The Fase A runs on the source version, as in spawn-fase-b.
            tag = f"base-{int(float(version)) + 1}.0"
        except ValueError:
            self._log(func, f"Nothing uploaded: version {version} has no next version")
            return False
        zip_path = self._path("logs", f"{self.dest}-upgraded.zip")
        if not os.path.isfile(zip_path):
            self._log(func, f"Nothing uploaded: {os.path.basename(zip_path)} does not exist")
            return False
        owner, _sep, repo_name = DUMP_RELEASE_REPO.partition("/")
        remote = (
            self.env["runbot.remote"]
            .sudo()
            .search([("owner", "=", owner), ("repo_name", "=", repo_name), ("token", "!=", False)], limit=1)
        )
        if not remote:
            self._log(func, f"Nothing uploaded: no remote of {DUMP_RELEASE_REPO} has a token")
            return False

        session = make_github_session(remote.token)
        api_url = f"https://api.{remote.repo_domain}/repos/{DUMP_RELEASE_REPO}"
        asset_name = f"{tag}-{self.id}.zip"
        try:
            response = session.get(f"{api_url}/releases/tags/{tag}", timeout=API_TIMEOUT)
            if response.status_code == 404:
                response = session.post(
                    f"{api_url}/releases",
                    json={"tag_name": tag, "name": tag, "prerelease": True},
                    timeout=API_TIMEOUT,
                )
            response.raise_for_status()
            release = response.json()
            with open(zip_path, "rb") as dump:
                response = session.post(
                    release["upload_url"].split("{")[0],
                    params={"name": asset_name},
                    data=dump,
                    headers={"Content-Type": "application/zip"},
                    timeout=UPLOAD_TIMEOUT,
                )
            response.raise_for_status()
        except Exception as e:
            message = f"Could not upload the dump to the release {tag} of {DUMP_RELEASE_REPO}: {e}"
            response = getattr(e, "response", None)
            if response is not None:
                # Hide the token before cutting: a cut token would no longer match.
                message += f"\n{response.text.replace(remote.token, '***')[:300]}"
                if response.status_code in (401, 403, 404):
                    message += (
                        f"\nThe token of the {DUMP_RELEASE_REPO} remote must be able to write in the repo: classic with"
                        " the `repo` scope or fine-grained with `Contents: write`."
                    )
            self._log(func, message.replace(remote.token, "***"))
            return False
        self._log(func, f"Dump uploaded to the release {tag} of {DUMP_RELEASE_REPO} as {asset_name}")
        # Earlier builds' dumps, and the empty one a failed upload can leave (GitHub 502). Other files stay.
        left, error = [], None
        for asset in release["assets"]:
            if not re.fullmatch(rf"{re.escape(tag)}-\d+\.zip", asset["name"]):
                continue
            try:
                session.delete(f"{api_url}/releases/assets/{asset['id']}", timeout=API_TIMEOUT).raise_for_status()
            except Exception as e:
                left.append(asset["name"])
                error = e
        if left:
            message = f"{DELETE_FAILED}: {len(left)} left in the release {tag} of {DUMP_RELEASE_REPO} ({', '.join(left)}): {error}"
            self._log(func, message.replace(remote.token, "***"))
        return True
