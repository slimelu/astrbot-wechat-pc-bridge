import sqlite3

FIRST_ID = 90_000_000_000_000

class IdMap:
    def __init__(self, path, config):
        self.first_id = config.get("id_map_start_id", FIRST_ID)
        self.db = sqlite3.connect(path)
        self.db.executescript("PRAGMA temp_store=MEMORY; PRAGMA journal_mode=WAL;")
        self.users = {config["bot_wxid"]: config["bot_self_id"], **config["owner_wxids"]}
        self.fixed = {num: wxid for wxid, num in self.users.items()}
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS ids (num INTEGER PRIMARY KEY, kind TEXT, wxid TEXT, UNIQUE(kind,wxid));
            CREATE TABLE IF NOT EXISTS private_acl (
                short_id INTEGER PRIMARY KEY AUTOINCREMENT, wxid TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK(status IN ('pending','approved','ignored')),
                nickname TEXT NOT NULL, remark TEXT NOT NULL,
                notified_at INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS seen (seq INTEGER PRIMARY KEY, source_key TEXT UNIQUE);
        """)
        if config["allowed_groups"]:
            self.to_num("group", config["allowed_groups"][0])

    def to_num(self, kind, wxid):
        if kind == "user" and wxid in self.users:
            return self.users[wxid]
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO ids SELECT COALESCE(MAX(num)+1,?),?,? FROM ids WHERE num>0",
                            (self.first_id, kind, wxid))
            return self.db.execute("SELECT num FROM ids WHERE kind=? AND wxid=?", (kind, wxid)).fetchone()[0]

    def quote_id(self, chat, server):
        # Negative IDs are reserved for source references with no retained message body.
        source = f"{chat}:{server}"
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO ids SELECT COALESCE(MIN(num)-1,-1),'quote',?"
                            " FROM ids WHERE num<0", (source,))
            return self.db.execute("SELECT num FROM ids WHERE kind='quote' AND wxid=?", (source,)).fetchone()[0]

    def to_wxid(self, kind, num_id):
        if kind == "user" and num_id in self.fixed:
            return self.fixed[num_id]
        row = self.db.execute("SELECT wxid FROM ids WHERE kind=? AND num=?", (kind, num_id)).fetchone()
        return row[0] if row else None
