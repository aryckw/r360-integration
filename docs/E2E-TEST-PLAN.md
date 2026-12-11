# End-to-End Test Plan

## M0

- broker/service health;
- Protobuf cross-language round trip;
- MQTT duplicate delivery/idempotency;
- gRPC version/health.

## M1

```text
fixture -> SigMFSource -> replay lifecycle -> MQTT -> Reasoning test consumer
                         + gRPC replay status
```

Assert deterministic hash, continuity, metadata agreement, duplicate handling.

## M2

Replay through static pass-through/native graph. Assert buffer/queue diagnostics, no replay gaps, frozen performance artifact.

## M3

```text
truth fixture -> RF Evidence -> detections/features -> Protobuf -> MQTT -> captured expected evidence
```

Compare detections/features against truth tolerances and statistical gates.

## M10

```text
World-State Adapter electromagnetic/entity state
                 +
RF DerivedEvidence
                 -> Reasoning correlation
```

Test agreement and disagreement cases without modifying World-State Adapter semantics.

## M11

```text
Scenario truth
  -> Sortie -> DIS -> World-State Adapter -------+
  -> RF truth generator -> SigMF -> RF Evidence -+-> Reasoning -> expected outcome
```

For every system test record:

1. scenario intent;
2. Sortie expected event/state;
3. expected normalized world state;
4. RF generator truth;
5. expected RF detections/features/classifications;
6. expected correlation;
7. expected MissionEvent/Episode;
8. expected ReasoningOutcome/AAR facts.

Failures must identify the earliest stage whose actual output deviates from expected truth.

### R360-DF-M1: the reduced first increment of M11 (data fabric, R360-DF-WP-003)

R360-DF-M1 is **not** the RF programme's M1 above, and it is not M11. It is the first, reduced increment
of M11's evidence thread: receiver-side DIS capture to a queryable, traceable evidence page, with no RF
generator, no World-State Adapter at runtime (M10), no Sortie (deferred to M11), no correlation and no
MinIO (deferred). The name `R360-DF-M1` is always written in full; a bare "M1" means the row above.

```text
WP-1 controlled DIS fixture -> capture writer -> verified artifact + capture record (fixtures A, B)
  -> isolated replay (fabric-replay) or artifact read -> source-evidence ingest
  -> MQTT QoS 1 -> Reasoning -> PostgreSQL -> evidence query service (gRPC E6, HTTP E7)
  -> TAC·COP evidence mode (headless browser)
```

Run on the reference host: `.\gate.ps1 r360-df-m1` (`tools/r360_df_m1_gate.py`, Compose project
`compose/r360-df-m1.yml`, expected files `expected/r360-df-m1/`). Stages, assertions and the #71 fixture
and source-delivery mapping are normative in the-readiness-360
`docs/architecture/data-fabric/interfaces/fabric-edges.md` E8: `compose_up` (stack lock and image IDs,
the unchanged M0–M5 gate, cold start), `ready` (health, named fail-fast), `capture_verify`, `ingest`,
`persist`, `query`, `ui` (including stopped-service recovery), `recover` (lost Postgres volume rebuilt
from the capture root) and `teardown`, which always runs. Each stage writes one `gate-record-v1`; the
earliest failing stage is the teardown record's `run_failure_stage`, as M11 requires. Only a full pass
writes a candidate `versions/stack.lock`; a human commits it.
