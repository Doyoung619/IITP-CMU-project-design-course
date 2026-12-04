# Hardware setup and serial protocol

## Provision the laptop and boxes

1. On the laptop, install Python 3.11+ and the application dependencies with `python -m pip install -r console/requirements.txt`.
2. Prepare the two Linux-based Pi boxes with the lab Arduino stream and a separate USB camera. Match the provisioned serial and camera paths to the right Pi. The example mapping uses fixed-role A and mobile-role B, so label the boxes consistently.
3. On each Pi, use a Python 3.11+ runtime with access to the serial and camera devices. Install the platform's `gpiozero` runtime and its board-compatible GPIO backend for live LED and buzzer output. The optional vision runtime uses OpenCV with YuNet/SFace support, NumPy, PyTorch, and Ultralytics. Supply the local Python interpreter and YOLO26n weights paths in the mapping. Model download and staging use SHA-256 checks from [`camera_ai.py`](../console/camera_ai.py).
4. Copy [`devices.example.json`](../console/devices.example.json) to `console/devices.json` or save a private mapping elsewhere and use `--devices PATH`. Set the verified address, account, hostname, machine identity, serial path, camera path, and timezone for each box. The deployment script targets the course lab image under `/home/pi/lab1/asset-box-console`.
5. Confirm the SSH host keys through your lab setup before adding them to the laptop's known-hosts file. The laptop also checks the configured Pi machine identity before starting or polling the service.

The GPIO mapping in [`BoxGPIO`](../console/edge.py) uses BCM pins 17, 27, and 22 for the RGB signals and BCM 8 for the active-low buzzer. Check your box wiring and backend before enabling `gpio_enabled`.

## Start and inspect the services

```sh
python -B console/console.py deploy --key
python -B console/console.py doctor --key
python -B console/console.py resume --open --key
```

`--key` uses existing SSH keys or an agent. Without it, the console prompts for the SSH password. `doctor` checks identity and health against an already running edge service. Use `resume --deploy --open --key` if you want to stage the Pi service and start the laptop console in one command. The Windows `Launch Console.cmd` starts this live workflow with interactive credentials.

| Local page | Use |
| --- | --- |
| `http://127.0.0.1:8765/film` | Operator cues, capture steps, and take review |
| `http://127.0.0.1:8765/graph` | English sensor trace, live camera/count, and A–B relay chart |
| `http://127.0.0.1:8765/camera` | Camera, enrollment, and access settings |
| `http://127.0.0.1:8765/validation` | Validation data and evidence state |

The laptop keeps physical sessions in `private/runs/`, simulation sessions in `private/simulated-runs/`, and exports in `private/handoff/` by default. For an existing physical session, pass `--data PATH` to its original runs directory and, if needed, `--session NAME` to select it. With `--simulation`, the console uses a `simulated-runs` sibling of the supplied `--data` path. Export an existing run with `python -B console/console.py export --session NAME` and add `--simulation` for a simulated session. Keep operator recordings and enrollment data in the private workspace.

## Arduino serial contract

The edge consumes the existing lab Arduino stream. The original sketch and exact sensor board inventory were not available as source files. The receiver and the replay harness are in this checkout.

- Send one JSON object per line at the configured baud rate. The lab mapping uses `115200`, with an optional `s\n` stream-start command after the port settles. Match `serial_expected_identity` to the basename of the device path used on that Pi.
- Every accepted frame contains at least one recognized value. Numeric signals are finite. `motion` is a JSON boolean. Omit unavailable fields rather than substituting zero. The line limit is 16,384 bytes.
- `tempC` is temperature in °C, `humidity` is relative humidity in percent, `light` is a raw sensor reading, and `motion` is PIR state. `ax`, `ay`, `az`, `gx`, `gy`, and `gz` are device axis values. Record calibration and axis units for a physical deployment.

```json
{"tempC":23.5,"humidity":42.0,"light":412,"motion":false,"ax":0.03,"ay":0.01,"az":0.98,"gx":0.0,"gy":0.0,"gz":0.0}
```

For offline development, the [simulation](../simulation/README.md) passes generated frames through the same parser. Use that path when the boxes are off or a device has yet to be mapped.
