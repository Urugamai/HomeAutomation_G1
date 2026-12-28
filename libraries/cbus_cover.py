import time


STOP_LEVEL = 5
COVER_POSITIONS_TOPIC = "home/cbus/cover-positions"


def is_stop_command(payload):
    return (
        str(payload.get("state", "")).upper() == "ON"
        and payload.get("brightness") == STOP_LEVEL
    )


class CoverPositionTracker:
    """Estimate position from observed commands and calibrated full travel times."""

    def __init__(self, policies, clock=time.monotonic):
        self.policies = policies
        self.clock = clock
        self.reset()

    def reset(self):
        self.states = {
            address: {"percent": None, "direction": None, "start": None, "origin": None}
            for address in self.policies
        }

    def _advance(self, address, now):
        state = self.states[address]
        direction = state["direction"]
        if direction is None:
            return
        duration = self.policies[address][
            "open_travel_seconds" if direction == "opening" else "close_travel_seconds"
        ]
        elapsed = max(0.0, now - state["start"])
        target = 100.0 if direction == "opening" else 0.0
        origin = state["origin"]
        if origin is None:
            if elapsed >= duration:
                state["percent"] = target
                state["direction"] = None
            return
        change = 100.0 * elapsed / duration
        state["percent"] = (
            min(100.0, origin + change)
            if direction == "opening" else max(0.0, origin - change)
        )
        if state["percent"] == target:
            state["direction"] = None

    def command(self, address, payload):
        if address not in self.states:
            return
        now = self.clock()
        self._advance(address, now)
        state = self.states[address]
        command = str(payload.get("state", "")).upper()
        if is_stop_command(payload):
            state["direction"] = None
            return
        level = payload.get("brightness", 255 if command == "ON" else 0)
        if command not in ("ON", "OFF") or (command == "ON" and level != 255):
            state.update(percent=None, direction=None, start=None, origin=None)
            return
        direction = (
            "closing" if command == self.policies[address]["closed_state"] else "opening"
        )
        if state["direction"] == direction:
            return
        state["direction"] = direction
        state["start"] = now
        state["origin"] = state["percent"]

    def snapshot(self):
        now = self.clock()
        result = {}
        for address, state in self.states.items():
            self._advance(address, now)
            result[str(address)] = {
                "percent_open": state["percent"],
                "motion": state["direction"] or "stopped",
            }
        return result
