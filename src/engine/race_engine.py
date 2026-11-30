"""src/engine/race_engine.py — Core Racing Simulation Engine (Section 4).
Orchestrates vehicle physics, checkpoint tracking, pit stops, dynamic event queue,
and race results generation.
"""

from __future__ import annotations
from typing import Dict, List, Optional, Tuple
from src.core.graph import Graph
from src.models.circuit import Circuit
from src.models.vehicle import Vehicle, VehicleState, AIStrategy
from src.models.vertex import VertexType
from src.models.event import RaceEvent, EventType
from src.models.leaderboard import RaceResult, ChampionshipEntry
from src.engine.event_engine import EventEngine
from src.engine.route_planner import RoutePlanner
from src.engine.ai_controller import AIController


class RaceEngine:
    """Complete simulation manager for the Smart Racing Championship."""

    def __init__(self, circuit: Circuit, total_laps: int = 2):
        self.circuit = circuit
        self.graph = circuit.graph
        self.total_laps = total_laps
        self.current_time: float = 0.0
        self.is_running: bool = False
        self.is_finished: bool = False

        self.route_planner = RoutePlanner(self.graph)
        self.event_engine = EventEngine(self.graph)
        self.event_engine.load_events(circuit.scheduled_events)

        # Competitors: 1 Human + 3 AI opponents
        self.vehicles: List[Vehicle] = self._create_racers()
        self.ai_controllers: Dict[int, AIController] = {}
        for veh in self.vehicles:
            if not veh.isHuman:
                self.ai_controllers[veh.id] = AIController(veh, circuit, self.route_planner)

        # Race tracking
        self.next_finish_position: int = 1
        self.results: List[RaceResult] = []
        self.leaderboard_records: List[ChampionshipEntry] = []

    def _create_racers(self) -> List[Vehicle]:
        """Creates the 4 default competitors."""
        start_v = self.circuit.start_vertex_id
        return [
            Vehicle(
                id=1,
                name="Player (Human)",
                isHuman=True,
                strategyType=AIStrategy.HUMAN,
                color=(230, 50, 50),     # Red
                currentVertex=start_v,
                fuel=100.0,
                nitroCharges=2
            ),
            Vehicle(
                id=2,
                name="Racer 2 (Conservative)",
                isHuman=False,
                strategyType=AIStrategy.OPPONENT_1_FIXED,
                color=(50, 120, 240),    # Blue
                currentVertex=start_v,
                fuel=100.0,
                nitroCharges=1
            ),
            Vehicle(
                id=3,
                name="Racer 3 (Aggressive)",
                isHuman=False,
                strategyType=AIStrategy.OPPONENT_2_SHORTCUT,
                color=(240, 180, 20),    # Yellow
                currentVertex=start_v,
                fuel=100.0,
                nitroCharges=2
            ),
            Vehicle(
                id=4,
                name="Racer 4 (Optimal Distance)",
                isHuman=False,
                strategyType=AIStrategy.OPPONENT_3_OPTIMAL,
                color=(50, 200, 120),    # Green
                currentVertex=start_v,
                fuel=100.0,
                nitroCharges=1
            ),
        ]

    def start_race(self) -> None:
        """Starts the race."""
        self.is_running = True
        self.is_finished = False
        self.current_time = 0.0

        for veh in self.vehicles:
            veh.state = VehicleState.RACING
            veh.currentVertex = self.circuit.start_vertex_id
            veh.targetVertex = None
            veh.progress = 0.0
            veh.lap = 1
            veh.nextCheckpoint = 1
            veh.checkpoints_visited_this_lap.clear()
            veh.totalTime = 0.0
            veh.currentLapTime = 0.0
            veh.bestFastestLap = float('inf')
            veh.finishPosition = None
            veh.dnf = False

            # Assign first target vertex
            if veh.isHuman:
                veh.previousVertex = None
                veh.steer_intent = None
                out = self._get_forward_edges(veh, veh.currentVertex)
                if out:
                    target_edge = self._pick_checkpoint_edge(veh, veh.currentVertex, out)
                    veh.targetVertex = target_edge.to_vertex
                    veh.current_edge_id = target_edge.id
            else:
                ai = self.ai_controllers.get(veh.id)
                if ai:
                    tgt = ai.decide_next_target()
                    if tgt is not None:
                        e = self.graph.edge_between(veh.currentVertex, tgt)
                        if e:
                            veh.targetVertex = tgt
                            veh.current_edge_id = e.id

    def tick(self, dt: float) -> None:
        """Advances simulation by dt seconds."""
        if not self.is_running or self.is_finished:
            return

        self.current_time += dt

        # Process dynamic race events from min-heap
        self.event_engine.tick(self.current_time)

        all_done = True
        for veh in self.vehicles:
            if veh.state in (VehicleState.FINISHED, VehicleState.DNF):
                continue

            all_done = False
            active_edge = self.graph.get_edge(veh.current_edge_id) if veh.current_edge_id else None

            # Advance vehicle physics
            arrived = veh.update_physics(dt, active_edge)

            # Only call handle_vertex_arrival when vehicle physically reaches its targetVertex
            # (not when REFUELLING/WAITING timers expire — those transitions are handled below)
            if arrived and veh.currentVertex is not None and veh.targetVertex is None:
                # Arrived at a vertex (targetVertex was consumed in update_physics)
                self._handle_vertex_arrival(veh)
            elif veh.state == VehicleState.RACING and veh.targetVertex is None and veh.current_edge_id is None:
                # Vehicle is racing but has no target — assign one (post-refuel / post-wait recovery)
                self._assign_next_edge(veh)

        if (all_done or self.current_time >= 240.0) and not self.is_finished:
            self._finalize_race()

    def _handle_vertex_arrival(self, veh: Vehicle) -> None:
        """Processes logic when a vehicle reaches its targetVertex."""
        u = veh.currentVertex
        v_obj = self.graph.get_vertex(u)

        if v_obj is None:
            return

        # 1. Checkpoint Check (Invariant: in order 1..10)
        if v_obj.is_mandatory_checkpoint():
            veh.record_checkpoint(v_obj.checkpointOrder)

        # 2. Start / Finish Line Crossing Check
        if u == self.circuit.finish_vertex_id:
            if len(veh.checkpoints_visited_this_lap) >= len(self.circuit.checkpoint_ids):
                veh.complete_lap(total_checkpoints=len(self.circuit.checkpoint_ids))
                if veh.lap > self.total_laps:
                    # Vehicle has finished the race!
                    veh.state = VehicleState.FINISHED
                    veh.finishPosition = self.next_finish_position
                    self.next_finish_position += 1
                    return

        # 3. Service Vertices: Fuel Station & Nitro Pickups (only on first arrival, not post-refuel)
        if v_obj.type == VertexType.FUEL_STATION and v_obj.active and veh.targetVertex is None:
            if veh.fuel < 70.0 and veh.refuelTimer <= 0:  # Take refuel stop
                purchase = min(100.0 - veh.fuel, 40.0)
                if purchase > 0:
                    veh.fuel += purchase
                    veh.refuelTimer = 2.0  # 2.0s pit stop delay
                    veh.state = VehicleState.REFUELLING
                    return

        elif v_obj.type == VertexType.NITRO_PICKUP and v_obj.active:
            if veh.nitroCharges < 3:
                veh.nitroCharges += 1
                v_obj.active = False  # Consumed until respawned by EventEngine
                respawn_ev = RaceEvent(
                    eventId=20000 + int(self.current_time * 10) + u,
                    triggerTime=self.current_time + 20.0,
                    priority=6,
                    insertionSequence=u,
                    type=EventType.NITRO_BOOSTER,
                    targetEdgeOrVertex=u,
                    duration=0.0,
                    description=f"Nitro pickup respawned at V{u}"
                )
                self.event_engine.schedule_event(respawn_ev)

        # 4. Choose next target vertex
        chosen_edge = None
        if veh.isHuman:
            forward_edges = self._get_forward_edges(veh, u)
            if forward_edges:
                chosen_edge = self._pick_human_next_edge(veh, u, forward_edges)
            else:
                all_edges = self.graph.get_outgoing_edges(u, traversable_only=True)
                if all_edges:
                    chosen_edge = all_edges[0]
        else:
            ai = self.ai_controllers.get(veh.id)
            if ai:
                tgt = ai.decide_next_target()
                if tgt is not None:
                    e = self.graph.edge_between(u, tgt)
                    if e and e.is_traversable:
                        chosen_edge = e

        if chosen_edge is None:
            # Section 5.4: Documented recovery rule — wait for blocked road to reopen before DNF
            veh.state = VehicleState.WAITING
            veh.waitTimer = 1.0
            veh.targetVertex = None
            veh.current_edge_id = None
            return

        # Section 4.2(6): Fuel check before entering next edge.
        # If the chosen edge costs more than available fuel, attempt a detour to nearest fuel station.
        # Only DNF if truly no reachable option exists (no route to any station or finish).
        if veh.fuel < chosen_edge.effective_fuel_consumption():
            if not veh.isHuman:
                ai = self.ai_controllers.get(veh.id)
                if ai:
                    fuel_res = ai.planner.find_nearest_reachable_fuel_station(u)
                    if fuel_res is not None:
                        st_id, st_path, _ = fuel_res
                        if len(st_path) >= 2:
                            detour_e = self.graph.edge_between(u, st_path[1])
                            if detour_e and detour_e.is_traversable and veh.fuel >= detour_e.effective_fuel_consumption():
                                chosen_edge = detour_e
                                veh.targetVertex = chosen_edge.to_vertex
                                veh.current_edge_id = chosen_edge.id
                                return
            # Truly cannot move — DNF (Section 4.2 rule 6)
            veh.state = VehicleState.DNF
            veh.dnf = True
            return

        veh.targetVertex = chosen_edge.to_vertex
        veh.current_edge_id = chosen_edge.id

        # Deterministic AI Nitro usage on safe, long straight/open edges (Section 4.3 & 4.4)
        # Only activate nitro if fuel is comfortably above 70% — prevents fuel starvation
        if not veh.isHuman and veh.nitroCharges > 0 and veh.fuel > 70.0 and chosen_edge.distance >= 170 and chosen_edge.difficulty <= 3:
            if veh.strategyType in (AIStrategy.OPPONENT_2_SHORTCUT, AIStrategy.OPPONENT_3_OPTIMAL):
                veh.activate_nitro()

    def _assign_next_edge(self, veh: Vehicle) -> None:
        """Called post-refuel / post-wait to assign next edge without checkpoint/service processing."""
        u = veh.currentVertex
        chosen_edge = None
        if veh.isHuman:
            forward_edges = self._get_forward_edges(veh, u)
            if forward_edges:
                chosen_edge = self._pick_human_next_edge(veh, u, forward_edges)
            else:
                all_edges = self.graph.get_outgoing_edges(u, traversable_only=True)
                if all_edges:
                    chosen_edge = all_edges[0]
        else:
            ai = self.ai_controllers.get(veh.id)
            if ai:
                tgt = ai.decide_next_target()
                if tgt is not None:
                    e = self.graph.edge_between(u, tgt)
                    if e and e.is_traversable:
                        chosen_edge = e

        if chosen_edge is None:
            veh.state = VehicleState.WAITING
            veh.waitTimer = 1.0
            veh.targetVertex = None
            veh.current_edge_id = None
            return

        if veh.fuel < chosen_edge.effective_fuel_consumption():
            if not veh.isHuman:
                ai = self.ai_controllers.get(veh.id)
                if ai:
                    fuel_res = ai.planner.find_nearest_reachable_fuel_station(u)
                    if fuel_res is not None:
                        st_id, st_path, _ = fuel_res
                        if len(st_path) >= 2:
                            detour_e = self.graph.edge_between(u, st_path[1])
                            if detour_e and detour_e.is_traversable and veh.fuel >= detour_e.effective_fuel_consumption():
                                chosen_edge = detour_e
                                veh.targetVertex = chosen_edge.to_vertex
                                veh.current_edge_id = chosen_edge.id
                                return
            veh.state = VehicleState.DNF
            veh.dnf = True
            return

        veh.targetVertex = chosen_edge.to_vertex
        veh.current_edge_id = chosen_edge.id

    def _get_forward_edges(self, veh: Vehicle, u: int) -> List:
        """Returns outgoing edges from u, excluding the node just arrived from to prevent going backward."""
        out = self.graph.get_outgoing_edges(u, traversable_only=True)
        prev = getattr(veh, "previousVertex", None)
        if prev is not None and len(out) > 1:
            filtered = [e for e in out if e.to_vertex != prev]
            if filtered:
                return filtered
        return out

    def _pick_human_next_edge(self, veh: Vehicle, u: int, forward_edges: List) -> object:
        """Picks the next edge for the human player respecting buffered steer_intent or checkpoint path."""
        steer = getattr(veh, "steer_intent", None)
        veh.steer_intent = None

        if len(forward_edges) > 1 and steer:
            if steer == "right":
                sc = next((e for e in forward_edges if e.isShortcut), None)
                if sc:
                    return sc
                return forward_edges[-1]
            elif steer == "left":
                non_sc = [e for e in forward_edges if not e.isShortcut]
                if non_sc:
                    return non_sc[0]
                return forward_edges[0]

        return self._pick_checkpoint_edge(veh, u, forward_edges)

    def _pick_checkpoint_edge(self, veh: Vehicle, u: int, forward_edges: List) -> object:
        """Selects the forward edge that leads toward the next required checkpoint."""
        target_vid = self.circuit.finish_vertex_id
        if veh.nextCheckpoint <= len(self.circuit.checkpoint_ids):
            cp_order = veh.nextCheckpoint
            for vid in self.circuit.checkpoint_ids:
                v = self.graph.get_vertex(vid)
                if v and v.checkpointOrder == cp_order:
                    target_vid = vid
                    break

        for e in forward_edges:
            if e.to_vertex == target_vid:
                return e

        try:
            from src.models.edge import RoutingPreset
            res = self.route_planner.astar.run(u, target_vid, preset=RoutingPreset.BALANCED)
            if res.get("reachable") and len(res.get("path", [])) >= 2:
                next_vid = res["path"][1]
                for e in forward_edges:
                    if e.to_vertex == next_vid:
                        return e
        except Exception:
            pass

        non_sc = [e for e in forward_edges if not e.isShortcut]
        return non_sc[0] if non_sc else forward_edges[0]

    def _finalize_race(self) -> None:
        """Assigns points, ranks finishers, and computes official results."""
        self.is_running = False
        self.is_finished = True

        # Sort finishers: by finishPosition (DNF goes last, ordered by laps completed descending)
        ranked = sorted(
            self.vehicles,
            key=lambda v: (
                1 if v.dnf else 0,
                v.finishPosition if v.finishPosition is not None else 999,
                -v.lap,
                -len(v.checkpoints_visited_this_lap),
                v.totalTime,
                v.id
            )
        )

        self.results.clear()
        for pos, v in enumerate(ranked, start=1):
            res = RaceResult(
                raceId=1,
                racerId=v.id,
                racerName=v.name,
                finishPosition=pos if not v.dnf else 999,
                finishTime=round(v.totalTime, 2),
                fastestLap=round(v.bestFastestLap, 2) if v.bestFastestLap < float('inf') else 999.0,
                dnf=v.dnf
            )
            self.results.append(res)
