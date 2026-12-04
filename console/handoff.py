"""Write a presentation handoff from the evidence actually recorded by the console."""

import csv
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from threading import Lock
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


MEASUREMENT_NAMES = (
    "sensors", "events", "markers", "ground_truth", "predictions",
    "transport", "health", "ota", "operator_actions",
)
PROVENANCE_NAMES = (
    "source_snapshot_or_commit", "config_resolved", "dataset_split",
    "analysis_version", "verification",
)
MEDIA_FOLDERS = {
    "camera": "camera_originals",
    "camera_originals": "camera_originals",
    "phone": "camera_originals",
    "screen": "screen_originals",
    "screen_originals": "screen_originals",
    "evidence": "evidence_images",
    "evidence_images": "evidence_images",
}
MEDIA_SUFFIXES = {
    ".mov", ".mp4", ".m4v", ".webm", ".mkv", ".avi",
    ".png", ".jpg", ".jpeg", ".webp", ".heic",
}
CAMERA_MEDIA = {"camera", "camera_originals", "phone"}
SCREEN_MEDIA = {"screen", "screen_originals"}
REDACT_KEYS = {
    "password", "passwd", "ssh_password", "pi_password", "token", "secret",
    "api_key", "apikey", "private_key", "authorization", "credentials",
    "ssh_private_key", "auth_token", "bearer_token", "access_token", "refresh_token",
    "face_encoding", "face_encodings", "face_embedding", "face_embeddings", "face_template",
}
MANIFEST_CONTEXT = (
    "session_id", "shot_id", "take_id", "trial_id", "requirement_ids", "method_id",
    "device_ids", "recorded_date", "run_kind", "dataset_role", "execution_mode",
    "stimulus_kind", "compute_placement", "actuator_placement", "fault_target",
    "fault_layer", "fault_started_at", "fault_cleared_at", "clock_id",
)
TAKE_MEDIA_FIELDS = (
    "media_status", "source_path", "video_start_seconds", "video_end_seconds",
    "video_timecode_start", "video_timecode_end", "recording_quality",
)
_EXPORT_LOCK = Lock()


def _redact(value):
    if isinstance(value, dict):
        return {
            key: _redact(item) for key, item in value.items()
            if str(key).lower().replace("-", "_") not in REDACT_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    return value


def _json(value, *, formatted=False):
    return json.dumps(_redact(value), ensure_ascii=False, indent=2 if formatted else None)


def _write_json(path, value):
    path.write_text(_json(value, formatted=True) + "\n", encoding="utf-8")


def _write_jsonl(path, rows):
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(_json(row) + "\n")


def _csv_value(value):
    if isinstance(value, (dict, list, tuple, bool)):
        return _json(value)
    return value


def _write_csv(path, rows, columns):
    clean_rows = [_redact(row) for row in rows]
    fields = dict.fromkeys(columns)
    for row in clean_rows:
        fields.update(dict.fromkeys(row))
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields))
        writer.writeheader()
        for row in clean_rows:
            writer.writerow({name: _csv_value(value) for name, value in row.items()})


def _sha256(path):
    with path.open("rb") as handle:
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verified_media(row):
    return row.get("verified") is True or row.get("status") == "verified" or (
        row.get("status") == "captured" and row.get("matched") is True
    )


def _duration_pending_capture(row):
    return (row.get("media_type") in SCREEN_MEDIA and row.get("status") == "duration_pending"
            and bool(row.get("sha256")))


def inspect_media(path):
    """Read media metadata when ffprobe is available, with no inferred timing."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {"metadata_status": "probe_unavailable"}
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe",
             "-show_entries", "format=duration:stream=codec_type,width,height,avg_frame_rate",
             "-of", "json", str(Path(path).resolve())],
            capture_output=True, text=True, encoding="utf-8", timeout=12, check=False,
        )
        if result.returncode:
            return {"metadata_status": "unreadable"}
        facts = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"metadata_status": "unreadable"}
    metadata = {"metadata_status": "probed"}
    duration = facts.get("format", {}).get("duration")
    if duration and duration != "N/A":
        metadata["duration_seconds"] = float(duration)
    streams = facts.get("streams", ())
    video = next((stream for stream in streams if stream.get("codec_type") == "video"), {})
    metadata["has_audio"] = any(stream.get("codec_type") == "audio" for stream in streams)
    if video.get("width") and video.get("height"):
        metadata.update({"width_px": video["width"], "height_px": video["height"]})
    fraction = video.get("avg_frame_rate", "0/0").split("/")
    if len(fraction) == 2 and int(fraction[1]):
        metadata["frames_per_second"] = int(fraction[0]) / int(fraction[1])
    return metadata


def list_media_candidates(media_root: Path) -> list[dict]:
    """Return local candidates for operator review. The slate association is unassigned."""
    root = Path(media_root).resolve()
    candidates = []
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() not in MEDIA_SUFFIXES or not path.is_file():
            continue
        if path.is_symlink() or not path.resolve().is_relative_to(root) or not path.stat().st_size:
            continue
        relative = path.relative_to(root).as_posix()
        candidates.append({"source_path": relative, "bytes": path.stat().st_size,
                           "sha256": _sha256(path), **inspect_media(path)})
    return candidates


def _media_source(root, row):
    recorded_path = row.get("source_path")
    media_folder = MEDIA_FOLDERS.get(row.get("media_type"))
    if not root or not recorded_path or not media_folder:
        raise ValueError("미디어의 파일 경로, 유형 또는 승인된 원본 폴더가 없습니다.")
    source = (root / recorded_path).resolve(strict=True)
    if not source.is_relative_to(root):
        raise ValueError("승인된 원본 폴더 안의 파일만 사용할 수 있습니다.")
    if not source.is_file() or source.suffix.lower() not in MEDIA_SUFFIXES or not source.stat().st_size:
        raise ValueError("지원되는 비어 있지 않은 영상·이미지 파일이 필요합니다.")
    return source, media_folder


def _pending_media(row):
    row.update({
        "status": "awaiting_media",
        "matched": False,
        "verified": False,
        "source_path": None,
        "sha256": None,
        "duration_seconds": None,
        "video_start_seconds": None,
        "video_end_seconds": None,
        "video_timecode_start": None,
        "video_timecode_end": None,
    })


def _export_media(bundle, media_root, rows):
    root = Path(media_root).resolve() if media_root else None
    written = []
    issues = []
    originals = {}
    for index, original in enumerate(rows, 1):
        row = dict(original)
        if _verified_media(row) or _duration_pending_capture(row):
            try:
                source, media_folder = _media_source(root, row)
                original_info = originals.get(source)
                if original_info is None:
                    relative = Path("media", media_folder, f"{index:04}_{source.name}")
                    target = bundle / relative
                    shutil.copyfile(source, target)
                    original_info = {"source_path": relative.as_posix(), "bytes": target.stat().st_size,
                                     "sha256": _sha256(target), **inspect_media(target)}
                    if original_info["metadata_status"] == "unreadable":
                        target.unlink()
                        raise ValueError("미디어 파일을 읽을 수 없습니다.")
                if original.get("sha256") and original["sha256"] != original_info["sha256"]:
                    if source not in originals:
                        (bundle / original_info["source_path"]).unlink()
                    raise ValueError("기록된 SHA-256과 현재 파일이 다릅니다.")
                originals[source] = original_info
                status = "duration_pending" if (_duration_pending_capture(row)
                         and not original_info.get("duration_seconds")) else "verified"
                row.update({"status": status, "original_filename": source.name, **original_info})
                if status == "duration_pending":
                    issues.append(f"{row.get('take_id') or index} 화면 파일은 보존했으며 재생 길이 확인이 필요합니다.")
            except FileNotFoundError:
                issues.append(f"{row.get('take_id') or index}의 확인된 원본 파일을 찾을 수 없습니다.")
                _pending_media(row)
            except ValueError as error:
                issues.append(f"{row.get('take_id') or index} 원본은 보류 상태입니다. {error}")
                _pending_media(row)
        else:
            _pending_media(row)
        written.append(row)
    return written, issues


def _config(name):
    location = Path(__file__).parent / "config" / f"{name}.json"
    return json.loads(location.read_text(encoding="utf-8"))


def _recorded_date(value, timezone):
    if not value or not timezone:
        return None
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo:
            return moment.astimezone(ZoneInfo(timezone)).date().isoformat()
    except (ValueError, ZoneInfoNotFoundError):
        return None
    return None


def _manifest_rows(evidence, name, catalog):
    session = evidence.get("session", {})
    shots = {record["id"]: record for record in catalog.get("shots", ())}
    dataset_roles = {
        "pilot": "pilot", "rehearsal": "rehearsal", "measurement": "pilot",
        "calibration": "calibration", "training": "train", "showcase": "showcase",
        "pickup": "pickup", "replay": "replay", "simulation": "simulation",
    }
    if evidence.get("provenance", {}).get("dataset_split", {}).get("held_out_test_defined") is True:
        dataset_roles["evaluation"] = "test"
    rows = []
    for original in evidence.get(name, ()):
        row = dict(original)
        shot = shots.get(row.get("shot_id"), {})
        if row.get("variant") == "single_box" and shot.get("alternate"):
            row.setdefault("variant_id", shot["alternate"]["id"])
            row.setdefault("coverage_pending", shot["alternate"].get("coverage_pending", []))
        row.setdefault("take_id", row.get("id"))
        row.setdefault("session_id", session.get("session_id"))
        row.setdefault("status", row.get("state"))
        row.setdefault("requirement_ids", shot.get("requirements"))
        row.setdefault("overview_tags", shot.get("overview_tags"))
        row.setdefault("overview_clips", shot.get("overview_clips"))
        row.setdefault("retry_of_take_id", row.get("retry_of"))
        row.setdefault("run_kind", shot.get("run_kind"))
        row.setdefault("dataset_role", dataset_roles.get(row.get("run_kind"), "unassigned"))
        row.setdefault("recorded_date", _recorded_date(
            row.get("recording_started_at"), session.get("timezone")))
        if name == "trial_manifest":
            row.setdefault("trial_started_at", row.get("recording_started_at"))
            row.setdefault("trial_ended_at", row.get("recording_ended_at"))
            row.setdefault("invalid_reason", row.get("review_reason") if
                           row.get("validity") == "protocol_invalid" else None)
        else:
            row.setdefault("take_started_at", row.get("recording_started_at"))
            row.setdefault("take_ended_at", row.get("recording_ended_at"))
        rows.append(row)
    return rows


def _prepare_takes_and_media(bundle, evidence, catalog):
    takes = _manifest_rows(evidence, "take_manifest", catalog)
    media, issues = _export_media(bundle, evidence.get("verified_media_root"),
                                  evidence.get("media_manifest", ()))
    media_by_take = {}
    for item in media:
        media_by_take.setdefault(item.get("take_id"), []).append(item)
    for take in takes:
        take_id = take.get("take_id")
        records = media_by_take.get(take_id, ())
        files = [item for item in records if item["status"] == "verified"]
        phone_files = [item for item in files if item.get("media_type") in CAMERA_MEDIA]
        screen_files = [item for item in records if item.get("media_type") in SCREEN_MEDIA]
        if take.get("phone_confirmed") is True:
            take["camera_media_status"] = "verified" if phone_files else "awaiting_media"
            files = phone_files
        if screen_files:
            take["screen_media_status"] = ("verified" if any(item["status"] == "verified"
                                           for item in screen_files) else screen_files[0]["status"])
        media_status = take.get("media_status")
        if not media_status and take.get("phone_confirmed") is False:
            media_status = "not_requested"
        if files:
            media_status = "verified"
        elif records or media_status != "not_requested":
            media_status = "awaiting_media"
        take["media_status"] = media_status
        for key in TAKE_MEDIA_FIELDS[1:-1]:
            take[key] = files[0].get(key) if files else None
        has_camera_record = any(item.get("media_type") in CAMERA_MEDIA for item in records)
        if media_status == "awaiting_media" and (not records or
                (take.get("phone_confirmed") is True and not has_camera_record)):
            empty = {key: take.get(key) for key in ("session_id", "shot_id", "take_id")}
            if take.get("phone_confirmed") is True:
                empty["media_type"] = "camera"
            _pending_media(empty)
            media.append(empty)
    return takes, media, issues


def _metrics(evidence, contract):
    rows = [dict(row) for row in evidence.get("metrics", ())]
    registered = {row.get("metric_id") or row.get("metric") for row in rows}
    for definition in contract["metrics"]:
        name = definition["metric_id"]
        if name in registered:
            continue
        rows.append({"metric_id": name, "status": "pending", "value": None,
                     "unit": definition["unit"],
                     "denominator_definition": definition["denominator_definition"]})
    return rows


def _passed_requirements(requirements, catalog):
    outcomes = defaultdict(dict)
    outcomes_by_id = {}
    for row in requirements:
        requirement = row.get("requirement_id")
        check = row.get("check_id") or row.get("subcase_id")
        if check and requirement:
            outcomes[requirement][check] = row.get("status")
        elif requirement or row.get("id"):
            outcomes_by_id[requirement or row["id"]] = row.get("status")
    passed = 0
    for requirement in catalog.get("requirements", ()):
        requirement_id = requirement["id"]
        observed = outcomes[requirement_id]
        if observed:
            passed += all(observed.get(check["id"]) == "verified_pass"
                          for check in requirement["checks"])
        else:
            passed += outcomes_by_id.get(requirement_id) == "verified_pass"
    return passed


def _write_handoff_summary(path, evidence, takes, media, catalog):
    session = evidence.get("session", {})
    session_id = session.get("id") or session.get("session_id") or "미기록"
    trials = evidence.get("trial_manifest", ())
    requirements = evidence.get("requirements_matrix", ())
    verified_media = {row["source_path"] for row in media
                      if row["status"] == "verified" and row.get("media_type") in
                      CAMERA_MEDIA | SCREEN_MEDIA}
    pending_takes = sum(row["media_status"] == "awaiting_media" for row in takes)
    summary = [
        "# 발표 제작용 실험 자료",
        "",
        f"세션 **{session_id}**의 기록입니다.",
        "",
        f"- 촬영 시도 기록 {len(takes)}건, 시행 기록 {len(trials)}건",
        f"- 확인된 영상 원본 파일 {len(verified_media)}개, 원본이 연결되지 않은 촬영 시도 {pending_takes}건",
        f"- 필수 검사 통과 요구사항 {_passed_requirements(requirements, catalog)} / 21",
        "",
        "촬영 시도와 시행에는 중단·재촬영 기록이 포함될 수 있습니다. 상태와 적합성은 각 manifest에 있습니다.",
        "측정값과 원본 영상 구간이 확인되면 해당 manifest에 기록됩니다. 비어 있는 값은 보류 상태입니다.",
        "검증 자료의 근거는 `claim_evidence.csv`, 남은 작업은 `open_issues.md`에서 확인하세요.",
    ]
    commands = evidence.get("provenance", {}).get("verification", {}).get("verified_commands", ())
    if commands:
        summary.extend(["", "## 실행 확인", ""])
        summary.extend(f"- `{command}`" for command in commands)
    path.write_text("\n".join(summary) + "\n", encoding="utf-8")


def _write_bundle(bundle, evidence):
    bundle.mkdir()
    for dirname in ("measurements", "provenance", "figures",
                    "media/camera_originals", "media/screen_originals", "media/evidence_images"):
        (bundle / dirname).mkdir(parents=True, exist_ok=True)
    for name in ("session", "hardware", "method_registry"):
        _write_json(bundle / f"{name}.json", evidence.get(name, {}))
    for name in PROVENANCE_NAMES:
        value = evidence.get("provenance", {}).get(name, {"status": "pending"})
        _write_json(bundle / "provenance" / f"{name}.json", value)
    for name in ("data_contract", "measurement_contract"):
        _write_json(bundle / "provenance" / f"{name}.json", _config(name))
    measurements = evidence.get("measurements", {})
    for name in MEASUREMENT_NAMES:
        _write_jsonl(bundle / "measurements" / f"{name}.jsonl", measurements.get(name, ()))
    catalog = _config("catalog")
    takes, media, issues = _prepare_takes_and_media(bundle, evidence, catalog)
    _write_csv(bundle / "requirements_matrix.csv", evidence.get("requirements_matrix", ()),
               ("requirement_id", "check_id", "status", "evidence_ids"))
    _write_csv(bundle / "take_manifest.csv", takes,
               (*MANIFEST_CONTEXT, "take_started_at", "take_ended_at", "status", "validity",
                "retry_of_take_id", "scene_usefulness", "overview_tags", *TAKE_MEDIA_FIELDS))
    _write_csv(bundle / "trial_manifest.csv", _manifest_rows(evidence, "trial_manifest", catalog),
               (*MANIFEST_CONTEXT, "trial_started_at", "trial_ended_at", "planned_label",
                "observed_label", "ground_truth_source", "result", "validity", "invalid_reason"))
    _write_csv(bundle / "media_manifest.csv", media,
               ("session_id", "shot_id", "take_id", "media_type", "status", "source_path",
                "sha256", "duration_seconds", "video_start_seconds", "video_end_seconds",
                "video_timecode_start", "video_timecode_end", "overview_tags"))
    _write_csv(bundle / "metrics.csv", _metrics(evidence, _config("measurement_contract")),
               ("metric_id", "method_id", "status", "value", "unit", "n",
                "denominator_definition", "evidence_ids"))
    _write_csv(bundle / "claim_evidence.csv", evidence.get("claim_evidence", ()),
               ("claim_id", "claim", "requirement_id", "method_id", "parameter_hash", "model_hash",
                "test_group", "take_ids", "evidence_paths", "figure_data_path", "status"))
    issues.extend(evidence.get("open_issues", ()))
    if any(row["media_status"] == "awaiting_media" for row in takes):
        issues.append("휴대폰 원본이 연결되지 않은 촬영 시도가 있습니다. 원본과 slate를 확인한 뒤 구간을 확정하세요.")
    if not evidence.get("trial_manifest"):
        issues.append("저장된 시행이 없습니다. 성능 수치와 방법 개선 여부는 보류입니다.")
    issue_lines = [f"- {str(issue)}" for issue in dict.fromkeys(map(str, issues))]
    (bundle / "open_issues.md").write_text(
        "\n".join(["# 남은 작업", "", *(issue_lines or ["등록된 항목이 없습니다."])]) + "\n",
        encoding="utf-8",
    )
    _write_handoff_summary(bundle / "handoff_summary.md", evidence, takes, media, catalog)
    files = sorted(path for path in bundle.rglob("*") if path.is_file())
    checksum_lines = [f"{_sha256(path)}  {path.relative_to(bundle).as_posix()}" for path in files]
    (bundle / "checksums.sha256").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")


def _write_zip(bundle, archive_path):
    with ZipFile(archive_path, "w", compression=ZIP_DEFLATED, compresslevel=5) as archive:
        for path in sorted(bundle.rglob("*")):
            relative = path.relative_to(bundle).as_posix()
            if path.is_dir():
                archive.writestr(relative + "/", b"")
            else:
                archive.write(path, relative)
    with ZipFile(archive_path) as archive:
        failed_member = archive.testzip()
    if failed_member:
        raise OSError(f"ZIP 검증에 실패한 항목이 있습니다. {failed_member}")


def _matches_generated_snapshot(bundle):
    checksums = bundle / "checksums.sha256"
    if bundle.is_symlink() or not checksums.is_file() or checksums.is_symlink():
        return False
    try:
        expected = dict(line.split("  ", 1)[::-1] for line in checksums.read_text(
            encoding="utf-8").splitlines())
        paths = list(bundle.rglob("*"))
        if any(path.is_symlink() for path in paths):
            return False
        current = {path.relative_to(bundle).as_posix(): path
                   for path in paths if path.is_file() and path != checksums}
        return current.keys() == expected.keys() and all(
            _sha256(path) == expected[relative] for relative, path in current.items())
    except (OSError, ValueError):
        return False


def _publish(destination, bundle, archive, archive_path):
    if destination.is_symlink() or archive_path.is_symlink():
        raise ValueError("내보내기 대상이 심볼릭 링크입니다.")
    previous_path = None
    if destination.exists():
        if not destination.is_dir():
            raise NotADirectoryError(destination)
        previous_path = destination.parent / f"{destination.name}.previous-{uuid4().hex[:12]}"
        destination.rename(previous_path)
    new_directory_moved = False
    try:
        bundle.rename(destination)
        new_directory_moved = True
        os.replace(archive, archive_path)
    except OSError:
        if new_directory_moved:
            destination.rename(bundle)
        if previous_path:
            previous_path.rename(destination)
        raise
    if previous_path and _matches_generated_snapshot(previous_path):
        shutil.rmtree(previous_path, ignore_errors=True)


def export_handoff(destination: Path, evidence: dict) -> Path:
    """Create the requested session directory and its verified adjacent ZIP archive."""
    destination = Path(destination).absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    archive_path = destination.parent / f"{destination.name}.zip"
    with _EXPORT_LOCK, tempfile.TemporaryDirectory(prefix=".handoff-", dir=destination.parent) as temp:
        staging = Path(temp)
        bundle = staging / "bundle"
        archive = staging / "bundle.zip"
        _write_bundle(bundle, evidence)
        _write_zip(bundle, archive)
        _publish(destination, bundle, archive, archive_path)
    return archive_path
