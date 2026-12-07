"""Shared Arrival, Departure, and Tower radio transcript and audit store."""

from datetime import datetime, timezone
from threading import RLock
from uuid import uuid4
import json
from app.intelligence.instruction_manager import format_speed_instructions


FREQUENCIES = ("ARRIVAL", "DEPARTURE", "TOWER")
TOWER_DEPARTURE_STATES = {
    "HOLDING_AT_H10", "TAKEOFF_AUTHORIZED", "TAKEOFF_ROLL",
}


class AtcCommunication:
    """Communication records share the simulation scheduler's SQLite database."""

    def __init__(self):
        self._lock = RLock()
        self._connection = None

    def bind_engine(self, engine):
        self._engine = engine
        database = getattr(getattr(engine, "scheduler", None), "db", None)
        connection = getattr(database, "conn", None)
        if connection is None:
            return
        with self._lock:
            self._connection = connection
            cursor = connection.cursor()
            cursor.executescript("""
                CREATE TABLE IF NOT EXISTS atc_radio_messages (
                    message_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    frequency TEXT NOT NULL,
                    speaker_type TEXT NOT NULL,
                    callsign TEXT,
                    message_text TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    message_type TEXT NOT NULL,
                    command_id TEXT,
                    transmission_status TEXT NOT NULL,
                    readback_status TEXT,
                    simulated INTEGER NOT NULL DEFAULT 0,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_atc_radio_frequency_time
                    ON atc_radio_messages(frequency, timestamp);
                CREATE TABLE IF NOT EXISTS atc_radio_commands (
                    command_id TEXT PRIMARY KEY,
                    callsign TEXT NOT NULL,
                    frequency TEXT NOT NULL,
                    command_text TEXT NOT NULL,
                    issued_at TEXT NOT NULL,
                    readback_status TEXT NOT NULL DEFAULT 'AWAITING',
                    execution_status TEXT NOT NULL DEFAULT 'NOT_CONFIRMED',
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    acknowledgement_timestamp TEXT,
                    acknowledgement_source TEXT,
                    parameters_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS atc_radio_acknowledgements (
                    acknowledgement_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    command_id TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL,
                    timestamp TEXT NOT NULL,
                    source TEXT NOT NULL,
                    FOREIGN KEY(command_id) REFERENCES atc_radio_commands(command_id)
                );
                CREATE TABLE IF NOT EXISTS atc_frequency_handoffs (
                    handoff_id TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    callsign TEXT NOT NULL,
                    old_frequency TEXT NOT NULL,
                    new_frequency TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    message_id TEXT NOT NULL
                );
            """)
            self._migrate(connection)
            connection.commit()

    @staticmethod
    def _migrate(connection):
        columns = {row[1] for row in connection.execute(
            "PRAGMA table_info(atc_radio_commands)"
        )}
        if "parameters_json" not in columns:
            connection.execute(
                "ALTER TABLE atc_radio_commands ADD COLUMN parameters_json TEXT NOT NULL DEFAULT '{}'"
            )

    def frequency_for(self, aircraft):
        departure_state = str(getattr(aircraft, "departure_queue_state", "") or "").upper()
        if departure_state in TOWER_DEPARTURE_STATES:
            return "TOWER"
        if departure_state == "DEPARTED":
            return "DEPARTURE"
        phase = str(getattr(aircraft, "phase", "")).upper()
        if phase == "FINAL":
            return "TOWER"
        if phase in {"ARRIVAL", "APPROACH"}:
            return "ARRIVAL"
        if phase == "DEPARTURE":
            return "DEPARTURE"
        return None

    def sync_aircraft(self, engine):
        for aircraft in engine.manager.all():
            desired = self.frequency_for(aircraft)
            current = getattr(aircraft, "communication_frequency", None)
            if not desired:
                continue
            aircraft.communication_frequency = desired
            if current and current != desired:
                self.record_handoff(aircraft, current, desired)

    def on_instruction(self, record, aircraft):
        frequency = self.frequency_for(aircraft) or getattr(
            aircraft, "communication_frequency", None
        ) or "TOWER"
        aircraft.communication_frequency = frequency
        command_id = record["command_id"]
        event_id = f"command:{command_id}"
        timestamp = record["timestamp"]
        parameters = record.get("parameters") or {}
        with self._lock:
            connection = self._connection
            if connection is None:
                return
            connection.execute("""
                INSERT OR IGNORE INTO atc_radio_commands(
                    command_id,callsign,frequency,command_text,issued_at,execution_status,parameters_json
                ) VALUES(?,?,?,?,?,'NOT_CONFIRMED',?)
            """, (command_id, record["callsign"], frequency, record["instruction"],
                  timestamp, json.dumps(parameters, separators=(",", ":"))))
            existing = connection.execute(
                "SELECT 1 FROM atc_radio_messages WHERE event_id=?", (event_id,)
            ).fetchone()
            if existing:
                return
            addressed_text = self.addressed_instruction(record["callsign"], record["instruction"])
            spoken_text = self.spoken_instruction(record, aircraft)
            self._insert_message(connection, {
                "message_id": command_id, "event_id": event_id,
                "frequency": frequency, "speaker_type": "ATC",
                "callsign": record["callsign"], "message_text": addressed_text,
                "timestamp": timestamp, "message_type": "CLEARANCE" if parameters else "ATC_TRANSMISSION",
                "command_id": command_id, "transmission_status": "QUEUED",
                "readback_status": "AWAITING", "simulated": False,
                "metadata": {"controller": record.get("controller"),
                             "decision_source": record.get("decision_source"),
                             "parameters": parameters,
                             "spoken_callsign": self.spoken_callsign(record["callsign"], aircraft),
                             "spoken_text": spoken_text},
            })
            connection.commit()

    def spoken_instruction(self, record, aircraft):
        spoken_callsign = self.spoken_callsign(record["callsign"], aircraft)
        instruction = self._strip_callsign_prefix(
            record["callsign"], format_speed_instructions(record["instruction"]))
        return self.addressed_instruction(spoken_callsign, instruction)

    def record_transaction_command(self, transaction, aircraft):
        command_id = transaction["command_id"]
        frequency = self.frequency_for(aircraft) or "TOWER"
        timestamp = transaction.get("command_timestamp") or self._now()
        instruction = format_speed_instructions(transaction["instruction"])
        readback_status = "NOT_REQUIRED" if transaction.get("autonomous") else "AWAITING"
        transaction["frequency"] = frequency
        transaction["command_timestamp"] = timestamp
        with self._lock:
            connection = self._require_connection()
            connection.execute("""
                INSERT OR IGNORE INTO atc_radio_commands(
                    command_id,callsign,frequency,command_text,issued_at,readback_status,
                    execution_status,parameters_json
                ) VALUES(?,?,?,?,?,?,'NOT_DISPATCHED',?)
            """, (command_id, aircraft.callsign, frequency, instruction,
                  timestamp, readback_status,
                  json.dumps(transaction["parameters"], separators=(",", ":"))))
            addressed_text = self.addressed_instruction(aircraft.callsign, instruction)
            self._insert_message(connection, {
                "message_id": command_id, "event_id": f"command:{command_id}",
                "frequency": frequency, "speaker_type": "ATC", "callsign": aircraft.callsign,
                "message_text": addressed_text, "timestamp": timestamp,
                "message_type": "CLEARANCE", "command_id": command_id,
                "transmission_status": "QUEUED", "readback_status": readback_status,
                "simulated": False,
                "metadata": {"parameters": transaction["parameters"],
                             "decision_reason": (transaction.get("decision") or {}).get("reason"),
                             "spoken_callsign": self.spoken_callsign(aircraft.callsign, aircraft),
                             "spoken_text": self.addressed_instruction(
                                 self.spoken_callsign(aircraft.callsign, aircraft),
                                 self._strip_callsign_prefix(aircraft.callsign, instruction),
                             )},
            })
            connection.commit()

    def record_correction_request(self, command_id, callsign, frequency, missing):
        message_id = uuid4().hex
        text = f"{callsign}, say again the required elements of the clearance."
        with self._lock:
            connection = self._require_connection()
            self._insert_message(connection, {
                "message_id": message_id, "event_id": f"correction:{message_id}",
                "frequency": frequency, "speaker_type": "ATC", "callsign": callsign,
                "message_text": text, "timestamp": self._now(),
                "message_type": "READBACK_CORRECTION", "command_id": command_id,
                "transmission_status": "QUEUED", "readback_status": "CORRECTION_REQUIRED",
                "simulated": False, "metadata": {"missing": list(missing)},
            })
            connection.commit()

    def record_readback(self, command_id, callsign, transcript, valid, source="OPERATOR_TEXT"):
        if not command_id:
            return None
        with self._lock:
            connection = self._connection
            if connection is None:
                return None
            command = connection.execute(
                "SELECT frequency,callsign,parameters_json FROM atc_radio_commands WHERE command_id=?", (command_id,)
            ).fetchone()
            if command is None:
                return None
            if str(command[1]).upper() != str(callsign).upper():
                return None
            message_id = uuid4().hex
            status = "VALIDATED" if valid else "INCORRECT"
            if source == "SIMULATED":
                status = self.validate_readback(callsign, transcript, json.loads(command[2] or "{}"))
            timestamp = self._now()
            self._insert_message(connection, {
                "message_id": message_id, "event_id": f"readback:{message_id}",
                "frequency": command[0], "speaker_type": "PILOT", "callsign": callsign,
                "message_text": transcript, "timestamp": timestamp,
                "message_type": "READBACK", "command_id": command_id,
                "transmission_status": "RECEIVED", "readback_status": status,
                "simulated": source == "SIMULATED", "metadata": {"source": source},
            })
            connection.execute(
                "UPDATE atc_radio_commands SET readback_status=? WHERE command_id=?",
                (status, command_id),
            )
            connection.commit()
            return message_id

    @staticmethod
    def validate_readback(callsign, transcript, parameters):
        text = str(transcript or "").upper()
        expanded = " ".join(
            {"0": "ZERO", "1": "ONE", "2": "TWO", "3": "THREE", "4": "FOUR",
             "5": "FIVE", "6": "SIX", "7": "SEVEN", "8": "EIGHT", "9": "NINE"}.get(char, char)
            for char in str(callsign).upper()
        )
        if str(callsign).upper() not in text and expanded not in text:
            return "INCORRECT"
        normalized = " ".join(text.replace(",", " ").replace(".", " ").split())
        for key, value in (parameters or {}).items():
            if key in {"altitude_ft", "crossing_altitude_ft"}:
                tokens = {str(int(float(value))), f"FL{int(float(value)) // 100:03d}"}
                words = " ".join({"0": "ZERO", "1": "ONE", "2": "TWO", "3": "THREE",
                                   "4": "FOUR", "5": "FIVE", "6": "SIX", "7": "SEVEN",
                                   "8": "EIGHT", "9": "NINE"}.get(char, char)
                                  for char in str(int(float(value))))
                if not any(token in normalized for token in tokens) and words not in normalized:
                    return "INCORRECT"
            elif key in {"speed_kts", "crossing_speed_kts"}:
                required_speed = int(round(float(value)))
                words = " ".join({"0": "ZERO", "1": "ONE", "2": "TWO", "3": "THREE",
                                   "4": "FOUR", "5": "FIVE", "6": "SIX", "7": "SEVEN",
                                   "8": "EIGHT", "9": "NINE"}.get(char, char)
                                  for char in str(required_speed))
                if str(required_speed) not in normalized and words not in normalized:
                    return "INCORRECT"
            elif key in {"heading_deg", "hold_course_deg"}:
                words = " ".join({"0": "ZERO", "1": "ONE", "2": "TWO", "3": "THREE",
                                   "4": "FOUR", "5": "FIVE", "6": "SIX", "7": "SEVEN",
                                   "8": "EIGHT", "9": "NINE"}.get(char, char)
                                  for char in str(int(float(value))))
                if str(int(float(value))) not in normalized and words not in normalized:
                    return "INCORRECT"
            elif key in {"direct_node", "crossing_fix", "hold_fix", "runway", "sid_id", "approach"}:
                if str(value).upper() not in normalized:
                    return "INCORRECT"
            elif key in {"hold_turn", "hold_leg_nm", "route_follow", "departure_instruction"}:
                if str(value).upper() not in normalized:
                    return "INCORRECT"
        return "VALIDATED"

    @staticmethod
    def addressed_instruction(callsign, instruction):
        text = format_speed_instructions(instruction).strip()
        identity = str(callsign or "").strip()
        if not identity:
            raise ValueError("ATC transmission requires an aircraft callsign")
        if text[:len(identity)].upper() == identity.upper() and (
                len(text) == len(identity) or text[len(identity)] in ",:; -"):
            return f"{identity}, {text[len(identity):].lstrip(' ,:;-')}".rstrip()
        return f"{identity}, {text}"

    @staticmethod
    def _strip_callsign_prefix(callsign, instruction):
        text = str(instruction or "").strip()
        identity = str(callsign or "").strip()
        if text[:len(identity)].upper() == identity.upper() and (
                len(text) == len(identity) or text[len(identity)] in ",:; -"):
            return text[len(identity):].lstrip(" ,:;-")
        return text

    @staticmethod
    def spoken_callsign(callsign, aircraft=None):
        callsign = str(callsign or "").strip().upper()
        airline = str(getattr(aircraft, "airline", "") or "").strip()
        flight_number = str(getattr(aircraft, "flight_number", "") or "").strip()
        if airline and flight_number:
            return f"{airline} {flight_number}"
        return callsign

    def set_execution_status(self, command_id, status):
        if not command_id:
            return
        with self._lock:
            connection = self._connection
            if connection is not None:
                connection.execute(
                    "UPDATE atc_radio_commands SET execution_status=? WHERE command_id=?",
                    (str(status).upper(), command_id),
                )
                connection.commit()

    def cancel_command(self, command_id):
        self.set_execution_status(command_id, "CANCELLED")

    def acknowledge(self, command_id, acknowledged, event_id, source="OPERATOR"):
        if not event_id:
            raise ValueError("An acknowledgement event ID is required")
        with self._lock:
            connection = self._require_connection()
            duplicate = connection.execute(
                "SELECT acknowledged,timestamp,source FROM atc_radio_acknowledgements WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if duplicate:
                return self._command(connection, command_id)
            command = connection.execute(
                "SELECT execution_status FROM atc_radio_commands WHERE command_id=?",
                (command_id,),
            ).fetchone()
            if command is None:
                raise ValueError("ATC command does not exist")
            if not acknowledged and command[0] == "EXECUTION_CONFIRMED":
                raise ValueError("Acknowledgement cannot be reversed after execution confirmation")
            timestamp = self._now()
            connection.execute("""
                INSERT INTO atc_radio_acknowledgements(
                    acknowledgement_id,event_id,command_id,acknowledged,timestamp,source
                ) VALUES(?,?,?,?,?,?)
            """, (uuid4().hex, event_id, command_id, int(bool(acknowledged)), timestamp, source))
            connection.execute("""
                UPDATE atc_radio_commands SET acknowledged=?,
                    acknowledgement_timestamp=?,acknowledgement_source=?
                WHERE command_id=?
            """, (int(bool(acknowledged)), timestamp if acknowledged else None,
                  source if acknowledged else None, command_id))
            connection.commit()
            return self._command(connection, command_id)

    def record_handoff(self, aircraft, old_frequency, new_frequency):
        handoff_id = uuid4().hex
        event_id = f"handoff:{aircraft.callsign}:{old_frequency}:{new_frequency}:{getattr(aircraft, 'departure_queue_state', '')}:{getattr(aircraft, 'phase', '')}"
        timestamp = self._now()
        message_id = uuid4().hex
        text = f"{aircraft.callsign}, contact {self._frequency_label(new_frequency)}."
        with self._lock:
            connection = self._connection
            if connection is None:
                return
            cursor = connection.execute("""
                INSERT OR IGNORE INTO atc_frequency_handoffs(
                    handoff_id,event_id,callsign,old_frequency,new_frequency,timestamp,message_id
                ) VALUES(?,?,?,?,?,?,?)
            """, (handoff_id, event_id, aircraft.callsign, old_frequency,
                  new_frequency, timestamp, message_id))
            if cursor.rowcount:
                self._insert_message(connection, {
                    "message_id": message_id, "event_id": event_id,
                    "frequency": old_frequency, "speaker_type": "ATC",
                    "callsign": aircraft.callsign, "message_text": text,
                    "timestamp": timestamp, "message_type": "FREQUENCY_HANDOFF",
                    "command_id": None, "transmission_status": "QUEUED",
                    "readback_status": None, "simulated": False,
                    "metadata": {"old_frequency": old_frequency,
                                 "new_frequency": new_frequency},
                })
                connection.commit()

    def snapshot(self, engine, limit=500):
        self._engine = engine
        self.sync_aircraft(engine)
        with self._lock:
            connection = self._require_connection()
            messages = [self._message(row) for row in connection.execute("""
                SELECT message_id,event_id,frequency,speaker_type,callsign,message_text,
                       timestamp,message_type,command_id,transmission_status,readback_status,
                       simulated,metadata_json
                FROM atc_radio_messages ORDER BY timestamp,rowid LIMIT ?
            """, (int(limit),)).fetchall()]
            commands = [self._command_row(row) for row in connection.execute("""
                SELECT command_id,callsign,frequency,command_text,issued_at,readback_status,
                       execution_status,acknowledged,acknowledgement_timestamp,
                       acknowledgement_source,parameters_json
                FROM atc_radio_commands ORDER BY issued_at,rowid DESC LIMIT ?
            """, (int(limit),)).fetchall()]
        aircraft = []
        for item in engine.manager.all():
            frequency = getattr(item, "communication_frequency", None)
            if frequency not in FREQUENCIES:
                continue
            aircraft.append({
                "callsign": item.callsign, "frequency": frequency,
                "type": item.aircraft_type, "phase": item.phase,
                "flight_number": getattr(item, "flight_number", None),
                "airline": getattr(item, "airline", None),
                "state": item.state, "target_node": item.target_node,
                "active_clearance": getattr(item, "last_instruction", None),
            })
        channels = {}
        for frequency in FREQUENCIES:
            channel_messages = [item for item in messages if item["frequency"] == frequency]
            channels[frequency] = {
                "frequency": frequency, "aircraft_count": sum(
                    item["frequency"] == frequency for item in aircraft
                ),
                "latest_message_timestamp": channel_messages[-1]["timestamp"] if channel_messages else None,
                "messages": channel_messages,
            }
        return {"channels": channels, "commands": commands, "aircraft": aircraft,
                "audio": {"provider": "browser_speech_synthesis", "status": "available"}}

    def _insert_message(self, connection, message):
        connection.execute("""
            INSERT OR IGNORE INTO atc_radio_messages(
                message_id,event_id,frequency,speaker_type,callsign,message_text,timestamp,
                message_type,command_id,transmission_status,readback_status,simulated,metadata_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            message["message_id"], message["event_id"], message["frequency"],
            message["speaker_type"], message.get("callsign"), message["message_text"],
            message["timestamp"], message["message_type"], message.get("command_id"),
            message.get("transmission_status", "QUEUED"), message.get("readback_status"),
            int(message.get("simulated", False)),
            json.dumps(message.get("metadata", {}), separators=(",", ":")),
        ))

    def _require_connection(self):
        if self._connection is None:
            raise RuntimeError("ATC communication store is not connected to simulation storage")
        return self._connection

    def _command(self, connection, command_id):
        row = connection.execute("""
            SELECT command_id,callsign,frequency,command_text,issued_at,readback_status,
                   execution_status,acknowledged,acknowledgement_timestamp,
                   acknowledgement_source,parameters_json
            FROM atc_radio_commands WHERE command_id=?
        """, (command_id,)).fetchone()
        return self._command_row(row) if row else None

    @staticmethod
    def _command_row(row):
        return {"command_id": row[0], "callsign": row[1], "frequency": row[2],
                "command_text": row[3], "issued_at": row[4], "readback_status": row[5],
                "execution_status": row[6], "acknowledged": bool(row[7]),
                "acknowledgement_timestamp": row[8], "acknowledgement_source": row[9],
                "parameters": json.loads(row[10] or "{}")}

    @staticmethod
    def _message(row):
        return {"message_id": row[0], "event_id": row[1], "frequency": row[2],
                "speaker_type": row[3], "callsign": row[4], "text": row[5],
                "timestamp": row[6], "message_type": row[7], "command_id": row[8],
                "transmission_status": row[9], "readback_status": row[10],
                "simulated": bool(row[11]), "metadata": json.loads(row[12] or "{}")}

    @staticmethod
    def _frequency_label(frequency):
        return {"ARRIVAL": "Arrival", "DEPARTURE": "Departure", "TOWER": "Tower"}.get(
            frequency, str(frequency).title()
        )

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


atc_communication = AtcCommunication()
