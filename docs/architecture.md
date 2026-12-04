# Architecture

The prototype splits decisions at the boxes from coordination on the laptop. Box A uses the fixed profile. Box B uses the mobile profile. Both run the same Pi edge program with their own device identity and configuration.

```mermaid
flowchart LR
    subgraph BoxA[Box A fixed profile]
        AInput[Arduino USB serial and USB camera] --> AEdge[Pi edge service]
        AEdge --> AOutput[Local LED and buzzer]
        AEdge --> AStore[(SQLite outbox)]
    end
    subgraph BoxB[Box B mobile profile]
        BInput[Arduino USB serial and USB camera] --> BEdge[Pi edge service]
        BEdge --> BOutput[Local LED and buzzer]
        BEdge --> BStore[(SQLite outbox)]
    end
    subgraph Laptop[Operator laptop]
        Poller[SSH poller and command relay] <--> Console[Console and scenario director]
        Console <--> Central[(Central SQLite)]
        Console --> UI[Filming console and live graph]
    end
    Poller <-->|SSH to edge loopback| AEdge
    Poller <-->|SSH to edge loopback| BEdge
```

## Runtime responsibilities

| Layer | Source | Responsibility |
| --- | --- | --- |
| Controller interface | [`edge.py`](../console/edge.py) | Parse line-delimited JSON over serial, track acquisition and sensor health, and produce identifiable sensor and event records. |
| Pi application | [`edge.py`](../console/edge.py), [`camera_ai.py`](../console/camera_ai.py) | Run sensor decisions and camera inference, apply the current access policy, drive local GPIO output, and persist the outbox. |
| Communication | [`transport.py`](../console/transport.py) | Authenticate and identify each Pi, open a channel to its loopback HTTP service, poll health and records, push desired settings, and ACK committed IDs. |
| Central application | [`console.py`](../console/console.py), [`experiment.py`](../console/experiment.py) | Serve the local operator UI, commit records idempotently, track device and configuration state, and coordinate enrollment and other actions. |
| Evidence workflow | [`filming.py`](../console/filming.py), [`handoff.py`](../console/handoff.py), [`config/`](../console/config/) | Orchestrate cues and takes, record operator actions, and export manifests, measurements, and linked media for review. |
| Interface | [`static/`](../console/static/) | `/` and `/film` show Korean filming instructions. `/graph` shows English sensor, camera, and relay views. `/lab`, `/scenarios`, and `/validation` show technical state and results. |

## Sensor and camera paths

1. The Arduino sends sensor frames over USB serial. The Pi decodes recognized fields and tracks missing, stale, or failed inputs. Per-device settings select local decisions and output behavior.
2. A separate USB camera path runs YOLO26n for per-frame people count. YuNet finds faces and SFace compares enrollment vectors. The count and access verdict are separate outputs.
3. The operator enrolls a consenting volunteer on A and selects B as the destination. The console distributes the selected profile in the desired settings. B compares the camera input locally against its applied settings and reports the result. The prototype drives a green grant or a red denial with an audible alert.
4. During a communication interruption, the Pi keeps the applied settings and records locally. The laptop can hold a different desired version and verify which version becomes applied after reconnection. A physical test of access decisions during link loss is a field acceptance item.

## Delivery and recovery

```mermaid
sequenceDiagram
    participant E as Pi edge
    participant O as Pi SQLite outbox
    participant L as Laptop poller
    participant C as Central SQLite
    E->>O: Commit record with stable ID
    L->>E: Poll pending records over SSH
    E->>O: Read unacknowledged IDs
    E-->>L: Return records
    L->>C: Commit unique IDs
    C-->>L: Commit succeeds
    L->>E: ACK committed IDs
    E->>O: Mark acknowledged
    Note over E,C: If an ACK is lost, the same ID can be delivered again and deduplicated at central
```

The beep demonstration is an operator-triggered sequence over the two existing laptop-to-Pi connections. A sends a one-pulse reply, B sends a two-pulse reply, and A closes with one pulse. Each central receipt gates the next action. The footage shows this sequence and its dashboard updates. The linked lab timing measures the application command-to-receipt path. [Validation](evidence.md)

## Operating boundaries

- The laptop HTTP service listens on `127.0.0.1:8765` by default. The Pi HTTP service listens on its own `127.0.0.1:8766` and is reached through SSH. `transport.py` checks the SSH host key and the configured Pi machine identity.
- The edge sends health, records, and acknowledgements over that authenticated connection. Raspberry Pi deployment uses the lab service directory and the configured camera runtime. [Hardware setup](bring-up.md)
- GPIO and camera outcomes are prototype demonstrations. Field gates cover sensor calibration, representative access conditions, link-loss recovery, and application/model update rollback. [Validation](evidence.md)
