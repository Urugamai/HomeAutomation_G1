STOP_LEVEL = 5


def is_stop_command(payload):
    return (
        str(payload.get("state", "")).upper() == "ON"
        and payload.get("brightness") == STOP_LEVEL
    )
