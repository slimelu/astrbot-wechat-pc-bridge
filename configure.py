import argparse
import json
import secrets
import sqlite3
from contextlib import closing
from pathlib import Path

from runtime import ROOT, STATE, protected

def contact_names(contacts_db):
    path = Path(contacts_db).resolve()
    if not path.is_file():
        raise ValueError("找不到指定的联系人 SQLite 快照")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return {row[0] for row in db.execute("SELECT username FROM contact")}


def configure(bot_wxid, owner_wxid=None, bot_self_id=1001, owner_id=1002, groups=None,
              *, contacts_db=None):
    if (not isinstance(bot_wxid, str) or not bot_wxid.strip()
            or owner_wxid is not None and (not owner_wxid.strip() or owner_wxid == bot_wxid)):
        raise ValueError("请分别填写机器人和主人的微信身份")
    if min(bot_self_id, owner_id) <= 0 or bot_self_id == owner_id:
        raise ValueError("机器人与主人的 OneBot ID 须为不同的正整数")
    if (ROOT / "config.json").exists():
        raise FileExistsError("已有 config.json，请编辑现有配置")
    if not owner_wxid:
        raise ValueError("首次配置请提供 --owner-wxid")
    if contacts_db is not None:
        try:
            owners = contact_names(contacts_db)
        except (OSError, sqlite3.Error) as exc:
            raise ValueError("联系人快照不可读，请检查 --contacts-db") from exc
        if owner_wxid not in owners:
            raise ValueError("联系人中找不到主人，请核对 --owner-wxid")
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
    from dashboard_auth import private_write
    content = json.dumps(config, ensure_ascii=False, indent=2) + "\n"
    private_write(ROOT / "config.json", content.encode("utf-8"), create=True)
    print("本地配置已生成。Token 来源为" + source + "。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成本地桥接配置")
    parser.add_argument("--bot-wxid", required=True)
    parser.add_argument("--owner-wxid", required=True)
    parser.add_argument("--bot-self-id", type=int, required=True)
    parser.add_argument("--owner-id", type=int, required=True)
    parser.add_argument("--group", action="append", help="可重复指定微信内部群 ID")
    parser.add_argument("--contacts-db", type=Path, help="本机可读 SQLite 联系人快照")
    args = parser.parse_args()
    try:
        configure(args.bot_wxid, args.owner_wxid, args.bot_self_id, args.owner_id, args.group,
                  contacts_db=args.contacts_db)
    except (FileExistsError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    except (OSError, sqlite3.Error):
        parser.exit(2, "无法读写配置或联系人快照，请检查路径与权限。\n")
