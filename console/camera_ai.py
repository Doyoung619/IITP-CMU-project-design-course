"""On-box camera inference and demonstration access rules."""

from __future__ import annotations

import base64
import math
import re
import struct
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


FACE_MODELS = {
    "face_detection_yunet_2023mar.onnx": "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4",
    "face_recognition_sface_2021dec.onnx": "0ba9fbfa01b5270c96627c4ef784da859931e02f04419c829e83484087c34e79",
}
PERSON_MODEL_SHA256 = "9b09cc8bf347f0fc8a5f7657480587f25db09b34bf33b0652110fb03a8ad4fef"
FACE_METHOD = "yunet-sface-cosine-v1"
PERSON_METHOD = "yolo26n-person-320-v1"
MATCH_THRESHOLD = 0.45
MATCH_MARGIN = 0.06
PROFILE_NAME = re.compile(r"[A-Za-z0-9가-힣][A-Za-z0-9가-힣 _-]{0,31}")


def template_vector(template):
    try:
        vector = struct.unpack("<128f", base64.b64decode(template, validate=True))
    except (ValueError, TypeError, struct.error) as exc:
        raise ValueError("invalid camera enrollment template") from exc
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or not 0.98 <= norm <= 1.02:
        raise ValueError("invalid camera enrollment vector")
    return vector


def validate_profiles(people):
    if not isinstance(people, list) or len(people) > 12:
        raise ValueError("up to 12 camera profiles can be applied per box")
    seen = set()
    for person in people:
        if not isinstance(person, dict) or set(person) != {"name", "template", "method"}:
            raise ValueError("invalid camera profile")
        name = person["name"]
        if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name) or name.casefold() in seen:
            raise ValueError("invalid or duplicate camera profile name")
        if person["method"] != FACE_METHOD:
            raise ValueError("unsupported camera enrollment method")
        template_vector(person["template"])
        seen.add(name.casefold())


def validate_window(window):
    if not isinstance(window, list) or len(window) != 2:
        raise ValueError("access window needs start and end times")
    if not all(isinstance(value, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) for value in window):
        raise ValueError("access window time must be HH:MM")
    if window[0] == window[1]:
        raise ValueError("access window times must differ")


def match_template(vector, people):
    scores = sorted(
        [(sum(a * b for a, b in zip(vector, template_vector(person["template"]))), person["name"]) for person in people],
        reverse=True,
    )
    if not scores:
        return None, None
    score, name = scores[0]
    ambiguous = len(scores) > 1 and score - scores[1][0] < MATCH_MARGIN
    return (name if score >= MATCH_THRESHOLD and not ambiguous else None), round(score, 3)


def access_decision(settings, name, now=None):
    policy = settings["access_policy"]
    if isinstance(now, datetime) and now.tzinfo is None:
        raise ValueError("access decision time must include a timezone")
    zone = ZoneInfo(settings["timezone"])
    local = (now or datetime.now(zone)).astimezone(zone).strftime("%H:%M")
    start, end = settings["access_window"]
    in_window = start <= local < end if start < end else local >= start or local < end
    if policy == "Closed":
        return False, "closed"
    if policy.endswith("Periodic") and not in_window:
        return False, "outside_access_window"
    if policy.startswith("Closed") and not name:
        return False, "face_not_authorized"
    return True, "authorized"


def public_settings(settings):
    return {**settings, "people": [person["name"] for person in settings.get("people", [])]}


class Vision:
    def __init__(self, weights, models):
        import cv2
        import numpy as np
        import torch
        from ultralytics import YOLO

        from hashlib import file_digest

        def verified(path, sha):
            with Path(path).open("rb") as stream:
                actual = file_digest(stream, "sha256").hexdigest()
            if actual != sha:
                raise ValueError(f"model checksum mismatch: {Path(path).name}")
            return str(path)

        self.cv = cv2
        self.np = np
        cv2.setNumThreads(2)
        torch.set_num_threads(2)
        self.yolo = YOLO(verified(weights, PERSON_MODEL_SHA256))
        paths = [verified(Path(models) / name, sha) for name, sha in FACE_MODELS.items()]
        self.detector = cv2.FaceDetectorYN.create(paths[0], "", (480, 360), 0.82, 0.3, 50)
        self.recognizer = cv2.FaceRecognizerSF.create(paths[1], "")
        self.people(np.zeros((360, 480, 3), np.uint8))

    def people(self, frame):
        result = self.yolo.predict(frame, imgsz=320, classes=[0], conf=0.40, max_det=8, verbose=False)[0]
        return [[int(x) for x in row] for row in result.boxes.xyxy.tolist()]

    def faces(self, frame):
        self.detector.setInputSize((frame.shape[1], frame.shape[0]))
        _, faces = self.detector.detect(frame)
        return [] if faces is None else [face for face in faces if min(face[2:4]) >= 52]

    def vector(self, frame, face):
        crop = self.recognizer.alignCrop(frame, face)
        vector = self.recognizer.feature(crop).reshape(-1)
        norm = self.np.linalg.norm(vector)
        if not norm or not math.isfinite(norm) or len(vector) != 128:
            return None
        return tuple(float(x) for x in (vector / norm))

    def jpeg(self, frame):
        ok, data = self.cv.imencode(".jpg", frame, [self.cv.IMWRITE_JPEG_QUALITY, 72])
        if not ok:
            raise ValueError("camera JPEG encoding failed")
        return base64.b64encode(data.tobytes()).decode("ascii")


def enroll(samples):
    if len(samples) < 3:
        raise ValueError("keep one consenting participant facing the camera for two seconds")
    # Average multiple fresh measurements from the same face before storing one template.
    if any(sum(a * b for a, b in zip(samples[0], vector)) < 0.60 for vector in samples[1:]):
        raise ValueError("the face changed during enrollment; retry with one person")
    combined = tuple(sum(values) for values in zip(*samples))
    norm = math.hypot(*combined)
    return base64.b64encode(struct.pack("<128f", *(value / norm for value in combined))).decode("ascii")


class Camera:
    """Single owner of the USB camera. Preview frames and enrollment samples stay in RAM."""

    def __init__(self, edge, models):
        self.edge = edge
        self.model_paths = models
        self.lock = threading.Lock()
        self.mode = "idle"
        self.owner = None
        self.until = 0
        self.status = "starting"
        self.error = None
        self.checked_at = None
        self.last_frame = 0
        self.frame = {}
        self.samples = deque(maxlen=5)
        self.serial = 0
        self.episode = None
        self.output_id = None

    def view(self, frame=False):
        with self.lock:
            state = self.status
            if state == "frame_read_confirmed" and time.monotonic() - self.last_frame > 4:
                state = "stale"
            data = {
                "status": state, "checked_at": self.checked_at, "error": self.error,
                "recognition": "ready" if state == "frame_read_confirmed" else "unavailable",
                "person_model": PERSON_METHOD, "face_model": FACE_METHOD,
                "person_model_sha256": PERSON_MODEL_SHA256, "face_model_sha256": FACE_MODELS,
                "mode": self.mode, "owner": self.owner, "profile_count": len(self.edge.current["people"]),
                "face_stable": len(self.samples) >= 3, "frames_processed": self.serial,
                "media_stored": False,
            }
            if frame or state == "frame_read_confirmed":
                payload = {key: value for key, value in self.frame.items() if frame or key != "jpeg"}
                if state == "frame_read_confirmed":
                    data.update(payload)
            return data

    def control(self, request):
        mode = request.get("mode")
        owner = request.get("owner")
        if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,50}", owner):
            raise ValueError("invalid camera trial ID")
        if mode not in {"preview", "access", "idle"}:
            raise ValueError("invalid camera mode")
        duration = request.get("seconds", 180)
        if mode != "idle" and (type(duration) is not int or not 10 <= duration <= 900):
            raise ValueError("camera demo duration must be between 10 and 900 seconds")
        with self.lock:
            if self.edge.current["decommissioned"] and mode != "idle":
                raise ValueError("camera cannot start on a decommissioned box")
            if mode == "idle" and self.owner != owner:
                return {"mode": self.mode, "owner": self.owner}
            handoff = (self.edge.device_id == "B" and self.owner == "b-access-preview" and
                       mode == "access" and re.fullmatch(r"take-[0-9a-f]{32}", owner))
            if self.owner not in (None, owner) and self.mode == "access" and not handoff:
                raise ValueError("another access trial is active")
            if mode != self.mode or owner != self.owner:
                self.clear_output_locked()
                self.frame = {}
                self.samples.clear()
            self.mode = mode
            self.owner = None if mode == "idle" else owner
            self.until = 0 if mode == "idle" else time.monotonic() + duration
            return {"mode": mode, "owner": self.owner}

    def enrollment(self):
        with self.lock:
            now = time.monotonic()
            if self.mode != "preview" or self.status != "frame_read_confirmed" or now - self.last_frame > 1.0:
                raise ValueError("camera needs a current preview for enrollment")
            samples = [vector for measured, vector in self.samples if now - measured <= 1.6]
        return {"template": enroll(samples), "method": FACE_METHOD}

    def finish(self, reason):
        episode = self.episode
        if episode is None:
            return
        self.episode = None
        if episode["outcome"] != "authorized":
            return
        record = self.edge.record(
            "event", event_type="camera_access_exit", severity="info", linked_event_id=episode["event_id"],
            camera_trial=episode["owner"], person=episode["person"], end_reason=reason,
            observed_seconds=round(max(0.0, episode["last_seen"] - episode["start"]), 2),
            observation_scope="time_visible_to_camera", method_id=FACE_METHOD,
        )
        self.edge.store.save([record])

    def decision(self, owner, outcome, name, score, reason, captured, configured):
        now = time.monotonic()
        key = (owner, outcome, name, configured["config_version"])
        if self.episode and self.episode["key"] == key:
            self.episode["last_seen"] = now
            return self.episode["event_id"]
        self.finish("subject_or_policy_changed")
        event = self.edge.record(
            "event", event_type=f"camera_access_{outcome}", severity="alarm" if outcome == "unauthorized" else "info",
            camera_trial=owner, policy=configured["access_policy"], person=name if outcome == "authorized" else None,
            match_score=score, reason=reason, method_id=FACE_METHOD, config_version=configured["config_version"],
            decision_latency_ms=round((time.monotonic_ns() - captured) / 1_000_000, 1),
            observation_scope="camera_face_at_box", image_retained=False,
        )
        event["event_id"] = event["record_id"]
        self.edge.store.save([event])
        self.episode = {"key": key, "owner": owner, "outcome": outcome, "start": now, "last_seen": now,
                        "person": name, "event_id": event["event_id"]}
        self.output(event)
        return event["event_id"]

    def clear_output_locked(self):
        if self.output_id is not None:
            self.edge.gpio.preview_end(self.output_id)
            self.output_id = None

    def output(self, event):
        denied = event["event_type"] == "camera_access_unauthorized"
        command_id = str(uuid.uuid4())
        try:
            with self.lock, self.edge.demo_lock:
                if self.mode != "access" or self.owner != event["camera_trial"]:
                    raise RuntimeError("the camera trial ended before GPIO output")
                if self.edge.sensor_demo:
                    raise RuntimeError("a sensor shoot currently owns the LED and buzzer")
                self.clear_output_locked()
                result = self.edge.gpio.preview_start(command_id, "red" if denied else "green", 2, denied)
                self.output_id = command_id
        except Exception as exc:
            result = {"error": str(exc), "physical_response_verified": False}
        self.edge.store.save([self.edge.record(
            "operator_action", action="camera_gpio", linked_event_id=event["event_id"], output=result,
        )])

    def loop(self):
        cv = None
        cap = None
        vision = None
        active = None
        present = absent = steady = missing_face = 0
        candidate = confirmed = None
        while self.edge.running.is_set():
            try:
                if vision is None:
                    vision = Vision(self.model_paths["weights"], self.model_paths["models"])
                    cv = vision.cv
                with self.edge.lock:
                    fault = self.edge.faults.get("camera")
                    settings = self.edge.current
                now = time.monotonic()
                if fault and fault["until_monotonic"] > now:
                    raise OSError(f"camera fault: {fault['mode']}")
                with self.lock:
                    if self.until <= now or settings["decommissioned"]:
                        self.clear_output_locked()
                        self.mode, self.owner = "idle", None
                    mode, owner = self.mode, self.owner
                if (mode, owner) != active:
                    self.finish("trial_ended")
                    active = mode, owner
                    present = absent = steady = missing_face = 0
                    candidate = confirmed = None
                if cap is None:
                    cap = cv.VideoCapture(str(Path(self.edge.config["camera_path"]).resolve(strict=True)), cv.CAP_V4L2)
                    cap.set(cv.CAP_PROP_FRAME_WIDTH, 640)
                    cap.set(cv.CAP_PROP_FRAME_HEIGHT, 480)
                    cap.set(cv.CAP_PROP_FPS, 10)
                    cap.set(cv.CAP_PROP_BUFFERSIZE, 1)
                ok, image = cap.read()
                if not ok:
                    raise OSError("USB camera did not return a frame")
                captured = time.monotonic_ns()
                payload = {}
                vector = None
                if mode != "idle":
                    frame = cv.resize(image, (480, 360), interpolation=cv.INTER_AREA)
                    boxes = vision.people(frame)
                    faces = vision.faces(frame)
                    if len(faces) == 1 and len(boxes) <= 1:
                        vector = vision.vector(frame, faces[0])
                    present, absent = (present + 1, 0) if boxes else (0, absent + 1)
                    if present >= 2:
                        confirmed = True
                    elif absent >= 3:
                        confirmed = False
                    payload = {"people": len(boxes), "person_present": confirmed, "faces": len(faces),
                               "face_boxes": [list(map(int, face[:4])) for face in faces], "person_boxes": boxes,
                               "decision": "preview", "person": None, "event_id": None}
                    if mode == "access":
                        name, score = match_template(vector, settings["people"]) if vector else (None, None)
                        allowed, reason = access_decision(settings, name)
                        outcome = ("authorized" if allowed else "unauthorized", name, settings["config_version"])
                        if vector:
                            missing_face = 0
                            steady = steady + 1 if outcome == candidate else 1
                            candidate = outcome
                            verdict = outcome[0] if steady >= 3 else "checking"
                            event_id = self.decision(owner, verdict, name, score, reason, captured, settings) if steady >= 3 else None
                        else:
                            missing_face += 1
                            steady, candidate = 0, None
                            if absent >= 3 and missing_face >= 3:
                                self.finish("person_left_camera")
                            verdict, event_id = ("face_needed" if boxes or faces else "waiting"), None
                        payload.update(decision=verdict, person=name if verdict == "authorized" else None,
                                       event_id=event_id)
                    elapsed = (time.monotonic_ns() - captured) / 1_000_000
                    payload.update(jpeg=vision.jpeg(frame), inference_ms=round(elapsed, 1))
                received = time.monotonic()
                with self.lock:
                    self.status, self.error = "frame_read_confirmed", None
                    self.checked_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                    self.last_frame = received
                    if active == (self.mode, self.owner):
                        if mode != "idle":
                            self.serial += 1
                            self.frame = {**payload, "frame_id": self.serial, "captured_at": self.checked_at}
                        else:
                            self.frame = {}
                        if mode == "preview" and vector is not None:
                            self.samples.append((received, vector))
                        else:
                            self.samples.clear()
                time.sleep(0.10 if mode != "idle" else 0.45)
            except Exception as exc:
                if cap is not None:
                    cap.release()
                    cap = None
                try:
                    self.finish("camera_interrupted")
                except Exception:
                    pass
                with self.lock:
                    self.clear_output_locked()
                    self.status, self.error = "read_error", str(exc)[:220]
                    self.frame = {}
                    self.samples.clear()
                time.sleep(1)
        if cap is not None:
            cap.release()
