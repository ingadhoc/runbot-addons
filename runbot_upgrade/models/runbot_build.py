import json
import os
import re

from odoo import fields, models
from odoo.addons.runbot.common import DEFAULT_MAX_FILE_SIZE, make_github_session
from odoo.addons.runbot.container import Command

from .runbot_upgrade_request import ODOO_PROCESS_LIMIT, QUEUE_LOG

API_TIMEOUT = 30
# A call to upgrade.odoo.com that hangs would hold the turn of the whole queue until the step limit.
CURL_TIMEOUTS = "--connect-timeout 30 --max-time 120"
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

    # --- queue to upgrade.odoo.com: the Fase A in three builds -------------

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
        """docker_params of the queue-odoo-upgrade step, in the Fase A: publish the database that goes to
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

    def _odoo_queue_results(self, log_path):
        """return_value of the queue-odoo-upgrade step: queue the Fase A and create its send build, held until the
        queue gives it the turn."""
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
        # Explicit host and keep_host: a child copies the host of a parent that keeps it, and skips the leader.
        request.send_build_id = self._add_child(
            {
                "config_id": self.env.ref(SEND_CONFIG).id,
                "config_data": {**self.params_id.config_data, "dump_url": f"{self._http_log_url()}{zip_name}"},
                "host": False,
                "keep_host": False,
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
        of the send is read here. A sent request waits for upgrade.odoo.com with the fetch build held."""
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
        request.fetch_build_id = self._add_child(
            {"config_id": self.env.ref(FETCH_CONFIG).id, "host": False, "keep_host": False},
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
        """Request of the chain of this fetch build: a Rebuild of the fetch build keeps its parent, the send build."""
        if not self.parent_id:
            return self.env["runbot.upgrade.request"]
        return self.env["runbot.upgrade.request"].sudo().search([("send_build_id", "=", self.parent_id.id)], limit=1)

    def _odoo_reuses_fetch(self, request):
        """A Rebuild of the fetch build after the download reuses it: upgrade.odoo.com may have another request now."""
        return request.state == "done" and request.fetch_build_id and request.fetch_build_id != self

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
  curl -sS {CURL_TIMEOUTS} -L -w 'HTTP_STATUS:%{{http_code}}\\n' -H 'Range: bytes=0-' \\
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
