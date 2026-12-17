import asyncio
import hashlib
import sqlite3
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import zstandard

import pytest


GROUP = "10000010@chatroom"
OWNER = "fixture-owner"
FRIEND = "fixture-friend"
BOT = "fixture-bot"
CONFIG = dict(bot_wxid=BOT, bot_self_id=100, owner_wxids={OWNER: 10000001},
              allowed_groups=[GROUP], allowed_private_wxids=[FRIEND],
              poll_interval_sec=0, coalesce_window_sec=0, trigger_prefix="/wx")


@pytest.fixture
def bridge_modules():
    import bridge
    import wx_reader
    from id_map import IdMap

    return bridge, wx_reader, IdMap


@pytest.mark.parametrize("chat", [GROUP, OWNER, FRIEND])
@pytest.mark.parametrize("compressed,numbered", [(False, False), (True, True)])
def test_reader_to_bridge_in_place_recall(bridge_modules, tmp_path, monkeypatch, chat, compressed, numbered):
    bridge_module, reader_module, id_map = bridge_modules
    sender = OWNER if chat in (GROUP, OWNER) else FRIEND
    db = sqlite3.connect(":memory:", check_same_thread=False)
    table = "Msg_" + hashlib.md5(chat.encode()).hexdigest()
    db.executescript(f"""CREATE TABLE Name2Id(user_name);
        CREATE TABLE {table}(local_id INTEGER PRIMARY KEY, sort_seq, server_id, local_type,
            create_time, real_sender_id, message_content, compress_content, source);""")
    db.execute("INSERT INTO Name2Id VALUES (?)", (sender,))
    now = int(time.time())
    db.execute(f"INSERT INTO {table} VALUES (1,?,4001,1,?,1,'fixture original',NULL,NULL)", ((now - 1) * 1000, now - 1))
    reader = reader_module.Reader(tmp_path, CONFIG)
    shard = "message/message_0.db"
    reader.points[shard, chat] = (0, 0)
    reader.shards = lambda: [shard]
    revision = 1
    monkeypatch.setattr(reader_module, "fingerprint",
                        lambda path: (revision, 1) if path.name == "message_0.db" else None)
    monkeypatch.setattr(reader_module, "snapshot", lambda *args: nullcontext(db))
    bridge = bridge_module.Bridge(CONFIG, id_map(":memory:", CONFIG), reader, Mock())
    bridge.ws = SimpleNamespace(closed=False, send_json=AsyncMock())

    async def tick():
        with monkeypatch.context() as patch:
            patch.setattr(bridge_module.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await bridge.poll()

    async def queued_event(message_id):
        frame = SimpleNamespace(type=bridge_module.WSMsgType.TEXT, json=lambda: {
            "echo": "queued-reply",
            "action": "send_group_msg" if chat == GROUP else "send_private_msg",
            "params": {
                ("group_id" if chat == GROUP else "user_id"): bridge.ids.to_num(
                    "group" if chat == GROUP else "user", chat
                ),
                "message": "fixture queued reply",
                "wx_trigger_message_ids": [message_id],
            },
        })

        async def frames():
            yield frame

        if numbered:
            params = frame.json()["params"]
            params["wx_reply_part"] = ["a" * 32, 1, 2]
            request = dict(frame.json(), params=params)
            frame.json = lambda: request
        queue = asyncio.Queue()
        socket = type("Socket", (), {"__aiter__": staticmethod(frames),
                                     "send_json": bridge.ws.send_json})()
        await bridge.receive(socket, queue)
        return queue

    try:
        asyncio.run(tick())
        original = bridge.ws.send_json.await_args.args[0]
        queue = asyncio.run(queued_event(original["message_id"]))
        assert queue.qsize() == 1
        xml = ('<sysmsg type="revokemsg"><revokemsg><content>"测试用户" 撤回了一条消息</content>'
               '<revoketime>0</revoketime></revokemsg></sysmsg>')
        db.execute(f"""UPDATE {table} SET local_type=10000, message_content=?
            WHERE local_id=1""", ('<sysmsg type="revokemsg"><revokemsg><newmsgid>4001</newmsgid>'
                                  '<content>fixture</content></revokemsg></sysmsg>',))
        revision += 1
        asyncio.run(tick())
        assert bridge.ws.send_json.await_count == 1
        db.executemany(f"INSERT INTO {table} VALUES (?, ?, 0, 10000, ?, 0, 'fixture system row', NULL, NULL)",
                       ((local, now * 1000 + local, now) for local in range(2, 44)))
        column = "compress_content" if compressed else "message_content"
        payload = zstandard.ZstdCompressor().compress(xml.encode()) if compressed else xml
        db.execute(f"""UPDATE {table} SET local_type=10000, real_sender_id=0, {column}=?
            WHERE local_id=1""", (payload,))
        revision += 1
        # The original cursor is already committed. The notice must retry if sending fails.
        bridge.ws.send_json.side_effect = OSError
        asyncio.run(tick())
        bridge.ws.send_json.side_effect = None
        asyncio.run(tick())
        revision += 1
        asyncio.run(tick())
        assert bridge.ws.send_json.await_count == 3
        recall = bridge.ws.send_json.await_args.args[0]
        assert recall["post_type"] == "notice"
        assert recall["message_id"] == original["message_id"]
        assert recall["user_id"] == original["user_id"]
        if sender == OWNER:
            assert recall["user_id"] == 10000001
        if chat == GROUP:
            assert recall["notice_type"] == "group_recall"
            assert recall["operator_id"] == recall["user_id"]
            assert recall["group_id"] == original["group_id"]
        else:
            assert recall["notice_type"] == "friend_recall"
            assert "group_id" not in recall

        bridge.sender.send = AsyncMock()
        bridge.reader.names[chat] = "fixture title"
        receipt = asyncio.run(bridge.send_action(queue.get_nowait()))
        bridge.sender.send.assert_not_awaited()
        assert receipt["echo"] == "queued-reply"
        assert receipt["retcode"] == 1403
    finally:
        bridge.ids.db.close()
        db.close()


@pytest.fixture
def instance(bridge_modules, tmp_path, monkeypatch):
    mod, reader, id_map = bridge_modules
    ids = id_map(":memory:", CONFIG)
    bridge = mod.Bridge(CONFIG, ids, reader.Reader(tmp_path, CONFIG), Mock())
    bridge.ws = SimpleNamespace(closed=False, send_json=AsyncMock())
    monkeypatch.setattr(mod.wx_media, "cleanup_media", lambda: None)
    try:
        yield bridge
    finally:
        ids.db.close()


async def tick(bridge, monkeypatch, rows):
    commit = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(bridge.reader, "poll", lambda: (rows, commit))
        patch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await bridge.poll()
    commit.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [True, False])
async def test_recall_in_another_shard_of_same_batch_suppresses_original(instance, monkeypatch, first):
    from wx_reader import MessageRow, RECALL

    original = MessageRow(f"{OWNER}:one:1:1", OWNER, OWNER, 1, "withdrawn", server_id=7)
    recalled = MessageRow(f"{OWNER}:two:1", OWNER, None, 2, RECALL, server_id=7)
    await tick(instance, monkeypatch, [recalled, original] if first else [original, recalled])
    instance.ws.send_json.assert_not_awaited()
    assert not instance.cache


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [OWNER, GROUP])
async def test_late_server_id_tracks_private_and_group_and_purges_aliases(instance, monkeypatch, chat):
    from wx_reader import MessageRow, RECALL

    row = MessageRow(f"{chat}:one:1:1", chat, OWNER, 1, "original")
    await tick(instance, monkeypatch, [row])
    mid = next(iter(instance.cache))
    await tick(instance, monkeypatch, [row._replace(server_id=21)])
    assert instance._live_id(instance.recalls[chat, "21"]) == mid
    # The in-place recall can lack the server ID after the earlier late binding.
    await tick(instance, monkeypatch, [MessageRow(f"{chat}:one:1", chat, None, 2, RECALL)])
    assert instance.recalls[chat, "21"].recalled
    assert not any(map(instance._live_id, instance.recalls.values()))
    assert mid not in instance.cache


def test_recall_keeps_all_aliases_and_reserves_ids_after_new_recall(instance):
    original = instance.message(1, GROUP, OWNER, 1, "quote", reply_svrid="8",
                                quote_meta=(OWNER, 1, "withdrawn"))
    alias = int(original["message"][0]["data"]["id"])
    instance.remember(instance.message(9, GROUP, OWNER, 1, "body"), GROUP, 8)
    instance.purge_recall(9, (GROUP, "8"))
    instance.purge_recall(10, (GROUP, "10"))
    assert {alias, 9, 10} <= instance.recalled_ids
    assert instance.message_id(8) not in instance.recalled_ids


def test_cache_evicts_inline_data_and_pending_mentions_without_stale_indices(instance, monkeypatch):
    import bridge

    monkeypatch.setattr(bridge, "CACHE_MEDIA_LIMIT", 80, raising=False)
    peer = ("group", instance.ids.to_num("group", GROUP))
    image = {"type": "image", "data": {"file": "data:image/png;base64," + "a" * 40}}
    instance.remember(instance.message(20, GROUP, OWNER, 1, "", image_parts=[image]), GROUP, 20)
    instance.pending_mentions[peer] = 20
    instance.remember(instance.message(21, GROUP, OWNER, 1, "", image_parts=[image]), GROUP, 21)
    assert list(instance.cache) == [21]
    assert peer not in instance.pending_mentions
    assert list(instance.recalls) == [(GROUP, "21")]
    instance.purge_recall(21)
    assert not instance.cache


def test_single_member_query_does_not_allocate_all_group_ids(instance):
    instance.reader.members[GROUP] = [OWNER, "one", "two", "other"]
    p = {"user_id": CONFIG["owner_wxids"][OWNER], "group_id": instance.ids.to_num("group", GROUP)}
    assert instance.query("get_group_member_info", p, GROUP)["user_id"] == p["user_id"]
    assert not instance.ids.db.execute("SELECT * FROM ids WHERE kind='user'").fetchall()


@pytest.mark.asyncio
async def test_cross_shard_recall_retries_notice_only_until_reported(instance, monkeypatch):
    from wx_reader import MessageRow, RECALL

    await tick(instance, monkeypatch, [MessageRow(f"{OWNER}:a:1:1", OWNER, OWNER, 1, "body", server_id=18)])
    mid, = instance.cache
    recall = MessageRow(f"{OWNER}:b:5", OWNER, None, 2, RECALL, server_id=18)
    ws = instance.ws
    instance.ws = None
    commit = Mock()
    with monkeypatch.context() as patch:
        patch.setattr(instance.reader, "poll", lambda: ([recall], commit))
        patch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await instance.poll()
    commit.assert_not_called()
    assert mid in instance.recalled_ids and not instance.cache
    instance.ws = ws
    await tick(instance, monkeypatch, [recall, recall._replace(key=f"{OWNER}:a:1")])
    await tick(instance, monkeypatch, [recall])
    assert ws.send_json.await_count == 2
    assert ws.send_json.await_args.args[0]["message_id"] == mid
    assert ws.send_json.await_args.args[0]["notice_type"] == "friend_recall"


def test_late_quote_image_preserves_pending_mention_and_order(instance):
    peer = ("group", instance.ids.to_num("group", GROUP))
    instance.remember(instance.message(1, GROUP, OWNER, 1, "hello"), GROUP, 11)
    instance.pending_mentions[peer] = 1
    instance.remember(instance.message(2, GROUP, OWNER, 2, "newer"), GROUP, 12)
    image = {"type": "image", "data": {"file": "data:image/jpeg;base64,AAAA"}}
    instance.message(3, GROUP, OWNER, 3, "ref", reply_svrid="11", ref_image=True, ref_image_part=[image])
    assert instance.pending_mentions[peer] == 1 and list(instance.cache) == [1, 2]
    assert instance._inline_bytes == len(image["data"]["file"])
    instance.purge_recall(1)
    assert instance._inline_bytes == 0 and peer not in instance.pending_mentions


@pytest.mark.asyncio
async def test_startup_error_closes_monitors_jobs_and_pools(instance, monkeypatch):
    import bridge

    stopped = Mock()
    monkeypatch.setattr(bridge.wx_desktop, "start_input_monitor", Mock())
    monkeypatch.setattr(bridge.wx_desktop, "stop_input_monitor", stopped)
    monkeypatch.setattr(instance.reader, "poll", Mock(side_effect=OSError("snapshot")))
    jobs = [asyncio.create_task(asyncio.Event().wait()) for _ in range(3)]
    instance._probes[instance.voice_status], instance.voice_jobs["row"], instance.read_tasks["voice"] = jobs
    with pytest.raises(OSError, match="snapshot"):
        await instance.run()
    stopped.assert_called_once()
    assert all(job.cancelled() for job in jobs)
    assert not instance.voice_jobs and not instance.read_tasks and not instance._probes
    for pool in (*instance.read_workers.values(), instance.reader.group_media_pool):
        with pytest.raises(RuntimeError):
            pool.submit(int)


@pytest.mark.asyncio
async def test_idle_poll_skips_reloading_unchanged_acl(instance, monkeypatch):
    queries, snapshots = [], []
    db = instance.ids.db
    db.set_trace_callback(lambda sql: queries.append(sql) if sql.startswith("SELECT wxid, status") else None)

    def poll():
        snapshots.append(instance.reader.media_private.copy())
        return [], lambda: None

    async def step(_):
        if len(snapshots) == 2:
            db.execute("INSERT INTO private_acl(wxid,status,nickname,remark,updated_at) VALUES(?, 'ignored','','',0)",
                       (FRIEND,))
        elif len(snapshots) == 3:
            instance.c = dict(CONFIG, allowed_private_wxids=["new"])
        elif len(snapshots) == 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(instance.reader, "poll", poll)
    monkeypatch.setattr(asyncio, "sleep", step)
    with pytest.raises(asyncio.CancelledError):
        await instance.poll()
    assert snapshots == [{OWNER, FRIEND}, {OWNER, FRIEND}, {OWNER}, {OWNER, "new"}]
    assert len(queries) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("late, evicted", [(True, False), (False, True), (True, True)])
async def test_recall_finds_late_or_evicted_original(instance, monkeypatch, late, evicted):
    from wx_reader import MessageRow, RECALL

    row = MessageRow(f"{OWNER}:one:3:1", OWNER, OWNER, 1, "original", server_id=0 if late else 23)
    await tick(instance, monkeypatch, [row])
    mid, = instance.cache
    if evicted:
        instance._forget(mid)
    recall = MessageRow(f"{OWNER}:other:4", OWNER, None, 2, RECALL, server_id=23)
    await tick(instance, monkeypatch, [recall, row._replace(server_id=23)])
    assert mid in instance.recalled_ids and mid not in instance.cache
    assert instance.ws.send_json.await_count == 2
    assert instance.ws.send_json.await_args.args[0]["message_id"] == mid


def test_evicted_quote_id_still_revokes_video_and_finder(instance):
    quoted = instance.message(2, GROUP, OWNER, 2, "reply", reply_svrid="8",
                              quote_meta=(OWNER, 1, "video", {"paths": []}),
                              finder_meta=(None, {"title": "earlier"}))
    instance.remember(quoted)
    instance.remember(instance.message(3, GROUP, OWNER, 1, "body"), GROUP, 8)
    alias = int(quoted["message"][0]["data"]["id"])
    instance._forget(alias)
    instance.purge_recall(3)
    assert alias in instance.recalled_ids
    assert "wx_reply_video" not in quoted and "wx_reply_finder" not in quoted
    assert instance.query("get_wx_finder", {"message_id": 2, "quoted": True}, GROUP) is None


@pytest.mark.asyncio
async def test_skipped_voice_jobs_do_not_starve_next_row(instance):
    from wx_reader import MessageRow

    rows = [MessageRow(f"{OWNER}:one:{n}:1", OWNER, OWNER, 1, "voice",
                       server_id=n, attachment={"type": "voice"}) for n in range(1, 6)]
    instance.decode_voice = AsyncMock(return_value=None)
    assert not await instance._report_rows(instance.ws, rows)
    await asyncio.gather(*instance.voice_jobs.values())
    for row in rows[:4]:
        instance.mark_seen(f"{OWNER}:{row.server_id}")
    for _ in range(3):
        if await instance._report_rows(instance.ws, rows):
            break
        await asyncio.gather(*instance.voice_jobs.values())
    else:
        pytest.fail("skipped rows permanently occupied all voice slots")
    instance.ws.send_json.assert_awaited_once()
    assert not instance.voice_jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("separate", [False, True])
async def test_unchanged_sort_key_binds_real_sqlite_row_and_retries_recall(instance, monkeypatch, separate):
    import wx_reader
    from contextlib import ExitStack, closing

    reader = instance.reader
    names = ("message/message_0.db", "message/message_1.db")
    stamps = dict.fromkeys(names, 1)
    now = int(time.time())
    table = wx_reader.message_table(OWNER)
    monkeypatch.setattr(reader, "shards", lambda: names)
    monkeypatch.setattr(wx_reader, "fingerprint", lambda p: (stamps["message/" + p.name], 1, 2, 3)
                        if "message/" + p.name in stamps else None)
    monkeypatch.setattr("bridge.observe_foreground", lambda: None)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))

    async def run():
        with pytest.raises(asyncio.CancelledError):
            await instance.poll()

    with ExitStack() as stack:
        dbs = {name: stack.enter_context(closing(sqlite3.connect(":memory:", check_same_thread=False)))
               for name in names}
        monkeypatch.setattr(wx_reader, "snapshot", lambda root, name, *_: nullcontext(dbs[name]))
        for db in dbs.values():
            db.executescript(f"""CREATE TABLE Name2Id(user_name);
                CREATE TABLE {table}(local_id INTEGER PRIMARY KEY, sort_seq, server_id, local_type,
                    create_time, real_sender_id, message_content, compress_content, source);""")
            db.execute("INSERT INTO Name2Id VALUES (?)", (OWNER,))
        await run()
        original, other = dbs.values()
        original.executemany(f"INSERT INTO {table} VALUES(?, ?, ?, 1, ?, 1, ?, '', '')",
                             [(1, 10, 0, now, "first"), (2, 20, 20, now, "second")])
        stamps[names[0]] += 1
        await run()
        first, second = [call.args[0]["message_id"] for call in instance.ws.send_json.await_args_list]
        xml = '<sysmsg type="revokemsg"><revokemsg><content>测试用户撤回了一条消息</content></revokemsg></sysmsg>'
        other.execute(f"INSERT INTO {table} VALUES(4, ?, 19, 10000, ?, 1, ?, '', '')", (now * 1000, now, xml))
        stamps[names[1]] += 1
        if separate:
            await run()
        original.execute(f"UPDATE {table} SET server_id=19 WHERE local_id=1")
        stamps[names[0]] += 1
        instance.ws.send_json.side_effect = OSError
        await run()
        assert first in instance.recalled_ids and second not in instance.recalled_ids
        instance.ws.send_json.side_effect = None
        await run()
        await run()
        assert instance.ws.send_json.await_count == 4
        assert instance.ws.send_json.await_args.args[0]["message_id"] == first
        assert instance.has_seen(f"{OWNER}:19")
        assert reader.points[names[0], OWNER] == (2, 20)
        assert not reader.awaiting_ids


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [OWNER, GROUP])
@pytest.mark.parametrize("kind", ["text", "image", "video", "forward", "reply"])
async def test_cross_shard_withdrawal_blocks_queries(instance, monkeypatch, chat, kind):
    from wx_reader import MessageRow, RECALL

    row = MessageRow(f"{chat}:a:4:1", chat, OWNER, 1, "withdrawn", server_id=42)
    if kind == "image":
        row = row._replace(image=instance.reader.root / "withdrawn.png")
    elif kind == "video":
        row = row._replace(video={"paths": [], "title": "withdrawn"})
    elif kind == "forward":
        row = row._replace(text="[合并转发：测试]\n甲：withdrawn", forward_details={0: ["withdrawn"]})
    elif kind == "reply":
        row = row._replace(reply_server_id="123")
    await tick(instance, monkeypatch, [row])
    mid, event = next(iter(instance.cache.items()))
    assert "wx_video" in event if kind == "video" else any(part["type"] == kind for part in event["message"])
    quote = instance.message(99, chat, OWNER, 2, "answer", reply_svrid="42")
    instance.remember(quote, chat, 43)
    await tick(instance, monkeypatch, [MessageRow(f"{chat}:b:7", chat, None, 3, RECALL, server_id=42)])
    for action in ("get_msg", "get_forward_msg"):
        with pytest.raises(PermissionError):
            instance.query_events(action, {"message_id": mid})
    group = chat == GROUP
    history = instance.query_events("get_group_msg_history" if group else "get_friend_msg_history",
                                    {"group_id": event.get("group_id"), "user_id": event["user_id"]})
    assert "withdrawn" not in str(history)
    assert "withdrawn" not in str(instance.query_events("get_msg", {"message_id": 99}))
    instance.message(100, chat, OWNER, 4, "again", reply_svrid="42", quote_meta=(OWNER, 1, "withdrawn"))
    assert "withdrawn" not in str(instance.cache)


@pytest.mark.asyncio
async def test_local_tombstone_survives_next_batch_and_late_binding(instance, monkeypatch):
    from wx_reader import MessageRow, RECALL

    row = MessageRow(f"{OWNER}:a:4:1", OWNER, OWNER, 1, "withdrawn")
    await tick(instance, monkeypatch, [row._replace(key=f"{OWNER}:a:4", text=RECALL)])
    await tick(instance, monkeypatch, [row])
    await tick(instance, monkeypatch, [row._replace(server_id=15)])
    instance.ws.send_json.assert_not_awaited()
    assert instance.recalls[OWNER, "15"].recalled
    assert not instance.cache


def test_server_entries_are_bounded_and_cannot_resurrect(instance, monkeypatch):
    import bridge

    monkeypatch.setattr(bridge, "CACHE_LIMIT", 3)
    for index in range(1, 20):
        instance.purge_recall(index, (GROUP, str(index)))
        assert len(instance.recalls) <= 6
    instance.remember(instance.message(19, GROUP, OWNER, 1, "withdrawn"), GROUP, 19)
    assert not instance.cache
