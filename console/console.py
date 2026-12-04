"""Windows-launchable, local-only experiment director."""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import hashlib
import json
import mimetypes
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from experiment import Experiment, WorkflowError, encode, utc
from handoff import export_handoff, list_media_candidates
from transport import EdgeError, Poller, check_identity, deploy_edges, edge_request, ssh_client


SOURCE = Path(__file__).resolve().parent
PRIVATE = SOURCE.parent / "private"
DATA_DEFAULT = PRIVATE / "runs"
EXPORT_DEFAULT = PRIVATE / "handoff"
LOOPBACK = "127.0.0.1"
STATIC = {
    "/": "film.html", "/film": "film.html", "/graph": "graph.html", "/lab": "index.html", "/dashboard": "index.html",
    "/app.js": "app.js", "/style.css": "style.css",
    "/film.js": "film.js", "/film.css": "film.css",
    "/graph.js": "graph.js",
    "/sensor-chart.js": "sensor-chart.js",
    "/camera": "camera.html", "/camera.js": "camera.js",
    "/relay-chart.js": "relay-chart.js",
    "/validation": "validation.html", "/validation.js": "validation.js",
    "/scenarios": "scenarios.html", "/scenarios.js": "scenarios.js", "/evidence.css": "evidence.css",
}
MAX_MEDIA = 768 * 1024 * 1024


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def session_path(root, name, new, timezone):
    if name is not None:
        if Path(name).name != name or name in {".", ".."} or not name.replace("-", "").isalnum():
            raise ValueError("잘못된 세션 이름입니다.")
        return root / name
    if not new:
        existing = sorted(root.glob("*/central.sqlite3"), key=lambda path: path.stat().st_mtime)
        if existing:
            return existing[-1].parent
    local_date = dt.datetime.now(ZoneInfo(timezone)).date().isoformat()
    return root / f"{local_date}-{secrets.token_hex(4)}"


def export_session(experiment, output):
    return export_handoff(output / experiment.run.name, experiment.export_data())


def media_probe(path):
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        return None
    process = subprocess.run(
        [ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe",
         "-show_entries", "format=duration:stream=codec_type,duration",
         "-of", "json", str(path)],
        capture_output=True, timeout=10, check=False,
    )
    if process.returncode:
        return None
    result = json.loads(process.stdout)
    streams = [item for item in result.get("streams", []) if item.get("codec_type") == "video"]
    if not streams:
        return None
    for value in [result.get("format", {}).get("duration"), *(item.get("duration") for item in streams)]:
        try:
            duration = float(value)
        except (TypeError, ValueError):
            continue
        if 0 < duration < 86400:
            return duration
    # MediaRecorder WebM can omit container duration while retaining real video timestamps.
    timeline = subprocess.run(
        [ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams", "v:0",
         "-show_entries", "packet=pts_time,duration_time", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=12, check=False,
    )
    if timeline.returncode == 0:
        ends = []
        for line in timeline.stdout.splitlines():
            try:
                position, delta = line.split(",")[:2]
                ends.append(float(position) + (float(delta) if delta != "N/A" else 0))
            except ValueError:
                continue
        if ends and 0 < max(ends) < 86400:
            return max(ends)
    return None


def phone_media(experiment):
    incoming = experiment.media_root / "phone-originals"
    incoming.mkdir(exist_ok=True)
    candidates = [
        {**item, "source_path": f'phone-originals/{item["source_path"]}'}
        for item in list_media_candidates(incoming)
        if item.get("width_px") and item.get("height_px")
    ]
    with experiment.io:
        takes = [json.loads(row[0]) for row in experiment.db.execute("SELECT data FROM take ORDER BY slot")]
        evidence = [
            json.loads(row[0]) for row in experiment.db.execute("SELECT data FROM evidence WHERE kind='media'")
        ]
    linked = {item.get("take_id") for item in evidence if item.get("media_type") == "camera"}
    pending = [
        {"id": take["id"], "shot_id": take["shot_id"], "slate": experiment.take_view(take)["slate"],
         "phone_confirmed": True}
        for take in takes if take.get("phone_confirmed") and take["id"] not in linked
    ]
    return {"incoming_directory": str(incoming.resolve()), "candidates": candidates, "pending_takes": pending}


def link_phone_media(experiment, action):
    take_id = action.get("take_id")
    source = action.get("source_path")
    library = phone_media(experiment)
    candidate = next((item for item in library["candidates"] if item["source_path"] == source), None)
    if candidate is None:
        raise WorkflowError("확인된 원본 폴더의 영상만 연결할 수 있습니다.")
    action_id = action.get("action_id")
    if not isinstance(action_id, str) or not 1 <= len(action_id) <= 128:
        raise WorkflowError("작업 ID가 필요합니다.")
    segment = {}
    for key in ("start", "end"):
        value = action.get(f"segment_{key}_s")
        if value in (None, ""):
            continue
        try:
            value = float(value)
        except (TypeError, ValueError) as exc:
            raise WorkflowError("영상 구간은 초 단위 숫자로 입력해 주세요.") from exc
        if not 0 <= value <= candidate.get("duration_seconds", 86400):
            raise WorkflowError("영상 구간을 원본 영상 길이 내에서 선택해 주세요.")
        segment[f"video_{key}_seconds"] = value
    if len(segment) == 2 and segment["video_start_seconds"] >= segment["video_end_seconds"]:
        raise WorkflowError("영상 종료 시각은 시작보다 뒤여야 합니다.")
    with experiment.transaction():
        if experiment.db.execute("SELECT 1 FROM action WHERE id=?", (action_id,)).fetchone():
            return
        take = next((item for item in library["pending_takes"] if item["id"] == take_id), None)
        if take is None:
            raise WorkflowError("원본을 기다리는 테이크를 선택해 주세요.")
        experiment.log("media", {
            **candidate, **segment, "media_id": f'{take_id}-phone-{candidate["sha256"][:16]}',
            "shot_id": take["shot_id"], "media_type": "camera", "status": "verified",
            "verified": True, "matched": True, "match_source": "operator_confirmed_slate",
        }, take_id)
        experiment.db.execute("INSERT INTO action VALUES (?,?)", (action_id, dt.datetime.now().timestamp()))


def handler_for(experiment, export_root):
    export_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "AssetBoxConsole/1"

        def log_message(self, message, *args):
            if not self.path.startswith(("/api/status", "/api/catalog", "/api/filming", "/api/sensor-trace", "/api/camera", "/api/screen-take")):
                super().log_message(message, *args)

        def permitted(self, mutation=False):
            port = self.server.server_port
            allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if self.headers.get("Host") not in allowed:
                self.json(403, {"error": "노트북의 로컬 주소에서 콘솔을 열어 주세요."})
                return False
            origin = self.headers.get("Origin")
            if mutation and origin is not None and origin not in {f"http://{host}" for host in allowed}:
                self.json(403, {"error": "로컬 콘솔에서 이 작업을 실행해 주세요."})
                return False
            return True

        def headers_for(self, status, mime, length):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")

        def json(self, status, data):
            body = encode(data).encode("utf-8")
            self.headers_for(status, "application/json; charset=utf-8", len(body))
            self.end_headers()
            self.wfile.write(body)

        def binary(self, path, mime, download=False):
            with path.open("rb") as stream:
                self.headers_for(200, mime, os.fstat(stream.fileno()).st_size)
                if download:
                    self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
                self.end_headers()
                shutil.copyfileobj(stream, self.wfile)

        def do_GET(self):
            if not self.permitted():
                return
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            try:
                if parsed.path == "/api/status":
                    self.json(200, experiment.status())
                elif parsed.path == "/api/catalog":
                    self.json(200, experiment.catalog())
                elif parsed.path == "/api/filming":
                    self.json(200, experiment.filming_catalog())
                elif parsed.path == "/api/sensor-trace":
                    self.json(200, experiment.sensor_trace(query.get("device", ["B"])[0]))
                elif parsed.path == "/api/report":
                    self.json(200, experiment.report(query.get("start", [None])[0], query.get("end", [None])[0]))
                elif parsed.path == "/api/scenarios":
                    self.json(200, experiment.scenario_view())
                elif parsed.path == "/api/camera":
                    self.json(200, experiment.camera_capture(query.get("box", ["B"])[0]))
                elif parsed.path == "/api/screen-take":
                    self.json(200, experiment.screen_take(query.get("take_id", [""])[0]))
                elif parsed.path == "/api/screen-video":
                    take = experiment.screen_take(query.get("take_id", [""])[0])
                    media = next((item for item in take["media"] if item["media_id"] == query.get("id", [""])[0]), None)
                    if not media:
                        raise WorkflowError("저장된 화면 녹화를 찾을 수 없습니다.")
                    name = Path(media["source_path"]).name
                    mime = "video/mp4" if name.endswith(".mp4") else "video/webm"
                    self.binary(experiment.media_root / name, mime, download=query.get("download") == ["1"])
                elif parsed.path == "/api/media":
                    self.json(200, phone_media(experiment))
                elif parsed.path == "/api/export":
                    with export_lock:
                        archive = export_session(experiment, export_root)
                        self.binary(archive, "application/zip", download=True)
                elif static := STATIC.get(parsed.path):
                    path = SOURCE / "static" / static
                    if not path.exists():
                        self.json(503, {"error": "콘솔 화면 파일을 아직 찾을 수 없습니다."})
                        return
                    self.binary(path, (mimetypes.guess_type(static)[0] or "application/octet-stream") + "; charset=utf-8")
                else:
                    self.json(404, {"error": "페이지를 찾을 수 없습니다."})
            except (WorkflowError, EdgeError) as exc:
                self.json(400, {"error": str(exc)})
            except ConnectionError:
                return
            except Exception as exc:
                self.log_error("%s", exc)
                self.json(500, {"error": f"콘솔 요청 실패. {exc}"})

        def do_POST(self):
            if not self.permitted(mutation=True):
                return
            path = urlsplit(self.path).path
            if path not in {"/api/action", "/api/camera"}:
                self.json(404, {"error": "작업을 찾을 수 없습니다."})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 32_768:
                    raise WorkflowError("잘못된 작업 요청 크기입니다.")
                if self.headers.get_content_type() != "application/json":
                    raise WorkflowError("JSON 작업을 전송해 주세요.")
                action = json.loads(self.rfile.read(length))
                if not isinstance(action, dict):
                    raise WorkflowError("올바른 작업을 선택해 주세요.")
                if path == "/api/camera":
                    self.json(200, experiment.camera_action(action))
                    return
                if action.get("action") == "link_phone_media":
                    link_phone_media(experiment, action)
                else:
                    experiment.action(action)
                self.json(200, experiment.status())
            except (WorkflowError, EdgeError, ValueError) as exc:
                self.json(409, {"error": str(exc)})
            except ConnectionError:
                return
            except Exception as exc:
                self.log_error("%s", exc)
                self.json(500, {"error": f"작업 처리 실패. {exc}"})

        def do_PUT(self):
            if not self.permitted(mutation=True):
                return
            parsed = urlsplit(self.path)
            if parsed.path != "/api/media":
                self.json(404, {"error": "녹화 업로드 주소가 아닙니다."})
                return
            temp = None
            try:
                query = parse_qs(parsed.query)
                take_id = query.get("take_id", [""])[0]
                name = query.get("name", ["screen.webm"])[0]
                extension = Path(name).suffix.lower()
                if extension not in {".webm", ".mp4"}:
                    raise WorkflowError("WebM 또는 MP4 화면 녹화가 필요합니다.")
                with experiment.io:
                    record = experiment.db.execute("SELECT data FROM take WHERE id=?", (take_id,)).fetchone()
                if not record:
                    raise WorkflowError("화면 녹화가 연결될 테이크를 확인해 주세요.")
                take = json.loads(record[0])
                remaining = int(self.headers.get("Content-Length", "0"))
                if not 1 <= remaining <= MAX_MEDIA:
                    raise WorkflowError("화면 녹화 파일 크기를 확인해 주세요.")
                if shutil.disk_usage(experiment.media_root).free < remaining + 256 * 1024 * 1024:
                    raise WorkflowError("화면 녹화를 저장할 공간이 부족합니다.")
                digest = hashlib.sha256()
                temp = experiment.media_root / f".incoming-{secrets.token_hex(8)}{extension}"
                self.connection.settimeout(30)
                with temp.open("xb") as stream:
                    while remaining:
                        chunk = self.rfile.read(min(remaining, 1 << 20))
                        if not chunk:
                            raise WorkflowError("화면 녹화 전송이 완료되지 않았습니다.")
                        stream.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                media_type = "screen"
                # Browser WebM sometimes lacks container duration; keep it as unverified evidence.
                duration = media_probe(temp)
                sha = digest.hexdigest()
                final = experiment.media_root / f"{take_id}-{sha[:16]}{extension}"
                temp.replace(final)
                media = {
                    "media_id": f"{take_id}-screen-{sha[:16]}", "shot_id": take["shot_id"], "take_id": take_id,
                    "media_type": media_type, "status": "verified" if duration else "duration_pending",
                    "verified": duration is not None, "source_path": final.name,
                    "sha256": sha, "duration_s": duration, "original_name": Path(name).name,
                }
                with experiment.transaction():
                    experiment.log("media", media, take_id)
                self.json(201, media)
            except ConnectionError:
                return
            except (WorkflowError, ValueError, OSError, subprocess.SubprocessError) as exc:
                self.json(409, {"error": str(exc)})
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)

    return Handler


def doctor(experiment, password):
    result = []
    for device in experiment.devices.values():
        client = None
        try:
            client = ssh_client(device, password)
            check_identity(client, device)
            health, _ = edge_request(client, "/health")
            result.append({"device_id": device["id"], "ssh": "ok", "edge": health})
        except Exception as exc:
            result.append({"device_id": device["id"], "error": str(exc)})
        finally:
            if client:
                client.close()
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(any("error" in device for device in result))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Pi A/B 촬영 감독 콘솔. 노트북의 로컬 주소에서 실행합니다.",
    )
    parser.add_argument("command", choices=("doctor", "run", "resume", "export", "deploy"), nargs="?", default="resume")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data", type=Path, default=DATA_DEFAULT)
    parser.add_argument("--output", type=Path, default=EXPORT_DEFAULT)
    parser.add_argument("--devices", type=Path, help="장치 설정 JSON 경로")
    parser.add_argument("--session")
    parser.add_argument("--new", action="store_true")
    parser.add_argument("--deploy", action="store_true")
    parser.add_argument("--key", action="store_true", help="기존 SSH 키/에이전트 사용")
    parser.add_argument("--open", action="store_true", help="시작 후 기본 브라우저에서 콘솔 열기")
    parser.add_argument("--simulation", action="store_true", help="장비 접속 없이 별도 검증 세션 생성")
    args = parser.parse_args(argv)
    if args.new and args.session is not None:
        parser.error("--new와 --session은 함께 사용하지 않습니다.")
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535.")
    if args.simulation and (args.deploy or args.command in {"doctor", "deploy"}):
        parser.error("--simulation supports run, resume, and export without --deploy.")

    mapping = args.devices or SOURCE / "devices.json"
    if args.simulation and args.devices is None and not mapping.is_file():
        mapping = SOURCE / "devices.example.json"
    if not mapping.is_file():
        parser.error(f"Device mapping was not found at {mapping}. Copy console/devices.example.json to "
                     "console/devices.json, or pass --devices with your local mapping.")
    if args.simulation:
        args.data = args.data.parent / "simulated-runs"
    try:
        device_config = read_json(mapping)
        path = session_path(args.data, args.session, args.new, device_config["timezone"])
    except ZoneInfoNotFoundError as exc:
        parser.error(f"Timezone {exc.args[0]!r} is unavailable. Check the mapping and install tzdata if needed.")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.error(f"Could not use the device mapping or session. {exc}")
    if args.command == "export" and not (path / "central.sqlite3").exists():
        parser.error("내보낼 세션이 없습니다.")
    if args.command in {"run", "resume"}:
        with socket.socket() as probe:
            try:
                probe.bind((LOOPBACK, args.port))
            except OSError:
                url = f"http://{LOOPBACK}:{args.port}/"
                if args.open:
                    webbrowser.open(url)
                print(f"이미 사용 중인 콘솔 포트입니다. {url}", flush=True)
                return 1
    needs_ssh = not args.simulation and args.command != "export"
    password = os.environ.pop("ASSET_BOX_SSH_PASSWORD", None) if needs_ssh else None
    if needs_ssh and password is None and not args.key:
        password = getpass.getpass("Pi SSH password: ")
    deployment = None
    if needs_ssh and (args.deploy or args.command == "deploy"):
        deployment = deploy_edges(device_config["devices"], password, SOURCE / "edge.py")
        print(json.dumps(deployment, ensure_ascii=False), flush=True)
        if args.command == "deploy":
            return int(any("error" in result for result in deployment.values()))
    experiment = Experiment(
        path, device_config, read_json(SOURCE / "config" / "catalog.json"), SOURCE, deployment,
        args.simulation, recover=args.command in {"run", "resume"},
    )
    if args.command == "doctor":
        return doctor(experiment, password)
    if args.command == "export":
        print(export_session(experiment, args.output))
        return 0
    with ThreadingHTTPServer((LOOPBACK, args.port), handler_for(experiment, args.output)) as server:
        url = f"http://{LOOPBACK}:{server.server_port}/"
        if needs_ssh:
            for device in experiment.devices.values():
                poller = Poller(device, password, experiment)
                experiment.pollers[device["id"]] = poller
                poller.start()
        stopped = threading.Event()

        def advance():
            while not stopped.wait(0.17):
                try:
                    experiment.tick()
                except Exception as exc:
                    print(f"Console state timer: {exc}", file=sys.stderr)

        threading.Thread(target=advance, name="take-timer", daemon=True).start()
        print(f"Console {url} | session {path.name} | {utc()}", flush=True)
        if args.open:
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        try:
            server.serve_forever(poll_interval=0.3)
        except KeyboardInterrupt:
            pass
        finally:
            stopped.set()
            experiment.filming.stop()
            for poller in experiment.pollers.values():
                poller.stop.set()
            with experiment.transaction():
                experiment.release_transport(experiment.current_take())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
