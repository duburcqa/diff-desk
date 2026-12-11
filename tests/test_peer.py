"""A review held by two desks, a laptop and a host, each going without the other for as long as it likes."""

import json
import time

import pytest

import peer
from conftest import attached, until

pytestmark = pytest.mark.xdist_group("peer")


def remark(desk, review, text, line, agent=None):
    order = {"review": review, "branch": review, "path": "sample.py", "line": line, "side": "new", "text": text}
    return desk.post("/comments", order, agent=agent)["seq"]


def test_a_review_attached_to_a_host_is_served_there_with_its_work_on_disk(pair):
    (pair.laptop.repo / "kept.py").write_text("changed on disk\n")
    here, there = attached(pair)
    assert there.startswith("refs/diffdesk/peer/")
    served = next(entry for entry in pair.host.get("/data")["branches"] if entry["ref"] == there)
    paths = {file["path"] for file in served["files"]}
    assert {"sample.py", "added.py", "kept.py"} <= paths
    assert here == "feature"
    # Work saved on disk afterwards reaches the host on its own.
    (pair.laptop.repo / "notes.txt").write_text("rewritten on disk\n")
    until(
        lambda: (
            "rewritten on disk"
            in json.dumps(next(entry for entry in pair.host.get("/data")["branches"] if entry["ref"] == there))
        ),
        seconds=30,
    )


def test_comments_written_on_either_side_reach_the_other_numbered_there_and_survive_a_partition(pair):
    here, there = attached(pair)
    # Something the laptop alone holds, so the two desks number what they share differently.
    remark(pair.laptop, "elsewhere", "kept on the laptop", 3)
    first = remark(pair.laptop, here, "written on the laptop", 10)
    uid = next(row["uid"] for row in pair.rows(pair.laptop, here) if row["seq"] == first)
    on_host = until(lambda: pair.held(pair.host, uid), seconds=30)
    assert on_host["seq"] != first
    assert on_host["review"] == there
    # Written on the host, from a phone, naming the first thread by the number the host gives it.
    second = remark(pair.host, there, f"as said in [{on_host['seq']}]", 150)
    second_uid = next(row["uid"] for row in pair.rows(pair.host, there) if row["seq"] == second)
    on_laptop = until(lambda: pair.held(pair.laptop, second_uid), seconds=30)
    assert on_laptop["text"] == f"as said in [{first}]"

    pair.between.is_cut = True
    pair.laptop.post("/reply", {"seq": first, "text": "answered on the laptop"})
    pair.host.post("/reply", {"seq": on_host["seq"], "text": "answered on the phone"})
    pair.host.post("/resolve", {"seq": [on_host["seq"]]})
    pair.host.post("/drop", {"seq": second})
    pair.laptop.post("/reply", {"seq": on_laptop["seq"], "text": "still worth keeping"})
    time.sleep(1)
    assert len(pair.held(pair.laptop, uid)["replies"]) == 1
    pair.between.is_cut = False

    def together(desk):
        row, other = pair.held(desk, uid), pair.held(desk, second_uid)
        said = sorted(answer["text"] for answer in row["replies"])
        return said == ["answered on the laptop", "answered on the phone"] and row["state"] == "resolved" and other

    for desk in (pair.laptop, pair.host):
        until(lambda desk=desk: together(desk), seconds=30)
        # Deleted on the host without the reply the laptop wrote meanwhile: back, open, saying so.
        revived = until(lambda desk=desk: (pair.held(desk, second_uid) or {}).get("revived"), seconds=30)
        assert revived
        assert pair.held(desk, second_uid)["state"] == "open"
        assert [answer["text"] for answer in pair.held(desk, second_uid)["replies"]] == ["still worth keeping"]


def test_a_chat_thread_goes_where_its_review_goes_and_a_chat_watch_hears_nothing_else(pair):
    here, there = attached(pair)
    watching = pair.host.cli("watch", "--chat", "--once", "--timeout", "60", agent="resident")
    # Armed before anything is said, which its first line says.
    assert "watching" in watching.stdout.readline()
    remark(pair.laptop, here, "a thread of the diff, none of the resident's business", 12)
    pair.laptop.post("/chat", {"title": "Kept here", "text": "this one stays on the laptop"})
    pair.laptop.post("/chat", {"title": "Contact jitter", "text": "where does it come from?", "review": here})
    out, _ = watching.communicate(timeout=90)
    assert "Contact jitter" in out
    assert "where does it come from?" in out
    assert "comment(s) with news" not in out
    held = pair.host.get("/chat")["messages"]
    assert [message["title"] for message in held if message.get("title")] == ["Contact jitter"]
    assert held[0]["review"] == there
    # Answered from the host, under the message it answers, which reaches the laptop as its own numbers.
    opened = held[0]["id"]
    pair.host.post("/chat", {"thread": opened, "on": opened, "text": "from the contact normal"}, agent="resident")

    def answered():
        said = pair.laptop.get("/chat")["messages"]
        asked = next(message for message in said if message.get("title") == "Contact jitter")
        return next((m for m in said if m["thread"] == asked["id"] and m.get("on") == asked["id"]), None)

    assert until(answered, seconds=30)["who"] == "agent:resident"


def test_a_tick_and_a_picture_travel_with_the_review(pair, shot):
    here, there = attached(pair)
    pair.host.post("/reviewed", {"marks": {f"{there} added.py": "abc123"}})
    until(lambda: pair.laptop.get("/reviewed")["marks"].get(f"{here} added.py") == "abc123", seconds=30)
    image = pair.laptop.attach("shot.png", shot)["image"]
    order = {"review": here, "branch": here, "path": "sample.py", "line": 11, "side": "new", "text": "look"}
    pair.laptop.post("/comments", {**order, "images": [image]})
    until((pair.host.home / "media" / image["file"]).is_file, seconds=30)


def test_two_desks_merge_the_same_item_to_the_same_thing_whichever_merges_first():
    laptop, host = peer.Clock("aaaa"), peer.Clock("bbbb")
    born = laptop.now()
    remark = {"uid": "aaaa.1", "born": born, "text": "first wording", "state": "open", "replies": []}
    mine, theirs = json.loads(json.dumps(remark)), json.loads(json.dumps(remark))
    before = json.loads(json.dumps(mine))
    mine["edits"] = [{"at": "1", "text": "first wording"}]
    mine["text"] = "laptop wording"
    mine["replies"].append({"uid": "aaaa.2", "who": "you", "text": "a reply"})
    peer.stamp(before, mine, laptop.now())
    host.observe(born)
    before = json.loads(json.dumps(theirs))
    theirs["edits"] = [{"at": "2", "text": "first wording"}]
    theirs["text"] = "host wording"
    theirs["state"] = "resolved"
    peer.stamp(before, theirs, host.now())
    one, other = peer.merged(mine, theirs, "x"), peer.merged(theirs, mine, "x")
    one.pop("revived", None)
    other.pop("revived", None)
    assert one == other
    assert one["text"] in ("laptop wording", "host wording")
    assert one["state"] == "resolved"
    assert [answer["text"] for answer in one["replies"]] == ["a reply"]
    assert len(one["edits"]) == 2


def test_a_reply_deleted_on_one_side_stays_deleted_unless_written_again_on_the_other():
    clock = peer.Clock("aaaa")
    reply = {"uid": "aaaa.2", "born": clock.now(), "text": "a reply"}
    held = {"uid": "aaaa.1", "born": reply["born"], "text": "remark", "replies": [reply]}
    gone = json.loads(json.dumps(held))
    gone["replies"] = []
    peer.stamp(held, gone, clock.now())
    assert peer.merged(gone, held, "x")["replies"] == []
    edited = json.loads(json.dumps(held))
    before = json.loads(json.dumps(edited))
    edited["replies"][0]["text"] = "a reply, reworded after it was deleted elsewhere"
    peer.stamp(before, edited, clock.now())
    kept = peer.merged(gone, edited, "x")
    assert [answer["text"] for answer in kept["replies"]] == ["a reply, reworded after it was deleted elsewhere"]
    assert "gone" not in kept


def test_references_travel_as_uids_and_come_back_as_the_numbers_of_each_desk():
    written = "see [3] and #7, but not `[3]` in code"
    out = peer.references(written, {"3": "aaaa.x"}, {"7": "aaaa.m7"})
    assert out == "see [~aaaa.x] and #~aaaa.m7, but not `[3]` in code"
    assert peer.references(out, {"aaaa.x": "12"}, {"aaaa.m7": "40"}) == "see [12] and #40, but not `[3]` in code"
    # Something the receiving desk does not hold stays the token it travelled as.
    assert peer.references(out, {}, {}) == out


def test_one_reply_posted_from_both_desks_apart_keeps_the_earlier_post_and_owes_the_later_one():
    reply = {"uid": "aaaa.2", "born": "1", "text": "a reply", "github": "posted"}
    mine = {**reply, "prComment": 900, "prNode": "N900", "clock": {"github": "2"}}
    theirs = {**reply, "prComment": 905, "prNode": "N905", "clock": {"github": "3"}}
    one, other = peer.merged(mine, theirs, "x"), peer.merged(theirs, mine, "x")
    assert one == other
    assert one["prComment"] == 900
    assert one["dupes"] == [{"prComment": 905, "prNode": "N905"}]
    # Taken off the pull request by either desk, it is owed by neither.
    cleared = peer.merged({**one, "dupesCleared": ["N905"]}, theirs, "x")
    assert "dupes" not in cleared


def test_what_a_desk_wrote_comes_back_from_its_host_as_no_news(pair, tmp_path):
    here, _ = attached(pair)
    seq = remark(pair.laptop, here, "an agent's own thread", 14, agent="scribe")
    uid = next(row["uid"] for row in pair.rows(pair.laptop, here) if row["seq"] == seq)
    until(lambda: pair.held(pair.host, uid), seconds=30)
    report = tmp_path / "bench.html"
    report.write_text("<title>Bench</title><p>numbers</p>")
    order = {"title": "Benchmark", "text": "pinned", "review": here, "report": str(report)}
    pair.laptop.post("/chat", order, agent="scribe")

    def pinned_on_host():
        said = pair.host.get("/chat")["messages"]
        return next((message for message in said if message.get("title") == "Benchmark"), None)

    assert until(pinned_on_host, seconds=30)["report"] == {
        "title": f"bench.html (on {peer.desk_name()})",
        "elsewhere": True,
    }
    # Several rounds later, the laptop still holds its thread as its agent left it, and its report as it pinned it.
    time.sleep(1.5)
    assert pair.held(pair.laptop, uid)["eventBy"] == "agent:scribe"
    mine = next(message for message in pair.laptop.get("/chat")["messages"] if message.get("title") == "Benchmark")
    assert mine["report"]["key"]


def test_where_a_thread_stands_on_github_survives_a_merge_before_any_comment_id_is_known():
    remark = {"uid": "aaaa.1", "born": "1", "text": "remark"}
    mine = {**remark, "prThread": "T1", "clock": {"prThread": "2"}}
    assert peer.merged(mine, remark, "x")["prThread"] == "T1"
    assert peer.merged(remark, mine, "x")["prThread"] == "T1"
