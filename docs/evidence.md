# Scenario and validation evidence

The [course report](Team_3_Asset_Box_Report.pdf) has frame captures and source time ranges. The table below is an index from the demonstration scenarios to the specific behavior that was recorded.

## P1 and P2 physical demonstrations

| Scenario | Clip ID in the report | Observable result |
| --- | --- | --- |
| Light | P1-01 | Covering the sensor makes the raw light trace dip. A phone light raises it. |
| Temperature | P1-02 | The trace rises when a warm stimulus is brought near the sensor. |
| Humidity | P1-03, P2-05 | Relative humidity rises near damp material. The comparison shows dry and damp tissue. |
| Presence | P1-04 | A hand crossing the PIR sensing area changes the state trace. |
| Fixed and mobile motion | P2-03, P2-04 | Desk/case disturbances and a gentle move or short jolt produce visible IMU responses. |
| Brief and sustained light stimuli | P2-06 | The actions are visible while some of the dashboard falls outside the frame. |
| People count | People count | The per-frame YOLO count shows one person and then two. |
| Enrollment and access | Access check | A captures enrollment. B shows a green grant for the enrolled person and a red denial with an audible tone for the other person. |
| Message exchange | Box relay | The laptop records A→B→A replies and the recording contains one, two, and one audible pulses. |

## Lab measurements and configuration

| Item | Result or setting | Scope |
| --- | --- | --- |
| Serial cadence | 512 ms median across eight intervals | Observed Box B preflight. The lab's median cadence check used a 750 ms limit. |
| Polling pause | 13 distinct sensor records received after an 8.039 s pause | Observed Box B application polling pause. Physical Wi-Fi failure and total recovery percentage were not measured here. |
| Relay timing | 959, 857, and 595 ms across three actions | Physical take `T0069`, laptop command to central receipt. Includes application scheduling and polling. |
| People count | YOLO26n, person class, 320 px inference input, 0.40 cutoff, up to eight detections | Application settings. The 1→2 clip demonstrates the count path. Accuracy and frame rate need independent measurements. |
| Access | YuNet face detection, SFace cosine threshold 0.45 with 0.06 ambiguity margin, three stable verdict frames | Application settings. The access footage supports the demonstrated grant and denial cases. |
| Sensor units | °C, % RH, raw light readings, boolean PIR, raw IMU axes | Reported values. Both boxes need reference calibration for field use. |

## P3 synthetic results

The [replay](../simulation/run_validation.py) ran 1,200 matched trials through the available production parser and filtering logic. Each detector saw the same traces. The [result summary](../simulation/results/summary.json), [trial rows](../simulation/results/trials.csv), and [outage rows](../simulation/results/outage_recovery.csv) retain the counts and scope.

| Outcome | Immediate threshold | Three-sample median |
| --- | ---: | ---: |
| Normal trials flagged | 390/720 (54.17%) | 124/720 (17.22%) |
| Sustained events detected | 235/240 (97.92%) | 220/240 (91.67%) |
| One-sample events detected | 234/240 (97.50%) | 0/240 (0%) |

The median delayed decisions by a median 512 ms on the 220 sustained trials detected by both methods. All 124 residual median false flags came from consecutive two-sample disturbances. This supports testing median filtering for slow conditions and retaining a separate immediate path for brief events. The [exploratory bypass](../simulation/results/candidate_sensitivity.csv) is a sensitivity analysis.

The durable outbox replay recovered **88/88** previously stored synthetic events across modeled interruptions of 8, 20, and 60 seconds, including dropped ACKs. The central store gained **zero duplicate rows**. The physical relay timing and Box B polling diagnostic measure different parts of the system.

## Pilot acceptance status

| Area | Available evidence | Next test |
| --- | --- | --- |
| Health and configuration | Both box identities and dashboard state; lab polling recovery; Box B desired/applied version and bad configuration checksum checks | Provision a new box, check stale states on real link loss, and confirm behavior changes after policy sync. |
| Access and identity | A enrollment and B's grant and denial; five policy modes in the implementation | Exercise person × time window, revocation, and enrollment or access during actual disconnection. |
| Sensing and tampering | Visible environment, PIR, and IMU responses; synthetic filtering analysis | Repeat calibrated trials on both boxes, fix labels and onset timestamps, and test environmental changes and tampering offline. |
| Correlation and reporting | Shared event receipts and a central UI | Trigger multiple physical events, including late arrivals, and verify original event time, correlation, and operator reporting. |
| Software and sensor recovery | Versioned deployment, configuration integrity checks, and diagnostic fault controls | Verify app/model update and rollback, physical sensor failures, and combined faults on both boxes. |

The [scenario plan](../console/config/scenario-plan.json), [measurement contract](../console/config/measurement_contract.json), and report appendix provide the individual procedures and evidence requirements. The catalog includes scenarios beyond the clips listed above.
