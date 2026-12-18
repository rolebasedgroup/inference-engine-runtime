# Proposal 0015: Register with MindIE Motor Controller via `adopt_instance`

- [Summary](#summary)
- [Motivation](#motivation)
  - [Background](#background)
  - [Goals](#goals)
  - [Non-Goals](#non-goals)
- [Proposal](#proposal)
  - [Proposed Solution](#proposed-solution)
  - [Detailed Design](#detailed-design)
  - [Configuration](#configuration)
  - [Compatibility](#compatibility)
  - [Risks and Mitigations](#risks-and-mitigations)
  - [Alternatives](#alternatives)
- [Test Plan](#test-plan)
- [Open Questions](#open-questions)
- [Implementation History](#implementation-history)
- [References](#references)

## Summary

MindIE Motor's Controller now exposes `POST /controller/adopt_instance`
([MindIE-Motor#1606](https://gitcode.com/Ascend/MindIE-Motor/pulls/1606)). Adoption is
the Controller-plane way to take an **already-running** engine under management: the
Controller gains RAS (reliability/availability/serviceability) observability and
isolation authority over the instance, but never launches or stops the engine itself.

This proposal adds a Patio topology mode, `TOPO_TYPE=motor-controller`, in which Patio
acts as the per-node agent for such an engine:

- it adopts the local instance with `POST /controller/adopt_instance`;
- it reports per-endpoint health with `POST /controller/heartbeat`;
- it answers the Controller's inbound `GET /node-manager/status` probe.

Patio intentionally declares **only** the `status` agent capability. Because the engine
lifecycle stays with the deployment layer (RBG/Kubernetes), Patio must not pretend to
own `stop`, `engine_restart`, or `engine_ft`.

The user-facing design and environment-variable reference live in
[`doc/motor_controller_registration.md`](../../doc/motor_controller_registration.md).

## Motivation

### Background

Patio already has two Motor-related integration paths, neither of which fits:

| Path | Protocol | Why it does not fit |
| --- | --- | --- |
| Coordinator External Deployer | `POST /instances/refresh` | Routing-plane only; no Controller instance record, no lifecycle/FT. Withdrawn in #6 / #9. |
| Native NodeManager | `POST /controller/register` + `StartCmdMsg` | Assumes the Controller launches the engine; Patio deliberately does not manage engine processes. |

`adopt_instance` is a third path designed exactly for externally managed engines. Two
properties make it the right fit:

1. The instance is assembled from per-node adopt requests, keyed by `job_name`, with an
   `ACTIVE` state reached once all expected nodes have adopted. Re-sending the same
   topology while `ACTIVE` is idempotent; changing the topology returns `409`.
2. The agent contract is narrower. `agent_type=external` gets only `status` by default;
   lifecycle capabilities must be explicitly declared, and `external` accepts only
   `engine_type=vllm`.

The gap this proposal closes: operators running the full Motor stack can keep engines
under external lifecycle management and still get them registered as Controller
instances, instead of choosing between "no Controller visibility" and "hand over
lifecycle".

### Goals

- [x] Add `TOPO_TYPE=motor-controller` with a `MotorControllerTopoClient`.
- [x] Adopt the local instance once the Patio agent port is listening, so the
      Controller's immediate `/node-manager/status` probe succeeds.
- [x] Persist instance / endpoint identity so restarts re-adopt idempotently.
- [x] Heartbeat real per-endpoint status; recover from stale identity on `409`.
- [x] Default to a single endpoint, with an explicit opt-in for DP endpoint groups.
- [x] Refuse to start when combined with `--events-config` rather than silently
      running two lifecycle models.

### Non-Goals

- **Engine lifecycle ownership.** No `stop`, `engine_restart`, or `engine_ft`. Patio
  never sends `terminate_instance`.
- **Coordinator External Deployer compatibility.** No adapter between the two planes.
- **Host-side snapshot / fault tolerance.** No `/controller/report_software_fault`, no
  `/node-manager/fault-tolerance/*` proxying.
- **Device inventory management.** `device_infos` overrides for non-contiguous in-container
  NPU indices are out of scope; the Controller's derived mapping is used.
- **mTLS policy.** TLS verification is configurable, but no client certificates are
  provisioned by Patio.

## Proposal

### Proposed Solution

A new topo client owns three responsibilities: build the adopt payload from local worker
information, maintain the heartbeat loop, and serve the inbound status probe.

```
deployment layer (RBG/K8s)          Patio sidecar                    Motor Controller
        │                                │                                  │
        │ starts engine ────────────────►│                                  │
        │                                │ POST /controller/adopt_instance  │
        │                                ├─────────────────────────────────►│
        │                                │        ◄── GET /node-manager/status (probe)
        │                                │ POST /controller/heartbeat (3s)  │
        │                                ├─────────────────────────────────►│
```

### Detailed Design

**Adoption is deferred to the FastAPI lifespan.** The Controller probes
`/node-manager/status` as part of adoption. Adopting during topo construction therefore
races the HTTP server startup and fails assembly. `src/patio/app.py` waits for the agent
port to accept connections inside the lifespan, then starts the Motor client.

**Identity is persisted.** `instance_id` and endpoint ids are written to
`MOTOR_STATE_FILE` and replayed on restart. This is what makes a pod restart a re-adopt
rather than a duplicate instance.

**Error handling is explicit.**

| Response | Action |
| --- | --- |
| `409` on adopt | Clear the Controller-assigned identity (mandatory/pinned endpoint ids are re-applied), retry once; fail fast if it conflicts again, or immediately when there is no identity to drop. |
| `400` / `401` / `403` / `404` / `405` on adopt | Fail fast (config/credential error, or a Controller without `adopt_instance`; retrying cannot help). Adopt transport retries back off exponentially. |
| `503` on heartbeat | Identity is gone; re-adopt. |
| `500` on heartbeat | Endpoint set diverged from adoption; re-adopt to reconcile (same as the implementation and `doc/motor_controller_registration.md`). |

Terminal failures are exposed on `GET /health` (503; `GET /ready` is the
same fatal signal's readiness alias) and the status probe
(`false`), and Motor configuration is validated before the HTTP server
starts, so a config error is a startup failure rather than a
healthy-looking Pod that never adopts. The advertised `agent_port` is
wired to `--port`; a mismatching explicit value is a startup error.

**Endpoint selection.** One endpoint is the default (TP/PP/EP and internal-LB DP expose a
single API server). A DP group is opt-in via `MOTOR_INSTANCE_ENDPOINTS` or derived from
`parallel_config` + `device_num`. IPv4, DNS names, and bracketed IPv6 are all accepted.
When the Controller's response cannot be matched by address, Patio falls back to
response order.

**Status probe.** `src/patio/api/node_manager_router.py` serves
`GET /node-manager/status`; `src/patio/topo/status.py` is the hand-off layer between the
HTTP router and the topo client so the two do not import each other.

**Mutual exclusion with events.** `--events-config` and `motor-controller` describe two
different lifecycle models. `src/patio/application.py` rejects the combination with an
explicit error instead of guessing which one wins.

### Configuration

All knobs use the `MOTOR_*` prefix (`src/patio/envs.py`):

| Variable | Default | Purpose |
| --- | --- | --- |
| `MOTOR_CONTROLLER_ENDPOINT` | — | Controller address (required). |
| `MOTOR_CONTROLLER_SCHEME` / `MOTOR_CONTROLLER_VERIFY` | `http` / — | TLS scheme and CA bundle / `false`. |
| `MOTOR_JOB_NAME` | `{group}-{role}` | Assembly key; replicas of one role must differ. |
| `MOTOR_MODEL_NAME` / `MOTOR_ENGINE_TYPE` | auto / `vllm` | Model identity; `external` only supports vllm. |
| `MOTOR_AGENT_PORT` | `--port` value | Patio's own HTTP port; must equal `--port` when set. `--ssl-certfile`/`--ssl-keyfile` serve it over TLS for mgmt-TLS callbacks. |
| `MOTOR_AGENT_CAPABILITIES` | `status` | Must stay `status`-only. |
| `MOTOR_PARALLEL_CONFIG` | auto | `dp_size` must be the group total for cross-pod DP. |
| `MOTOR_NNODES` / `MOTOR_NODE_RANK` | `1` / `0` | Multi-node engine layout. |
| `MOTOR_ENABLE_MULTI_ENDPOINTS` | `true` | `false` requires a single `id=0` endpoint. |
| `MOTOR_INSTANCE_ENDPOINTS` / `MOTOR_BASE_PORT` / `MOTOR_DERIVE_ENDPOINTS` | — | Explicit or derived DP endpoint group. |
| `MOTOR_STATE_FILE` | `/tmp/patio/motor-controller-state.json` | Persisted identity; mount emptyDir/PVC and point it there — the `/tmp` default warns at startup and does not survive a container restart. |
| `MOTOR_HEARTBEAT_INTERVAL` | `3` | Heartbeat period (Controller's timeout is tight). |

### Compatibility

- New `TOPO_TYPE` value (`motor-controller` as documented; canonical spelling `MotorController`, aliases `motor-controller` / `motor_controller` / `MotorController` all accepted and canonicalized); existing `sglang` and `vllm` paths are untouched. There is no separate `motor` path.
- New environment variables only; no existing variable changes meaning.
- Requires a Controller that implements `adopt_instance` (MindIE-Motor#1606 or later).
  Older Controllers reject the endpoint, and Patio fails fast at startup.
- Rolling back means switching `TOPO_TYPE` back; the persisted state file is inert.

### Risks and Mitigations

| Risk | Mitigation |
| --- | --- |
| Adopt races the Controller's probe. | Adopt only after the local agent port is listening. |
| Stale identity after a Controller reset causes `409` loops. | Clear the state file and retry once; then fail fast. |
| Cross-pod DP groups are rejected with `400`. | Document and validate that `dp_size` is the group total, not per-pod. |
| Someone later adds lifecycle capabilities that Patio cannot honour. | `MOTOR_AGENT_CAPABILITIES` is documented as `status`-only and the client refuses lifecycle commands. |
| Two lifecycle models run at once. | `--events-config` + `motor-controller` is a hard startup error. |

### Alternatives

- **Coordinator External Deployer (`/instances/refresh`).** Rejected: routing-plane only,
  no instance record, no Controller recovery semantics. This is what #6 / #9 attempted.
- **Emulate the native NodeManager (`/controller/register`).** Rejected: fabricating
  `StartCmd` handling implies lifecycle ownership Patio does not have, and requires
  pretending to answer start/stop/restart.
- **Full "shadow NodeManager" (proposal 0002).** Superseded by this proposal: it assumed
  the older protocol and a much larger surface (ranktable, port allocation, FT proxy)
  than adoption needs.

## Test Plan

- Mock tests: `tests/mock_tests/test_motor_controller_client.py` — 78 cases covering
  config parsing, endpoint construction (IPv4/DNS/IPv6), adopt retry/backoff and error
  branches, heartbeat status mapping, status probe, lifespan adopt deferral and shutdown
  ordering, agent-port wiring, TLS settings, and fatal-error signalling
  (`/health` 503, `/ready` alias).
- Full suite: `PYTHONPATH=src pytest tests/mock_tests -q` → 210 passed.
- End-to-end smoke: start with `TOPO_TYPE=motor-controller`, confirm
  `GET /node-manager/status` returns 200, and confirm `SIGTERM` shuts down through the
  lifespan.
- Not covered by automation: a real Motor Controller assembly across multiple pods. This
  needs a controller-integration environment and should be exercised before enabling in
  production.

## Open Questions

1. Should Patio expose an opt-in for `engine_ft` once a host-side fault handler exists, or
   keep adoption status-only permanently?
2. ~~Should the state file live under a ConfigMap/emptyDir with an explicit lifecycle, rather
   than the default `/tmp` path?~~ Resolved: the default stays for compatibility, startup
   warns when it is under `/tmp`, and the deployment examples mount an emptyDir.
3. Is there a canonical way for the deployment layer to pass the DP group total so Patio
   does not have to infer `dp_size`?

## Implementation History

- 2026-11-16: Proposal 0002 drafted for a shadow-NodeManager integration.
- 2026-11-18: Proposal 0002 superseded after MindIE-Motor#1606 defined `adopt_instance`.
- 2026-12-05: Implementation of `TOPO_TYPE=motor-controller` completed; this proposal
  records the adopted design.
- 2026-12-16: Review fixes — exponential adopt backoff, lazy numeric env parsing, canonical
  `motor-controller` naming, agent-port wiring, 409/404/405 terminal handling, heartbeat
  `initial` forwarding with abnormal debounce, fatal-error signalling, eager config
  validation, agent-port TLS, env-only endpoint derivation, deployment examples.
- 2026-12-17: Replaced Pods reuse persisted endpoint ids (without the instance id) for
  Controller stale-Pod cleanup, and the state file records a `device_num` /
  `parallel_config` fingerprint that warns on topology drift.

## References

- MindIE-Motor PR #1606 — `adopt_instance` contract (`AdoptInstanceMsg`,
  `AdoptEndpointSpec`, `AdoptInstanceResponse`, `HeartbeatMsg`).
- [`doc/motor_controller_registration.md`](../../doc/motor_controller_registration.md) —
  protocol mapping, environment variables, limitations.
- Patio PR #6 / #9 — the withdrawn Coordinator External Deployer attempt.
