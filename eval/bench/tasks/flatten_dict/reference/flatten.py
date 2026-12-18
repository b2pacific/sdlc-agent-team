def flatten(d: dict, sep: str = "."):
    out = {}

    def walk(value, prefix):
        if isinstance(value, dict):
            if not value and prefix is not None:
                out[prefix] = {}
                return
            for k, v in value.items():
                key = str(k)
                if sep in key:
                    raise ValueError(f"key {key!r} contains separator {sep!r}")
                walk(v, key if prefix is None else f"{prefix}{sep}{key}")
        elif isinstance(value, list):
            if not value:
                out[prefix] = []
                return
            for i, v in enumerate(value):
                walk(v, f"{prefix}{sep}{i}")
        else:
            out[prefix] = value

    walk(d, None)
    return out
