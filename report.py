import sys
import traceback

import aiohttp


def full_name(ecls: type[Exception]) -> str:
    module = ecls.__module__
    name = ecls.__name__
    if module != "builtins":
        return f"{module}.{name}"
    else:
        return name


QUIET_EXCEPTIONS = (OSError, aiohttp.ClientError)


def error(msg: str, e: Exception | None = None, tb: bool = True) -> None:
    loud = not isinstance(e, QUIET_EXCEPTIONS)
    try:
        if e is not None:
            msg += f": {e.__class__.__name__}"
            if str(e):
                msg += f": {e}"
            # msg += f" [{' > '.join(full_name(cls) for cls in e.__class__.__mro__)}]"
    except Exception as ee:
        msg = f"WTF? {ee}"
        loud = True
    msg = f"** Error {msg}"
    if loud:
        print_both(msg)
        if tb and e is not None:
            traceback.print_exception(e)
    else:
        print(msg)


def print_both(msg: str) -> None:
    print(msg)
    print(msg, file=sys.stderr)
