"""Files the user attaches to a message. Sessions may read this folder without asking."""
from __future__ import annotations

import re
import secrets
import shutil
import time
from pathlib import Path

MAX_BYTES = 50 * 1024 * 1024
KEEP_DAYS = 30
MARK = "[Attached files, read them with the Read tool]"


class TooLarge(Exception):
    pass


class Uploads:
    def __init__(self, folder: Path):
        self.folder = folder.resolve()
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        for old in self.folder.iterdir():
            if old.stat().st_mtime < time.time() - KEEP_DAYS * 86400:
                shutil.rmtree(old, ignore_errors=True)

    async def save(self, name: str, chunks) -> str:
        """Store a file and return its id."""
        name = re.sub(r"[^\w.() -]", "_", name.replace("\\", "/").rsplit("/", 1)[-1]).strip(". ")[-120:] or "file"
        place = self.folder / secrets.token_hex(8)
        place.mkdir(mode=0o700)
        size = 0
        try:
            with open(place / name, "wb") as f:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise TooLarge
                    f.write(chunk)
        except BaseException:
            shutil.rmtree(place, ignore_errors=True)
            raise
        return f"{place.name}/{name}"

    def attach(self, text: str, ids: list[str]) -> str:
        """The message with the files' paths added. Raises ValueError for an unknown file."""
        paths = [(self.folder / i).resolve() for i in ids]
        if any(not p.is_relative_to(self.folder) or not p.is_file() for p in paths):
            raise ValueError("An attached file is no longer there. Attach it again")
        if not paths:
            return text
        return "\n".join([text.strip() or "See the attached files.", "", MARK, *(f"- {p}" for p in paths)])
