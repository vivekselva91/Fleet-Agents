"""Which agents earn their keep?

Runs the same seeded scenarios with different agents switched on and prints the averages with a
95% confidence interval, so a difference smaller than the noise is not mistaken for a result.

Run with:  PYTHONPATH=src python examples/compare_policies.py
"""

from __future__ import annotations

import math
import statistics
from typing import Dict, List

from fleetagents import Orchestrator, ToolRegistry, build_scenario, kpis
from fleetagents.agents import AssistAgent, EnergyAgent, IntentAgent, RouteAgent
from fleetagents.domain import TripState

SEEDS = range(1000, 1100)
MINUTES, TICK, VEHICLES = 120.0, 2.0, 10

CONFIGS = {
    "no agents": [],
    "route only": [RouteAgent],
    "energy only": [EnergyAgent],
    "energy + intent": [EnergyAgent, IntentAgent],
    "no assist": [RouteAgent, EnergyAgent, IntentAgent],
    "all four": [RouteAgent, EnergyAgent, IntentAgent, AssistAgent],
}
COLUMNS = ["on_time_pct", "avg_minutes", "below_reserve", "stranded", "reroutes",
           "charge_stops", "handoffs"]


def run(agent_types: List[type], seed: int) -> Dict[str, float]:
    scenario = build_scenario(n_vehicles=VEHICLES, seed=seed, low_battery_share=0.4)
    tools = ToolRegistry(scenario.world)
    agents = [kind(tools, scenario.world) for kind in agent_types]
    orch = Orchestrator(scenario.world, tools=tools, agents=agents)
    for _ in range(int(MINUTES / TICK)):
        active = [v for v in scenario.vehicles
                  if v.trip and v.trip.state is not TripState.COMPLETED]
        if not active:
            break
        orch.step(active, minutes=TICK)
    return kpis(scenario.vehicles, orch.stats)


def main() -> None:
    print(f"{VEHICLES} vehicles, {len(SEEDS)} seeds, mean and 95% interval per run\n")
    print(f"{'agents':<16}" + "".join(f"{c:>15}" for c in COLUMNS))
    for name, kinds in CONFIGS.items():
        runs = [run(kinds, seed) for seed in SEEDS]
        cells = []
        for c in COLUMNS:
            values = [float(r[c]) for r in runs]
            half = 1.96 * statistics.stdev(values) / math.sqrt(len(values))
            cells.append(f"{statistics.mean(values):.2f} ±{half:.2f}")
        print(f"{name:<16}" + "".join(f"{c:>15}" for c in cells))
    print("\nbelow_reserve: ended under 15% charge. stranded: battery empty on the road.")


if __name__ == "__main__":
    main()
