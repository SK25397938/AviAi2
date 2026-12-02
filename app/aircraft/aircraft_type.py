AIRCRAFT_PERFORMANCE = {

    # Airbus A320 family
    "A320": {
        "spawn_altitude_ft": 10000,
        "spawn_speed_kts": 250,
        "cruise_altitude_ft": 35000,
        "max_cruise_altitude_ft": 39000,
        "cruise_mach": 0.78,
    },

    # Airbus A350
    "A359": {
        "spawn_altitude_ft": 11000,
        "spawn_speed_kts": 260,
        "cruise_altitude_ft": 39000,
        "max_cruise_altitude_ft": 43000,
        "cruise_mach": 0.85,
    },


    # Boeing 737 family
    "B737": {
        "spawn_altitude_ft": 10000,
        "spawn_speed_kts": 250,
        "cruise_altitude_ft": 36000,
        "max_cruise_altitude_ft": 41000,
        "cruise_mach": 0.785,
    },

    "B737-700": {
        "spawn_altitude_ft": 10000,
        "spawn_speed_kts": 250,
        "cruise_altitude_ft": 36000,
        "max_cruise_altitude_ft": 41000,
        "cruise_mach": 0.785,
    },

    "B737-800": {
        "spawn_altitude_ft": 10000,
        "spawn_speed_kts": 250,
        "cruise_altitude_ft": 36000,
        "max_cruise_altitude_ft": 41000,
        "cruise_mach": 0.785,
    },

    "B737-900": {
        "spawn_altitude_ft": 10000,
        "spawn_speed_kts": 250,
        "cruise_altitude_ft": 36000,
        "max_cruise_altitude_ft": 41000,
        "cruise_mach": 0.785,
    },

    "B737-8": {
        "spawn_altitude_ft": 10000,
        "spawn_speed_kts": 250,
        "cruise_altitude_ft": 36000,
        "max_cruise_altitude_ft": 41000,
        "cruise_mach": 0.785,
    },

    "B737-9": {
        "spawn_altitude_ft": 10000,
        "spawn_speed_kts": 250,
        "cruise_altitude_ft": 36000,
        "max_cruise_altitude_ft": 41000,
        "cruise_mach": 0.785,
    },

    "B737-10": {
        "spawn_altitude_ft": 10000,
        "spawn_speed_kts": 250,
        "cruise_altitude_ft": 36000,
        "max_cruise_altitude_ft": 41000,
        "cruise_mach": 0.785,
    },


    # Boeing 787 Dreamliner
    "B788": {
        "spawn_altitude_ft": 11000,
        "spawn_speed_kts": 260,
        "cruise_altitude_ft": 39000,
        "max_cruise_altitude_ft": 43000,
        "cruise_mach": 0.85,
    },

    "B789": {
        "spawn_altitude_ft": 11000,
        "spawn_speed_kts": 260,
        "cruise_altitude_ft": 39000,
        "max_cruise_altitude_ft": 43000,
        "cruise_mach": 0.85,
    },

    "B78X": {
        "spawn_altitude_ft": 11000,
        "spawn_speed_kts": 260,
        "cruise_altitude_ft": 39000,
        "max_cruise_altitude_ft": 43000,
        "cruise_mach": 0.85,
    },


    # Boeing 777
    "B77W": {
        "spawn_altitude_ft": 12000,
        "spawn_speed_kts": 270,
        "cruise_altitude_ft": 39000,
        "max_cruise_altitude_ft": 43100,
        "cruise_mach": 0.84,
    },

    "B77F": {
        "spawn_altitude_ft": 12000,
        "spawn_speed_kts": 270,
        "cruise_altitude_ft": 39000,
        "max_cruise_altitude_ft": 43100,
        "cruise_mach": 0.84,
    },

    "B77L": {
        "spawn_altitude_ft": 12000,
        "spawn_speed_kts": 270,
        "cruise_altitude_ft": 39000,
        "max_cruise_altitude_ft": 43100,
        "cruise_mach": 0.84,
    },


    # Boeing 747
    "B744": {
        "spawn_altitude_ft": 13000,
        "spawn_speed_kts": 270,
        "cruise_altitude_ft": 37000,
        "max_cruise_altitude_ft": 45100,
        "cruise_mach": 0.85,
    },

    "B748": {
        "spawn_altitude_ft": 13000,
        "spawn_speed_kts": 270,
        "cruise_altitude_ft": 37000,
        "max_cruise_altitude_ft": 45100,
        "cruise_mach": 0.85,
    },

    "B748F": {
        "spawn_altitude_ft": 13000,
        "spawn_speed_kts": 270,
        "cruise_altitude_ft": 37000,
        "max_cruise_altitude_ft": 45100,
        "cruise_mach": 0.85,
    },


    # Airbus A380
    "A388": {
        "spawn_altitude_ft": 13000,
        "spawn_speed_kts": 270,
        "cruise_altitude_ft": 37000,
        "max_cruise_altitude_ft": 43000,
        "cruise_mach": 0.85,
    }

}

MINIMUM_ARRIVAL_SPEED_KTS = {
    "A320": 170, "A321": 175, "B737": 170, "B737-700": 170,
    "B737-800": 170, "B737-900": 170, "B737-8": 170, "B737-9": 170,
    "B737-10": 170, "A359": 180, "A350-900": 180, "A350-1000": 180,
    "B788": 180, "B789": 180, "B78X": 180, "B787-8": 180,
    "B787-9": 180, "B787-10": 180, "B77W": 185, "B77F": 185,
    "B77L": 185, "B777-200": 185, "B777-200LR": 185,
    "B777-300ER": 185, "B777F": 185, "B744": 185, "B747-400": 185,
    "B748": 185, "B748F": 185, "B747-8": 185, "B747-8F": 185,
    "A388": 185, "A380": 185,
}


def get_aircraft_performance(
    aircraft_type
):
    aliases = {
        "A350-900": "A359", "A350-1000": "A359", "B787-8": "B788",
        "B787-9": "B789", "B787-10": "B78X", "B777-300ER": "B77W",
        "B777-200LR": "B77L", "B747-8": "B748", "B747-8F": "B748F",
        "A380": "A388",
    }
    canonical = aliases.get(aircraft_type, aircraft_type)
    result = dict(AIRCRAFT_PERFORMANCE.get(
        canonical, {"spawn_altitude_ft": 10000, "spawn_speed_kts": 250}
    ))
    # Scheduled fleet types without dedicated spawn profiles. Keep their
    # existing initialization and use conservative simulator cruise levels.
    if canonical in {"A330-300", "A330-800", "A330-900"}:
        result.update(cruise_altitude_ft=37000, max_cruise_altitude_ft=39000, cruise_mach=0.82)
    elif canonical in {"A321", "A321LR"}:
        result.update(cruise_altitude_ft=35000, max_cruise_altitude_ft=39000, cruise_mach=0.78)
    result["minimum_arrival_speed_kts"] = MINIMUM_ARRIVAL_SPEED_KTS.get(
        aircraft_type, MINIMUM_ARRIVAL_SPEED_KTS.get(canonical, 170)
    )
    return result
