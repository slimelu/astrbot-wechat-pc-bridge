"""Atomic writes for small bridge state files."""

from uuid import uuid4


def atomic_write(path, data):
    temporary = path.with_name(f".{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
