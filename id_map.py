import sqlite3

FIRST_ID = 90_000_000_000_000

class IdMap:
    def __init__(self, path, config):
        self.first_id = config.get("id_map_start_id", FIRST_ID)
        self.db = sqlite3.connect(path)
        try:
            self._setup(config)
        except BaseException:
            self.db.close()
            raise

    def _setup(self, config):
        self.db.executescript("PRAGMA temp_store=MEMORY; PRAGMA journal_mode=WAL;")
        self.users = {**config.get("private_ids", {}), config["bot_wxid"]: config["bot_self_id"], **config["owner_wxids"]}
        self.fixed = {num: wxid for wxid, num in self.users.items()}
        self.reserved = set(self.fixed)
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
        self.configure_groups(config.get("group_ids", {}))
        if config["allowed_groups"]:
            self.to_num("group", config["allowed_groups"][0])

    def configure_groups(self, mapping, *, check_only=False):
        if len(set(mapping.values())) != len(mapping):
            raise ValueError("OneBot 编号重复")
        for peer, num in mapping.items():
            row = self.db.execute("SELECT kind,wxid FROM ids WHERE num=?", (num,)).fetchone()
            if num in self.fixed or row and row != ("group", peer):
                raise ValueError("OneBot 编号已被占用")
        if not check_only:
            with self.db:
                for peer, num in mapping.items():
                    self.db.execute("INSERT INTO ids(kind,wxid,num) VALUES ('group',?,?) "
                                    "ON CONFLICT(kind,wxid) DO UPDATE SET num=excluded.num", (peer, num))

    def to_num(self, kind, wxid):
        if kind == "user" and wxid in self.users:
            return self.users[wxid]
        with self.db:
            row = self.db.execute("SELECT num FROM ids WHERE kind=? AND wxid=?", (kind, wxid)).fetchone()
            if row:
                return row[0]
            largest = self.db.execute("SELECT MAX(num) FROM ids WHERE num>0").fetchone()[0] or 0
            num = max(largest + 1, self.first_id)
            while num in self.reserved:
                num += 1
            self.db.execute("INSERT INTO ids(num,kind,wxid) VALUES (?,?,?)", (num, kind, wxid))
            return num

    def quote_id(self, chat, server, *, create=True):
        # Negative IDs are reserved for source references with no retained message body.
        source = f"{chat}:{server}"
        if create:
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO ids SELECT COALESCE(MIN(num)-1,-1),'quote',?"
                                " FROM ids WHERE num<0", (source,))
        row = self.db.execute("SELECT num FROM ids WHERE kind='quote' AND wxid=?", (source,)).fetchone()
        return row[0] if row else None

    def to_wxid(self, kind, num_id):
        if kind == "user" and num_id in self.fixed:
            return self.fixed[num_id]
        row = self.db.execute("SELECT wxid FROM ids WHERE kind=? AND num=?", (kind, num_id)).fetchone()
        if not row or kind == "user" and row[0] in self.users and self.users[row[0]] != num_id:
            return None
        return row[0]
