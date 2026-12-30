# Fleet Agents

[![ci](https://github.com/vivekselva91/Fleet-Agents/actions/workflows/ci.yml/badge.svg)](https://github.com/vivekselva91/Fleet-Agents/actions/workflows/ci.yml)

**Cloud-to-vehicle coordination for autonomous fleets.** A multi-agent engine that decides, every two minutes and for every vehicle, whether to reroute around traffic, divert to a charger, message the rider, or hand control to a remote operator and records why.

Pure Python, no dependencies, deterministic and replayable. `python -m fleetagents.cli simulate` runs a full evening-peak scenario in under a second.

---

## The problem

A robotaxi fleet gets conflicting advice constantly. Traffic says take the detour. Energy says you won't make it without a charge stop. The rider paid for the fast option and didn't sign up for either. Safety says a human should look at this one.

Something has to arbitrate, in real time, per vehicle, and afterwards you have to be able to explain what it decided and why. That arbitration layer is what this repo is.

## How it works

Four specialist agents observe the vehicle and return **proposals**. They never mutate state. The orchestrator applies guardrails, arbitrates, and executes exactly one action. Every step lands in a JSONL trace.

```mermaid
flowchart LR
    subgraph Feeds
        T[Traffic & incidents]
        W[Weather]
        C[Charger network]
        R[Rider intent]
    end

    subgraph Tools["Tool layer — permissioned, audited"]
        TL[get_traffic · get_weather · estimate_route<br/>find_chargers · reserve_charger<br/>notify_passenger · page_remote_operator]
    end

    subgraph Agents
        RA[Route agent]
        EA[Energy agent]
        IA[Intent agent]
        AA[Assist agent]
    end

    Feeds --> TL --> Agents
    Agents -->|proposals| G[Guardrails]
    G -->|survivors| ARB[Arbitration]
    ARB -->|one action| EX[Execute]
    EX --> V[(Vehicle)]
    ARB --> TR[(JSONL trace)]
    G --> TR
```

| Agent | Charter | Can call |
|---|---|---|
| **Route** | Keep the vehicle on the fastest safe corridor. Scans ahead along the path, not just around the vehicle. | traffic, weather, route estimates |
| **Energy** | Never arrive below reserve. Book the cheapest stop that holds that. | weather, chargers, reservations |
| **Intent** | Speak for the rider: detour tolerance, comfort, being told first. | weather, passenger messaging |
| **Assist** | Escalate early and cheaply. A handoff costs less than a stuck vehicle. | traffic, weather, teleop paging |

### Arbitration

```
hard constraints first        energy below reserve, severe blockage → wins outright
then highest utility × confidence
agent wanted to act, too unsure → a remote operator decides
nothing useful to do            → no action, vehicle continues
```

Guardrails run *before* arbitration and veto with a written reason: confidence below the floor, reroute limit reached, a delay (detour plus charging time) beyond the rider's tolerance, a reroute while a charger stall is reserved, or an action still inside its cooldown. Vetoes are recorded, not silently dropped: a decision you can't audit is a decision you can't ship.

```mermaid
sequenceDiagram
    participant O as Orchestrator
    participant R as Route agent
    participant E as Energy agent
    participant I as Intent agent
    participant P as Policy

    O->>R: observe(AV-04)
    R-->>O: REROUTE, saves 4.2 min, conf 0.71
    O->>E: observe(AV-04)
    E-->>O: CHARGE_STOP, arrives at 11% SoC, HARD
    O->>I: observe(AV-04)
    I-->>O: detour budget 4.0 min (intent: fastest)
    O->>P: guardrails(proposals)
    P-->>O: both survive
    O->>O: hard constraint wins
    O-->>E: reserve_charger(CHG-DEPOT)
```

## Quickstart

```bash
git clone https://github.com/vivekselva91/Fleet-Agents.git
cd Fleet-Agents
PYTHONPATH=src python -m fleetagents.cli simulate --vehicles 10 --minutes 90 --explain
```

No install, no dependencies, Python 3.9+. Or `pip install -e .` and use the `fleetagents` command.

```
  [16:02] AV-07: charge_stop on the energy agent's call (utility 5.0, confidence 0.92).
          Projected arrival 21% SoC. Stop at CHG-DOWNTOWN (250 kW): +1.6 min detour, 13 min plugged in.
  [16:02] AV-09: holding course. Policy vetoed charge_stop: charge delay 26.4 min exceeds
          rider budget 4.0 min.
  [16:24] AV-07: reroute on the route agent's call (utility 2.3, confidence 0.68).
          Detour saves 2.3 min around collision blocking two lanes.

KPIs
  trips              10
  completed          10
  stranded           0
  below_reserve      0
  on_time_pct        80.0
  reroutes           1
  charge_stops       1
  handoffs           1
```

(Shortened: a few of the lines from the command above.)

Useful flags: `--seed` for reproducibility, `--trace traces/run.jsonl` to write the audit log, `--min-confidence` to tighten or loosen the escalation threshold, `--json` to print KPIs as JSON and nothing else.

## Which agents earn their keep?

`PYTHONPATH=src python examples/compare_policies.py` runs 100 seeded scenarios of 10 vehicles with
different agents switched on. Mean per run, with the 95% interval:

| Agents | On-time % | Avg trip (min) | **Ended below reserve** | Charge stops | Handoffs |
|---|---|---|---|---|---|
| none | 88.0 ±2.2 | 22.5 | 0.64 ±0.16 | 0 | 0 |
| route only | 88.5 ±2.0 | 22.5 | 0.64 ±0.16 | 0 | 0 |
| energy only | 58.0 ±3.5 | 30.2 | **0** | 3.4 | 0 |
| energy + intent | 80.9 ±2.9 | 24.3 | **0** | 0.8 | 0 |
| all four | 81.2 ±2.8 | 24.9 | **0** | 0.8 | 0.95 |

What this shows, in this simulation:

- **Energy does its job.** No vehicle ends below the 15% reserve, against 0.64 per run without it.
- **Intent makes that affordable.** Knowing what each rider will tolerate removes most optional
  charge stops and wins back about 23 points of on-time performance.
- **Route and assist show no measurable benefit here.** Reroutes are rare (0.13 per run), and a
  simulated operator only adds waiting time. The simulation has no road closures that a vehicle
  cannot drive through, so it cannot show what an operator is worth.

No configuration ran a battery empty: "below reserve" is a broken safety margin, not a breakdown.
Vehicles also finish with less charge when optional stops are skipped, which this comparison does
not price.

## Design notes

**Proposals, not mutations.** Agents return intent; only the orchestrator writes. The diff between what was proposed and what was applied is the audit trail.

**Permissioned tools.** Each tool declares which agents may call it — the route agent physically cannot reserve a charger. Every call is logged with arguments and outcome, including refused ones. Swapping the simulated feeds for real APIs means rewriting `tools.py` and nothing else.

**Confidence as an escalation signal.** Agents lower their own confidence when the picture is messy — a severe incident compounded by a storm. If the only useful action is below the policy floor, a remote operator decides. With the default floor of 0.45 the built-in route agent never gets that unsure, so this starts to matter when you raise `--min-confidence`. The assist agent escalates separately, for blocked, slow or very late vehicles.

**Cooldowns.** Without them an agent re-decides the same condition every tick and the rider gets six identical texts. Each action carries a per-vehicle cooldown.

**Determinism.** Same seed, same trace file, byte for byte. Tests assert it. You can diff two traces and see exactly which decision diverged.

**LLM optional, never load-bearing.** `llm.py` will have a model write the operator-facing narrative if `FLEET_LLM=anthropic` and a key are set. Control flow never depends on it. The model explains; the policy decides.

## Layout

```
src/fleetagents/
  domain.py        vehicles, trips, rider intent, geography
  world.py         seeded simulation: traffic, weather fronts, incidents, chargers
  tools.py         permissioned, audited tool layer — the seam to real APIs
  agents/          route, energy, intent, assist
  orchestrator.py  guardrails, arbitration, execution
  telemetry.py     JSONL traces
  llm.py           optional narration
  cli.py           simulate
tests/             31 tests, stdlib unittest, no deps
examples/          agent comparison, storm scenario
docs/              architecture notes
```

## Extending it

Adding an agent is one file: subclass `Agent`, declare a name, return proposals. Add the name to the `allowed_agents` list of any tool it needs, and pass the agent to `Orchestrator(agents=[...])`.

```python
class CurbAgent(Agent):
    name = "curb"
    charter = "Find a legal, reachable place to actually stop."

    def propose(self, vehicle, context):
        traffic = self.call("get_traffic", point=vehicle.position)
        if traffic.data["congestion"] > 0.8:
            return [Proposal(self.name, Action.HOLD,
                             "No safe curb space in this block.",
                             utility=3.0, confidence=0.7)]
        return []
```

Obvious next steps: real road graph instead of straight-line sampling, multi-vehicle assignment and pooling, charger contention across the whole fleet rather than first-come, and replaying a trace into a dashboard.

## Tests

```bash
PYTHONPATH=src python -m unittest discover -s tests -t .
```

Covers determinism, tool permissions, the energy reserve floor, rider detour budgets, hard-constraint precedence, veto reasons, the handoff path, and rules checked on every tick of 60 full-fleet runs: stalls held match stalls reserved, vehicles charge only at chargers, and none ends below reserve.

## License

MIT
