import math


EARTH_RADIUS_M = 6371000

TURN_RATE_DEG_PER_SEC = 3.0
TAXI_TURN_RATE_DEG_PER_SEC = 12.0

CLIMB_RATE_FPM = 1500
DESCENT_RATE_FPM = 1500

ACCELERATION_KTS_PER_SEC = 2.0


STAR_DESCENT_RATES = {"A320": (1000, 3500, 1500), "A21N": (1500, 2500, 1300)}


def star_descent_limit(aircraft):
    # Indicative EUROCONTROL rates used as conservative simulation limits.
    # https://learningzone.eurocontrol.int/Ilp/Customs/ATCPFDB/details.aspx?ICAO=A320
    # https://learningzone.eurocontrol.int/Ilp/Customs/ATCPFDB/details.aspx?ICAO=A21N
    rates = STAR_DESCENT_RATES.get(getattr(aircraft, "aircraft_type", None))
    if rates is None:
        return DESCENT_RATE_FPM
    if aircraft.altitude_ft > 24000:
        return rates[0]
    if aircraft.altitude_ft > 10000:
        return rates[1]
    return rates[2]


def normalize_heading(angle):

    return angle % 360


def shortest_turn(
    current,
    target
):

    return (
        (target - current + 540) % 360
    ) - 180


def update_heading(
    aircraft,
    dt
):

    if aircraft.target_heading_deg is None:

        return

    diff = shortest_turn(
        aircraft.heading_deg,
        aircraft.target_heading_deg
    )

    if aircraft.state == "TAXI":

        turn_rate = TAXI_TURN_RATE_DEG_PER_SEC

    else:

        turn_rate = TURN_RATE_DEG_PER_SEC

    max_turn = (
        turn_rate * dt
    )

    if abs(diff) <= max_turn:

        aircraft.heading_deg = (
            aircraft.target_heading_deg
        )

    elif diff > 0:

        aircraft.heading_deg += max_turn

    else:

        aircraft.heading_deg -= max_turn

    aircraft.heading_deg = normalize_heading(
        aircraft.heading_deg
    )


def update_speed(
    aircraft,
    dt
):

    if aircraft.target_speed_kts is None:

        return

    diff = (
        aircraft.target_speed_kts
        - aircraft.speed_kts
    )

    step = (
        ACCELERATION_KTS_PER_SEC * dt
    )

    if abs(diff) <= step:

        aircraft.speed_kts = (
            aircraft.target_speed_kts
        )

    elif diff > 0:

        aircraft.speed_kts += step

    else:

        aircraft.speed_kts -= step

    aircraft.speed_kts = max(
        0,
        aircraft.speed_kts
    )


def slew_vertical_rate(current, target, dt):
    step = 180.0 * dt
    return max(current - step, min(current + step, target))


def update_altitude(
    aircraft,
    dt
):

    if aircraft.target_altitude_ft is None:

        aircraft.vertical_speed_fpm = 0

        return

    diff = (
        aircraft.target_altitude_ft
        - aircraft.altitude_ft
    )

    if abs(diff) < 1:

        aircraft.altitude_ft = (
            aircraft.target_altitude_ft
        )

        aircraft.vertical_speed_fpm = 0

        return

    target_vertical_speed = getattr(aircraft, "target_vertical_speed_fpm", None)
    if target_vertical_speed is not None:
        # Approach profiles request a groundspeed-dependent vertical speed;
        # slew toward it and cap at the aircraft's existing performance limit.
        climb_limit = max(CLIMB_RATE_FPM, float(getattr(aircraft, "departure_max_climb_rate_fpm", CLIMB_RATE_FPM)))
        star = getattr(aircraft, "star_vertical_guidance", None)
        descent_limit = (star_descent_limit(aircraft) if star and aircraft.phase == "ARRIVAL"
                         and aircraft.state != "HOLDING" else DESCENT_RATE_FPM)
        target_vertical_speed = max(-descent_limit, min(climb_limit, target_vertical_speed))
        aircraft.vertical_speed_fpm = slew_vertical_rate(aircraft.vertical_speed_fpm, target_vertical_speed, dt)
        if star and aircraft.phase == "ARRIVAL" and aircraft.state != "HOLDING":
            star["commanded_fpm"] = aircraft.vertical_speed_fpm
        change = aircraft.vertical_speed_fpm * dt / 60.0
        if (diff > 0 and change > 0) or (diff < 0 and change < 0):
            change = math.copysign(min(abs(change), abs(diff)), change)
        elif diff * change < 0:
            change = 0
        aircraft.altitude_ft += change
        if abs(aircraft.target_altitude_ft - aircraft.altitude_ft) < 1:
            aircraft.altitude_ft = aircraft.target_altitude_ft
            aircraft.vertical_speed_fpm = 0
        return

    if diff > 0:

        climb = (
            CLIMB_RATE_FPM
            * dt
            / 60
        )

        aircraft.altitude_ft += min(
            climb,
            diff
        )

        aircraft.vertical_speed_fpm = (
            CLIMB_RATE_FPM
        )

    else:

        descent = (
            DESCENT_RATE_FPM
            * dt
            / 60
        )

        aircraft.altitude_ft -= min(
            descent,
            -diff
        )

        aircraft.vertical_speed_fpm = (
            -DESCENT_RATE_FPM
        )


def update_position(
    aircraft,
    dt
):

    speed_ms = (
        aircraft.speed_kts
        * 0.514444
    )

    distance = speed_ms * dt

    heading = math.radians(
        aircraft.heading_deg
    )

    lat = math.radians(
        aircraft.lat
    )

    lon = math.radians(
        aircraft.lon
    )

    angular_distance = (
        distance
        / EARTH_RADIUS_M
    )

    new_lat = math.asin(

        math.sin(lat)
        * math.cos(angular_distance)

        +

        math.cos(lat)
        * math.sin(angular_distance)
        * math.cos(heading)

    )

    new_lon = lon + math.atan2(

        math.sin(heading)
        * math.sin(angular_distance)
        * math.cos(lat),

        math.cos(angular_distance)

        -

        math.sin(lat)
        * math.sin(new_lat)

    )

    aircraft.lat = math.degrees(
        new_lat
    )

    aircraft.lon = math.degrees(
        new_lon
    )


def move_aircraft(
    aircraft,
    dt=1.0
):

    update_heading(
        aircraft,
        dt
    )

    update_speed(
        aircraft,
        dt
    )

    previous_altitude = aircraft.altitude_ft if getattr(aircraft, "star_vertical_guidance", None) else None
    update_altitude(
        aircraft,
        dt
    )

    if previous_altitude is not None and dt > 0:
        aircraft.star_vertical_guidance["achieved_fpm"] = (aircraft.altitude_ft - previous_altitude) * 60 / dt

    update_position(
        aircraft,
        dt
    )
