"""Rules the simulation must keep, checked on hand-built cases and across whole runs."""

import contextlib
import io
import json
import os
import tempfile
import unittest

from fleetagents import (
    Orchestrator,
    Point,
    Policy,
    ToolRegistry,
    Trip,
    Vehicle,
    World,
    build_scenario,
)
from fleetagents.agents import Action, Agent, EnergyAgent, IntentAgent, Proposal
from fleetagents.cli import main
from fleetagents.domain import Intent, TripState, VehicleState
from fleetagents.telemetry import Trace


def car(soc=0.8, at=Point(5, 5), to=Point(20, 20), intent=Intent.CHEAPEST):
    trip = Trip("T-1", at, to, intent, promised_minutes=30.0, state=TripState.ENROUTE)
    return Vehicle("AV-1", at, soc, state=VehicleState.ENROUTE, trip=trip)


def scripted(*proposals):
    """An agent that offers the given proposals every tick."""

    class Scripted(Agent):
        name = "scripted"

        def propose(self, vehicle, context):
            return list(proposals)

    return Scripted


def orchestrator(*agent_types, **kw):
    world = World(seed=1)
    tools = ToolRegistry(world)
    return Orchestrator(world, tools=tools, agents=[a(tools, world) for a in agent_types], **kw)


def charge_at(charger, **payload):
    return Proposal("energy", Action.CHARGE_STOP, "low", 12.0, 0.92, hard_constraint=True,
                    payload={"charger_id": charger.id, "waypoint": charger.location, **payload})


REROUTE = Proposal("route", Action.REROUTE, "jam", 9.0, 0.9,
                   payload={"waypoint": Point(9, 6), "gain_min": 3.0})
HANDOFF = Proposal("assist", Action.HANDOFF, "blocked", 8.0, 0.9,
                   payload={"severity": "high", "reason": "blocked"})


class BatteryTests(unittest.TestCase):
    def test_an_empty_battery_stops_the_vehicle(self):
        orch, v = orchestrator(), car(soc=0.005)
        for _ in range(30):
            orch.step([v])
        self.assertIs(v.state, VehicleState.STRANDED)
        self.assertIsNot(v.trip.state, TripState.COMPLETED)
        self.assertLess(v.position.distance_to(v.trip.origin), 3.0)
        self.assertTrue(orch.trace.of_kind("stranded"))

    def test_a_charger_out_of_reach_is_not_chosen(self):
        world = World(seed=1)
        agent = EnergyAgent(ToolRegistry(world), world)
        proposals = agent.propose(car(soc=0.031, at=Point(23, 23), to=Point(1, 1)), {})
        self.assertEqual([p.action for p in proposals], [Action.HANDOFF])


class ChargeStopTests(unittest.TestCase):
    def reserve(self, orch, v):
        charger = orch.world.charger("CHG-DEPOT")
        self.assertTrue(orch._execute(v, charge_at(charger)))
        return charger

    def test_a_reroute_cannot_replace_a_reserved_charge_stop(self):
        orch, v = orchestrator(scripted(REROUTE)), car()
        charger = self.reserve(orch, v)
        decision = orch.step([v])[0]
        self.assertIsNone(decision.chosen)
        self.assertIn("reserved stall", decision.vetoed[0]["reason"])
        self.assertEqual(v.waypoints, [charger.location])

    def test_a_handoff_keeps_the_reserved_charge_stop(self):
        orch, v = orchestrator(), car(soc=0.3)
        charger = self.reserve(orch, v)
        orch._execute(v, HANDOFF)
        for _ in range(60):
            orch.step([v])
        self.assertGreater(v.soc, 0.5)
        self.assertIsNone(v.charger_id)
        self.assertEqual(charger.reserved, 0)

    def test_a_failed_reservation_does_not_start_a_cooldown(self):
        orch = orchestrator()
        full = orch.world.charger("CHG-DEPOT")
        full.reserved = full.stalls
        agent = scripted(charge_at(full))(orch.tools, orch.world)
        orch.agents, v = [agent], car(soc=0.2)
        self.assertEqual(orch.step([v])[0].note, "charge_stop failed")
        full.reserved = 0
        orch.step([v])
        self.assertEqual(v.charger_id, full.id)

    def test_time_plugged_in_counts_against_the_rider_budget(self):
        orch, v = orchestrator(IntentAgent), car(intent=Intent.FASTEST)
        stop = charge_at(orch.world.chargers[0], detour_min=1.0, charge_min=9.0)
        stop.hard_constraint = False
        budget = orch.agents[0].propose(v, {})
        kept, vetoed = orch._guardrails(v, [*budget, stop])
        self.assertNotIn(stop, kept)
        self.assertIn("charge delay 10.0 min", vetoed[0]["reason"])


class OperatorTests(unittest.TestCase):
    def test_the_rider_waits_while_the_operator_decides(self):
        orch, v = orchestrator(), car()
        normal = Proposal("assist", Action.HANDOFF, "late", 4.0, 0.9)
        orch._execute(v, normal)      # a normal ticket queues for 5 minutes
        orch.step([v])
        self.assertIs(v.state, VehicleState.AWAITING_OPERATOR)
        orch.step([v])
        orch.step([v])
        self.assertIs(v.state, VehicleState.ENROUTE)
        self.assertEqual(v.trip.elapsed_minutes, 6.0)
        self.assertEqual(v.position, v.trip.origin)

    def test_low_confidence_reaches_a_human_once(self):
        unsure = Proposal("route", Action.REROUTE, "messy", 9.0, 0.3, payload=REROUTE.payload)
        orch, v = orchestrator(scripted(unsure)), car()
        self.assertIs(orch.step([v])[0].chosen.action, Action.HANDOFF)
        for _ in range(5):
            orch.step([v])
        self.assertEqual(orch.stats["handoffs"], 1)

    def test_raising_the_confidence_floor_sends_more_to_humans(self):
        def handoffs(floor):
            total = 0
            for seed in range(60):
                sc = build_scenario(n_vehicles=8, seed=seed)
                orch = Orchestrator(sc.world, policy=Policy(min_confidence=floor))
                for _ in range(20):
                    orch.step(sc.vehicles)
                total += orch.stats["handoffs"]
            return total

        self.assertGreater(handoffs(0.88), handoffs(0.45))


class HoldTests(unittest.TestCase):
    def test_hold_from_the_readme_example_keeps_the_vehicle_still(self):
        orch, v = orchestrator(scripted(Proposal("curb", Action.HOLD, "no curb", 3.0, 0.7))), car()
        orch.step([v])
        self.assertEqual(v.position, v.trip.origin)
        self.assertEqual(v.trip.elapsed_minutes, 2.0)
        orch.agents = []
        orch.step([v])
        self.assertNotEqual(v.position, v.trip.origin)


class WholeRunTests(unittest.TestCase):
    def test_rules_hold_on_every_tick(self):
        for seed in range(60):
            sc = build_scenario(n_vehicles=10, seed=seed, low_battery_share=0.5)
            orch = Orchestrator(sc.world)
            for _ in range(60):
                orch.step([v for v in sc.vehicles if v.trip.state is not TripState.COMPLETED])
                for c in sc.world.chargers:
                    holders = sum(v.charger_id == c.id for v in sc.vehicles)
                    self.assertEqual(c.reserved, holders)
                for v in sc.vehicles:
                    if v.state is VehicleState.CHARGING:
                        charger = sc.world.charger(v.charger_id)
                        self.assertLess(v.position.distance_to(charger.location), 0.3)
            self.assertTrue(all(v.soc >= 0.15 for v in sc.vehicles))


class TraceTests(unittest.TestCase):
    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["simulate", *args]), 0)
        return out.getvalue()

    def test_the_same_seed_writes_the_same_file_even_twice_to_one_path(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "t.jsonl")
            contents = []
            for _ in range(2):
                self.run_cli("--trace", path)
                with open(path, encoding="utf-8") as fh:
                    contents.append(fh.read())
        self.assertEqual(*contents)
        kinds = {json.loads(line)["kind"] for line in contents[0].splitlines()}
        self.assertEqual(kinds, {"decision", "tool_call", "trip_completed"})

    def test_json_output_is_only_json(self):
        self.assertEqual(json.loads(self.run_cli("--json", "--explain"))["trips"], 8)

    def test_refused_tool_calls_are_audited(self):
        tools = ToolRegistry(World())
        tools.call("route", "reserve_charger", charger_id="CHG-DEPOT", vehicle_id="AV-1")
        tools.call("route", "no_such_tool")
        self.assertEqual([c["ok"] for c in tools.calls], [False, False])

    def test_bad_options_are_refused(self):
        for args in (["--tick", "0"], ["--vehicles", "0"], ["--low-battery", "3"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                main(["simulate", *args])

    def test_events_can_be_kept_in_memory(self):
        self.assertEqual(Trace().events, [])


if __name__ == "__main__":
    unittest.main()
