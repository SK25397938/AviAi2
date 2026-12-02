from fastapi import FastAPI
from fastapi.testclient import TestClient
from unittest.mock import patch

from app.api.simulation import router
from app.navigation.loader import load_mumbai_fir_airways
from app.api import simulation


def test_airway_api_returns_only_the_17_configured_dataset_records():
    simulation._airway_map_config.cache_clear()
    app = FastAPI()
    app.include_router(router, prefix="/simulation")
    response = TestClient(app).get("/simulation/mumbai-fir-airways")

    assert response.status_code == 200
    payload = response.json()
    dataset = load_mumbai_fir_airways()
    expected_ids = [
        "V1", "V2", "N571", "P751", "G450", "B459", "A474", "W28", "Q19",
        "M368", "L505", "Q29", "Z1", "G208", "Q1", "W61", "W14",
    ]
    assert [airway["airway"] for airway in dataset["airways"]] == expected_ids
    verified = {airway["airway"]: airway for airway in dataset["airways"]
                if airway["waypoint_sequence_ordered"] is True
                and airway["sequence_status"] == "ordered_in_source"
                and len(airway["waypoints"]) >= 2}
    features = payload["connections"]["features"]

    assert len(expected_ids) == 17
    assert payload["requested_airways"] == expected_ids
    assert payload["rendered_airways"] == expected_ids[:9] + expected_ids[10:]
    assert len(features) == len(verified) == 16
    assert payload["summary"]["rendered_airways"] == 16
    assert payload["unrendered_airways"] == ["M368"]
    assert len({feature["properties"]["airway"] for feature in features}) == len(features)
    assert all(feature["geometry"]["type"] == "LineString" for feature in features)
    assert all(feature["properties"]["airway_label"] for feature in features)

    for feature in features:
        airway = verified[feature["properties"]["airway"]]
        expected = [[point["lon"], point["lat"]] for point in airway["waypoints"]]
        assert feature["geometry"]["coordinates"] == expected


def test_map_layer_source_supports_each_api_line_and_label():
    html = open("static/sim.html", encoding="utf-8").read()
    assert 'id:"mumbai-fir-airways-line",type:"line",source:"mumbai-fir-airways"' in html
    assert 'id:"mumbai-fir-airways-labels",type:"symbol",source:"mumbai-fir-airways"' in html
    assert '"text-field":["get","airway_label"]' in html
    assert 'map.getSource("mumbai-fir-airways").setData(data.connections)' in html


def test_map_api_reloads_replaced_geometry_without_process_restart():
    replacement = {
        "airways": [{
            "airway": "V1",
            "waypoint_sequence_ordered": True,
            "sequence_status": "ordered_in_source",
            "waypoints": [
                {"name": "FIXA", "lat": 19.0, "lon": 72.0},
                {"name": "FIXB", "lat": 20.0, "lon": 73.0},
            ],
        }],
    }
    with patch.object(simulation, "load_mumbai_fir_airways",
                      side_effect=[{"airways": []}, replacement]):
        assert simulation._mumbai_fir_airway_payload()["rendered_airways"] == []
        refreshed = simulation._mumbai_fir_airway_payload()

    assert refreshed["rendered_airways"] == ["V1"]
    feature = refreshed["connections"]["features"][0]
    assert feature["geometry"]["coordinates"] == [[72.0, 19.0], [73.0, 20.0]]
    assert feature["properties"]["airway_label"] == "V1"
