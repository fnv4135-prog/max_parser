"""«Опубликовать все» (#81, срочные 1.1, decisions of 06.11).

In each city the urgent posts go from the oldest to the newest: the oldest at
once (as "Опубликовать"), the next ones of the same city as slots every
URGENT_ALL_GAP (10 min); cities - each its own queue. The path is the
scheduled posts and the common delivery (reconcile, retries, no doubles): the
slots are the admin's (ORIGIN_ADMIN), seen and removable in "Отложенные". An
urgent post in the queue is 'queued': off the screen, not in notices; its slot
went out - 'published', the slot was removed - 'skipped'. It goes out even if
the news is older than 3 hours by then: the admin approved it fresh. After the
bot was down it is missed like any admin's scheduled post.
"""
import asyncio
import sqlite3
import sys
import types
from datetime import datetime, timedelta

sys.modules.setdefault("tg_identity", types.ModuleType("tg_identity"))

import main  # noqa: E402
import scheduler.jobs as jobs  # noqa: E402
from database import ORIGIN_ADMIN, db  # noqa: E402
from fakes import ADMIN, BOT_MESSAGE, CHAT, Admin, FakeBot, labels, payloads, set_msk_now  # noqa: E402
from scheduler import urgent as urgent_jobs  # noqa: E402
from utils import clock  # noqa: E402

KAZAN, CHEL, YAR = 8, 9, 10
START = datetime(2026, 10, 7, 12, 0)          # Moscow time of the press


def city(folder_id, name, channel):
    conn = sqlite3.connect(db.db_path)
    conn.execute("INSERT OR IGNORE INTO folders (id, name) VALUES (?, ?)", (folder_id, name))
    if channel:
        conn.execute("INSERT INTO publish_channels (folder_id, channel_id, channel_name) VALUES (?, ?, 'К')",
                     (folder_id, channel))
    conn.commit()
    conn.close()


def urgent(key, minutes_ago, folder_id=1, text=None):
    db.add_post(post_id=key, source="vk", title="t", text=text or f"Пожар на складе, горит крыша {key}", url="u",
                author="a", folder_id=folder_id, published_at=clock.utc_now() - timedelta(minutes=minutes_ago))
    pid = db.get_post_by_source_id(key)["id"]
    db.set_urgent_mode([folder_id], "manual")
    assert db.queue_urgent(pid, "пожар")
    db.set_urgent_approved(pid, needs_media=False, at=clock.utc_now())
    return pid


def state(pid):
    return db.get_urgent(pid)["urgent_status"]


def slots(pid):
    conn = sqlite3.connect(db.db_path)
    rows = conn.execute("SELECT id, scheduled_at, status, origin, channel_ids FROM scheduled_posts "
                        "WHERE post_id = ? ORDER BY id", (pid,)).fetchall()
    conn.close()
    return rows


def at(row):
    return clock.to_msk(datetime.fromisoformat(str(row[1])))


def last(bot):
    text, buttons = bot.last_screen()
    return str(text), buttons


def run_due(monkeypatch, bot, msk):
    set_msk_now(monkeypatch, msk)
    monkeypatch.setattr(jobs, "get_bot", lambda: bot)
    asyncio.run(jobs.check_scheduled_posts())


def world(monkeypatch):
    """Город (1): four urgent posts; Казань: one; Челябинск: one; Ярославль:
    one, but no channels."""
    set_msk_now(monkeypatch, START)
    city(KAZAN, "Казань", "-801")
    city(CHEL, "Челябинск", "-901")
    city(YAR, "Ярославль", None)
    ids = {"g": [urgent(f"vk_-1_{i}", 10 * i + 5) for i in range(1, 5)],   # vk_-1_4 is the oldest
           "k": urgent("vk_-8_1", 20, KAZAN), "c": urgent("vk_-9_1", 30, CHEL), "y": urgent("vk_-10_1", 3, YAR)}
    return ids


def test_confirm_counts_posts_and_cities_and_no_goes_back(monkeypatch):
    ids = world(monkeypatch)
    a = Admin(FakeBot(), build=main._build_dispatcher)
    a.press(f"urg_puball|{ids['k']}")
    text, buttons = last(a.bot)
    assert text == ("Будет опубликовано 7 срочных в 4 городах. Где их несколько - по одной в 10 минут. "
                    "Опубликовать?")
    assert payloads(buttons) == ["urg_puball_yes", f"urg_puball_no|{ids['k']}"]
    a.press(f"urg_puball_no|{ids['k']}")
    assert "vk_-8_1" in last(a.bot)[0] and state(ids["k"]) == "ready"


def test_the_oldest_of_each_city_goes_at_once_the_rest_every_ten_minutes(monkeypatch):
    ids = world(monkeypatch)
    a = Admin(FakeBot(), build=main._build_dispatcher)
    a.press("urg_puball_yes")

    oldest, *rest = reversed(ids["g"])                                     # from the oldest to the newest
    assert state(oldest) == "published" and len(a.bot.sends_to(-501)) == 1 == len(a.bot.sends_to(-502))
    # Город has two channels with different signatures: a slot for each, as publish_now does.
    assert [(at(s), s[2], s[3]) for p in rest for s in slots(p)] == [
        (START + timedelta(minutes=10 * n), "pending", ORIGIN_ADMIN) for n in (1, 1, 2, 2, 3, 3)]
    assert {state(p) for p in rest} == {"queued"}
    assert state(ids["k"]) == state(ids["c"]) == "published"               # other cities - their own queue
    assert len(a.bot.sends_to(-801)) == len(a.bot.sends_to(-901)) == 1
    assert state(ids["y"]) == "ready" and slots(ids["y"]) == []           # no channels: stays
    text = last(a.bot)[0]
    assert text.startswith("Опубликовано 3, в очереди 3, не ушло 1 (нет каналов: 1)") and "<b>Срочные</b>" in text
    assert "В очереди: 1 в 1 городе" in text                              # only Ярославль's is on the screen

    run_due(monkeypatch, FakeBot(), START + timedelta(minutes=10, seconds=30))
    assert [state(p) for p in rest] == ["published", "queued", "queued"]


def test_queued_posts_are_off_the_screen_and_out_of_the_notices(monkeypatch):
    ids = world(monkeypatch)
    monkeypatch.setattr(urgent_jobs, "get_bot", lambda: None)
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    assert db.urgent_queue_counts() == {YAR: 1}
    assert [u["id"] for u in [db.next_urgent()]] == [ids["y"]]
    assert db.new_urgent_between(clock.utc_now() - timedelta(hours=1), clock.utc_now()) == (1, 1)
    asyncio.run(urgent_jobs.urgent_pass())                                 # the worker does not expire them either
    assert {state(p) for p in ids["g"][:3]} == {"queued"}


def test_two_presses_and_two_admins_queue_each_post_once(monkeypatch):
    ids = world(monkeypatch)
    bot = FakeBot()
    real_send = bot.send_message

    async def slow_send(chat_id, text, attachments=None, disable_link_preview=False, notify=True):
        await asyncio.sleep(0.01)
        return await real_send(chat_id, text, attachments, disable_link_preview, notify)
    bot.send_message = slow_send

    async def both():
        return await asyncio.gather(urgent_jobs.publish_all(bot, ADMIN), urgent_jobs.publish_all(bot, 2))
    first, second = asyncio.run(both())
    assert first["published"] + second["published"] == 3
    assert first["queued"] + second["queued"] == 3
    assert all(len(slots(p)) == 2 for p in ids["g"]) and all(len(slots(p)) == 1 for p in (ids["k"], ids["c"]))
    times = sorted(at(s) for p in ids["g"] for s in slots(p))
    assert times == [START + timedelta(minutes=10 * n) for n in (0, 0, 1, 1, 2, 2, 3, 3)]   # one queue
    assert len(bot.sends_to(-501)) == 1 and len(bot.sends_to(-801)) == 1


def test_double_tap_on_yes_does_not_publish_twice(monkeypatch):
    ids = world(monkeypatch)
    bot = FakeBot()
    a = Admin(bot, build=main._build_dispatcher)

    def press_raw(cb):
        return {"update_type": "message_callback",
                "callback": {"callback_id": cb, "payload": "urg_puball_yes", "user": {"user_id": ADMIN}},
                "message": {"recipient": {"chat_id": CHAT}, "body": {"mid": BOT_MESSAGE}}}

    async def double_tap():
        first = asyncio.create_task(a.dp._dispatch(press_raw("tap1")))
        await asyncio.sleep(0)
        await a.dp._dispatch(press_raw("tap2"))
        await first
        await a.dp._dispatch(press_raw("tap3"))                             # a late one: nothing left to queue
    asyncio.run(double_tap())
    assert all(len(slots(p)) == 2 for p in ids["g"])
    assert len(bot.sends_to(-501)) == 1
    assert last(bot)[0].startswith("Опубликовано 0, в очереди 0")


def test_a_slot_removed_in_scheduled_posts_drops_the_urgent_post(monkeypatch):
    ids = world(monkeypatch)
    a = Admin(FakeBot(), build=main._build_dispatcher)
    a.press("urg_puball_yes")
    queued = ids["g"][1]                                                   # the third oldest of the city
    first, second = [s[0] for s in slots(queued)]                          # a slot per signature
    a.press("menu_scheduled")
    a.press("sched_city|1")
    assert f"view_scheduled|{first}" in payloads(last(a.bot)[1])          # shown as any scheduled post
    a.press(f"delete_scheduled|{first}")
    assert state(queued) == "queued"                                       # the other slot still waits
    a.press(f"delete_scheduled|{second}")
    assert state(queued) == "skipped"
    assert state(ids["g"][0]) == "queued"


def test_replacing_the_slot_in_the_plan_drops_the_urgent_post(monkeypatch):
    """The queued slot is also in /today of its city: "Заменить" there puts
    another post into it - the urgent post has no slot any more."""
    ids = world(monkeypatch)
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    queued = ids["g"][0]
    first, second = [s[0] for s in slots(queued)]
    spare = db.get_post_by_source_id("vk_-10_1")["id"]
    assert db.swap_slot_post(first, queued, spare, "Т", None, None)
    assert state(queued) == "queued"
    assert db.swap_slot_post(second, queued, spare, "Т", None, None)
    assert state(queued) == "skipped"
    other = ids["g"][1]                                                    # the other path that changes a post
    for sid in [s[0] for s in slots(other)]:
        db.update_scheduled_post(sid, spare, "Т", None, None)
    assert state(other) == "skipped"


def test_a_queued_post_goes_out_after_three_hours(monkeypatch):
    """The admin approved it fresh; the queue is long."""
    ids = world(monkeypatch)
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    newest = ids["g"][0]
    conn = sqlite3.connect(db.db_path)                                     # the slots moved to much later
    conn.execute("UPDATE scheduled_posts SET scheduled_at = ? WHERE post_id = ?",
                 (clock.msk_to_utc(START + timedelta(hours=4)), newest))
    conn.commit()
    conn.close()
    bot = FakeBot()
    set_msk_now(monkeypatch, START + timedelta(hours=4))
    monkeypatch.setattr(urgent_jobs, "get_bot", lambda: None)
    asyncio.run(urgent_jobs.urgent_pass())                                 # the 3-hour rule runs first
    run_due(monkeypatch, bot, START + timedelta(hours=4, seconds=30))
    assert state(newest) == "published" and len(bot.sends_to(-501)) == 1


def test_after_the_bot_was_down_a_queued_post_is_missed_like_an_admin_post(monkeypatch):
    """delivery.LATE_MINUTES: after a downtime a city does not get in a row
    everything that was due - the same for the admin's scheduled posts."""
    ids = world(monkeypatch)
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    bot = FakeBot()
    run_due(monkeypatch, bot, START + timedelta(minutes=50))               # the bot comes back after 40 min
    assert bot.sends_to(-501) == []
    assert {state(p) for p in ids["g"][:3]} == {"missed"}
    assert {s[2] for p in ids["g"][:3] for s in slots(p)} == {"missed"}


def test_a_failed_slot_drops_the_urgent_post(monkeypatch):
    ids = world(monkeypatch)
    bot = FakeBot(fail_channels={-801})
    result = asyncio.run(urgent_jobs.publish_all(bot, ADMIN))
    assert state(ids["k"]) == "failed" and result["not_sent"] == {"нет каналов": 1, "не ушла в каналы": 1}
    text = urgent_jobs.publish_all_text(result)
    assert text.startswith("Опубликовано 2, в очереди 3, не ушло 2 (") and "нет каналов: 1" in text


def test_the_same_text_in_two_cities_is_published_once(monkeypatch):
    set_msk_now(monkeypatch, START)
    city(KAZAN, "Казань", "-801")
    text = "Пожар на складе на окраине, пострадавших нет, движение перекрыто"
    first = urgent("vk_-1_1", 5, text=text)
    copy = urgent("vk_-8_1", 3, KAZAN, text=text)
    result = asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    assert result == {"published": 1, "queued": 0, "dismissed": 1, "not_sent": {}}
    assert {state(first), state(copy)} == {"published", "duplicate"}


def test_edited_text_and_picked_media_go_into_the_queue(monkeypatch):
    set_msk_now(monkeypatch, START)
    older = urgent("vk_-1_1", 20)
    newer = urgent("vk_-1_2", 5)
    conn = sqlite3.connect(db.db_path)
    conn.execute("UPDATE posts SET media_urls = '[\"tok1\", \"tok2\"]' WHERE id = ?", (newer,))
    conn.commit()
    conn.close()
    assert db.set_urgent_text(newer, "Пожар потушен", None) and db.set_urgent_media_pick(newer, [1])
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    assert state(older) == "published"
    bot = FakeBot()
    run_due(monkeypatch, bot, START + timedelta(minutes=10, seconds=30))
    [sent] = bot.sends_to(-502)
    assert sent[2] == "Пожар потушен"
    assert [a["payload"]["token"] for a in sent[3] if a["type"] == "image"] == ["tok2"]
    assert state(newer) == "published" and "Пожар на складе" in db.get_post_by_id(newer)["text"]


def test_nothing_on_the_screen_says_so():
    db.set_urgent_mode([1], "manual")
    a = Admin(FakeBot(), build=main._build_dispatcher)
    a.press("urg_puball|")
    assert "Новых срочных нет." in last(a.bot)[0] and "Новых срочных нет." in a.bot.answers()
    assert labels(last(a.bot)[1])[0] == "Все срочные (0)"


def test_a_post_older_than_three_hours_on_an_open_screen_is_not_queued(monkeypatch):
    """The confirm screen stayed open; the worker has not expired the post yet."""
    set_msk_now(monkeypatch, START)
    old = urgent("vk_-1_1", 3 * 60 - 1)
    conn = sqlite3.connect(db.db_path)                                     # two minutes later
    conn.execute("UPDATE urgent_posts SET news_at = datetime(news_at, '-2 minutes') WHERE post_id = ?", (old,))
    conn.commit()
    conn.close()
    result = asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    assert slots(old) == [] and state(old) == "ready" and result["published"] == 0
    # The list was read while it was fresh: the claim itself checks the age too.
    assert db.queue_urgent_slots(old, ADMIN, [{"channel_ids": ["-501"], "scheduled_at": clock.utc_now()}]) == db.QUEUE_TAKEN
    assert slots(old) == []


def test_a_copy_that_came_after_the_queueing_is_dismissed_when_the_slot_goes(monkeypatch):
    set_msk_now(monkeypatch, START)
    city(KAZAN, "Казань", "-801")
    text = "Пожар на складе на окраине, пострадавших нет, движение перекрыто"
    urgent("vk_-1_1", 30, text=text + " 1")
    queued = urgent("vk_-1_2", 5, text=text)
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    assert state(queued) == "queued"
    copy = urgent("vk_-8_1", 3, KAZAN, text=text)                          # the network portal again
    run_due(monkeypatch, FakeBot(), START + timedelta(minutes=10, seconds=30))
    assert state(queued) == "published" and state(copy) == "duplicate"


def test_the_minute_job_taking_a_new_slot_does_not_send_it_twice(monkeypatch):
    """While the first signature's slot is sent, the minute delivery job takes
    the second one (it is due now) and is still sending it: it goes out once."""
    from scheduler.delivery import deliver_due
    set_msk_now(monkeypatch, START)
    pid = urgent("vk_-1_1", 5)
    bot = FakeBot()
    real_send = bot.send_message
    ticks = []

    async def send(chat_id, text, attachments=None, disable_link_preview=False, notify=True):
        if int(chat_id) == -501 and not ticks:
            ticks.append(asyncio.create_task(deliver_due(bot)))           # the minute job starts now
            await asyncio.sleep(0.01)                                      # and is inside the -502 send
        if int(chat_id) == -502:
            await asyncio.sleep(0.05)                                      # MAX is slow
        return await real_send(chat_id, text, attachments, disable_link_preview, notify)
    bot.send_message = send

    async def run():
        await urgent_jobs.publish_all(bot, ADMIN)
        await asyncio.gather(*ticks)
    asyncio.run(run())
    assert len(bot.sends_to(-501)) == 1 and len(bot.sends_to(-502)) == 1
    assert state(pid) == "published"


# --- review 06.11: the queue and the rest of the bot -------------------------------

def _in_plan(pid, minutes):
    """The plan already holds the post: a slot of city 1 at START + minutes."""
    post = db.get_post_by_id(pid)
    return db.add_scheduled_post(post_id=pid, channel_ids=["-501"], text=post["text"], folder_id=1,
                                 scheduled_at=clock.msk_to_utc(START + timedelta(minutes=minutes)))


def _spare(key="vk_-1_77"):
    """An approved ordinary post the plan can take instead."""
    db.add_post(post_id=key, source="vk", title="t", url="u", author="a", folder_id=1,
                text="Ремонт дорожного покрытия на центральной улице продлится до конца месяца, "
                     "движение транспорта будет ограничено в обе стороны",
                published_at=clock.utc_now() - timedelta(minutes=1))
    pid = db.get_post_by_source_id(key)["id"]
    db.set_ai_model(pid, "test")
    return pid


def test_a_post_the_plan_holds_leaves_the_plan_slot_when_queued(monkeypatch):
    """The plan holds the urgent post at 12:05, the queue puts it at 12:10:
    the plan slot takes another post - the urgent one goes out once."""
    set_msk_now(monkeypatch, START)
    older = urgent("vk_-1_1", 20)
    newer = urgent("vk_-1_2", 5)
    plan_slot = _in_plan(newer, 5)
    spare = _spare()
    result = asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    assert result["published"] == 1 and result["queued"] == 1 and state(newer) == "queued"
    assert db.get_scheduled_by_id(plan_slot)["post_id"] == spare
    bot = FakeBot()
    run_due(monkeypatch, bot, START + timedelta(minutes=5, seconds=30))
    run_due(monkeypatch, bot, START + timedelta(minutes=10, seconds=30))
    texts = [c[2] for c in bot.sends_to(-501)]
    assert len([t for t in texts if "vk_-1_2" in t]) == 1 and state(newer) == "published"
    assert state(older) == "published"


def test_a_post_the_plan_is_sending_is_not_queued(monkeypatch):
    """The plan slot with the post is going out right now: the queue does not
    take the post - it would go twice."""
    set_msk_now(monkeypatch, START)
    pid = urgent("vk_-1_1", 5)
    plan_slot = _in_plan(pid, 0)
    assert db.claim_slot(plan_slot, clock.utc_now())
    result = asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    assert result["not_sent"] == {urgent_jobs.NOT_SENT_HELD: 1} and state(pid) == "ready"
    assert [s[0] for s in slots(pid)] == [plan_slot]


def test_a_post_scheduled_by_an_admin_is_not_queued(monkeypatch):
    """An admin's slot holds it (and the plan too): the queue leaves both alone."""
    set_msk_now(monkeypatch, START)
    pid = urgent("vk_-1_1", 5)
    post = db.get_post_by_id(pid)
    db.add_scheduled_post(post_id=pid, channel_ids=["-501"], text=post["text"], folder_id=1, origin=ORIGIN_ADMIN,
                          scheduled_at=clock.msk_to_utc(START + timedelta(hours=2)))
    plan_slot = _in_plan(pid, 30)
    _spare()
    result = asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    assert result["not_sent"] == {urgent_jobs.NOT_SENT_HELD: 1} and state(pid) == "ready"
    assert db.get_scheduled_by_id(plan_slot)["post_id"] == pid


def test_a_post_already_published_is_not_queued(monkeypatch):
    set_msk_now(monkeypatch, START)
    pid = urgent("vk_-1_1", 5)
    conn = sqlite3.connect(db.db_path)                                     # its card is still on the screen
    conn.execute("UPDATE posts SET is_posted = 1 WHERE id = ?", (pid,))
    conn.commit()
    conn.close()
    bot = FakeBot()
    result = asyncio.run(urgent_jobs.publish_all(bot, ADMIN))
    assert result["not_sent"] == {urgent_jobs.NOT_SENT_HELD: 1} and slots(pid) == [] and bot.sends_to(-501) == []


def test_a_queued_post_is_not_published_again_from_posts(monkeypatch):
    """/posts (or "Опубликовать" on an old card) while the post waits in the
    queue: publish_now refuses it, the queue sends it."""
    from scheduler.delivery import publish_now
    set_msk_now(monkeypatch, START)
    urgent("vk_-1_1", 20)
    queued = urgent("vk_-1_2", 5)
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    bot = FakeBot()
    result = asyncio.run(publish_now(bot, db.get_post_by_id(queued), [("-501", None)], folder_id=1))
    assert result["already"] and bot.sends_to(-501) == []
    run_due(monkeypatch, bot, START + timedelta(minutes=10, seconds=30))
    assert len(bot.sends_to(-501)) == 1 and state(queued) == "published"


def test_an_edit_made_while_publish_all_runs_goes_to_the_channel(monkeypatch):
    """The list is read at the start; the other city's card is still 'ready'
    while the first city is sent - its edit is taken when its slot is made."""
    set_msk_now(monkeypatch, START)
    city(KAZAN, "Казань", "-801")
    urgent("vk_-1_1", 5)
    kazan = urgent("vk_-8_1", 3, KAZAN)
    bot = FakeBot()
    real_send = bot.send_message

    async def slow(chat_id, text, attachments=None, disable_link_preview=False, notify=True):
        await asyncio.sleep(0.05)
        return await real_send(chat_id, text, attachments, disable_link_preview, notify)
    bot.send_message = slow

    async def run():
        task = asyncio.create_task(urgent_jobs.publish_all(bot, ADMIN))
        await asyncio.sleep(0.01)                                          # city 1 is being sent
        edited = db.set_urgent_text(kazan, "Пожар потушен", None)
        await task
        return edited
    assert asyncio.run(run())
    assert [c[2] for c in bot.sends_to(-801)] == ["Пожар потушен"]


def test_a_second_publish_all_queues_after_the_first(monkeypatch):
    """The city's queue from the first press still waits: the new posts go
    after it, every 10 minutes, none at once."""
    set_msk_now(monkeypatch, START)
    first = [urgent(f"vk_-1_{i}", 10 * i) for i in range(1, 4)]
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    set_msk_now(monkeypatch, START + timedelta(minutes=2))
    later = [urgent("vk_-1_8", 1), urgent("vk_-1_9", 0)]
    bot = FakeBot()
    result = asyncio.run(urgent_jobs.publish_all(bot, ADMIN))
    assert result == {"published": 0, "queued": 2, "dismissed": 0, "not_sent": {}} and bot.sends_to(-501) == []
    times = {p: {at(s).strftime("%H:%M") for s in slots(p)} for p in first + later}
    assert [times[p] for p in reversed(first)] == [{"12:00"}, {"12:10"}, {"12:20"}]
    assert [times[p] for p in later] == [{"12:30"}, {"12:40"}]


def test_replace_in_today_drops_the_other_slot_of_a_queued_post(monkeypatch):
    """City 1 has two signatures - a queued post has two slots. "Заменить" in
    /today on one of them rejects the post: the other slot does not send it."""
    set_msk_now(monkeypatch, START)
    urgent("vk_-1_1", 20)
    queued = urgent("vk_-1_2", 5)
    spare = _spare()
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    first, second = [s[0] for s in slots(queued)]
    sched = db.get_scheduled_by_folder(1, target_date="2026-10-07")
    index = [s["id"] for s in sched].index(first)
    a = Admin(FakeBot(), build=main._build_dispatcher)
    a.press(f"today_replace|1|{first}|{index}|2026-10-07|{queued}")
    assert db.get_scheduled_by_id(first)["post_id"] == spare
    assert db.get_scheduled_by_id(second)["status"] == "cancelled"
    bot = FakeBot()
    run_due(monkeypatch, bot, START + timedelta(minutes=10, seconds=30))
    assert all("vk_-1_2" not in c[2] for c in bot.sends_to(-501) + bot.sends_to(-502))


def test_a_queued_post_is_not_scheduled_again_from_posts(monkeypatch):
    """/posts - "Отложить" on a post waiting in the queue: no second slot."""
    from state import PostEditStates, set_state, user_pending_schedule
    set_msk_now(monkeypatch, START)
    urgent("vk_-1_1", 20)
    queued = urgent("vk_-1_2", 5)
    asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    before = slots(queued)
    a = Admin(FakeBot(), build=main._build_dispatcher)
    set_state(ADMIN, PostEditStates.waiting_time)
    user_pending_schedule[ADMIN] = {"post_id": queued, "channel_ids": ["-501"], "folder_id": 1}
    a.say("2026-10-07 12:15")
    assert slots(queued) == before and "Отложенная публикация не создана" in str(a.bot.last_screen()[0])


def test_publish_all_soon_after_a_post_went_keeps_the_gap(monkeypatch):
    """The first press sent the city's only post at 12:00; a press at 12:02
    queues the new one at 12:10. Ten minutes later - at once again."""
    set_msk_now(monkeypatch, START)
    urgent("vk_-1_1", 5)
    assert asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))["published"] == 1
    set_msk_now(monkeypatch, START + timedelta(minutes=2))
    second = urgent("vk_-1_2", 1)
    result = asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))
    assert result["published"] == 0 and result["queued"] == 1
    assert {at(s).strftime("%H:%M") for s in slots(second)} == {"12:10"}
    run_due(monkeypatch, FakeBot(), START + timedelta(minutes=10, seconds=30))
    set_msk_now(monkeypatch, START + timedelta(minutes=21))
    urgent("vk_-1_3", 1)
    assert asyncio.run(urgent_jobs.publish_all(FakeBot(), ADMIN))["published"] == 1
