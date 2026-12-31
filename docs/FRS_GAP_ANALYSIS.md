# EAMS FRS — gap analysis against HAMS

Source: *Enterprise Asset & Equipment Management System (EAMS) — Functional Requirement
Specification* (4 pages, received 2026-12-31). HAMS already implements PRD.txt phases 1–3;
this table maps every FRS requirement to what exists and what is still to build.

Legend: **Done** = met by existing code · **Partial** = exists but short of the FRS ·
**Gap** = not built.

## Step 2 — Roles (RBAC)

| FRS persona | HAMS role today | Status |
|---|---|---|
| System Admin | `admin` | Done |
| Asset / Inventory Controller | `store_manager` | Done |
| Maintenance Planner / Scheduler | `maintenance_planner` | **Done (slice 3)** — approves, closes, supervisor sign-off |
| Technician / Field Engineer | `biomedical_engineer`, `it_engineer` | Done |
| Calibration / QA Engineer | `qa_engineer` | **Done** — QA verification (slice 3); hold / release tags, OOT investigations (slice 4) |
| Finance / Cost Accountant | `finance` | Done |
| Department Head / Approver | `department_incharge` | Partial — approves work orders for own department; no capex/opex requests |
| Auditor / Read-Only | `auditor` | Done |

## Steps 3–4 — Registry, onboarding, lifecycle

| Req | Status | Notes |
|---|---|---|
| FR-1.1 Unique tagging, QR, RFID, serial match | Done | Tags `CHRC/<CAT>/<SUB>/0001`, QR labels, RFID field. DataMatrix not offered. |
| FR-1.2 Mandatory attributes | Partial | Criticality is High/Medium/Low (FRS: A/B/C — same three tiers). GRN reference added in slice 1. |
| FR-1.3 Parent-child & BOM links | **Done (slice 5b)** | Components / sub-assemblies in a parent (no loops), recommended-spares BOM per model or asset with stock, revision-aware DMS document links, calibration dependency (overdue component holds a safety-critical parent). |
| FR-2.1 GRN ingestion | **Done (slice 1)** | |
| FR-2.2 CWIP → fixed asset | **Done (slice 1)** | |
| FR-2.3 Commissioning gate | **Done (slice 1)** | |
| 4.1 Lifecycle states | **Done** | Adds *Pending commissioning* (slice 1), *Quarantined / On hold* (slice 4), *Idle / Standby* (slice 6). *Draft* is the GRN draft; *Decommissioned* is *Condemned*. |
| FR-3.1 Transfers with approval | Done | No gate pass / runtime capture. |
| FR-3.2 Loaner workflow | **Done (slice 6)** | Loans with due-back; calibration / repair swaps with a stand-in, due-back alerts and automatic restoration of both assignments. |
| FR-3.3 Physical verification | Done | Found / elsewhere / missing; no "unregistered" bucket. |

## Steps 5–6 — Maintenance, calibration, warranties

| Req | Status | Notes |
|---|---|---|
| FR-4.1 PM schedules | **Done (slice 5a)** | Calendar, meter (hours / cycles / km) or whichever first; due date projected from usage, pulled to today when the meter is reached. |
| FR-4.2 PM checklists & gates | **Done (slices 4, 5a)** | Pass/fail/NA, numeric min/max tolerances, `[photo]` steps need photo proof, follow-up ticket on failure. |
| FR-4.3 Rapid fault intake (QR) | **Done** | Symptom codes added (slice 3). |
| FR-4.4 SLA & escalation | **Done (slice 3)** | Tier matrix, pause while pending parts, auto-assign / reassign, 3 escalation levels. |
| FR-4.5 RCA (5-Why, failure codes, CAPA) | **Done (slice 3)** | Failure mode / cause / remedy codes, 5-Why, fishbone, CAPA link. |
| FR-4.6 / 4.7 IoT telemetry & alerts | **Done (slice 7)** | REST ingest (`POST /api/v1/telemetry`, hashed gateway API keys); meter metrics feed the meter ledger; threshold rules per model or asset that breach only after N readings in a row, raise alerts or open a draft (pending-approval) ticket, and clear automatically. No predictive (ML) maintenance. |
| FR-5.1 Calibration cycles | **Done (slice 4)** | Tolerances, as-found / as-left readings, reference standards (in-house or external) with certificate checks, certificate expiry; overdue safety-critical equipment held automatically and blocked from Active. |
| FR-5.2 OOT impact | **Done (slice 4)** | OOT investigation lists calibrations done with the instrument and its period of use since the last pass; QA adds procedures / batches, decides each (repeat pulls re-calibration forward), closes with conclusion and CAPA link. |
| FR-5.3 AMC / warranty tracking | **Done (slice 6)** | Contracts, visits, 90/60/30 renewal; warranty / AMC claims with response SLA and recoveries; vendor scorecard. |

## Steps 7–8 — Spares, costing, work orders

| Req | Status | Notes |
|---|---|---|
| FR-6.1 Multi-stock-point balances | **Done (slice 2)** | Lots by batch/expiry, bins, safety/reorder/max, order suggestion, alerts. |
| FR-6.2 WO reservations & issues | **Done (slice 2)** | Reserve, FEFO issue, return-unused credit on tickets and work orders. |
| FR-6.3 Chargebacks & markup | **Done (slices 2, 5b)** | Issues charged to the asset's department with stock-point markup and MRP cap; chargeback report by department. |
| FR-6.4 Depreciation (SLM, WDV, UoP, period lock) | **Done (slice 7)** | SLM / WDV / UOP (per-category meter and lifetime units, from the meter ledger, across resets) with FY close. |
| FR-6.5 TCO roll-up | **Done (slice 5b)** | Capitalised cost + PM/CM labour + spares + external service + AMC share − salvage, per asset and per category. |
| FR-7.1 WO lifecycle | **Done (slice 3)** | Full FRS sequence with role-gated steps; emergency path. |
| FR-7.2 Offline mobile | Gap | FRS Phase 2. |
| FR-7.3 Digital sign-offs | **Done (slice 3)** | Technician, QA, custodian and supervisor sign-offs with time and device. |

## Step 10 — KPIs

MTBF, MTTR, PM compliance %, Calibration overdue %, spare stockout rate and asset TCO: **Done (slice 5b)**, in the
"Maintenance KPIs" report (and Calibration overdue % on the calibration register). OEE: Gap (needs production /
telemetry integration).

## Step 9 — Integrations & NFRs

ERP / DMS / SSO integrations: Gap (FRS Phase 2). Append-only audit with who/what/when/before-after/IP: Done.
TLS (Caddy), backups: Done. AES-256 at rest: depends on disk encryption on the server.

## Build order

1. Slice 1 — GRN onboarding, CWIP, commissioning (FR-2.1–2.3). **Done.**
2. Slice 2 — Spare parts: stock points, balances, reservations and issue against tickets / WOs (FR-6.1, 6.2). **Done.**
3. Slice 3 — WO lifecycle with approvals, QA verification and sign-offs (FR-7.1, 7.3); SLA timers & escalation (FR-4.4). **Done.**
4. Slice 4 — Calibration/QA role, block-on-overdue calibration, OOT impact (FR-5.1, 5.2). **Done.**
5. Slice 5 — Meter-based PM, numeric tolerances (FR-4.1, 4.2); parent-child / BOM (FR-1.3); TCO (FR-6.5); KPIs. **Done.**
6. Slice 6 — Swaps (FR-3.2), claims and vendor scorecard (FR-5.3), Idle / Standby. **Done.**
7. Slice 7 — Telemetry ingest and threshold rules (FR-4.6/4.7), Units-of-Production depreciation (FR-6.4). **Done.**
8. Not built: offline mobile app (FR-7.2), live ERP / SSO connectors, capex / opex requests, OEE, predictive (ML) maintenance.
