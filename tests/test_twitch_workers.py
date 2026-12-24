"""Die Hintergrundaufgaben des Twitch-Bots bei Störungen: Datenbank, Netz, langsame Konten, Spam-Wellen."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager

import aiohttp
import pytest

from test_twitch_chat import configured, event, run, store  # noqa: F401
from twitch_chat.service import SCOPES, Service, TwitchError
from twitch_chat.store import DEFAULTS, Store

pytestmark = pytest.mark.usefixtures("configured")
AUTOMOD = {**DEFAULTS, "automod_enabled": True, "block_links": True}


@pytest.fixture
def service(store):
    store.conn.execute("PRAGMA busy_timeout=10")
    yield Service(store.conn, "https://yamikun.eu")
    # Eine offene Transaktion würde die Datenbank für alle anderen sperren.
    assert not store.conn.in_transaction


@contextmanager
def locked(store):
    """Ein anderes Programm hält die Schreibsperre."""
    other = sqlite3.connect(store.conn.execute("PRAGMA database_list").fetchone()[2])
    other.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        other.rollback()
        other.close()


@contextmanager
def full(store):
    """Dateien dürfen nicht mehr wachsen: derselbe Fehler wie bei einem vollen Datenträger."""
    resource = pytest.importorskip("resource")
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    size = os.path.getsize(store.conn.execute("PRAGMA database_list").fetchone()[2] + "-wal")
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))


@asynccontextmanager
async def workers(*coroutines):
    tasks = [asyncio.create_task(item) for item in coroutines]
    try:
        yield tasks
        assert not any(task.done() for task in tasks), tasks
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def until(condition, seconds=5):
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(.01)


def rows(store, columns="*"):
    return store.conn.execute(f"SELECT {columns} FROM twitch_chat_events ORDER BY created,id").fetchall()


def done(store):
    return store.conn.execute("SELECT COUNT(*) FROM twitch_chat_events WHERE delivered=0").fetchone()[0] == 0


def flood(store, count, *, uid="10", cid="100", now=None, text="www.spam.example/{}", **extra):
    for i in range(count):
        store.enqueue(event(text.format(i), uid=uid, name="user" + uid, cid=cid, message_id=f"{uid}-{i}", **extra), now or time.time())


def login(service, uid, role="channel", *, valid=True, **credentials):
    data = {"access_token": "access-" + uid, "refresh_token": "refresh-" + uid, "expires_at": time.time() + 9000,
            "scope": sorted(SCOPES[role]), **credentials}
    service.store.save_account(uid, role, "user" + uid, "User", service.encrypt(data))
    if valid:
        service._validated[(uid, role)] = time.time()


# --- Störungen der Datenbank -------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", [locked, full])
async def test_messages_survive_a_database_outage_and_count_exactly_once(service, store, trouble, caplog):
    sent = []

    async def api(method, path, **kwargs):
        sent.append(kwargs["json"]["message"])
        return {"data": [{"is_sent": True}]}
    service.api = api
    store.enqueue(event("!coins"), time.time())
    store.enqueue(event("hallo", uid="20", name="neko", message_id="other"), time.time())
    with trouble(store):
        async with workers(service.process(), service.deliver(False), service.deliver(True)):
            await asyncio.sleep(1.3)
            assert [row["processed"] for row in rows(store)] == [0, 0]
        assert caplog.text.count("Traceback") < 10
    async with workers(service.process(), service.deliver(False), service.deliver(True)):
        await until(lambda: done(store))
    assert len(sent) == 1 and "500 Coins" in sent[0]
    assert service.engine.balance("100", "10") == service.engine.balance("100", "20") == 500
    assert "failed" not in {row["outcome"] for row in rows(store)}


@pytest.mark.asyncio
async def test_the_running_worker_picks_up_after_the_outage(service, store):
    async with workers(service.process()):
        store.enqueue(event(), time.time())
        with locked(store):
            await asyncio.sleep(.5)
        store.enqueue(event(uid="30", name="late", message_id="late"), time.time())
        await until(lambda: all(row["processed"] for row in rows(store)))
    assert service.engine.balance("100", "10") == service.engine.balance("100", "30") == 500


@pytest.mark.asyncio
async def test_a_failing_read_does_not_end_any_worker(service, store, monkeypatch):
    real = service.store
    broken = {"on": True}

    class Conn:
        def __getattr__(self, name):
            if broken["on"]:
                raise sqlite3.OperationalError("disk I/O error")
            return getattr(real.conn, name)

        def __enter__(self):
            return real.conn.__enter__()

        def __exit__(self, *args):
            return real.conn.__exit__(*args)

    store.enqueue(event(), time.time())
    service.api = pytest.fail
    monkeypatch.setattr(service, "store", Store.__new__(Store))
    service.store.conn = Conn()
    async with workers(service.process(), service.deliver(False), service.deliver(True), service.auto_messages(), service.maintain(), service.maintain_badges()):
        await asyncio.sleep(.3)
        broken["on"] = False
        await until(lambda: rows(real)[0]["processed"])


@pytest.mark.asyncio
async def test_a_broken_message_is_dropped_without_stopping_the_others(service, store, caplog):
    now = time.time()
    for text in ("kaputt", "hallo"):
        store.enqueue(event(text, uid=str(10 + len(text)), message_id=text), now)
    with store.conn:
        store.conn.execute("UPDATE twitch_chat_events SET payload='kein json' WHERE id='100:kaputt'")
    async with workers(service.process()):
        await until(lambda: all(row["processed"] for row in rows(store)))
    assert {row["id"]: row["outcome"] for row in rows(store)} == {"100:kaputt": "failed", "100:hallo": "ignored"}
    assert "Nachricht konnte nicht verarbeitet werden" in caplog.text


def test_a_repeated_attempt_does_not_count_as_spam(store):
    from twitch_chat.commands import Engine
    store.conn.execute("PRAGMA busy_timeout=10")
    store.configure("100", True, AUTOMOD)
    engine = Engine(store, "999")
    store.enqueue(event("hallo"), 1000)
    row = dict(rows(store)[0])
    with locked(store):
        for _ in range(8):
            with pytest.raises(sqlite3.OperationalError):
                engine.process(row, 1001)
    # Nur die erste Schreiboperation scheitert vor dem Filter; hier scheitert erst das Speichern danach.
    timer_activity, store.timer_activity = store.timer_activity, lambda uid: (_ for _ in ()).throw(sqlite3.OperationalError("full"))
    for _ in range(8):
        with pytest.raises(sqlite3.OperationalError):
            engine.process(row, 1001)
    store.timer_activity = timer_activity
    assert engine.process(row, 1002) == {}
    assert run(engine, "hallo", now=1003, message_id="second") == {}
    assert "moderate" in run(engine, "hallo", now=1004, message_id="third")


@pytest.mark.asyncio
async def test_a_backlog_is_not_mistaken_for_a_burst(service, store):
    # 8 Nachrichten in 80 Sekunden, nach einer Störung auf einmal verarbeitet.
    store.configure("100", True, AUTOMOD)
    now = time.time()
    for i in range(8):
        store.enqueue(event("gg", message_id=str(i)), now - 80 + 10 * i)
    async with workers(service.process()):
        await until(lambda: all(row["processed"] for row in rows(store)))
    assert not any("moderate" in (row["result"] or "") for row in rows(store))


@pytest.mark.asyncio
async def test_a_checked_message_still_reaches_the_overlay_after_an_outage(service, store, monkeypatch):
    store.configure("100", True, AUTOMOD)
    service.overlays.save("100", "chat", {**service.overlays.settings("chat"), "enabled": True}, "hash", "token")
    store.enqueue({**event("hallo"), "chatter_user_name": "Luna", "_overlay_created": time.time() + 1}, time.time())
    append, failures = service.overlays.append, [sqlite3.OperationalError("database is locked")] * 2

    def flaky(*args):
        if failures:
            raise failures.pop()
        return append(*args)
    monkeypatch.setattr(service.overlays, "append", flaky)
    async with workers(service.process()):
        await until(lambda: store.conn.execute("SELECT COUNT(*) FROM twitch_overlay_events").fetchone()[0], 8)
        await asyncio.sleep(.5)
    assert store.conn.execute("SELECT COUNT(*) FROM twitch_overlay_events").fetchone()[0] == 1
    assert service.engine.balance("100", "10") == 500


@pytest.mark.asyncio
@pytest.mark.parametrize("moderation", [False, True])
@pytest.mark.parametrize("answer", ["ok", TwitchError("twitch_403", 403), asyncio.TimeoutError()])
async def test_a_delivered_action_is_not_repeated_when_saving_the_result_fails(service, store, moderation, answer):
    if moderation:
        store.configure("100", True, AUTOMOD)
    run(service.engine, "www.example.com" if moderation else "!coins", now=time.time())
    calls = []
    lock = locked(store)

    async def api(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            lock.__enter__()
        if answer != "ok":
            raise answer
        return {"data": [{"is_sent": True}]}
    service.api = api
    async with workers(service.deliver(moderation)):
        await until(lambda: calls)
        await asyncio.sleep(1.2)
        assert len(calls) == 1 and rows(store)[0]["delivered"] == 0
        lock.__exit__(None, None, None)
        if moderation and isinstance(answer, asyncio.TimeoutError):
            await until(lambda: rows(store)[0]["attempts"] == 1)  # ein Timeout darf wiederholt werden, aber erst später
            assert rows(store)[0]["next_attempt"] > time.time()
        else:
            await until(lambda: done(store))
            assert rows(store)[0]["outcome"] == ("sent" if answer == "ok" else "failed")
        await asyncio.sleep(.3)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_nothing_is_sent_while_the_attempt_cannot_be_saved(service, store):
    run(service.engine, "!coins", now=time.time())
    calls = []

    async def api(*args, **kwargs):
        calls.append(args)
        return {"data": [{"is_sent": True}]}
    service.api = api
    async with workers(service.deliver(False)):
        with locked(store):
            await asyncio.sleep(.3)
            assert not calls
        await until(lambda: done(store))
    assert len(calls) == 1 and rows(store)[0]["outcome"] == "sent"


@pytest.mark.asyncio
async def test_a_stream_change_is_not_repeated_when_saving_the_reply_fails(service, store):
    run(service.engine, "!title Neuer Titel", uid="100", now=time.time())
    calls, lock = [], locked(store)

    async def api(method, path, **kwargs):
        calls.append(method)
        if method == "PATCH":
            lock.__enter__()
            return {}
        assert "Streamtitel geändert" in kwargs["json"]["message"]
        return {"data": [{"is_sent": True}]}
    service.api = api
    async with workers(service.deliver(False)):
        await until(lambda: calls)
        await asyncio.sleep(1.2)
        lock.__exit__(None, None, None)
        await until(lambda: done(store))
    assert calls == ["PATCH", "POST"]


@pytest.mark.asyncio
async def test_a_reply_that_was_being_sent_at_shutdown_is_not_sent_again(service, store):
    run(service.engine, "!coins", now=time.time())
    run(service.engine, "!coins", uid="20", name="neko", now=time.time() + .01, message_id="waiting")
    started = asyncio.Event()

    async def hang(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    service.api = hang
    async with workers(service.deliver(False)):
        await asyncio.wait_for(started.wait(), 2)
    restarted, sent = Service(store.conn, "https://yamikun.eu"), []

    async def api(method, path, **kwargs):
        sent.append(kwargs["json"]["message"])
        return {"data": [{"is_sent": True}]}
    restarted.api = api
    async with workers(restarted.deliver(False)):
        await until(lambda: done(store))
    assert len(sent) == 1 and "@neko" in sent[0]
    assert [row["outcome"] for row in rows(store)] == ["failed", "sent"]


@pytest.mark.asyncio
async def test_a_rotated_refresh_token_survives_a_failed_save(service, store):
    login(service, "100", expires_at=0)
    used = []

    async def request(method, url, **kwargs):
        if url.endswith("/token"):
            used.append(kwargs["data"]["refresh_token"])
            return {"access_token": f"access{len(used)}", "refresh_token": f"refresh{len(used)}", "expires_in": 5000}
        return {"client_id": "client", "user_id": "100", "scopes": sorted(SCOPES["channel"])}
    service.request = request
    with locked(store):
        with pytest.raises(sqlite3.OperationalError):
            await service.user_token("100")
        with pytest.raises(sqlite3.OperationalError):
            await service.user_token("100", validate=False)
    assert await service.user_token("100", validate=False) == "access1"
    assert used == ["refresh-100"]
    assert service.decrypt(store.account("100")["credentials"])["refresh_token"] == "refresh1"
    # Eine neue Anmeldung geht einem ungespeicherten Token vor.
    login(service, "100", expires_at=0)
    with locked(store), pytest.raises(sqlite3.OperationalError):
        await service.user_token("100")
    login(service, "100", access_token="new-login")
    assert await service.user_token("100") == "new-login"


@pytest.mark.asyncio
async def test_closing_saves_a_pending_refresh_token(service, store):
    login(service, "100", expires_at=0)

    async def request(*args, **kwargs):
        return {"access_token": "new", "refresh_token": "rotated", "expires_in": 5000}
    service.request = request
    with locked(store), pytest.raises(sqlite3.OperationalError):
        await service.user_token("100", validate=False)
    await service.close()
    assert service.decrypt(store.account("100")["credentials"])["refresh_token"] == "rotated"


# --- Langsamer Anmeldeserver -------------------------------------------------

@pytest.mark.asyncio
async def test_a_hanging_login_server_does_not_delay_automod(service, store):
    login(service, "999", "bot")
    for uid in ("100", "200", *map(str, range(300, 330))):
        login(service, uid, valid=False)
    for uid in ("100", "200"):
        store.configure(uid, True, AUTOMOD)
    login(service, "200", expires_at=0)  # nur dieses Konto braucht ein neues Token
    acted, hanging = [], []

    async def request(method, url, **kwargs):
        if "id.twitch.tv" in url:
            hanging.append(url)
            await asyncio.Event().wait()
        acted.append(kwargs["params"]["broadcaster_id"])
        return {}
    service.request = request
    async with workers(service.maintain(), service.process(), service.deliver(True)):
        await until(lambda: hanging)
        flood(store, 3, uid="slow", cid="200")
        for i in range(40):
            flood(store, 1, uid=str(5000 + i))
        await until(lambda: len(acted) >= 40, 3)
    assert set(acted) == {"100"}


@pytest.mark.asyncio
async def test_refreshing_one_account_is_serialised_and_uses_each_token_once(service, store):
    login(service, "100", expires_at=0)
    login(service, "200", expires_at=0)
    running, used, most = {}, [], 0

    async def request(method, url, **kwargs):
        nonlocal most
        assert url.endswith("/token")
        token = kwargs["data"]["refresh_token"]
        uid = token.split("-")[1]
        assert not running.get(uid) and token not in used
        running[uid] = True
        used.append(token)
        most = max(most, sum(running.values()))
        await asyncio.sleep(.05)
        running[uid] = False
        return {"access_token": f"new-{uid}-{len(used)}", "refresh_token": f"next-{uid}-{len(used)}", "expires_in": 5000}
    service.request = request
    tokens = await asyncio.gather(*(service.user_token(uid, validate=False) for uid in ("100", "200") * 5))
    assert most == 2 and len(used) == 2 and len(set(tokens)) == 2


@pytest.mark.asyncio
async def test_a_rejected_token_is_refreshed_once_for_all_waiting_requests(service, store):
    login(service, "100")
    refreshed = 0

    async def request(method, url, **kwargs):
        nonlocal refreshed
        await asyncio.sleep(.01)
        if url.endswith("/token"):
            refreshed += 1
            return {"access_token": "fresh", "refresh_token": "next", "expires_in": 5000}
        if kwargs["headers"]["Authorization"] != "Bearer fresh":
            raise TwitchError("twitch_401", 401)
        return {"ok": True}
    service.request = request
    results = await asyncio.gather(*(service.api("GET", "x", account=("100", "channel")) for _ in range(6)))
    assert results == [{"ok": True}] * 6 and refreshed == 1


# --- Falsche Freigabe-Meldung ------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TwitchError("twitch_503", 503), aiohttp.ServerDisconnectedError(), asyncio.TimeoutError(), KeyError("user_id")])
async def test_a_short_outage_does_not_ask_for_a_new_login(service, store, failure):
    login(service, "999", "bot")
    login(service, "100", valid=False)
    login(service, "200", valid=False)
    store.configure("100", False, dict(DEFAULTS))
    store.status("200", "connected")
    broken = True

    async def request(method, url, **kwargs):
        if url.endswith("/validate"):
            if broken:
                raise failure
            return {"client_id": "client", "user_id": kwargs["headers"]["Authorization"][-3:], "scopes": sorted(SCOPES["channel"])}
        if url.endswith("/token"):
            return {"access_token": "app", "expires_in": 9999}
        if broken:
            raise TwitchError("twitch_503", 503)
        return {"data": []}
    service.request = request
    with pytest.raises(TwitchError):
        await service.reconcile()
    assert (store.channel("100")["status"], store.channel("100")["error"]) == ("disabled", "")
    assert (store.channel("200")["status"], store.channel("200")["error"]) == ("connected", "")
    # Alte Meldungen aus früheren Versionen verschwinden, sobald die Freigabe bestätigt ist.
    store.status("100", "error", "Twitch-Freigabe prüfen oder erneut anmelden.")
    broken = False
    await service.reconcile()
    assert (store.channel("100")["status"], store.channel("100")["error"]) == ("disabled", "")


@pytest.mark.asyncio
async def test_a_new_login_clears_the_error_of_a_paused_channel(service, store):
    login(service, "100")
    store.forget_account("100", "channel")
    assert store.channel("100")["status"] == "reauth"
    login(service, "100")
    assert (store.channel("100")["status"], store.channel("100")["error"]) == ("disabled", "")
    # Ein aktiver Channel behält seinen Status, wenn nur das Token erneuert wird.
    store.configure("100", True, dict(DEFAULTS))
    store.status("100", "connected")
    login(service, "100")
    assert store.channel("100")["status"] == "connected"


@pytest.mark.asyncio
async def test_a_revoked_grant_and_a_changed_key_still_ask_for_a_new_login(service, store, monkeypatch):
    login(service, "999", "bot")
    login(service, "100", valid=False)
    store.save_account("200", "channel", "two", "Two", "mit altem Schlüssel verschlüsselt")
    messages = []
    monkeypatch.setattr(service.store, "status", lambda *args, status=store.status: (messages.append(args), status(*args)))

    async def request(method, url, **kwargs):
        if url.endswith("/validate"):
            raise TwitchError("twitch_401", 401)
        return {"access_token": "app", "expires_in": 9999} if url.endswith("/token") else {"data": []}
    service.request = request
    await service.reconcile()
    assert store.account("100") is None
    assert store.channel("100")["status"] == "reauth" and "erneuern" in store.channel("100")["error"]
    assert ("200", "error", "Twitch-Freigabe prüfen oder erneut anmelden.") in messages


# --- Aufräumen alter Verbindungen --------------------------------------------

def subscription(cid, sid, status="authorization_revoked", kind="channel.chat.message"):
    return {"id": sid, "type": kind, "version": "1", "status": status, "condition": {"broadcaster_user_id": cid, "user_id": "999"},
            "transport": {"callback": "https://yamikun.eu/twitch/eventsub"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [aiohttp.ServerDisconnectedError(), asyncio.TimeoutError(), TwitchError("twitch_500", 500)])
async def test_failing_cleanup_does_not_keep_new_channels_waiting(service, store, failure):
    login(service, "999", "bot")
    login(service, "100")
    login(service, "200")
    calls = []

    async def api(method, path, **kwargs):
        if method == "GET":
            return {"data": [subscription("300", "old"), subscription("400", "old2", "enabled"), subscription("200", "dead"),
                             subscription("100", "fine", "enabled")]}
        calls.append((method, kwargs["params"]["id"] if method == "DELETE" else kwargs["json"]["condition"]["broadcaster_user_id"]))
        if method == "DELETE":
            raise failure
        return {}
    service.api = api
    await service.reconcile()
    # Tote Anmeldungen eines aktiven Channels zuerst ersetzen, fremde Reste erst danach.
    assert calls == [("DELETE", "dead"), ("POST", "200"), ("DELETE", "old"), ("DELETE", "old2")]
    assert store.channel("100")["status"] == "connected"
    assert store.channel("200")["status"] == "connecting" and store.channel("200")["error"] == ""


@pytest.mark.asyncio
async def test_hanging_removal_of_failed_subscriptions_does_not_keep_new_channels_waiting(service, store):
    login(service, "999", "bot")
    failed = [str(300 + number) for number in range(30)]
    for cid in ["100", *failed]:
        login(service, cid)
        store.configure(cid, True, dict(DEFAULTS))
    store.configure("200", False, dict(DEFAULTS))
    release, created, removing = asyncio.Event(), [], set()

    async def api(method, path, **kwargs):
        if method == "GET":
            return {"data": [subscription(cid, "dead-" + cid, "notification_failures_exceeded") for cid in failed]}
        if method == "DELETE":
            removing.add(kwargs["params"]["id"])
            await release.wait()
            removing.remove(kwargs["params"]["id"])
            raise asyncio.TimeoutError
        cid = kwargs["json"]["condition"]["broadcaster_user_id"]
        # Erst entfernen, dann neu anlegen: Twitch lässt jede Anmeldung nur einmal zu.
        assert "dead-" + cid not in removing
        created.append(cid)
        return {}
    service.api = api
    task = asyncio.create_task(service.reconcile())
    try:
        await until(lambda: len(removing) > 1, 1)
        # Der neue Channel ist schon verbunden, die hängenden Aufräumarbeiten laufen nebeneinander.
        assert created == ["100"] and store.channel("100")["status"] == "connecting"
        release.set()
        await asyncio.wait_for(task, 2)
    finally:
        task.cancel()
    assert created == ["100", *failed]


@pytest.mark.asyncio
async def test_a_failed_duplicate_is_removed_without_touching_the_working_subscription(service, store):
    login(service, "999", "bot")
    login(service, "100")
    calls = []

    async def api(method, path, **kwargs):
        if method == "GET":
            return {"data": [subscription("100", "dead"), subscription("100", "fine", "enabled"), subscription("100", "dead2")]}
        calls.append((method, (kwargs.get("params") or {}).get("id")))
        return {}
    store.configure("200", False, dict(DEFAULTS))
    service.api = api
    await service.reconcile()
    assert sorted(calls) == [("DELETE", "dead"), ("DELETE", "dead2")]
    assert store.channel("100")["status"] == "connected"


@pytest.mark.asyncio
async def test_hanging_cleanup_does_not_delay_the_status(service, store):
    login(service, "999", "bot")
    login(service, "100")

    async def api(method, path, **kwargs):
        if method == "GET":
            return {"data": [subscription("300", "old")]}
        if method == "DELETE":
            await asyncio.Event().wait()
        return {}
    service.api = api
    async with workers(service.maintain()):
        await until(lambda: store.channel("200")["status"] == "connecting", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("pause", [lambda store: store.configure("100", False, dict(DEFAULTS)), lambda store: store.forget_account("100", "channel")])
@pytest.mark.parametrize("answer", ["enabled", "created", TwitchError("twitch_403", 403)])
async def test_a_channel_paused_during_a_sync_keeps_its_status(service, store, pause, answer):
    login(service, "999", "bot")
    login(service, "100")
    store.configure("200", False, dict(DEFAULTS))
    waiting, release = asyncio.Event(), asyncio.Event()

    async def api(method, path, **kwargs):
        if (method == "GET") == (answer == "enabled"):
            waiting.set()
            await release.wait()
        if method == "GET":
            return {"data": [subscription("100", "fine", "enabled")] if answer == "enabled" else []}
        if isinstance(answer, Exception):
            raise answer
        return {}
    service.api = api
    task = asyncio.create_task(service.reconcile())
    await asyncio.wait_for(waiting.wait(), 1)
    pause(store)
    expected = {key: store.channel("100")[key] for key in ("enabled", "status", "error")}
    release.set()
    await asyncio.wait_for(task, 2)
    assert {key: store.channel("100")[key] for key in expected} == expected


@pytest.mark.asyncio
async def test_a_wrong_status_from_an_earlier_version_is_corrected(service, store):
    login(service, "100")
    store.configure("100", False, dict(DEFAULTS))
    with store.conn:
        store.conn.execute("UPDATE twitch_chat_channels SET status='connecting' WHERE user_id='100'")

    async def api(*args, **kwargs):
        return {"data": []}
    service.api = api
    await service.reconcile()
    assert store.channel("100")["status"] == "disabled"


# --- Spam-Wellen -------------------------------------------------------------

@pytest.mark.asyncio
async def test_one_timeout_covers_all_waiting_messages_of_that_person(service, store):
    store.configure("100", True, AUTOMOD)
    store.configure("200", True, AUTOMOD)
    calls = []

    async def api(method, path, **kwargs):
        calls.append((kwargs["params"]["broadcaster_id"], kwargs["json"]["data"]["user_id"]))
        await asyncio.sleep(.02)
        return {}
    service.api = api
    flood(store, 30, uid="1")
    flood(store, 2, uid="2")
    flood(store, 2, uid="1", cid="200")
    async with workers(service.process(), service.deliver(True)):
        await until(lambda: done(store))
    assert sorted(calls) == [("100", "1"), ("100", "2"), ("200", "1")]
    assert {row["outcome"] for row in rows(store)} == {"sent"}
    assert {row[0] for row in store.conn.execute("SELECT outcome FROM twitch_chat_modlog")} == {"ok"}
    assert store.dashboard("100")["diagnostics"]["last_moderated"]


@pytest.mark.asyncio
async def test_a_timeout_does_not_cover_a_longer_one_or_a_reply(service, store):
    now = time.time()
    store.configure("100", True, {**AUTOMOD, "timeout_seconds": 60})
    run(service.engine, "!coins", now=now - 4, message_id="command")
    run(service.engine, "www.example.com", now=now - 3, message_id="short")
    store.configure("100", True, {**AUTOMOD, "timeout_seconds": 600})
    run(service.engine, "www.example.com/2", now=now - 2, message_id="long")
    durations = []

    async def api(method, path, **kwargs):
        durations.append(kwargs["json"]["data"]["duration"])
        return {}
    service.api = api
    async with workers(service.deliver(True)):
        await until(lambda: len(durations) == 2)
        await asyncio.sleep(.1)
    assert durations == [60, 600]
    assert {row["id"]: row["outcome"] for row in rows(store)} == {"100:command": "", "100:short": "sent", "100:long": "sent"}


@pytest.mark.asyncio
async def test_a_failed_timeout_keeps_the_other_messages_open(service, store):
    store.configure("100", True, AUTOMOD)
    calls = []

    async def api(method, path, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise TwitchError("twitch_500", 500)
        return {}
    service.api = api
    flood(store, 3)
    async with workers(service.process(), service.deliver(True)):
        await until(lambda: done(store))
    assert len(calls) == 2 and {row["outcome"] for row in rows(store)} == {"sent"}


@pytest.mark.asyncio
async def test_a_spammer_does_not_hold_up_others_when_only_deleting(service, store):
    store.configure("100", True, {**AUTOMOD, "timeout_seconds": 0})
    calls, active, most = [], {}, 0

    async def api(method, path, **kwargs):
        nonlocal most
        uid = kwargs["params"]["message_id"].split("-")[0]
        assert not active.get(uid), "eine Aktion je Person zur selben Zeit"
        active[uid] = True
        most = max(most, sum(active.values()))
        await asyncio.sleep(.02)
        active[uid] = False
        calls.append(kwargs["params"]["message_id"])
        return {}
    service.api = api
    now = time.time()
    flood(store, 40, uid="1", now=now - 1)
    flood(store, 1, uid="2", now=now)
    async with workers(service.process(), service.deliver(True)):
        await until(lambda: done(store))
    assert calls.index("2-0") < 5 and len(calls) == len(set(calls)) == 41
    assert most <= 5


@pytest.mark.asyncio
async def test_a_slow_channel_does_not_hold_up_another(service, store):
    store.configure("100", True, AUTOMOD)
    store.configure("200", True, AUTOMOD)
    acted = []

    async def api(method, path, **kwargs):
        if kwargs["params"]["broadcaster_id"] == "100":
            await asyncio.Event().wait()
        acted.append(kwargs["json"]["data"]["user_id"])
        return {}
    service.api = api
    for i in range(300):
        flood(store, 1, uid=str(1000 + i), now=time.time() - 5)
    async with workers(service.process(), service.deliver(True)):
        await asyncio.sleep(.5)
        flood(store, 1, uid="7777", cid="200")
        await until(lambda: "7777" in acted, 3)


@pytest.mark.asyncio
async def test_automod_retries_after_a_connection_error_but_replies_are_not_repeated(service, store):
    store.configure("100", True, AUTOMOD)
    run(service.engine, "www.example.com", now=time.time())
    run(service.engine, "!coins", uid="20", name="neko", now=time.time(), message_id="reply")
    calls = []

    async def api(method, path, **kwargs):
        calls.append(path)
        if calls.count(path) == 1:
            raise aiohttp.ServerDisconnectedError()
        return {}
    service.api = api
    async with workers(service.deliver(True), service.deliver(False)):
        await until(lambda: len(calls) == 2)
        await asyncio.sleep(.1)
        with store.conn:
            store.conn.execute("UPDATE twitch_chat_events SET next_attempt=0")
        await until(lambda: done(store))
    assert sorted(calls) == ["chat/messages", "moderation/bans", "moderation/bans"]


@pytest.mark.asyncio
async def test_a_message_that_is_already_gone_counts_as_deleted(service, store):
    store.configure("100", True, {**AUTOMOD, "timeout_seconds": 0})
    run(service.engine, "www.example.com", now=time.time())

    async def api(*args, **kwargs):
        raise TwitchError("twitch_404", 404)
    service.api = api
    async with workers(service.deliver(True)):
        await until(lambda: done(store))
    assert store.conn.execute("SELECT outcome FROM twitch_chat_modlog").fetchone()[0] == "ok"
    assert store.dashboard("100")["channel"]["error"] == ""


def test_opening_the_store_needs_no_write_lock(store):
    store.conn.execute("PRAGMA busy_timeout=10")
    with locked(store):
        Store(store.conn)


@pytest.mark.asyncio
async def test_pending_moderation_continues_after_a_restart(service, store):
    store.configure("100", True, AUTOMOD)
    flood(store, 4)
    for row in rows(store):
        service.engine.process(dict(row))
    started = asyncio.Event()

    async def hang(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    service.api = hang
    async with workers(service.deliver(True)):
        await asyncio.wait_for(started.wait(), 2)
    restarted, calls = Service(store.conn, "https://yamikun.eu"), []

    async def api(*args, **kwargs):
        calls.append(args)
        return {}
    restarted.api = api
    async with workers(restarted.deliver(True)):
        await until(lambda: done(store))
    assert len(calls) == 1 and {row["outcome"] for row in rows(store)} == {"sent"}


@pytest.mark.asyncio
async def test_pausing_during_a_wave_stops_the_remaining_actions(service, store):
    store.configure("100", True, AUTOMOD)
    calls = []

    async def api(*args, **kwargs):
        calls.append(args)
        store.configure("100", False, dict(AUTOMOD))
        await asyncio.sleep(.01)
        return {}
    service.api = api
    for i in range(20):
        flood(store, 1, uid=str(1000 + i))
    async with workers(service.process(), service.deliver(True)):
        await until(lambda: calls and done(store))
        await asyncio.sleep(.1)
    assert len(calls) <= 5
