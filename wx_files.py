"""Atomic writes for small bridge state files."""

from uuid import uuid4


def atomic_write(path, data, *, content_addressed=False):
    temporary = path.with_name(f".{uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        try:
            temporary.replace(path)
        except PermissionError:
            if not content_addressed or path.is_symlink() or not path.is_file():
                raise
            temporary.unlink(missing_ok=True)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
