import json
import os
import re

import requests
from odoo import fields, models
from odoo.addons.runbot.common import DEFAULT_MAX_FILE_SIZE, make_github_session
from odoo.addons.runbot.container import Command

from .runbot_upgrade_request import HELD_BUILD, ODOO_PROCESS_LIMIT, QUEUE_LOG

API_TIMEOUT = 30
# A call to upgrade.odoo.com that hangs would hold the turn of the whole queue until the step limit.
CURL_TIMEOUTS = "--connect-timeout 30 --max-time 120"
# The upgrade log can be long: cut only when no data arrives, like the client of upgrade.odoo.com.
CURL_DOWNLOAD_TIMEOUTS = "--connect-timeout 30 --speed-limit 1 --speed-time 60"
# The origin zip is optional and the fetch build holds the turn: by default wget retries a dead host for hours.
WGET_ORIGIN_TIMEOUTS = "--timeout=60 --tries=3"
# The step runs inside the builder loop: no other build of the host moves while it uploads.
UPLOAD_TIMEOUT = 120
DUMP_RELEASE_REPO = "ingadhoc/odoo-upgrade"
# notify-nightly-ko looks for this prefix: the dumps pile up in the release.
DELETE_FAILED = "Could not delete the earlier dumps"

SEND_CONFIG = "runbot_upgrade.build_config_odoo_send"
FETCH_CONFIG = "runbot_upgrade.build_config_odoo_fetch"
SEND_LOG = "send-db-to-upgrade"
FETCH_LOG = "get-db-from-odoo"
NO_TURN = "El build %s no tiene el turno de upgrade.odoo.com: relanzá desde el orquestador o la nightly."
UPGRADE_SERVER_NAME = "https://upgrade.odoo.com"
DATA_SERVER_USER = "odoo"
DATA_SERVER_PATH = "/data"
# Bind mount of build._path() inside the container.
BUILD_DIR_CONTAINER = "/data/build"
SSH_KEY_FILE = "upgrade_ssh_key"
SUPERSEDED_MSG = "PISADO: otro envio a upgrade.odoo.com con el mismo contrato cancelo este request. No es del PR."
TIMEOUT_MSG = (
    "Sigue en progress pasado el tope (lo normal es ~25 min): casi seguro lo piso otro envio a upgrade.odoo.com"
    " con el mismo contrato. No es del PR."
)
RELAUNCH_MSG = "Relanzar desde el orquestador o la nightly: vuelve a la fila de upgrade.odoo.com."
NORMALIZE_STEP = "runbot_upgrade.build_config_step_normalize_dump"
NIGHTLY_TRIGGER = "Base Pre Upgrade"
NIGHTLY_KO_WEBHOOK_PARAM = "runbot_upgrade.nightly_ko_webhook"
# Looked up by name: the config is still written by hand in runbot.
FASE_B_CONFIG = "Upgrade to current with test"
# Runbot drops the zip at gc_date (job_end + db_gc_days + gc_delay): a restore renews the canonical base.
CANONICAL_KEEP_DAYS = 30


class RunbotBuild(models.Model):
    _inherit = "runbot.build"

    def _upload_dump_to_release(self):
        """Upload the two dumps of a green fetch build to the GitHub release base-<target version> of
        DUMP_RELEASE_REPO, creating the release if needed, and delete the dumps of earlier builds: the upgraded
        database, <tag>-<build id>.zip, and the one that went to upgrade.odoo.com, <tag>-<build id>-origin.zip.

        Called by the upload-dump-release step. It never raises and logs at INFO level:
        a WARNING would turn the build to warn, and Fase B only takes green builds.
        """
        self.ensure_one()
        func = "upload_dump_to_release"
        if self.top_parent.params_id.trigger_id.name != NIGHTLY_TRIGGER:
            self._log(func, "Nothing uploaded: not the nightly")
            return False
        if self.local_result != "ok":
            self._log(func, f"Nothing uploaded: the build is {self.local_result}")
            return False
        version = self.params_id.version_id.name
        try:
            # The fetch build runs on the source version, as in spawn-fase-b.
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

        # The origin dump goes second: if the upgraded one fails, the earlier pair stays. If only the origin one fails,
        # the build ids in the names tell that they are not a pair.
        return self._upload_release_asset(remote, tag, zip_path) and self._upload_release_asset(
            remote, tag, self._path("logs", f"{self.dest}-origin.zip"), "-origin"
        )

    def _upload_release_asset(self, remote, tag, zip_path, suffix=""):
        """Upload ``zip_path`` to the release ``tag`` as <tag>-<build id><suffix>.zip and delete the assets of earlier
        builds with the same suffix. It never raises: notify-nightly-ko looks for its "Could not" messages."""
        self.ensure_one()
        func = "upload_dump_to_release"
        session = make_github_session(remote.token)
        api_url = f"https://api.{remote.repo_domain}/repos/{DUMP_RELEASE_REPO}"
        asset_name = f"{tag}-{self.id}{suffix}.zip"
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
            message = f"Could not upload {asset_name} to the release {tag} of {DUMP_RELEASE_REPO}: {e}"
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
            if not re.fullmatch(rf"{re.escape(tag)}-\d+{re.escape(suffix)}\.zip", asset["name"]):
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

    # --- queue to upgrade.odoo.com: origin, send and fetch builds ----------

    def _odoo_read(self, path):
        """Content of the file at the absolute ``path``, or '' if it does not exist. A big file is read from its end."""
        if not os.path.isfile(path):
            return ""
        max_size = int(
            self.env["ir.config_parameter"].sudo().get_param("runbot.runbot_max_log_size", DEFAULT_MAX_FILE_SIZE)
        )
        with open(path, errors="replace") as f:
            f.seek(max(0, os.path.getsize(path) - max_size))
            return f.read()

    def _odoo_read_json(self, file):
        content = self._odoo_read(self._path(file))
        return json.loads(content) if content.strip().startswith("{") else {}

    def _odoo_docker_params(self, script, log_path, **params):
        # No trailing newline: runbot appends ";" to the command.
        return {
            "cmd": Command([], [script.strip()], []),
            "log_path": log_path,
            "build_dir": self._path(),
            "container_name": self._get_docker_name(),
            **params,
        }

    def _odoo_write_ssh_key(self):
        """Write the ssh key of the upgrade.odoo.com contract in the build dir: it never goes in the command, which
        runbot writes to the public log."""
        icp = self.env["ir.config_parameter"].sudo()
        public_key = (icp.get_param("saas_provider_upgrade.upgrade_ssh_key_pub") or "").strip()
        self._write_file(SSH_KEY_FILE, icp.get_param("saas_provider_upgrade.upgrade_ssh_key") or "")
        self._write_file(f"{SSH_KEY_FILE}.pub", public_key)
        return public_key

    def _odoo_queue_docker_params(self, log_path):
        """docker_params of the queue-odoo-upgrade step, in the origin build: publish the database that goes to
        upgrade.odoo.com as a runbot zip, logs/<dest>-origin.zip, which the send build restores."""
        self.ensure_one()
        if self.local_result == "ko":
            return None
        db_name = self.database_ids[:1].name
        stage = "/tmp/origin"
        filestore = f"{BUILD_DIR_CONTAINER}/datadir/filestore/{db_name}"
        script = f"""
set -e
mkdir -p {stage}/filestore
pg_dump --no-owner {db_name} > {stage}/dump.sql
if [ -d {filestore} ]; then
  cp -r {filestore}/. {stage}/filestore/
else
  echo "origin zip: no attachments, empty filestore"
fi
cd {stage} && zip -rq9 {BUILD_DIR_CONTAINER}/logs/{self.dest}-origin.zip dump.sql filestore
echo "origin zip ready: {self.dest}-origin.zip"
"""
        return self._odoo_docker_params(script, log_path)

    def _odoo_chain_parent(self):
        """The build above the send, fetch and Fase B builds of this origin build: in a PR its parent, the orchestrator,
        so the whole chain shows in the first build. In the nightly the origin build is the first one. What an origin
        build creates after its Rebuild stays below it, where it does not count."""
        self.ensure_one()
        return self if self.orphan_result or not self.parent_id else self.parent_id

    def _odoo_builds_beside(self):
        """The builds of the chain of this origin build that hang from its parent."""
        self.ensure_one()
        return self.parent_id.children_ids.filtered(
            lambda build: build.params_id.config_data.get("origin_build_id") == self.id
        )

    def _rebuild(self, message=None):
        """Runbot drops only what is below a rebuilt build. A Rebuild of the origin build also drops and kills the
        builds beside it, and a later Rebuild of one of those does not count either."""
        new_build = super()._rebuild(message=message)
        beside = self._odoo_builds_beside()
        beside.orphan_result = True
        for build in beside.filtered(lambda b: b.global_state != "done"):
            build._ask_kill(f"Killed by the rebuild of the origin build {self.id} (new build: {new_build.id})")
        origin_id = self.params_id.config_data.get("origin_build_id")
        if origin_id and self.browse(origin_id).orphan_result:
            new_build.orphan_result = True
        return new_build

    def _odoo_queue_results(self, log_path):
        """return_value of the queue-odoo-upgrade step: queue the origin build and create its send build, held until
        the queue gives it the turn."""
        self.ensure_one()
        if self.local_result == "ko":
            return {}
        zip_name = f"{self.dest}-origin.zip"
        if not self._is_file(f"logs/{zip_name}"):
            self._log(QUEUE_LOG, f"No se generó {zip_name}: no se pide turno a upgrade.odoo.com", level="ERROR")
            return {"local_result": "ko"}
        request = self.env["runbot.upgrade.request"].sudo()._enqueue(self)
        if request.state != "queued":
            return {"local_result": "ko"}
        request.send_build_id = self._add_child(
            {
                "config_id": self.env.ref(SEND_CONFIG).id,
                "config_data": {
                    **self.params_id.config_data,
                    "dump_url": f"{self._http_log_url()}{zip_name}",
                    "origin_build_id": self.id,
                },
                # The params come from the origin build, not from the parent.
                "parent_id": self._odoo_chain_parent().id,
                **HELD_BUILD,
            },
            description=f"Fase A, envío a upgrade.odoo.com de la base del build {self.id}",
            reference_parent=False,
        )
        return {}

    def _odoo_send_docker_params(self, log_path):
        """docker_params of the send-db-to-upgrade step, in the send build: on its turn, dump the restored database
        and send it to upgrade.odoo.com."""
        self.ensure_one()
        if self.local_result == "ko":
            return None
        if not self._get_odoo_request("sending", "send_build_id"):
            self._log(SEND_LOG, NO_TURN % self.id, level="ERROR")
            return None
        contract = (
            self.env["ir.config_parameter"].sudo().get_param("saas_provider_upgrade.upgrade_enterprise_code") or ""
        ).strip()
        ssh_public_key = self._odoo_write_ssh_key()
        ssh_key_path = f"{BUILD_DIR_CONTAINER}/{SSH_KEY_FILE}"
        known_hosts_path = f"{BUILD_DIR_CONTAINER}/known_hosts"
        dump_dir = "/tmp/dump"
        db_name = self.database_ids[:1].name
        target = "%d.0" % (int(float(self.params_id.version_id.name)) + 1)
        create_payload = (
            '{"jsonrpc": "2.0", "method": "not_used", "id": "not_used", "params": '
            '{"contract": "\'"$UPGRADE_CONTRACT"\'", "target": "%s", "aim": "test", "actuator": "cli", '
            '"env_vars": {}, "ssh_key": "%s", "api_version": "0.2"}}'
        ) % (target, ssh_public_key)
        script = f"""
set -e

mkdir -p {dump_dir}
pg_dump --format=d --no-owner --no-subscriptions --no-publications \\
  --jobs "$(nproc)" --file {dump_dir} {db_name}

chmod 600 {ssh_key_path}

curl -sS {CURL_TIMEOUTS} -L -w 'HTTP_STATUS:%{{http_code}}\\n' -X POST '{UPGRADE_SERVER_NAME}/upgrade/request/create' \\
  -H 'Content-Type: application/json' \\
  -d '{create_payload}' \\
  -o {BUILD_DIR_CONTAINER}/create_response.json

TOKEN=$(python3 -c "import json; print(json.load(open('{BUILD_DIR_CONTAINER}/create_response.json'))['result']['token'])")
ASSIGNED_HOST=$(python3 -c "import json; print(json.load(open('{BUILD_DIR_CONTAINER}/create_response.json'))['result']['assigned_host_uri'])")
REQUEST_ID=$(python3 -c "import json; print(json.load(open('{BUILD_DIR_CONTAINER}/create_response.json'))['result']['request_id'])")
echo "request $REQUEST_ID, assigned host: $ASSIGNED_HOST"

curl -sS {CURL_TIMEOUTS} -L -w 'HTTP_STATUS:%{{http_code}}\\n' -X POST "https://$ASSIGNED_HOST/upgrade/request/transfer/start" \\
  -H 'Content-Type: application/json' \\
  -d "{{\\"jsonrpc\\": \\"2.0\\", \\"method\\": \\"not_used\\", \\"id\\": \\"not_used\\", \\"params\\": {{\\"token\\": \\"$TOKEN\\", \\"transfer_type\\": \\"upload\\"}}}}" \\
  -o {BUILD_DIR_CONTAINER}/transfer_response.json

SSH_PORT=$(python3 -c "import json; print(json.load(open('{BUILD_DIR_CONTAINER}/transfer_response.json'))['result']['ssh_port'])")
python3 -c "import json; print(json.load(open('{BUILD_DIR_CONTAINER}/transfer_response.json'))['result'].get('known_hosts') or '')" > {known_hosts_path}
echo "ssh port: $SSH_PORT"

SSH_OPT="ssh -p $SSH_PORT -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile={known_hosts_path} -i {ssh_key_path}"

rsync --chmod=u+rwx,g+rwx,o+r --info=progress2 --delete-after -are "$SSH_OPT" {dump_dir}/ "{DATA_SERVER_USER}@$ASSIGNED_HOST:{DATA_SERVER_PATH}/origin.dump"

curl -sS {CURL_TIMEOUTS} -X POST "https://$ASSIGNED_HOST/upgrade/request/transfer/stop" \\
  -H 'Content-Type: application/json' \\
  -d "{{\\"jsonrpc\\": \\"2.0\\", \\"method\\": \\"not_used\\", \\"id\\": \\"not_used\\", \\"params\\": {{\\"token\\": \\"$TOKEN\\"}}}}"

curl -sS {CURL_TIMEOUTS} -X POST "https://$ASSIGNED_HOST/upgrade/request/process" \\
  -H 'Content-Type: application/json' \\
  -d "{{\\"jsonrpc\\": \\"2.0\\", \\"method\\": \\"not_used\\", \\"id\\": \\"not_used\\", \\"params\\": {{\\"token\\": \\"$TOKEN\\"}}}}" \\
  -o {BUILD_DIR_CONTAINER}/process_response.json

echo "upgrade request $REQUEST_ID submitted ok"
"""
        # The contract goes by env, not inline: runbot writes the whole command to the public log.
        return self._odoo_docker_params(
            script, log_path, network_enabled=True, env_variables=[f"UPGRADE_CONTRACT={contract}"]
        )

    def _odoo_send_results(self, log_path):
        """return_value of the send-db-to-upgrade step: runbot ignores the exit code of a python step, so the result
        of the send is read here. A sent request waits for upgrade.odoo.com with the fetch build held, next to the
        send build."""
        self.ensure_one()
        request = self._get_odoo_request("sending", "send_build_id")
        if not request:
            return {}
        if self.local_result == "ko":
            request._end("failed", f"El build {self.id} falló antes de mandar la base")
            return {}
        create_raw = self._odoo_read(self._path("create_response.json"))
        process_raw = self._odoo_read(self._path("process_response.json"))
        create = self._odoo_read_json("create_response.json")
        process = self._odoo_read_json("process_response.json")
        result = create.get("result") or {}
        request_id = result.get("request_id")
        error = ""
        if not create_raw:
            error = "upgrade.odoo.com no respondió al crear el request (no hay create_response.json)."
        elif create.get("error"):
            error = "upgrade.odoo.com rechazó el request: %s" % (
                (create["error"].get("data") or {}).get("message") or create["error"].get("message")
            )
        elif not result.get("token"):
            error = "Respuesta inesperada de upgrade.odoo.com al crear el request: %s" % create_raw[:500]
        elif not process_raw:
            error = "El request %s se creó pero la base no se terminó de subir (ver el log de este step)." % request_id
        elif process.get("error"):
            error = "upgrade.odoo.com no aceptó procesar el request %s: %s" % (
                request_id,
                (process["error"].get("data") or {}).get("message") or process["error"].get("message"),
            )
        if error:
            self._log(SEND_LOG, error, level="ERROR")
            request._end("failed", error)
            return {"local_result": "ko"}
        request.write(
            {
                "state": "processing",
                "sent_date": fields.Datetime.now(),
                "odoo_request_id": str(request_id),
                "odoo_token": result["token"],
                "odoo_host": result.get("assigned_host_uri"),
            }
        )
        self._log(SEND_LOG, "Request %s enviado a upgrade.odoo.com" % request_id)
        origin = request.origin_build_id
        request.fetch_build_id = origin._add_child(
            {
                "config_id": self.env.ref(FETCH_CONFIG).id,
                "config_data": {**origin.params_id.config_data, "origin_build_id": origin.id},
                "parent_id": origin._odoo_chain_parent().id,
                **HELD_BUILD,
            },
            description=f"Fase A, bajada de upgrade.odoo.com del request {request_id}",
            reference_parent=False,
        )
        return {}

    def _get_odoo_request(self, state, build_field):
        return (
            self.env["runbot.upgrade.request"]
            .sudo()
            .search([(build_field, "=", self.id), ("state", "=", state)], limit=1)
        )

    def _get_odoo_fetch_request(self):
        """Request of the chain of this fetch build: a Rebuild of the fetch build keeps its params, with the origin
        build. In a chain queued before the params had it, the parent is the origin build or the send build."""
        origin_id = self.params_id.config_data.get("origin_build_id") or self.parent_id.id
        if not origin_id:
            return self.env["runbot.upgrade.request"]
        return (
            self.env["runbot.upgrade.request"]
            .sudo()
            .search(["|", ("origin_build_id", "=", origin_id), ("send_build_id", "=", origin_id)], limit=1)
        )

    def _odoo_reuses_fetch(self, request):
        """A Rebuild of the fetch build after the download reuses it: upgrade.odoo.com may have another request now."""
        return request.state == "done" and request.fetch_build_id and request.fetch_build_id != self

    def _odoo_fetch_origin_script(self, request):
        """Script line that brings the origin zip of the nightly, for upload-dump-release: the origin build may be in
        another host. Without the zip the fetch build goes on."""
        if self.top_parent.params_id.trigger_id.name != NIGHTLY_TRIGGER:
            return ""
        origin = request.origin_build_id
        zip_path = f"{BUILD_DIR_CONTAINER}/logs/{self.dest}-origin.zip"
        return (
            f"wget -nv {WGET_ORIGIN_TIMEOUTS} --retry-on-host-error -O {zip_path} {origin._http_log_url()}{origin.dest}-origin.zip"
            f' || {{ rm -f {zip_path}; echo "no origin zip in the build {origin.id}"; }}'
        )

    def _odoo_fetch_docker_params(self, log_path):
        """docker_params of the get-db-from-odoo step, in the fetch build: ask upgrade.odoo.com once how the request
        ended, and bring back the upgraded database or the log of the failure."""
        self.ensure_one()
        if self.local_result == "ko":
            return None
        request = self._get_odoo_fetch_request()
        download_dir = f"{BUILD_DIR_CONTAINER}/logs"
        if self._odoo_reuses_fetch(request):
            previous = request.fetch_build_id
            url = previous._http_log_url()
            self._log(
                FETCH_LOG,
                f"El request {request.odoo_request_id} ya se bajó en el build {previous.id}: se reusa su base",
            )
            script = f"""
set -e
cd {download_dir}
wget -nv --retry-on-host-error -O {self.dest}-upgraded.zip {url}{previous.dest}-upgraded.zip
for name in upgrade.log upgrade-report.html; do
  wget -nv -O "$name" "{url}$name" || {{ rm -f "$name"; echo "$name is not in the build {previous.id}"; }}
done
{self._odoo_fetch_origin_script(request)}
echo "upgraded zip reused from the build {previous.id}"
"""
            return self._odoo_docker_params(script, log_path, network_enabled=True)
        if not (request.state == "fetching" and request.fetch_build_id == self):
            self._log(FETCH_LOG, NO_TURN % self.id, level="ERROR")
            return None
        self._odoo_write_ssh_key()
        ssh_key_path = f"{BUILD_DIR_CONTAINER}/{SSH_KEY_FILE}"
        known_hosts_path = f"{BUILD_DIR_CONTAINER}/known_hosts"
        status_path = f"{BUILD_DIR_CONTAINER}/status_response.json"
        limit = ODOO_PROCESS_LIMIT // 60
        script = f"""
set -e

mkdir -p {download_dir}

chmod 600 {ssh_key_path}

echo "request {request.odoo_request_id}, assigned host: $UPGRADE_HOST"

curl -sS {CURL_TIMEOUTS} -L -w 'HTTP_STATUS:%{{http_code}}\\n' -X POST "https://$UPGRADE_HOST/upgrade/request/status" \\
  -H 'Content-Type: application/json' \\
  -d "{{\\"jsonrpc\\": \\"2.0\\", \\"method\\": \\"not_used\\", \\"id\\": \\"not_used\\", \\"params\\": {{\\"token\\": \\"$UPGRADE_TOKEN\\"}}}}" \\
  -o {status_path}
STATUS=$(python3 -c "import json; print(json.load(open('{status_path}'))['result']['status'])")
echo "upgrade status: $STATUS"

if [ "$STATUS" = "progress" ] || [ "$STATUS" = "pending" ]; then
  echo "Se agotaron los {limit} min esperando que termine el upgrade." >&2
  echo "{TIMEOUT_MSG}" >&2
  echo "{RELAUNCH_MSG}" >&2
  exit 1
fi

if [ "$STATUS" != "done" ]; then
  REASON=$(python3 -c "import json; d=json.load(open('{status_path}'))['result']; print(d.get('reason') or '')")
  HOST_URI=$(python3 -c "import json; d=json.load(open('{status_path}'))['result']; print(d.get('host_uri') or '')")
  HOST_URI=${{HOST_URI:-$UPGRADE_HOST}}
  echo "Estado terminal '$STATUS'${{REASON:+ ($REASON)}}: no hay dump." >&2

  # transfer/start answers 500 for a request that is not done: only the log can be brought back.
  echo "Bajando el log del upgrade desde https://$HOST_URI/upgrade/request/logs ..."
  set +e
  curl -sS {CURL_DOWNLOAD_TIMEOUTS} -L -w 'HTTP_STATUS:%{{http_code}}\\n' -H 'Range: bytes=0-' \\
    "https://$HOST_URI/upgrade/request/logs?token=$UPGRADE_TOKEN" \\
    -o {download_dir}/upgrade.log
  CURL_RC=$?
  set -e

  echo "=== upgrade.log ==="
  if [ "$CURL_RC" = "0" ] && [ -s {download_dir}/upgrade.log ]; then
    cat {download_dir}/upgrade.log
  else
    echo "(no se pudo bajar el log: curl rc=$CURL_RC)"
  fi
  echo "==================="

  echo "El upgrade fallo (status '$STATUS'). Log en {download_dir}/upgrade.log." >&2
  case "$REASON" in
    *"new request"*|*"Archived while in progress"*)
      echo "{SUPERSEDED_MSG}" >&2
      echo "{RELAUNCH_MSG}" >&2
      ;;
  esac
  exit 1
fi

curl -sS {CURL_TIMEOUTS} -L -w 'HTTP_STATUS:%{{http_code}}\\n' -X POST "https://$UPGRADE_HOST/upgrade/request/transfer/start" \\
  -H 'Content-Type: application/json' \\
  -d "{{\\"jsonrpc\\": \\"2.0\\", \\"method\\": \\"not_used\\", \\"id\\": \\"not_used\\", \\"params\\": {{\\"token\\": \\"$UPGRADE_TOKEN\\", \\"transfer_type\\": \\"download\\"}}}}" \\
  -o {BUILD_DIR_CONTAINER}/transfer_download_response.json

SSH_PORT=$(python3 -c "import json; print(json.load(open('{BUILD_DIR_CONTAINER}/transfer_download_response.json'))['result']['ssh_port'])")
DUMP_NAME=$(python3 -c "import json; print(json.load(open('{BUILD_DIR_CONTAINER}/transfer_download_response.json'))['result']['dump_name'])")
python3 -c "import json; print(json.load(open('{BUILD_DIR_CONTAINER}/transfer_download_response.json'))['result'].get('known_hosts') or '')" > {known_hosts_path}
echo "dump name: $DUMP_NAME, ssh port: $SSH_PORT"

SSH_OPT="ssh -p $SSH_PORT -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile={known_hosts_path} -i {ssh_key_path}"
REMOTE_BASE="{DATA_SERVER_USER}@$UPGRADE_HOST:{DATA_SERVER_PATH}"

rsync --info=progress2 -are "$SSH_OPT" --ignore-missing-args \\
  "$REMOTE_BASE/$DUMP_NAME" \\
  "$REMOTE_BASE/filestore" \\
  "$REMOTE_BASE/upgrade-report.html" \\
  "$REMOTE_BASE/upgrade.log" \\
  {download_dir}

curl -sS {CURL_TIMEOUTS} -X POST "https://$UPGRADE_HOST/upgrade/request/transfer/stop" \\
  -H 'Content-Type: application/json' \\
  -d "{{\\"jsonrpc\\": \\"2.0\\", \\"method\\": \\"not_used\\", \\"id\\": \\"not_used\\", \\"params\\": {{\\"token\\": \\"$UPGRADE_TOKEN\\"}}}}"

{self._odoo_fetch_origin_script(request)}
echo "upgrade dump downloaded ok"
"""
        # The token goes by env, not inline: runbot writes the whole command to the public log.
        return self._odoo_docker_params(
            script,
            log_path,
            network_enabled=True,
            env_variables=[f"UPGRADE_TOKEN={request.odoo_token}", f"UPGRADE_HOST={request.odoo_host}"],
        )

    def _odoo_fetch_results(self, log_path):
        """return_value of the get-db-from-odoo step: without the dump, the step fails here with Odoo's error.
        Either way the request leaves the turn."""
        self.ensure_one()
        request = self._get_odoo_fetch_request()
        if self._odoo_reuses_fetch(request):
            if self.local_result == "ko" or self._is_file(f"logs/{self.dest}-upgraded.zip"):
                return {}
            self._log(FETCH_LOG, f"No se pudo reusar la base del build {request.fetch_build_id.id}", level="ERROR")
            return {"local_result": "ko"}
        if not (request.state == "fetching" and request.fetch_build_id == self):
            return {}
        if self.local_result == "ko":
            request._end("failed", f"El build {self.id} falló antes de bajar la base")
            return {}
        status = self._odoo_read_json("status_response.json").get("result") or {}
        request.odoo_status = status.get("status") or request.odoo_status
        if self._is_file("logs/upgraded.dump"):
            request._end("done", "")
            return {}
        reason = status.get("reason") or ""
        if "Archived while in progress" in reason or "new request" in reason:
            message = self._odoo_superseded_message(request, reason)
        else:
            message = self._odoo_failure_message(log_path)
        self._log(FETCH_LOG, message, level="ERROR")
        request._end("failed", message)
        return {"local_result": "ko"}

    def _odoo_superseded_message(self, request, reason):
        """Name the build that sent another database with the same contract and cancelled this request."""
        logs = self.env["ir.logging"].sudo()
        sent = [
            ("type", "=", "runbot"),
            ("func", "=", SEND_LOG),
            ("message", "=like", "Request % enviado a upgrade.odoo.com"),
        ]
        send_build = request.send_build_id
        mine = logs.search(sent + [("build_id", "=", send_build.id)], order="id desc", limit=1)
        other = mine and logs.search(
            sent + [("id", ">", mine.id), ("build_id", "!=", send_build.id)], order="id", limit=1
        )
        by = (
            "el build %s (request %s)" % (other.build_id.id, other.message.split()[1])
            if other
            else "un envío de fuera de runbot"
        )
        return (
            "Pisado en upgrade.odoo.com: %s mandó otra base con el mismo contrato y canceló el request %s (%s)."
            " No es del PR: relanzá desde el orquestador o la nightly."
            % (by, mine.message.split()[1] if mine else request.odoo_request_id, reason)
        )

    def _odoo_failure_message(self, log_path):
        """The state of the request and the error of upgrade.log that explains it."""
        step_log = self._odoo_read(log_path)
        upgrade_log = self._odoo_read(self._path("logs", "upgrade.log"))
        status = ""
        for line in step_log.splitlines():
            if line.startswith(("El upgrade fallo", "Se agotaron", "No se encontro")):
                status = line.strip()
        cause = where = ""
        for line in upgrade_log.splitlines():
            if re.match(r"^[A-Za-z_][\w.]*(Error|Exception|Violation)\b", line):
                if "ParseError" in line:
                    where = line.strip()
                else:
                    cause = line.strip()
                    # A ParseError logged before this error is another one, e.g. demo data that failed and was skipped.
                    where = ""
        parts = [status or "No se bajó el dump de upgrade.odoo.com."]
        if cause:
            parts.append("Causa: %s" % cause[:500])
        if where:
            parts.append("Dónde: %s" % where[:300])
        if not upgrade_log:
            parts.append(self._get_error_tail_message(log_path)[-1500:])
        return "\n".join(parts)

    def _normalize_dump_docker_params(self, log_path):
        """docker_params of the normalize-upgraded-dump step: turn the result of upgrade.odoo.com (logs/upgraded.dump
        in pg directory format and logs/filestore) into the standard runbot zip, logs/<dest>-upgraded.zip."""
        self.ensure_one()
        if self.local_result == "ko":
            return None
        db_name = f"{self.dest}-upgraded"
        if self._is_file(f"logs/{db_name}.zip"):
            self._log("normalize", f"{db_name}.zip ya está: no hay nada que normalizar")
            return None
        dump_dir = f"{BUILD_DIR_CONTAINER}/logs/upgraded.dump"
        filestore_dir = f"{BUILD_DIR_CONTAINER}/logs/filestore"
        stage = "/tmp/normalize"
        zip_path = f"{BUILD_DIR_CONTAINER}/logs/{db_name}.zip"
        db_template = self.env["ir.config_parameter"].sudo().get_param("runbot.runbot_db_template", default="template0")
        # The container creates the database (runbot 19 has no _local_pg_createdb); it stays to debug.
        self.env["runbot.database"].create({"name": db_name, "build_id": self.id})
        script = f"""
set -e

if [ ! -d {dump_dir} ]; then
  echo "No existe {dump_dir}: get-db-from-odoo no corrio o fallo antes de bajar el dump." >&2
  exit 1
fi

mkdir -p {stage}
createdb {db_name} -T {db_template}
# Without the COMMENT ON EXTENSION: the runbot user does not own the extension (vector, since 19).
pg_restore -l {dump_dir} | grep -v 'COMMENT - EXTENSION' > {stage}/restore.list
pg_restore --no-owner --no-privileges --jobs "$(nproc)" -L {stage}/restore.list -d {db_name} {dump_dir}

pg_dump --no-owner {db_name} > {stage}/dump.sql

if [ -d {filestore_dir} ]; then
  cp -r {filestore_dir} {stage}/filestore
else
  mkdir -p {stage}/filestore
fi

cd {stage} && zip -rq9 {zip_path} dump.sql filestore
echo "normalized zip ready: {zip_path}"
"""
        return self._odoo_docker_params(script, log_path)

    def _normalize_dump_results(self, log_path):
        self.ensure_one()
        if self.local_result == "ko" or self._is_file(f"logs/{self.dest}-upgraded.zip"):
            return {}
        self._log("normalize", "No se generó el zip normalizado", level="ERROR")
        return {"local_result": "ko"}

    # --- Fase B, release and notice -----------------------------------------

    def _spawn_fase_b(self):
        """spawn-fase-b step, the last of the fetch build: create the Fase B on the zip just made, with
        dump_build_id = this build. In a PR, as a child of the orchestrator, the parent of the origin build, and with
        its stack. In the nightly, an orphan child of the origin build on the target version with the head of each
        branch: any failure there goes only to the log and to the team channel, because the fetch build must stay
        green, it is the canonical base."""
        self.ensure_one()
        func = "spawn-fase-b"
        fase_b_config = self.env["runbot.build.config"].search([("name", "=", FASE_B_CONFIG)], limit=1)
        request = self._get_odoo_fetch_request()
        zip_rel_path = f"logs/{self.dest}-upgraded.zip"
        if not request:
            self._log(func, "Este build no viene de la fila de upgrade.odoo.com: no se crea Fase B", level="ERROR")
            self._kill(result="ko")
            return
        origin = request.origin_build_id
        parent = origin.parent_id
        # A Rebuild of the fetch build: the Fase B of the previous one no longer counts.
        previous = origin.children_ids | origin._odoo_builds_beside()
        previous.filtered(lambda build: build.params_id.config_id == fase_b_config).orphan_result = True
        if not parent:
            self._spawn_nightly_fase_b(origin, fase_b_config, zip_rel_path)
        elif not fase_b_config:
            self._log(func, f"No existe la config {FASE_B_CONFIG}: no se crea Fase B", level="ERROR")
            self._kill(result="ko")
        elif not self._is_file(zip_rel_path):
            self._log(func, f"No existe {zip_rel_path}: no se crea Fase B", level="ERROR")
            self._kill(result="ko")
        else:
            pparams = parent.params_id
            config_data = dict(pparams.config_data or {})
            config_data.update(dump_build_id=self.id, origin_build_id=origin.id)
            child = origin._add_child(
                {
                    "config_id": fase_b_config.id,
                    "version_id": pparams.version_id.id,
                    "dockerfile_id": pparams.dockerfile_id.id,
                    "config_data": config_data,
                    "commit_link_ids": [(6, 0, pparams.commit_link_ids.ids)],
                    "parent_id": origin._odoo_chain_parent().id,
                    "host": False,
                    "keep_host": False,
                },
                description=f"Fase B sobre el zip de la Fase A {self.id} (siembra del PR)",
            )
            self._log(
                func,
                "Fase B creada: build [%s](%s), restaura %s-upgraded.zip de este build",
                child.id,
                child.build_url,
                self.dest,
                log_type="markdown",
            )

    def _spawn_nightly_fase_b(self, origin, fase_b_config, zip_rel_path):
        func = "spawn-fase-b"
        try:
            params = self.params_id
            target_name = "%d.0" % (int(float(params.version_id.name)) + 1)
            version = self.env["runbot.version"].search([("name", "=", target_name)], limit=1)
            trigger_b = self.env["runbot.trigger"].search(
                [("project_id", "=", params.project_id.id), ("name", "=", f"[{target_name}] Saas Upgrade")], limit=1
            )
            repos_b = trigger_b.repo_ids | trigger_b.dependency_ids
            if not (fase_b_config and version and repos_b):
                self._nightly_without_fase_b(
                    "Nightly: no se crea Fase B en %s (config %s, version %s, trigger %s)"
                    % (target_name, fase_b_config.id, version.id, trigger_b.id)
                )
                return
            if not self._is_file(zip_rel_path):
                self._nightly_without_fase_b(f"Nightly: no existe {zip_rel_path}, no se crea Fase B")
                return
            branches = self._nightly_branches(version, repos_b)
            missing = repos_b - branches.remote_id.repo_id
            if missing:
                self._nightly_without_fase_b(
                    "Nightly: no se crea Fase B en %s, repos sin rama: %s"
                    % (target_name, ", ".join(missing.mapped("name")))
                )
                return
            links = self.env["runbot.commit.link"].create(
                [
                    {
                        "commit_id": branch.head.id,
                        "branch_id": branch.id,
                        "match_type": "base_head",
                        "base_commit_id": branch.head.id,
                        "merge_base_commit_id": branch.head.id,
                    }
                    for branch in branches
                ]
            )
            child = origin._add_child(
                {
                    "config_id": fase_b_config.id,
                    "trigger_id": trigger_b.id,
                    "version_id": version.id,
                    "dockerfile_id": version.dockerfile_id.id,
                    # Same keys as a PR's Fase B: db <dest>-upgrading, no pip install of requirements.
                    "config_data": {"db_name": "upgrading", "skip_requirements": True, "dump_build_id": self.id},
                    "commit_link_ids": [(6, 0, links.ids)],
                    "host": False,
                    "keep_host": False,
                },
                orphan=True,
                description=f"Fase B nocturna sobre el zip de la Fase A {self.id} ({target_name}, puntas de rama)",
            )
            self._log(
                func,
                "Nightly: Fase B creada: build [%s](%s) en %s, %s commits, la punta de cada rama",
                child.id,
                child.build_url,
                target_name,
                len(links),
                log_type="markdown",
            )
        except Exception as e:
            self._nightly_without_fase_b(f"Nightly: no se pudo crear la Fase B: {e!r}")

    def _nightly_branches(self, version, repos):
        """The base branch of each of ``repos``, as runbot picks it for a batch: the one of ``version`` or, for a repo
        of this project without versions, like odoo-upgrade, master."""
        base = [("bundle_id.is_base", "=", True), ("alive", "=", True), ("head", "!=", False)]
        branches = self.env["runbot.branch"].search(
            [*base, ("remote_id.repo_id", "in", repos.ids), ("bundle_id.version_id", "=", version.id)]
        )
        missing = repos - branches.remote_id.repo_id
        return branches | branches.search(
            [
                *base,
                ("remote_id.repo_id", "in", missing.ids),
                ("bundle_id.version_id.name", "=", "master"),
                ("bundle_id.project_id", "=", self.params_id.project_id.id),
            ]
        )

    def _nightly_without_fase_b(self, reason):
        """The fetch build stays green, it is the canonical base: the notice tells that the night has no Fase B."""
        self._log("spawn-fase-b", reason)
        self._notify_nightly_ko(error=reason)

    def _restore_migration_docker_params(self, log_path):
        """docker_params of the restore-migration step, the first of the Fase B: restore the zip of the fetch build of
        the same chain (config_data dump_build_id) or the canonical base, the newest green fetch build of the source
        version, first of the nightly and else of any chain."""
        self.ensure_one()
        func = "restore-dynamic"
        if self.local_result == "ko":
            return None
        params = self.params_id
        dump_build_id = params.config_data.get("dump_build_id")
        if dump_build_id:
            ref_build = self.browse(int(dump_build_id)).exists()
            source = f"Fase A del mismo batch (dump_build_id={dump_build_id})"
        else:
            target_name = params.version_id.name
            if target_name == "master":
                base_bundles = self.env["runbot.bundle"].search(
                    [("project_id", "=", params.project_id.id), ("is_base", "=", True)]
                )
                numbers = [int(float(b.name)) for b in base_bundles if b.name.replace(".", "", 1).isdigit()]
                target_major = max(numbers) + 1
            else:
                target_major = int(float(target_name))
            source_name = "%d.0" % (target_major - 1)
            # Only a build that normalized its dump has the zip: never the origin build nor the send build.
            green = [
                ("params_id.version_id.name", "=", source_name),
                ("local_state", "=", "done"),
                ("local_result", "=", "ok"),
                ("job_ids.config_step_id", "=", self.env.ref(NORMALIZE_STEP).id),
            ]
            nightly = self.env["runbot.trigger"].search(
                [("name", "=", NIGHTLY_TRIGGER), ("project_id", "=", params.project_id.id)], limit=1
            )
            ref_build = self.search([("params_id.trigger_id", "=", nightly.id), *green], order="id desc", limit=1)
            source = f"último build verde de {NIGHTLY_TRIGGER} en {source_name}"
            if not ref_build:
                ref_build = self.search(
                    [("params_id.project_id", "=", params.project_id.id), *green], order="id desc", limit=1
                )
                source = f"sin {NIGHTLY_TRIGGER} verde en {source_name}: última Fase A verde"
        if not ref_build:
            self._log(func, f"No hay build para restaurar ({source})", level="ERROR")
            self._kill(result="ko")
            return None
        zip_name = f"{ref_build.dest}-upgraded.zip"
        dump_url = f"{ref_build._http_log_url()}{zip_name}"
        self._log(
            func,
            "Restaurando [%s](%s) del build [%s](%s) — %s",
            zip_name,
            dump_url,
            ref_build.id,
            ref_build.build_url,
            source,
            log_type="markdown",
        )
        restore_db_name = "%s-%s" % (self.dest, params.config_data.get("db_name") or "upgrading")
        # Runbot 19 has no _local_pg_createdb: the container creates the database.
        db_template = self.env["ir.config_parameter"].sudo().get_param("runbot.runbot_db_template", default="template0")
        self.env["runbot.database"].create({"name": restore_db_name, "build_id": self.id})
        cmd = " && ".join(
            [
                "mkdir /data/build/restore",
                "cd /data/build/restore",
                f"wget --retry-on-host-error {dump_url}",
                f"unzip -q {zip_name}",
                'echo "### restoring filestore"',
                f"mkdir -p /data/build/datadir/filestore/{restore_db_name}",
                f"mv filestore/* /data/build/datadir/filestore/{restore_db_name}",
                'echo "### restoring db"',
                f"createdb {restore_db_name} -T {db_template}",
                f"psql -q {restore_db_name} < dump.sql",
                'echo "### performing an analyze"',
                f'psql -q -d {restore_db_name} -c "ANALYZE;"',
                "cd /data/build",
                'echo "### cleaning"',
                "rm -r restore",
                'echo "### listing modules"',
                f"psql {restore_db_name} -c \"select name from ir_module_module where state = 'installed'\" -t -A"
                " > /data/build/logs/restore_modules_installed.txt",
                'echo "### restore" "successful"',
            ]
        )
        if not dump_build_id and ref_build.job_end:
            keep_delay = (fields.Datetime.now() - ref_build.job_end).days + CANONICAL_KEEP_DAYS
            if keep_delay > (ref_build.gc_delay or 0):
                ref_build.gc_delay = keep_delay
                self._log(
                    func,
                    f"Base canónica {ref_build.id}: gc_delay {keep_delay}, se conserva al menos"
                    f" {CANONICAL_KEEP_DAYS} días más",
                )
        return {
            "cmd": Command([], [cmd], []),
            "log_path": log_path,
            "build_dir": self._path(),
            "container_name": self._get_docker_name(),
            "network_enabled": True,
        }

    def _restore_migration_results(self, log_path):
        self.ensure_one()
        if self.local_result == "ko" or "### restore successful" in self._odoo_read(log_path):
            return {}
        self._log("restore-migration", "El restore no completó", level="ERROR")
        return {"local_result": "ko"}

    def _nightly_phase(self):
        config = self.params_id.config_id
        if config == self.env.ref(SEND_CONFIG):
            return "Fase A, envío"
        if config == self.env.ref(FETCH_CONFIG):
            return "Fase A, bajada"
        return "Fase B" if self.parent_id else "Fase A"

    def _notify_nightly_ko(self, error=None):
        """notify-nightly-ko step: post in the team channel, by the webhook of the parameter
        NIGHTLY_KO_WEBHOOK_PARAM, when a build of the nightly upgrade ends in ko, or when upload-dump-release could
        not upload the dump or delete the earlier ones (the build stays green). ``error`` is a failure that leaves the
        build green, to post as it is. It never makes the build fail and never logs the webhook URL: runbot logs are
        public and so is this repo."""
        self.ensure_one()
        func = "notify-nightly-ko"
        url = self.env["ir.config_parameter"].sudo().get_param(NIGHTLY_KO_WEBHOOK_PARAM) or ""
        try:
            logs = self.env["ir.logging"].sudo()
            upload_error = logs.search(
                [
                    ("build_id", "=", self.id),
                    ("func", "=", "upload_dump_to_release"),
                    ("message", "=like", "Could not%"),
                ],
                order="id",
                limit=1,
            )
            if self.top_parent.params_id.trigger_id.name != NIGHTLY_TRIGGER:
                self._log(func, "No es la nightly: no se avisa")
            elif self.local_result != "ko" and not upload_error and not error:
                self._log(func, f"Nightly en {self.local_result}: no se avisa")
            elif not url:
                self._log(func, f"Falta el parámetro {NIGHTLY_KO_WEBHOOK_PARAM}: no se avisa")
            else:
                # A ko build uploads nothing, so the two cases never meet.
                first_error = upload_error or logs.search(
                    [("build_id", "=", self.id), ("level", "=", "ERROR")], order="id", limit=1
                )
                payload = {
                    "version": self.params_id.version_id.name,
                    "phase": self._nightly_phase(),
                    "build_url": f"{self.get_base_url()}/runbot/build/{self.id}",
                    "error": (error or first_error.message or "")[:300],
                }
                response = requests.post(url, json=payload, timeout=API_TIMEOUT)
                self._log(func, f"Aviso al canal del equipo: HTTP {response.status_code}")
        except Exception as e:
            message = repr(e)
            if url:
                message = message.replace(url, "***").replace(url.rstrip("/").split("/")[-1], "***")
            self._log(func, f"No se pudo avisar al canal del equipo: {message}")
