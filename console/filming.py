"""Runs the local, preconfigured demonstrations after the camera operator is ready."""

from __future__ import annotations

import json
import threading
import time
import uuid

from transport import EdgeError


AUTO_VARIANT = "automatic"
STOPPING = "STOPPING"


class FilmError(Exception):
    pass


class Cancelled(Exception):
    pass


class FilmDirector:
    def __init__(self, experiment, config):
        self.experiment = experiment
        self.countdown = config["countdown_seconds"]
        self.clips = {clip["shot_id"]: clip for clip in config["clips"]}
        self.presentations = config.get("presentations", {})
        self.visible_pending = set(config.get("visible_pending", []))
        self.running = None

    def clip_for(self, shot_id):
        return self.clips.get(shot_id)

    def start(self, take):
        if self.running is not None and self.running.is_alive():
            raise FilmError("이전 장면의 장비 복구가 진행 중입니다.")
        self.running = FilmRun(self.experiment, take)
        self.running.start()

    def cancel(self):
        if self.running:
            self.running.cancelled.set()

    def stop(self):
        self.cancel()
        if self.running:
            self.running.join(timeout=8)


class FilmRun(threading.Thread):
    def __init__(self, experiment, take):
        super().__init__(name=f'filming-{take["id"]}', daemon=True)
        self.lab = experiment
        self.take_id = take["id"]
        self.clip = take["film_plan"]
        self.cancelled = threading.Event()
        self.snapshot_counts = {}
        self.camera_owner = f"take-{uuid.uuid4().hex}"

    def run(self):
        started = time.monotonic()
        result = "completed"
        error = None
        try:
            for index, step in enumerate(self.clip["steps"]):
                self.wait(max(0, started + step["at"] - time.monotonic()))
                self.publish(index, "running", step["title"], step.get("detail"),
                             sensor=step.get("sensor"))
                outcome = self.perform(index, step)
                self.publish(index, "confirmed", outcome["text"], outcome.get("detail"), outcome)
            self.wait(max(0, started + self.clip["duration_seconds"] - time.monotonic()))
        except Cancelled:
            result = "aborted"
        except Exception as exc:
            result = "failed"
            error = str(exc)
        self.lab.film_finished(self.take_id, result, error)

    def wait(self, seconds):
        if self.cancelled.wait(seconds):
            raise Cancelled()

    def until(self, check, description, timeout=9, during_cleanup=False):
        deadline = time.monotonic() + timeout
        while True:
            if self.cancelled.is_set() and not during_cleanup:
                raise Cancelled()
            if result := check():
                return result
            if deadline <= time.monotonic():
                raise FilmError(description)
            if during_cleanup:
                time.sleep(0.25)
            else:
                self.wait(0.25)

    def publish(self, index, phase, text, detail=None, outcome=None, sensor=None):
        progress = {
            "index": index, "phase": phase, "text": text, "detail": detail,
        }
        if outcome and outcome.get("sensor_demo"):
            progress["sensor_demo"] = outcome["sensor_demo"]
            sensor = progress["sensor_demo"]["sensor"]
        if sensor:
            progress["sensor"] = sensor
        if outcome and outcome.get("chain"):
            progress["relay"] = outcome["chain"]
        self.lab.film_progress(self.take_id, progress, outcome)

    def device(self, device_id):
        with self.lab.io:
            return next(item for item in self.lab.device_view() if item["id"] == device_id)

    def command(self, device_id, path, payload=None, control_lane=False):
        if control_lane:
            # Diagnostic control over SSH stays available when film pauses the data poll.
            return self.lab.pollers[device_id].command(path, payload)
        return self.lab.actuator_or_policy(device_id, path, payload)

    def device_action(self, action, device_id, **fields):
        with self.lab.transaction():
            take = self.lab.current_take()
            self.lab.device_action(action, {"device_id": device_id, **fields}, take, "filming_console")
            return self.lab.read_device(device_id)

    def perform(self, index, step):
        commands = {
            "snapshot": self.snapshot, "indicator": self.indicator,
            "offline_config": self.offline_config, "read_error": self.read_error,
            "config": self.config, "reject_config": self.reject_config,
            "outbox": self.outbox, "lifecycle": self.lifecycle,
            "sensor_response": self.sensor_response,
            "camera_demo": self.camera_demo, "camera_pair": self.camera_pair,
            "relay": self.relay, "sensor_matrix": self.sensor_matrix,
            "validate_design": self.validate_design, "report_view": self.report_view,
            "model_versions": self.model_versions, "policy_matrix": self.policy_matrix,
            "combined_fault": self.combined_fault, "personnel_sync": self.personnel_sync,
        }
        return commands[step["kind"]](index, step)

    def camera_state(self, device, offline=False):
        if offline:
            health = self.command(device, "/health", control_lane=True)
            return health.get("camera") or {}
        detail = self.device(device)["camera_detail"]
        return detail if isinstance(detail, dict) else {}

    def camera_control(self, device, mode):
        return self.command(device, "/camera/control", {
            "owner": self.camera_owner, "mode": mode, "seconds": 330,
        }, control_lane=True)

    def camera_prompt(self, index, device, prompt, offline=False):
        expected = prompt["expect"]
        self.publish(index, "acting", prompt["title"], prompt["detail"])

        def observation():
            view = self.camera_state(device, offline)
            if view.get("owner") != self.camera_owner or view.get("status") != "frame_read_confirmed":
                return None
            if expected == "empty":
                return view if view.get("person_present") is False and view.get("faces") == 0 else None
            if expected == "present":
                return view if view.get("person_present") is True else None
            return view if view.get("decision") == expected and view.get("event_id") else None

        frame = self.until(observation, f'{device} 상자에서 예상 상태를 확인하지 못했습니다. {prompt["title"]}',
                           timeout=prompt.get("timeout", 26))
        evidence = {
            "device_id": device, "event_id": frame.get("event_id"), "frame_id": frame.get("frame_id"),
            "captured_at": frame.get("captured_at"), "people": frame.get("people"),
            "observation": expected, "inference_ms": frame.get("inference_ms"),
        }
        if not offline and expected in {"authorized", "unauthorized"}:
            def gpio_receipt():
                with self.lab.io:
                    result = self.lab.db.execute(
                        "SELECT data FROM record WHERE device_id=? AND kind='operator_action' AND "
                        "json_extract(data,'$.action')='camera_gpio' AND "
                        "json_extract(data,'$.linked_event_id')=? ORDER BY received DESC LIMIT 1",
                        (device, frame["event_id"]),
                    ).fetchone()
                return json.loads(result[0]) if result else None

            receipt = self.until(gpio_receipt, f"{device} 표시등·부저 응답을 중앙에서 확인하지 못했습니다.")
            output = receipt["output"]
            denied = expected == "unauthorized"
            if output.get("color") != ("red" if denied else "green") or output.get("pulses") != int(denied):
                raise FilmError(f"{device} 표시등·부저 구동에 실패했습니다. {output.get('error', '')}")
            evidence["gpio_record_id"] = receipt["record_id"]
        words = {"empty": "빈 화면 확인", "present": "사람 감지 박스 확인",
                 "authorized": "등록자 출입 허용 기록 확인", "unauthorized": "출입 거절 기록 확인"}
        self.publish(index, "confirmed", f"{device} · {words[expected]}",
                     "같은 구도로 화면과 상자 반응을 잠깐 유지하세요.", evidence)
        self.wait(1.6)
        return evidence

    def camera_demo(self, index, step):
        device = step["device"]
        mode = step.get("mode", "preview")
        self.camera_control(device, mode)
        try:
            observations = [self.camera_prompt(index, device, prompt) for prompt in step["prompts"]]
        finally:
            self.camera_control(device, "idle")
        return {"text": "Pi 카메라의 실제 판정 순서 확인", "device_id": device, "observations": observations}

    def camera_pair(self, index, step):
        offline = step.get("offline", False)
        started = []
        observed = []
        try:
            for box in ("A", "B"):
                self.camera_control(box, "access")
                started.append(box)
                self.camera_prompt(index, box, {"expect": "empty", "title": f"{box} 카메라 앞을 비워 주세요",
                                                "detail": "다음 안내가 나오면 해당 상자로 이동하세요."})
            if offline:
                for box in ("A", "B"):
                    self.device_action("transport_block", box, duration_seconds=114)
                    self.command(box, "/health", control_lane=True)
            for box in ("A", "B"):
                observed.append(self.camera_prompt(index, box, {
                    "expect": "unauthorized", "title": f"{box} 상자 카메라 앞에서 3초 멈추세요",
                    "detail": "상자의 빨간 LED와 삐 소리까지 담고 다음 상자 안내를 기다리세요.",
                }, offline=offline))
                self.camera_prompt(index, box, {"expect": "empty", "title": f"{box} 카메라 밖으로 나오세요",
                                                "detail": "노트북의 사건 타임라인을 함께 담으세요."},
                                   offline=offline)
            if offline:
                first_id, second_id = (item["event_id"] for item in observed)
                self.publish(index, "acting", "B부터 연결 복구 · A 기록은 Pi에 보존",
                             "두 상자의 발생 순서와 중앙에 도착한 순서를 비교합니다.")
                self.device_action("transport_restore", "B")

                def arrived_second_first():
                    with self.lab.io:
                        rows = self.lab.db.execute("SELECT id FROM record WHERE id IN (?,?)", (first_id, second_id))
                        return {row[0] for row in rows} == {second_id}

                self.until(arrived_second_first, "B 사건이 A보다 먼저 도착하는 것을 확인하지 못했습니다.")
                self.wait(1.5)
        finally:
            if offline:
                for box in ("A", "B"):
                    self.device_action("transport_restore", box)
            for box in started:
                self.camera_control(box, "idle")
        expected_ids = {item["event_id"] for item in observed}

        def correlated():
            with self.lab.io:
                rows = self.lab.db.execute("SELECT data FROM record WHERE device_id='OPS' ORDER BY received DESC LIMIT 30")
                return next((data for (raw,) in rows if
                             set((data := json.loads(raw)).get("event_ids", [])) == expected_ids), None)

        event = self.until(correlated, "두 출입 사건 ID가 중앙에서 하나의 사건으로 연결되지 않았습니다.", timeout=18)
        if offline and not event["arrival_reversed"]:
            raise FilmError("로그의 수신 순서가 교란 조건과 일치하지 않습니다.")
        return {"text": "두 상자의 로컬 거절 사건과 중앙 연관 확인", "observations": observed,
                "correlation": event, "offline": offline}

    def relay(self, index, step):
        started = time.monotonic()
        chain = []
        exchange = str(uuid.uuid4())
        for number, (box, parent) in enumerate((("A", None), ("B", "A"), ("A", "B"))):
            delayed = "처음 신호" if parent is None else f"{parent} 신호 수신 후 응답"
            self.publish(index, "acting", f"{box} · {delayed}", "두 상자의 표시등과 삐 소리를 함께 담으세요.",
                         {"chain": chain.copy()})
            pulses = 2 if box == "B" else 1
            command_id = str(uuid.uuid4())
            message = {"id": exchange, "hop": number + 1, "source": parent,
                       "upstream_record_id": chain[-1]["record_id"] if chain else None}
            sent = time.monotonic()
            output = self.command(box, "/gpio/film", {
                "command_id": command_id, "color": "blue" if box == "A" else "green",
                "seconds": 1.3, "buzzer": True, "pulses": pulses,
                "relay": message,
            })
            accepted = time.monotonic()
            if output.get("result") != "gpio_command_accepted" or output.get("relay") != message or output.get("pulses") != pulses:
                raise FilmError(f"{box} 상자가 같은 신호 ID로 부저 명령을 확인하지 않았습니다.")
            record_id = output["record_id"]

            def arrived():
                with self.lab.io:
                    return self.lab.db.execute("SELECT 1 FROM record WHERE id=? AND device_id=?", (record_id, box)).fetchone()

            self.until(arrived, f"{box}의 응답을 중앙에서 확인할 수 없습니다.")
            received = time.monotonic()
            chain.append({"box": box, "record_id": record_id, "pulses": pulses, "from": parent,
                          "upstream_record_id": message["upstream_record_id"],
                          "exchange_id": exchange, "sent_ms": round((sent - started) * 1000),
                          "accepted_ms": round((accepted - started) * 1000),
                          "elapsed_ms": round((received - started) * 1000),
                          "ack_ms": round((received - sent) * 1000)})
            self.publish(index, "confirmed", f"{box} 응답 중앙 수신", f"Pi → 노트북 · 실제 기록 {number + 1}/3",
                         {"chain": chain.copy()})
            self.wait(1.55)
        return {"text": "A → 노트북 → B → 노트북 → A 신호 확인",
                "detail": "각 Pi 응답이 중앙에 기록된 뒤에만 다음 표시등·버저 명령을 보냈습니다.",
                "chain": chain}

    def policy_matrix(self, index, step):
        expected = {
            "Open Anytime": [True, True, True, True],
            "Open Periodic": [True, False, True, False],
            "Closed Anytime": [True, True, False, False],
            "Closed Periodic": [True, False, False, False],
            "Closed": [False, False, False, False],
        }
        total = 0
        for device in step["devices"]:
            result = self.command(device, "/camera/policy-check")
            cases = result["cases"]
            for policy, answers in expected.items():
                group = [item for item in cases if item["policy"] == policy]
                if [item["allowed"] for item in group] != answers:
                    raise FilmError(f"{device} · {policy} 정책 결과가 기대값과 다릅니다.")
                total += len(group)
                self.publish(index, "acting", f"{device} · {policy} 4/4",
                             "시간 안·밖 × 등록·미등록 입력의 규칙 검증",
                             {"cases": group, "metrics": [{"label": "기대값 일치", "value": total, "unit": "/40"}]})
                self.wait(0.65)
        return {"text": f"두 Pi 출입 규칙 {total}/40 일치",
                "detail": "각 Pi 20가지 판단 입력을 검증했습니다. 실제 얼굴 비교는 P3 출입 영상에서 검증합니다.",
                "metrics": [{"label": "출입 규칙 기대값 일치", "value": total, "unit": "/40"}]}

    def sensor_matrix(self, index, step):
        box = step["device"]
        probes = ("camera", "temperature_humidity", "imu", "light", "pir")
        words = {"camera": "카메라", "temperature_humidity": "온습도", "imu": "IMU", "light": "조도", "pir": "PIR"}
        report = []

        def reading(target):
            view = self.device(box)
            if target == "camera":
                return view["camera_status"]
            return view["sensor_health"].get(target, {}).get("status")

        for target in probes:
            baseline = "frame_read_confirmed" if target == "camera" else "live"
            self.until(lambda: reading(target) == baseline, f"{words[target]} 초기 정상 상태 확인 실패")
            for mode in ("read_error", "stale", "disconnected"):
                if self.command(box, "/health")["faults"].get(target):
                    raise FilmError(f"{words[target]}에 기존 점검이 진행 중입니다.")
                start = time.monotonic()
                try:
                    result = self.command(box, "/fault", {"target": target, "mode": mode, "duration_s": 12})
                    self.until(lambda: reading(target) == mode, f"{words[target]} {mode} 중앙 표시 확인 실패")
                    elapsed = round((time.monotonic() - start) * 1000)
                    self.publish(index, "acting", f"{words[target]} · {mode}", "Pi 센서 입력 경로 오류 주입 → 중앙 상태 갱신",
                                 {"metrics": [{"label": "오류 표시까지", "value": elapsed, "unit": "ms"}]})
                    self.wait(0.55)
                finally:
                    self.command(box, "/fault", {"target": target, "mode": "reset"}, control_lane=True)
                self.until(lambda: reading(target) == baseline, f"{words[target]} 정상 복구 확인 실패")
                report.append({"target": target, "mode": mode, "central_observed_ms": elapsed,
                               "fault_record_id": result["record_id"], "recovered": True})
        return {"text": f"센서 오류·복구 {len(report)}/15 확인", "detail": "B의 다섯 입력에 각 오류를 따로 주입했습니다.",
                "checks": report, "metrics": [{"label": "오류에서 정상 복귀", "value": len(report), "unit": "/15"}]}

    def model_versions(self, index, step):
        versions = []
        for device in step["devices"]:
            row = self.command(device, "/health")
            camera = row["camera"]
            if not row["edge_version"] or camera["recognition"] != "ready":
                raise FilmError(f"{device} 앱·카메라 모델 실행 정보 확인 실패")
            version = {"box": device, "app": row["edge_version"], "config": row["applied_config_version"],
                       "person_model": camera["person_model_sha256"], "face_models": camera["face_model_sha256"]}
            versions.append(version)
            self.publish(index, "acting", f"{device} · 현재 실행 중인 버전 수신",
                         f'앱 {version["app"][:10]} / YOLO {version["person_model"][:10]} / {version["config"]}')
            self.wait(2)
        return {"text": "두 Pi 설치 버전 확인", "versions": versions,
                "detail": "실행 중인 앱·모델 해시 확인. 업데이트 검사는 이 실험의 설정 패키지 단계에서 수행합니다."}

    def combined_fault(self, index, step):
        box = step["device"]
        try:
            self.command(box, "/fault", {"target": "light", "mode": "read_error", "duration_s": 25})
            self.until(lambda: self.device(box)["sensor_health"]["light"]["status"] == "read_error",
                       "조도 제한 운전 표시를 받지 못했습니다.")
            output = self.outbox(index, step)
            configuration = self.config(index, step)
            health = self.command(box, "/health")
            if health["sensors"]["light"]["status"] != "read_error":
                raise FilmError("설정 적용과 센서 장애가 겹친 상태를 확인하지 못했습니다.")
        finally:
            self.command(box, "/fault", {"target": "light", "mode": "reset"}, control_lane=True)
        self.until(lambda: self.device(box)["sensor_health"]["light"]["status"] == "live", "조도 제한 운전이 끝나지 않았습니다.")
        return {"text": "장애가 겹치는 중 설정 적용·센서 기록 보존, 조도 복구",
                "detail": "응용 프로그램 오류 주입 및 정상 스트림 관측",
                "config_version": configuration["applied_version"], "recovered_sensor_ids": output["recovered_sensor_ids"],
                "metrics": [{"label": "다시 수신한 샘플", "value": output["total_checked"], "unit": "건"}]}

    def personnel_sync(self, index, step):
        box = step["device"]
        with self.lab.transaction():
            profiles = self.lab.read_device(box).get("camera_profiles", [])
        if not profiles:
            raise FilmError("동의한 촬영 참여자를 B 카메라 권한에 먼저 등록해 주세요.")
        profile = profiles[-1]
        with self.lab.transaction():
            self.lab.set_meta("film_restore_personnel", {"box": box, "profiles": profiles})

        def queue(people):
            with self.lab.transaction():
                version = self.lab.queue_settings(box, {"people": people})
                self.lab.log("operator_actions", {"kind": "personnel_sync_probe", "device_id": box,
                                                   "person": profile["name"], "version": version,
                                                   "profile_count": len(people)}, self.take_id)
                return version

        try:
            removed = queue(profiles[:-1])
            self.applied(box, removed)
            self.device_action("transport_block", box, duration_seconds=18)
            self.command(box, "/health", control_lane=True)
            requested = queue(profiles)
            view = self.device(box)
            if view["applied_config_version"] != removed or profile["name"] in view["camera_personnel"]:
                raise FilmError("중단 상태에서 기존 등록 목록을 확인하지 못했습니다.")
            self.publish(index, "acting", "오프라인 · 등록 변경 대기", "이미 촬영에 동의한 참가자의 기존 권한을 되돌립니다.",
                         {"metrics": [{"label": "Pi 적용 인원", "value": len(view["camera_personnel"]), "unit": "명"}]})
            self.wait(5)
        finally:
            self.device_action("transport_restore", box)
            with self.lab.io:
                pending = (self.lab.read_device(box).get("pending_settings") or {})
            if pending.get("settings", {}).get("people") != profiles:
                requested = queue(profiles)
            self.applied(box, requested, during_cleanup=True)
            with self.lab.transaction():
                self.lab.set_meta("film_restore_personnel", None)
        final = self.device(box)
        if profile["name"] not in final["camera_personnel"]:
            raise FilmError("연결 복구 뒤 등록자 권한을 확인하지 못했습니다.")
        return {"text": "재연결 뒤 기존 참가자 권한 동기화 확인",
                "detail": "등록 정보 적용을 검증했습니다. 참가자 얼굴은 P3 출입 장면에서 확인합니다.",
                "applied_version": requested,
                "metrics": [{"label": "Pi 적용 인원", "value": len(final["camera_personnel"]), "unit": "명"}]}

    def validate_design(self, index, step):
        results = []
        for box in step["devices"]:
            health = self.command(box, "/health")
            if health["serial"]["state"] != "streaming":
                results.append({"label": f"{box} 센서 간격", "value": None, "unit": "ms", "target": "실제 데이터 필요"})
                continue
            interval = health["serial"].get("observed_median_interval_s")
            if interval is not None:
                results.append({"label": f"{box} 센서 샘플 간격 중앙값", "value": round(interval * 1000), "unit": "ms",
                                "target": "≤ 750 ms", "passed": interval <= 0.75})
        comparisons = self.lab.measurement_review()
        self.publish(index, "acting", "동일 센서 구간에서 두 방식의 반응 횟수 비교",
                     "확정한 촬영 조건만 집계합니다. 목표는 평상동작 경보 감소와 실제 흔들림 검출 유지입니다.",
                     {"metrics": results, "comparisons_summary": comparisons})
        self.wait(6)
        return {"text": "샘플 주기와 판단 기준을 실측 기록과 대조",
                "detail": "촬영 구간 수와 검증 상태를 함께 보존했습니다.",
                "metrics": results, "comparisons_summary": comparisons}

    def report_view(self, index, step):
        lower = time.time() - step.get("since_seconds", 86400)
        result = self.lab.report(lower, None)
        metrics = [
            {"label": "경보", "value": result["event_counts"].get("alarm", 0), "unit": "건"},
            {"label": "카메라에서 관측된 허용 세션", "value": len(result["occupancy"]["visits"]), "unit": "건"},
            {"label": "정책·인원·작업 감사", "value": len(result["operator_actions"]), "unit": "건"},
            {"label": "업데이트 감사", "value": len(result["ota"]), "unit": "건"},
        ]
        self.publish(index, "acting", "현재 세션에서 시간 범위 보고서 생성",
                     "사건·환경·설정 변경 기록을 같은 범위에서 확인합니다.", {"metrics": metrics})
        self.wait(4)
        return {"text": "시간 범위 보고서 생성 완료", "metrics": metrics,
                "start": result["start"], "end": result["end"]}

    def snapshot(self, index, step):
        device_id = step.get("device")
        if not device_id:
            with self.lab.io:
                states = self.lab.device_view()
            if any(item["connection"] != "connected" for item in states):
                raise FilmError("두 상자의 상태를 동시에 수신할 수 없습니다.")
            return {"text": "두 상자의 실제 상태 수신", "devices": [
                {key: item[key] for key in ("id", "connection", "serial_status", "camera_status")}
                for item in states
            ]}
        device = self.device(device_id)
        if device["connection"] != "connected":
            raise FilmError(f"상자 {device_id}의 최신 상태를 받을 수 없습니다.")
        with self.lab.io:
            count = self.lab.db.execute(
                "SELECT COUNT(*) FROM record WHERE device_id=? AND kind='sensor'", (device_id,),
            ).fetchone()[0]
        if step.get("samples_increased") and count <= self.snapshot_counts.get(device_id, 0):
            raise FilmError(f"상자 {device_id}의 신규 센서 기록을 확인하지 못했습니다.")
        self.snapshot_counts[device_id] = count
        return {
            "text": f"상자 {device_id}의 실제 상태 갱신",
            "detail": f"중앙에 센서 레코드 {count:,}건 저장됨" if device["latest_sample"] else "Pi 장비 상태 수신",
            "device_id": device_id, "sample": device["latest_sample"], "sensor_record_count": count,
        }

    def sensor_response(self, index, step):
        device_id = step["device"]
        command_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{self.lab.run.name}/{self.take_id}/{index}/sensor"))
        event_id = None
        summary = None
        misses = []
        comparisons = []
        observed_transitions = {"normal": 0, "warning": 0, "alarm": 0}
        blocked = False
        local_event_ids = set()

        def status():
            source = self.command(device_id, "/health", control_lane=True) if blocked else self.device(device_id)
            demo = source.get("sensor_demo")
            if not demo or demo.get("command_id") != command_id:
                return None
            driver = demo.get("driver") or {}
            if driver.get("result") == "gpio_command_failed":
                raise FilmError("센서 판단은 발생했으나 Pi 경보 출력 확인에 실패했습니다.")
            return demo

        try:
            self.command(device_id, "/sensor-demo", {
                "command_id": command_id, "sensor": step["sensor"], "seconds": step["seconds"],
            })
            baseline = self.until(
                lambda: view if (view := status()) and view["phase"] == "armed" else None,
                "기준값을 잡지 못했습니다. B 센서 수신 상태와 주변 자극을 확인해 주세요.", timeout=16,
            )
            summary = baseline
            if step.get("offline"):
                self.device_action("transport_block", device_id, duration_seconds=min(120, step["seconds"] + 8))
                self.command(device_id, "/health", control_lane=True)
                blocked = True
            for prompt in step["prompts"]:
                self.publish(index, "acting", prompt["title"], prompt["detail"],
                             {"sensor_demo": baseline})
                target = prompt["target"]
                if target == "comparison_window":
                    before = status() or summary
                    self.wait(prompt["timeout"])
                    after = status()
                    if not after or after["samples"] <= before["samples"]:
                        raise FilmError("비교 구간에 들어온 실제 센서 샘플이 부족합니다.")
                    summary = after
                    comparison = {
                        "condition": prompt["condition"], "duration_seconds": prompt["timeout"],
                        "samples": after["samples"] - before["samples"],
                        "raw_reactions": after["raw_hits"] - before["raw_hits"],
                        "filtered_reactions": after["filtered_hits"] - before["filtered_hits"],
                        "ground_truth_source": "phone_footage_pending",
                    }
                    comparisons.append(comparison)
                    self.publish(index, "confirmed", prompt["condition"],
                                 f'동일 신호의 임계 반응 · 즉시 {comparison["raw_reactions"]}회 / 3표본 필터 {comparison["filtered_reactions"]}회',
                                 {"sensor_demo": after, "comparison": comparison})
                    self.wait(2)
                    continue
                levels = ("warning", "alarm") if target == "response" else (target,)

                def observed():
                    view = status()
                    if view and view["level"] in levels and (
                        view["transitions"][view["level"]] > observed_transitions[view["level"]]
                    ):
                        return view
                    return None

                try:
                    summary = self.until(observed, f"'{prompt['title']}' 단계의 센서 반응이 기록되지 않았습니다.",
                                         timeout=prompt["timeout"])
                except FilmError:
                    if not prompt.get("optional"):
                        raise
                    misses.append(target)
                    continue
                if summary.get("last_event"):
                    event_id = summary["last_event"]["id"]
                    if blocked:
                        local_event_ids.add(event_id)
                observed_transitions = summary["transitions"]
                labels = {"normal": "정상 복귀", "warning": "주의 · 짧게 1번", "alarm": "경보 · 짧게 2번"}
                self.publish(index, "confirmed", f'Pi 판단 · {labels[summary["level"]]}',
                             "그래프와 상자의 표시등을 함께 담으세요.", {"sensor_demo": summary})
                self.wait(2)
        finally:
            if blocked:
                self.device_action("transport_restore", device_id)
            self.command(device_id, "/sensor-demo/stop", {"command_id": command_id}, control_lane=True)
        if blocked:
            def recovered():
                with self.lab.io:
                    return all(self.lab.db.execute("SELECT 1 FROM record WHERE id=?", (key,)).fetchone()
                               for key in local_event_ids)

            if not local_event_ids:
                raise FilmError("연결 중단 상태에서 발생한 센서 사건을 확인하지 못했습니다.")
            self.until(recovered, "전송 복구 후 로컬 사건 ID 전체를 확인하지 못했습니다.")
        return {"text": "센서 반응 기록 저장",
                "detail": "자극을 제거한 뒤 기준값으로 돌아가는 중입니다." if misses else
                          "실제 센서값·Pi 판단·구동 응답을 함께 저장했습니다.",
                "device_id": device_id, "sensor_demo": summary, "event_id": event_id,
                "optional_targets_unobserved": misses, "comparisons": comparisons,
                "recovered_event_ids": sorted(local_event_ids)}

    def indicator(self, index, step):
        device_id = step["device"]
        command_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{self.lab.run.name}/{self.take_id}/{index}/gpio"))
        try:
            result = self.command(device_id, "/gpio/film", {
                "command_id": command_id, "color": step["color"], "seconds": step["seconds"],
                "buzzer": step.get("buzzer", False),
            })
            if result.get("result") != "gpio_command_accepted" or result.get("command_id") != command_id:
                raise FilmError(f"상자 {device_id}가 표시등 구동에 응답하지 않았습니다.")
            self.publish(index, "acting", f"{step['title']} · Pi 구동 응답 수신", step.get("detail"), result)
            self.wait(step["seconds"])
        finally:
            self.command(device_id, "/gpio/film/cancel", {"command_id": command_id}, control_lane=True)
        return {"text": f"상자 {device_id}의 표시등 구동 종료", "device_id": device_id,
                "edge_record_id": result["record_id"], "driver_response": result,
                "physical_response_source": "phone_footage_pending"}

    def current_policy(self, device_id):
        policy = self.device(device_id)["policy"]
        if policy not in {"Open Anytime", "Open Periodic", "Closed Anytime", "Closed Periodic", "Closed"}:
            raise FilmError(f"상자 {device_id}의 현재 설정 값을 읽을 수 없습니다.")
        return policy

    def applied(self, device_id, version, connection="connected", during_cleanup=False):
        def check():
            view = self.device(device_id)
            if view["connection"] == connection and view["applied_config_version"] == version:
                return view

        return self.until(check, f"상자 {device_id} 적용 버전 확인 시간 초과", during_cleanup=during_cleanup)

    def config(self, index, step):
        device_id = step["device"]
        previous = self.device(device_id)["applied_config_version"]
        policy = self.current_policy(device_id)
        requested = self.device_action("config_update", device_id, policy=policy)
        version = requested["desired_version"]
        self.applied(device_id, version)
        return {"text": f"상자 {device_id}의 설정 OTA 적용 확인",
                "detail": f"{previous} → {version}", "device_id": device_id,
                "previous_version": previous, "applied_version": version, "policy": policy}

    def reject_config(self, index, step):
        device_id = step["device"]
        previous = self.command(device_id, "/health")["applied_config_version"]
        policy = self.current_policy(device_id)
        candidate = f"rejected-{uuid.uuid4().hex[:10]}"
        try:
            self.command(device_id, "/ota/config", {
                "version": candidate, "settings": {"access_policy": policy}, "sha256": "0" * 64,
            })
        except EdgeError as exc:
            if "HTTP 400:" not in str(exc) or "SHA-256 mismatch" not in str(exc):
                raise
        else:
            raise FilmError("Pi가 시험용 잘못된 체크섬을 거부하지 않았습니다.")
        applied = self.command(device_id, "/health")["applied_config_version"]
        if previous != applied:
            raise FilmError("적용 거부 뒤 현재 설정 버전이 달라졌습니다.")
        return {"text": "SHA-256 불일치 · 적용 거부 확인", "detail": f"유지된 버전 {applied}",
                "device_id": device_id, "rejected_version": candidate, "applied_version": applied}

    def offline_config(self, index, step):
        device_id = step["device"]
        previous = self.device(device_id)["applied_config_version"]
        policy = self.current_policy(device_id)
        try:
            self.device_action("transport_block", device_id, duration_seconds=step["seconds"] + 7)
            # Allow any poll already admitted before the block to finish.
            self.command(device_id, "/health", control_lane=True)
            requested = self.device_action("request_policy", device_id, policy=policy)
            version = requested["desired_version"]
            observed = self.device(device_id)
            if observed["connection"] != "blocked" or observed["applied_config_version"] == version:
                raise FilmError("중단 중 설정 요청 대기 상태를 확인할 수 없습니다.")
            self.publish(index, "acting", "B 연결 일시 중단 · 새 설정 대기",
                         f'요청 {version} · 적용 {observed["applied_config_version"]}',
                         {"device_id": device_id, "requested_version": version,
                          "applied_during_pause": observed["applied_config_version"]})
            self.wait(step["seconds"])
        finally:
            self.device_action("transport_restore", device_id)
        self.publish(index, "running", "B 전송 경로 복구 · Pi 적용 응답 확인 중")
        self.applied(device_id, version)
        return {"text": "재연결 후 요청 버전 적용 확인", "detail": f"{previous} → {version}",
                "device_id": device_id, "previous_version": previous, "applied_version": version, "policy": policy}

    def read_error(self, index, step):
        device_id = step["device"]
        before = self.command(device_id, "/health").get("faults", {})
        if "light" in before or "serial" in before:
            raise FilmError("기존 센서 오류 주입이 종료될 때까지 기다려 주세요.")
        try:
            self.command(device_id, "/fault", {
                "target": "light", "mode": "read_error", "duration_s": step["seconds"] + 5,
            })
            self.until(lambda: self.device(device_id)["sensor_health"].get("light", {}).get("status") == "read_error",
                       "B 조도 센서의 중앙 오류 표시를 확인하지 못했습니다.")
            self.publish(index, "acting", "B 조도 센서 · 읽기 오류 표시 확인",
                         "실제 Pi에 적용한 소프트웨어 오류입니다.")
            self.wait(step["seconds"])
        finally:
            self.command(device_id, "/fault", {"target": "light", "mode": "reset"}, control_lane=True)
        self.until(lambda: self.device(device_id)["sensor_health"].get("light", {}).get("status") == "live",
                   "B 조도 센서 수신이 정상 상태로 돌아오지 않았습니다.")
        return {"text": "B 조도 센서 읽기 복구 확인", "device_id": device_id,
                "fault_target": "light", "fault_mode": "read_error", "fault_layer": "application"}

    def outbox(self, index, step):
        device_id = step["device"]
        started = time.time()
        try:
            self.device_action("transport_block", device_id, duration_seconds=step["seconds"] + 8)
            self.publish(index, "acting", "B 전송 중단 · Pi에 로컬 기록 쌓이는 중",
                         "A 연결은 유지됩니다. B의 최근 수신 시간이 멈춥니다.")
            self.wait(step["seconds"])
            pending = self.command(device_id, "/records?limit=256", control_lane=True)
            sensor_ids = {item["record_id"] for item in pending["records"] if item["kind"] == "sensor"}
            if not sensor_ids:
                raise FilmError("중단 동안 B 로컬 큐의 센서 기록을 확인할 수 없습니다.")
        finally:
            self.device_action("transport_restore", device_id)
        self.publish(index, "running", f"B 전송 복구 · 센서 레코드 {len(sensor_ids)}건 수신 확인 중")

        def received():
            with self.lab.io:
                rows = self.lab.db.execute("SELECT data FROM evidence WHERE kind='transport' AND ts>=?", (started,))
                acknowledged = set()
                for row in rows:
                    data = json.loads(row[0])
                    if data.get("kind") == "ack" and data.get("device_id") == device_id:
                        acknowledged.update(data.get("record_ids", []))
            return sensor_ids <= acknowledged

        self.until(received, "로컬 센서 기록 전부의 수신 확인을 받지 못했습니다.")
        return {"text": f"B 로컬 센서 레코드 {len(sensor_ids)}건 수신 확인",
                "detail": "중앙 저장과 Pi 수신 확인을 레코드 ID별로 대조했습니다.",
                "device_id": device_id, "recovered_sensor_ids": sorted(sensor_ids), "total_checked": len(sensor_ids)}

    def lifecycle(self, index, step):
        device_id = step["device"]
        with self.lab.transaction():
            self.lab.set_meta("film_restore_onboarding", device_id)
        try:
            request = self.device_action("decommission", device_id)
            self.applied(device_id, request["desired_version"], "decommissioned")
            self.publish(index, "acting", "B 등록 해제 확인", "중앙의 정상 수집 대상에서 잠시 제외됩니다.")
            self.wait(step["seconds"])
        finally:
            request = self.device_action("onboard", device_id)
            self.applied(device_id, request["desired_version"], during_cleanup=True)
            self.until(lambda: self.device(device_id)["serial_status"] == "streaming",
                       "재등록 뒤 B의 센서 수신 복구를 확인할 수 없습니다.", during_cleanup=True)
            with self.lab.transaction():
                self.lab.set_meta("film_restore_onboarding", None)
        return {"text": "B 재등록 및 센서 수신 재개 확인", "device_id": device_id,
                "applied_version": request["desired_version"]}
