from tests.bridge_fixtures import peer_key, send_request
import asyncio
from collections import deque
from concurrent.futures import Future
from contextlib import closing, contextmanager, nullcontext
import ctypes
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch



from runtime import ROOT, TMP
from aiohttp import web
from bridge import Bridge
from id_map import FIRST_ID, IdMap
from wx_reader import CONTACT, MessageRow, Reader
from wx_sender import Sender, send_uia
import zstandard

GROUP = "10000001@chatroom"
BOT = "wxid_example_1"
OWNER = "wxid_example_4"
USER = "wxid_example_3"
CONFIG = dict(bot_wxid=BOT, bot_self_id=10000003, owner_wxids={OWNER: 10000001},
              allowed_groups=[GROUP], ws_token="test-bridge-token", poll_interval_sec=0.01,
              reply_window_sec=180.0, trigger_prefix="/wx ", bot_nickname="示例助手")
TABLE = "Msg_" + hashlib.md5(GROUP.encode()).hexdigest()
MENTION = f"<msgsource><atuserlist><![CDATA[{BOT}]]></atuserlist></msgsource>"

def fixture(db, sender=USER):
    db.executescript(f"""
        CREATE TABLE Name2Id (user_name TEXT);
        CREATE TABLE {TABLE} (local_id INTEGER PRIMARY KEY, sort_seq INTEGER, server_id INTEGER,
            local_type INTEGER, create_time INTEGER, real_sender_id INTEGER, message_content, compress_content, source);
    """)
    db.executemany("INSERT INTO Name2Id VALUES(?)", [(sender,), (BOT,)])
    return db

def add(db, seq, text, source="", age=0, sender=1, kind=1, server_id=None, compressed=""):
    db.execute(f"INSERT INTO {TABLE} VALUES(?,?,?,?,?,?,?,?,?)",
               (seq, seq * 100, server_id or seq, kind, int(time.time()) - age, sender, text, compressed, source))

class DatabaseTests(unittest.TestCase):
    def test_running_group_rename_updates_shared_title(self):
        from status_exporter import collect_targets, describe_windows

        group = "10000012@chatroom"
        table = "Msg_" + hashlib.md5(group.encode()).hexdigest()
        config = dict(CONFIG, allowed_groups=[group], group_map={group: {"title": "Old Group"}})
        with tempfile.TemporaryDirectory(dir=TMP) as directory:
            root = Path(directory)
            contact = root / CONTACT
            contact.parent.mkdir()
            contact.touch()
            wal = contact.with_name(contact.name + "-wal")
            shard = root / "message/message_0.db"
            shard.parent.mkdir()
            shard.touch()
            with closing(sqlite3.connect(":memory:")) as contacts, closing(sqlite3.connect(":memory:")) as messages:
                contacts.executescript("""
                    CREATE TABLE contact(id, username, remark, nick_name);
                    CREATE TABLE chat_room(id, username, owner);
                    CREATE TABLE chatroom_member(room_id, member_id);
                    CREATE TABLE private_acl(short_id, wxid, status, nickname, remark);
                """)
                contacts.execute("INSERT INTO contact VALUES(1, ?, '', 'Old Group')", (group,))
                messages.executescript(f"""
                    CREATE TABLE Name2Id(user_name);
                    CREATE TABLE {table}(local_id, sort_seq, server_id, local_type, create_time,
                        real_sender_id, message_content, compress_content, source);
                """)
                messages.execute("INSERT INTO Name2Id VALUES(?)", (USER,))
                reader = Reader(root, config)
                reader.points["message/message_0.db", group] = (0, 0)
                bridge = Bridge(config, IdMap(":memory:", config), reader, Mock())
                self.addCleanup(bridge.ids.db.close)
                with patch("wx_reader.snapshot", return_value=nullcontext(contacts)) as read:
                    reader.poll(contacts_only=True)
                    self.assertEqual(bridge.group_title(group), "Old Group")
                    self.assertEqual(bridge.ids.to_wxid("group", FIRST_ID), group)

                    template = """<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template>
                      <template>$username$修改群名为“$remark$”</template><link_list>
                      <link name="remark" type="link_plain"><plain>New Group</plain></link>
                      </link_list></content_template></sysmsgtemplate></sysmsg>"""
                    now = int(time.time())
                    messages.executemany(f"INSERT INTO {table} VALUES(?,?,?,?,?,?,?,?,?)", [
                        (1, 1, 1, 10000, now, 1, f"{group}:\n{template}", None, ""),
                        (2, 2, 2, 1, now, 1, "/wx still allowed", None, ""),
                    ])
                    def commit_contact_during_message_read(_root, name, *_):
                        if name == CONTACT:
                            return nullcontext(contacts)
                        contacts.execute("UPDATE contact SET nick_name='New Group'")
                        wal.write_bytes(b"first commit")
                        return nullcontext(messages)

                    with patch("wx_reader.snapshot", side_effect=commit_contact_during_message_read) as refresh:
                        events, commit = reader.poll()
                        commit()
                    self.assertEqual([call.args[1] for call in refresh.call_args_list],
                                     ["message/message_0.db", CONTACT])
                    self.assertEqual([event[1:2] for event in events], [(group,)])
                    self.assertEqual(bridge.group_title(group), "New Group")
                    targets, _ = collect_targets(config, reader, contacts)
                    self.assertEqual(describe_windows(targets, {"New Group": [True]}, 120)[0]["state"], "open")

                    # A delayed notice refreshes contacts without rolling back the title.
                    messages.execute(f"INSERT INTO {table} VALUES(3,3,3,10000,?,1,?,NULL,'')",
                                     (now, 'Someone changed the group name to "Obsolete Group"'))
                    shard.write_bytes(b"changed")
                    with patch("wx_reader.snapshot", side_effect=[nullcontext(messages), nullcontext(contacts)]) as refresh:
                        _, commit = reader.poll()
                        commit()
                    self.assertEqual(refresh.call_count, 2)
                    self.assertEqual(bridge.group_title(group), "New Group")

                    # A WAL-only change reloads contacts even without a rename notice.
                    contacts.execute("UPDATE contact SET remark='New Remark'")
                    wal.write_bytes(b"second commit")
                    reader.poll(contacts_only=True)
                    self.assertEqual(read.call_count, 2)
                    self.assertEqual(bridge.group_title(group), "New Remark")
                    self.assertEqual(bridge.ids.to_wxid("group", FIRST_ID), group)

    def test_readonly_baseline_and_contacts(self):
        with tempfile.TemporaryDirectory(dir=TMP) as folder:
            root = Path(folder)
            contacts = root / CONTACT
            contacts.parent.mkdir()
            shard = root / "message/message_0.db"
            shard.parent.mkdir()
            with closing(sqlite3.connect(contacts)) as db, db:
                db.executescript("""
                    CREATE TABLE contact(id, username, remark, nick_name);
                    CREATE TABLE chat_room(id, username, owner);
                    CREATE TABLE chatroom_member(room_id, member_id);
                """)
                db.executemany("INSERT INTO contact VALUES(?,?,?,?)", [
                    (1, GROUP, "", "Example Group"), (2, OWNER, "", "Example Owner"),
                ])
                db.execute("INSERT INTO chat_room VALUES(1,?,?)", (GROUP, OWNER))
                db.execute("INSERT INTO chatroom_member VALUES(1,2)")
            with closing(fixture(sqlite3.connect(shard))) as db, db:
                add(db, 1, "historical fixture", age=60)

            @contextmanager
            def open_readonly(folder, filename, *_):
                uri = (folder / filename).as_uri() + "?mode=ro"
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    db.execute("PRAGMA query_only=ON")
                    self.assertEqual(db.execute("PRAGMA quick_check").fetchone(), ("ok",))
                    self.assertEqual(db.execute("PRAGMA query_only").fetchone(), (1,))
                    yield db

            reader = Reader(root, CONFIG)
            with patch("wx_reader.snapshot", side_effect=open_readonly):
                events, commit = reader.poll()
                self.assertEqual(events, [])
                commit()
            self.assertEqual(reader.names[GROUP], "Example Group")
            self.assertEqual(reader.names[OWNER], "Example Owner")
            self.assertEqual(reader.members[GROUP], [OWNER])
            self.assertEqual(reader.points["message/message_0.db", GROUP], (1, 100))

    def test_persistent_ids_from_example_config(self):
        c = CONFIG
        with tempfile.TemporaryDirectory(dir=TMP) as folder:
            path = Path(folder) / "ids.sqlite3"
            ids = IdMap(path, c)
            with closing(ids.db):
                self.assertEqual(ids.db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
                self.assertEqual(ids.to_num("user", c["bot_wxid"]), 10000003)
                self.assertTrue(ids.to_wxid("user", 10000003) == c["bot_wxid"], "bot reverse lookup differs")
                for owner in c["owner_wxids"]:
                    self.assertEqual(ids.to_num("user", owner), 10000001)
                    self.assertTrue(ids.to_wxid("user", 10000001) == owner, "owner reverse lookup differs")
                self.assertEqual(ids.to_num("group", c["allowed_groups"][0]), FIRST_ID)
                number = ids.to_num("user", USER)
                self.assertGreaterEqual(number, FIRST_ID + 1)
            ids = IdMap(path, c)
            with closing(ids.db):
                self.assertEqual(ids.to_num("user", USER), number)
                self.assertEqual(ids.to_wxid("user", number), USER)
                self.assertTrue(ids.to_wxid("group", FIRST_ID) == c["allowed_groups"][0], "group reverse lookup differs")

    def test_watermarks_zstd_mentions_and_shard_scoped_senders(self):
        shard_a, shard_b = "message/message_0.db", "message/message_1.db"
        reader = Reader(TMP, CONFIG)
        reader.names[BOT] = "示例助手"
        other = "wxid_example_6"
        with closing(fixture(sqlite3.connect(":memory:"))) as a, closing(fixture(sqlite3.connect(":memory:"), other)) as b:
            add(a, 1, "/wx startup history")
            for db, shard in ((a, shard_a), (b, shard_b)):
                events, points, _ = reader.messages(db, shard)
                self.assertFalse(events)
                reader.points.update(points)
            payload = zstandard.ZstdCompressor().compress(f"{USER}:\n@示例助手\u2005你好".encode())
            add(a, 2, payload, MENTION)
            add(a, 3, "@示例助手 display only")
            add(a, 4, "/wx expired", age=30 * 60 + 1)
            add(a, 5, "/wx self", sender=2)
            add(b, 2, f"{other}:\n/wx 分片", age=11, server_id=20)
            add(b, 3, "", MENTION, age=11, kind=3, server_id=30)
            rows, points, _ = reader.messages(a, shard_a)
            self.assertEqual([row[1:3] + row[4:6] for row in rows],
                             [(GROUP, USER, "你好", (BOT,)), (GROUP, USER, "@示例助手 display only", ()), (GROUP, USER, "expired", (BOT,))])
            reader.points.update(points)
            with patch.object(reader, "cached_group_image", return_value=None):
                rows, _, _ = reader.messages(b, shard_b)
            self.assertEqual([row[1:3] + row[4:6] for row in rows],
                             [(GROUP, other, "分片", (BOT,)), (GROUP, other, "[图片]", (BOT,))])
            self.assertEqual(reader.messages(a, shard_a)[0], [])

    def test_pending_group_image_delivers_once_before_later_text(self):
        from datetime import datetime

        for ready in (True, False):
            with (self.subTest(ready=ready), tempfile.TemporaryDirectory(dir=TMP) as folder,
                  closing(fixture(sqlite3.connect(":memory:"))) as db):
                root = Path(folder) / "db_storage"
                path = root / "message/message_0.db"
                path.parent.mkdir(parents=True)
                path.touch()
                shard = "message/message_0.db"
                now = int(time.time())
                reader = Reader(root, CONFIG)
                reader.points[shard, GROUP] = (0, 0)
                digest = hashlib.md5(MediaTests.JPG).hexdigest()
                add(db, 1, "first", age=2)
                add(db, 2, f'<img md5="{digest}"/>', age=2, kind=3)
                add(db, 3, "later", age=2)
                created = db.execute(f"SELECT create_time FROM {TABLE} WHERE local_id=2").fetchone()[0]
                job = Future()
                with (patch("wx_reader.snapshot", side_effect=lambda *_: nullcontext(db)) as read,
                      patch("wx_reader.GROUP_MEDIA_WAIT", 0),
                      patch.object(reader.group_media_pool, "submit", return_value=job),
                      patch("wx_reader.media_keys", return_value={}),
                      patch("wx_media.DATA", Path(folder) / "bridge_data")):
                    rows, commit = reader.poll()
                    self.assertEqual([row[4] for row in rows], ["first"])
                    commit()
                    self.assertEqual(reader.points[shard, GROUP], (3, 300))
                    self.assertIn(shard, reader.stamps)
                    self.assertEqual(len(reader.group_media_pending), 2)
                    reads = read.call_count
                    media = None
                    if ready:
                        month = datetime.fromtimestamp(created).strftime("%Y-%m")
                        image = Path(folder) / "msg/attach" / TABLE[4:] / month / "Img" / (digest + "_h.dat")
                        image.parent.mkdir(parents=True)
                        image.write_bytes(bytes(b ^ 0x14 for b in MediaTests.JPG))
                        media = reader.cached_group_image(TABLE[4:], (created, f'<img md5="{digest}"/>', None, None))
                    job.set_result(media)
                    rows, commit = reader.poll()
                    self.assertEqual(read.call_count, reads)
                    self.assertEqual([row[4] for row in rows], ["" if ready else "[图片]", "later"])
                    if ready:
                        self.assertEqual(rows[0][8].read_bytes(), MediaTests.JPG)
                    commit()
                    self.assertEqual(reader.points[shard, GROUP], (3, 300))
                    self.assertIn(shard, reader.stamps)
                    self.assertEqual(reader.group_media_pending, {})
                    self.assertFalse(reader.poll()[0])

    def test_shard_warning_is_deduplicated_until_success(self):
        with tempfile.TemporaryDirectory(dir=TMP) as folder, closing(fixture(sqlite3.connect(":memory:"))) as db:
            root = Path(folder)
            path = root / "message/message_1.db"
            path.parent.mkdir()
            path.touch()
            reader = Reader(root, CONFIG)
            with (patch("wx_reader.snapshot", side_effect=KeyError) as read,
                  patch("wx_reader.logging.warning") as warn):
                reader.poll()
                reader.poll()
                warn.assert_called_once()
                read.side_effect = None
                read.return_value = nullcontext(db)
                reader.poll()[1]()
                path.write_bytes(b"new snapshot")
                read.side_effect = KeyError
                reader.poll()
                self.assertEqual(warn.call_count, 2)

    def test_only_changed_shards_are_read_and_failure_is_retried(self):
        with tempfile.TemporaryDirectory(dir=TMP) as folder:
            root = Path(folder)
            (root / "message").mkdir()
            files = [root / "message" / name for name in ("message_0.db", "message_1.db", "message_fts.db")]
            for path in files:
                path.write_bytes(b"a")
            reader = Reader(root, CONFIG)
            def plaintext(*_):
                return closing(fixture(sqlite3.connect(":memory:")))
            with patch("wx_reader.read_keys", return_value={}), patch("wx_reader.snapshot", side_effect=plaintext) as read:
                reader.poll()[1]()
                self.assertEqual([call.args[1] for call in read.call_args_list], ["message/message_0.db", "message/message_1.db"])
                read.reset_mock()
                reader.poll()
                read.assert_not_called()
                files[1].with_suffix(".db-wal").write_bytes(b"change")
                read.side_effect = ValueError("concurrent write")
                self.assertEqual(reader.poll()[0], [])
                read.side_effect = plaintext
                reader.poll()[1]()
                self.assertEqual([call.args[1] for call in read.call_args_list], ["message/message_1.db"] * 2)

    def test_first_successful_snapshot_buffers_post_boot_rows_until_committed(self):
        with tempfile.TemporaryDirectory(dir=TMP) as folder, closing(fixture(sqlite3.connect(":memory:"))) as db:
            from contextlib import nullcontext

            root = Path(folder)
            shard = root / "message/message_0.db"
            shard.parent.mkdir()
            shard.touch()
            now = int(time.time())
            with patch("wx_reader.time.time", return_value=now - 5):
                reader = Reader(root, CONFIG)
            add(db, 1, "/wx history", age=10)
            add(db, 2, "/wx after boot")
            with patch("wx_reader.snapshot", side_effect=[ValueError("snapshot_changed"), nullcontext(db),
                                                         nullcontext(db), nullcontext(db)]):
                self.assertFalse(reader.poll()[0])
                self.assertFalse(reader.poll()[0])
                add(db, 3, "/wx same-second new")
                rows, commit = reader.poll()
                self.assertEqual([row.text for row in rows], ["same-second new"])
                self.assertFalse(reader.points)
                self.assertFalse(reader.stamps)
                replay, commit = reader.poll()
                self.assertEqual(replay, rows)
                commit()
                self.assertEqual(reader.points[("message/message_0.db", GROUP)], (3, 300))
                self.assertFalse(reader.poll()[0])

    def test_message_with_large_zstd_window_and_size_limit(self):
        reader = Reader(TMP, CONFIG)
        compressor = zstandard.ZstdCompressor(write_content_size=False)
        data = b"/wx " + b"a" * 1_048_572
        result = reader.trigger(USER, compressor.compress(data), "")
        self.assertIsNotNone(result)
        self.assertEqual(len(result[0]), len(data) - 4)
        self.assertIsNone(reader.trigger(USER, compressor.compress(data + b"a"), ""))

    def test_contacts_keep_owner_even_without_membership_row(self):
        reader = Reader(TMP, CONFIG)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE contact (id, username, remark, nick_name);
                CREATE TABLE chat_room (id, username, owner);
                CREATE TABLE chatroom_member (room_id, member_id);
            """)
            db.execute("INSERT INTO chat_room VALUES (1,?,?)", (GROUP, USER))
            reader.contacts(db)
        self.assertEqual(reader.owners[GROUP], USER)
        self.assertEqual(reader.members[GROUP], [USER])

    def test_configure_ignores_retired_identity_database(self):
        import configure

        with tempfile.TemporaryDirectory(dir=TMP) as folder:
            root = Path(folder)
            state = root / "state"
            state.mkdir()
            (state / "identity-map.sqlite3").write_bytes(b"retired")
            with (patch.object(configure, "ROOT", root),
                  patch.object(configure, "protected", return_value={"onebot_token": CONFIG["ws_token"]}),
                  patch("builtins.print")):
                with self.assertRaisesRegex(ValueError, "--owner-wxid"):
                    configure.configure(BOT)
                configure.configure(BOT, OWNER)
            generated = json.loads((root / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(list(generated["owner_wxids"]), [OWNER])

def timeout_after(started, *, budget=None):
    """Expire the actual shield only after the worker reaches its test checkpoint."""
    wait = asyncio.wait_for

    async def expire(job, timeout):
        if budget is not None:
            assert timeout < budget
        assert await asyncio.to_thread(started.wait, 2)
        return await wait(job, 0)

    return patch("asyncio.wait_for", new=expire)


class WebSocketTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnected_poll_and_partial_batch_failure_retry(self):
        rows = [MessageRow(f"source-{i}", GROUP, USER, int(time.time()), str(i)) for i in range(3)]
        commit = Mock()
        reader = Mock(owners={}, cards={}, names={BOT: "示例助手", USER: "成员"},
                      display_name=lambda wxid, *_: wxid, poll=Mock(return_value=(rows, commit)))
        failed = asyncio.Event()
        first = Mock(closed=False)
        sent = []

        async def send_then_disconnect(event):
            if event["raw_message"] == "0":
                self.assertIn(peer_key(bridge, GROUP), bridge.inbound)
                self.assertNotIn(event["message_id"], bridge.cache)
                seed = int.from_bytes(hashlib.blake2b(b"source-0", digest_size=6).digest(), "big")
                sent.append((event["message_id"], bridge.message_id(seed)))
                return
            first.closed = True
            failed.set()
            raise ConnectionResetError

        first.send_json = AsyncMock(side_effect=send_then_disconnect)
        ids = IdMap(":memory:", CONFIG)
        with closing(ids.db):
            with ids.db:
                ids.db.executemany("INSERT INTO seen(source_key) VALUES (?)",
                                   [(f"old-{i}",) for i in range(2000)])
            bridge = Bridge(CONFIG, ids, reader, Mock())
            polled = asyncio.Event()
            loop = asyncio.get_running_loop()

            def poll():
                loop.call_soon_threadsafe(polled.set)
                return rows, commit

            reader.poll.side_effect = poll
            task = asyncio.create_task(bridge.poll())
            try:
                await asyncio.wait_for(polled.wait(), 2)
                reader.poll.assert_called()
                commit.assert_not_called()
                bridge.ws = first
                await asyncio.wait_for(failed.wait(), 2)
                commit.assert_not_called()
                self.assertEqual(len(bridge.seen), 2000)
                self.assertEqual(list(bridge.seen)[-1], "source-0")
                inbound_id, concurrent_id = sent[0]
                self.assertIn(inbound_id, bridge.cache)
                self.assertNotEqual(inbound_id, concurrent_id)
                self.assertIn(peer_key(bridge, GROUP), bridge.inbound)

                completed = asyncio.Event()
                commit.side_effect = completed.set
                next_ws = Mock(closed=False, send_json=AsyncMock())
                bridge.ws = next_ws
                await asyncio.wait_for(completed.wait(), 2)
                self.assertEqual([call.args[0]["raw_message"] for call in next_ws.send_json.await_args_list],
                                 ["1", "2"])
                self.assertEqual(len(bridge.seen), 2000)
                self.assertEqual(list(bridge.seen)[-3:], ["source-0", "source-1", "source-2"])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @patch("wx_desktop.start_input_monitor", new=lambda: None)
    @patch("wx_desktop.stop_input_monitor", new=lambda: None)
    @patch("bridge.account_pids", new=lambda _: (set(), {}))
    @patch("wx_desktop.status_voice", new=lambda *_: (False, "virtual_mic_unavailable"))
    async def test_websocket_handshake_queries_events_and_group_replies(self):
        class MockReader(Reader):
            names = {BOT: "示例助手", USER: "成员", GROUP: "Fixture Group"}
            members = {GROUP: [USER]}
            owners = {GROUP: USER}
            cards = {}
            nicknames = {BOT: "示例助手", USER: "成员"}
            remarks = {}
            batches = deque()

            def __init__(self):
                pass

            def poll(self, contacts_only=False):
                return (self.batches.popleft() if not contacts_only and self.batches else []), lambda: None

        reader, requests, sent = MockReader(), asyncio.Queue(), []
        def worker(_, group, title, text, active):
            if not active():
                raise AssertionError("send expired")
            sent.append((group, title, text))
            return True

        async def endpoint(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await requests.put((ws, dict(request.headers)))
            try:
                while not ws.closed:
                    await asyncio.sleep(0.005)
            finally:
                await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/ws", endpoint)
        server = web.AppRunner(app, shutdown_timeout=0.15)
        await server.setup()
        site = web.TCPSite(server, "127.0.0.1", 0)
        await site.start()
        port = server.addresses[0][1]
        with tempfile.TemporaryDirectory(dir=TMP) as folder:
            path = Path(folder) / "state.sqlite3"
            c = {**CONFIG, "ws_url": f"ws://127.0.0.1:{port}/ws"}
            ids = IdMap(path, c)
            with closing(ids.db):
                bridge = Bridge(c, ids, reader, Sender(TMP, 0, worker))
                task = asyncio.create_task(bridge.run())
                try:
                    ws, headers = await asyncio.wait_for(requests.get(), 4)
                    self.assertTrue(headers.get("Authorization") == "Bearer " + c["ws_token"], "incorrect authorization")
                    self.assertEqual(headers["X-Self-ID"], "10000003")
                    self.assertEqual(headers["X-Client-Role"], "Universal")
                    await self.exercise(ws, bridge, reader, sent)
                    row = ids.db.execute("SELECT source_key FROM seen").fetchone()
                    self.assertEqual(row, ("source-test",))
                    await ws.close()
                    again, _ = await asyncio.wait_for(requests.get(), 4)
                    self.assertEqual((await asyncio.wait_for(again.receive_json(), 4))["sub_type"], "connect")
                    await again.send_json(dict(action="get_status", echo="reconnected"))
                    self.assertEqual((await asyncio.wait_for(again.receive_json(), 4))["echo"], "reconnected")
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    await server.cleanup()
            ids = IdMap(path, c)
            with closing(ids.db):
                self.assertIn("source-test", Bridge(c, ids, reader, Sender(TMP, 0, worker)).seen)

    async def exercise(self, ws, bridge, reader, sent):
        async def recv():
            return await asyncio.wait_for(ws.receive_json(), 4)

        sequence = 0
        async def call(action, params=None, code=0):
            nonlocal sequence
            sequence += 1
            await ws.send_json(dict(action=action, params=params, echo=sequence))
            response = await recv()
            self.assertEqual((response["echo"], response["retcode"]), (sequence, code), action)
            return response["data"]

        self.assertEqual((await recv())["sub_type"], "connect")
        target = dict(group_id=str(FIRST_ID), message="晚安")
        await call("send_group_msg", target, 1403)
        await call("send_private_msg", dict(user_id=1, message="私聊"), 1403)
        await call("send_group_msg", dict(group_id=FIRST_ID + 10, message="其他群"), 1403)
        self.assertEqual((await call("get_login_info"))["user_id"], 10000003)
        self.assertEqual((await call("get_login_info", {"group_id": None}))["user_id"], 10000003)
        self.assertEqual((await call("get_group_list"))[0]["group_id"], FIRST_ID)
        self.assertEqual((await call("get_group_info", target))["group_name"], "Fixture Group")
        self.assertTrue((await call("get_status"))["online"])
        self.assertEqual(await call("get_version_info"),
                         dict(app_name="WeChatBridge", app_version="1.6.0", protocol_version="v11"))
        self.assertEqual(await call("get_friend_list"), [])
        await call("unsupported_action", code=1404)
        await ws.send_str("{")
        self.assertEqual((await recv())["retcode"], 1400)
        message = MessageRow("source-test", GROUP, USER, int(time.time()), "你好", (BOT,))
        reader.batches.append([message, message])
        event = await recv()
        self.assertEqual(event["self_id"], 10000003)
        self.assertEqual(event["post_type"], "message")
        self.assertEqual(event["sender"]["role"], "owner")
        self.assertTrue(1 <= event["message_id"] <= 2_147_483_647)
        self.assertEqual(event["message"], [dict(type="at", data=dict(qq="10000003")),
                                            dict(type="text", data=dict(text="你好"))])
        self.assertEqual(await call("get_msg", dict(message_id=event["message_id"])), event)
        member = dict(group_id=FIRST_ID, user_id=event["user_id"])
        self.assertEqual((await call("get_group_member_list", member))[0]["role"], "owner")
        info = await call("get_group_member_info", member)
        self.assertEqual((info["nickname"], info["role"]), ("成员", "owner"))
        self.assertEqual((await call("get_stranger_info", member))["nickname"], "成员")
        sent_id = (await call("send_msg", {**target, "message_type": "group", "message": "  @a\rb\nc  "}))["message_id"]
        self.assertTrue(1 <= sent_id <= 2_147_483_647)
        self.assertEqual((await call("get_msg", {"message_id": sent_id}))["group_id"], FIRST_ID)
        self.assertEqual(sent[-1], (GROUP, "Fixture Group", "＠a\r\nb\r\nc"))
        nodes = [dict(type="node", data=dict(content="@A")),
                 dict(type="node", data=dict(content=[dict(type="text", data=dict(text="B" * 1600))]))]
        await call("send_group_forward_msg", dict(group_id=FIRST_ID, messages=nodes))
        self.assertEqual("".join(part[2] for part in sent[1:]).replace("\r\n", ""), "＠A" + "B" * 1600)
        mentions = [dict(type="at", data=dict(qq=event["user_id"])), dict(type="at", data=dict(qq="all")),
                    dict(type="text", data=dict(text="请确认"))]
        await call("send_group_msg", {**target, "message": mentions})
        self.assertEqual(sent[-1][2], "＠成员 ＠全体成员 请确认")
        bridge.inbound[peer_key(bridge, GROUP)] -= 181
        await call("send_group_msg", target, 1403)
        self.assertGreaterEqual(len(sent), 3)

    async def test_sender_timeout_after_enter_submission_is_not_retriable(self):
        submitted, released = threading.Event(), threading.Event()
        sender = Sender(TMP, 0)

        def worker(active):
            self.assertTrue(active.submitting())
            submitted.set()
            released.wait(2)
            return True

        try:
            with timeout_after(submitted):
                self.assertTrue(await sender.run_worker(worker, time.monotonic() + 3, timeout=2))
            self.assertTrue(submitted.is_set())
            self.assertTrue(sender.worker_busy())
        finally:
            released.set()
            await sender.pending

    async def test_sender_failure_and_timeout_do_not_retry(self):
        calls, started, released = [], threading.Event(), threading.Event()
        def worker(_, group, title, text, active):
            calls.append(text)
            if text == "failure":
                raise OSError
            if text == "timeout":
                started.set()
                released.wait(3)
                self.assertFalse(active())
            return True
        sender = Sender(TMP, 0, worker)
        until = time.monotonic() + 5
        sender.timeout = 1
        self.assertFalse(await sender.send(GROUP, "Fixture Group", "failure", until))
        try:
            with timeout_after(started):
                self.assertFalse(await sender.send(GROUP, "Fixture Group", "timeout", until))
            self.assertFalse(await sender.send(GROUP, "Fixture Group", "still working", until))
        finally:
            released.set()
            await sender.pending
        self.assertTrue(await sender.send(GROUP, "Fixture Group", "ok", until))
        self.assertEqual(calls, ["failure", "timeout", "ok"])

class UiaTests(unittest.TestCase):
    def test_toolhelp_enumerates_weixin_and_closes_snapshot(self):
        import wx_sender as sender

        kernel = Mock()
        entries = iter([("Weixin.EXE", 100, 1), ("other.exe", 101, 100), ("weixin.exe", 102, 100)])

        def advance(handle, ref):
            self.assertEqual(handle, 0x123456789)
            row = ref._obj
            self.assertEqual(row.dwSize, ctypes.sizeof(row))
            entry = next(entries, None)
            if entry is None:
                ctypes.set_last_error(18)
                return False
            row.szExeFile, row.th32ProcessID, row.th32ParentProcessID = entry
            return True

        kernel.CreateToolhelp32Snapshot.return_value = 0x123456789
        kernel.Process32FirstW.side_effect = kernel.Process32NextW.side_effect = advance
        with patch.object(sender, "kernel32", kernel):
            self.assertEqual(sender._weixin_parents(), {100: 1, 102: 100})
        kernel.CreateToolhelp32Snapshot.assert_called_once_with(2, 0)
        kernel.CloseHandle.assert_called_once_with(0x123456789)

    def test_group_window_rechecks_account_ownership_each_send(self):
        from types import SimpleNamespace
        import wx_sender as sender

        children = [SimpleNamespace(ProcessId=10, NativeWindowHandle=90, IsOffscreen=False,
                                    AutomationId="ChatSingleWindow" + GROUP)]
        desktop = SimpleNamespace(GetChildren=lambda: children)
        with (patch.object(sender, "account_pids", side_effect=lambda _: (
                  {children[0].ProcessId}, {children[0].ProcessId: 0})) as find,
              patch.object(sender.auto, "GetRootControl", return_value=desktop),
              patch.object(sender.user32, "IsIconic", return_value=False),
              patch.object(sender.user32, "IsWindowVisible", return_value=True)):
            self.assertEqual(sender.find_group_window(TMP, GROUP, "")[0], 90)
            self.assertEqual(sender.find_group_window(TMP, GROUP, "")[0], 90)
            self.assertEqual(find.call_count, 2)
            children[0].ProcessId, children[0].NativeWindowHandle = 20, 91
            self.assertEqual(sender.find_group_window(TMP, GROUP, "")[0], 91)
            self.assertEqual(find.call_count, 3)

    def test_postmessage_types_surrogate_pair_together_without_clicking(self):
        import wx_sender

        trace = []

        def client_rect(_, rect):
            rect._obj.right, rect._obj.bottom = 500, 400
            return True

        def post(_, message, value, coordinates):
            trace.append((message, value))
            return True

        with (patch.object(wx_sender, "_FOCUSED_HWNDS", {123: None}),
              patch.object(wx_sender.user32, "GetForegroundWindow", return_value=0),
              patch.object(wx_sender, "_idle_for_post", return_value=True),
              patch.object(wx_sender, "_db_stamp", return_value=[]),
              patch.object(wx_sender.user32, "GetClientRect", side_effect=client_rect),
              patch.object(wx_sender.user32, "GetDpiForWindow", return_value=96),
              patch.object(wx_sender.user32, "SetThreadDpiAwarenessContext", return_value=None),
              patch.object(wx_sender.user32, "PostMessageW", side_effect=post),
              patch.object(wx_sender.time, "sleep", side_effect=lambda sec: trace.append(("sleep", sec))),
              self.assertLogs(level="WARNING")):
            self.assertTrue(wx_sender.send_postmessage(TMP, 123, "A🐋B", lambda: True))
        self.assertEqual([value for msg, value in trace if msg == 0x0102], [65, 0xD83D, 0xDC0B, 66])
        high = trace.index((0x0102, 0xD83D))
        self.assertEqual(trace[high + 1], (0x0102, 0xDC0B))
        for sleep in (trace[high - 1], trace[high + 2]):
            self.assertEqual(sleep[0], "sleep")
            self.assertTrue(0.008 <= sleep[1] <= 0.020)
        enter = trace.index((0x0100, 13))
        self.assertEqual(trace[enter - 1][0], "sleep")
        self.assertTrue(0.18 <= trace[enter - 1][1] <= 0.40)
        self.assertEqual(trace.count((0x0100, 13)), 1)
        self.assertEqual(trace.count((0x0101, 13)), 1)
        self.assertFalse(any(msg in (0x0200, 0x0201, 0x0202) for msg, _ in trace))

    @patch("wx_desktop.human_input_stamp", new=lambda **_: 1)
    @patch("wx_sender._idle_for_post", new=lambda _: True)
    def test_target_account_has_priority_and_draft_is_never_overwritten(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import Mock
        import wx_sender as sender

        root = lambda pid, aid, name: SimpleNamespace(
            ProcessId=pid, NativeWindowHandle=pid, AutomationId=aid, Name=name, IsOffscreen=False)
        exact = root(1, "ChatSingleWindow" + GROUP, "Fixture Group")
        sibling = root(2, "", "Fixture Group")
        wrong_account = root(3, exact.AutomationId, "Fixture Group")
        desktop = SimpleNamespace(GetChildren=lambda: [wrong_account, sibling, exact])
        value = Mock(IsReadOnly=False, Value="")
        value.SetValue.side_effect = lambda text: setattr(value, "Value", text)
        invoke = Mock()
        edit = Mock(IsEnabled=True, IsOffscreen=False)
        edit.GetValuePattern.return_value = value
        button = Mock(IsEnabled=True, IsOffscreen=False)
        button.GetInvokePattern.return_value = invoke
        with (patch.object(sender, "account_pids", return_value=({1}, {1: 0, 2: 1})),
              patch.object(sender.auto, "UIAutomationInitializerInThread", return_value=nullcontext()),
              patch.object(sender.auto, "GetRootControl", return_value=desktop),
              patch.object(sender.user32, "IsIconic", return_value=False),
              patch.object(sender.user32, "IsWindowVisible", return_value=True),
              patch.object(sender, "_native_chat_windows", return_value=[]),
              patch.object(sender, "controls", return_value=([edit], [button])) as controls):
            self.assertTrue(send_uia(TMP, GROUP, "Fixture Group", "validated", lambda: True))
            controls.assert_called_once_with(exact)
            value.SetValue.assert_called_once_with("validated")
            invoke.Invoke.assert_called_once()
            value.Value = "手工草稿"
            with self.assertRaisesRegex(RuntimeError, "已有草稿"):
                send_uia(TMP, GROUP, "Fixture Group", "discard", lambda: True)
            self.assertEqual(value.Value, "手工草稿")
            value.SetValue.assert_called_once()
            invoke.Invoke.assert_called_once()

            value.Value = ""
            clock = iter([True, False])
            with self.assertRaisesRegex(RuntimeError, "已跳过"):
                send_uia(TMP, GROUP, "Fixture Group", "expired after edit", lambda: next(clock))
            invoke.Invoke.assert_called_once()
            self.assertEqual(value.Value, "")

            def take_over_draft():
                if value.Value:
                    value.Value = "新的手工草稿"
                    return False
                return True

            with self.assertRaisesRegex(RuntimeError, "已跳过"):
                send_uia(TMP, GROUP, "Fixture Group", "replaced draft", take_over_draft)
            self.assertEqual(value.Value, "新的手工草稿")

            value.Value = ""
            invoke.Invoke.side_effect = OSError("unknown delivery result")
            with self.assertRaises(OSError):
                send_uia(TMP, GROUP, "Fixture Group", "already invoked", lambda: True)
            self.assertEqual(value.Value, "already invoked")

            invoke.Invoke.reset_mock()
            desktop.GetChildren = lambda: [wrong_account, sibling]
            controls.reset_mock()
            with self.assertRaisesRegex(RuntimeError, "独立窗口"):
                send_uia(TMP, GROUP, "Fixture Group", "same name", lambda: True)
            controls.assert_not_called()
            invoke.Invoke.assert_not_called()

            titled_qt = SimpleNamespace(ProcessId=1, NativeWindowHandle=105, AutomationId="",
                                        ClassName="Qt51514QWindowIcon", Name="Fixture Group", IsOffscreen=False)
            titled_qt.ProcessId = 2
            desktop.GetChildren = lambda: [wrong_account, titled_qt]
            with self.assertRaises(sender.WindowMissing):
                send_uia(TMP, GROUP, "Fixture Group", "unproven sibling", lambda: True)
            titled_qt.ProcessId = 1
            controls.return_value = ([], [])
            with (patch.object(sender, "send_postmessage", return_value=True) as post_fn,
                  patch.object(sender, "_native_chat_windows", return_value=[(105, 1, "Fixture Group", True)]) as native,
                  patch.object(sender, "window_matches", return_value=False) as matches):
                self.assertTrue(send_uia(TMP, GROUP, "Fixture Group", "fallback msg", lambda: True))
                post_fn.assert_called_once()
                self.assertEqual(post_fn.call_args.args[:3], (TMP, 105, "fallback msg"))
                self.assertFalse(post_fn.call_args.kwargs["target_valid"]())
                matches.assert_called_once_with(unittest.mock.ANY, 105, 1, "Fixture Group")
                self.assertTrue(post_fn.call_args.kwargs["target_ready"]())
                native.return_value.append((106, 2, "Fixture Group", False))
                with self.assertRaises(sender.WindowMissing):
                    post_fn.call_args.kwargs["target_ready"]()
                with self.assertRaises(sender.WindowMissing):
                    send_uia(TMP, GROUP, "Fixture Group", "duplicate hidden window", lambda: True)
                post_fn.assert_called_once()
                with self.assertRaisesRegex(RuntimeError, "独立窗口"):
                    send_uia(TMP, GROUP, None, "ambiguous title", lambda: True)

    def test_minimized_title_only_window_requires_unique_holder_and_rechecks_after_restore(self):
        from types import SimpleNamespace
        import wx_desktop as wx_media
        import wx_sender as sender

        title = "fixture chat"
        window = SimpleNamespace(ProcessId=9, NativeWindowHandle=22, Name=title,
                                 AutomationId="", ClassName="Qt51514QWindowIcon", IsOffscreen=False)
        desktop = Mock()
        desktop.GetChildren.return_value = [window]
        native = [(22, 9, title, False)]
        win = Mock()
        win.GetForegroundWindow.return_value = 50
        win.IsIconic.side_effect = [True, True, False]
        win.IsWindowVisible.return_value = True
        with (patch.object(sender.auto, "UIAutomationInitializerInThread", nullcontext),
              patch.object(sender.auto, "GetRootControl", return_value=desktop),
              patch.object(sender.auto, "ControlFromHandle", return_value=window),
              patch.object(sender, "account_pids", return_value=({9}, {9: 0, 10: 9})),
              patch.object(sender, "_native_chat_windows", return_value=native),
              patch.object(sender, "window_matches", return_value=True),
              patch.object(sender, "user32", win),
              patch.object(wx_media, "pc_is_truly_idle", return_value=(True, "idle")) as idle,
              patch.object(wx_media, "_keyboard_idle", return_value=True)):
            native.append((23, 10, title, True))
            self.assertFalse(sender.reopen_chat(TMP, GROUP, title, 120, lambda: True))
            win.ShowWindow.assert_not_called()
            native.pop()

            def idle_with_duplicate(_):
                native.append((23, 10, title, True))
                return True, "idle"

            idle.side_effect = idle_with_duplicate
            self.assertFalse(sender.reopen_chat(TMP, GROUP, title, 120, lambda: True))
            win.ShowWindow.assert_not_called()
            native.pop()
            idle.side_effect = None
            self.assertEqual(sender.reopen_chat(TMP, GROUP, title, 120, lambda: True), (22, 9))
            win.ShowWindow.assert_called_once_with(22, 4)
            win.SetForegroundWindow.assert_not_called()
            self.assertFalse(sender.check_restored((22, window, False), (22, 10), title))

    def test_send_failure_streak_and_exception_redaction(self):
        from wx_sender import SendFailure

        async def scenario():
            worker = Mock(side_effect=[RuntimeError("private fixture"), False,
                                       SendFailure("微信输入框已有草稿，已跳过"), True])
            sender = Sender(TMP, 0, worker)
            until = time.monotonic() + 15
            with self.assertNoLogs(level="WARNING"):
                self.assertFalse(await sender.send(GROUP, "fixture", "text", 0))
            self.assertEqual(sender.consecutive_send_failures, 0)
            worker.assert_not_called()
            with self.assertLogs(level="WARNING") as captured:
                for count in range(1, 4):
                    self.assertFalse(await sender.send(GROUP, "fixture", "text", until))
                    self.assertEqual(sender.consecutive_send_failures, count)
                self.assertIn("已有草稿", sender.last_error)
            self.assertEqual(sum("微信连续发送失败" in line for line in captured.output), 1)
            self.assertNotIn("private fixture", "\n".join(captured.output))
            self.assertTrue(await sender.send(GROUP, "fixture", "text", until))
            self.assertEqual((sender.last_error, sender.consecutive_send_failures), ("", 0))

        asyncio.run(scenario())



class ReaderV11Tests(unittest.TestCase):
    def test_merged_record_direct_and_quoted_with_limits_and_no_nested_recursion(self):
        from xml.sax.saxutils import escape

        reader = Reader(TMP, CONFIG)
        record = ("<recordinfo><datalist><dataitem><datatype>1</datatype><sourcename>甲</sourcename>"
                  "<datadesc>" + "长" * 250 + "  文本</datadesc></dataitem>"
                  "<dataitem><datatype>2</datatype></dataitem>"
                  "<dataitem><datatype>17</datatype><datalist><dataitem><datatype>1</datatype>"
                  "<datadesc>不可展开</datadesc></dataitem></datalist></dataitem></datalist></recordinfo>")
        app = f"<appmsg><type>19</type><title>讨论</title><recorditem>{escape(record)}</recorditem></appmsg>"
        expected = "[合并转发：讨论]\n甲：" + "长" * 250 + " 文本\n群友：[图片]\n群友：[聊天记录]"
        self.assertEqual(reader.trigger(USER, app, MENTION, 49), (expected, (BOT,), ""))
        quoted = ("<appmsg><type>57</type><title>/wx 总结</title><refermsg><type>49</type><svrid>25</svrid>"
                  f"<content>{escape(app)}</content></refermsg></appmsg>")
        self.assertEqual(reader.trigger(USER, quoted, "", 49), ("总结", (BOT,), "25", ("", 0, expected), False))
        unsafe = app.replace(escape(record), escape('<!DOCTYPE recordinfo SYSTEM "urn:fixture">' + record))
        self.assertEqual(reader.trigger(USER, unsafe, "", 49)[0], "[合并转发：讨论]")
        from wx_reader import chat_record, xml_node
        self.assertEqual(chat_record(xml_node(app, "appmsg"), "讨论", limit_items=1, limit_chars=25),
                         expected[:24] + "…")

    def test_voice_transcript_and_fallback_are_read_from_shard(self):
        reader = Reader(TMP, CONFIG)
        reader.points["shard", GROUP] = (0, 0)
        with closing(fixture(sqlite3.connect(":memory:"))) as db:
            add(db, 1, '<msg><voicetrans transtext="  你好  "/></msg>', MENTION, kind=34)
            add(db, 2, None, kind=34)
            self.assertEqual([row[4:6] for row in reader.messages(db, "shard")[0]],
                             [("[语音：你好]", (BOT,)), ("[语音消息]", ())])

    def test_contact_cards_skip_empty_and_broken_records(self):
        def field(tag, payload):
            return bytes((tag, len(payload))) + payload

        def room_member(user, card):
            return field(10, field(10, user.encode()) + field(18, card.encode()) + b"\x18\x01")

        reader = Reader(TMP, CONFIG)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE contact (id, username, remark, nick_name);
                CREATE TABLE chat_room (id, username, owner, ext_buffer);
                CREATE TABLE chatroom_member (room_id, member_id);
            """)
            valid = (field(10, b"\x0a\xff") + room_member(USER, " 群昵称 ")
                     + room_member(OWNER, "   ") + field(10, field(10, BOT.encode())))
            db.executemany("INSERT INTO chat_room VALUES (?,?,?,?)", [
                (1, GROUP, USER, valid), (2, "10000006@chatroom", "", None),
                (3, "10000005@chatroom", "", b"\x0a\x80"), (4, "10000007@chatroom", "", b""),
            ])
            reader.contacts(db)
        self.assertEqual(getattr(reader, "cards", {}), {(GROUP, USER): "群昵称"})
        self.assertEqual(reader.owners, {GROUP: USER})

    def test_composite_quotes_and_cards_trigger_only_on_current_message(self):
        def app(fields):
            return f"<msg><appmsg>{fields}</appmsg></msg>"

        link = "https://video.example/video/BVfixture?a=1&b=2"
        from xml.sax.saxutils import escape
        nested = app(f"<type>5</type><title>视频</title><des>简介</des><url>{escape(link)}</url>")
        ref = f"<type>49</type><svrid>60000000001</svrid><displayname>群友甲</displayname>"
        ref += f"<content>{escape(USER + chr(58) + chr(10) + nested)}</content>"
        old_text = "<type>1</type><chatusr>群友乙</chatusr><content>/wx @示例助手 旧消息</content>"
        reader = Reader(TMP, CONFIG)
        reader.points[("shard", GROUP)] = (0, 0)
        with closing(fixture(sqlite3.connect(":memory:"))) as db:
            quote = app(f"<title>@示例助手 /wx 讲讲</title><refermsg>{ref}</refermsg>")
            compressed = zstandard.ZstdCompressor().compress(f"{USER}:\n{quote}".encode())
            add(db, 1, "", MENTION, kind=(57 << 32) | 49, server_id=60000000002, compressed=compressed)
            add(db, 2, app(f"<type>57</type><title>看看</title><refermsg>{old_text}</refermsg>"),
                kind=49)
            add(db, 3, app(f"<type>57</type><title>/wx 概括</title><refermsg>{old_text}</refermsg>"), kind=49)
            add(db, 4, nested, kind=(5 << 32) | 49)
            add(db, 5, nested, MENTION, kind=(5 << 32) | 49)
            add(db, 6, app("<type>33</type><title>/wx 小工具</title><url>weixin://sample</url>"), kind=49)
            add(db, 7, app("<type>4</type><title>/wx 网页</title><url>file:///sample</url>"
                           "<dataurl>https://example.com/read</dataurl>"), kind=49)
            add(db, 8, app("<title>/wx 无类型</title><type>坏值</type>"), kind=49)
            add(db, 9, "<!DOCTYPE msg>" + nested, MENTION, kind=49)
            add(db, 10, "<msg><appmsg>", MENTION, kind=49)
            add(db, 11, "/wx 字段缺失", kind=None)
            rows, _, _ = reader.messages(db, "shard")
        card = f"[分享: 视频] {link} 简介"

        self.assertEqual([row[4:8] for row in rows], [
            ("讲讲", (BOT,), 60000000002, "60000000001"),
            ("看看", (), 2, ""),
            ("概括", (BOT,), 3, ""),
            (card, (), 4, ""),
            (card, (BOT,), 5, ""),
            ("[小程序：小工具]", (BOT,), 6, ""),
            ("[分享: 网页] https://example.com/read", (BOT,), 7, ""),
        ])
        self.assertEqual(rows[0][9], ("", 0, card))

    def test_prefix_strips_once_and_preserves_typed_at(self):
        reader = Reader(TMP, CONFIG)
        reader.names[BOT] = "机器人"
        self.assertEqual(reader.trigger(USER, "/wx /wx 原样", MENTION)[:2], ("/wx 原样", (BOT,)))
        self.assertEqual(reader.trigger(USER, "/wx ", "")[:2], ("", (BOT,)))
        quote = "<msg><appmsg><title>/wx @机器人 解释</title><type>57</type><refermsg>"
        quote += "<type>1</type><content>旧</content></refermsg></appmsg></msg>"
        self.assertEqual(reader.trigger(USER, quote, "", 49)[:2], ("@机器人 解释", (BOT,)))

    def test_emoji_and_quotes_without_reference_id(self):
        reader = Reader(TMP, CONFIG)
        reader.points[("shard", GROUP)] = (0, 0)
        with closing(fixture(sqlite3.connect(":memory:"))) as db:
            add(db, 1, '<msg><emoji meaning=" 打招呼 " caption="备用"/></msg>', MENTION, kind=47)
            add(db, 2, '<emoji meaning=" " caption="再见"/>', MENTION, kind=47)
            add(db, 3, "<emoji/>", MENTION, kind=47)
            add(db, 4, '<emoji meaning="/wx 旧内容"/>', kind=47)
            for seq, ref_type in enumerate(((4 << 32) | 3, 47), 5):
                add(db, seq, "<msg><appmsg><type>57</type><title>/wx 这个</title><refermsg>"
                    f"<type>{ref_type}</type></refermsg></appmsg></msg>", kind=49)
            rows, _, _ = reader.messages(db, "shard")
        self.assertEqual([row[4] for row in rows], [
            "[动画表情：打招呼]", "[动画表情：再见]", "[动画表情]", "[动画表情：/wx 旧内容]",
            "这个", "这个",
        ])


class DeliveryV11Tests(unittest.IsolatedAsyncioTestCase):
    async def test_sender_resolves_and_rechecks_title_after_queueing(self):
        group = "10000012@chatroom"
        reader = Reader(TMP, CONFIG)
        reader.names = {group: "Old Group"}
        observed = []

        def send(_root, group, title, text, active):
            observed.append((group, title, text, active()))
            reader.names = {group: "Renamed Again"}
            return active()

        sender = Sender(TMP, 0, worker=send)
        async with sender.lock:
            task = asyncio.create_task(sender.send(
                group, lambda: reader.unique_title(group), "hello", time.monotonic() + 10))
            await asyncio.sleep(0)
            reader.names = {group: "New Group"}
        self.assertFalse(await task)
        self.assertEqual(observed, [(group, "New Group", "hello", True)])

    async def test_image_job_checks_the_new_title_after_waiting_for_send_lock(self):
        group = "10000012@chatroom"
        config = dict(CONFIG, allowed_groups=[group])
        reader = Reader(TMP, config)
        reader.names = {group: "Old Group"}
        sender = Sender(TMP, 0)
        ids = IdMap(":memory:", config)
        self.addCleanup(ids.db.close)
        bridge = Bridge(config, ids, reader, sender)
        bridge.inbound[peer_key(bridge, group)] = time.monotonic()
        observed = []

        def send(_root, _group, title, _paths, _idle, active):
            observed.append((title, active()))
            reader.names = {group: "Renamed Again"}
            return active(), "window_changed"

        with (patch.object(sender, "send_images_with_recovery", side_effect=send),
              patch("wx_desktop.check_send_idle", return_value=(True, "idle")),
              patch("wx_media.materialize_images", return_value=[TMP / "fixture.jpg"])):
            async with sender.lock:
                request = send_request(bridge, group, [{"type": "image", "data": {"file": "fixture.jpg"}}])
                task = asyncio.create_task(bridge.send_action(request))
                await asyncio.sleep(0)
                reader.names = {group: "New Group"}
            self.assertEqual((await task)["retcode"], 1500)
        self.assertEqual(observed, [("New Group", True)])

    def bridge_for(self, config=None, reader=None, sent=True):
        config = {**CONFIG, **(config or {})}
        ids = IdMap(":memory:", config)
        self.addCleanup(ids.db.close)
        return Bridge(config, ids, reader or Reader(TMP, config), Mock(send=AsyncMock(return_value=sent)))

    async def test_card_used_in_member_info_and_outgoing_at(self):
        from aiohttp import WSMsgType

        reader = Reader(TMP, CONFIG)
        reader.nicknames[USER], reader.members[GROUP], reader.cards = "昵称", [USER], {(GROUP, USER): "群昵称"}
        bridge = self.bridge_for(reader=reader)
        bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
        group_id, user_id = bridge.ids.to_num("group", GROUP), bridge.ids.to_num("user", USER)
        self.assertEqual(bridge.member(GROUP, USER)["card"], "群昵称")
        frame = Mock(type=WSMsgType.TEXT)
        frame.json.return_value = dict(action="send_group_msg", echo=1, params=dict(
            group_id=group_id, message=[dict(type="at", data=dict(qq=user_id)), dict(type="text", data=dict(text="你好"))]))

        request = frame.json()
        self.assertEqual((await bridge.send_action(request))["retcode"], 0)
        reader.cards.clear()
        self.assertEqual((await bridge.send_action(request))["retcode"], 0)
        self.assertEqual([call.args[2] for call in bridge.sender.send.await_args_list],
                         ["＠群昵称 你好", "＠昵称 你好"])

    async def test_reply_to_own_message_does_not_add_mention(self):
        bridge = self.bridge_for()
        bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
        bridge.remember(bridge.message(91, GROUP, BOT, int(time.time()), "前一条",
                                       post_type="message_sent"))
        request = send_request(bridge, GROUP, [
            {"type": "reply", "data": {"id": "91"}},
            {"type": "text", "data": {"text": "补充"}},
        ])
        self.assertEqual((await bridge.send_action(request))["retcode"], 0)
        self.assertEqual(bridge.sender.send.await_args.args[2], "补充")

    async def test_poll_maps_server_reply_and_expires_mapping_with_cache(self):
        now = int(time.time())
        ref_id = 60_000_000_001
        summary = "[引用 群友：旧消息]\n新问题"
        rows = [
            MessageRow("original", GROUP, USER, now, "原消息", (), ref_id),
            MessageRow("matched", GROUP, USER, now, summary, (BOT,), ref_id + 1, str(ref_id)),
            MessageRow("unmatched", GROUP, USER, now, summary, (), ref_id + 2, str(ref_id + 99)),
        ]
        committed, reported = asyncio.Event(), []
        reader = Reader(TMP, CONFIG)
        bridge = self.bridge_for(reader=reader)
        async def record(event):
            reported.append(event)
        with patch.object(reader, "poll", return_value=(rows, committed.set)):
            bridge.ws = Mock(closed=False, send_json=AsyncMock(side_effect=record))
            task = asyncio.create_task(bridge.poll())
            try:
                await asyncio.wait_for(committed.wait(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        first, hit, miss = reported
        self.assertEqual(hit["message"][0], dict(type="reply", data=dict(id=str(first["message_id"]))))
        self.assertEqual(hit["message"][-1]["data"]["text"], summary)
        self.assertEqual(miss["message"][-1], dict(type="text", data=dict(text=summary)))
        self.assertEqual(miss["message"][0]["type"], "reply")
        self.assertEqual(bridge.server_ids[(GROUP, str(ref_id))], first["message_id"])
        from bridge import CACHE_LIMIT
        for seed in range(CACHE_LIMIT):
            bridge.remember(bridge.message(bridge.message_id(seed), GROUP, BOT, now, "发送"))
        self.assertNotIn(first["message_id"], bridge.cache)
        self.assertFalse(bridge.server_ids)

    async def report_rows(self, bridge, rows):
        sent, committed = [], asyncio.Event()

        async def record(event):
            sent.append(event)

        with patch.object(bridge.reader, "poll", return_value=(rows, committed.set)):
            bridge.ws = Mock(closed=False, send_json=AsyncMock(side_effect=record))
            task = asyncio.create_task(bridge.poll())
            try:
                await asyncio.wait_for(committed.wait(), 1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        return sent

    async def test_group_context_and_all_mention_targets(self):
        bridge = self.bridge_for()
        reader = bridge.reader
        reader.points["shard", GROUP] = (0, 0)
        reader.nicknames.update({BOT: "示例助手", OWNER: "昵称B"})
        reader.cards[GROUP, OWNER] = "成员B"
        def at_list(*users):
            return f"<msgsource><atuserlist>{','.join(users)}</atuserlist></msgsource>"

        image = TMP / "fixture.jpg"
        with closing(fixture(sqlite3.connect(":memory:"))) as db:
            add(db, 1, "闲聊")
            add(db, 2, "@示例助手 手打")
            add(db, 3, "看看腿\u2005@成员B", at_list(OWNER))
            add(db, 4, "发张自拍呗@示例助手\u2005", MENTION)
            add(db, 5, "先@昵称B 再@所有人\u2005@示例助手 说", at_list(OWNER, "notify@all", BOT, OWNER))
            add(db, 6, "@示例助手\u2005", MENTION)
            add(db, 7, " \u2005 ")
            add(db, 8, "", kind=3)
            add(db, 9, "", age=11, kind=3)
            add(db, 10, '<emoji caption="挥手"/>', kind=47)
            for seq, kind in enumerate((4, 5, 33, 36, 6), 11):
                add(db, seq, f"<appmsg><type>{kind}</type><title>卡片</title></appmsg>", kind=49)
            with patch.object(reader, "cached_group_image", side_effect=[image, None]):
                rows, _, _ = reader.messages(db, "shard")

        def text(body):
            return dict(type="text", data=dict(text=body))

        def at(qq):
            return dict(type="at", data=dict(qq=str(qq)))

        bot_at, owner_at = at(CONFIG["bot_self_id"]), at(CONFIG["owner_wxids"][OWNER])
        self.assertEqual([event["message"] for event in await self.report_rows(bridge, rows)], [
            [text("闲聊")], [text("@示例助手 手打")], [owner_at, text("看看腿")],
            [bot_at, text("发张自拍呗")], [owner_at, at("all"), bot_at, text("先 再 说")],
            [bot_at], [dict(type="image", data=dict(file=image.as_uri()))], [text("[图片]")],
            [text("[动画表情：挥手]")], [text("[分享卡片：卡片]")], [text("[分享卡片：卡片]")],
            [text("[小程序：卡片]")], [text("[小程序：卡片]")], [text("[文件]")],
        ])

    async def test_robot_quote_reconstructs_get_msg_after_restart(self):
        for mode in ("same_shard", "other_shard", "xml", "unknown_sender"):
            with self.subTest(mode=mode), closing(fixture(sqlite3.connect(":memory:"))) as db, \
                 closing(fixture(sqlite3.connect(":memory:"))) as history:
                bridge = self.bridge_for()
                reader = bridge.reader
                reader.points["shard", GROUP] = (0, 0)
                self.assertFalse(bridge.cache)
                self.assertNotIn(BOT, reader.members.get(GROUP, ()))
                ref_stamp = int(time.time()) - 300
                db_hit = mode in ("same_shard", "other_shard")
                if db_hit:
                    where = db if mode == "same_shard" else history
                    add(where, 1, "机器人旧话", sender=2, server_id=800, age=300)
                    ref_stamp = where.execute(f"SELECT create_time FROM {TABLE}").fetchone()[0]
                sender = USER if db_hit else (BOT if mode == "xml" else "")
                xml_stamp = ref_stamp - 10 if db_hit else ref_stamp
                add(db, 2, f"<appmsg><type>57</type><title>再说一次</title><refermsg>"
                    f"<type>1</type><svrid>800</svrid><fromusr>{sender}</fromusr>"
                    f"<chatusr>{GROUP}</chatusr><createtime>{xml_stamp}</createtime>"
                    "<content>机器人旧话</content></refermsg></appmsg>", kind=49)
                with (patch.object(reader, "shards", return_value=["shard", "history"] if mode == "other_shard" else []),
                      patch.dict(reader.keys, {"history": ""}),
                      patch("wx_reader.snapshot", return_value=nullcontext(history))):
                    rows, _, _ = reader.messages(db, "shard")
                event, = await self.report_rows(bridge, rows)
                reply, question = event["message"]
                self.assertEqual(reply["type"], "reply")
                original = bridge.query_events("get_msg", {"message_id": int(reply["data"]["id"])})
                self.assertEqual(original["sender"]["user_id"], 0 if mode == "unknown_sender" else CONFIG["bot_self_id"])
                self.assertEqual(original["time"], ref_stamp)
                self.assertEqual(original["message"], [dict(type="text", data=dict(text="机器人旧话"))])
                self.assertEqual(question, dict(type="text", data=dict(text="再说一次")))

    async def responses(self, bridge, entries, *, stagger=False):
        queue, replies = asyncio.Queue(), asyncio.Queue()
        ws = Mock(send_json=AsyncMock(side_effect=replies.put_nowait))
        task = asyncio.create_task(bridge.deliver(ws, queue))
        try:
            for echo, chat, until, body, *old in entries:
                key = peer_key(bridge, chat)
                bridge.inbound[key] = until - bridge.c.get("reply_window_sec", 180.0)
                content = ([
                    segment for kind, value in old[0]
                    for segment in ([{"type": "text", "data": {"text": value}}] if kind == "text" else
                                    [{"type": "image", "data": {"file": path}} for path in value])
                ] if old else body)
                queue.put_nowait(bridge.queue_send(send_request(bridge, chat, content, echo=echo)))
                if stagger:
                    await asyncio.sleep(0.005)
            return [await asyncio.wait_for(replies.get(), 1) for _ in entries]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_queued_requests_preserve_fifo(self):
        bridge = self.bridge_for(dict(coalesce_window_sec=0.10, max_sends_per_5min=5))
        until, other = time.monotonic() + 5, "10000011@chatroom"
        bridge.c = {**bridge.c, "allowed_groups": [GROUP, other]}
        rows = [(i, group, until, body) for i, (group, body) in enumerate([
            (GROUP, "一"), (GROUP, "二"), (GROUP, "三"), (other, "四"), (GROUP, "五"),
        ])]
        replies = await self.responses(bridge, rows, stagger=True)
        self.assertEqual([call.args[:3:2] for call in bridge.sender.send.await_args_list],
                         [(GROUP, "一"), (GROUP, "二"), (GROUP, "三"), (other, "四"), (GROUP, "五")])
        self.assertEqual([(r["echo"], r["retcode"]) for r in replies], [(i, 0) for i in range(5)])
        self.assertEqual(len({r["data"]["message_id"] for r in replies}), 5)
        self.assertIn(replies[0]["data"]["message_id"], bridge.cache)

    async def test_rate_limit_is_shared_across_groups(self):
        bridge = self.bridge_for(dict(coalesce_window_sec=0.02, max_sends_per_5min=2))
        until, other = time.monotonic() + 5, "10000011@chatroom"
        rows = [(1, GROUP, until, "甲"), (2, GROUP, until, "乙"),
                (3, other, until, "丙"), (4, other, until, "丁")]
        bridge.c = {**bridge.c, "allowed_groups": [GROUP, other]}
        replies = await self.responses(bridge, rows)
        self.assertEqual([r["retcode"] for r in replies], [0, 0, 1403, 1403])
        self.assertEqual(bridge.sender.send.await_count, 2)

    async def test_expired_request_is_excluded_and_failed_requests_preserve_echo(self):
        bridge = self.bridge_for(dict(coalesce_window_sec=0.02), sent=False)
        now = time.monotonic()
        replies = await self.responses(bridge, [
            (1, GROUP, now + 5, "一"), (2, GROUP, now + 5, "二"), (3, GROUP, now - 1, "过期"),
        ])
        self.assertEqual([call.args[2] for call in bridge.sender.send.await_args_list], ["一", "二"])
        self.assertEqual([(r["echo"], r["retcode"]) for r in replies], [(1, 1500), (2, 1500), (3, 1403)])

    async def test_each_rate_window_rejects_and_recovers(self):
        for setting, window in (("5min", 300), ("hour", 3600), ("day", 86400)):
            with self.subTest(setting=setting):
                bridge = self.bridge_for(dict(coalesce_window_sec=0, **{"max_sends_per_" + setting: 1}))
                with patch("bridge.monotonic", return_value=100_000.0) as clock:
                    future = clock() + window + 30
                    rows = [(1, GROUP, future, "一"), (2, GROUP, future, "二")]
                    replies = await self.responses(bridge, rows)
                    clock.return_value += window - 1
                    still_limited = await self.responses(bridge, [(3, GROUP, future, "三")])
                    bridge.sender.send.assert_awaited_once()
                    clock.return_value += 1
                    recovered = await self.responses(bridge, [(4, GROUP, future, "四")])
                self.assertEqual([r["retcode"] for r in replies], [0, 1403])
                self.assertEqual(still_limited[0]["retcode"], 1403)
                self.assertEqual(recovered[0]["retcode"], 0)
                self.assertEqual(bridge.sender.send.await_count, 2)

    async def test_sender_preserves_url_and_renders_at(self):
        worker = Mock(return_value=True)
        sender = Sender(TMP, 0, worker)
        self.assertTrue(await sender.send(GROUP, "群", "@朋友 https://video.example/video/BVfixture?q=1.2 "
                                         "http://example.org/@clip?ref=a@fixture.example#part.2 看HTTP://Example.org:8443/a(b)（附件a.b）", time.monotonic() + 5))
        self.assertEqual(worker.call_args.args[3],
                         "＠朋友 https://video.example/video/BVfixture?q=1.2 http://example.org/@clip?ref=a@fixture.example#part.2 看HTTP://Example.org:8443/a(b)（附件a.b）")

    async def test_blind_review_regressions(self):
        import wx_sender

        reader = Reader(TMP, CONFIG)
        reader.points[("shard", GROUP)] = (0, 0)
        direct_xml = ("<msg><appmsg><type>57</type><title>/wx 读这个</title><refermsg><type>49</type>"
                      "<displayname>甲</displayname><content><msg><appmsg><type>5</type><title>大写协议</title>"
                      "<url>HTTPS://Example.COM/p</url></appmsg></msg></content></refermsg></appmsg></msg>")
        zstd_payload = zstandard.ZstdCompressor().compress(f"{USER}:\n{direct_xml}".encode())
        with closing(fixture(sqlite3.connect(":memory:"))) as db:
            add(db, 1, f"{USER}:\n ", kind=49, server_id=901, compressed=zstd_payload)
            rows, _, _ = reader.messages(db, "shard")
        self.assertEqual(rows[0].text, "读这个")

        null_cfg_bridge = self.bridge_for(dict(coalesce_window_sec=None))
        self.assertEqual(await self.responses(null_cfg_bridge, [(9, GROUP, time.monotonic() + 0.02, "null配置")]),
                         [dict(status="ok", retcode=0, data=unittest.mock.ANY, echo=9, message="")])

        bridge = self.bridge_for(dict(coalesce_window_sec=0, max_sends_per_5min=1))
        now = int(time.time())
        oldest = bridge.message(bridge.message_id(1), GROUP, USER, now, "最老原文")
        bridge.remember(oldest, GROUP, 7001)
        for seed in range(2, 201):
            bridge.remember(bridge.message(bridge.message_id(seed), GROUP, USER, now, f"填充{seed}"), GROUP, 7000 + seed)
        self.assertEqual(len(bridge.cache), 200)
        reply_event = bridge.message(bridge.message_id(999), GROUP, USER, now, "引用最老", reply_svrid="7001")
        bridge.remember(reply_event, GROUP, 9999)
        self.assertEqual(reply_event["message"][0], dict(type="reply", data=dict(id=str(oldest["message_id"]))))
        self.assertIsNotNone(bridge.query_events("get_msg", dict(message_id=oldest["message_id"])))

        until = time.monotonic() + 5
        bridge.sender.send = AsyncMock(side_effect=[False, True])
        first_fail = await self.responses(bridge, [(1, GROUP, until, "失败不扣配额")])
        second_ok = await self.responses(bridge, [(2, GROUP, until, "恢复发送")])
        self.assertEqual((first_fail[0]["retcode"], second_ok[0]["retcode"]), (1500, 0))

        bridge2 = self.bridge_for(dict(coalesce_window_sec=0, max_sends_per_5min=5))
        split_url = "甲" * 1498 + "https://split.example.org/path"
        await self.responses(bridge2, [(1, GROUP, until, split_url)])
        sent = [call.args[2] for call in bridge2.sender.send.await_args_list]
        self.assertEqual("".join(sent), split_url)
        self.assertTrue(any("https://split.example.org/path" in part for part in sent))

        posted = []
        active_seq = iter([True, True, False])
        with (patch.object(wx_sender, "_FOCUSED_HWNDS", {123: None}),
              patch.object(wx_sender.user32, "GetForegroundWindow", return_value=0),
              patch.object(wx_sender, "_idle_for_post", return_value=True),
              patch.object(wx_sender, "_db_stamp", return_value=[]),
              patch.object(wx_sender.user32, "GetClientRect",
                           side_effect=lambda _, r: setattr(r._obj, "right", 500) or setattr(r._obj, "bottom", 400) or True),
              patch.object(wx_sender.user32, "GetDpiForWindow", return_value=96),
              patch.object(wx_sender.user32, "SetThreadDpiAwarenessContext", return_value=None),
              patch.object(wx_sender.user32, "PostMessageW", side_effect=lambda _, m, v, l: posted.append((m, v)) or True),
              patch.object(wx_sender.time, "sleep"),
              self.assertLogs(level="WARNING")):
            self.assertFalse(wx_sender.send_postmessage(TMP, 123, "AB", lambda: next(active_seq)))
        self.assertEqual([v for m, v in posted if m == 0x0102], [65])
        self.assertEqual(posted.count((0x0100, 0x08)), 1)
        self.assertEqual(posted.count((0x0100, 0x0D)), 0)

    async def test_pure_media_failure_keeps_later_text_moving(self):
        from aiohttp import WSMsgType

        bridge = self.bridge_for(dict(coalesce_window_sec=0.08, max_sends_per_5min=2))
        bridge.sender.lock = asyncio.Lock()
        bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
        group_id = bridge.ids.to_num("group", GROUP)
        replies = []
        ws_out = Mock(send_json=AsyncMock(side_effect=replies.append))

        def mk_frame(echo, message):
            f = Mock(type=WSMsgType.TEXT)
            f.json.return_value = dict(action="send_group_msg", echo=echo, params=dict(group_id=group_id, message=message))
            return f

        async def frames():
            yield mk_frame(2, [dict(type="image", data=dict(file="base64://AAAA"))])
            yield mk_frame(1, [dict(type="text", data=dict(text="早呀"))])
            yield mk_frame(3, [dict(type="text", data=dict(text="今天吃啥"))])
            yield mk_frame(4, [dict(type="record", data=dict(file="fixture"))])

        class Stream:
            send_json = ws_out.send_json

            def __aiter__(self):
                return frames()

        queue = asyncio.Queue()
        deliv = asyncio.create_task(bridge.deliver(ws_out, queue))
        try:
            with patch("wx_desktop.check_send_idle", return_value=(False, "input_active")):
                await bridge.receive(Stream(), queue)
                async with asyncio.timeout(1):
                    while len(replies) < 4:
                        await asyncio.sleep(0.01)
        finally:
            deliv.cancel()
            await asyncio.gather(deliv, return_exceptions=True)

        by_echo = {r["echo"]: r["retcode"] for r in replies}
        self.assertEqual(by_echo, {1: 0, 2: 1500, 3: 0, 4: 1400})
        self.assertEqual([c.args[2] for c in bridge.sender.send.await_args_list], ["早呀", "今天吃啥"])

    async def test_sender_adds_positive_jitter_only_when_interval_is_enabled(self):
        for interval, expected in ((3.0, 4.5), (0.0, 0.0)):
            sender = Sender(TMP, interval, Mock(return_value=True))
            now = time.monotonic()
            sender.last[GROUP] = now
            with (patch("wx_sender.random.uniform", return_value=1.5),
                  patch("wx_sender.asyncio.sleep", new_callable=AsyncMock) as sleep):
                self.assertTrue(await sender.send(GROUP, "群", "测试", now + 20))
            pauses = sum(call.args[0] for call in sleep.await_args_list)
            self.assertAlmostEqual(pauses, expected, delta=0.05)

    async def test_busy_images_fail_all_actions_without_touching_quota(self):
        from aiohttp import WSMsgType
        from contextlib import ExitStack
        import wx_desktop as media

        bridge = self.bridge_for()
        bridge.sender.lock = asyncio.Lock()
        bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
        bridge.sends.append(time.monotonic())
        group_id = bridge.ids.to_num("group", GROUP)
        segment = dict(type="image", data=dict(file="base64://AAAA"))
        cases = [
            ("_keyboard_idle", False), ("_display_required", True), ("_gamepad_active", True),
            ("_audio_peak", 0.016), ("_foreground_blocked", "fullscreen_window"),
            ("_foreground_blocked", "screen_locked"),
        ]
        for echo, (sensor, value) in enumerate(cases):
            action = ("send_group_msg", "send_msg", "send_group_forward_msg")[echo % 3]
            params = dict(group_id=group_id, message=[segment],
                          messages=[dict(type="node", data=dict(content=[segment]))])
            frame = Mock(type=WSMsgType.TEXT)
            frame.json.return_value = dict(action=action, echo=echo, params=params)

            async def frames():
                yield frame

            class Stream:
                __aiter__ = staticmethod(frames)
                send_json = AsyncMock()

            stream, queue = Stream(), asyncio.Queue()
            with self.subTest(sensor=sensor, value=value), ExitStack() as stack:
                base = {"_keyboard_idle": True, "_display_required": False, "_gamepad_active": False,
                        "_audio_peak": 0.0, "_foreground_blocked": None, "_notification_blocked": None}
                for name, result in base.items():
                    stack.enter_context(patch.object(media, name, return_value=value if name == sensor else result))
                desktop = stack.enter_context(patch.object(media, "user32"))
                quota = stack.enter_context(patch.object(bridge, "rate_check"))
                await bridge.receive(stream, queue)
                stream.send_json.assert_not_awaited()
                responses = [await bridge.send_action(queue.get_nowait())]
                self.assertEqual(responses[0]["retcode"], 1500)
                self.assertEqual(responses[0]["echo"], echo)
                self.assertEqual(responses[0]["data"], {})
                self.assertFalse(any(term in responses[0]["message"] for term in
                                     ("timeout", "timed out", "eof", "disconnect", "reset")))
                self.assertFalse(desktop.mock_calls)
                quota.assert_not_called()
                self.assertEqual(len(bridge.sends), 1)

    @patch("wx_desktop.human_input_stamp", new=lambda **_: 1)
    @patch("wx_desktop._notification_blocked", return_value=None)
    async def test_dropfiles_paste_counts_only_success_and_restores_desktop(self, _notification):
        from aiohttp import WSMsgType
        from base64 import b64encode
        from contextlib import nullcontext
        import ctypes
        import struct
        import wx_desktop as media

        cfg = {**CONFIG, "coalesce_window_sec": 0, "media_idle_sec": 240.0}
        source = "base64://" + b64encode(MediaTests.JPG).decode()
        worker = Mock()
        for mode in ("success", "no_original_text", "stamp_timeout", "exception", "second_check_busy", "rate_limited"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(dir=TMP) as folder:
                root = Path(folder)
                bridge = self.bridge_for(config=cfg)
                bridge.sender = Sender(root, 0, worker, media_idle_sec=240)
                bridge.send_lock = bridge.sender.lock
                bridge.reader.names[GROUP] = "群"
                bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
                edit, desktop, kernel = Mock(), Mock(), Mock()
                edit.IsEnabled, edit.IsOffscreen = True, False
                edit.GetValuePattern.return_value = Mock(IsReadOnly=False, Value="")
                saved = "原剪贴板 🐋"
                original = ctypes.create_string_buffer((saved + "\0").encode("utf-16-le"))
                buffers = {1: original}
                selected = None if mode == "no_original_text" else (13, 1)
                writes, actions, timeline = [], [], []
                foreground = 5

                def foreground_to(hwnd):
                    nonlocal foreground
                    foreground = hwnd
                    actions.append(hwnd)
                    timeline.append(("focus", hwnd))
                    return True

                def alloc(flags, size):
                    handle = len(buffers) + 1
                    buffers[handle] = ctypes.create_string_buffer(size)
                    return handle

                def empty():
                    nonlocal selected
                    selected = None
                    return True

                def write(fmt, handle):
                    nonlocal selected
                    selected = fmt, handle
                    writes.append((fmt, buffers[handle].raw))
                    timeline.append(("clipboard", fmt))
                    return handle

                def input_keys(count, events, size):
                    combos = [(event.data.keyboard.key, event.data.keyboard.flags) for event in events]
                    actions.append(combos)
                    if combos == [(13, 0), (13, 2)]:
                        timeline.append("enter")
                    if len(combos) == 4 and mode == "exception":
                        raise OSError("simulated paste failure")
                    return count

                desktop.GetForegroundWindow.side_effect = lambda: foreground
                desktop.IsIconic.return_value = False
                getattr(desktop, "Set" + "ForegroundWindow").side_effect = foreground_to
                getattr(desktop, "Set" + "ClipboardData").side_effect = write
                getattr(desktop, "Send" + "Input").side_effect = input_keys
                open_clip = getattr(desktop, "Open" + "Clipboard")
                desktop.EmptyClipboard.side_effect = empty
                desktop.EnumClipboardFormats.side_effect = lambda fmt: selected[0] if selected and fmt == 0 else 0
                desktop.IsClipboardFormatAvailable.side_effect = lambda fmt: selected is not None and selected[0] == fmt
                desktop.GetClipboardData.side_effect = lambda _: selected[1]
                kernel.GlobalAlloc.side_effect = alloc
                kernel.GlobalLock.side_effect = lambda handle: ctypes.addressof(buffers[handle])
                kernel.GlobalSize.side_effect = lambda handle: len(buffers[handle]) - 1

                stamps = iter([0] * 16 if mode == "stamp_timeout" else [0, 0, 1])

                def database_stamp(account):
                    self.assertEqual(account, root)
                    stamp = next(stamps)
                    timeline.append(("stamp", stamp))
                    return stamp

                checks = iter([(True, "idle")] + [(False, "input_active")
                               if mode == "second_check_busy" else (True, "idle")])
                if mode == "rate_limited":
                    bridge.sends.extend([time.monotonic()] * 24)
                frame = Mock(type=WSMsgType.TEXT)
                frame.json.return_value = dict(action="send_group_msg", echo=72, params=dict(
                    group_id=bridge.ids.to_num("group", GROUP),
                    message=[dict(type="image", data=dict(file=source))]))

                async def frames():
                    yield frame

                class Stream:
                    __aiter__ = staticmethod(frames)
                    send_json = AsyncMock()

                with (patch("wx_media.DATA", root),
                      patch.object(media, "user32", desktop), patch.object(media, "kernel", kernel),
                      patch.object(media, "sleep"), patch.object(media, "_keyboard_idle", return_value=True),
                      patch.object(media, "_db_stamp", side_effect=database_stamp),
                      patch.object(media, "pc_is_truly_idle", side_effect=lambda *_: next(checks)) as idle,
                      patch.object(media.auto, "UIAutomationInitializerInThread", side_effect=nullcontext),
                      patch.object(media, "window_matches", return_value=True),
                      patch.object(media, "find_group_window", return_value=(9, Mock(), True)),
                      patch.object(media, "controls", return_value=([edit], []))):
                    queue = asyncio.Queue()
                    await bridge.receive(Stream(), queue)
                    replies = [await bridge.send_action(queue.get_nowait())]
                self.assertTrue(all(call.args[0] == 240.0 for call in idle.call_args_list))
                self.assertEqual(replies[0]["echo"], 72)
                expected_code = 1403 if mode == "rate_limited" else (1500 if mode in ("exception", "second_check_busy") else 0)
                self.assertEqual(replies[0]["retcode"], expected_code)
                sent = mode in ("success", "no_original_text", "stamp_timeout")
                self.assertEqual(len(bridge.sends), 24 if mode == "rate_limited" else int(sent))
                if mode in ("second_check_busy", "rate_limited"):
                    open_clip.assert_not_called()
                    self.assertFalse(actions)
                    self.assertFalse(writes)
                    continue
                self.assertEqual([fmt for fmt, _ in writes], [15] if mode == "no_original_text" else [15, 13])
                self.assertEqual(struct.unpack("<IiiII", writes[0][1][:20]), (20, 0, 0, 0, 1))
                path = Path(writes[0][1][20:].decode("utf-16-le").rstrip("\0"))
                self.assertEqual(path.read_bytes(), MediaTests.JPG)
                self.assertEqual(path.parent, root / "tmp/outbound_media")
                if mode == "no_original_text":
                    self.assertIsNone(selected)
                else:
                    self.assertEqual(writes[1][1].decode("utf-16-le"), saved + "\0")
                self.assertEqual(foreground, 5)
                if sent:
                    self.assertEqual(actions[-2:], [[(13, 0), (13, 2)], 5])
                    expected_timeline = [("clipboard", 15), ("focus", 9), ("stamp", 0), "enter"]
                    if mode != "no_original_text":
                        expected_timeline.append(("clipboard", 13))
                    expected_timeline.append(("focus", 5))
                    expected_timeline += [("stamp", 0)] * 5 if mode == "stamp_timeout" else [("stamp", 0), ("stamp", 1)]
                    self.assertEqual(timeline, expected_timeline)
                    self.assertEqual(idle.call_count, 2)
                    cached = bridge.query_events("get_msg", {"message_id": replies[0]["data"]["message_id"]})
                    self.assertEqual(cached["message"], [dict(type="image", data=dict(file=path.as_uri()))])
                else:
                    self.assertEqual(actions[-1], 5)
                self.assertEqual([(13, 0), (13, 2)] in actions, sent)
                worker.assert_not_called()

    @patch("wx_desktop.human_input_stamp", new=lambda **_: 1)
    @patch("wx_desktop._notification_blocked", return_value=None)
    async def test_astra_v12_blind_review_regressions(self, _notification):
        from aiohttp import WSMsgType
        from base64 import b64encode
        from contextlib import nullcontext
        import ctypes
        import wx_desktop as media

        source = "base64://" + b64encode(MediaTests.JPG).decode()
        bridge = self.bridge_for(dict(coalesce_window_sec=0.04, max_sends_per_5min=10))
        bridge.inbound[peer_key(bridge, GROUP)] = time.monotonic()
        gid = bridge.ids.to_num("group", GROUP)

        # 1) URL with @ in path/query is sanitized only once through full receive -> deliver pipeline
        url_text = "看 https://example.org/@clip?ref=a@fixture.example 呀"
        f_url = Mock(type=WSMsgType.TEXT)
        f_url.json.return_value = dict(action="send_group_msg", echo=1, params=dict(group_id=gid, message=url_text))
        # 2) Overflowing group_id returns 1400 without crashing receive()
        f_big = Mock(type=WSMsgType.TEXT)
        f_big.json.return_value = dict(action="send_group_msg", echo=2, params=dict(group_id=1 << 80, message="x"))
        # 3) Ordered [image, text] sends image BEFORE text, and [text, image] + [text2] does not reorder text2 ahead of image
        f_img_first = Mock(type=WSMsgType.TEXT)
        f_img_first.json.return_value = dict(action="send_group_msg", echo=3, params=dict(
            group_id=gid, message=[dict(type="image", data=dict(file=source)), dict(type="text", data=dict(text="后置文字"))]))
        f_txt_img = Mock(type=WSMsgType.TEXT)
        f_txt_img.json.return_value = dict(action="send_group_msg", echo=4, params=dict(
            group_id=gid, message=[dict(type="text", data=dict(text="前置文字")), dict(type="image", data=dict(file=source))]))
        f_after = Mock(type=WSMsgType.TEXT)
        f_after.json.return_value = dict(action="send_group_msg", echo=5, params=dict(
            group_id=gid, message=[dict(type="text", data=dict(text="独立下句"))]))

        order = []
        bridge.reader.names[GROUP] = "群"
        bridge.sender = Sender(TMP, 3.0, lambda _r, _g, _t, txt, _a: order.append(("text", txt)) or True)
        replies = []
        ws_out = Mock(send_json=AsyncMock(side_effect=replies.append))

        async def frames():
            for item in (f_url, f_big, f_img_first, f_txt_img, f_after):
                yield item

        class Stream:
            send_json = ws_out.send_json
            __aiter__ = staticmethod(frames)

        queue = asyncio.Queue()
        real_sleep = asyncio.sleep
        pauses = []

        async def fast_sleep(sec):
            pauses.append(sec)
            await real_sleep(0)

        with (patch.object(media, "check_send_idle", return_value=(True, "idle")),
              patch("wx_media.materialize_images", return_value=[TMP / "m.jpg"]),
              patch.object(media, "send_images", side_effect=lambda *_: order.append(("img", "m.jpg")) or (True, "sent")),
              patch("wx_sender.asyncio.sleep", side_effect=fast_sleep),
              patch("wx_sender.random.uniform", return_value=0.5)):
            await bridge.receive(Stream(), queue)
            deliv = asyncio.create_task(bridge.deliver(ws_out, queue))
            try:
                async with asyncio.timeout(2):
                    while len(replies) < 5:
                        await real_sleep(0.01)
            finally:
                deliv.cancel()
                await asyncio.gather(deliv, return_exceptions=True)

        by_echo = {r["echo"]: r["retcode"] for r in replies}
        self.assertEqual(by_echo, {1: 0, 2: 1400, 3: 0, 4: 0, 5: 0})
        self.assertEqual(order, [
            ("text", "看 https://example.org/@clip?ref=a@fixture.example 呀"),
            ("img", "m.jpg"),
            ("text", "后置文字"),
            ("text", "前置文字"),
            ("img", "m.jpg"),
            ("text", "独立下句"),
        ])
        # Both text AND image deliveries paced against shared sender.last[GROUP]
        self.assertGreaterEqual(len(pauses), 5)

        # 4) Backlog entries spaced past coalesce_window_sec must NOT merge when dequeued later
        backlog_bridge = self.bridge_for(dict(coalesce_window_sec=0.03, max_sends_per_5min=5))
        until = time.monotonic() + 5
        t0 = time.monotonic()
        out = await self.responses(backlog_bridge, [
            (10, GROUP, until, "第一句", [("text", "第一句")], t0),
            (11, GROUP, until, "第二句", [("text", "第二句")], t0 + 0.11),
        ])
        self.assertEqual([r["retcode"] for r in out], [0, 0])
        self.assertEqual([c.args[2] for c in backlog_bridge.sender.send.await_args_list], ["第一句", "第二句"])

        # 5) Clipboard multi-format restore, non-restorable skip, user takeover guard, SetFocus False, partial Ctrl release
        with tempfile.TemporaryDirectory(dir=TMP) as folder:
            p = Path(folder) / "pic.jpg"
            p.write_bytes(MediaTests.JPG)

            # 5a: Exotic raw CF_BITMAP-only clipboard skips cleanly before EmptyClipboard
            d_bmp = Mock()
            d_bmp.GetForegroundWindow.return_value = 7
            d_bmp.CreateWindowExW.return_value = 99
            getattr(d_bmp, "Open" + "Clipboard").return_value = True
            d_bmp.EnumClipboardFormats.side_effect = [2, 0]
            with (patch.object(media, "user32", d_bmp),
                  patch.object(media, "pc_is_truly_idle", return_value=(True, "idle"))):
                self.assertEqual(media._paste(9, Mock(), [p], 300, lambda: True), (False, "clipboard_busy"))
            d_bmp.EmptyClipboard.assert_not_called()

            # 5b: Multi-format (CF_UNICODETEXT + HTML Format) preserved; partial key batch releases Ctrl (0x11) first
            d_partial, k_partial = Mock(), Mock()
            d_partial.IsIconic.return_value = False
            fg = 7
            seq = 100
            html_fmt = 0xC123
            bufs = {
                1: ctypes.create_string_buffer("文字\0".encode("utf-16-le")),
                2: ctypes.create_string_buffer(b"<b>html</b>"),
            }
            saved_writes = []
            key_batches = []

            def alloc_b(_, sz):
                hid = len(bufs) + 1
                bufs[hid] = ctypes.create_string_buffer(sz)
                return hid

            def set_clip(fmt, hid):
                nonlocal seq
                seq += 1
                saved_writes.append((fmt, bufs[hid].raw))
                return hid

            def fmt_name(fmt, buf, _n):
                if fmt == html_fmt:
                    buf.value = "HTML Format"
                    return len(buf.value)
                return 0

            def send_partial(cnt, evs, _sz):
                combo = [(e.data.keyboard.key, e.data.keyboard.flags) for e in evs]
                key_batches.append(combo)
                return 1 if len(combo) == 4 else cnt  # First call only presses Ctrl (0x11)

            d_partial.GetForegroundWindow.side_effect = lambda: fg
            def set_fg(h):
                nonlocal fg
                fg = h
                return True
            getattr(d_partial, "Set" + "ForegroundWindow").side_effect = set_fg
            d_partial.CreateWindowExW.return_value = 99
            getattr(d_partial, "Open" + "Clipboard").return_value = True
            d_partial.EmptyClipboard.return_value = True
            d_partial.EnumClipboardFormats.side_effect = [13, html_fmt, 0]
            d_partial.GetClipboardFormatNameW.side_effect = fmt_name
            d_partial.GetClipboardData.side_effect = lambda fmt: 1 if fmt == 13 else 2
            getattr(d_partial, "Set" + "ClipboardData").side_effect = set_clip
            d_partial.GetClipboardSequenceNumber.side_effect = lambda: seq
            getattr(d_partial, "Send" + "Input").side_effect = send_partial
            k_partial.GlobalAlloc.side_effect = alloc_b
            k_partial.GlobalLock.side_effect = lambda h: ctypes.addressof(bufs[h])
            k_partial.GlobalSize.side_effect = lambda h: len(bufs[h]) - 1
            edit_ok = Mock()
            edit_ok.SetFocus.return_value = True
            with (patch.object(media, "user32", d_partial), patch.object(media, "kernel", k_partial),
                  patch.object(media, "sleep"), patch.object(media, "_keyboard_idle", return_value=True),
                  patch.object(media, "pc_is_truly_idle", return_value=(True, "idle"))):
                self.assertEqual(media._paste(9, edit_ok, [p], 300, lambda: True), (False, "paste_denied"))
            self.assertEqual(key_batches[-1], [(0x11, 2)])  # Only stuck Ctrl released
            self.assertEqual([f for f, _ in saved_writes], [15, 13, html_fmt])
            self.assertEqual(fg, 7)

            # 5c: User takes over window W3 & copies new clipboard during 300ms sleep -> neither clipboard nor W3 overwritten
            fg = 7
            seq = 200
            saved_writes.clear()
            d_partial.EnumClipboardFormats.side_effect = [13, 0]

            def sleep_takeover(sec):
                nonlocal fg, seq
                if sec >= 0.25:
                    fg = 33   # User clicked third window W3
                    seq = 999  # User copied new clipboard content

            getattr(d_partial, "Send" + "Input").side_effect = lambda cnt, _e, _s: cnt
            with (patch.object(media, "user32", d_partial), patch.object(media, "kernel", k_partial),
                  patch.object(media, "sleep", side_effect=sleep_takeover),
                  patch.object(media, "_keyboard_idle", return_value=True),
                  patch.object(media, "pc_is_truly_idle", return_value=(True, "idle"))):
                self.assertEqual(media._paste(9, edit_ok, [p], 300, lambda: True), (False, "focus_changed"))
            self.assertEqual([f for f, _ in saved_writes], [15])  # Old clipboard NOT written back over user's new copy!
            self.assertEqual(fg, 33)  # Focus stayed on W3!

            # 5d: edit.SetFocus() returning False aborts before key injection
            edit_bad = Mock()
            edit_bad.SetFocus.return_value = False
            fg = 7
            d_partial.EnumClipboardFormats.side_effect = [0]
            send_spy = Mock(return_value=4)
            getattr(d_partial, "Send" + "Input").side_effect = send_spy
            with (patch.object(media, "user32", d_partial), patch.object(media, "kernel", k_partial),
                  patch.object(media, "sleep"), patch.object(media, "_keyboard_idle", return_value=True),
                  patch.object(media, "pc_is_truly_idle", return_value=(True, "idle"))):
                self.assertEqual(media._paste(9, edit_bad, [p], 300, lambda: True), (False, "editor_unavailable"))
            send_spy.assert_not_called()

            # 5e: ForegroundLockTimeout fallback (initial foreground call returns False, unlocked via 0xFF token + AttachThreadInput)
            fg = 7
            unlocked = False
            attached = []

            def fg_locked(h):
                nonlocal fg
                if not unlocked:
                    return False
                fg = h
                return True

            def unlock_input(cnt, evs, _sz):
                nonlocal unlocked
                combo = [(e.data.keyboard.key, e.data.keyboard.flags) for e in evs]
                if combo == [(0xFF, 2)]:
                    unlocked = True
                return cnt

            getattr(d_partial, "Set" + "ForegroundWindow").side_effect = fg_locked
            getattr(d_partial, "Send" + "Input").side_effect = unlock_input
            d_partial.GetWindowThreadProcessId.side_effect = lambda h, _p: h * 10
            d_partial.AttachThreadInput.side_effect = lambda c_t, o_t, fl: attached.append((c_t, o_t, fl)) or True
            k_partial.GetCurrentThreadId.return_value = 111
            d_partial.EnumClipboardFormats.side_effect = [0]
            with (patch.object(media, "user32", d_partial), patch.object(media, "kernel", k_partial),
                  patch.object(media, "sleep"), patch.object(media, "_keyboard_idle", return_value=True),
                  patch.object(media, "pc_is_truly_idle", return_value=(True, "idle"))):
                self.assertEqual(media._paste(9, edit_ok, [p], 300, lambda: True), (True, "sent"))
            self.assertEqual(fg, 7)
            self.assertEqual(attached, [(111, 70, True), (111, 90, True), (111, 90, False), (111, 70, False)])


class StaticTests(unittest.TestCase):
    def test_no_forbidden_apis_outside_media(self):
        banned = ["Set" + "ForegroundWindow", "Send" + "Input", "keybd_" + "event",
                  "Show" + "Window", "Open" + "Clipboard", "Set" + "ClipboardData"]
        for path in ROOT.rglob("*.py"):
            if path == ROOT / "wx_desktop.py" or (ROOT / "tests") in path.parents:
                continue
            text = path.read_text(encoding="utf-8")
            for name in banned:
                if path == ROOT / "wx_sender.py" and name in ("Show" + "Window", "Set" + "ForegroundWindow"):
                    continue  # Window recovery is separately covered with UI mocks.
                self.assertFalse(name in text, f"{path.name} references a forbidden API")


class MediaTests(unittest.TestCase):
    JPG = bytes.fromhex("ffd8ffe0") + b"fixture JPEG bytes" + bytes.fromhex("ffd9")

    def test_age_cleanup_covers_inbound_and_outbound_without_new_messages(self):
        from wx_media import cleanup_media

        with tempfile.TemporaryDirectory(dir=TMP) as directory:
            root = Path(directory)
            for name in ("inbound_media", "outbound_media"):
                folder = root / "tmp" / name
                folder.mkdir(parents=True)
                old, recent = folder / "old.jpg", folder / "recent.jpg"
                old.touch()
                recent.touch()
                os.utime(old, (time.time() - (12 if name == "inbound_media" else 1) * 3600 - 10,) * 2)
            with patch("wx_media.DATA", root):
                cleanup_media()
            for name in ("inbound_media", "outbound_media"):
                self.assertEqual([p.name for p in (root / "tmp" / name).iterdir()], ["recent.jpg"])

    def test_native_sensor_thresholds_and_controller_packet_change(self):
        from ctypes import sizeof
        import wx_desktop as media

        def power_state(level, data, size_in, out, size_out):
            self.assertEqual((level, size_in, size_out), (16, 0, sizeof(out._obj)))
            out._obj.value = 2
            return 0

        with patch.object(media.power, "CallNtPowerInformation", side_effect=power_state):
            self.assertTrue(media._display_required())

        for active_by in ("button", "trigger", "axis", "packet", "neutral"):
            def controller(index, ref):
                nonlocal packets
                if index != 3:
                    return 1167
                state = ref._obj
                state.pad.buttons = int(active_by == "button")
                state.pad.left = 31 if active_by == "trigger" else 30
                state.pad.ly = -8001 if active_by == "axis" else -8000
                state.packet = packets if active_by == "packet" else 1
                packets += 1
                return 0

            packets = 0
            with (self.subTest(active_by=active_by), patch.object(media.xinput, "XInputGetState", side_effect=controller),
                  patch.object(media, "sleep") as pause):
                self.assertEqual(media._gamepad_active(), active_by != "neutral")
                if active_by in ("packet", "neutral"):
                    pause.assert_called_once_with(0.04)

    def test_dat_legacy_and_aes_padding(self):
        import struct
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from wx_media import decrypt_dat

        def xor(data):
            return bytes(b ^ 0x91 for b in data)

        def framed(data, a, key, version):
            padder = padding.PKCS7(128).padder()
            enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
            return (b"\x07\x08V" + version + b"\x08\x07" + struct.pack("<IIB", a, 2, 0)
                    + enc.update(padder.update(data[:a]) + padder.finalize()) + enc.finalize()
                    + data[a:-2] + xor(data[-2:]))

        self.assertEqual(decrypt_dat(xor(self.JPG), None, None), (self.JPG, "jpg"))
        key = bytes(range(16))
        for size in (13, 16):
            raw = framed(self.JPG, size, key, b"2")
            self.assertEqual(decrypt_dat(raw, key, 0x91), (self.JPG, "jpg"))
            self.assertIsNone(decrypt_dat(raw, None, 0x91))
            self.assertIsNone(decrypt_dat(raw[:16], key, 0x91))
        v1 = framed(self.JPG, 16, b"cfcd208495d565ef", b"1")
        self.assertEqual(decrypt_dat(v1, None, 0x91), (self.JPG, "jpg"))
        with patch("wx_media._wxgf_png", return_value=None) as decode:
            self.assertIsNone(decrypt_dat(framed(b"wxgf" + self.JPG[4:], 16, key, b"2"), key, 0x91))
            decode.assert_called_once()
        self.assertIsNone(decrypt_dat(b"broken", key, 0x91))

    def test_new_reply_to_old_image_waits_for_local_media(self):
        with tempfile.TemporaryDirectory(dir=TMP) as folder, closing(fixture(sqlite3.connect(":memory:"))) as db:
            reader = Reader(Path(folder), CONFIG)
            shard = "message/message_0.db"
            path = Path(folder) / shard
            path.parent.mkdir()
            path.touch()
            reader.points[shard, GROUP] = (1, 100)
            add(db, 1, "<img/>", age=300, kind=3, server_id=25)
            add(db, 2, '<appmsg><type>57</type><title>/wx 看看</title><refermsg>'
                       '<type>3</type><svrid>25</svrid></refermsg></appmsg>', kind=49)
            job = Future()
            with (patch("wx_reader.snapshot", side_effect=lambda *_: nullcontext(db)),
                  patch("wx_reader.GROUP_MEDIA_WAIT", 0),
                  patch.object(reader.group_media_pool, "submit", return_value=job)):
                rows, commit = reader.poll()
                self.assertEqual(rows, [])
                self.assertEqual(len(reader.group_media_pending), 1)
                commit()
                self.assertEqual(reader.points[shard, GROUP], (2, 200))
                job.set_result(TMP / "quote.jpg")
                rows, commit = reader.poll()
                self.assertEqual(rows[0][4], "看看")
                self.assertEqual(rows[0][7:9], ("25", TMP / "quote.jpg"))
                commit()
                self.assertFalse(reader.poll()[0])

    def test_old_same_group_image_is_added_to_quote_event(self):
        from datetime import datetime

        md5 = hashlib.md5(self.JPG).hexdigest()
        cfg = {**CONFIG}
        ids = IdMap(":memory:", cfg)
        self.addCleanup(ids.db.close)
        with tempfile.TemporaryDirectory(dir=TMP) as folder, closing(fixture(sqlite3.connect(":memory:"))) as db:
            root = Path(folder)
            reader = Reader(root / "db_storage", cfg)
            bridge = Bridge(cfg, ids, reader, Mock())
            reader.points["shard", GROUP] = (1, 100)
            db.execute(f"ALTER TABLE {TABLE} ADD COLUMN packed_info_data")
            db.execute(f"INSERT INTO {TABLE} VALUES(1,100,801,3,?,1,'','','',?)",
                       (int(time.time()) - 300, b"\x12\x20" + md5.encode()))
            date = datetime.fromtimestamp(time.time() - 300).strftime("%Y-%m")
            img = root / "msg/attach" / TABLE[4:] / date / "Img" / (md5 + "_h.dat")
            img.parent.mkdir(parents=True)
            img.write_bytes(bytes(b ^ 0x14 for b in self.JPG))
            db.execute(f"INSERT INTO {TABLE} VALUES(2,200,802,49,?,1,?,'','',NULL)",
                       (int(time.time()), '<appmsg><type>57</type><title>/wx 看看</title><refermsg>'
                        '<type>3</type><svrid>801</svrid><displayname>甲</displayname></refermsg></appmsg>'))
            with patch("wx_media.DATA", root / "bridge_data"):
                rows, _, _ = reader.messages(db, "shard")
            row, = rows
            self.assertIsNotNone(row.image)
            bridge.ws = Mock(closed=False, send_json=AsyncMock())
            self.assertTrue(asyncio.run(bridge._report_rows(bridge.ws, rows)))
            event = bridge.ws.send_json.await_args.args[0]
            reply_id = int(event["message"][0]["data"]["id"])
            original = bridge.query_events("get_msg", {"message_id": reply_id})
            self.assertEqual(original["message"][0]["type"], "image")
            cached = root / "bridge_data/tmp/inbound_media" / (hashlib.sha1(self.JPG).hexdigest() + ".jpg")
            self.assertEqual(event["message"], [
                {"type": "reply", "data": {"id": str(reply_id)}},
                {"type": "at", "data": {"qq": str(cfg["bot_self_id"])}},
                {"type": "text", "data": {"text": "看看"}},
            ])
            self.assertEqual(cached.read_bytes(), self.JPG)

    def test_sensor_checks_and_clipboard_gate(self):
        from contextlib import ExitStack
        import wx_desktop as media

        baseline = {"_keyboard_idle": True, "_display_required": False, "_gamepad_active": False,
                    "_audio_peak": 0.0, "_foreground_blocked": None, "_notification_blocked": None}
        cases = [(None, None, (True, "idle")),
                 ("_keyboard_idle", False, (False, "input_active")),
                 ("_notification_blocked", "fullscreen_d3d", (False, "fullscreen_d3d")),
                 ("_display_required", True, (False, "display_required")),
                 ("_gamepad_active", True, (False, "gamepad_active")),
                 ("_audio_peak", 0.016, (False, "audio_playing")),
                 ("_foreground_blocked", "fullscreen_window", (False, "fullscreen_window")),
                 ("_foreground_blocked", "screen_locked", (False, "screen_locked"))]
        for sensor, reading, expected in cases:
            with self.subTest(sensor=sensor, reading=reading), ExitStack() as stack:
                for name, value in baseline.items():
                    stack.enter_context(patch.object(media, name, return_value=reading if name == sensor else value))
                os_api = stack.enter_context(patch.object(media, "user32"))
                self.assertEqual(media.pc_is_truly_idle(30.0), expected)
                if not expected[0]:
                    stack.enter_context(patch.object(media.auto, "UIAutomationInitializerInThread", nullcontext))
                    stack.enter_context(patch.object(media, "find_group_window", return_value=(9, Mock(), True)))
                    stack.enter_context(patch.object(media, "_media_editor", return_value=(None, None)))
                    self.assertEqual(media.send_images(TMP, GROUP, "群", [TMP / "fixture.jpg"], 30.0,
                                                       lambda: True), expected)
                    self.assertFalse(os_api.mock_calls)

    def test_audio_peak_sta_and_existing_mta(self):
        import wx_desktop as media

        changed = OSError()
        changed.winerror = -2147417850  # RPC_E_CHANGED_MODE
        with (patch.object(media, "CoInitializeEx", side_effect=[None, changed, None]),
              patch.object(media, "CoUninitialize") as uninit,
              patch.object(media, "_read_audio_peak", side_effect=[0.5, 0.0, OSError()])):
            self.assertEqual(media._audio_peak(), 0.5)
            self.assertEqual(media._audio_peak(), 0.0)
            self.assertEqual(uninit.call_count, 1)
            with self.assertRaises(OSError):
                media._audio_peak()
            self.assertEqual(uninit.call_count, 2)

    def test_url_ssrf_guards(self):
        import wx_media as media

        with tempfile.TemporaryDirectory(dir=TMP) as folder:
            with patch.object(media, "DATA", Path(folder)):
                self.assertEqual(media.materialize_images([
                    "http://127.0.0.1:6185/secret.png",
                    "http://[::1]/secret.png",
                ]), [])
                self.assertEqual(media.materialize_images([r"\\127.0.0.1\share\a.png"]), [])

class InputMonitorTests(unittest.TestCase):
    def setUp(self):
        import wx_desktop as wx_media

        self.media = wx_media
        self.now = 1_000.0
        self.epoch = 1_800_000_000.0
        self.cursor = (100, 200)
        self.held = 0
        temp = tempfile.TemporaryDirectory(dir=TMP)
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "tmp/state/human_input.json"

        def cursor(ref):
            ref._obj.x, ref._obj.y = self.cursor
            return True

        for obj, name, options in (
            (wx_media, "DATA", {"new": Path(temp.name)}),
            (wx_media, "_notification_blocked", {"return_value": None}),
            (wx_media, "_KEY_SUPPRESS_UNTIL", {"new": 0.0}),
            (wx_media, "monotonic", {"side_effect": lambda: self.now}),
            (wx_media, "time", {"side_effect": lambda: self.epoch}),
            (wx_media.user32, "GetCursorPos", {"side_effect": cursor}),
            (wx_media.user32, "GetAsyncKeyState", {"side_effect": lambda vk: self.held if vk == 0x05 else 0}),
            (wx_media.user32, "GetForegroundWindow", {"return_value": 234}),
        ):
            mock = patch.object(obj, name, create=True, **options)
            mock.start()
            self.addCleanup(mock.stop)

    def ready_monitor(self, idle_age=360.0):
        if idle_age > 0:
            self.state.parent.mkdir(parents=True, exist_ok=True)
            self.state.write_text(json.dumps({
                "last_human_epoch": self.epoch - idle_age,
                "updated_at": 0.0,
                "screen_locked": True,
            }), encoding="utf-8")
        monitor = self.media._InputMonitor()
        self.assertTrue(monitor._poll_cursor())
        monitor.monitor_ready = True
        monitor._publish()
        monitor.thread = Mock()
        monitor.thread.is_alive.return_value = True
        mock = patch.object(self.media, "_INPUT_MONITOR", monitor)
        mock.start()
        self.addCleanup(mock.stop)
        return monitor

    @staticmethod
    def packet(kind, body, device=0):
        return struct.pack("<IIQQ", kind, 24 + len(body), device, 1) + body

    @staticmethod
    def mouse(dx=0, dy=0, flags=0, buttons=0):
        return struct.pack("<H2xHHIiiI", flags, buttons, 0, 0, dx, dy, 0)

    @staticmethod
    def key(vk):
        return struct.pack("<HHHHII", 0x1C, 0, 0, vk, 0x100, 0)

    def test_keyboard_idle_restarts_dead_monitor_and_fails_closed_without_one(self):
        import wx_desktop as media

        dead = Mock(monitor_ready=False)
        dead.thread.is_alive.return_value = False
        replacement = Mock(monitor_ready=True, last_human_mono=10)
        replacement._poll_cursor.return_value = True

        def restart():
            media._INPUT_MONITOR = replacement

        with (patch.object(media, "_INPUT_MONITOR", dead),
              patch.object(media, "start_input_monitor", side_effect=restart) as start,
              patch.object(media, "monotonic", return_value=310)):
            self.assertTrue(media._keyboard_idle(300))
            start.assert_called_once()
        with patch.object(media, "_INPUT_MONITOR", None):
            self.assertFalse(media._keyboard_idle(0))

    def test_win64_raw_input_offsets(self):
        m = self.media
        self.assertEqual(ctypes.sizeof(ctypes.c_void_p), 8)
        for kind, size, fields in (
            (m.RAWINPUTHEADER, 24, {"dwType": 0, "dwSize": 4, "hDevice": 8, "wParam": 16}),
            (m.RAWMOUSE, 24, {"usFlags": 0, "ulButtons": 4, "usButtonFlags": 4, "usButtonData": 6,
                              "ulRawButtons": 8, "lLastX": 12, "lLastY": 16, "ulExtraInformation": 20}),
            (m.RAWKEYBOARD, 16, {"MakeCode": 0, "Flags": 2, "Reserved": 4, "VKey": 6,
                                 "Message": 8, "ExtraInformation": 12}),
        ):
            self.assertEqual(ctypes.sizeof(kind), size)
            self.assertEqual({name: getattr(kind, name).offset for name in fields}, fields)
        self.assertEqual((m.RAWINPUT.data.offset, ctypes.sizeof(m.RAWINPUT)), (24, 48))
        packet = m.RAWINPUT.from_buffer_copy(self.packet(0, self.mouse(-9, 17, buttons=0x0400)))
        self.assertEqual((packet.data.mouse.lLastX, packet.data.mouse.lLastY,
                          packet.data.mouse.usButtonFlags), (-9, 17, 0x0400))

    def test_empty_packets_micro_jitter_and_vendor_keys_preserve_idle(self):
        monitor = self.ready_monitor()
        initial = self.state.read_bytes()
        for x, y in ((100, 200), (101, 199), (99, 201), (102, 200)):
            self.cursor = (x, y)
            monitor._raw_packet(self.packet(0, self.mouse()), sniffing=False)
            monitor._raw_packet(self.packet(0, self.mouse(x, y, flags=1)), sniffing=False)
            monitor._poll_cursor()
        for vk in (0, 0xFF):
            monitor._raw_packet(self.packet(1, self.key(vk)), sniffing=False)
        self.assertTrue(self.media._keyboard_idle(360))
        self.assertEqual(self.state.read_bytes(), initial)

    def test_each_real_input_source_interrupts_idle_and_publishes_immediately(self):
        for event in ("cursor", "wheel", "click", "held", "keyboard"):
            with self.subTest(event=event):
                self.cursor, self.held = (100, 200), 0
                monitor = self.ready_monitor()
                self.assertTrue(self.media._keyboard_idle(300))
                if event == "cursor":
                    self.cursor = (102, 201)
                    monitor._poll_cursor()
                elif event in ("wheel", "click"):
                    buttons = 0x0400 if event == "wheel" else 0x0001
                    monitor._raw_packet(self.packet(0, self.mouse(buttons=buttons)), sniffing=False)
                elif event == "held":
                    self.held = 0x8000
                    monitor._poll_cursor()
                else:
                    monitor._raw_packet(self.packet(1, self.key(0x0D)), sniffing=False)
                self.assertFalse(self.media._keyboard_idle(300))
                self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")),
                                 {"last_human_epoch": self.epoch, "updated_at": self.epoch, "screen_locked": False})

    def test_send_keys_suppresses_synthetic_only_while_physical_key_and_unpolled_mouse_break_idle(self):
        monitor = self.ready_monitor()
        synth_packet = self.packet(1, self.key(0x0D), device=0)
        phys_packet = self.packet(1, self.key(0x41), device=99)

        def fake_send(count, _arr, _size):
            self.now += 1.0
            monitor._raw_packet(synth_packet, sniffing=False)
            self.assertTrue(self.media._keyboard_idle(300))
            return count

        with (patch.object(self.media, "_KEY_SUPPRESS_UNTIL", 0.0),
              patch.object(self.media.user32, "Send" + "Input", side_effect=fake_send)):
            self.assertTrue(self.media._send_keys([(0x0D, 0), (0x0D, 2)], []))
            self.now += 0.040
            # Synthetic key within 80ms stays suppressed
            monitor._raw_packet(synth_packet, sniffing=False)
            self.assertTrue(self.media._keyboard_idle(300))
            # Physical keyboard device=99 inside the same 80ms window MUST immediately break idle!
            monitor._raw_packet(phys_packet, sniffing=False)
            self.assertFalse(self.media._keyboard_idle(300))

        # Unpolled cursor motion right before Enter check (before 200ms timer) immediately breaks idle
        self.now += 400.0
        self.epoch += 400.0
        monitor2 = self.ready_monitor()
        self.assertTrue(self.media._keyboard_idle(300))
        self.cursor = (145, 200)
        self.assertFalse(self.media._keyboard_idle(300))

    def test_sniff_aggregates_by_type_without_refreshing_on_hid(self):
        monitor = self.media._InputMonitor()
        monitor._raw_packet(self.packet(0, self.mouse()), sniffing=True)
        monitor._raw_packet(self.packet(0, self.mouse(buttons=1)), sniffing=True)
        for x in (50, 50, 100):
            monitor._raw_packet(self.packet(0, self.mouse(dx=x, flags=1)), sniffing=True)
        for hid in (b"\0\0", b"\x01\x02", b"\x01\x02"):
            monitor._raw_packet(self.packet(2, struct.pack("<II", 2, 1) + hid, 42), sniffing=True)
        self.assertEqual(monitor.sources, {
            "mouse": {"zero_noop": 3, "real_input": 2},
            "hid": {"zero_noop": 2, "real_input": 1},
        })
        monitor = self.media._InputMonitor()
        monitor._raw_packet(self.packet(2, struct.pack("<II", 2, 1) + b"\x01\x02"), sniffing=True)
        self.assertEqual(monitor.last_human_mono, self.now)

    def test_startup_window_logging_heartbeat_and_restricted_desktop(self):
        m = self.media
        for restricted in (False, True, "lost", "locked_start"):
            with self.subTest(restricted=restricted):
                self.state.unlink(missing_ok=True)
                started_at, started_epoch = self.now, self.epoch
                if restricted == "locked_start":
                    self.state.parent.mkdir(exist_ok=True, parents=True)
                    self.state.write_text(json.dumps({"last_human_epoch": started_epoch - 10}), encoding="utf-8")
                monitor = m._InputMonitor()
                final_state = None

                def wait(_count, _handles, delay, _mask, _flags):
                    nonlocal final_state
                    self.now += delay / 1000
                    self.epoch += delay / 1000
                    if self.now >= started_at + 6.2:
                        if self.state.exists():
                            final_state = json.loads(self.state.read_text(encoding="utf-8"))
                        monitor.stop.set()
                    return 258

                with (patch.object(m.user32, "CreateWindowExW", return_value=123),
                      patch.object(m.user32, "DestroyWindow") as destroy,
                      patch.object(m.user32, "PeekMessageW", create=True, return_value=0),
                      patch.object(m.user32, "MsgWaitForMultipleObjectsEx", create=True, side_effect=wait),
                      patch.object(m, "_register_raw_devices", create=True) as register,
                      patch.object(m, "_raw_input_tick", side_effect=lambda: (int((self.now - started_at) / 0.055), True)),
                      patch.object(m.user32, "GetCursorPos", side_effect=lambda _: not restricted or
                                    restricted == "lost" and self.now - started_at < 2),
                      patch.object(monitor, "_publish", wraps=monitor._publish) as writes,
                      self.assertLogs(level="INFO") as log):
                    monitor.run()
                self.assertEqual(len(log.output), 1)
                self.assertIn("last_input_ticks=18", log.output[0])
                self.assertEqual("GetCursorPos failed" in log.output[0], restricted in (True, "locked_start"))
                self.assertEqual([entry.args for entry in register.call_args_list], [
                    (((1, 2), (1, 6), (12, 1), (1, 4), (1, 5)), 0x100, 123),
                    (((12, 1), (1, 4), (1, 5)), 1, None),
                    (((1, 2), (1, 6)), 1, None),
                ])
                self.assertEqual(writes.call_count, 1 if restricted == "lost" else 0 if restricted else 2)
                if not restricted:
                    # Cold start without prior state defaults to started_epoch (0s idle, never fake 360s)
                    self.assertEqual(final_state["last_human_epoch"], started_epoch)
                    self.assertAlmostEqual(final_state["updated_at"], started_epoch + 6.0, delta=0.02)
                    # Shutdown preserves last_human_epoch while marking updated_at=0.0 stale
                    stopped_state = json.loads(self.state.read_text(encoding="utf-8"))
                    self.assertEqual(stopped_state["updated_at"], 0.0)
                    self.assertEqual(stopped_state["last_human_epoch"], started_epoch)
                elif restricted in ("lost", "locked_start"):
                    self.assertEqual(final_state["last_human_epoch"], started_epoch - (10 if restricted == "locked_start" else 0))
                    self.assertFalse(json.loads(self.state.read_text(encoding="utf-8"))["updated_at"])
                else:
                    self.assertFalse(self.state.exists())
                self.assertFalse(monitor.monitor_ready)
                destroy.assert_called_once_with(123)


class CompanionIdleHelperTests(unittest.TestCase):
    @staticmethod
    def check_idle(base_file, min_idle_sec=300.0):
        import math
        from ctypes import wintypes

        try:
            state_path = (Path(base_file).resolve().parents[4] / "WeChatBridge"
                          / "data" / "tmp" / "state" / "human_input.json")
            data = json.loads(state_path.read_text(encoding="utf-8"))
            now = time.time()
            updated_at = float(data["updated_at"])
            last_human = float(data["last_human_epoch"])
            if not (math.isfinite(updated_at) and math.isfinite(last_human)):
                return False
            if abs(now - updated_at) > 30.0 or data.get("screen_locked") or now - last_human < min_idle_sec:
                return False
            query = ctypes.WinDLL("powrprof").CallNtPowerInformation
            query.argtypes = [ctypes.c_int, ctypes.c_void_p, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG]
            query.restype = wintypes.LONG
            exec_state = wintypes.ULONG()
            return query(16, None, 0, ctypes.byref(exec_state), ctypes.sizeof(exec_state)) == 0 and not (exec_state.value & 2)
        except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError):
            return False

    def test_idle_state_and_power_gate(self):
        now = 1_800_000_000.0
        fresh = {"updated_at": now, "last_human_epoch": now - 300, "screen_locked": False}
        cases = (
            ("missing", None, 0, False), ("invalid JSON", "{", 0, False),
            ("stale", dict(fresh, updated_at=now - 30.001), 0, False),
            ("future", dict(fresh, updated_at=now + 31), 0, False),
            ("locked", dict(fresh, screen_locked=True), 0, False),
            ("active", dict(fresh, last_human_epoch=now - 299), 0, False),
            ("display required", fresh, 2, False), ("idle", fresh, 0, True),
        )
        with tempfile.TemporaryDirectory(dir=TMP) as folder:
            root = Path(folder)
            main = root / "AstrBot/data/plugins/example_plugin/main.py"
            state = root / "WeChatBridge/data/tmp/state/human_input.json"
            state.parent.mkdir(parents=True)
            for name, data, execution_state, expected in cases:
                with self.subTest(name=name):
                    state.unlink(missing_ok=True)
                    if data is not None:
                        state.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
                    power = Mock()

                    def read_power(level, _in, _in_size, out, out_size):
                        self.assertEqual((level, out_size), (16, 4))
                        out._obj.value = execution_state
                        return 0

                    power.CallNtPowerInformation.side_effect = read_power
                    with (patch("time.time", return_value=now),
                          patch.object(ctypes, "WinDLL", return_value=power)):
                        self.assertIs(self.check_idle(main), expected)
                    self.assertEqual(power.CallNtPowerInformation.called, name in {"display required", "idle"})


if __name__ == "__main__":
    unittest.main()
