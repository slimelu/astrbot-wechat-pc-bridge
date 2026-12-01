import argparse
import json
import secrets
import sqlite3
from contextlib import closing

from runtime import PRIVATE, ROOT, db_root, protected
from wx_crypto.reader_snapshot import CONTACT, fingerprint, read_keys, snapshot

def configure(bot_wxid, owner_wxid=None, bot_self_id=10000001, owner_id=10000003, groups=None):
    bot = bot_wxid
    root = db_root(bot)
    stamp = fingerprint(root / CONTACT), fingerprint(root / (CONTACT + "-wal"))
    identity = (PRIVATE / "state/identity-map.sqlite3").as_uri() + "?mode=ro"
    with snapshot(root, CONTACT, read_keys(), stamp) as contact, closing(sqlite3.connect(identity, uri=True)) as ids:
        ids.execute("PRAGMA temp_store=MEMORY")
        owners = [wxid for (wxid,) in contact.execute("SELECT username FROM contact")
                  if wxid != bot and (wxid == owner_wxid if owner_wxid else wxid.startswith("wxid_"))]
        mapped = [wxid for wxid in owners if ids.execute(
            "SELECT 1 FROM identities WHERE account=? AND kind='user' AND identity=?", (bot, wxid)).fetchone()]
    if len(mapped) != 1:
        raise RuntimeError("主人微信身份无法唯一匹配")
    try:
        token = protected("vault.dpapi")["onebot_token"]
        if not isinstance(token, str) or not token.strip():
            raise ValueError("invalid_token")
        source = "现有 DPAPI vault"
    except (OSError, ValueError, KeyError, RuntimeError):
        token, source = secrets.token_urlsafe(36), "本地随机生成"
    config = dict(bot_wxid=bot, bot_self_id=bot_self_id, owner_wxids={mapped[0]: owner_id},
                  allowed_groups=groups or [], ws_url="ws://127.0.0.1:23199/ws", ws_token=token,
                  poll_interval_sec=2.5, reply_window_sec=180.0, min_send_interval_sec=3.0, trigger_prefix="/wx ",
                  media_idle_sec=120.0, coalesce_window_sec=10)
    with (ROOT / "config.json").open("x", encoding="utf-8") as file:
        json.dump(config, file, ensure_ascii=False, indent=2)
        file.write("\n")
    print("主人身份交叉匹配成功，Token 来源：" + source)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成本地桥接配置")
    parser.add_argument("--bot-wxid", required=True)
    parser.add_argument("--owner-wxid")
    parser.add_argument("--bot-self-id", type=int, required=True)
    parser.add_argument("--owner-id", type=int, required=True)
    parser.add_argument("--group", action="append", help="可重复指定微信内部群 ID")
    args = parser.parse_args()
    configure(args.bot_wxid, args.owner_wxid, args.bot_self_id, args.owner_id, args.group)
