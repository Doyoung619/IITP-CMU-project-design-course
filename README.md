# Intelligent Asset Monitoring and Management System

Team 3 · IITP–CMU Project Design Course

Doyoung Heo, Sangwon Bae, Chiyoung Kim, Wooseok Kim, and Yujin Kim

Two Raspberry Pi asset boxes read sensors, count people, and make local access decisions. The operator console on a laptop displays both boxes, coordinates the demonstrations, and stores their event history. Each Pi retains unacknowledged records in SQLite for delivery when the application link returns.

## Start here

| Goal | Entry point |
| --- | --- |
| Understand the system | [Architecture and data flow](docs/architecture.md) |
| Connect and deploy to the boxes | [Hardware setup and serial protocol](docs/bring-up.md) |
| Review the P1–P3 scenarios and results | [Evidence and validation](docs/evidence.md) |
| Read the full course report | [Team 3 report (PDF)](docs/Team_3_Asset_Box_Report.pdf) |
| Inspect the application | [Console and Pi source](console/) · [example device mapping](console/devices.example.json) |
| Reproduce the quantitative results | [Simulation guide](simulation/README.md) · [result data](simulation/results/) |

## Open the console without hardware

From a fresh checkout, use Python 3.11 or newer. Windows users need an IANA timezone database (`python -m pip install tzdata`).

```sh
python -B console/console.py run --simulation --port 8765
```

Open the [local filming console](http://127.0.0.1:8765/) or the [English graph and camera display](http://127.0.0.1:8765/graph). Simulation mode uses the example device mapping when a local one has not been provided. It opens no SSH connections and writes its sessions to `private/simulated-runs/`. This mode previews the application and its scenario controls. The quantitative replay below generates the synthetic sensor traces and delivery outcomes.

## Reproduce and verify

```sh
python -B simulation/run_validation.py --output .verification
python -B -m unittest discover -s tests -v
```

The tests start a console from an isolated checkout with no private mapping, check the browser routes and simulation status, and regenerate the five numeric results for byte-for-byte comparison. The simulation uses the Python standard library. Install Matplotlib 3.10.0 and pass `--figure` to recreate the plot as well.

## What the team demonstrated

| Phase | Result |
| --- | --- |
| P1 · Sensing | Physical light, temperature, humidity, and PIR responses. Box B serial preflight median of 512 ms across eight intervals. |
| P2 · Integration | Physical one-to-two YOLO count, A enrollment followed by B grant and denial, and a laptop-mediated A→B→A exchange with audible 1–2–1 pulses. |
| P3 · Validation | In 1,200 matched synthetic trials, median filtering reduced normal flags from 390/720 to 124/720, while one-sample detection fell from 234/240 to 0/240. The outbox recovered 88/88 stored synthetic events across modeled outages, with zero duplicate central rows. |

The course report contains privacy-cropped captures, clip timestamps, and field acceptance checks. Actual sensor calibration, access error rates, and physical outage recovery remain field tests.

## Work with live boxes

Install the [laptop dependencies](console/requirements.txt), create a private device mapping, verify each SSH host key, and follow the [hardware setup](docs/bring-up.md). A live console uses `127.0.0.1` on the laptop and polls the Pi services through SSH. Local mappings, credentials, camera recordings, enrollment vectors, and SQLite databases belong in private storage.
