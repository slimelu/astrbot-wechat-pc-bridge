import argparse
import json
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

from runtime import ROOT, STATE, db_root, protected
from wx_crypto.reader_snapshot import CONTACT, fingerprint, read_keys, snapshot

def contact_names(bot, contacts_db):
    if contacts_db is not None:
        path = Path(contacts_db).resolve()
        if not path.is_file():
            raise ValueError("找不到指定的联系人 SQLite 快照")
        connection = closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))
    else:
        root = db_root(bot)
        stamp = fingerprint(root / CONTACT), fingerprint(root / (CONTACT + "-wal"))
        connection = snapshot(root, CONTACT, read_keys(), stamp)
    with connection as db:
        return {row[0] for row in db.execute("SELECT username FROM contact")}


def configure(bot_wxid, owner_wxid=None, bot_self_id=1001, owner_id=1002, groups=None,
              *, contacts_db=None, identity_db=None):
    if (not isinstance(bot_wxid, str) or not bot_wxid.strip()
            or owner_wxid is not None and (not owner_wxid.strip() or owner_wxid == bot_wxid)):
        raise ValueError("请分别填写机器人和主人的微信身份")
    if min(bot_self_id, owner_id) <= 0 or bot_self_id == owner_id:
        raise ValueError("机器人与主人的 OneBot ID 须为不同的正整数")
    if (ROOT / "config.json").exists():
        raise FileExistsError("已有 config.json，请编辑现有配置")
    identity = (Path(identity_db) if identity_db is not None else STATE / "identity-map.sqlite3").resolve()
    if identity_db is not None and not identity.is_file():
        raise ValueError("找不到指定的身份映射库")
    mapped = identity.is_file()
    if not mapped and not owner_wxid:
        raise ValueError("首次配置请提供 --owner-wxid，或提供已授权的身份映射库")
    if contacts_db is not None or mapped:
        try:
            owners = contact_names(bot_wxid, contacts_db) - {bot_wxid}
        except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
            raise ValueError("联系人快照不可读，请提供 --contacts-db 或检查本机授权状态") from exc
        if owner_wxid:
            owners.intersection_update([owner_wxid])
        if mapped:
            with closing(sqlite3.connect(identity.as_uri() + "?mode=ro", uri=True)) as ids:
                ids.execute("PRAGMA temp_store=MEMORY")
                matches = ids.execute("SELECT identity FROM identities WHERE account=? AND kind='user'", (bot_wxid,))
                owners.intersection_update(row[0] for row in matches)
            if not owner_wxid:
                owners = {wxid for wxid in owners if wxid.startswith("wxid_")}
        if len(owners) != 1:
            raise ValueError("联系人中的主人身份无法唯一匹配，请核对 --owner-wxid 与映射库")
        owner_wxid = owners.pop()
    try:
        token = protected("vault.dpapi")["onebot_token"]
        if not isinstance(token, str) or not token.strip():
            raise ValueError("invalid_token")
        source = "现有 DPAPI vault"
    except (OSError, ValueError, KeyError, RuntimeError):
        token, source = secrets.token_urlsafe(36), "本地随机生成"
    template = Path(__file__).with_name("config.example.json")
    if not template.is_file():
        raise ValueError("请将随桥发布的 config.example.json 放回向导所在目录")
    config = json.loads(template.read_text(encoding="utf-8-sig"))
    config.update(bot_wxid=bot_wxid, bot_self_id=bot_self_id, owner_wxids={owner_wxid: owner_id},
                  allowed_groups=groups or [], ws_token=token)
    if STATE != ROOT / "data/state":
        config["state_dir"] = str(STATE)
    with (ROOT / "config.json").open("x", encoding="utf-8") as file:
        json.dump(config, file, ensure_ascii=False, indent=2)
        file.write("\n")
    print("本地配置已生成。Token 来源为" + source + "。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成本地桥接配置")
    parser.add_argument("--bot-wxid", required=True)
    parser.add_argument("--owner-wxid")
    parser.add_argument("--bot-self-id", type=int, required=True)
    parser.add_argument("--owner-id", type=int, required=True)
    parser.add_argument("--group", action="append", help="可重复指定微信内部群 ID")
    parser.add_argument("--contacts-db", type=Path, help="本机可读 SQLite 联系人快照")
    parser.add_argument("--identity-db", type=Path, help="已有的只读身份映射库")
    args = parser.parse_args()
    try:
        configure(args.bot_wxid, args.owner_wxid, args.bot_self_id, args.owner_id, args.group,
                  contacts_db=args.contacts_db, identity_db=args.identity_db)
    except (FileExistsError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, sqlite3.Error):
        parser.exit(2, "无法读写配置或读取身份映射库，请检查路径、权限与库结构。\n")
