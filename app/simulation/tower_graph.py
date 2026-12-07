"""Tower-only runway connector geometry, isolated from the airport taxi graph."""
from __future__ import annotations

import json
import math
from pathlib import Path


def build_tower_graph(airport_path: str | Path, semantics_path: str | Path) -> dict:
    """Return Tower visualization connectors backed by verified source geometry.

    Edges preserve full source polylines. Missing/ambiguous geometry is reported
    as disabled; no connector coordinates are synthesized.
    """
    airport = json.loads(Path(airport_path).read_text(encoding="utf-8"))
    semantics = json.loads(Path(semantics_path).read_text(encoding="utf-8"))
    nodes: dict[str, dict] = {}
    edges = []
    by_name: dict[str, list[list[list[float]]]] = {}
    for taxiway in airport.get("taxiways", []):
        coords = taxiway.get("geometry", [])
        name = taxiway.get("name")
        if name and len(coords) >= 2:
            by_name.setdefault(name.upper(), []).append(coords)

    def node(node_id: str, coord: list[float] | None, kind: str):
        nodes[node_id] = {"id": node_id, "lon": coord[0] if coord else None,
                          "lat": coord[1] if coord else None, "kind": kind,
                          "enabled": coord is not None}

    # Tower connector node pairs refer to node IDs in AirportGraphBuilder's
    # deterministic source graph. Keep this graph read-only and copy geometry
    # into Tower's own operational graph.
    from app.airport.graph.builder import AirportGraphBuilder
    source_graph = AirportGraphBuilder(airport_path).build()

    def source_polyline(start_id: int, end_id: int, names: set[str], reverse=False):
        """Return the exact polyline section bracketed by verified source IDs."""
        start = source_graph.nodes.get(start_id)
        end = source_graph.nodes.get(end_id)
        if not start or not end:
            return None
        a = [start.longitude, start.latitude]
        b = [end.longitude, end.latitude]
        matches = []
        tolerance_sq = 3e-8 if names else 1e-12
        for taxiway in airport.get("taxiways", []):
            name = str(taxiway.get("name") or "").upper()
            if names and name not in names:
                continue
            coords = taxiway.get("geometry", [])
            if len(coords) < 2:
                continue
            near_a = min(range(len(coords)), key=lambda k:
                         (coords[k][0] - a[0]) ** 2 + (coords[k][1] - a[1]) ** 2)
            near_b = min(range(len(coords)), key=lambda k:
                         (coords[k][0] - b[0]) ** 2 + (coords[k][1] - b[1]) ** 2)
            da = (coords[near_a][0] - a[0]) ** 2 + (coords[near_a][1] - a[1]) ** 2
            db = (coords[near_b][0] - b[0]) ** 2 + (coords[near_b][1] - b[1]) ** 2
            if da < tolerance_sq and db < tolerance_sq:
                matches.append(coords[min(near_a, near_b):max(near_a, near_b) + 1])
        if not matches:
            return None
        # Where the same node appears in a neighboring segment, prefer the
        # longest source span bounded by the exact verified node coordinates.
        if names:
            # N1 segment 146 contains node 910's graph-equivalent coordinate;
            # its endpoint differs only by source graph rounding.
            result = min(matches, key=lambda coords: sum(
                (coords[i][0] - a[0]) ** 2 + (coords[i][1] - a[1]) ** 2
                for i in (0, -1)))
        else:
            result = max(matches, key=len)
        if reverse:
            result = list(reversed(result))
        return result

    def source_node_chain(start_id: int, end_id: int, taxiway_name: str):
        """Use ordered source graph edges to preserve a verified taxiway chain."""
        from collections import deque
        queue = deque([start_id])
        parent = {start_id: None}
        while queue and end_id not in parent:
            current = queue.popleft()
            for edge in source_graph.edges.values():
                if edge.name != taxiway_name or edge.start != current:
                    continue
                if edge.end not in parent:
                    parent[edge.end] = current
                    queue.append(edge.end)
        if end_id not in parent:
            return None
        ids = [end_id]
        while ids[-1] != start_id:
            ids.append(parent[ids[-1]])
        ids.reverse()
        return [[source_graph.nodes[i].longitude, source_graph.nodes[i].latitude]
                for i in ids]

    # Arrival RWY27_23FT is a separate operational reference. The published
    # source location is supplied here; it must not alias departure RWY27.
    runway_segments = [r.get("geometry", []) for r in airport.get("runways", [])
                       if "27" in str(r.get("ref", "")).split("/") and r.get("geometry")]
    threshold = next((segment[-1] if segment else None
                      for segment in runway_segments if segment), None)
    runway_adjacency = {}
    runway_coords = {}
    for segment in runway_segments:
        for coord in segment:
            key = (round(coord[0], 7), round(coord[1], 7))
            runway_coords[key] = coord
            runway_adjacency.setdefault(key, [])
        for first, second in zip(segment, segment[1:]):
            a = (round(first[0], 7), round(first[1], 7))
            b = (round(second[0], 7), round(second[1], 7))
            runway_adjacency[a].append(b)
            runway_adjacency[b].append(a)

    def runway_chain(start_coord, end_coord):
        """Find a source-geometry path between exact runway vertex coordinates."""
        from collections import deque
        start = (round(start_coord[0], 7), round(start_coord[1], 7))
        end = (round(end_coord[0], 7), round(end_coord[1], 7))
        if start not in runway_adjacency or end not in runway_adjacency:
            return None
        queue = deque([start])
        parent = {start: None}
        while queue and end not in parent:
            current = queue.popleft()
            for neighbor in runway_adjacency[current]:
                if neighbor not in parent:
                    parent[neighbor] = current
                    queue.append(neighbor)
        if end not in parent:
            return None
        keys = [end]
        while keys[-1] != start:
            keys.append(parent[keys[-1]])
        return [runway_coords[key] for key in reversed(keys)]

    source_910, source_0 = source_graph.nodes.get(910), source_graph.nodes.get(0)
    runway_path = (runway_chain([source_910.longitude, source_910.latitude],
                                [source_0.longitude, source_0.latitude])
                   if source_910 and source_0 else None)
    arrival_connector = (runway_chain([source_0.longitude, source_0.latitude], threshold)
                         if source_0 and threshold else None)
    departure_rwy27 = [72.8679, 19.0887]
    arrival_rwy27 = threshold
    node("RWY27", departure_rwy27, "departure_route_handoff_fix")
    node("RWY27_23FT", arrival_rwy27, "arrival_runway_reference")

    runway_nodes = []
    if runway_path:
        # Include every source runway vertex in the Tower graph. Edges follow
        # source order, with stable IDs, and share verified end coordinates.
        source_ids_by_coord = {(round(item.longitude, 7), round(item.latitude, 7)): item.id
                               for item in source_graph.nodes.values()}
        for index, coord in enumerate(runway_path):
            source_id = source_ids_by_coord.get((round(coord[0], 7), round(coord[1], 7)))
            runway_id = str(source_id) if source_id is not None else f"RWY27_{index}"
            kind = "departure_runway_entry" if index == 0 else (
                "physical_runway_end" if index == len(runway_path) - 1 else "runway_centerline")
            node(str(runway_id), coord, kind)
            runway_nodes.append((str(runway_id), coord))
        for index, ((start_id, start), (end_id, end)) in enumerate(
                zip(runway_nodes, runway_nodes[1:])):
            edges.append({"id": f"RWY27_CENTERLINE_{index}", "start": start_id,
                          "end": end_id, "geometry": [start, end],
                          "source_nodes": [start_id, end_id], "enabled": True,
                          "edge_type": "runway_centerline"})

    exit_specs = {"N7": "midpoint", "N8": "endpoint", "N9": "endpoint", "N10": "endpoint"}
    legacy_edges = {item.get("name"): item.get("edges")
                    for item in semantics.get("taxiways", [])
                    if item.get("name") in exit_specs}
    arrival_pairs = {"N7": (314, 309, True), "N8": (580, 573, True),
                     "N9": (363, 356, True), "N10": (0, 6, False)}
    for name, completion in exit_specs.items():
        start_id, end_id, reverse = arrival_pairs[name]
        source_path = source_polyline(start_id, end_id, set())
        runway_side = None
        if source_path and runway_nodes:
            ends = (source_graph.nodes.get(start_id), source_graph.nodes.get(end_id))
            runway_side = min((item for item in ends if item is not None), key=lambda item: min(
                _distance_nm((item.latitude, item.longitude), (coord[1], coord[0]))
                for _, coord in runway_nodes))
        if source_path and runway_side:
            runway_side_position = (runway_side.latitude, runway_side.longitude)
            first_distance = _distance_nm(runway_side_position,
                                          (source_path[0][1], source_path[0][0]))
            last_distance = _distance_nm(runway_side_position,
                                         (source_path[-1][1], source_path[-1][0]))
            if last_distance < first_distance:
                source_path = list(reversed(source_path))
        completion_index = (len(source_path) // 2 if completion == "midpoint"
                            else len(source_path) - 1) if source_path else -1
        branch_to_exit = source_path[:completion_index + 1] if source_path else []
        finish = branch_to_exit[-1] if branch_to_exit else None
        node(name, finish, "arrival_exit_completion")
        runway_side_coord = ([runway_side.longitude, runway_side.latitude]
                             if runway_side else None)
        runway_join_index = (min(range(len(runway_nodes)), key=lambda i:
                                 (runway_nodes[i][1][0] - runway_side_coord[0]) ** 2
                                 + (runway_nodes[i][1][1] - runway_side_coord[1]) ** 2)
                             if runway_nodes and runway_side_coord else None)
        runway_join = (runway_nodes[runway_join_index][1]
                       if runway_join_index is not None else None)
        enabled = bool(source_path and finish and runway_join)
        reason = None
        if not source_path:
            reason = (f"VABB named geometry for {name} is missing or ambiguous; "
                      f"legacy semantic edge references {legacy_edges.get(name)!r} "
                      "do not map to current airport geometry")
        elif not arrival_rwy27:
            reason = "RWY 27 runway geometry is missing"
        branch_geometry = list(branch_to_exit)
        if enabled and branch_geometry[0] != runway_join:
            branch_geometry.insert(0, runway_join)
        exit_source_node = (min(source_graph.nodes.values(), key=lambda item:
            _distance_nm((item.latitude, item.longitude), (finish[1], finish[0]))).id
            if enabled else None)
        if exit_source_node is not None:
            exit_point = source_graph.nodes[exit_source_node]
            node(str(exit_source_node), [exit_point.longitude, exit_point.latitude],
                 "arrival_exit_taxi_node")
        edges.append({"id": f"RWY27_EXIT_TO_{name}",
                      "start": str(runway_side.id) if runway_side else "RWY27_23FT",
                      "end": str(exit_source_node) if enabled else name,
                      "geometry": branch_geometry if enabled else [],
                      "source_nodes": [start_id, end_id], "source_reversed": reverse,
                      "enabled": enabled, "reason": reason,
                      "completion": completion,
                      "exit_name": name,
                      "runway_join_node": runway_nodes[runway_join_index][0]
                      if runway_join_index is not None else None,
                      "exit_source_node": exit_source_node})

    if arrival_connector and len(arrival_connector) > 1:
        edges.append({"id": "RWY27_ARRIVAL_THRESHOLD_CONNECTOR", "start": "0",
                      "end": "RWY27_23FT", "geometry": arrival_connector,
                      "source_nodes": [0, "RWY27_23FT"], "enabled": True,
                      "edge_type": "arrival_threshold_reference"})

    h10 = next((h for h in airport.get("holding_positions", [])
                if str(h.get("name", "")).upper() == "H10" and h.get("position")), None)
    departure_pair = (129, 910)
    source_start = source_graph.nodes.get(departure_pair[0])
    source_finish = source_graph.nodes.get(departure_pair[1])
    dep_path = source_node_chain(*departure_pair, "N1")
    endpoint = ([source_start.longitude, source_start.latitude] if source_start else None)
    node("N1", endpoint, "departure_n1_connector")
    end_coord = ([source_finish.longitude, source_finish.latitude] if source_finish else None)
    node("N1_910", end_coord, "departure_n1_connector_end")
    dep_ok = bool(dep_path and endpoint and end_coord)
    edges.append({"id": "N1_TO_910", "start": "N1", "end": "N1_910",
                  "geometry": dep_path if dep_ok else [], "source_nodes": list(departure_pair),
                  "enabled": dep_ok,
                  "reason": None if dep_ok else "Verified N1 source geometry is unavailable"})
    # Keep the route fix represented, but fail closed because the source graph
    # has no verified operational segment from node 910 to this published fix.
    edges.append({"id": "N1_910_TO_RWY27", "start": "N1_910", "end": "RWY27",
                  "geometry": [], "source_nodes": [910, "RWY27"], "enabled": False,
                  "reason": "No verified operational geometry connects source node 910 to RWY27"})
    # H10 is exposed as a reference point for context, not connected unless the
    # specific N1 segment from it is explicitly verified.
    node("H10", h10["position"] if h10 else None, "departure_holding_reference")
    return {"nodes": list(nodes.values()), "edges": edges,
            "runway_centerline": [item[0] for item in runway_nodes],
            "runway_length_nm": sum(
                _distance_nm((a[1][1], a[1][0]), (b[1][1], b[1][0]))
                for a, b in zip(runway_nodes, runway_nodes[1:])),
            "runway_references": ["RWY27_23FT", "RWY27"],
            "source_semantics": sorted({e.get("name") for e in semantics.get("taxiways", [])
                                         if isinstance(e.get("name"), str)})}


def _distance_nm(first, second):
    lat1, lon1 = map(math.radians, first)
    lat2, lon2 = map(math.radians, second)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    hav = (math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2)
           * math.sin(dlon / 2) ** 2)
    return 3440.065 * 2 * math.asin(math.sqrt(min(1.0, hav)))
