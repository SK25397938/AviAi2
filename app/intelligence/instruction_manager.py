from datetime import datetime, timezone
from uuid import uuid4
import logging
import re


def format_speed_instructions(instruction):
    """Render radio speeds as whole knots without changing aircraft values."""
    return re.sub(
        r"(?<![\w.])(-?\d+(?:\.\d+)?)\s+knots\b",
        lambda match: f"{int(round(float(match.group(1))))} knots",
        str(instruction or ""), flags=re.IGNORECASE,
    )


class InstructionManager:

    def __init__(self):

        self.logs = []
        self.communication_callback = None

    def issue(

        self,

        aircraft,

        controller,

        instruction, *, decision_source=None, committed=False, parameters=None,
        command_id=None,

    ):

        if instruction is None:

            return

        instruction = format_speed_instructions(instruction).strip()

        if instruction == "":

            return

        if (

            not committed and aircraft.controller == controller

            and

            aircraft.last_instruction == instruction

        ):

            return

        aircraft.controller = controller

        aircraft.last_instruction = instruction

        record = {

            "command_id": command_id or uuid4().hex,

            "time": datetime.now().strftime(

                "%H:%M:%S"

            ),

            "callsign": aircraft.callsign,

            "controller": controller,

            "instruction": instruction,
            "decision_source": decision_source,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "parameters": dict(parameters or {}),

        }
        callback = self.communication_callback
        if callable(callback):
            try:
                communication_record = dict(record)
                spoken_text = None
                if hasattr(callback, "spoken_instruction"):
                    spoken_text = callback.spoken_instruction(record, aircraft)
                callback(communication_record, aircraft)
                if spoken_text:
                    record["spoken_instruction"] = spoken_text
            except Exception:
                logging.getLogger(__name__).exception(
                    "ATC communication callback failed for command %s", record["command_id"]
                )
        self.logs.append(record)

        if len(self.logs) > 500:

            self.logs.pop(0)

        return record

    def latest(

        self

    ):

        return self.logs


instruction_manager = InstructionManager()
