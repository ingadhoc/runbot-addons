import os

from odoo import models
from odoo.addons.runbot.common import make_github_session

API_TIMEOUT = 30
UPLOAD_TIMEOUT = 600


class RunbotBuild(models.Model):
    _inherit = "runbot.build"

    def _upload_dump_to_release(self, repo, tag):
        """Upload logs/<dest>-upgraded.zip to the GitHub release ``tag`` of ``repo``
        ("owner/name"), creating the release if needed, and delete the assets of earlier builds.

        Meant for the python code of a config step. It never raises and logs at INFO level:
        a WARNING would turn the build to warn, and Fase B only takes green builds.
        """
        self.ensure_one()
        func = "upload_dump_to_release"
        zip_path = self._path("logs", f"{self.dest}-upgraded.zip")
        owner, _sep, repo_name = repo.partition("/")
        remote = (
            self.env["runbot.remote"]
            .sudo()
            .search([("owner", "=", owner), ("repo_name", "=", repo_name), ("token", "!=", False)], limit=1)
        )
        if not os.path.isfile(zip_path):
            self._log(func, f"Nothing uploaded: {os.path.basename(zip_path)} does not exist")
            return False
        if not remote:
            self._log(func, f"Nothing uploaded: no remote of {repo} has a token")
            return False

        session = make_github_session(remote.token)
        api_url = f"https://api.{remote.repo_domain}/repos/{repo}"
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
            message = f"Could not upload the dump to the release {tag} of {repo}: {e}"
            response = getattr(e, "response", None)
            if response is not None:
                message += f"\n{response.text[:300]}"
                if response.status_code in (401, 403, 404):
                    message += (
                        f"\nThe token of the {repo} remote must be able to write in the repo: classic with"
                        " the `repo` scope or fine-grained with `Contents: write`."
                    )
            self._log(func, message.replace(remote.token, "***"))
            return False
        message = f"Dump uploaded to the release {tag} of {repo} as {asset_name}"
        try:
            # Earlier builds' assets, and the empty one a failed upload can leave (GitHub 502).
            for asset in release["assets"]:
                session.delete(f"{api_url}/releases/assets/{asset['id']}", timeout=API_TIMEOUT).raise_for_status()
        except Exception as e:
            message += f", but the assets of earlier builds were not all deleted: {e}"
        self._log(func, message.replace(remote.token, "***"))
        return True
