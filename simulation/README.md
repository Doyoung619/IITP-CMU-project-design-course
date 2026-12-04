# Asset Box software-in-the-loop validation

The Arduino devices were powered off. This run replayed synthetic Arduino-shaped JSON through the project's existing parser and decision logic, then exercised the durable edge outbox and central commit code using temporary SQLite databases.

## Reproduce

From the repository root, containing `simulation` and `console`:

```text
python -B simulation/run_validation.py
python -B simulation/run_validation.py --figure
```

The results use only the Python 3.10+ standard library. Figure export additionally uses Matplotlib (tested with 3.10.0). Use `--console-dir PATH` if the application source is elsewhere, and `--output PATH` to keep a reproduction separate. The script works offline. It uses no serial port, network link, camera, GPIO, production database, or credentials.

## Matched sensor trials

- Across light, temperature, humidity, and one acceleration-axis perturbation, 60 seeded trials each covered quiet, single-frame benign disturbance, two-frame benign disturbance, a one-frame event, and a five-frame event. That yields 1,200 paired trials. Treat accelerometer values as raw units until a physical calibration establishes the unit.
- Both methods receive the identical decoded input and share the first eight baseline frames and the same learned entry threshold. The immediate baseline flags any threshold crossing. The median-3 method reads the actual filming decision's transition from normal to warning or alarm. It includes the existing release hysteresis.
- Synthetic measurements use 512 ms between frames, chosen from a historical Box B preflight median based on eight interarrival intervals. A generated event's onset may fall between sampled frames. Decision delay is the first qualifying warning entry minus that synthetic onset. The event match window ends one sample after the active interval. Report latency only for detected trials and use trials detected by both methods for a paired delay comparison.
- A normal trial is flagged if it has any positive reading under the respective rule. The denominator is 720 normal trials. Sustained and brief detection each use a separate 240 trials. Paired bootstrap intervals resample sensor-scenario strata and describe these modeled traces. They do not estimate in-field performance.
- The separate `candidate_sensitivity.csv` evaluates a proposed median-3 rule with an immediate alert when a raw reading reaches twice the learned warning threshold. The threshold was fixed for this exploratory comparison on the same fixture. This variant would require independent validation before deployment.

## Scripted link outages

The two box identities generate matching event streams under a modeled outage of 8, 20, or 60 seconds. The baseline is a send-once, non-buffering control. The durable implementation uses the actual edge `Store` and central `Experiment.ingest` code. The harness closes and reopens each edge SQLite database during the impairment, commits the backlog after reconnection, drops the first acknowledgements, and submits the same identifiers again. The event-recovery denominator counts the unique events durably recorded at the edge. The send-once arm is compared against those same injected event IDs. Simulated lengths represent fixture times and are not measured network downtime or recovery delay.

## Outputs

- `results/summary.json` contains the configuration, source hashes, primary metrics, denominators, and uncertainty.
- `results/trials.csv` contains one row per method and paired trace ID. `results/example_trace.csv` provides one underlying light trace in ADC counts.
- `results/outage_recovery.csv` lists backed-up and centrally accepted unique events, retries, and duplicate rows.
- `results/candidate_sensitivity.csv` is an exploratory operating-point comparison.
- `results/simulation_results.png` and `.pdf` are the same summary exhibit for slides and the report.

These tests do not estimate physical alarm latency, uptime, network throughput, or person-recognition performance. The median's suppression of one-frame events makes it suitable only where the use case calls for persistence. A separate, physically validated fast alarm path is a pilot gate for brief critical events.
