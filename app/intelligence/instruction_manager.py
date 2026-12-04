from datetime import datetime


class InstructionManager:

    def __init__(self):

        self.logs = []

    def issue(

        self,

        aircraft,

        controller,

        instruction, *, decision_source=None, committed=False

    ):

        if instruction is None:

            return

        instruction = instruction.strip()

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

        self.logs.append({

            "time": datetime.now().strftime(

                "%H:%M:%S"

            ),

            "callsign": aircraft.callsign,

            "controller": controller,

            "instruction": instruction,
            "decision_source": decision_source

        })

        if len(self.logs) > 500:

            self.logs.pop(0)

    def latest(

        self

    ):

        return self.logs


instruction_manager = InstructionManager()