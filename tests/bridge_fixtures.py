def peer_key(bridge, chat):
    kind = "group" if chat in bridge.c["allowed_groups"] else "private"
    return kind, bridge.ids.to_num("group" if kind == "group" else "user", chat)


def send_request(bridge, chat, message, *, echo=None, **extensions):
    kind, peer = peer_key(bridge, chat)
    params = {("group_id" if kind == "group" else "user_id"): peer,
              "message": message, **extensions}
    return {"action": f"send_{kind}_msg", "params": params, "echo": echo}
