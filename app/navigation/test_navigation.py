from app.navigation.database import navigation


def test_vabb_procedure_database():
    assert navigation.get_waypoint("EMRAK")["name"] == "EMRAK"
    assert navigation.get_star("EMRAK1A")["route"][0]["fix"] == "EMRAK"
    assert "MB403" in navigation.graph.neighbors("EMRAK")
