"""Transport between the Windows console and fixed, authenticated Pi identities."""

from __future__ import annotations

import hashlib
import http.client
import json
import shlex
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from camera_ai import FACE_MODELS, PERSON_MODEL_SHA256


REMOTE_DIR = "/home/pi/lab1/asset-box-console"
EDGE_PORT = 8766
POLL_LIMIT = 256


class EdgeError(Exception):
    pass


def ssh_client(device, password):
    try:
        import paramiko
    except ImportError as exc:
        raise EdgeError("이 Python 환경에 paramiko가 필요합니다.") from exc
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.connect(
        device["ip"], username=device["user"], password=password,
        timeout=5, banner_timeout=5, auth_timeout=5,
        allow_agent=password is None, look_for_keys=password is None,
    )
    client.get_transport().set_keepalive(20)
    return client


def remote_command(client, command):
    _, output, errors = client.exec_command(command, timeout=12)
    result = output.read().decode("utf-8", "replace").strip()
    error = errors.read().decode("utf-8", "replace").strip()
    if output.channel.recv_exit_status():
        raise EdgeError(error or result or "Pi 명령이 실패했습니다.")
    return result


def check_identity(client, device):
    identity = remote_command(client, "cat /etc/machine-id")
    if identity != device["identity"]:
        raise EdgeError(f'{device["id"]}의 SSH 장치 ID가 저장된 매핑과 다릅니다.')


class HttpChannel:
    """Leave the Paramiko channel open while HTTPResponse consumes its file."""

    def __init__(self, channel):
        self.channel = channel

    def sendall(self, data):
        self.channel.sendall(data)

    def makefile(self, *args):
        return self.channel.makefile(*args)

    def close(self):
        # Unlike socket.makefile(), a Paramiko file stops receiving on channel.close().
        pass


class SshHttpConnection(http.client.HTTPConnection):
    def __init__(self, client):
        super().__init__("127.0.0.1", EDGE_PORT, timeout=5)
        self.client = client
        self.channel = None

    def connect(self):
        self.channel = self.client.get_transport().open_channel(
            "direct-tcpip", ("127.0.0.1", EDGE_PORT), ("127.0.0.1", 0), timeout=5,
        )
        self.channel.settimeout(5)
        self.sock = HttpChannel(self.channel)

    def finish(self):
        try:
            self.close()
        finally:
            if self.channel is not None:
                self.channel.close()


def edge_request(client, path, payload=None):
    connection = SshHttpConnection(client)
    try:
        body = None if payload is None else json.dumps(
            payload, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"} if body is not None else {}
        connection.request("GET" if body is None else "POST", path, body, headers)
        response = connection.getresponse()
        if response.length is None or not 0 < response.length <= 8_000_000:
            raise EdgeError("Pi 응답 길이를 확인할 수 없습니다.")
        raw = response.read()
        if response.status >= 400:
            raise EdgeError(f"Pi HTTP {response.status}: {raw[:600].decode('utf-8', 'replace')}")
        return json.loads(raw), len(raw) + (len(body) if body is not None else 0)
    finally:
        connection.finish()


def edge_configuration(device):
    return {**device["edge"], "device_id": device["id"]}


def stage_face_models(client, weights, source):
    remote_command(client, f"test \"$(sha256sum {shlex.quote(weights)} | cut -d ' ' -f 1)\" = {PERSON_MODEL_SHA256}")
    model_dir = f"{REMOTE_DIR}/models"
    remote_command(client, f"umask 077; mkdir -p {shlex.quote(model_dir)}")
    with client.open_sftp() as files:
        for name, sha in FACE_MODELS.items():
            target = f"{model_dir}/{name}"
            check = f"echo {shlex.quote(sha + '  ' + target)} | sha256sum -c --status"
            try:
                remote_command(client, check)
                continue
            except EdgeError:
                pass
            cache = source.parents[2] / "work" / "camera-models" / name
            if cache.is_file():
                data = cache.read_bytes()
            else:
                group = "face_detection_yunet" if "yunet" in name else "face_recognition_sface"
                url = f"https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/{group}/{name}"
                with urllib.request.urlopen(url, timeout=40) as stream:
                    data = stream.read(40_000_000)
            if hashlib.sha256(data).hexdigest() != sha:
                raise EdgeError(f"Camera model checksum mismatch ({name}).")
            with files.open(f"{target}.upload", "wb") as stream:
                stream.set_pipelined(True)
                stream.write(data)
            files.posix_rename(f"{target}.upload", target)
            remote_command(client, check)
    return model_dir


def deploy_on(client, device, source):
    check_identity(client, device)
    code = source.read_bytes()
    camera = source.with_name("camera_ai.py").read_bytes()
    settings = edge_configuration(device)
    interpreter = "python3"
    if vision := settings.get("vision"):
        interpreter = vision["python"]
        remote_command(client, f"test -x {shlex.quote(interpreter)}")
        settings["vision"] = {**vision, "models": stage_face_models(client, vision["weights"], source)}
    config = json.dumps(settings, indent=2).encode("utf-8")
    release_hash = hashlib.sha256(b"\x00".join((code, camera, config)))
    revision = release_hash.hexdigest()[:20]
    base = shlex.quote(REMOTE_DIR)
    release = f"{REMOTE_DIR}/releases/{revision}"
    target = shlex.quote(release)
    remote_command(client, f"umask 077; mkdir -p {target} {base}/data")
    with client.open_sftp() as files:
        for name, content in (("edge.py", code), ("camera_ai.py", camera), ("edge.json", config)):
            temp_name = f"{release}/{name}.upload"
            with files.open(temp_name, "wb") as stream:
                stream.write(content)
            files.posix_rename(temp_name, f"{release}/{name}")
    runtime = shlex.quote(interpreter)
    remote_command(client, f"{runtime} -m py_compile {target}/edge.py {target}/camera_ai.py")
    command = f"""
set -eu
umask 077
cd {base}
exec 9>deploy.lock
flock -w 8 9
if test -f edge.pid; then
    oldpid=$(cat edge.pid)
    if test -r "/proc/$oldpid/cmdline" &&
        tr '\\0' '\\n' < "/proc/$oldpid/cmdline" | grep -Fxq "$PWD/edge-runner.sh"; then
        if test "$(cat revision 2>/dev/null)" = {revision}; then
            printf '%s\\n' 'existing edge process'
            exit 0
        fi
        kill -TERM "$oldpid"
        for step in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
            test -r "/proc/$oldpid/cmdline" || break
            tr '\\0' '\\n' < "/proc/$oldpid/cmdline" | grep -Fxq "$PWD/edge-runner.sh" || break
            sleep .1
        done
        if test -r "/proc/$oldpid/cmdline" &&
            tr '\\0' '\\n' < "/proc/$oldpid/cmdline" | grep -Fxq "$PWD/edge-runner.sh"; then
            echo 'Previous edge process is still shutting down.' >&2
            exit 1
        fi
    fi
fi
cat > edge-runner.sh <<'RUNNER'
#!/bin/sh
set -eu
exec 9>&-
child=
shutdown() {{
    if test -n "$child"; then
        kill -TERM "$child" 2>/dev/null || true
        wait "$child" || true
    fi
    exit 0
}}
trap shutdown TERM INT
while :; do
    YOLO_CONFIG_DIR="$2/data/ultralytics" YOLO_AUTOINSTALL=False OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=2 \
        {runtime} -u "$1/edge.py" --config "$1/edge.json" --db "$2/data/edge.sqlite3" --port {EDGE_PORT} &
    child=$!
    wait "$child" || true
    child=
    sleep 2
done
RUNNER
nohup /bin/sh "$PWD/edge-runner.sh" {target} "$PWD" < /dev/null >> "$PWD/data/edge.log" 2>&1 &
printf '%s\\n' "$!" > edge.pid
printf '%s\\n' {revision} > revision
printf '%s\\n' 'edge process launched'
"""
    return {"revision": revision, "message": remote_command(client, command)}


def deploy_edges(devices, password, source):
    def deploy(device):
        client = None
        try:
            client = ssh_client(device, password)
            return deploy_on(client, device, source)
        except Exception as exc:
            return {"error": str(exc)}
        finally:
            if client is not None:
                client.close()

    with ThreadPoolExecutor(max_workers=len(devices)) as pool:
        return dict(zip((device["id"] for device in devices), pool.map(deploy, devices)))


class Poller(threading.Thread):
    def __init__(self, device, password, target):
        super().__init__(name=f'edge-poll-{device["id"]}', daemon=True)
        self.device = device
        self.password = password
        self.target = target
        self.stop = threading.Event()
        self.client = None
        self.session_lock = threading.Lock()

    def connection(self):
        if self.client is None or not self.client.get_transport().is_active():
            self.close_connection()
            client = ssh_client(self.device, self.password)
            try:
                check_identity(client, self.device)
            except Exception:
                client.close()
                raise
            self.client = client
        return self.client

    def close_connection(self):
        if self.client is not None:
            self.client.close()
            self.client = None

    def command(self, path, payload):
        with self.session_lock:
            return edge_request(self.connection(), path, payload)[0]

    def run(self):
        device_id = self.device["id"]
        delay = 1.0
        while not self.stop.is_set():
            if self.target.transport_blocked(device_id):
                self.stop.wait(0.5)
                continue
            try:
                with self.session_lock:
                    if self.target.transport_blocked(device_id):
                        continue
                    client = self.connection()
                    health, health_bytes = edge_request(client, "/health")
                    if pending := self.target.pending_settings(device_id, health):
                        path = "/ota/config" if "sha256" in pending else "/config"
                        try:
                            response, _ = edge_request(client, path, pending)
                        except EdgeError as exc:
                            self.target.settings_error(device_id, pending, str(exc))
                        else:
                            self.target.settings_result(device_id, pending, response)
                            health, health_bytes = edge_request(client, "/health")
                    result, record_bytes = edge_request(client, f"/records?limit={POLL_LIMIT}")
                    if device_id != health.get("device_id") or device_id != result.get("device_id"):
                        raise EdgeError("Pi edge 응답 장치 ID가 SSH 매핑과 다릅니다.")
                    records = result["records"]
                    committed = self.target.ingest(device_id, health, records, health_bytes + record_bytes)
                    if committed:
                        payload = {"record_ids": committed}
                        ack, ack_bytes = edge_request(client, "/ack", payload)
                        self.target.transport_ack(device_id, payload, ack, ack_bytes)
                delay = 0.8 if len(records) < POLL_LIMIT else 0.15
            except Exception as exc:
                with self.session_lock:
                    self.close_connection()
                self.target.connection_error(device_id, str(exc))
                delay = min(10.0, max(1.5, delay * 1.7))
            self.stop.wait(delay)
        with self.session_lock:
            self.close_connection()
