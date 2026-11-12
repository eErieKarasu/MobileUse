from core.schemas import Action
from mobile.device import Runtime


def execute(device: Runtime, move: Action) -> None:
    """Explicit dispatch: model output never becomes shell code or an attribute name."""
    match move.action:
        case "tap":
            device.tap(move.args.x, move.args.y)
        case "swipe":
            device.swipe(**move.args.model_dump())
        case "back":
            device.back()
        case "wait":
            device.wait(move.args.seconds)
        case _:
            raise ValueError("Terminal decisions must not be sent to the runtime")
