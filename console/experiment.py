"""Durable central state, evidence collection, and filming workflow."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import shutil
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from zoneinfo import ZoneInfo

from camera_ai import FACE_METHOD, PROFILE_NAME, validate_profiles, validate_window
from filming import AUTO_VARIANT, STOPPING, FilmDirector, FilmError


COUNTDOWN = 3
POST_ROLL = 3
ACTIVE = {"COUNTDOWN", "RECORDING", "POST_ROLL"}
EDITABLE = {"ABORTED", "BLOCKED", "FAILED", "SAVED", "NEXT", "EXPLAIN", "WAIT_READY"}
RUN_KINDS = {
    "calibration", "training", "pilot", "evaluation", "showcase", "pickup", "measurement", "rehearsal",
}
POLICIES = {"Open Anytime", "Open Periodic", "Closed Anytime", "Closed Periodic", "Closed"}


class WorkflowError(Exception):
    pass


def utc(epoch=None):
    moment = time.time() if epoch is None else epoch
    return dt.datetime.fromtimestamp(moment, dt.timezone.utc).isoformat(timespec="milliseconds")


def timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if moment.tzinfo:
                return moment.timestamp()
        except (ValueError, OverflowError):
            pass
    return None


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class Experiment:
    def __init__(self, run, device_config, catalog, source, deployment=None, simulation=False, recover=True):
        self.run = run
        self.devices = {item["id"]: item for item in device_config["devices"]}
        self.mapping_basis = device_config["mapping_basis"]
        self.timezone = device_config["timezone"]
        self.catalog_source = catalog
        self.shots = {shot["id"]: shot for shot in catalog["shots"]}
        self.source = source
        film_config = json.loads((source / "config" / "filming.json").read_text(encoding="utf-8"))
        self.filming = FilmDirector(self, film_config)
        matrix_path = source / "config" / "scenario-plan.json"
        self.scenario_plan = json.loads(matrix_path.read_text(encoding="utf-8")) if matrix_path.is_file() else {}
        self.deployment = deployment or {}
        self.simulation = simulation
        self.pollers = {}
        self.io = threading.RLock()
        self.local_boot = str(uuid.uuid4())
        self.run.mkdir(parents=True, exist_ok=True)
        self.media_root = self.run / "media"
        self.media_root.mkdir(exist_ok=True)
        self.db = sqlite3.connect(run / "central.sqlite3", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS device (id TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS record (
                id TEXT PRIMARY KEY, device_id TEXT NOT NULL, kind TEXT NOT NULL,
                received REAL NOT NULL, data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS record_kind_received ON record(kind, received);
            CREATE INDEX IF NOT EXISTS record_device_kind ON record(device_id, kind, received);
            CREATE TABLE IF NOT EXISTS evidence (
                n INTEGER PRIMARY KEY, kind TEXT NOT NULL, ts REAL NOT NULL,
                take_id TEXT, data TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS take (id TEXT PRIMARY KEY, slot INTEGER NOT NULL, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS action (id TEXT PRIMARY KEY, received REAL NOT NULL);
        """)
        with self.transaction():
            if self.meta("started_at") is None:
                self.set_meta("started_at", utc())
            if self.deployment:
                self.set_meta("deployment", self.deployment)
            else:
                self.deployment = self.meta("deployment", {})
            if recover:
                for device_id in self.devices:
                    data = self.read_device(device_id)
                    # Never hold an injected fault or override across a console crash.
                    data.update(blocked_until=0, override=None)
                    self.save_device(device_id, data)
                take = self.current_take()
                if device_id := self.meta("film_restore_onboarding"):
                    self.device_action("onboard", {"device_id": device_id}, take, "filming_recovery")
                    self.set_meta("film_restore_onboarding", None)
                if personnel := self.meta("film_restore_personnel"):
                    self.queue_settings(personnel["box"], {"people": personnel["profiles"]})
                    self.set_meta("film_restore_personnel", None)
                if take and take.get("variant") == AUTO_VARIANT and take["state"] in ACTIVE | {STOPPING, "PAUSED"}:
                    take.update(error="콘솔 재시작으로 시연을 중단했습니다. 녹화를 확인하고 다시 준비해 주세요.",
                                validity="aborted", demo_result="interrupted")
                    self.stage(take, "ABORTED")
                elif take and take["state"] in ACTIVE:
                    take["paused_from"] = take["state"]
                    take["paused_remaining"] = max(0, (take.get("deadline") or 0) - time.time())
                    self.stage(take, "PAUSED")
                    self.log("markers", {"kind": "console_restart_pause"}, take["id"])

    @contextlib.contextmanager
    def transaction(self):
        with self.io, self.db:
            yield

    def meta(self, key, default=None):
        row = self.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key, value):
        self.db.execute(
            "INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, encode(value)),
        )

    def read_device(self, device_id):
        row = self.db.execute("SELECT data FROM device WHERE id=?", (device_id,)).fetchone()
        return json.loads(row[0]) if row else {}

    def save_device(self, device_id, data):
        self.db.execute(
            "INSERT INTO device VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
            (device_id, encode(data)),
        )

    def log(self, kind, data, take_id=None):
        now = time.time()
        value = {
            "ts": utc(now), "monotonic_ns": time.monotonic_ns(), "clock_id": self.local_boot,
            "session_id": self.run.name, "take_id": take_id, **data,
        }
        self.db.execute(
            "INSERT INTO evidence(kind,ts,take_id,data) VALUES (?,?,?,?)",
            (kind, now, take_id, encode(value)),
        )

    def current_take(self):
        active = self.meta("active_take")
        if not active:
            return None
        row = self.db.execute("SELECT data FROM take WHERE id=?", (active,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_take(self, take):
        self.db.execute(
            "INSERT INTO take VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
            (take["id"], take["slot"], encode(take)),
        )

    def stage(self, take, state, seconds=None):
        now = time.time()
        take.update(
            state=state, stage_started_at=utc(now), stage_epoch=now,
            deadline=now + seconds if seconds is not None else None,
        )
        self.save_take(take)
        self.log("markers", {
            "kind": "stage", "state": state, "trial_id": take["trial_id"],
            "shot_id": take["shot_id"], "planned_deadline": utc(now + seconds) if seconds is not None else None,
        }, take["id"])

    def shot_for_take(self, take):
        shot = self.shots[take["shot_id"]]
        if take.get("variant") == AUTO_VARIANT:
            return self.automated_shot(shot, take["film_plan"])
        if take.get("variant") == "single_box" and shot.get("alternate"):
            return {**shot, **shot["alternate"]}
        return shot

    @staticmethod
    def automated_shot(shot, clip):
        return {**shot, **clip, "prepare": "스마트폰 녹화를 시작한 뒤 시작 버튼을 눌러 주세요.",
                "subcases": [], "cues": [], "method_id": "automatic-demo", "run_kind": "showcase",
                "planned_label": "automatic_showcase"}

    def new_take(self, shot, run_kind=None, condition=None, repeat_budget=1, retry=None, variant=None):
        base = shot
        film_plan = self.filming.clip_for(shot["id"]) if variant == AUTO_VARIANT else None
        if film_plan:
            base = self.automated_shot(shot, film_plan)
            run_kind = "measurement" if film_plan.get("mode") == "screen" else "showcase"
            condition = None
        elif variant == "single_box" and shot.get("alternate"):
            base = {**shot, **shot["alternate"]}
            run_kind = "pilot"
        count = self.db.execute("SELECT COUNT(*)+1 FROM take").fetchone()[0]
        take = {
            "id": f'T{count:04d}', "trial_id": f'R{count:04d}', "slot": count,
            "shot_id": shot["id"], "variant": variant, "retry_of": retry, "cycle": count,
            "session_id": self.run.name, "started_at": utc(), "phone_confirmed": False,
            "run_kind": run_kind or base.get("run_kind", "pilot"),
            "planned_label": condition or base.get("planned_label"),
            "condition": condition, "repeat_budget": repeat_budget,
            "countdown_seconds": COUNTDOWN, "observed_label": None, "validity": "pending",
            "execution_mode": "simulation" if self.simulation else "real_hardware",
            "stimulus_kind": "synthetic" if self.simulation else "physical",
            "compute_placement": "Pi edge; Windows central console",
            "actuator_placement": "Pi GPIO if enabled",
            "device_ids": base["devices"], "method_id": base.get("method_id"),
        }
        if film_plan:
            take.update(film_plan=film_plan, countdown_seconds=self.filming.countdown,
                        demonstration_scope=film_plan["scope"], dataset_role="showcase")
            if film_plan.get("software_fault") and not self.simulation:
                take["stimulus_kind"] = "software_fault_injection"
        self.set_meta("active_take", take["id"])
        self.stage(take, "PREFLIGHT")
        reasons = self.block_reasons(base, self.capabilities())
        if reasons:
            take["error"] = " / ".join(reasons)
            self.stage(take, "BLOCKED")
        else:
            self.stage(take, "EXPLAIN")
        return take

    def transport_blocked(self, device_id):
        with self.io:
            data = self.read_device(device_id)
        return float(data.get("blocked_until", 0)) > time.time() or data.get("decommissioned", False)

    def pending_settings(self, device_id, health):
        with self.io:
            data = self.read_device(device_id)
        pending = data.get("pending_settings")
        if pending:
            if pending["version"] == health.get("applied_config_version"):
                self.settings_result(device_id, pending, health)
            elif time.time() >= data.get("settings_retry_at", 0):
                return pending
        return None

    def settings_error(self, device_id, pending, error):
        with self.transaction():
            data = self.read_device(device_id)
            if data.get("pending_settings") != pending:
                return
            retry_after = 15 if data.get("settings_error") == error else 4
            new_error = data.get("settings_error") != error
            data["settings_error"] = error
            data["settings_retry_at"] = time.time() + retry_after
            self.save_device(device_id, data)
            if new_error:
                self.log("ota" if "sha256" in pending else "operator_actions", {
                    "device_id": device_id, "kind": "settings_retry", "version": pending["version"], "error": error,
                })

    def settings_result(self, device_id, pending, result):
        with self.transaction():
            data = self.read_device(device_id)
            if data.get("pending_settings") != pending or result.get("applied_config_version") != pending["version"]:
                return
            data.update(pending_settings=None, settings_error=None)
            if "decommissioned" in pending["settings"]:
                data["decommissioned"] = pending["settings"]["decommissioned"]
            self.save_device(device_id, data)
            self.log("ota" if "sha256" in pending else "operator_actions", {
                "device_id": device_id, "kind": "edge_settings_confirmed",
                "version": pending["version"], "result": result,
            })

    def ingest(self, device_id, health, records, payload_bytes):
        now = time.time()
        committed = []
        new_intrusions = []
        with self.transaction():
            for record in records:
                record_id = record.get("record_id")
                if not record_id or record.get("device_id") != device_id:
                    raise WorkflowError("Pi 레코드에 잘못된 장치 ID 또는 항목 ID가 있습니다.")
                result = self.db.execute(
                    "INSERT OR IGNORE INTO record VALUES (?,?,?,?,?)",
                    (record_id, device_id, record["kind"], now, encode(record)),
                )
                if result.rowcount == 0:
                    stored = self.db.execute("SELECT data FROM record WHERE id=?", (record_id,)).fetchone()
                    if json.loads(stored[0]) != record:
                        raise WorkflowError("동일한 Pi 항목 ID가 다른 내용을 가리킵니다.")
                elif record.get("event_type") == "camera_access_unauthorized":
                    new_intrusions.append(record)
                committed.append(record_id)
            data = self.read_device(device_id)
            previous = data.get("last_received")
            data.update(health=health, last_received=now, last_error=None)
            self.save_device(device_id, data)
            for intrusion in new_intrusions:
                self.correlate_intrusion(intrusion, now)
            if previous is None or now - previous > 4:
                self.log("health", {"device_id": device_id, "kind": "edge_received", "health": health})
            self.log("transport", {
                "device_id": device_id, "kind": "poll_commit", "record_count": len(records),
                "unique_committed_count": self.db.execute(
                    "SELECT COUNT(*) FROM record WHERE device_id=? AND received=?", (device_id, now),
                ).fetchone()[0],
                "application_payload_bytes": payload_bytes, "includes_ssh_http_overhead": False,
                "edge_pending_before_ack": health.get("pending"), "edge_boot_id": health.get("boot_id"),
            })
        return committed

    def correlate_intrusion(self, event, received):
        other = next(key for key in self.devices if key != event["device_id"])
        by_time = timestamp(event["wall_time"])
        if by_time is None:
            return
        candidates = []
        for row in self.db.execute(
            "SELECT data FROM record WHERE device_id=? AND kind='event' AND received>=? AND "
            "json_extract(data,'$.event_type')='camera_access_unauthorized' ORDER BY received DESC LIMIT 250",
            (other, received - 86400),
        ):
            prior = json.loads(row[0])
            gap = abs(timestamp(prior["wall_time"]) - by_time)
            if gap <= 300:
                candidates.append((prior.get("camera_trial") != event.get("camera_trial"), gap, prior["record_id"], prior))
        if not candidates:
            return
        _, gap, _, prior = min(candidates)
        first, second = sorted((event, prior), key=lambda item: (item["wall_time"], item["record_id"]))
        event_ids = [item["record_id"] for item in (first, second)]
        identifier = str(uuid.uuid5(uuid.NAMESPACE_URL, "/".join(event_ids)))
        correlated = {
            "record_id": identifier, "event_type": "camera_cross_box_incident", "severity": "alarm",
            "wall_time": utc(received), "box_order": [first["device_id"], second["device_id"]],
            "event_ids": event_ids, "event_times": [first["wall_time"], second["wall_time"]],
            "event_gap_s": round(gap, 3), "window_s": 300, "basis": "edge_wall_clock",
            "arrival_reversed": event["record_id"] == first["record_id"],
        }
        self.db.execute("INSERT OR IGNORE INTO record VALUES (?,?,?,?,?)",
                        (identifier, "OPS", "event", received, encode(correlated)))

    def transport_ack(self, device_id, payload, ack, count):
        with self.transaction():
            self.log("transport", {
                "device_id": device_id, "kind": "ack", "record_count": len(payload["record_ids"]),
                "record_ids": payload["record_ids"], "edge_response": ack,
                "application_payload_bytes": count, "includes_ssh_http_overhead": False,
            })

    def connection_error(self, device_id, error):
        with self.transaction():
            data = self.read_device(device_id)
            if data.get("last_error") != error:
                self.log("health", {"device_id": device_id, "kind": "edge_error", "error": error})
            data["last_error"] = error
            self.save_device(device_id, data)

    @staticmethod
    def part_status(part, absent="unknown"):
        return part.get("status", absent) if isinstance(part, dict) else (part or absent)

    def device_view(self, now=None):
        now = time.time() if now is None else now
        output = []
        for device_id, device in self.devices.items():
            data = self.read_device(device_id)
            health = data.get("health") or {}
            last = data.get("last_received")
            if data.get("decommissioned"):
                connection = "decommissioned"
            elif data.get("blocked_until", 0) > now:
                connection = "blocked"
            elif last is not None and now - last <= 4:
                connection = "connected"
            else:
                connection = "stale" if last is not None else "unknown"
            sensor = health.get("serial") or {}
            camera = health.get("camera") or {}
            actuator = dict(health.get("actuator") or {})
            observation = data.get("alarm_observation")
            if observation and actuator.get("status") == "gpio_ready_physical_response_unverified":
                actuator.update(physical_verified=True, observation=observation, status="ok")
            latest = health.get("latest_sensor") or {}
            publish_sample = latest.get("data", latest)
            output.append({
                "id": device_id, "ip": device["ip"], "hostname": device["hostname"],
                "identity": device["identity"], "model": device["model"], "role": device["edge"]["role"],
                "connection": connection, "window_status": connection, "last_received": utc(last) if last else None,
                "last_error": data.get("last_error") or self.deployment.get(device_id, {}).get("error"),
                "settings_error": data.get("settings_error"),
                "serial_status": sensor.get("state", "unknown"), "sensor_detail": sensor or device["sensor_probe"],
                "sensor_health": health.get("sensors") or {},
                "sensor_demo": health.get("sensor_demo"),
                "sensor_demo_supported": health.get("sensor_demo_supported", False),
                "camera_status": self.part_status(camera), "camera_detail": camera or device["camera_probe"],
                "camera_personnel": health.get("camera_personnel", []),
                "camera_access_window": health.get("camera_access_window", ["09:00", "17:00"]),
                "alarm_status": self.part_status(actuator), "alarm_detail": actuator,
                "storage_status": self.part_status(health.get("storage")), "storage_detail": health.get("storage") or device["storage_probe"],
                "latest_sample": publish_sample, "policy": health.get("access_policy") or health.get("applied_config_version"),
                "desired_config_version": data.get("desired_version"),
                "applied_config_version": health.get("applied_config_version"),
                "config_hash": health.get("applied_config_sha256"),
                "version": health.get("edge_version"), "method_id": health.get("method_id"),
                "boot_id": health.get("boot_id"), "pending": health.get("pending"),
                "override": data.get("override") if (data.get("override") or {}).get("until", 0) > now else None,
            })
        return output

    def capabilities(self, devices=None):
        caps = {}

        def add(name, ready, reason):
            caps[name] = {"ready": bool(ready), "reason": None if ready else reason}

        for device in devices or self.device_view():
            key = device["id"]
            connected = device["connection"] == "connected"
            add(f"edge_{key}", connected, f"{key} 상자의 최근 edge 수신을 확인해 주세요.")
            add(f"sensors_{key}", connected and device["serial_status"] in {"ok", "streaming", "healthy"},
                f'{key} 상자 센서 데이터 미수신. {self.devices[key]["sensor_probe"]}')
            add(f"camera_{key}", connected and device["camera_status"] in {"ok", "frame_read_confirmed"},
                f"{key} 상자 카메라 프레임 확인이 필요합니다.")
            detail = device["camera_detail"]
            camera_model = connected and isinstance(detail, dict) and detail.get("recognition") == "ready" and not detail.get("fault_injected")
            add(f"vision_{key}", camera_model, f"{key} 상자의 실시간 카메라 모델을 확인하고 있습니다.")
            add(f"personnel_{key}", camera_model and bool(device["camera_personnel"]),
                f"{key} 상자에 촬영 참가자 한 명을 등록하고 동기화해 주세요.")
            add(f"closed_access_{key}", camera_model and device["policy"] == "Closed Anytime",
                f"{key} 상자의 출입 정책을 등록자만 언제든 출입으로 설정해 주세요.")
            add(f"closed_box_{key}", camera_model and device["policy"] == "Closed",
                f"양쪽 거절 시연을 위해 {key} 상자의 출입 정책을 모든 출입 거절로 설정해 주세요.")
            alarm = device["alarm_detail"]
            add(f"alarm_{key}", connected and isinstance(alarm, dict) and alarm.get("physical_verified") is True,
                f"{key} 상자 LED와 버저의 실제 반응을 관찰해 주세요.")
            add(f"gpio_{key}", connected and alarm.get("filming_supported") is True and not alarm.get("filming_output"),
                f"{key} 상자의 표시등 구동 준비 상태를 확인하고 있습니다.")
            add(f"demo_{key}", connected and device["serial_status"] == "streaming"
                and device.get("sensor_demo_supported") and alarm.get("filming_supported")
                and not alarm.get("filming_output") and not device.get("sensor_demo"),
                f"{key} 상자의 실제 센서 수신과 경보 구동 준비 상태를 확인해 주세요.")
        add("face", any(caps.get(f"personnel_{key}", {}).get("ready") for key in self.devices),
            "촬영 참여자의 실제 카메라 등록 및 인식 검증이 필요합니다.")
        add("training", False, "기기별 정상·사건 수집과 별도 검증이 필요합니다.")
        add("environment_calibrated", False, "온도·습도 센서 안정화와 실제 변화 검증이 필요합니다.")
        add("ota", False, "app/model/config 업데이트와 known-good 복구 검증이 필요합니다.")
        add("sync", self.meta("transport_recovery_probed", False), "복구 후 Pi outbox의 대조가 필요합니다.")
        add("correlation", bool(self.db.execute(
            "SELECT 1 FROM record WHERE device_id='OPS' AND kind='event' LIMIT 1",
        ).fetchone()), "두 상자의 출입 사건 연관 기록이 필요합니다.")
        add("ops", True, "")
        add("report", True, "")
        add("media", True, "")
        alarm_event = any(
            json.loads(row[0]).get("severity") == "alarm"
            for row in self.db.execute("SELECT data FROM record WHERE kind='event' ORDER BY received DESC LIMIT 500")
        )
        add("alarm_event", alarm_event, "실제로 발생한 경보가 기록된 후 운영자 장면을 촬영해 주세요.")
        return caps

    @staticmethod
    def block_reasons(shot, capabilities):
        return [
            capabilities.get(key, {}).get("reason") or f"{key} 검증이 필요합니다."
            for key in shot.get("prerequisites", [])
            if not capabilities.get(key, {}).get("ready", False)
        ]

    def catalog(self):
        with self.io:
            caps = self.capabilities()
            output = []
            for shot in self.shots.values():
                reasons = self.block_reasons(shot, caps)
                item = {**shot, "ready": not reasons, "block_reasons": reasons}
                if shot.get("alternate"):
                    alternate = {**shot["alternate"], "variant": "single_box"}
                    alternate["block_reasons"] = self.block_reasons(alternate, caps)
                    alternate["ready"] = not alternate["block_reasons"]
                    item["alternate"] = alternate
                output.append(item)
            return {**self.catalog_source, "shots": output}

    def filming_catalog(self):
        with self.io:
            capabilities = self.capabilities()
            completed = [
                (take["shot_id"], (take.get("film_plan") or {}).get("revision"))
                for row in self.db.execute("SELECT data FROM take")
                if (take := json.loads(row[0])).get("demo_result") == "completed"
            ]
            slots = []
            for shot_id, shot in self.shots.items():
                if shot_id not in self.filming.clips and shot_id not in self.filming.visible_pending:
                    continue
                item = {"id": shot_id, "presentation": shot["presentation"], "title": shot["title"], "automatic": False}
                if clip := self.filming.clip_for(shot_id):
                    reasons = self.block_reasons(clip, capabilities)
                    count = completed.count((shot_id, clip.get("revision")))
                    item.update(clip, automatic=True, completed=count > 0, completed_count=count,
                                ready=not reasons, block_reasons=reasons)
                slots.append(item)
            return {"shots": slots, "countdown_seconds": self.filming.countdown,
                    "presentations": self.filming.presentations}

    def scenario_view(self):
        with self.io:
            shots = {shot["id"]: shot for shot in self.filming_catalog()["shots"]}
            checks = {}
            for row in self.requirements():
                checks.setdefault(row["requirement_id"], []).append(row)
            groups = []
            for requirement in self.catalog_source["requirements"]:
                key = requirement["id"]
                plan = self.scenario_plan.get(key, {})
                rows = checks.get(key, [])
                groups.append({
                    "id": key, "title": requirement["title"], **plan, "checks": rows,
                    "verified": sum(row["status"] == "verified_pass" for row in rows),
                    "slots": [{name: shots[slot].get(name) for name in
                               ("id", "presentation", "title", "ready", "mode", "completed_count", "block_reasons")}
                              for slot in plan.get("slots", []) if slot in shots],
                })
            return {"groups": groups}

    def screen_take(self, identifier):
        with self.io:
            row = self.db.execute("SELECT data FROM take WHERE id=?", (identifier,)).fetchone()
            if not row:
                raise WorkflowError("실험 기록을 찾을 수 없습니다.")
            take = json.loads(row[0])
            progress = []
            media = []
            for found in self.db.execute(
                "SELECT kind,data FROM evidence WHERE take_id=? AND kind IN ('markers','media') ORDER BY n",
                (identifier,),
            ):
                data = json.loads(found[1])
                if found[0] == "media" and data["media_type"] == "screen":
                    media.append(data)
                elif data.get("kind") == "automatic_step":
                    progress.append(data)
            return {"take": self.take_view(take), "steps": progress[-160:], "media": media}

    def measurement_review(self):
        groups = {
            "fixed": {"label": "고정 상자 · 접촉 / 이동", "shots": {"P2-03", "P3-04"}},
            "mobile": {"label": "이동 상자 · 정상 운반 / 흔들림", "shots": {"P2-04", "P3-05", "P4-07"}},
            "humidity": {"label": "습도 · 마른 휴지 / 젖은 휴지", "shots": {"P2-05"}},
            "light": {"label": "조도 · 짧은 그림자 / 지속 가림", "shots": {"P2-06"}},
        }
        with self.io:
            takes = [json.loads(row[0]) for row in self.db.execute("SELECT data FROM take ORDER BY slot")]
        result = []
        for group in groups.values():
            trials = [take for take in takes if take["shot_id"] in group["shots"]
                      and take.get("conditions_confirmed_at") and take.get("execution_mode") == "real_hardware"
                      and take.get("demo_result") == "completed" and len(take.get("sensor_comparisons", [])) == 2]
            benign = [item["sensor_comparisons"][0] for item in trials]
            stimulus = [item["sensor_comparisons"][1] for item in trials]

            def reactions(observations):
                return {
                    "raw": sum(item["raw_reactions"] > 0 for item in observations),
                    "filtered": sum(item["filtered_reactions"] > 0 for item in observations),
                }

            counts = len(trials)
            negative, positive = reactions(benign), reactions(stimulus)
            passed = negative["filtered"] == 0 and positive["filtered"] == counts and negative["filtered"] <= negative["raw"]
            result.append({"label": group["label"], "trials": counts, "normal": negative, "stimulus": positive,
                           "minimum_trials": 3, "passed": passed if counts >= 3 else None,
                           "confirmed_take_ids": [take["id"] for take in trials]})
        return result

    def sensor_trace(self, device_id):
        if device_id not in self.devices:
            raise WorkflowError("그래프를 볼 상자를 선택해 주세요.")
        with self.io:
            rows = self.db.execute(
                "SELECT id,data FROM record WHERE device_id=? AND kind='sensor' "
                "ORDER BY received DESC LIMIT 150", (device_id,),
            ).fetchall()
            events = self.db.execute(
                "SELECT data FROM record WHERE device_id=? AND kind='event' "
                "ORDER BY received DESC LIMIT 35", (device_id,),
            ).fetchall()
            info = next(view for view in self.device_view() if view["id"] == device_id)
        points = []
        for row in reversed(rows):
            item = json.loads(row["data"])
            if item.get("stabilized") is False:
                continue
            sampled = timestamp(item.get("wall_time"))
            if sampled is not None and isinstance(item.get("data"), dict):
                points.append({"id": row["id"], "t": sampled, "values": item["data"],
                               "fault_targets": item.get("fault_targets", [])})
        points.sort(key=lambda entry: entry["t"])
        return {
            "device_id": device_id, "connection": info["connection"], "points": points,
            "markers": [
                {"demo_id": event.get("demo_id"), "source_sensor_id": event.get("source_sensor_id"),
                 "level": event.get("severity"), "t": timestamp(event.get("sample_wall_time"))}
                for row in events if (event := json.loads(row[0])).get("event_type") == "sensor_film_transition"
            ],
        }

    def take_view(self, take):
        if not take:
            return None
        shot = self.shot_for_take(take)
        view = {**take}
        view["due_at"] = utc(take["deadline"]) if take.get("deadline") else None
        view["remaining_seconds"] = max(0, take["deadline"] - time.time()) if take.get("deadline") else 0
        elapsed = time.time() - take["stage_epoch"] + take.get("resumed_recording_elapsed", 0)
        active = [
            cue for cue in shot["cues"]
            if take["state"] == "RECORDING" and cue["offset_seconds"] <= elapsed
        ]
        view["active_cue"] = active[-1] if active else None
        view["shot"] = shot
        view["slate"] = (
            f'{self.run.name} / {take["shot_id"]} / {take["id"]} / {take.get("method_id") or "pending"}'
            f' / {"+".join(take["device_ids"])} / {take["execution_mode"]}'
        )
        return view

    def acknowledge_set(self):
        rows = self.db.execute("SELECT data FROM evidence WHERE kind='operator_actions'")
        return {value["event_id"] for row in rows if (value := json.loads(row[0])).get("kind") == "ack"}

    def event_view(self, rows):
        acknowledged = self.acknowledge_set()
        output = []
        for row in rows:
            data = json.loads(row["data"])
            details = data.get("event", data)
            output.append({
                "id": row["id"], "device_id": row["device_id"],
                "kind": details.get("event_type") or details.get("kind") or row["kind"],
                "severity": details.get("severity", "info"), "details": details,
                "ts": data.get("wall_time") or utc(row["received"]),
                "received_at": utc(row["received"]), "acknowledged": row["id"] in acknowledged,
            })
        return output

    def status(self):
        with self.io:
            devices = self.device_view()
            take = self.current_take()
            rows = self.db.execute(
                "SELECT * FROM record WHERE kind='event' ORDER BY received DESC LIMIT 35",
            ).fetchall()
            takes = [json.loads(row[0]) for row in self.db.execute("SELECT data FROM take")]
            return {
                "session_id": self.run.name, "execution_mode": "simulation" if self.simulation else "real_hardware",
                "devices": devices, "take": self.take_view(take), "events": self.event_view(rows),
                "capabilities": self.capabilities(devices), "generated_at": utc(),
                "counts": {
                    "takes": sum(item.get("phone_confirmed", False) for item in takes),
                    "saved_takes": sum(item["state"] in {"SAVED", "NEXT"} and item.get("reviewed_at") is not None for item in takes),
                    "trials": sum(item.get("reviewed_at") is not None and item["validity"] == "valid" for item in takes),
                    "verified_requirements": self.verified_requirements(),
                    "samples": self.db.execute("SELECT COUNT(*) FROM record WHERE kind='sensor'").fetchone()[0],
                    "completed_demonstrations": sum(item.get("demo_result") == "completed" for item in takes),
                },
            }

    def release_transport(self, take=None):
        for device_id in self.devices:
            data = self.read_device(device_id)
            if data.get("blocked_until", 0) > time.time() or data.get("override"):
                data.update(blocked_until=0, override=None)
                self.save_device(device_id, data)
                self.log("operator_actions", {"device_id": device_id, "kind": "restore"}, take["id"] if take else None)

    def tick(self):
        with self.transaction():
            take = self.current_take()
            if not take or take["state"] not in ACTIVE or time.time() < take["deadline"]:
                return
            shot = self.shot_for_take(take)
            automated = take.get("variant") == AUTO_VARIANT
            if take["state"] == "COUNTDOWN":
                reasons = self.block_reasons(shot, self.capabilities())
                if reasons:
                    take.update(error=" / ".join(reasons), validity="protocol_invalid")
                    if not automated:
                        self.release_transport(take)
                    self.stage(take, "FAILED")
                    return
                take["recording_started_at"] = utc()
                self.log("markers", {
                    "kind": "GO_cue", "physical_onset": None, "trial_id": take["trial_id"],
                }, take["id"])
                self.stage(take, "RECORDING", shot["duration_seconds"])
                if automated:
                    try:
                        self.filming.start(take)
                    except FilmError as exc:
                        take.update(error=str(exc), demo_result="failed", validity="unknown")
                        self.stage(take, "FAILED")
            elif take["state"] == "RECORDING":
                if automated:
                    return
                take["recording_ended_at"] = utc()
                self.stage(take, "POST_ROLL", POST_ROLL)
            else:
                if automated:
                    take.update(demo_result="completed", validity="unknown", reviewed_at=utc(),
                                media_status="awaiting_media", ground_truth_source="pi_command_and_central_evidence")
                    self.stage(take, "SAVED")
                else:
                    self.release_transport(take)
                    self.stage(take, "REVIEW")

    def film_progress(self, take_id, progress, outcome):
        with self.transaction():
            take = self.current_take()
            if not take or take["id"] != take_id:
                return
            self.log("markers", {"kind": "automatic_step", "shot_id": take["shot_id"],
                                 **progress, "outcome": outcome}, take_id)
            if take["state"] == "RECORDING":
                take["film_progress"] = progress
                if outcome and outcome.get("comparison"):
                    take.setdefault("sensor_comparisons", []).append(outcome["comparison"])
                self.save_take(take)

    def film_finished(self, take_id, result, error):
        with self.transaction():
            take = self.current_take()
            if not take or take["id"] != take_id or take["state"] not in {"RECORDING", STOPPING}:
                return
            take["recording_ended_at"] = utc()
            if error:
                take.update(demo_result="failed", validity="unknown", error=error)
                self.stage(take, "FAILED")
            elif result == "aborted" or take["state"] == STOPPING:
                take.update(demo_result="aborted", validity="aborted")
                self.stage(take, "ABORTED")
            else:
                self.stage(take, "POST_ROLL", POST_ROLL)

    def actuator_or_policy(self, device_id, path, payload):
        poller = self.pollers.get(device_id)
        if poller is None:
            raise WorkflowError("연결된 Pi edge가 필요합니다.")
        if self.transport_blocked(device_id):
            raise WorkflowError("edge 데이터 경로가 차단되어 있습니다.")
        return poller.command(path, payload)

    def camera_capture(self, device_id):
        if device_id not in self.devices:
            raise WorkflowError("A 또는 B 카메라를 선택해 주세요.")
        frame = self.actuator_or_policy(device_id, "/camera/frame", None)
        if frame.get("device_id") != device_id:
            raise WorkflowError("카메라 응답의 상자 ID가 일치하지 않습니다.")
        return frame

    def camera_action(self, request):
        action = request.get("action")
        device = request.get("device_id")
        if device not in self.devices:
            raise WorkflowError("A 또는 B 카메라를 선택해 주세요.")
        with self.io:
            take = self.current_take()
            if take and take["state"] in ACTIVE | {STOPPING}:
                raise WorkflowError("진행 중인 촬영이 끝나면 카메라 설정을 변경할 수 있습니다.")
        if action == "control":
            return self.actuator_or_policy(device, "/camera/control",
                                           {key: request.get(key) for key in ("mode", "owner", "seconds")})
        if action == "policy":
            policy = request.get("policy")
            window = request.get("window")
            if policy not in POLICIES:
                raise WorkflowError("출입 정책을 선택해 주세요.")
            try:
                validate_window(window)
            except ValueError as exc:
                raise WorkflowError("허용 시간의 시작과 끝을 다르게 지정해 주세요.") from exc
            with self.transaction():
                version = self.queue_settings(device, {"access_policy": policy, "access_window": window})
                self.log("operator_actions", {"kind": "camera_policy_requested", "device_id": device,
                                              "policy": policy, "window": window, "version": version})
            return {"version": version, "boxes": [device]}
        if action not in {"enroll", "revoke"}:
            raise WorkflowError("카메라에서 할 작업을 선택해 주세요.")
        name = request.get("name")
        boxes = request.get("boxes")
        if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
            raise WorkflowError("등록 별칭을 1~32자로 입력해 주세요.")
        if not isinstance(boxes, list) or not boxes or len(boxes) > len(self.devices) or any(
            not isinstance(box, str) or box not in self.devices for box in boxes
        ):
            raise WorkflowError("권한을 적용할 상자 A 또는 B를 선택해 주세요.")
        boxes = list(dict.fromkeys(boxes))
        profile = None
        if action == "enroll":
            if request.get("consent") is not True:
                raise WorkflowError("카메라 앞 참가자가 이 실습에 등록하는 데 동의했는지 확인해 주세요.")
            result = self.actuator_or_policy(device, "/camera/enroll", {})
            profile = {"name": name, "template": result.get("template"), "method": result.get("method")}
            validate_profiles([profile])
        versions = {}
        with self.transaction():
            for box in boxes:
                assigned = self.read_device(box).get("camera_profiles", [])
                updated = [person for person in assigned if person["name"].casefold() != name.casefold()]
                if profile:
                    updated.append(profile)
                validate_profiles(updated)
                versions[box] = self.queue_settings(box, {"people": updated})
            self.log("operator_actions", {"kind": f"camera_personnel_{action}", "boxes": boxes, "person": name,
                                          "method": FACE_METHOD, "versions": versions})
        return {"boxes": boxes, "versions": versions}

    def queue_settings(self, device_id, changes, checksum=False):
        data = self.read_device(device_id)
        pending = data.get("pending_settings") or {}
        settings = {**pending.get("settings", {}), **changes}
        version = f'config-{uuid.uuid4().hex[:10]}'
        pending = {"version": version, "settings": settings}
        if checksum:
            pending["sha256"] = hashlib.sha256(encode(dict(sorted(settings.items()))).encode()).hexdigest()
        data.update(desired_version=version, pending_settings=pending, settings_error=None, settings_retry_at=0)
        if "access_policy" in settings:
            data["desired_policy"] = settings["access_policy"]
        if "people" in settings:
            data["camera_profiles"] = settings["people"]
        self.save_device(device_id, data)
        return version

    def action(self, payload):
        action = payload.get("action")
        action_id = payload.get("action_id")
        if not isinstance(action_id, str) or not 1 <= len(action_id) <= 128:
            raise WorkflowError("작업 ID가 필요합니다.")
        actor = str(payload.get("operator") or "local_operator")[:80]
        with self.transaction():
            if self.db.execute("SELECT 1 FROM action WHERE id=?", (action_id,)).fetchone():
                return
            take = self.current_take()
            self.apply_action(action, payload, take, actor)
            self.db.execute("INSERT INTO action VALUES (?,?)", (action_id, time.time()))

    def apply_action(self, action, payload, take, actor):
        automated = take is not None and take.get("variant") == AUTO_VARIANT
        if action == "ack":
            event_id = payload.get("event_id")
            if not self.db.execute("SELECT 1 FROM record WHERE id=? AND kind='event'", (event_id,)).fetchone():
                raise WorkflowError("선택한 사건을 찾을 수 없습니다.")
            self.log("operator_actions", {"kind": "ack", "operator": actor, "event_id": event_id})
            return
        if action in {"override", "clear_override", "transport_block", "transport_restore", "onboard", "decommission",
                      "request_policy", "config_update", "alarm_observed"}:
            if automated and take["state"] in ACTIVE | {STOPPING}:
                raise WorkflowError("자동 시연이 끝난 뒤 장비를 직접 조작할 수 있습니다.")
            self.device_action(action, payload, take, actor)
            return
        if action == "select":
            if take and take["state"] not in EDITABLE:
                raise WorkflowError("진행 중인 테이크를 먼저 검토하거나 중단해 주세요.")
            shot_id = payload.get("shot_id")
            if shot_id not in self.shots:
                raise WorkflowError("촬영 장면을 선택해 주세요.")
            run_kind = payload.get("run_kind")
            budget = payload.get("repeat_budget", 1)
            if run_kind and run_kind not in RUN_KINDS:
                raise WorkflowError("지원되는 촬영 목적을 선택해 주세요.")
            if isinstance(budget, bool) or not isinstance(budget, int) or not 1 <= budget <= 20:
                raise WorkflowError("반복 횟수는 1~20회로 지정해 주세요.")
            variant = payload.get("variant")
            supported = (variant == AUTO_VARIANT and self.filming.clip_for(shot_id)) or (
                variant == "single_box" and self.shots[shot_id].get("alternate")
            )
            if variant and not supported:
                raise WorkflowError("지원되는 촬영안을 선택해 주세요.")
            self.new_take(self.shots[shot_id], run_kind, payload.get("condition"), budget, variant=variant)
            return
        if not take:
            raise WorkflowError("촬영 장면을 먼저 선택해 주세요.")
        shot = self.shot_for_take(take)
        requested_id = payload.get("take_id")
        if requested_id and requested_id != take["id"]:
            raise WorkflowError("다른 테이크가 열려 있습니다. 화면을 갱신해 주세요.")
        state = take["state"]
        if action == "confirm_conditions" and state == "SAVED":
            if not take.get("phone_confirmed") or len(take.get("sensor_comparisons", [])) != 2:
                raise WorkflowError("두 촬영 구간을 모두 촬영한 실측 테이크가 필요합니다.")
            if not take.get("conditions_confirmed_at"):
                take["conditions_confirmed_at"] = utc()
                self.save_take(take)
                self.log("ground_truth", {"kind": "operator_confirmed_video_conditions", "operator": actor,
                                          "labels": [row["condition"] for row in take["sensor_comparisons"]]}, take["id"])
            return
        if action == "marker" and state in ACTIVE:
            self.log("markers", {
                "kind": "display_sync", "browser_wall_time": payload.get("browser_wall_time"),
                "flash_displayed": bool(payload.get("flash_displayed")), "beep_played": bool(payload.get("beep_played")),
                "trial_id": take["trial_id"], "clock_alignment": "unverified",
            }, take["id"])
        elif action == "explain_done" and state in {"EXPLAIN", "WAIT_READY"}:
            if state == "EXPLAIN":
                self.stage(take, "WAIT_READY")
        elif action == "ready" and state in {"EXPLAIN", "WAIT_READY"}:
            reasons = self.block_reasons(shot, self.capabilities())
            if reasons:
                raise WorkflowError(" / ".join(reasons))
            measurement_only = payload.get("measurement_only") is True or take["run_kind"] in {"measurement", "calibration", "training"}
            if automated:
                measurement_only = take["film_plan"].get("mode") == "screen"
                if measurement_only and payload.get("screen_capture") is not True:
                    raise WorkflowError("자동 화면 녹화를 시작한 뒤 실험을 실행해 주세요.")
            if not measurement_only and payload.get("phone_confirmed") is not True:
                raise WorkflowError("휴대폰 녹화를 시작한 뒤 준비 완료를 눌러 주세요.")
            if shutil.disk_usage(self.run).free < 256 * 1024 * 1024:
                raise WorkflowError("노트북에 256 MiB 이상 공간을 확보해 주세요.")
            take["phone_confirmed"] = not measurement_only and payload.get("phone_confirmed") is True
            take["measurement_only"] = measurement_only
            take["screen_capture_at_ready"] = payload.get("screen_capture") is True
            take["capture_started_at"] = utc()
            take["applied_edge_methods"] = {
                device["id"]: {key: device.get(key) for key in ("method_id", "version", "applied_config_version", "config_hash")}
                for device in self.device_view() if device["id"] in take["device_ids"]
            }
            if isinstance(payload.get("condition"), str) and payload["condition"]:
                take["condition"] = payload["condition"][:120]
            self.stage(take, "COUNTDOWN", take["countdown_seconds"])
        elif action == "pause" and state in ACTIVE:
            if automated:
                raise WorkflowError("자동 시연을 일시정지하려면 먼저 중단하고 장면을 다시 준비해 주세요.")
            take.update(paused_from=state, paused_remaining=max(0, take["deadline"] - time.time()))
            if state == "RECORDING":
                take["resumed_recording_elapsed"] = shot["duration_seconds"] - take["paused_remaining"]
            self.release_transport(take)
            self.stage(take, "PAUSED")
        elif action == "resume" and state == "PAUSED":
            reasons = self.block_reasons(shot, self.capabilities())
            if reasons:
                raise WorkflowError(" / ".join(reasons))
            self.stage(take, take["paused_from"], max(1, take["paused_remaining"]))
        elif action == "abort" and automated and state in {"RECORDING", STOPPING}:
            if state != STOPPING:
                self.stage(take, STOPPING)
                self.filming.cancel()
        elif action == "abort" and state not in {"SAVED", "NEXT", "ABORTED"}:
            take["validity"] = "aborted"
            if not automated:
                self.release_transport(take)
            self.stage(take, "ABORTED")
        elif action == "review" and state == "REVIEW":
            validity = payload.get("validity")
            label = str(payload.get("observed_label") or "").strip()[:300]
            reason = str(payload.get("reason") or "").strip()[:600]
            if validity not in {"valid", "protocol_invalid", "invalid", "unknown"} or not label and not reason:
                raise WorkflowError("실제 관찰한 행동 또는 제외 이유를 입력해 주세요.")
            if validity != "valid" and not reason:
                raise WorkflowError("시험을 제외하는 이유를 입력해 주세요.")
            take.update(observed_label=label or None, validity="protocol_invalid" if validity == "invalid" else validity,
                        reviewed_at=utc(),
                        review_reason=reason, media_status="awaiting_media" if take["phone_confirmed"] else "not_requested",
                        recording_quality=payload.get("recording_quality"),
                        ground_truth_source=str(payload.get("ground_truth_source") or "operator_review")[:120])
            self.log("ground_truth", {
                "trial_id": take["trial_id"], "planned_label": take["planned_label"], "observed_label": label or None,
                "validity": take["validity"], "reason": reason, "source": take["ground_truth_source"], "operator": actor,
                "onset": None,
            }, take["id"])
            self.stage(take, "SAVED")
        elif action == "retry" and state in {"REVIEW", "SAVED", "ABORTED", "FAILED", "BLOCKED", "NEXT"}:
            if state == "REVIEW":
                take["validity"] = "review_deferred"
                self.stage(take, "ABORTED")
            self.new_take(self.shots[take["shot_id"]], take["run_kind"], take.get("condition"),
                          take["repeat_budget"], take["id"], take.get("variant"))
        elif action in {"next", "defer"} and state in {"SAVED", "BLOCKED", "FAILED", "ABORTED", "EXPLAIN", "WAIT_READY", "NEXT"}:
            if action == "defer":
                take["deferred"] = True
            self.stage(take, "NEXT")
            if action == "next":
                self.set_meta("active_take", None)
        else:
            raise WorkflowError(f"{state} 단계에서는 해당 동작을 실행할 수 없습니다.")

    def device_action(self, action, payload, take, actor):
        device_id = payload.get("device_id")
        if device_id not in self.devices:
            raise WorkflowError("A 또는 B 상자를 선택해 주세요.")
        data = self.read_device(device_id)
        note = str(payload.get("note") or "").strip()[:600]
        if action == "override":
            duration = payload.get("duration_seconds", 60)
            if isinstance(duration, bool) or not isinstance(duration, int) or not 1 <= duration <= 300 or not note:
                raise WorkflowError("운영 메모와 종료 시간(1–300초)을 지정해 주세요.")
            data["override"] = {"operator": actor, "note": note, "until": time.time() + duration,
                                "scope": "central_operator_annotation"}
        elif action == "clear_override":
            data["override"] = None
        elif action == "transport_block":
            duration = payload.get("duration_seconds", 12)
            if isinstance(duration, bool) or not isinstance(duration, int) or not 1 <= duration <= 120:
                raise WorkflowError("데이터 경로 정지 시간은 1–120초입니다.")
            data["blocked_until"] = time.time() + duration
            if take:
                self.log("markers", {"kind": "perturbation_started", "device_id": device_id,
                                     "layer": "SSH edge HTTP polling", "duration_seconds": duration,
                                     "stimulus_kind": "software_fault_injection"}, take["id"])
        elif action == "transport_restore":
            data["blocked_until"] = 0
            self.log("markers", {"kind": "perturbation_ended", "device_id": device_id, "layer": "SSH edge HTTP polling"},
                     take["id"] if take else None)
        elif action == "alarm_observed":
            if payload.get("led") is not True or payload.get("buzzer") is not True:
                raise WorkflowError("LED와 버저 응답을 각각 실제로 보고 들었을 때만 확인해 주세요.")
            data["alarm_observation"] = {"operator": actor, "ts": utc()}
        elif action in {"onboard", "decommission", "request_policy", "config_update"}:
            policy = payload.get("policy")
            if action in {"request_policy", "config_update"}:
                if policy not in POLICIES:
                    raise WorkflowError("등록된 출입 정책을 선택해 주세요.")
                settings = {"access_policy": policy}
            else:
                settings = {"decommissioned": action == "decommission", "role": self.devices[device_id]["edge"]["role"]}
                # Re-enable management transport so the onboard setting can reach the device.
                if action == "onboard":
                    data["decommissioned"] = False
            self.save_device(device_id, data)
            self.queue_settings(device_id, settings, checksum=action == "config_update")
            data = self.read_device(device_id)
        self.save_device(device_id, data)
        self.log("operator_actions", {
            "kind": action, "device_id": device_id, "operator": actor, "note": note,
            "scope": "central_operator_annotation" if "override" in action else "central",
            "until": data.get("blocked_until") if "transport" in action else None,
            "desired_version": data.get("desired_version"),
            "policy": data.get("desired_policy"),
        }, take["id"] if take else None)

    def requirements(self):
        overrides = self.meta("requirement_checks", {})
        output = []
        for requirement in self.catalog_source["requirements"]:
            checks = requirement.get("checks", [])
            for check in checks:
                data = overrides.get(check["id"], {})
                output.append({
                    "requirement_id": requirement["id"], "title": requirement["title"],
                    "check_id": check["id"], "check": check["label"],
                    "status": data.get("status", "not_started"), **data,
                })
        return output

    def verified_requirements(self):
        rows = self.requirements()
        return sum(
            bool(checks) and all(row["status"] == "verified_pass" for row in checks)
            for requirement in self.catalog_source["requirements"]
            if (checks := [row for row in rows if row["requirement_id"] == requirement["id"]])
        )

    def report(self, start=None, end=None):
        now = time.time()
        lower = timestamp(start) or 0
        upper = timestamp(end) or now
        if upper < lower:
            raise WorkflowError("종료 시간이 시작 시간보다 빠릅니다.")
        with self.io:
            events = self.event_view(self.db.execute(
                "SELECT * FROM record WHERE kind='event' AND received BETWEEN ? AND ? ORDER BY received DESC LIMIT 500",
                (lower, upper),
            ).fetchall())
            categories = {}
            for event in events:
                severity = event["severity"]
                categories[severity] = categories.get(severity, 0) + 1
            actions = self.db.execute(
                "SELECT data FROM evidence WHERE kind='operator_actions' AND ts BETWEEN ? AND ? ORDER BY n DESC LIMIT 250",
                (lower, upper),
            )
            ota = [json.loads(row[0]) for row in self.db.execute(
                "SELECT data FROM record WHERE kind='ota' AND received BETWEEN ? AND ? ORDER BY received DESC LIMIT 250",
                (lower, upper),
            )]
            correlations = [event for event in events if event["kind"] == "camera_cross_box_incident"]
            visits = [
                {"box": event["device_id"], "person": event["details"].get("person"), "arrival_id": event["details"]["linked_event_id"],
                 "exit_at": event["ts"], "observed_seconds": event["details"]["observed_seconds"]}
                for event in events if event["kind"] == "camera_access_exit"
            ]
            environment = {}
            for key in self.devices:
                values = self.db.execute(
                    "SELECT data,received FROM record WHERE kind='sensor' AND device_id=? AND received BETWEEN ? AND ? "
                    "ORDER BY received DESC LIMIT 220", (key, lower, upper),
                ).fetchall()
                environment[key] = [
                    {"ts": json.loads(row[0]).get("wall_time") or utc(row[1]), **sample}
                    for row in reversed(values)
                    if (sample := json.loads(row[0]).get("data") or json.loads(row[0]).get("values"))
                ]
            return {
                "devices": self.device_view(now), "events": events, "event_counts": categories,
                "environment": environment, "correlations": correlations,
                "operator_actions": [json.loads(row[0]) for row in actions],
                "ota": ota, "occupancy": {"status": "observed" if visits else "no_observations", "visits": visits,
                                          "scope": "참가자가 카메라에 보인 시간"},
                "notes": ["기간 필터는 중앙 수신 시각 기준입니다.", "환경 값은 실제 센서 원신호이며 교정 전입니다.",
                          "이상 사건의 이미지 보존은 이 실습 모드에서 비활성화되어 있습니다."],
                "generated_at": utc(now), "start": utc(lower), "end": utc(upper),
            }

    def export_data(self):
        with self.io:
            takes = [json.loads(row[0]) for row in self.db.execute("SELECT data FROM take ORDER BY slot")]
            takes = [item for item in takes if item.get("capture_started_at") or item.get("recording_started_at")]
            counts = self.status()["counts"]
            types = {
                "sensor": "sensors", "event": "events", "health": "health", "ota": "ota",
                "operator_action": "operator_actions", "prediction": "predictions",
            }
            measurements = {name: [] for name in set(types.values()) | {"transport", "markers", "ground_truth"}}
            for row in self.db.execute("SELECT * FROM record ORDER BY received,id"):
                kind = types.get(row["kind"])
                if kind is not None:
                    measurements[kind].append({
                        **json.loads(row["data"]), "central_received_at": utc(row["received"]),
                        "session_id": self.run.name,
                    })
            media = []
            for row in self.db.execute("SELECT kind,data FROM evidence ORDER BY n"):
                data = json.loads(row["data"])
                if row["kind"] == "media":
                    media.append(data)
                elif row["kind"] in measurements:
                    measurements[row["kind"]].append(data)
            for take in takes:
                has_phone = any(row.get("take_id") == take["id"] and row.get("media_type") == "camera" for row in media)
                if take.get("phone_confirmed") and not has_phone:
                    media.append({"take_id": take["id"], "shot_id": take["shot_id"],
                                  "media_type": "camera", "status": "awaiting_media"})
            source_files = [file for file in self.source.rglob("*") if file.is_file()
                            and "__pycache__" not in file.parts and file.suffix in {".py", ".json", ".css", ".js", ".html"}]
            source_hashes = {file.relative_to(self.source).as_posix(): hashlib.sha256(file.read_bytes()).hexdigest()
                             for file in sorted(source_files)}
            filming_dates = sorted({
                dt.datetime.fromisoformat(take["capture_started_at"]).astimezone(ZoneInfo(self.timezone)).date().isoformat()
                for take in takes if take.get("phone_confirmed") and take.get("capture_started_at")
            })
            return {
                "session": {"session_id": self.run.name, "started_at": self.meta("started_at"),
                            "exported_at": utc(), "timezone": self.timezone,
                            "filming_date": filming_dates[0] if len(filming_dates) == 1 else None,
                            "filming_dates": filming_dates,
                            "execution_mode": "simulation" if self.simulation else "real_hardware", "counts": counts},
                "hardware": {"devices": self.device_view(), "mapping_basis": self.mapping_basis},
                "method_registry": {"methods": [
                    {"id": "V1", "status": "pilot", "scope": "edge observations and baseline rules, calibration pending",
                     "parameter_hash": source_hashes.get("devices.json"), "model_hash": None},
                    *({"id": key, "status": "pending"} for key in ("V2", "V3", "V4")),
                ]},
                "requirements_matrix": self.requirements(),
                "take_manifest": takes,
                "trial_manifest": [item for item in takes if item.get("recording_started_at")],
                "media_manifest": media, "metrics": self.meta("pilot_metrics", []),
                "measurements": measurements, "verified_media_root": self.media_root,
                "provenance": {
                    "source_snapshot_or_commit": {"files_sha256": source_hashes},
                    "config_resolved": {"devices": list(self.devices.values()), "timezone": self.timezone,
                                        "catalog_source": self.catalog_source["source"]},
                    "dataset_split": {"status": "pending_collection", "held_out_test_defined": False},
                    "analysis_version": {"version": 1, "clock_alignment": "unverified"},
                    "verification": {"deployment": self.deployment, "clock_alignment": "unverified",
                                     "developer_checks": self.meta("developer_checks", []),
                                     "verified_commands": self.meta("verified_commands", []),
                                     "phone_recording_count": counts["takes"], "valid_trials_count": counts["trials"]},
                },
                "claim_evidence": self.meta("claim_evidence", []),
                "open_issues": [
                    "Box A firmware reported Failed to find MPU6050 chip during preflight. Verify the IMU connection before a two-box sensor trial.",
                    "Face enrollment, physical alarm observation, model calibration, and exercised OTA rollback are pending.",
                    "Physical ground truth and phone recording depend on the operator; no outcome is imputed for unrun scenes.",
                    "IMU axis units are pending confirmation from the firmware source.",
                ],
            }
