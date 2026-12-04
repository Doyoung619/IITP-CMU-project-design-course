"""Replay identical synthetic Arduino-format traces through the real Box Console code.

Python 3.10+ for results; Matplotlib is optional for figure export.
No serial device, camera, GPIO, network connection or stored user data is used.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import random
import statistics
import sys
import tempfile
import uuid
from collections import defaultdict
from pathlib import Path

SEED = 26031203
CADENCE_MS = 512
TRIALS_PER_CELL = 60
BOOTSTRAP_DRAWS = 2000
FRAMES = 40
CHANNELS = {
    "light": {"baseline": 205, "spread": 28, "scale": 25, "unit": "Arduino ADC count"},
    "tempC": {"baseline": 24, "spread": 2, "scale": .45, "unit": "degrees Celsius"},
    "humidity": {"baseline": 42, "spread": 9, "scale": 3, "unit": "percentage points RH"},
    "imu": {"baseline": .65, "spread": .32, "scale": 1.2, "unit": "unverified Arduino axis unit"},
}
SCENARIOS = {
    "quiet": (0, 0, 0, False),
    "isolated_nuisance": (1, .86, 2.05, False),
    "two_frame_nuisance": (2, .73, 1.43, False),
    "brief_event": (1, 1.08, 2.50, True),
    "sustained_event": (5, .92, 2.28, True),
}
METHODS = ("raw", "median3")
CANDIDATE = "median3_with_2x_bypass"
BYPASS_MULTIPLIER = 2


def sensor_frame(sensor, reading):
    frame = {
        "tempF": 75.2, "tempC": 24.0, "humidity": 42.0, "light": 205,
        "motion": False, "ax": .65, "ay": -.8, "az": 10.84,
        "gx": -.06, "gy": -.06, "gz": -.06,
    }
    if sensor == "imu":
        frame.update(ax=reading)
    elif sensor == "light":
        frame.update(light=round(reading))
    elif sensor == "tempC":
        frame.update(tempC=round(reading, 3), tempF=round(reading * 9 / 5 + 32, 3))
    else:
        frame.update(humidity=round(reading, 3))
    return json.dumps(frame, separators=(",", ":"), allow_nan=False).encode() + b"\n"


def quantile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    point = fraction * (len(ordered) - 1)
    low, high = math.floor(point), math.ceil(point)
    return ordered[low] + (ordered[high] - ordered[low]) * (point - low)


def replay_trials(demo_type, read_sensor):
    rng = random.Random(SEED)
    rows, candidate_rows, example = [], [], []
    for sensor, spec in CHANNELS.items():
        for scenario, (duration, lower, upper, event) in SCENARIOS.items():
            for n in range(TRIALS_PER_CELL):
                trial = f"{sensor}-{scenario}-{n + 1:02}"
                model = demo_type(trial, sensor, 60)
                center = spec["baseline"] + rng.uniform(-spec["spread"], spec["spread"])
                first = rng.randint(16, 23) if duration else None
                amplitude = rng.uniform(lower, upper) * spec["scale"]
                physical_onset_ms = first * CADENCE_MS - rng.randrange(CADENCE_MS) if event else None
                # Both methods observe exactly the same decoded frame and learned calibration.
                hits = {method: [] for method in (*METHODS, CANDIDATE)}
                for frame_index in range(FRAMES):
                    active = first is not None and first <= frame_index < first + duration
                    sign = -1 if sensor == "light" else 1
                    noise = rng.gauss(0, .14 * spec["scale"])
                    shape = (.86 if frame_index == first and duration > 2 else 1) if active else 0
                    _, data = read_sensor(sensor_frame(sensor, center + noise + sign * amplitude * shape))
                    before = model.level
                    model.observe(data)
                    if model.raw_signal is None:
                        continue
                    raw = model.raw_signal >= model.warning
                    filtered = model.level != "normal"
                    if raw:
                        hits["raw"].append(frame_index)
                    if before == "normal" and filtered:
                        hits["median3"].append(frame_index)
                        hits[CANDIDATE].append(frame_index)
                    elif model.raw_signal >= BYPASS_MULTIPLIER * model.warning:
                        hits[CANDIDATE].append(frame_index)
                    if sensor == "light" and scenario == "sustained_event" and n == 0:
                        example.append({
                            "sample_time_ms": frame_index * CADENCE_MS,
                            "input_adc": data["light"], "baseline_adc": model.baseline,
                            "raw_delta_adc": round(model.raw_signal, 3),
                            "median_delta_adc": model.recent, "entry_threshold_adc": model.warning,
                            "fixture_active": bool(active), "raw_active": raw, "median_active": filtered,
                        })
                for method, triggered in hits.items():
                    window_close = first + duration + 1 if event else None
                    qualifying = [i for i in triggered if first <= i <= window_close] if event else triggered
                    hit = bool(qualifying)
                    latency = qualifying[0] * CADENCE_MS - physical_onset_ms if event and hit else None
                    target = candidate_rows if method == CANDIDATE else rows
                    target.append({
                        "trial_id": trial, "sensor": sensor, "scenario": scenario, "method": method,
                        "positive_event": event, "warning_entry": model.warning,
                        "stimulus_samples": duration, "first_stimulus_sample": first,
                        "stimulus_amplitude": round(amplitude, 4), "qualifying_positive": hit,
                        "delay_ms": latency,
                    })
    return rows, candidate_rows, example


def compare_candidate(rows, candidate_rows):
    comparisons = []
    for label, scenarios in (
        ("normal_flag_rate", ("quiet", "isolated_nuisance", "two_frame_nuisance")),
        ("sustained_event_detection", ("sustained_event",)),
        ("brief_event_detection", ("brief_event",)),
    ):
        for method in (*METHODS, CANDIDATE):
            subset = [row for row in (*rows, *candidate_rows) if row["method"] == method and row["scenario"] in scenarios]
            flagged = sum(row["qualifying_positive"] for row in subset)
            comparisons.append({"metric": label, "method": method, "flagged": flagged, "trials": len(subset),
                                "percent": round(100 * flagged / len(subset), 2)})
    return comparisons


def compare(rows):
    methods = {m: [row for row in rows if row["method"] == m] for m in METHODS}
    definitions = {
        "normal_flag_rate": lambda row: not row["positive_event"],
        "sustained_event_detection": lambda row: row["scenario"] == "sustained_event",
        "brief_event_detection": lambda row: row["scenario"] == "brief_event",
    }
    output = {}
    bootstrap = random.Random(SEED + 1)
    for key, included in definitions.items():
        output[key] = {}
        selected = {m: [row for row in methods[m] if included(row)] for m in METHODS}
        for name, subset in selected.items():
            timings = [row["delay_ms"] for row in subset if row["delay_ms"] is not None]
            flagged = sum(row["qualifying_positive"] for row in subset)
            output[key][name] = {
                "flagged": flagged, "trials": len(subset), "percent": round(100 * flagged / len(subset), 2),
                "detected_with_delay": len(timings),
                "median_ms": quantile(timings, .5), "p95_ms": quantile(timings, .95),
            }
        raw_trials, median_trials = (selected[name] for name in METHODS)
        differences = defaultdict(list)
        for raw, median in zip(raw_trials, median_trials, strict=True):
            assert raw["trial_id"] == median["trial_id"]
            differences[raw["sensor"], raw["scenario"]].append(
                int(median["qualifying_positive"]) - int(raw["qualifying_positive"])
            )
        def resample_stratified():
            return sum(sum(bootstrap.choices(cell, k=len(cell))) for cell in differences.values())
        effect = [100 * resample_stratified() / len(raw_trials) for _ in range(BOOTSTRAP_DRAWS)]
        output[key]["difference_median_minus_raw_pp"] = round(
            100 * sum(map(sum, differences.values())) / len(raw_trials), 2
        )
        output[key]["paired_stratified_bootstrap_95pct_pp"] = [
            round(quantile(effect, .025), 2), round(quantile(effect, .975), 2)
        ]
    sustained = {m: {row["trial_id"]: row["delay_ms"] for row in methods[m]
                     if row["scenario"] == "sustained_event" and row["delay_ms"] is not None}
                 for m in METHODS}
    paired_ids = sorted(sustained["raw"].keys() & sustained["median3"].keys())
    paired = [sustained["median3"][trial] - sustained["raw"][trial] for trial in paired_ids]
    output["sustained_paired_delay"] = {
        "n": len(paired), "median_added_ms": statistics.median(paired),
        "p95_added_ms": round(quantile(paired, .95), 1),
    }
    return output


def records_for(duration, box):
    return [
        {
            "record_id": str(uuid.uuid5(uuid.NAMESPACE_OID, f"asset-fixture-{duration}-{box}-{t}")),
            "device_id": box, "kind": "event", "event_type": "synthetic_threshold_event",
            "wall_time": f"fixture+{t:.2f}s", "fixture_time_s": t, "execution_mode": "simulation",
        }
        for t in [i + (.20 if box == "A" else .70) for i in range(duration // 2)]
    ]


def replay_outages(store_type, experiment_type, console_dir):
    results = []
    fixture_devices = {"devices": [{"id": "A"}, {"id": "B"}], "mapping_basis": "synthetic fixture", "timezone": "UTC"}
    for outage_seconds in (8, 20, 60):
        with tempfile.TemporaryDirectory(prefix="asset-box-replay-") as folder:
            root = Path(folder)
            lab = experiment_type(root / "central", fixture_devices, {"shots": []}, console_dir,
                                  simulation=True, recover=False)
            box_records = {box: records_for(outage_seconds, box) for box in ("A", "B")}
            stores = {}
            for box, records in box_records.items():
                db = root / (box + ".sqlite3")
                store = store_type(db)
                store.save(records)
                store.conn.close()  # Simulated process restart during the modeled link outage.
                stores[box] = store_type(db)
            eligible = {item["record_id"] for rows in box_records.values() for item in rows}
            assert sum(s.count_pending() for s in stores.values()) == len(eligible)
            # Model a disconnected link, then a reconnect. The first central commit succeeds,
            # but its ACK is deliberately dropped; the next poll receives the same IDs.
            # The send-once comparison forwards an event only if the link is up at creation.
            baseline_delivered = {
                item["record_id"] for records in box_records.values() for item in records
                if item["fixture_time_s"] >= outage_seconds
            }
            duplicate_deliveries = 0
            final_ack_count = 0
            for box, store in stores.items():
                batch = store.pending(256)
                byte_count = len(json.dumps(batch, separators=(",", ":")).encode())
                first_commit = lab.ingest(box, {}, batch, byte_count)
                assert store.count_pending() == len(first_commit)
                resent = store.pending(256)
                repeated_commit = lab.ingest(box, {}, resent, byte_count)
                assert first_commit == repeated_commit
                duplicate_deliveries += len(repeated_commit)
                final_ack_count += store.ack(repeated_commit)
                assert store.ack(repeated_commit) == 0
                assert store.count_pending() == 0
                store.conn.close()
            central_rows = lab.db.execute("SELECT id FROM record WHERE kind='event'").fetchall()
            central_ids = {row[0] for row in central_rows}
            assert central_ids == eligible
            assert final_ack_count == len(eligible)
            results.append({
                "modeled_outage_s": outage_seconds, "offline_injected_events": len(eligible),
                "durable_at_edge_before_reconnect": len(eligible), "send_once_unique_at_central": len(baseline_delivered),
                "outbox_unique_at_central": len(central_ids), "retry_deliveries": duplicate_deliveries,
                "duplicate_rows_added": len(central_rows) - len(central_ids), "unacked_after_retry": 0,
            })
            lab.db.close()
    return results


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def write_figure(output, summary):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker as ticker

    plt.rcParams.update({
        "font.family": "DejaVu Sans", "text.color": "#173147", "axes.labelcolor": "#173147",
        "axes.titleweight": "bold", "axes.titlelocation": "left", "axes.edgecolor": "#CBDCE8",
        "xtick.color": "#36546A", "ytick.color": "#36546A", "font.size": 10,
        "axes.spines.top": False, "axes.spines.right": False,
    })
    page = "#F0F6FA"
    raw_color, median_color = "#436888", "#007E74"
    fig, panels = plt.subplots(1, 3, figsize=(13, 4.3), facecolor=page,
                               gridspec_kw={"width_ratios": [1.48, .90, 1.13]})
    fig.subplots_adjust(left=.062, right=.978, bottom=.18, top=.73, wspace=.44)
    fig.text(.06, .92, "A steadier detector and a recoverable event path", fontsize=19, weight="bold")
    fig.text(.06, .84, "Software-only evaluation • paired Arduino-format traces and scripted link outages", color="#36546A")
    for ax in panels:
        ax.set_facecolor(page)
        ax.set_axisbelow(True)

    detector = summary["detector"]
    categories = ("normal_flag_rate", "sustained_event_detection", "brief_event_detection")
    labels = ("Normal\nflagged", "Sustained\ncaught", "Brief\ncaught")
    for name, offset, color, label in (("raw", -.19, raw_color, "Immediate"), ("median3", .19, median_color, "Median-3")):
        vals = [detector[c][name]["percent"] for c in categories]
        bars = panels[0].bar([i + offset for i in range(3)], vals, .33, color=color, label=label)
        panels[0].bar_label(bars, labels=[f"{v:.1f}%" for v in vals], padding=3, fontsize=9)
    panels[0].set_xticks(range(3), labels)
    panels[0].set_ylim(0, 122)
    panels[0].yaxis.set_major_formatter(ticker.PercentFormatter())
    panels[0].legend(loc="upper center", bbox_to_anchor=(.53, 1.02), frameon=False, ncol=2, fontsize=8)
    panels[0].set_title("A   Trial outcomes", pad=14)
    panels[0].grid(axis="y", color="#CBDCE8", linewidth=.6)

    timing = detector["sustained_event_detection"]
    for i, (method, color) in enumerate((("raw", raw_color), ("median3", median_color))):
        median, p95 = timing[method]["median_ms"], timing[method]["p95_ms"]
        panels[1].hlines(i, median, p95, color=color, linewidth=3)
        panels[1].scatter([median, p95], [i, i], s=[38, 16], color=color, zorder=3)
        panels[1].annotate(f"{median:.0f}", (median, i), xytext=(0, 8), textcoords="offset points",
                           ha="center", color=color, fontsize=9, weight="bold")
        panels[1].annotate(f"{p95:.0f}", (p95, i), xytext=(0, -13), textcoords="offset points",
                           ha="center", color=color, fontsize=8)
    panels[1].set_yticks([0, 1], ["Immediate", "Median-3"])
    panels[1].set_ylim(-.46, 1.47)
    panels[1].invert_yaxis()
    panels[1].set_xlabel("Sustained decision delay (ms)", labelpad=7)
    panels[1].set_title("B   Median to P95", pad=14)
    panels[1].grid(axis="x", color="#CBDCE8", linewidth=.6)

    outages = summary["transport"]["cases"]
    for i, case in enumerate(outages):
        bars = panels[2].barh(i, case["outbox_unique_at_central"], color=median_color, height=.48)
        panels[2].bar_label(bars, labels=[f'{case["outbox_unique_at_central"]}/{case["offline_injected_events"]}'], padding=4, fontsize=9)
        panels[2].scatter(0, i, color=raw_color, marker="D", s=25, zorder=3, clip_on=False)
    panels[2].set_yticks(range(3), [f'{c["modeled_outage_s"]} s' for c in outages])
    panels[2].invert_yaxis()
    panels[2].set_xlim(0, max(c["offline_injected_events"] for c in outages) * 1.2)
    panels[2].xaxis.set_major_locator(ticker.MaxNLocator(4, integer=True))
    panels[2].set_xlabel("Unique events at central", labelpad=7)
    panels[2].set_title("C   Outage recovery", pad=14)
    panels[2].grid(axis="x", color="#CBDCE8", linewidth=.6)
    fig.text(.06, .045, "A  n = 720 normal, 240 sustained, 240 brief trials per method     •     B  Detected sustained trials only     •     C  ◆ Send once, ▬ durable outbox", fontsize=8.5, color="#36546A")
    fig.savefig(output / "simulation_results.png", dpi=210, facecolor=page)
    fig.savefig(output / "simulation_results.pdf", facecolor=page)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    here = Path(__file__).resolve().parent
    parser.add_argument("--console-dir", type=Path, default=here.parent / "console")
    parser.add_argument("--output", type=Path, default=here / "results")
    parser.add_argument("--figure", action="store_true")
    args = parser.parse_args()
    console_dir = args.console_dir.resolve()
    if not (console_dir / "edge.py").is_file():
        parser.error("--console-dir must point to the console source")
    sys.path.insert(0, str(console_dir))
    from edge import SensorDemonstration, Store, read_sensor
    from experiment import Experiment

    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=True)
    trial_rows, candidate_rows, example = replay_trials(SensorDemonstration, read_sensor)
    assessments = compare(trial_rows)
    recovery = replay_outages(Store, Experiment, console_dir)
    summary = {
        "evidence_mode": "software_in_loop_synthetic",
        "seed": SEED, "sample_period_ms": CADENCE_MS, "trial_count": len(trial_rows) // 2,
        "trials_per_sensor_scenario": TRIALS_PER_CELL, "sensors": CHANNELS,
        "scenarios": {name: {"affected_samples": spec[0], "amplitude_multiplier_range": [spec[1], spec[2]],
                              "labeled_event": spec[3]} for name, spec in SCENARIOS.items()},
        "method_source_sha256": {name: hashlib.sha256((console_dir / name).read_bytes()).hexdigest()
                                 for name in ("edge.py", "experiment.py")},
        "detector": assessments,
        "transport": {"cases": recovery, "total_offline_injected_events": sum(row["offline_injected_events"] for row in recovery),
                      "total_unique_recovered": sum(row["outbox_unique_at_central"] for row in recovery),
                      "total_duplicate_deliveries": sum(row["retry_deliveries"] for row in recovery),
                      "duplicate_rows_added": sum(row["duplicate_rows_added"] for row in recovery)},
        "scope": [
            "Synthetic traces only. The historical Box B serial pilot informed the 512 ms sampling cadence.",
            "Windowing and hysteresis compare the published filming profile against its immediate-threshold probe.",
            "The transport impairment is a scripted application-link outage with a lost acknowledgement and a SQLite reopen.",
            "No serial wiring, GPIO, face or person recognition, network throughput, hardware uptime or production fault rate was measured.",
        ],
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2, allow_nan=False) + "\n",
                                      encoding="utf-8", newline="\n")
    write_csv(out / "trials.csv", trial_rows)
    write_csv(out / "example_trace.csv", example)
    write_csv(out / "outage_recovery.csv", recovery)
    write_csv(out / "candidate_sensitivity.csv", compare_candidate(trial_rows, candidate_rows))
    if args.figure:
        write_figure(out, summary)
    print(json.dumps({"detector": assessments, "transport": summary["transport"]}, indent=2))


if __name__ == "__main__":
    main()
