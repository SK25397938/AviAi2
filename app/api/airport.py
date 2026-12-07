from pathlib import Path
import json
import math

from fastapi import APIRouter

from app.airport.graph.builder import AirportGraphBuilder
from app.airport.semantics import AirportSemantics
from app.navigation.loader import load_arrival_routes, load_departure_routes

router = APIRouter()


def find_nan(obj, path="root"):

    if isinstance(obj, float):

        if math.isnan(obj):
            print("NaN FOUND:", path)

    elif isinstance(obj, dict):

        for k, v in obj.items():
            find_nan(v, f"{path}.{k}")

    elif isinstance(obj, list):

        for i, v in enumerate(obj):
            find_nan(v, f"{path}[{i}]")


@router.get("/airport/{icao}")
def airport(icao: str):

    path = Path(f"data/airports/{icao.upper()}.json")

    with open(path, encoding="utf-8") as f:

        data = json.load(f)

    find_nan(data)

    return data

@router.get("/airport/{icao}/approach")
def airport_approach(icao: str):

    path = Path(
        f"data/semantics/{icao.lower()}_approach.json"
    )

    with open(
        path,
        encoding="utf-8"
    ) as f:

        return json.load(f)

@router.get("/airport/{icao}/routes")
def airport_routes(icao: str):

    path = (
        Path(__file__).resolve().parents[1]
        / "navigation"
        / "routes"
        / f"{icao.lower()}_routes.json"
    )

    if not path.exists():
        payload = {
            "routes": []
        }
    else:
        with open(
            path,
            encoding="utf-8"
        ) as f:
            payload = json.load(f)

    arrival_routes = payload.get("routes", [])

    if icao.upper() == "VABB":
        arrival_routes = load_arrival_routes()

    try:
        departure_routes = load_departure_routes()
    except FileNotFoundError:
        departure_routes = {}

    return {
        **payload,
        "arrival_routes": arrival_routes,
        "departure_routes": departure_routes,
        "routes": arrival_routes if isinstance(arrival_routes, list) else payload.get("routes", [])
    }

@router.get("/airport/{icao}/graph")
def airport_graph(icao: str):

    airport_path = Path(f"data/airports/{icao.upper()}.json")

    with open(airport_path, encoding="utf-8") as f:
        airport = json.load(f)

    builder = AirportGraphBuilder(airport_path)
    graph = builder.build()

    semantics = AirportSemantics(icao)

    nodes = [
        {
            "id": node.id,
            "lat": node.latitude,
            "lon": node.longitude,
            "kind": node.kind
        }
        for node in graph.nodes.values()
    ]

    edges = [
        {
            "id": edge.id,
            "start": edge.start,
            "end": edge.end,
            "length": edge.length,
            "type": edge.edge_type,
            "name": edge.name
        }
        for edge in graph.edges.values()
    ]

    gates = []

    for gate in airport["gates"]:

        if not gate["position"]:
            continue

        node = graph.gates.get(gate["name"])

        gates.append({
            "name": gate["name"],
            "lat": gate["position"][1],
            "lon": gate["position"][0],
            "node": node
        })

    parking = []

    for stand in airport["parking_positions"]:

        if not stand["position"]:
            continue

        node = graph.parking_positions.get(stand["name"])

        parking.append({
            "name": stand["name"],
            "lat": stand["position"][1],
            "lon": stand["position"][0],
            "node": node
        })

    holding = []

    for i, hp in enumerate(airport["holding_positions"]):

        if not hp["position"]:
            continue

        name = f"H{i+1}"

        node = graph.holding_points.get(name)

        holding.append({
            "name": name,
            "lat": hp["position"][1],
            "lon": hp["position"][0],
            "node": node
        })

    return {
        "nodes": nodes,
        "edges": edges,
        "gates": gates,
        "parking_positions": parking,
        "holding_points": holding,
        "runway_entries": graph.runway_entries,
        "runways": airport["runways"],
        "semantics": {
            "taxiways": semantics.taxiways(),
            "aprons": semantics.aprons(),
            "holding_points": semantics.holding_points(),
            "runway_entries": semantics.runway_entries(),
            "aliases": semantics.aliases()
        }
    }


@router.get("/tower/{icao}/operational-graph")
def tower_operational_graph(icao: str):
    """Return a Tower-only connector overlay, separate from the airport graph."""
    if icao.upper() != "VABB":
        return {"nodes": [], "edges": [], "runway_references": []}
    from app.simulation.tower_graph import build_tower_graph
    root = Path(__file__).resolve().parents[2]
    return build_tower_graph(root / "data" / "airports" / "VABB.json",
                             root / "data" / "semantics" / "VABB.json")
