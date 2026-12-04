# Intelligent Asset Monitoring and Management System

Team 3, IITP–CMU Project Design Course

Doyoung Heo, Sangwon Bae, Jiyoung Kim, Wooseok Kim, and Yujin Kim

Two Raspberry Pi asset boxes monitor local conditions and share event records with an operator console. Each Arduino exposes sensor readings as newline-delimited JSON. The Pi interprets those readings, runs camera inference, drives the LED and buzzer, and stores events locally. The laptop polls the boxes and consolidates the evidence. A shared timeline can survive an interrupted application link because each box retains unacknowledged IDs in SQLite.

| Path | Content |
| --- | --- |
| [console/](console/) | Pi edge service, operator and filming console, camera workflow, sensor traces, and event transport |
| [console/devices.example.json](console/devices.example.json) | Site-specific device mapping template |
| [simulation/](simulation/) | Offline replay harness, per-trial output, result summary, and figure |
| [simulation/results/summary.json](simulation/results/summary.json) | Seed, source hashes, denominators, measured outputs, and scope |

## Evidence by milestone

1. **P1 · Basic measurement.** The sensor demonstrations established the Arduino-to-Pi-to-dashboard path. An earlier Box B serial preflight gave a median interval of 512 ms across eight interarrival intervals. That pilot guided the simulator's frame interval.
2. **P2 · Integrated prototype.** Recorded scenarios showed changing YOLO person counts, camera enrollment on A followed by an access decision at B, and the A → laptop → B → laptop → A beep exchange. In the prototype, a registered participant's camera decision activates the green LED. A rejected participant's decision activates the red LED and buzzer.
3. **P3 · Controlled reliability evidence.** In 1,200 paired synthetic sensor trials, median-3 reduced normal flags from 390/720 to 124/720. It caught 220/240 sustained events compared with 235/240 for the immediate threshold, and added a median of 512 ms on 220 trials detected by both methods. Brief targets remain a separate design requirement. The durable outbox recovered 88/88 synthetic events after scripted 8, 20, and 60 second interruptions and deliberate ACK loss, with zero duplicate rows at central.

The validation supports a controlled pilot. Field acceptance still needs calibrated hardware, representative participants and access conditions, physical alarm timing, and a measured network-outage run.

## Reproduce the offline evaluation

From the repository root, using Python 3.10 or newer:

```text
python -B simulation/run_validation.py --output .verification
```

The default replay uses the standard library and temporary SQLite files. No Pi or Arduino connection is needed. Install Matplotlib 3.10.0 and add `--figure` to recreate the result figure. See the [simulation guide](simulation/README.md) for conditions, metric definitions and uncertainty.

## Run the console

1. Copy `console/devices.example.json` to `console/devices.json`. Fill in your own hostnames, verified machine identities, serial and camera paths, user and timezone.
2. Use Python 3.10+ on the laptop with Paramiko for SSH and tzdata if the environment has no IANA timezone database. Configure the Pi's Python environment with the hardware-specific camera runtime, model files, and GPIO dependencies. Optional `ffprobe` checks media during evidence export.
3. Set up and verify the Pi SSH host keys before using the console's SSH deployment. The console uses your existing SSH credentials. Keep the filled-in device configuration and all recordings, identity templates, and evidence databases local.
4. Use the lab Arduino firmware with the fields in `console/edge.py`. The receiver expects newline-delimited JSON at the configured baud rate. Its sensor keys include `tempC`, `humidity`, `light`, `motion`, and the `ax`–`gz` IMU fields.

```text
python -B console/console.py run --simulation --port 8765
python -B console/console.py doctor --key
python -B console/console.py resume --deploy --open --key
```

Use the first command to inspect the UI without Pi access. Select the hardware commands for an authorized, mapped installation and remove `--key` if you use the interactive password prompt. The console binds to [localhost port 8765](http://127.0.0.1:8765/) by default.

## Provenance

The replay imports the same parser and `SensorDemonstration` and `Store` classes in [edge.py](console/edge.py), and the same central `Experiment.ingest` in [experiment.py](console/experiment.py). The result manifest records SHA-256 hashes for both method sources. The tested frame and event fixtures are generated from a fixed public seed by the replay script.
