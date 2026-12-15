import re

_RE = re.compile(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?")
_UNITS = (("d", 86400), ("h", 3600), ("m", 60), ("s", 1))


def parse_duration(s: str) -> int:
    if not isinstance(s, str):
        raise ValueError("not a string")
    t = s.strip().lower()
    m = _RE.fullmatch(t)
    if not t or not m or not any(m.groups()):
        raise ValueError(f"invalid duration: {s!r}")
    return sum(int(g) * mult for g, (_, mult) in zip(m.groups(), _UNITS) if g is not None)


def format_duration(seconds: int) -> str:
    if seconds < 0:
        raise ValueError("negative")
    if seconds == 0:
        return "0s"
    out = []
    for unit, mult in _UNITS:
        q, seconds = divmod(seconds, mult)
        if q:
            out.append(f"{q}{unit}")
    return "".join(out)
