"""Load one voice row from a scoped media snapshot and decode with pysilk."""

from io import BytesIO
import re
import sqlite3
import sys
import wave


MAX_SILK = 512 * 1024
HEADER = b"#!SILK_V3"


def voice_row(db, chat, server):
    columns = {row[1] for row in db.execute("PRAGMA table_info(Name2Id)")}
    field = next((name for name in ("user_name", "name", "username") if name in columns), None)
    if field is None:
        return None
    row = db.execute(f"""SELECT v.voice_data FROM VoiceInfo v
        JOIN Name2Id n ON n.rowid=v.chat_name_id
        WHERE n.{field}=? AND v.svr_id=? AND length(v.voice_data) BETWEEN 1 AND ?
        LIMIT 1""", (chat, server, MAX_SILK)).fetchone()
    return row[0] if row else None


def find_voice(root, chat, server):
    from wx_crypto.reader_snapshot import fingerprint, read_keys, snapshot

    if type(server) is not int or server <= 0:
        return None
    keys = read_keys()
    for name in sorted(keys):
        if not re.fullmatch(r"message/media_[0-9]+\.db", name):
            continue
        try:
            stamp = tuple(fingerprint(root / (name + suffix)) for suffix in ("", "-wal"))
            if stamp[0] is not None:
                with snapshot(root, name, keys, stamp) as db:
                    if raw := voice_row(db, chat, server):
                        return raw
        except (OSError, ValueError, sqlite3.Error):
            continue
    return None


def wav_bytes(raw):
    import pysilk

    raw = raw.removeprefix(b"\x02")
    if not raw.startswith(HEADER) or len(raw) > MAX_SILK:
        raise ValueError("invalid silk")
    pcm = BytesIO()
    pysilk.decode(BytesIO(raw), pcm, 16000)
    if not pcm.tell() or pcm.tell() > 16000 * 2 * 120:
        raise ValueError("invalid audio length")
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm.getvalue())
    return output.getvalue()


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(wav_bytes(sys.stdin.buffer.read(MAX_SILK + 1)))
    except Exception:
        sys.exit(1)
