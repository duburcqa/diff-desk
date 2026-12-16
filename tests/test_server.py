"""The desk's endpoints: what it serves, what it records, and how an agent reads the comments back out."""

import concurrent.futures
import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import gen_diff_data
import serve_diff
from conftest import AGENT, FILE_LINES, FIRST_EDIT, ROOT, SECOND_EDIT, free_port, until
from desk import one_ref
from serve_diff import is_refusal

# What one of these records the next reads back out of the same desk, so they belong to one worker of a parallel run
# rather than being spread over several, each holding a desk that never heard the rest.
pytestmark = pytest.mark.xdist_group("server")


def read(desk, route):
    with urllib.request.urlopen(f"{desk.url}{route}", timeout=30) as answer:
        return answer.status, answer.read()


def test_the_page_and_its_payload_are_served(desk):
    status, body = read(desk, "/")
    assert status == 200
    assert b"<title>" in body and b"__DIFF_DATA__" not in body
    assert desk.get("/data")["branches"][0]["ref"] == "feature"


def test_the_payload_reads_whole_while_it_is_written_anew(payload, tmp_path, monkeypatch):
    # Every page load writes the payload anew while the page and the desk's own requests read it, so a reader must find
    # the one before or the one after, and never a file being written.
    for name, file in (("DATA", "diff_data.json"), ("PAGE", "diff_desk.html"), ("PULLS", "pulls.json")):
        monkeypatch.setattr(serve_diff, name, tmp_path / file)
    serve_diff.serve_payload(payload)
    written = threading.Event()

    def write():
        for _ in range(200):
            serve_diff.serve_payload(payload)
        written.set()

    writer = threading.Thread(target=write)
    writer.start()
    torn = 0
    while not written.is_set():
        try:
            json.loads(serve_diff.DATA.read_bytes())
        except json.JSONDecodeError:
            torn += 1
    writer.join()
    assert torn == 0


def test_an_unknown_route_is_refused(desk):
    with pytest.raises(urllib.error.HTTPError) as raised:
        read(desk, "/nowhere")
    assert raised.value.code == 404


def test_branches_are_offered_for_the_picker(desk):
    info = desk.get(f"/refs?dir={urllib.parse.quote(str(desk.repo))}&base=main")
    assert info["current"] == "main"
    assert info["refs"] == [{"ref": "feature", "ahead": 1}]


def test_pull_requests_are_offered_beside_the_branches(desk):
    info = desk.get(f"/refs?dir={urllib.parse.quote(str(desk.repo))}&base=main")
    # A repository with no GitHub remote has no pull requests to offer, and says so rather than omitting the key.
    assert info["pulls"] == []
    assert info["upstream"] == ""


def test_the_python_files_of_a_view_are_lined_up_by_statement(desk):
    query = urllib.parse.urlencode(
        [
            ("dir", str(desk.repo)),
            ("oldrev", "main"),
            ("rev", "feature"),
            ("path", "pkg/sub/deep.py"),
            ("path", "sample.py"),
        ]
    )
    files = desk.get(f"/semantic?{query}")["files"]
    deep = files["pkg/sub/deep.py"]
    assert (deep["old"][1], deep["new"][1]) == ("    return 1", "    return 2")
    kind, spans, _ = deep["newInfo"][1]
    assert kind == "edit"
    assert [deep["new"][1][low:high] for low, high in spans] == ["2"]
    # Lines of prose are no Python, and are left to the line diff.
    assert "sample.py" not in files


def test_a_slice_of_the_file_fills_a_gap(desk):
    where = f"/lines?dir={urllib.parse.quote(str(desk.repo))}&rev=feature&path=sample.py&from=20&to=24"
    answer = desk.get(where)
    assert answer["total"] == FILE_LINES
    assert answer["lines"] == [f"line {number}" for number in range(20, 25)]
    # A revision the page did not ask for must not leak in: the branch's own content is what a gap is filled with.
    edited = desk.get(
        f"/lines?dir={urllib.parse.quote(str(desk.repo))}&rev=feature&path=sample.py&from={SECOND_EDIT}&to={SECOND_EDIT}"
    )
    assert edited["lines"] == [f"line {SECOND_EDIT} rewritten"]
    ranged = desk.get(
        f"/lines?dir={urllib.parse.quote(str(desk.repo))}&rev=main&path=sample.py&from={SECOND_EDIT}&to={SECOND_EDIT}"
    )
    assert ranged["lines"] == [f"line {SECOND_EDIT}"]
    # Which string the slice starts inside, on each side: the docstring around the first edit stands on both, and a
    # slice starting above it stands in code.
    inside = desk.get(
        f"/lines?dir={urllib.parse.quote(str(desk.repo))}&rev=feature&path=sample.py&from={FIRST_EDIT}&to={FIRST_EDIT}"
        f"&oldrev=main&oldfrom={FIRST_EDIT}"
    )
    assert inside["opens"] == ['"""', '"""']
    assert answer["opens"] == ["", ""]


def test_a_gap_fills_while_the_blocks_bounding_it_still_read_as_the_page_holds_them(desk):
    written = desk.repo / "wide.py"
    kept = written.read_text()
    lines = kept.split("\n")
    try:
        # The lines the page holds on either side of the gap it is filling, at the numbers it holds them.
        anchors = urllib.parse.quote(json.dumps([[4, lines[3]], [8, lines[7]]]))
        asked = f"/lines?dir={urllib.parse.quote(str(desk.repo))}&path=wide.py&from=5&to=7&anchors={anchors}"
        assert desk.get(asked)["lines"] == lines[4:7]

        # A line written further down leaves those numbers naming the same lines, so the block is still the reader's.
        written.write_text(kept.replace(lines[19], "SAID_BELOW = 1"))
        assert desk.get(asked)["lines"] == lines[4:7]

        # A line written above them moves every number below it, and the gap still holds the lines it held: the anchors
        # are found where they now read, agree on the shift, and what lies between them is what comes back.
        written.write_text("SAID_ABOVE = 1\n" + kept)
        assert desk.get(asked)["lines"] == lines[4:7]

        # An anchor rewritten is the block itself moving under the reader, which no shift accounts for.
        written.write_text(kept.replace(lines[3], "SAID_AT_THE_EDGE = 1"))
        moved = desk.get(asked)
        assert moved["stale"]
        assert moved["lines"] == []

        # Lines taken from inside the gap leave the two anchors disagreeing on where the block now is.
        written.write_text("\n".join(lines[:5] + lines[6:]))
        assert desk.get(asked)["stale"]
        # A revision cannot move, so a slice of one is answered whatever the work on disk says.
        committed = f"/lines?dir={urllib.parse.quote(str(desk.repo))}&rev=feature&path=wide.py&from=5&to=7"
        assert desk.get(committed)["lines"] == lines[4:7]

        # Asked by branch, the desk reads what a refresh would build that branch's diff from: the ref while the branch
        # is not the one checked out, whatever the work on disk says, and the work on disk once it is.
        by_ref = (
            f"/lines?dir={urllib.parse.quote(str(desk.repo))}&ref=feature&path=wide.py&from=5&to=7&anchors={anchors}"
        )
        assert desk.get(by_ref)["lines"] == lines[4:7]
        written.write_text(kept)
        gen_diff_data.run(desk.repo, "checkout", "-q", "feature")
        assert desk.get(by_ref)["lines"] == lines[4:7]
        written.write_text(written.read_text().replace(lines[3], "SAID_AT_THE_EDGE = 1"))
        assert desk.get(by_ref)["stale"]
    finally:
        gen_diff_data.run(desk.repo, "checkout", "-q", "--", "wide.py")
        gen_diff_data.run(desk.repo, "checkout", "-q", "main")
        written.write_text(kept)


def test_a_slice_beyond_the_file_is_clamped(desk):
    beyond = FILE_LINES + 40
    where = f"/lines?dir={urllib.parse.quote(str(desk.repo))}&rev=feature&path=sample.py&from={FILE_LINES}&to={beyond}"
    answer = desk.get(where)
    assert answer["lines"] == [f"line {FILE_LINES}"]
    assert answer["to"] == FILE_LINES


def test_a_batch_is_recorded_numbered_and_read_back_past_a_cursor(desk):
    first = desk.post(
        "/comments",
        [
            {"branch": "feature", "path": "sample.py", "line": 10, "endLine": 12, "side": "new", "text": "the range"},
            {"branch": "feature", "path": "sample.py", "line": 150, "side": "old", "text": "the removal"},
        ],
    )
    assert first["ok"] and first["batch"] >= 1
    rows = desk.get("/comments")
    assert [row["seq"] for row in rows][-2:] == [first["seq"] - 1, first["seq"]]
    assert all(row["batch"] == first["batch"] for row in rows[-2:])
    assert all(row["state"] == "open" for row in rows[-2:])

    # A cursor is what lets an agent pick up only what it has not seen.
    assert desk.get(f"/comments?since={first['seq']}") == []
    assert [row["text"] for row in desk.get(f"/comments?since={first['seq'] - 2}")] == ["the range", "the removal"]

    second = desk.post(
        "/comments", {"branch": "feature", "path": "added.py", "line": 1, "side": "new", "text": "alone"}
    )
    assert second["batch"] == first["batch"] + 1
    assert [row["text"] for row in desk.get(f"/comments?since={first['seq']}")] == ["alone"]


def test_resolving_closes_only_what_was_named_and_can_be_undone(desk):
    marked = desk.post("/comments", {"branch": "feature", "path": "sample.py", "line": 8, "side": "new", "text": "one"})
    other = desk.post("/comments", {"branch": "feature", "path": "sample.py", "line": 9, "side": "new", "text": "two"})
    outcome = desk.post("/resolve", {"seq": [marked["seq"]], "answer": "done in abc1234"}, agent=AGENT)
    assert outcome["resolved"] == 1
    rows = {row["seq"]: row for row in desk.get("/comments")}
    closed = rows[marked["seq"]]
    assert closed["state"] == "resolved"
    # Closing keeps the remark and files the answer as a reply of its own, so nothing about it is lost.
    assert closed["text"] == "one"
    assert [(reply["who"], reply["text"]) for reply in closed["replies"]] == [(f"agent:{AGENT}", "done in abc1234")]
    assert rows[other["seq"]]["state"] == "open"

    reopened = desk.post("/resolve", {"seq": [marked["seq"]], "resolved": False})
    assert reopened["state"] == "open"
    again = {row["seq"]: row for row in desk.get("/comments")}[marked["seq"]]
    assert again["state"] == "open"
    assert len(again["replies"]) == 1

    # Closed again with the very answer the thread already ends with, from the same author: closed, and said once.
    assert desk.post("/resolve", {"seq": [marked["seq"]], "answer": "done in abc1234"}, agent=AGENT)["resolved"] == 1
    once = {row["seq"]: row for row in desk.get("/comments")}[marked["seq"]]
    assert once["state"] == "resolved"
    assert len(once["replies"]) == 1


def test_anyone_can_reply_without_closing_the_thread(desk):
    made = desk.post("/comments", {"branch": "feature", "path": "sample.py", "line": 11, "side": "new", "text": "why?"})
    assert desk.post("/reply", {"seq": made["seq"], "text": "because of X"}, agent=AGENT)["replies"] == 1
    assert desk.post("/reply", {"seq": made["seq"], "text": "then what about Y"})["replies"] == 2
    # Said again word for word by the same author, it is refused: a thread already ending with these words is a press
    # repeated, never a second answer.
    assert desk.post("/reply", {"seq": made["seq"], "text": "then what about Y"})["ok"] is False
    row = {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]
    assert [(reply["who"], reply["text"]) for reply in row["replies"]] == [
        (f"agent:{AGENT}", "because of X"),
        ("you", "then what about Y"),
    ]
    assert row["state"] == "open"
    assert desk.post("/reply", {"seq": made["seq"], "text": "   "})["ok"] is False
    assert desk.post("/reply", {"seq": 99999, "text": "nowhere"})["ok"] is False


def test_an_agent_opens_a_thread_of_its_own(desk):
    opening = desk.cli("remark", "feature", f"sample.py:{FIRST_EDIT - 1}-{FIRST_EDIT}", "worth", "a", "look")
    said = opening.communicate(timeout=60)[0]
    assert opening.returncode == 0, said
    row = desk.get("/comments")[-1]
    assert said.startswith(f"opened [{row['seq']}]")
    assert (row["who"], row["text"], row["line"], row["endLine"], row["side"]) == (
        f"agent:{AGENT}",
        "worth a look",
        FIRST_EDIT - 1,
        FIRST_EDIT,
        "new",
    )
    # Anchored on the lines the diff shows, so the thread still finds its place once they move.
    assert row["anchor"] == f"line {FIRST_EDIT} rewritten"
    # Read from the hunk alone, which starts two lines above the range.
    assert row["around"]["above"] == [f"line {FIRST_EDIT - 3}", f"line {FIRST_EDIT - 2}"]
    # The agent's own word is no news to that agent watching the review.
    assert row["eventBy"] == f"agent:{AGENT}"

    # Lines the diff does not show are refused rather than recorded where no thread can be drawn.
    missed = desk.cli("remark", "feature", "kept.py:1", "nowhere")
    assert "not in the diff" in missed.communicate(timeout=60)[0] and missed.returncode != 0

    # The author is the one the request is made by, whatever its body claims: a pull request's author is one a sync
    # brings back, and another agent is one that names itself.
    claimed = desk.post(
        "/comments", {"branch": "feature", "path": "sample.py", "line": 8, "side": "new", "text": "x", "who": "octocat"}
    )
    assert "who" not in {held["seq"]: held for held in desk.get("/comments")}[claimed["seq"]]
    posed = desk.post(
        "/comments",
        {"branch": "feature", "path": "sample.py", "line": 8, "side": "new", "text": "y", "who": "agent:other"},
        agent=AGENT,
    )
    assert {held["seq"]: held for held in desk.get("/comments")}[posed["seq"]]["who"] == f"agent:{AGENT}"

    # The agent's remark is this desk's to reword and to send, as the reader's is.
    assert desk.post("/edit", {"seq": row["seq"], "text": "worth a second look"})["ok"]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/21#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 21, "seq": [row["seq"]]})["ok"]
    sent = {held["seq"]: held for held in desk.get("/comments")}[row["seq"]]
    assert (sent["github"], sent["who"]) == ("posted", f"agent:{AGENT}")


def test_a_write_names_its_author_or_is_refused(desk):
    made = desk.post(
        "/comments", {"branch": "feature", "path": "sample.py", "line": 9, "side": "new", "text": "whose?"}
    )
    held = len(desk.get("/comments"))

    # Nobody named, a name standing for someone else, or one no agent can carry: refused, and nothing written.
    for headers in ({}, {"X-Desk-Agent": "you"}, {"X-Desk-Agent": "GitHub"}, {"X-Desk-Agent": "two words"}):
        request = urllib.request.Request(
            f"{desk.url}/reply",
            data=json.dumps({"seq": made["seq"], "text": "from nowhere"}).encode(),
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=30)
        assert refused.value.code == 403
        assert json.loads(refused.value.read())["ok"] is False
    assert len(desk.get("/comments")) == held
    assert {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]["replies"] == []

    # The command line refuses the same way, with the desk's reason, rather than reading as a desk that is down.
    unnamed = desk.cli("reply", str(made["seq"]), "from nowhere", agent="")
    said = unnamed.communicate(timeout=60)[0]
    assert unnamed.returncode != 0 and "say who is writing" in said

    # A reaction goes out under the reader's account, so it is the reader's alone.
    assert desk.post("/react", {"seq": made["seq"], "content": "EYES"}, agent=AGENT)["ok"] is False

    # Two agents are two authors, each named as it named itself.
    desk.post("/reply", {"seq": made["seq"], "text": "one view"}, agent=AGENT)
    desk.post("/reply", {"seq": made["seq"], "text": "another view"}, agent="astra")
    row = {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]
    assert [answer["who"] for answer in row["replies"]] == [f"agent:{AGENT}", "agent:astra"]


def test_rewriting_a_comment_or_one_of_its_replies_keeps_what_it_said_before(desk):
    made = desk.post(
        "/comments", {"branch": "feature", "path": "sample.py", "line": 12, "side": "new", "text": "first"}
    )
    assert desk.post("/edit", {"seq": made["seq"], "text": "second"})["edits"] == 1
    assert desk.post("/edit", {"seq": made["seq"], "text": "third"})["edits"] == 2
    row = {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]
    assert row["text"] == "third"
    assert [earlier["text"] for earlier in row["edits"]] == ["first", "second"]
    assert desk.post("/edit", {"seq": made["seq"], "text": " "})["ok"] is False

    desk.post("/reply", {"seq": made["seq"], "text": "the plain answer"}, agent=AGENT)
    desk.post("/reply", {"seq": made["seq"], "text": "a second answer"})
    heard = {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]["event"]
    # A reply is named by its place in the thread, which is how dropping one already names it.
    assert desk.post("/edit", {"seq": made["seq"], "reply": 0, "text": "the answer, better worded"})["edits"] == 1
    threaded = {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]
    assert [answer["text"] for answer in threaded["replies"]] == ["the answer, better worded", "a second answer"]
    # Every wording is kept where it was said: the reply's own history, and the remark's left as it stood.
    assert [earlier["text"] for earlier in threaded["replies"][0]["edits"]] == ["the plain answer"]
    assert [earlier["text"] for earlier in threaded["edits"]] == ["first", "second"]
    assert threaded["text"] == "third"
    # Stamped as the latest news, so an agent watching the thread hears the rewording as it hears a reply.
    assert threaded["event"] > heard
    assert desk.post("/edit", {"seq": made["seq"], "reply": 2, "text": "no such reply"})["ok"] is False
    assert desk.post("/edit", {"seq": made["seq"], "reply": 0, "text": " "})["ok"] is False

    printed = desk.cli("comments", "--all").communicate(timeout=60)[0]
    assert f"[0] agent:{AGENT}" in printed
    assert "the answer, better worded" in printed
    # What it said before, under the reply that said it.
    assert "the plain answer" in printed


def test_a_refusal_is_told_apart_from_a_failure_worth_retrying():
    # What GitHub says when it rejects the comment itself, against what it says when the attempt simply did not happen.
    assert is_refusal("gh: Unprocessable Entity (HTTP 422)")
    assert is_refusal("gh: Not Found (HTTP 404)")
    assert is_refusal("gh: Forbidden (HTTP 403)")
    assert not is_refusal("dial tcp: lookup api.github.com: no such host")
    assert not is_refusal("gh: Internal Server Error (HTTP 500)")
    assert not is_refusal("context deadline exceeded")


def test_a_call_github_never_answers_is_a_failed_answer(monkeypatch):
    monkeypatch.setenv("DIFF_DESK_GH", f'{sys.executable} -c "import time; time.sleep(30)"')
    started = time.monotonic()
    told = gen_diff_data.gh("api", "user", repeatable=True, budget=1)
    assert told.returncode != 0 and "no answer" in told.stderr
    assert time.monotonic() - started < 5


def test_what_github_last_answered_stands_while_it_is_asked_again_in_the_background(monkeypatch):
    monkeypatch.setattr(gen_diff_data, "REMEMBERED", {"slow": "what it said last time"})
    monkeypatch.setattr(gen_diff_data, "ASKING", set())
    monkeypatch.setattr(gen_diff_data, "WANTED", set())
    heard, asked = [], []
    monkeypatch.setattr(gen_diff_data, "LISTENERS", [heard.append])

    def slow():
        asked.append(time.monotonic())
        time.sleep(0.5)
        return f"what it says now, asked {len(asked)} time(s)"

    started = time.monotonic()
    assert gen_diff_data.recalled("slow", slow) == "what it said last time"
    assert time.monotonic() - started < 0.3
    # Asked twice more while the question is out, it goes out once more as it lands, so nobody who asked is answered
    # with older news than their asking, and a question is never out twice.
    assert gen_diff_data.recalled("slow", slow) == "what it said last time"
    assert gen_diff_data.recalled("slow", slow) == "what it said last time"
    until(lambda: "slow" not in gen_diff_data.ASKING, seconds=5.0)
    assert len(asked) == 2
    assert gen_diff_data.REMEMBERED["slow"] == "what it says now, asked 2 time(s)"
    # Every answer that was news reached the listeners, once each. The same answer again is no news, and no answer
    # leaves what is remembered standing.
    assert heard == ["slow", "slow"]
    same = "what it says now, asked 2 time(s)"
    assert gen_diff_data.recalled("slow", lambda: same) == same
    until(lambda: "slow" not in gen_diff_data.ASKING, seconds=5.0)
    assert gen_diff_data.recalled("slow", lambda: None) == "what it says now, asked 2 time(s)"
    until(lambda: "slow" not in gen_diff_data.ASKING, seconds=5.0)
    assert heard == ["slow", "slow"]


def test_only_a_call_that_never_reached_github_is_worth_making_again():
    again = gen_diff_data.worth_asking_again
    # A call that never left the machine, which GitHub cannot have acted on however the caller means to use it.
    assert again("error connecting to api.github.com check your internet connection", repeatable=False)
    assert again("dial tcp: lookup api.github.com: no such host", repeatable=False)
    assert again("net/http: TLS handshake timeout", repeatable=False)
    # An answer lost on the way back says nothing of what GitHub did with the call, so only a call that can be made
    # twice without leaving a second mark is made again.
    assert again("read tcp 10.0.0.2:443: connection reset by peer", repeatable=True)
    assert not again("read tcp 10.0.0.2:443: connection reset by peer", repeatable=False)
    assert not again('Post "https://api.github.com/graphql": context deadline exceeded', repeatable=False)
    # What GitHub answered, which says the same however often it is asked.
    assert not again("gh: Not Found (HTTP 404)", repeatable=True)
    assert not again("gh: Bad credentials (HTTP 401)", repeatable=True)
    assert not again("gh: Unprocessable Entity (HTTP 422)", repeatable=True)


def test_a_comment_bound_for_github_waits_rather_than_being_lost(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 13, "side": "new", "text": "for the PR"}],
            "github": True,
        },
    )
    rows = {row["seq"]: row for row in desk.get("/comments")}
    assert rows[made["seqs"][0]]["github"] == "pending"

    # Unreachable: the attempt did not happen, so the comment stays owed with its reason and a retry sweeps it up.
    desk.github_answers(code=1, err="dial tcp: lookup api.github.com: no such host")
    outcome = desk.post("/publish", {"repo": "someone/somewhere", "pr": 1, "seq": made["seqs"]})
    assert outcome["ok"] is False
    assert outcome["sent"] == 0
    kept = {row["seq"]: row for row in desk.get("/comments")}[made["seqs"][0]]
    assert kept["github"] == "failed"
    assert kept["text"] == "for the PR"
    assert "no such host" in kept["error"]
    owed = {row["seq"] for row in desk.get("/comments") if row["github"] in ("pending", "failed")}
    assert made["seqs"][0] in owed

    # It lands on a later try, and what it landed in is recorded against it.
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/1#pullrequestreview-42"}))
    landed = desk.post("/publish", {"repo": "someone/somewhere", "pr": 1})
    assert landed["ok"] is True
    assert landed["sent"] >= 1
    # This one is no longer waiting. What the sweep leaves behind is whatever was only bound, which stays waiting until
    # somebody asks for it by name.
    still = {row["seq"] for row in desk.get("/comments") if row["github"] in ("pending", "failed")}
    assert made["seqs"][0] not in still
    posted = {row["seq"]: row for row in desk.get("/comments")}[made["seqs"][0]]
    assert posted["github"] == "posted"
    assert posted["reviewUrl"].endswith("pullrequestreview-42")
    assert "error" not in posted

    # A summary is a review's body, so a submission carrying one goes out as a review, comments and all. Without one
    # they go out as themselves, a request each, and a failure part way leaves what already landed standing as posted.
    pair = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 14, "side": "new", "text": "first of two"},
                {"branch": "feature", "path": "sample.py", "line": 15, "side": "new", "text": "second of two"},
            ],
            "github": True,
        },
    )["seqs"]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/1#pullrequestreview-43"}))
    before = len(desk.github_calls())
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 1, "seq": pair, "summary": "the whole lot"})["ok"]
    review = json.loads([call for call in desk.github_calls()[before:] if "/reviews" in call][-1].split(" <<< ", 1)[1])
    assert review["body"] == "the whole lot"
    assert [comment["body"] for comment in review["comments"]] == ["first of two", "second of two"]

    stopping = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 16, "side": "new", "text": "goes out"},
                {"branch": "feature", "path": "sample.py", "line": 17, "side": "new", "text": "does not"},
            ],
            "github": True,
        },
    )["seqs"]
    desk.github_answers(
        rules=[
            {"match": "--jq", "out": "c0ffee2"},
            {
                "match": "/comments",
                "out": json.dumps({"html_url": "https://github.com/x/y/pull/1#comment-7"}),
                "times": 1,
            },
            {"match": "/comments", "code": 1, "err": "gh: Unprocessable Entity (HTTP 422)"},
        ]
    )
    outcome = desk.post("/publish", {"repo": "someone/somewhere", "pr": 1, "seq": stopping})
    assert (outcome["ok"], outcome["sent"]) == (False, 1)
    told = {row["seq"]: row for row in desk.get("/comments")}
    assert told[stopping[0]]["github"] == "posted"
    assert told[stopping[1]]["github"] == "refused"

    # A number nobody wrote is not a post at all, and is said so rather than answered as a send that sent nothing.
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/1#pullrequestreview-42"}))
    before = len(desk.github_calls())
    unknown = desk.post("/publish", {"repo": "someone/somewhere", "pr": 1, "seq": [99999]})
    assert unknown["ok"] is False
    assert "99999" in unknown["error"]
    assert desk.github_calls()[before:] == []


def test_sending_a_thread_closed_here_resolves_it_on_the_pull_request(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 16, "side": "new", "text": "close me"}],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/3#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 3, "seq": [seq]})["ok"]

    # Closing it here says nothing to the pull request: what goes out is what the reader sends, when they send it.
    desk.post("/resolve", {"seq": [seq]})
    rows = {row["seq"]: row for row in desk.get("/comments")}
    assert rows[seq]["state"] == "resolved"
    assert rows[seq]["prResolve"] == "none"

    # Unreachable when the thread is sent: it says so with its reason, and nothing pretends the pull request agrees.
    desk.github_answers(code=1, err="dial tcp: lookup api.github.com: no such host")
    outcome = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 3})
    assert outcome["ok"] is False
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["prResolve"] == "failed"

    # A pull request that holds no thread of ours settles nothing: claiming resolved here would be claiming GitHub's
    # agreement without it, which is worse than saying it is still owed.
    empty = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}}
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(empty)}])
    desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 3})
    unfound = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert unfound["prResolve"] == "failed"
    assert "could not be found" in unfound["prResolveError"]

    # A mutation that answers without saying the thread is resolved is not a resolution either.
    quiet = {"data": {"resolveReviewThread": {"thread": {"isResolved": False}}}}
    desk.github_answers(
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {
                                    "reviewThreads": {
                                        "nodes": [
                                            {
                                                "id": "T_ours",
                                                "isResolved": False,
                                                "comments": {
                                                    "nodes": [
                                                        {
                                                            "databaseId": 9,
                                                            "body": "close me",
                                                            "path": "sample.py",
                                                            "author": {"login": "duburcqa"},
                                                        }
                                                    ]
                                                },
                                            }
                                        ]
                                    }
                                }
                            }
                        }
                    }
                ),
            },
            {"match": "resolveReviewThread", "out": json.dumps(quiet)},
        ]
    )
    desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 3})
    unsure = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert unsure["prResolve"] == "failed"
    assert "did not report" in unsure["prResolveError"]

    # The thread that holds our comment is the one resolved, found by the body this desk posted.
    threads = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "id": "T_other",
                                "isResolved": False,
                                "comments": {"nodes": [{"body": "someone else's remark", "path": "sample.py"}]},
                            },
                            {
                                "id": "T_ours",
                                "isResolved": False,
                                "comments": {"nodes": [{"body": "close me", "path": "sample.py"}]},
                            },
                        ]
                    }
                }
            }
        }
    }
    desk.github_answers(
        rules=[
            {"match": "reviewThreads", "out": json.dumps(threads)},
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ]
    )
    landed = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 3})
    assert landed["resolved"] == 1
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["prResolve"] == "done"

    # Reopening it here leaves the record of the pull request alone: the thread there is resolved, and saying
    # otherwise would be this desk claiming a state GitHub does not hold.
    desk.post("/resolve", {"seq": [seq], "resolved": False})
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["prResolve"] == "done"


def test_sending_a_thread_closed_before_the_pull_request_knew_of_it_resolves_it_there(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 21, "side": "new", "text": "closed early"}],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/5#review-1"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 5, "seq": [seq]})

    # As a comment closed by an older desk looks: resolved, posted, and owing the pull request nothing on its face.
    with (desk.home / "comments.jsonl").open() as held:
        rows = [json.loads(line) for line in held if line.strip()]
    for row in rows:
        if row["seq"] == seq:
            row["state"] = "resolved"
            row["prResolve"] = "none"
    (desk.home / "comments.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))

    threads = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "id": "T_early",
                                "isResolved": False,
                                "comments": {
                                    "nodes": [
                                        {
                                            "databaseId": 601,
                                            "body": "closed early",
                                            "path": "sample.py",
                                            "author": {"login": "duburcqa"},
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
    }
    desk.github_answers(
        rules=[
            {"match": "reviewThreads", "out": json.dumps(threads)},
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ]
    )
    # Sent, it is resolved there from its state alone rather than from anything recorded when it was closed.
    outcome = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 5})
    assert outcome["resolved"] == 1
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["prResolve"] == "done"


def test_one_review_never_reaches_another_review_comments(desk):
    # One log holds every review this desk has served, so a sweep for one pull request must leave the others alone.
    elsewhere = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "other/branch", "path": "sample.py", "line": 25, "side": "new", "text": "elsewhere"}
            ],
            "github": True,
        },
    )
    far = elsewhere["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/other/pull/11#review-1"}))
    desk.post("/publish", {"repo": "x/other", "pr": 11, "branch": "other/branch", "seq": [far]})
    desk.post("/resolve", {"seq": [far]})

    here = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 26, "side": "new", "text": "right here"}],
            "github": True,
        },
    )
    near = here["seqs"][0]

    # Its first attempt does not land, so the sweep below has one of this review's own to carry: what a sweep picks up
    # is what a send already failed at.
    desk.github_answers(code=1, err="dial tcp: lookup api.github.com: no such host")
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 12, "branch": "feature", "seq": [near]})

    # A post for this review must carry only this review's comments, not the one bound for another pull request.
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/someone/somewhere/pull/12#review-1"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 12, "branch": "feature"})
    rows = {row["seq"]: row for row in desk.get("/comments")}
    assert rows[near]["prRepo"] == "someone/somewhere"
    assert rows[far]["prRepo"] == "x/other"
    assert rows[far]["reviewUrl"].endswith("other/pull/11#review-1")

    # A sync for this review must not judge the other's comment against threads that were never its own.
    empty = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}}
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(empty)}])
    desk.post("/sync", {"repo": "someone/somewhere", "pr": 12, "branch": "feature"})
    after = {row["seq"]: row for row in desk.get("/comments")}
    assert after[far]["state"] == "resolved"
    assert "prResolveError" not in after[far]


def test_a_comment_written_before_its_repository_was_renamed_is_still_sent(desk):
    written = desk.post(
        "/comments",
        {"comments": [{"branch": "feature", "path": "sample.py", "line": 27, "side": "new", "text": "renamed"}]},
    )
    seq = written["seqs"][0]
    desk.github_answers(code=1, err="dial tcp: lookup api.github.com: no such host")
    desk.post("/publish", {"repo": "someone/formerly", "pr": 15, "branch": "feature", "seq": [seq]})
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["prRepo"] == "someone/formerly"

    # GitHub follows the old name to the new one, which is what the page names from then on.
    desk.github_answers(rules=[{"match": "repos/someone/formerly --jq", "out": "someone/renamed"}])
    gen_diff_data.run(desk.repo, "remote", "add", "origin", "https://github.com/someone/formerly.git")
    try:
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})["ok"]
        until(lambda: desk.get("/data")["upstream"] == "someone/renamed")
        desk.github_answers(out=json.dumps({"html_url": "https://github.com/someone/renamed/pull/15#review-1"}))
        sent = desk.post("/publish", {"repo": "someone/renamed", "pr": 15, "branch": "feature", "seq": [seq]})
    finally:
        gen_diff_data.run(desk.repo, "remote", "remove", "origin")
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})
    assert sent["ok"] and sent["sent"] == 1


def test_a_resolution_that_has_not_been_sent_stays_local_across_a_sync(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 23, "side": "new", "text": "believed resolved"}
            ],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/8#review-1"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 8, "seq": [seq]})

    # As an older desk left it: closed here and recorded as resolved there, though the pull request never was asked.
    held = desk.home / "comments.jsonl"
    rows = [json.loads(line) for line in held.read_text().splitlines() if line.strip()]
    for row in rows:
        if row["seq"] == seq:
            row["state"] = "resolved"
            row["prResolve"] = "done"
    held.write_text("".join(json.dumps(row) + "\n" for row in rows))

    thread = {
        "id": "T_believed",
        "isResolved": False,
        "comments": {
            "nodes": [
                {"databaseId": 801, "body": "believed resolved", "path": "sample.py", "author": {"login": "duburcqa"}}
            ]
        },
    }
    desk.github_answers(
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
            },
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ]
    )
    # A resolution nobody has sent is a local one: a sync neither acts on it nor undoes it, and the thread stays closed
    # here while the pull request holds it open.
    before = len(desk.github_calls())
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 8})["ok"]
    assert not any("resolveReviewThread" in call for call in desk.github_calls()[before:])
    kept = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert (kept["state"], kept["prResolve"]) == ("resolved", "done")

    # Sending the thread is what takes it there, and then the record and the pull request agree of their own accord.
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 8})["resolved"] == 1
    assert any("resolveReviewThread" in call and "T_believed" in call for call in desk.github_calls())
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["prResolve"] == "done"


def test_a_send_says_so_when_the_thread_is_nowhere_to_be_found(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 24, "side": "new", "text": "vanished thread"}
            ],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/9#review-1"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 9, "seq": [seq]})

    thread = {
        "id": "T_vanishing",
        "isResolved": False,
        "comments": {
            "nodes": [
                {
                    "databaseId": 401,
                    "body": "vanished thread",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:00:00Z",
                    "author": {"login": "duburcqa"},
                }
            ]
        },
    }
    desk.github_answers(
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
            },
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ]
    )
    desk.post("/resolve", {"seq": [seq]})
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 9})["resolved"] == 1

    # The thread has gone from under the record. A sync says nothing of it, since what it reads is somebody else's copy
    # and a comment is not judged by what it fails to find there.
    empty = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}}
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(empty)}])
    desk.post("/sync", {"repo": "someone/somewhere", "pr": 9})
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["prResolve"] == "done"

    # Sending it there is where it comes out: the reader asked for something to happen, so they are told it did not.
    desk.post("/reply", {"seq": seq, "text": "into thin air"}, agent=AGENT)
    assert desk.post("/edit", {"seq": seq, "text": "vanished thread, reworded"})["ok"]
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(empty)}])
    outcome = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 9})
    assert outcome["ok"] is False
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert "could not be found" in row["prResolveError"]
    assert "could not be found" in row["editError"]
    assert row["replies"][0]["github"] == "failed"


def test_sending_a_thread_resolves_there_what_was_closed_here(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 22, "side": "new", "text": "closed here only"}
            ],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/6#review-1"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 6, "seq": [seq]})
    desk.post("/resolve", {"seq": [seq]})

    threads = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "id": "T_here",
                                "isResolved": False,
                                "comments": {
                                    "nodes": [
                                        {
                                            "databaseId": 701,
                                            "body": "closed here only",
                                            "path": "sample.py",
                                            "author": {"login": "duburcqa"},
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
    }
    desk.github_answers(
        rules=[
            {"match": "reviewThreads", "out": json.dumps(threads)},
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ]
    )
    before = len(desk.github_calls())
    # A sync asks for nothing: the thread is closed there when the reader sends it, and not a moment before.
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 6})["ok"]
    assert not any("resolveReviewThread" in call for call in desk.github_calls()[before:])
    outcome = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 6})
    assert outcome["resolved"] == 1
    assert any("resolveReviewThread" in call and "T_here" in call for call in desk.github_calls())
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["prResolve"] == "done"


def test_a_send_posts_each_reply_alone_and_answers_for_each(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 30, "side": "new", "text": "one to send"}],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/21#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 21, "seq": [seq]})["ok"]
    for text in ("first of three", "second of three", "third of three"):
        desk.post("/reply", {"seq": seq, "text": text}, agent=AGENT)
    desk.post("/resolve", {"seq": [seq]})

    thread = {
        "id": "T_pack",
        "isResolved": False,
        "comments": {
            "nodes": [
                {
                    "databaseId": 900,
                    "body": "one to send",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:00:00Z",
                    "author": {"login": "duburcqa"},
                }
            ]
        },
    }
    # The three replies, then the resolution. The second reply is refused.
    desk.github_answers(
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
            },
            {"match": "second of three", "code": 1, "err": "Body is too long (maximum is 65536 characters) (HTTP 422)"},
            {"match": "/replies", "out": json.dumps({"id": 901})},
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ]
    )
    before = len(desk.github_calls())
    outcome = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 21})
    calls = desk.github_calls()[before:]
    # Several replies added by one request land in one review that GitHub leaves pending past its first comment, shown
    # to their author alone, so every reply is a request of its own.
    assert len([call for call in calls if "/replies" in call]) == 3
    assert not any("addPullRequestReviewThreadReply" in call for call in calls)
    assert any("resolveReviewThread" in call for call in calls)
    assert (outcome["replies"], outcome["resolved"]) == (2, 1)

    # Each reply is told the fate of its own request.
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert [answer["github"] for answer in row["replies"]] == ["posted", "failed", "posted"]
    assert "too long" in row["replies"][1]["error"]
    assert row["prResolve"] == "done"


def test_a_send_whose_first_attempt_never_reached_github_says_nothing_of_it(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 36, "side": "new", "text": "worth a second try"}
            ],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/22#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 22, "seq": [seq]})["ok"]
    desk.post("/resolve", {"seq": [seq]})

    thread = {
        "id": "T_again",
        "isResolved": False,
        "comments": {
            "nodes": [
                {"databaseId": 950, "body": "worth a second try", "path": "sample.py", "author": {"login": "duburcqa"}}
            ]
        },
    }
    desk.github_answers(
        rules=[
            # The first look at the threads never leaves the machine, the second is answered.
            {"match": "reviewThreads", "code": 1, "err": "error connecting to api.github.com", "times": 1},
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
            },
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ]
    )
    before = len(desk.github_calls())
    outcome = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 22})
    calls = desk.github_calls()[before:]
    assert len([call for call in calls if "reviewThreads" in call]) == 2
    # A blip gone by the second attempt is nobody's business: the send reads as one that simply worked.
    # What this send came to, and not the tally of everything else the desk happens to be holding for that review.
    assert (outcome["ok"], outcome["error"], outcome["replies"], outcome["resolved"]) == (True, "", 0, 1)
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["prResolve"] == "done"


def test_a_lost_answer_is_asked_again_only_where_asking_twice_is_harmless(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 37, "side": "new", "text": "said once and once only"}
            ],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/23#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 23, "seq": [seq]})["ok"]
    desk.post("/reply", {"seq": seq, "text": "one copy of this is enough"}, agent=AGENT)

    thread = {
        "id": "T_once",
        "isResolved": False,
        "comments": {
            "nodes": [
                {
                    "databaseId": 970,
                    "body": "said once and once only",
                    "path": "sample.py",
                    "author": {"login": "duburcqa"},
                }
            ]
        },
    }
    threads = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}
    reset = {"code": 1, "err": "read tcp 10.0.0.2:443: connection reset by peer", "times": 1}
    desk.github_answers(
        rules=[
            {"match": "reviewThreads", **reset},
            {"match": "reviewThreads", "out": json.dumps(threads)},
            # Answered on a second attempt, so a reply that was repeated would be seen to have gone out.
            {"match": "/replies", **reset},
            {"match": "/replies", "out": json.dumps({"id": 971})},
        ]
    )
    before = len(desk.github_calls())
    outcome = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 23})
    calls = desk.github_calls()[before:]
    # Reading the threads again can only be told the same thing, so it is asked again and the send proceeds.
    assert len([call for call in calls if "reviewThreads" in call]) == 2
    # GitHub may have added the reply before the answer went missing, so it is left owed rather than said twice.
    assert len([call for call in calls if "/replies" in call]) == 1
    assert outcome["replies"] == 0
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["replies"][0]["github"] == "failed"

    # Resolutions are asked again, since a thread resolved twice is resolved all the same.
    desk.post("/resolve", {"seq": [seq]})
    desk.github_answers(
        rules=[
            {"match": "reviewThreads", "out": json.dumps(threads)},
            {"match": "/replies", **reset},
            {"match": "/replies", "out": json.dumps({"id": 971})},
            {"match": "resolveReviewThread", **reset},
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ]
    )
    before = len(desk.github_calls())
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 23})["replies"] == 0
    calls = desk.github_calls()[before:]
    assert len([call for call in calls if "/replies" in call]) == 1
    assert len([call for call in calls if "resolveReviewThread" in call]) == 2
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert row["replies"][0]["github"] == "failed"
    assert row["prResolve"] == "done"


def test_a_refusal_from_github_is_taken_at_its_first_word(desk):
    desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
    before = len(desk.github_calls())
    outcome = desk.post("/sync", {"repo": "someone/nowhere", "pr": 99})
    assert outcome["ok"] is False
    assert "404" in outcome["error"]
    # GitHub having answered, asking again would only be told the same thing, so it is asked once.
    assert len(desk.github_calls()[before:]) == 1


def test_closing_a_comment_that_never_reached_the_pull_request_owes_it_nothing(desk):
    made = desk.post(
        "/comments", [{"branch": "feature", "path": "sample.py", "line": 17, "side": "new", "text": "here only"}]
    )
    desk.post("/resolve", {"seq": [made["seq"]]}, agent=AGENT)
    row = {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]
    assert row["state"] == "resolved"
    assert row["prResolve"] == "none"


def test_a_sync_brings_replies_back_and_a_send_carries_ours_out(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 18, "side": "new", "text": "worth syncing"}
            ],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/4#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 4, "seq": [seq]})["ok"]
    desk.post("/reply", {"seq": seq, "text": "written here, not there yet"}, agent=AGENT)

    # The pull request holds the remark, plus a reply from someone else, and someone resolved the thread there.
    threads = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "id": "T_ours",
                                "isResolved": True,
                                "comments": {
                                    "nodes": [
                                        {
                                            "databaseId": 501,
                                            "body": "worth syncing",
                                            "path": "sample.py",
                                            "author": {"login": "duburcqa"},
                                        },
                                        {
                                            "databaseId": 502,
                                            "body": "said on the PR",
                                            "path": "sample.py",
                                            "author": {"login": "someone"},
                                        },
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
    }
    desk.github_answers(
        rules=[
            {"match": "reviewThreads", "out": json.dumps(threads)},
            {"match": "/comments/501/replies", "out": json.dumps({"id": 777})},
        ]
    )
    before = len(desk.github_calls())
    outcome = desk.post("/sync", {"repo": "someone/somewhere", "pr": 4})
    assert outcome["ok"] is True
    assert outcome["brought"] == 1
    assert outcome["closed"] >= 1

    # A sync only listens: what the thread holds comes back, and the reply written here stays here until it is sent.
    assert not any("/replies" in call for call in desk.github_calls()[before:])
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    said = [(reply["who"], reply["text"], reply["github"]) for reply in row["replies"]]
    assert (f"agent:{AGENT}", "written here, not there yet", "none") in said
    assert ("someone", "said on the PR", "posted") in said

    # Sent, it goes out against the comment that opened the thread, and stands as being on the pull request.
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 4})["replies"] == 1
    assert any("/comments/501/replies" in call and "written here" in call for call in desk.github_calls())
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert row["replies"][0]["github"] == "posted"
    # Resolved there, so resolved here: the pull request is the copy everyone else reads.
    assert row["state"] == "resolved"
    assert row["prResolve"] == "done"

    # A reply carried back is its author's word, said on the copy everyone reads, so it is not this desk's to reword,
    # and one already on the pull request is nobody's to turn either.
    theirs = [reply["text"] for reply in row["replies"]].index("said on the PR")
    assert desk.post("/edit", {"seq": seq, "reply": theirs, "text": "words in their mouth"})["ok"] is False
    asked = len(desk.github_calls())
    reworded = desk.post("/edit", {"seq": seq, "reply": 0, "text": "written here, better worded"})
    assert (reworded["ok"], reworded["edits"]) == (True, 1)
    kept = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert [(reply["who"], reply["text"]) for reply in kept["replies"]] == [
        (f"agent:{AGENT}", "written here, better worded"),
        ("someone", "said on the PR"),
    ]
    assert [earlier["text"] for earlier in kept["replies"][0]["edits"]] == ["written here, not there yet"]
    # Nothing is asked of GitHub for it: the wording the pull request holds stands, marked as moved on from here.
    assert len(desk.github_calls()) == asked
    assert kept["replies"][0]["editedAfterPost"] is True

    # Syncing again brings nothing back twice, a reply reworded here included: the thread holds the wording it was sent
    # with, which is this desk's own reply under an earlier wording.
    said_there = threads["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"][0]["comments"]["nodes"]
    said_there.append(
        {"databaseId": 777, "body": "written here, not there yet", "path": "sample.py", "author": {"login": "duburcqa"}}
    )
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(threads)}])
    steady = {row["seq"]: row for row in desk.get("/comments")}[seq]["event"]
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 4})["brought"] == 0
    again = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert len(again["replies"]) == 2
    # Nor a reply reworded on the pull request by whoever sent it, which stays the one reply it was.
    said_there[-1]["body"] = "written there, reworded on GitHub"
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(threads)}])
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 4})["brought"] == 0
    # A sync that found nothing said nothing, so it leaves the thread where it stood in what is recent: were it to
    # count as news, every synced thread would outrank the answers written here since, however much newer they are.
    assert again["event"] == steady
    written = desk.post(
        "/comments",
        {"comments": [{"branch": "feature", "path": "sample.py", "line": 19, "side": "new", "text": "said after"}]},
    )
    assert {row["seq"]: row for row in desk.get("/comments")}[written["seqs"][0]]["event"] > again["event"]

    # A remark reworded after it was posted still opens its thread there, so a sync does not take it in a second time.
    assert desk.post("/edit", {"seq": seq, "text": "worth syncing, reworded"})["ok"] is True
    synced = desk.post("/sync", {"repo": "someone/somewhere", "pr": 4})
    assert (synced["brought"], synced["took"]) == (0, 0)


def test_a_send_rewrites_on_the_pull_request_what_was_reworded_here(desk):
    seq = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 18, "side": "new", "text": "worth rewording"}
            ],
            "github": True,
        },
    )["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/4#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 4, "seq": [seq]})["ok"]
    desk.post("/reply", {"seq": seq, "text": "answered here"}, agent=AGENT)

    def node(number, body, login):
        return {"databaseId": number, "body": body, "path": "sample.py", "author": {"login": login}}

    ours = {"id": "T_ours", "isResolved": False, "comments": {"nodes": [node(501, "worth rewording", "duburcqa")]}}
    theirs = {
        "id": "T_theirs",
        "isResolved": False,
        "path": "sample.py",
        "line": 19,
        "startLine": None,
        "originalLine": 19,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {"nodes": [node(601, "a remark written there", "someone")]},
    }
    threads = {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [ours, theirs]}}}}}

    def answering(*rules):
        desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(threads)}, *rules])

    answering({"match": "/comments/501/replies", "out": json.dumps({"id": 502})})
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 4})["replies"] == 1
    ours["comments"]["nodes"].append(node(502, "answered here", "duburcqa"))
    ours["comments"]["nodes"].append(node(503, "said on the PR", "someone"))
    answering()
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 4})["took"] == 1
    brought = next(row for row in desk.get("/comments") if row["text"] == "a remark written there")["seq"]

    # Reworded once on the pull request, the remark and the reply are owed to it again, and the reply someone else
    # wrote there stays theirs.
    assert desk.post("/edit", {"seq": seq, "text": "worth rewording, better"})["ok"]
    assert desk.post("/edit", {"seq": seq, "reply": 0, "text": "answered here, better"})["ok"]
    assert desk.post("/edit", {"seq": seq, "reply": 1, "text": "words in their mouth"})["ok"] is False
    assert desk.post("/edit", {"seq": brought, "text": "words in their mouth"})["ok"] is False
    desk.post("/reply", {"seq": brought, "text": "answering their remark"}, agent=AGENT)

    # A rewording GitHub refuses is still owed, with GitHub's reason beside it, and the one that went is not.
    answering(
        {"match": "PATCH /repos/someone/somewhere/pulls/comments/501", "code": 1, "err": "gh: Not Found (HTTP 404)"},
        {"match": "/comments/601/replies", "out": json.dumps({"id": 602})},
    )
    before = len(desk.github_calls())
    sent = desk.post("/publish", {"seq": [seq, brought], "repo": "someone/somewhere", "pr": 4})
    assert (sent["ok"], sent["replies"]) == (False, 1)
    assert "HTTP 404" in sent["error"]
    rewritten = [call for call in desk.github_calls()[before:] if "PATCH" in call]
    assert any("comments/502 -f body=answered here, better" in call for call in rewritten)
    # Only this desk's own words are ever rewritten there.
    assert not any(f"comments/{number} " in call for call in rewritten for number in (503, 601))
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert (row["github"], row["editedAfterPost"], "HTTP 404" in row["editError"]) == ("posted", True, True)
    assert "editedAfterPost" not in row["replies"][0]

    # Sent again, the remark takes its new wording there, and the thread owes nothing more.
    answering()
    before = len(desk.github_calls())
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 4})["ok"]
    rewritten = [call for call in desk.github_calls()[before:] if "PATCH" in call]
    assert rewritten == [next(call for call in rewritten if "comments/501 -f body=worth rewording, better" in call)]
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert "editedAfterPost" not in row and "editError" not in row

    # The pull request now holds the new wordings, under which a sync and a send still find the thread as this desk's.
    ours["comments"]["nodes"][0]["body"] = "worth rewording, better"
    ours["comments"]["nodes"][1]["body"] = "answered here, better"
    answering()
    synced = desk.post("/sync", {"repo": "someone/somewhere", "pr": 4})
    assert (synced["brought"], synced["took"]) == (0, 0)
    desk.post("/reply", {"seq": seq, "text": "one more"}, agent=AGENT)
    answering({"match": "/comments/501/replies", "out": json.dumps({"id": 504})})
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 4})["replies"] == 1
    replies = {row["seq"]: row for row in desk.get("/comments")}[seq]["replies"]
    assert [reply["text"] for reply in replies] == ["answered here, better", "said on the PR", "one more"]


def test_a_comment_github_rejects_is_kept_and_not_retried(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 15, "side": "new", "text": "out of diff"}],
            "github": True,
        },
    )
    # gh says only the status of the refusal, and GitHub's reasons for it come in the body of its answer.
    reason = "Pull request review thread line must be part of the diff"
    desk.github_answers(
        code=1,
        out=json.dumps({"message": "Validation Failed", "errors": [reason], "status": "422"}),
        err="gh: Validation Failed (HTTP 422)",
        rules=[{"match": ".head.sha", "out": "abc123"}],
    )
    refused = desk.post("/publish", {"repo": "someone/somewhere", "pr": 1, "seq": made["seqs"]})
    assert refused["ok"] is False
    kept = {row["seq"]: row for row in desk.get("/comments")}[made["seqs"][0]]
    assert kept["github"] == "refused"
    assert kept["error"] == refused["error"] == f"gh: Validation Failed (HTTP 422): {reason}"

    # Left out of every later sweep, so a rejection GitHub owns is not attempted forever.
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/1#pullrequestreview-43"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 1})["sent"] == 0
    assert {row["seq"]: row for row in desk.get("/comments")}[made["seqs"][0]]["github"] == "refused"


def test_a_file_comment_is_posted_against_the_file_and_no_line(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 0, "side": "file", "text": "about the file"}
            ],
            "github": True,
        },
    )
    desk.github_answers(
        rules=[
            {"match": "--jq", "out": "c0ffee1"},
            {"match": "/comments", "out": json.dumps({"html_url": "https://github.com/x/y/pull/13#comment-1"})},
        ]
    )
    before = len(desk.github_calls())
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 13, "seq": made["seqs"]})["ok"]
    # Submitted with no summary, so it goes out as the comment alone: no review wraps it, and it names the file, no
    # line beside it, and the commit a comment has to be anchored to.
    asked = desk.github_calls()[before:]
    assert not [call for call in asked if "/reviews" in call]
    sent = json.loads([call for call in asked if "/comments" in call][-1].split(" <<< ", 1)[1])
    assert sent == {"path": "sample.py", "body": "about the file", "subject_type": "file", "commit_id": "c0ffee1"}
    posted = {row["seq"]: row for row in desk.get("/comments")}[made["seqs"][0]]
    assert posted["github"] == "posted"
    assert posted["side"] == "file"
    assert posted["line"] == 0


def test_a_comment_settled_here_is_not_sent_unless_it_is_asked_for(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 27, "side": "new", "text": "answered already"}
            ],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.post("/resolve", {"seq": [seq], "answer": "dealt with"}, agent=AGENT)

    # Bound for the pull request, but settled here before it went: sending leaves it alone.
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/14#review-1"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 14, "branch": "feature"})
    assert seq not in {row["seq"] for row in desk.get("/comments") if row["github"] == "posted"}
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert row["github"] == "pending"

    # Asked for, the whole thread goes: the remark, the answer written under it here, and its resolution.
    thread = {
        "id": "T_settled",
        "isResolved": False,
        "comments": {
            "nodes": [
                {"databaseId": 814, "body": "answered already", "path": "sample.py", "author": {"login": "duburcqa"}}
            ]
        },
    }
    desk.github_answers(
        out=json.dumps({"html_url": "https://github.com/x/y/pull/14#review-1"}),
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
            },
            {"match": "/replies", "out": json.dumps({"id": 815})},
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ],
    )
    landed = desk.post(
        "/publish", {"repo": "someone/somewhere", "pr": 14, "branch": "feature", "resolved": True, "seq": [seq]}
    )
    assert landed["ok"]
    assert (landed["sent"], landed["replies"], landed["resolved"]) == (1, 1, 1)
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert row["github"] == "posted"
    assert row["prResolve"] == "done"


def test_a_sweep_carries_a_failure_on_and_leaves_what_was_only_bound(desk):
    desk.github_answers(code=0, out='{"html_url": "https://github.com/owner/repo/pull/7#r1"}')
    bound = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 71, "side": "new", "text": "waiting to be asked for"}
            ],
            "github": True,
        },
    )["seqs"][0]
    assert {row["seq"]: row for row in desk.get("/comments")}[bound]["github"] == "pending"

    # Binding says where a remark belongs, never that it may leave now, so a sweep passes it by. Read as permission to
    # send, it is how a comment reaches a pull request nobody asked to send it to.
    before = len(desk.github_calls())
    swept = desk.post("/publish", {"repo": "owner/repo", "pr": 7})
    assert swept["sent"] == 0
    assert not [call for call in desk.github_calls()[before:] if "waiting to be asked for" in call]
    assert {row["seq"]: row for row in desk.get("/comments")}[bound]["github"] == "pending"

    # Named, it goes: naming it is the asking.
    sent = desk.post("/publish", {"repo": "owner/repo", "pr": 7, "seq": [bound]})
    assert sent["ok"] and sent["sent"] == 1
    assert {row["seq"]: row for row in desk.get("/comments")}[bound]["github"] == "posted"


def test_a_comment_not_bound_for_github_is_never_offered_to_it(desk):
    made = desk.post(
        "/comments", [{"branch": "feature", "path": "sample.py", "line": 14, "side": "new", "text": "local"}]
    )
    row = {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]
    assert row["github"] == "none"
    # Publishing everything owed must leave a comment that was never meant for the pull request alone.
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/1#pullrequestreview-44"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 1})
    assert {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]["github"] == "none"


def test_comments_recorded_at_the_same_time_all_survive(desk):
    # Every change rewrites the whole log, so two at once used to write each other away and lose what was in between.
    before = {row["seq"] for row in desk.get("/comments")}
    made = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as crowd:
        for outcome in crowd.map(
            lambda n: desk.post(
                "/comments",
                [{"branch": "feature", "path": "sample.py", "line": 20 + n, "side": "new", "text": f"at once {n}"}],
            ),
            range(16),
        ):
            made.append(outcome["seq"])
    after = {row["seq"]: row for row in desk.get("/comments")}
    assert len(set(made)) == 16
    assert set(made) <= set(after)
    assert before <= set(after)
    # Numbering under concurrency is not ordered by who asked first; what matters is that every one is there, once.
    assert sorted(after[seq]["text"] for seq in made) == sorted(f"at once {n}" for n in range(16))


def test_replies_added_at_the_same_time_all_survive(desk):
    made = desk.post(
        "/comments", [{"branch": "feature", "path": "sample.py", "line": 19, "side": "new", "text": "busy"}]
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as crowd:
        list(crowd.map(lambda n: desk.post("/reply", {"seq": made["seq"], "text": f"reply {n}"}), range(12)))
    row = {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]
    assert sorted(reply["text"] for reply in row["replies"]) == sorted(f"reply {n}" for n in range(12))


def test_the_comments_survive_as_a_readable_log(desk):
    # Written here, so the log holds both files whichever tests ran before this one.
    desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": path, "line": 1, "side": "new", "text": "kept"}
                for path in ("sample.py", "added.py")
            ]
        },
    )
    rows = [json.loads(line) for line in (desk.home / "comments.jsonl").read_text().splitlines() if line.strip()]
    assert [row["seq"] for row in rows] == list(range(1, len(rows) + 1))
    assert {row["path"] for row in rows} >= {"sample.py", "added.py"}


def test_rescanning_switches_what_is_reviewed(desk):
    outcome = desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})
    assert outcome["ok"]
    assert [branch["ref"] for branch in outcome["data"]["branches"]] == ["feature"]
    assert desk.get("/data")["branches"][0]["ref"] == "feature"
    # The page is rebuilt around the new payload, so a reload shows it without another command.
    assert "feature" in (desk.home / "diff_desk.html").read_text()


def test_serving_over_a_desk_holding_another_review_is_refused(desk):
    elsewhere = desk.cli("serve", "--dir", str(desk.repo), "--base", "feature", "main")
    said = elsewhere.communicate(timeout=180)[0]
    # Refused before a single diff is collected, so what the reader has open is exactly as they left it.
    assert desk.get("/data")["branches"][0]["ref"] == "feature"
    assert elsewhere.returncode != 0
    assert "already serving" in said and "--take" in said
    # What it is holding, and not merely that it is holding something, is what tells one review from another.
    assert desk.get("/state")["source"]["refs"] == ["feature"]

    # Asking for the review the desk is already showing is nobody else's, and collects it again as it always did.
    again = desk.cli("serve", "--dir", str(desk.repo), "--base", "main", "feature")
    assert "already serving" in again.communicate(timeout=180)[0]
    assert desk.get("/data")["branches"][0]["ref"] == "feature"

    taken = desk.cli("serve", "--dir", str(desk.repo), "--base", "feature", "main", "--take")
    assert "already serving" in taken.communicate(timeout=180)[0]
    assert desk.get("/data")["branches"][0]["ref"] == "main"

    # A base is part of what is being served, so asking a live desk for another one moves what it holds, not just
    # the page on disk: a desk collects again from its own source on every page load, so a payload written past it
    # is replaced by the next load and the reader goes on reading the old base with nothing to tell them.
    desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})
    assert desk.get("/state")["source"]["base"] == "main"
    moved = desk.cli("serve", "--dir", str(desk.repo), "--base", "feature", "main", "--take")
    assert "already serving" in moved.communicate(timeout=180)[0]
    assert desk.get("/state")["source"]["base"] == "feature"
    assert desk.get("/data")["baseRef"] == "feature"
    desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})


def test_serving_over_a_desk_started_from_other_code_replaces_it(repo, tmp_path):
    # A desk renders its page from the files on disk and answers with the routes its process started with, so once the
    # tool moves on under a live one the reader meets a page asking it for what it has never had. Told to serve, this
    # one puts that desk down and takes over rather than telling it what to show.
    other = tmp_path / "other"
    other.mkdir()
    for name in ("desk.py", "gen_diff_data.py", "serve_diff.py", "semantic.py", "peer.py", "diff_desk_template.html"):
        shutil.copy(ROOT / name, other / name)
    shutil.copytree(ROOT / "vendor", other / "vendor")
    (other / "gen_diff_data.py").write_text(f"{(other / 'gen_diff_data.py').read_text()}\n# built otherwise\n")
    port, home = free_port(), tmp_path / "home"
    home.mkdir()
    (home / "fake_gh.json").write_text(json.dumps({"code": 1, "err": "gh: Not Found (HTTP 404)"}))
    env = {
        **os.environ,
        "DIFF_DESK_HOME": str(home),
        "DIFF_DESK_PORT": str(port),
        # Fast-forwarding and restarting into what has been published is not what is under test here.
        "DIFF_DESK_UPDATED": "1",
        "DIFF_DESK_GH": f"{sys.executable} {ROOT / 'tests' / 'fake_gh.py'}",
        "FAKE_GH_SCRIPT": str(home / "fake_gh.json"),
    }

    def serve(where):
        words = [sys.executable, str(where / "desk.py"), "serve", "--dir", str(repo), "--base", "main", "feature"]
        return subprocess.Popen(words, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def asking(route, payload=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{route}",
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
            method="GET" if payload is None else "POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                return json.loads(answer.read() or b"null")
        # The desk being replaced may go down as it answers, its answer cut short.
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            return None

    started = serve(other)
    taking = None
    try:
        until(lambda: asking("/state") is not None, seconds=45)
        assert asking("/state")["desk"] != gen_diff_data.RUNNING
        taking = serve(ROOT)
        # What answers is what this tool is made of, and the desk that was answering is gone rather than left holding
        # the port with a page nobody can use.
        until(lambda: (asking("/state") or {}).get("desk") == gen_diff_data.RUNNING, seconds=45)
        assert started.wait(timeout=60) == 0
        assert asking("/state")["stale"] is False
    finally:
        asking("/stop", {})
        for process in (started, taking):
            if process is None:
                continue
            process.terminate()
            process.wait(timeout=30)


def test_one_pull_request_asked_for_either_way_is_one_review():
    # A pull request is asked for by number, comes back as the ref it was fetched into, and is sent as either by the
    # page. Read verbatim, a desk would refuse to rebuild the very review it is holding.
    assert len({one_ref(ref) for ref in ("3243", "#3243", "pr/3243", "refs/diffdesk/pull/3243")}) == 1
    assert one_ref("feature") != one_ref("3243")


def test_a_ref_with_nothing_to_review_is_reported_not_served(desk):
    outcome = desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["parked"]})
    assert outcome["ok"] is False
    assert "nothing ahead" in outcome["error"]
    # What was being reviewed stays on screen, so a mistyped scan cannot empty the page.
    assert desk.get("/data")["branches"][0]["ref"] == "feature"


def test_a_desk_is_put_down_by_whoever_opened_it(repo, tmp_path_factory):
    home = tmp_path_factory.mktemp("standalone")
    port = free_port()
    told = (home / "serve.log").open("w")
    tailscale = f"{sys.executable} {ROOT / 'tests' / 'fake_tailscale.py'} {home}"
    env = {**os.environ, "DIFF_DESK_HOME": str(home), "DIFF_DESK_PORT": str(port), "DIFF_DESK_TAILSCALE": tailscale}
    running = subprocess.Popen(
        [
            *(sys.executable, str(ROOT / "desk.py"), "serve"),
            *("--dir", str(repo), "--base", "main", "feature", "--owner", "the shell that opened it"),
        ],
        cwd=ROOT,
        env=env,
        stdout=told,
        stderr=subprocess.STDOUT,
        text=True,
    )

    def cli(*words):
        return subprocess.run(
            [sys.executable, str(ROOT / "desk.py"), *words],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def answering():
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/data", timeout=2).read()
            return True
        except (urllib.error.URLError, OSError):
            return False

    try:
        until(answering)
        # A desk outlives a lifecycle that is not the one that opened it, since it holds that one's reviews.
        assert "left running" in cli("stop", "--owner", "some other shell").stdout
        assert answering()
        # Asked for with nobody named, a desk holding a review says whose it is rather than going quiet under them.
        refused = cli("stop")
        assert refused.returncode != 0
        assert "--take" in refused.stderr + refused.stdout
        assert answering()
        assert "stopped" in cli("stop", "--owner", "the shell that opened it").stdout
        until(lambda: not answering())
        assert "nothing is serving" in cli("stop").stdout
        # Tailscale is the reader's to opt into: a desk never put on the tailnet never runs it, not even to ask.
        assert not (home / "asked.log").exists()
    finally:
        running.terminate()
        told.close()


def test_a_refresh_collects_what_the_desk_serves_rather_than_what_the_page_holds(desk):
    # An agent points the desk at another review while a page built on the first one is open.
    gen_diff_data.run(desk.repo, "branch", "spur", "feature")
    try:
        moved = desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["spur"]})
        assert moved["ok"]
        assert desk.get("/state")["source"]["refs"] == ["spur"]

        # The page refreshes, naming no source, and finds the review the desk holds rather than reinstating its own.
        refreshed = desk.post("/scan", {})
        assert refreshed["ok"]
        assert [entry["ref"] for entry in refreshed["data"]["branches"]] == ["spur"]
        assert desk.get("/state")["source"]["refs"] == ["spur"]
    finally:
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})
        gen_diff_data.run(desk.repo, "branch", "-D", "spur")


def test_a_branch_behind_the_base_shows_the_difference_it_does_have(desk):
    outcome = desk.post("/scan", {"dir": str(desk.repo), "base": "feature", "refs": ["main"]})
    assert outcome["ok"]
    branch = outcome["data"]["branches"][0]
    assert branch["commits"] == []
    assert branch["files"][0]["path"] == "added.py"
    desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})


def test_a_dropped_comment_is_deleted_on_the_pull_request_and_leaves_the_log_behind(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 42, "side": "new", "text": "written to be dropped"}
            ],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/someone/somewhere/pull/7#review-1"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 7, "seq": [seq]})
    desk.post("/reply", {"seq": seq, "text": "answered before it went"}, agent=AGENT)

    threads = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "id": "T_drop",
                                "isResolved": False,
                                "comments": {
                                    "nodes": [
                                        {
                                            "databaseId": 900,
                                            "body": "written to be dropped",
                                            "path": "sample.py",
                                            "author": {"login": "duburcqa"},
                                        },
                                        {
                                            "databaseId": 901,
                                            "body": "answered before it went",
                                            "path": "sample.py",
                                            "author": {"login": "duburcqa"},
                                        },
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
    }
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(threads)}])

    outcome = desk.post("/drop", {"seq": seq, "repo": "someone/somewhere", "pr": 7})
    assert outcome["ok"]
    # The reply goes first and the comment that opened the thread last, so nothing is left answering a deleted remark.
    deletions = [call for call in desk.github_calls() if "DELETE" in call]
    assert [call.split("/")[-1] for call in deletions[-2:]] == ["901", "900"]
    dropped = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert dropped["state"] == "deleted"
    assert dropped["text"] == "written to be dropped"

    # Dropped, it owes the pull request nothing and is offered to nothing: a sweep must not raise it from the log, and
    # sending it says there is no such comment rather than putting it back on the pull request.
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 7})["sent"] == 0
    assert not desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 7})["ok"]
    assert desk.post("/drop", {"seq": seq, "repo": "someone/somewhere", "pr": 7})["ok"] is False


def test_a_drop_says_whose_doing_it_was_like_every_other_change(desk):
    made = desk.post(
        "/comments", [{"branch": "feature", "path": "sample.py", "line": 31, "side": "new", "text": "dropped by whom"}]
    )["seq"]
    desk.post("/reply", {"seq": made, "text": "an answer to let go of"}, agent=AGENT)
    # An agent dropping its own words is its own doing, so the watch it armed is not woken by what it just did.
    desk.post("/drop", {"seq": made, "reply": True}, agent=AGENT)
    assert {row["seq"]: row for row in desk.get("/comments")}[made]["eventBy"] == f"agent:{AGENT}"

    # The reader's press is theirs, and news for every agent.
    desk.post("/reply", {"seq": made, "text": "another to let go of"}, agent=AGENT)
    desk.post("/drop", {"seq": made, "reply": True})
    assert {row["seq"]: row for row in desk.get("/comments")}[made]["eventBy"] == "you"


def test_dropping_the_last_reply_leaves_the_comment_and_what_was_said_before_it(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 43, "side": "new", "text": "kept"}],
            "github": False,
        },
    )
    seq = made["seqs"][0]
    assert desk.post("/drop", {"seq": seq, "reply": True})["ok"] is False

    desk.post("/reply", {"seq": seq, "text": "first answer"}, agent=AGENT)
    desk.post("/reply", {"seq": seq, "text": "second answer"})
    outcome = desk.post("/drop", {"seq": seq, "reply": True})
    assert outcome["ok"]
    kept = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert kept["state"] == "open"
    assert [answer["text"] for answer in kept["replies"]] == ["first answer"]


def test_a_deletion_refused_by_github_leaves_the_comment_exactly_as_it_was(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 44, "side": "new", "text": "refused drop"}],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/someone/somewhere/pull/7#review-1"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 7, "seq": [seq]})

    threads = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewThreads": {
                        "nodes": [
                            {
                                "id": "T_refused",
                                "isResolved": False,
                                "comments": {
                                    "nodes": [
                                        {
                                            "databaseId": 950,
                                            "body": "refused drop",
                                            "path": "sample.py",
                                            "author": {"login": "duburcqa"},
                                        }
                                    ]
                                },
                            }
                        ]
                    }
                }
            }
        }
    }
    desk.github_answers(
        rules=[
            {"match": "reviewThreads", "out": json.dumps(threads)},
            {"match": "DELETE", "code": 1, "err": "gh: Forbidden (HTTP 403)"},
        ]
    )
    outcome = desk.post("/drop", {"seq": seq, "repo": "someone/somewhere", "pr": 7})
    assert outcome["ok"] is False
    assert "403" in outcome["error"]
    # Still on the pull request, so it is still here: the two copies never disagree about what is said.
    still = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert still["state"] == "open"
    assert still["github"] == "posted"


def test_the_desk_says_when_the_diffs_have_moved_on_and_serves_what_it_collected(desk):
    gen_diff_data.run(desk.repo, "checkout", "-q", "feature")
    written = desk.repo / "added.py"
    kept = written.read_text()
    try:
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})
        was = desk.get("/state")["stamp"]
        assert was
        assert desk.get("/data")["stamp"] == was

        # Work saved on disk is part of what the checked-out branch shows, so the desk reports it has moved on - and
        # goes on serving what it collected until it is asked for more.
        written.write_text(kept + "SAID_ON_DISK = 1\n")
        moved = desk.get("/state")["stamp"]
        assert moved != was
        assert desk.get("/data")["stamp"] == was
        assert "SAID_ON_DISK" not in json.dumps(desk.get("/data"))

        # The page is sent as it was built, at once, whatever collecting would take: the page itself asks for more.
        assert "SAID_ON_DISK" not in desk.page()
        assert desk.get("/data")["stamp"] == was

        # Asking for more collects the diffs as they now stand, and says how far that went, step by step.
        desk.post("/scan", {})
        fresh = desk.get("/data")
        assert fresh["stamp"] == moved
        assert "SAID_ON_DISK" in json.dumps(fresh)
        progress = desk.get("/progress")
        assert progress["done"] == progress["total"] > 0

        # What the desk itself is, said beside what the review is: a page holds the script it was rendered with, and
        # nothing about the branch says whether the desk has been published over since.
        assert desk.get("/state")["desk"] == fresh["desk"] == gen_diff_data.desk_version()
    finally:
        written.write_text(kept)
        gen_diff_data.run(desk.repo, "checkout", "-q", "main")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})
    assert "SAID_ON_DISK" not in json.dumps(desk.get("/data"))


def test_a_reply_is_news_even_on_a_comment_already_read(desk):
    made = desk.post(
        "/comments", [{"branch": "feature", "path": "sample.py", "line": 61, "side": "new", "text": "asked a question"}]
    )["seqs"][0]
    rows = {row["seq"]: row for row in desk.get("/comments")}
    read_up_to = rows[made]["event"]
    assert rows[made]["eventBy"] == "you"

    # The agent answers and settles nothing: its own word is no news to itself, and news to every other agent.
    desk.post("/reply", {"seq": made, "text": "answered it"}, agent=AGENT)
    assert desk.get(f"/news?since={read_up_to}", agent=AGENT)["rows"] == []
    assert [row["seq"] for row in desk.get(f"/news?since={read_up_to}", agent="astra")["rows"]] == [made]

    # The reviewer answers back, on a comment whose number the agent has long since passed.
    desk.post("/reply", {"seq": made, "text": "not convinced"})
    news = desk.get(f"/news?since={read_up_to}", agent=AGENT)["rows"]
    assert [row["seq"] for row in news] == [made]
    assert news[0]["replies"][-1]["text"] == "not convinced"

    # Read now, so it is behind the cursor again.
    caught_up = news[0]["event"]
    assert desk.get(f"/news?since={caught_up}", agent=AGENT)["rows"] == []
    # News is an agent's to wait for: asked by nobody, or by the reader, it is refused.
    with pytest.raises(urllib.error.HTTPError):
        desk.get(f"/news?since={caught_up}")


def test_the_branch_has_moved_on_when_a_modified_file_changes_again(desk):
    gen_diff_data.run(desk.repo, "checkout", "-q", "feature")
    written = desk.repo / "added.py"
    kept = written.read_text()
    try:
        written.write_text(kept + "SAID_ONCE = 1\n")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})
        first = desk.get("/state")["stamp"]
        assert desk.get("/data")["stamp"] == first

        # Edited again, in a file `git status` was already reporting: the list of modified files says exactly what it
        # said before, so a stamp built from that list alone would claim the page was up to date.
        written.write_text(kept + "SAID_TWICE = 2\n")
        assert desk.get("/state")["stamp"] != first

        # Back to what it was, and the stamp with it.
        written.write_text(kept + "SAID_ONCE = 1\n")
        assert desk.get("/state")["stamp"] == first
    finally:
        written.write_text(kept)
        gen_diff_data.run(desk.repo, "checkout", "-q", "main")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})


def test_a_watch_on_one_review_leaves_what_is_said_about_the_others(desk):
    stopped = desk.home / "heard.json"
    kept = stopped.read_text() if stopped.exists() else None
    try:
        # Started past everything already said, so what this test says is the only thing that can wake it.
        spoken = max((row["event"] for row in desk.get("/comments")), default=0)
        stopped.unlink(missing_ok=True)
        watching = desk.cli("watch", "--branch", "feature", "--once", "--since", str(spoken), "--timeout", "25")
        try:
            # One desk holds every review it was given. What is said about another is another agent's to answer.
            desk.post(
                "/comments",
                [
                    {
                        "branch": "elsewhere",
                        "path": "sample.py",
                        "line": 71,
                        "side": "new",
                        "text": "on the other review",
                    }
                ],
            )
            desk.post(
                "/comments",
                [{"branch": "feature", "path": "sample.py", "line": 71, "side": "new", "text": "on this review"}],
            )
            said = watching.communicate(timeout=40)[0]
        finally:
            watching.terminate()
        assert "on this review" in said
        assert "on the other review" not in said
        # And it left that one where it stood: an agent watching the other review still hears it, which it would not
        # if a cursor shared between them had been carried past it. Reading where a watch of that review stopped, which
        # is nowhere: told from the one just held on this review, it hears what was said. Sharing one cursor between
        # them, it would be carried past it and hear nothing.
        other = desk.cli("watch", "--branch", "elsewhere", "--once", "--timeout", "25").communicate(timeout=40)[0]
        assert "on the other review" in other
    finally:
        if kept is None:
            stopped.unlink(missing_ok=True)
        else:
            stopped.write_text(kept)


def test_watching_hears_everything_said_not_only_the_first(desk):
    # Where a watch stopped is written down by the desk, per agent, so a watch armed again carries on from there.
    stopped = desk.home / "heard.json"
    mine = f"agent:{AGENT}|"
    # Started past everything already said, so what this test says is the only thing that can wake it.
    spoken = max(
        [row["event"] for row in desk.get("/comments")] + [said["event"] for said in desk.get("/chat")["messages"]],
        default=0,
    )
    watching = desk.cli("watch", "--since", str(spoken), "--timeout", "20")
    # Read as it prints: the desk records what a watch has heard as it answers it, before the watch has printed it, so
    # the print is what says it was heard.
    heard = []

    def listen():
        for line in watching.stdout:
            heard.append(line)

    listening = threading.Thread(target=listen, daemon=True)
    listening.start()
    try:
        # Waiting on the desk, so the page can say who is watching it.
        until(lambda: AGENT in desk.get("/watching")["agents"])
        # Two things said one after the other: a watch that stopped at the first left the second unheard.
        first = desk.post(
            "/comments",
            [{"branch": "feature", "path": "sample.py", "line": 71, "side": "new", "text": "the first word"}],
        )["seqs"][0]
        until(lambda: any("the first word" in line for line in heard))
        desk.post("/reply", {"seq": first, "text": "my own answer"}, agent=AGENT)
        desk.post("/reply", {"seq": first, "text": "and the second word"})
        until(lambda: any("and the second word" in line for line in heard))
    finally:
        watching.terminate()
        watching.wait(timeout=30)
        listening.join(timeout=30)
    said = "".join(heard)
    assert "the first word" in said
    assert "and the second word" in said
    # Its own writes are not news to it, so an agent's reply never wakes it.
    assert said.count("comment(s) with news") == 2
    # A thread is printed whole, so the line that woke it is marked: what has already been answered reads as read, and
    # what the agent said itself is never news to it, however recent.
    assert "*[1] you" in said
    assert f" [0] agent:{AGENT}" in said and f"*[0] agent:{AGENT}" not in said

    # Watching again carries on from where that one stopped: what has been heard once does not wake anything twice, and
    # a watch that stops at the first word can therefore be armed again after answering it.
    again = desk.cli("watch", "--once", "--timeout", "3")
    assert "the first word" not in again.communicate(timeout=30)[0]
    desk.post("/reply", {"seq": first, "text": "and a third word"})
    heard = desk.cli("watch", "--once", "--timeout", "20").communicate(timeout=40)[0]
    assert "and a third word" in heard
    assert heard.count("comment(s) with news") == 1

    # A desk restarted since the last watch is said once and then followed: a watch armed now is armed against the
    # desk now answering, so it reads what exists rather than the run before it, and hears what was said meanwhile
    # instead of spending itself on the restart.
    armed = json.loads(stopped.read_text())
    assert armed[mine]["desk"] == desk.get("/serving")["desk"]
    stopped.write_text(json.dumps({**armed, mine: {**armed[mine], "desk": "some run before this one"}}))
    desk.post("/reply", {"seq": first, "text": "and a fourth word"})
    told = desk.cli("watch", "--once", "--timeout", "20").communicate(timeout=40)[0]
    assert "the desk has been restarted" in told
    assert "and a fourth word" in told
    assert json.loads(stopped.read_text())[mine]["desk"] == desk.get("/serving")["desk"]


def test_the_chat_holds_threads_between_the_reader_and_the_agents(desk):
    start = max(
        [row["event"] for row in desk.get("/comments")] + [said["event"] for said in desk.get("/chat")["messages"]],
        default=0,
    )
    # A thread is opened under a title, by whoever writes its first message, and answered by anyone.
    opened = desk.post(
        "/chat", {"title": "Jitter on contact", "text": "| case | mm |\n|---|---|\n| a | 0.8 |"}, agent=AGENT
    )
    thread = opened["thread"]
    assert opened["id"] == thread
    desk.post("/chat", {"thread": thread, "text": "measured on main too?"})
    desk.post("/chat", {"thread": thread, "text": "yes, same numbers", "who": "you"}, agent="astra")
    said = [message for message in desk.get("/chat")["messages"] if message["thread"] == thread]
    assert [(message["who"], message["text"]) for message in said[1:]] == [
        ("you", "measured on main too?"),
        ("agent:astra", "yes, same numbers"),
    ]
    assert said[0]["title"] == "Jitter on contact"
    # Stamped on the cursor the comments move, so one watch follows both in order.
    assert [message["event"] for message in said] == sorted(message["event"] for message in said)
    assert said[0]["event"] > start

    # A thread is found by its title, so one without is refused, as is a message for a thread that does not exist.
    assert desk.post("/chat", {"text": "about what?"}, agent=AGENT)["ok"] is False
    assert desk.post("/chat", {"thread": 99999, "text": "nowhere"}, agent=AGENT)["ok"] is False
    assert desk.post("/chat", {"thread": thread, "text": "  "}, agent=AGENT)["ok"] is False

    # A message wakes an agent that has spoken in its thread, every agent when it opens one, and an agent it names.
    elsewhere = desk.post("/chat", {"title": "Naming", "text": "eventBy or author?"})["thread"]
    woken = desk.get(f"/news?since={start}", agent=AGENT)["chat"]
    assert [message["text"] for message in woken] == [
        "measured on main too?",
        "yes, same numbers",
        "eventBy or author?",
    ]
    assert woken[0]["title"] == "Jitter on contact"
    desk.post("/chat", {"thread": elsewhere, "text": "author reads better"}, agent="astra")
    caught_up = max(message["event"] for message in woken)
    assert desk.get(f"/news?since={caught_up}", agent=AGENT)["chat"] == []
    desk.post("/chat", {"thread": elsewhere, "text": f"@{AGENT}, any view?"}, agent="astra")
    assert [message["text"] for message in desk.get(f"/news?since={caught_up}", agent=AGENT)["chat"]] == [
        f"@{AGENT}, any view?"
    ]

    # A thread reads back as plain text, which is what an agent keeps of a conversation.
    exported = desk.cli("chat", str(thread)).communicate(timeout=60)[0]
    assert exported.startswith("# Jitter on contact\n")
    assert f"## {AGENT}, " in exported and "## you, " in exported and "## astra, " in exported
    assert "| a | 0.8 |" in exported
    listed = desk.cli("chat").communicate(timeout=60)[0]
    assert f"[{thread}] Jitter on contact - 3 message(s), last by astra" in listed

    # Said from the command line, and heard by a watch, which prints the message under its thread as it was written,
    # line by line and wrapped, a long one saying first where it is read whole: what relays a watch to an agent cuts a
    # long line, and the agent reads what it is shown.
    watching = desk.cli("watch", "--once", "--since", str(caught_up), "--timeout", "20", agent="astra")
    long = "settled: `author`\n\n" + "a finding at length, " * 80 + "\n\nthe last word"
    try:
        until(lambda: "astra" in desk.get("/watching")["agents"])
        told = desk.cli("say", str(elsewhere), "-").communicate(input=long, timeout=60)[0]
        assert told.startswith("said [")
        heard = watching.communicate(timeout=40)[0]
    finally:
        watching.terminate()
    assert f"chat [{elsewhere}] Naming" in heard
    assert f"{AGENT} " in heard and f"{len(long)} characters, `chat {elsewhere}` prints it whole" in heard
    assert "settled: `author`" in heard and "the last word" in heard
    assert max(len(line) for line in heard.splitlines()) <= 110
    refused = desk.cli("say", "settled")
    assert "name the thread" in refused.communicate(timeout=60)[0] and refused.returncode != 0


def test_words_read_from_standard_input_reach_the_desk_as_written(desk):
    # Math and money alike, which a shell takes apart in an argument it reads in double quotes.
    words = "Stalled at **$2.3\\times10^{-9}$**, short of $10^{-11}$, with `$*` and $@.\n\nOn two lines."
    opened = desk.post("/chat", {"title": "As written", "text": "the residual?"}, agent=AGENT)
    told = desk.cli("say", str(opened["thread"]), "-").communicate(input=words, timeout=60)[0]
    said = int(told.split("[")[1].split("]")[0])
    assert {message["id"]: message for message in desk.get("/chat")["messages"]}[said]["text"] == words
    made = desk.post("/comments", {"branch": "feature", "path": "sample.py", "line": 9, "side": "new", "text": "why?"})
    desk.cli("reply", str(made["seq"]), "-").communicate(input=words, timeout=60)
    assert {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]["replies"][-1]["text"] == words


def test_a_message_of_the_chat_answers_another_and_is_reworded_or_deleted_by_its_author_or_the_reader(desk):
    opened = desk.post("/chat", {"title": "Answered in place", "text": "which tolerance?"}, agent=AGENT)
    thread = opened["thread"]
    # An answer names the message it answers, one of its own thread.
    answer = desk.post("/chat", {"thread": thread, "text": "the default one", "on": opened["id"]})
    other = desk.post("/chat", {"title": "Elsewhere", "text": "unrelated"}, agent=AGENT)
    refused = desk.post("/chat", {"thread": thread, "text": "lost", "on": other["id"]})
    assert refused["ok"] is False
    assert "no message" in refused["error"]
    said = {message["id"]: message for message in desk.get("/chat")["messages"]}
    assert said[answer["id"]]["on"] == opened["id"]
    # Reworded by whoever said it, its earlier wording kept, and by nobody else.
    assert desk.post("/chat/edit", {"id": answer["id"], "text": "the tighter one"})["ok"]
    assert desk.post("/chat/edit", {"id": answer["id"], "text": "not mine"}, agent=AGENT)["ok"] is False
    said = {message["id"]: message for message in desk.get("/chat")["messages"]}
    assert said[answer["id"]]["text"] == "the tighter one"
    assert [earlier["text"] for earlier in said[answer["id"]]["edits"]] == ["the default one"]
    exported = desk.cli("chat", str(thread)).communicate(timeout=60)[0]
    assert f"#{answer['id']}, answering #{opened['id']}" in exported
    # Deleted: a message answers stand under leaves a line saying so, the others go. Its author deletes it, and so does
    # the reader, who keeps the desk, but no other agent.
    assert desk.post("/chat/drop", {"id": opened["id"]}, agent="bystander")["ok"] is False
    assert desk.post("/chat/drop", {"id": opened["id"]})["ok"]
    assert desk.post("/chat/drop", {"id": answer["id"]})["ok"]
    said = {message["id"]: message for message in desk.get("/chat")["messages"]}
    assert (said[opened["id"]]["deleted"], said[opened["id"]]["text"]) == (True, "")
    assert answer["id"] not in said
    # From the command line as well, an agent answering, rewording and deleting its own words.
    told = desk.cli("say", str(other["thread"]), "answered from the shell", "--on", str(other["id"])).communicate(
        timeout=60
    )[0]
    made = int(told.split("[")[1].split("]")[0])
    assert {message["id"]: message for message in desk.get("/chat")["messages"]}[made]["on"] == other["id"]
    assert "reworded" in desk.cli("say", "--edit", str(made), "reworded from the shell").communicate(timeout=60)[0]
    assert "deleted" in desk.cli("say", "--drop", str(made)).communicate(timeout=60)[0]
    assert made not in {message["id"] for message in desk.get("/chat")["messages"]}


def test_a_message_of_the_chat_is_reacted_to_by_whoever_reads_it(desk):
    opened = desk.post("/chat", {"title": "Reacted to", "text": "the jitter is gone"}, agent=AGENT)

    def reactions():
        return {message["id"]: message for message in desk.get("/chat")["messages"]}[opened["id"]].get("reactions")

    # Given by the reader on the page and by an agent from the command line, kept as a comment keeps its own.
    assert desk.post("/chat/react", {"id": opened["id"], "content": "HEART", "on": True})["ok"]
    told = desk.cli("say", "--react", str(opened["id"]), "heart").communicate(timeout=60)[0]
    assert f"reacted HEART to message #{opened['id']}" in told
    assert reactions() == {"HEART": {"count": 2, "by": ["you", f"agent:{AGENT}"]}}
    # Taken back by whoever gave it, the others' left as they were, and gone once nobody holds it.
    assert desk.post("/chat/react", {"id": opened["id"], "content": "HEART", "on": False})["ok"]
    assert reactions() == {"HEART": {"count": 1, "by": [f"agent:{AGENT}"]}}
    desk.cli("say", "--unreact", str(opened["id"]), "HEART").communicate(timeout=60)
    assert reactions() is None
    # A reaction is one of those GitHub knows.
    refused = desk.post("/chat/react", {"id": opened["id"], "content": "SHRUG", "on": True})
    assert refused["ok"] is False


def test_the_chat_pins_messages_over_a_thread_and_reports_under_it(desk, tmp_path):
    opened = desk.post("/chat", {"title": "Pinned and reported", "text": "what to read first"}, agent=AGENT)
    thread = opened["thread"]
    # A message is pinned over its thread by whoever reads it, and the pin comes off the same way.
    assert desk.post("/chat/pin", {"id": opened["id"], "pinned": True})["ok"]
    said = {message["id"]: message for message in desk.get("/chat")["messages"]}
    assert said[opened["id"]]["pinned"] is True
    assert "unpinned" in desk.cli("say", "--unpin", str(opened["id"])).communicate(timeout=60)[0]
    assert {message["id"]: message for message in desk.get("/chat")["messages"]}[opened["id"]]["pinned"] is False
    # A report on disk is pinned under the thread, its folder served under a key of its own, to anyone holding it, and
    # nothing outside that folder.
    folder = tmp_path / "report"
    folder.mkdir()
    (folder / "index.html").write_text('<title>Contact jitter</title><img src="plot.svg">')
    (folder / "plot.svg").write_text("<svg/>")
    (tmp_path / "secret.txt").write_text("not the report's")
    told = desk.cli("say", str(thread), "Benchmark", "--report", str(folder / "index.html")).communicate(timeout=60)[0]
    made = int(told.split("[")[1].split("]")[0])
    report = {message["id"]: message for message in desk.get("/chat")["messages"]}[made]
    assert (report["pinned"], report["report"]["source"]) == (True, str(folder / "index.html"))
    key = report["report"]["key"]
    with urllib.request.urlopen(f"{desk.url}/report/{key}/index.html", timeout=30) as answer:
        # Whole, after what the desk says first to fit its pictures to the width it is read at.
        assert answer.read().endswith(b'<title>Contact jitter</title><img src="plot.svg">')
        # Run in a sandbox wherever it is opened, so its scripts never act as the reader on this desk.
        assert answer.headers["Content-Security-Policy"].startswith("sandbox")
    with urllib.request.urlopen(f"{desk.url}/report/{key}/plot.svg", timeout=30) as answer:
        assert answer.headers.get_content_type() == "image/svg+xml"
    for wrong in (f"{key}/..%2Fsecret.txt", f"{key}/missing.png", "not-a-key/index.html"):
        with pytest.raises(urllib.error.HTTPError) as answer:
            urllib.request.urlopen(f"{desk.url}/report/{wrong}", timeout=30)
        assert answer.value.code == 404
    # It says its title and when its file was last written, as they stand when asked, so that writing it again is seen.
    assert report["report"]["title"] == "Contact jitter"
    assert report["report"]["at"] == (folder / "index.html").stat().st_mtime_ns // 1_000_000
    os.utime(folder / "index.html", ns=(0, (folder / "index.html").stat().st_mtime_ns + 5_000_000_000))
    rewritten = {message["id"]: message for message in desk.get("/chat")["messages"]}[made]["report"]["at"]
    assert rewritten == report["report"]["at"] + 5000
    # Pinned again, which is how an agent says it is updated, it keeps one pin, on the newer message.
    told = desk.cli("say", str(thread), "Updated", "--report", str(folder / "index.html")).communicate(timeout=60)[0]
    again = int(told.split("[")[1].split("]")[0])
    said = {message["id"]: message for message in desk.get("/chat")["messages"]}
    assert (said[made]["pinned"], said[again]["pinned"]) == (False, True)
    # Its pin moved back by hand stays one pin, and taken off, it leaves the report pinned nowhere in the thread.
    assert desk.post("/chat/pin", {"id": made, "pinned": True})["ok"]
    said = {message["id"]: message for message in desk.get("/chat")["messages"]}
    assert (said[made]["pinned"], said[again]["pinned"]) == (True, False)
    assert desk.post("/chat/pin", {"id": again, "pinned": False})["ok"]
    said = {message["id"]: message for message in desk.get("/chat")["messages"]}
    assert (said[made]["pinned"], said[again]["pinned"]) == (False, False)
    # A report on the web is kept as its address, and one named by anything else is refused.
    web = desk.post(
        "/chat", {"thread": thread, "text": "Dashboard", "report": "https://example.com/run/7"}, agent=AGENT
    )
    assert {message["id"]: message for message in desk.get("/chat")["messages"]}[web["id"]]["report"] == {
        "source": "https://example.com/run/7"
    }
    refused = desk.post("/chat", {"thread": thread, "text": "lost", "report": "relative/report.html"}, agent=AGENT)
    assert refused["ok"] is False


def test_a_link_of_the_chat_is_shown_by_what_it_says_of_itself(desk, site, resolver, shot, tmp_path):
    def ask(route, as_reader=True):
        named = {"Cookie": desk.as_reader()} if as_reader else {"X-Desk-Agent": AGENT}
        with urllib.request.urlopen(urllib.request.Request(f"{desk.url}{route}", headers=named), timeout=30) as answer:
            return answer.headers.get_content_type(), answer.read()

    # A page by the title, the words and the image it gives of itself, its image read against its own address.
    page = f"{site}/page.html"
    card = json.loads(ask(f"/unfurl?url={urllib.parse.quote(page)}")[1])
    assert (card["title"], card["text"], card["image"]) == (
        "Standing-wave benchmark",
        "Energy over five periods",
        f"{site}/plot.png",
    )
    # A paper by its citation, named by its DOI at the resolver or in the address of its publisher's page, which refuses
    # to show itself to a program. A link that redirects to a page refusing to show itself is named by where it lands.
    cited = (
        "International Journal for Numerical Methods in Engineering",
        "Smoothed Particle Hydrodynamics With Anisotropic Adaptive Spatial Resolution",
        "Yifan Zhang, Haonan Jiang, Yuan Lin et al., 2025. Particles resolve space anisotropically.",
    )
    for link, shown in (
        (f"{resolver}/10.1002/nme.70206", cited),
        (f"{site}/doi/10.1002/nme.70206", cited),
        (f"{resolver}/moved", ("127.0.0.1", f"{resolver}/refused", None)),
    ):
        card = json.loads(ask(f"/unfurl?url={urllib.parse.quote(link)}")[1])
        assert (card["site"], card["title"], card.get("text")) == shown
    # A pull request as GitHub names it, its state and its author.
    pull = "https://github.com/someone/somewhere/pull/7"
    said = {"title": "Fix the warm start", "state": "closed", "who": "octocat", "merged": "2026-11-27T10:00:00Z"}
    desk.github_answers(rules=[{"match": "repos/someone/somewhere/issues/7", "out": json.dumps(said)}])
    try:
        card = json.loads(ask(f"/unfurl?url={urllib.parse.quote(pull)}")[1])
    finally:
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
    assert (card["site"], card["title"], card["text"]) == (
        "GitHub someone/somewhere#7",
        "Fix the warm start",
        "merged by octocat",
    )

    # A file on disk named by its path, to the page alone: shown where a browser shows its kind, saved under its own
    # name otherwise, which is how a device reading the desk from elsewhere opens it.
    plot = tmp_path / "plot.png"
    plot.write_bytes(shot)
    assert ask(f"/file?path={urllib.parse.quote(str(plot))}") == ("image/png", shot)
    probes = tmp_path / "direct weak.npz"
    probes.write_bytes(b"positions, heights, walls")
    named = {"Cookie": desk.as_reader()}
    request = urllib.request.Request(f"{desk.url}/file?path={urllib.parse.quote(str(probes))}", headers=named)
    with urllib.request.urlopen(request, timeout=30) as answer:
        assert answer.headers.get_content_type() == "application/octet-stream"
        assert answer.headers["Content-Disposition"] == "attachment; filename*=UTF-8''direct%20weak.npz"
        assert answer.read() == b"positions, heights, walls"
    missing = tmp_path / "gone.npz"
    for refused, as_reader, code in ((plot, False, 403), (missing, True, 404), (pathlib.Path("plot.png"), True, 404)):
        with pytest.raises(urllib.error.HTTPError) as answer:
            ask(f"/file?path={urllib.parse.quote(str(refused))}", as_reader)
        # Said in words, which is what a phone opening it shows rather than a blank page.
        assert (answer.value.code, bool(answer.value.read().strip())) == (code, True)
    with pytest.raises(urllib.error.HTTPError) as answer:
        ask(f"/unfurl?url={urllib.parse.quote(page)}", as_reader=False)
    assert answer.value.code == 403
    # A markdown file on disk by its first heading and its first paragraph, read as it stands when asked, and a page on
    # disk by its title.
    notes = tmp_path / "derivation.md"
    notes.write_text("# The gap transport\n\nThe exact gap increment\nvanishes at the fixed point.\n\n## Notation\n")
    card = json.loads(ask(f"/unfurl?url={urllib.parse.quote(str(notes))}")[1])
    assert (card["site"], card["title"], card["text"]) == (
        tmp_path.name,
        "The gap transport",
        "The exact gap increment vanishes at the fixed point.",
    )
    notes.write_text("# Rewritten\n")
    assert json.loads(ask(f"/unfurl?url={urllib.parse.quote(str(notes))}")[1])["title"] == "Rewritten"
    report = tmp_path / "report.html"
    report.write_text("<html><head><title>Projection\n  audit</title></head></html>")
    assert json.loads(ask(f"/unfurl?url={urllib.parse.quote(str(report))}")[1])["title"] == "Projection audit"
    # Code, a log or data by its first lines, as they are written.
    script = tmp_path / "audit.py"
    script.write_text("".join(f"line_{index} = {index}\n" for index in range(20)))
    card = json.loads(ask(f"/unfurl?url={urllib.parse.quote(str(script))}")[1])
    assert (card["title"], card["code"]) == ("audit.py", "\n".join(f"line_{index} = {index}" for index in range(8)))
    # And opened, shown as the plain text it is, which a phone shows where it opens a blank page for a file to save.
    assert ask(f"/file?path={urllib.parse.quote(str(script))}") == ("text/plain", script.read_bytes())


def test_a_file_named_on_disk_opens_on_this_machine_alone(desk, tmp_path):
    probes = tmp_path / "probes.npz"
    probes.write_bytes(b"positions, heights, walls")
    script = tmp_path / "rerun.sh"
    script.write_text("echo measured\n")
    opened = desk.home / "opened.log"

    def ask(path, host=None, as_reader=True):
        named = {"Cookie": desk.as_reader()} if as_reader else {"X-Desk-Agent": AGENT}
        headers = {"Content-Type": "application/json", **named, **({"Host": host} if host else {})}
        said = json.dumps({"path": str(path)}).encode()
        request = urllib.request.Request(f"{desk.url}/open", data=said, headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=30) as answer:
            return json.loads(answer.read())

    # Opened with the application this machine opens its kind with.
    assert ask(probes) == {"ok": True, "revealed": False}
    until(lambda: opened.exists() and str(probes) in opened.read_text().splitlines())
    # A file that would run is shown in its folder instead, so a message cannot run anything with a click.
    assert ask(script) == {"ok": True, "revealed": True}
    shown = f"-R {script}" if sys.platform == "darwin" else str(script.parent)
    until(lambda: shown in opened.read_text().splitlines())
    # A kind no application of this machine opens is shown in its folder, rather than nothing happening.
    archive = tmp_path / "wall_trace.nokind"
    archive.write_bytes(b"walls")
    assert ask(archive) == {"ok": True, "revealed": True}
    revealed = f"-R {archive}" if sys.platform == "darwin" else str(archive.parent)
    until(lambda: revealed in opened.read_text().splitlines())
    # A folder is opened as the machine opens folders, its contents listed where they are.
    assert ask(tmp_path) == {"ok": True, "revealed": False}
    until(lambda: str(tmp_path) in opened.read_text().splitlines())
    # Read from another device, or asked by anyone but the page, nothing is opened on this machine.
    for host, as_reader in (("desk.tail0.ts.net", True), (None, False)):
        with pytest.raises(urllib.error.HTTPError) as answer:
            ask(probes, host, as_reader)
        assert answer.value.code == 403
    assert ask(tmp_path / "gone.npz")["ok"] is False


def test_the_desk_is_reached_from_the_tailnet_through_tailscale(desk, tmp_path, monkeypatch):
    monkeypatch.setenv("DIFF_DESK_TAILSCALE", f"{sys.executable} {ROOT / 'tests' / 'fake_tailscale.py'} {tmp_path}")
    port = desk.url.rsplit(":", 1)[1]
    asked = tmp_path / "asked.log"

    def served():
        return json.loads((tmp_path / "serving").read_text())

    # Served over HTTPS at this machine's address on the tailnet, which a phone types without a port, under a path
    # nobody guesses, forwarded to the desk on 127.0.0.1, which keeps answering there alone.
    told = desk.cli("tailnet").communicate(timeout=60)[0]
    path = next(mounted for mounted in served() if mounted != "/diff-desk")
    assert re.fullmatch(r"/[\w-]{20,}", path)
    assert f"https://desk.tail0.ts.net{path}/" in told
    assert f"serve --bg --https=443 --set-path={path} http://127.0.0.1:{port}" in asked.read_text().splitlines()
    # Beside it, the home page of the machine, listing every desk there, at a path a phone keeps.
    assert served()["/diff-desk"] == f"http://127.0.0.1:{os.environ['DIFF_DESK_HOME_PORT']}"
    assert "https://desk.tail0.ts.net/diff-desk/" in told
    # Asked again, it keeps the address it holds, which a phone may have kept.
    assert f"https://desk.tail0.ts.net{path}/" in desk.cli("tailnet").communicate(timeout=60)[0]
    # Taken off as asked, and with no desk left on the tailnet, the home page too, which would list nothing there.
    assert "no longer on the tailnet" in desk.cli("tailnet", "--off").communicate(timeout=60)[0]
    assert asked.read_text().splitlines()[-2:] == [
        f"serve --https=443 --set-path={path} off",
        "serve --https=443 --set-path=/diff-desk off",
    ]
    assert served() == {}
    # Put back, it is under a path of its own again, the old address leading nowhere.
    desk.cli("tailnet").communicate(timeout=60)
    assert path not in served()
    desk.cli("tailnet", "--off").communicate(timeout=60)


def test_the_libraries_the_desk_carries_are_served_from_its_own_folder_alone(desk):
    # KaTeX and its fonts, which the page loads the first time a message writes math.
    with urllib.request.urlopen(f"{desk.url}/vendor/katex/katex.min.js", timeout=30) as answer:
        assert answer.headers.get_content_type() == "text/javascript"
        assert b"katex" in answer.read()
    with urllib.request.urlopen(f"{desk.url}/vendor/katex/fonts/KaTeX_Main-Regular.woff2", timeout=30) as answer:
        assert answer.headers.get_content_type() == "font/woff2"
    # Nothing outside that folder.
    for wrong in ("../serve_diff.py", "..%2Fserve_diff.py", "katex/missing.js"):
        with pytest.raises(urllib.error.HTTPError) as answer:
            urllib.request.urlopen(f"{desk.url}/vendor/{wrong}", timeout=30)
        assert answer.value.code == 404


def test_every_desk_of_the_machine_is_listed_on_its_home_page(desk):
    home = f"http://127.0.0.1:{os.environ['DIFF_DESK_HOME_PORT']}"

    def listed():
        try:
            with urllib.request.urlopen(f"{home}/desks", timeout=10) as answer:
                return json.loads(answer.read())["desks"]
        except urllib.error.URLError:
            return None

    # The first desk to come up starts the home page, which lists it by where it answers and what it serves.
    desks = until(listed, seconds=30)
    mine = next(entry for entry in desks if entry["port"] == int(desk.url.rsplit(":", 1)[1]))
    assert (mine["root"], mine["refs"]) == (str(pathlib.Path(desk.repo).resolve()), ["feature"])
    # Every desk answers the same list, which is how a page goes from one desk to another.
    assert [entry["port"] for entry in desk.get("/desks")["desks"]] == [entry["port"] for entry in desks]
    # A desk whose process is gone, stopped without being put down, is let go of.
    ended = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"], capture_output=True, check=True)
    record = pathlib.Path(os.environ["DIFF_DESK_DESKS"]) / "1.json"
    left = {"port": 1, "pid": int(ended.stdout), "home": str(desk.home), "root": "/", "refs": []}
    record.write_text(json.dumps(left))
    assert 1 not in [entry["port"] for entry in listed()]
    assert not record.exists()
    # A phone keeps it on its home screen, opening it with no browser around it.
    with urllib.request.urlopen(f"{home}/manifest.webmanifest", timeout=10) as answer:
        app = json.loads(answer.read())
    assert (app["display"], app["start_url"]) == ("standalone", "./")
    with urllib.request.urlopen(f"{home}/icon.png", timeout=10) as answer:
        assert answer.headers.get_content_type() == "image/png"


def test_the_desk_updates_itself_over_https_when_ssh_cannot_be_reached(tmp_path):
    # A published copy of the desk to update from, and a checkout of it whose remote is an address SSH cannot reach.
    published, here = tmp_path / "published", tmp_path / "here"
    published.mkdir()
    gen_diff_data.run(published, "init", "--quiet", "--initial-branch=main")
    gen_diff_data.run(published, "config", "user.email", "desk@test")
    gen_diff_data.run(published, "config", "user.name", "Desk")
    for name in (
        "desk.py",
        "gen_diff_data.py",
        "serve_diff.py",
        "semantic.py",
        "peer.py",
        "diff_desk_template.html",
        ".gitignore",
    ):
        shutil.copy(ROOT / name, published / name)
    gen_diff_data.run(published, "add", "-A")
    gen_diff_data.run(published, "commit", "--quiet", "-m", "the desk as published")
    gen_diff_data.run(tmp_path, "clone", "--quiet", str(published), str(here))
    (published / "README.md").write_text("published since\n")
    gen_diff_data.run(published, "add", "-A")
    gen_diff_data.run(published, "commit", "--quiet", "-m", "published since")
    ahead = gen_diff_data.run(published, "rev-parse", "HEAD").strip()

    # An SSH address that resolves nowhere, and its HTTPS form pointed back at the copy on disk: the fallback stops
    # asking the address that cannot answer and asks the one that can.
    gen_diff_data.run(here, "remote", "set-url", "origin", "git@nowhere.invalid:published/desk.git")
    gen_diff_data.run(
        here, "config", f"url.{published.as_uri()}.insteadOf", "https://nowhere.invalid/published/desk.git"
    )
    said = subprocess.run(
        [sys.executable, "-c", "import desk; desk.refresh()"],
        cwd=here,
        env={k: v for k, v in os.environ.items() if k != "DIFF_DESK_UPDATED"} | {"PYTHONPATH": str(here)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert gen_diff_data.run(here, "rev-parse", "HEAD").strip() == ahead, said.stdout + said.stderr
    assert "updated to" in said.stdout


def test_syncing_takes_in_the_comments_written_on_the_pull_request(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 40, "side": "new", "text": "written here"}],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/14#review-1"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 14, "seq": [seq]})

    ours = {
        "id": "T_ours_taken",
        "isResolved": False,
        "path": "sample.py",
        "line": 40,
        "startLine": None,
        "originalLine": 40,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 901,
                    "body": "written here",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:00:00Z",
                    "author": {"login": "duburcqa"},
                }
            ]
        },
    }
    # A reviewer's remark on a range of lines, answered once, and a bot's report the pull request places nowhere.
    theirs = {
        "id": "T_theirs_taken",
        "isResolved": False,
        "path": "sample.py",
        "line": 12,
        "startLine": 10,
        "originalLine": 12,
        "originalStartLine": 10,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 902,
                    "body": "could we document this?",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:05:00Z",
                    "author": {"login": "Milotrince"},
                },
                {
                    "databaseId": 903,
                    "body": "seconded",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:06:00Z",
                    "author": {"login": "someone-else"},
                },
            ]
        },
    }
    settled = {
        "id": "T_settled_taken",
        "isResolved": True,
        "path": "sample.py",
        "line": None,
        "startLine": None,
        "originalLine": None,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 904,
                    "body": "a report already dealt with",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:10:00Z",
                    "author": {"login": "some-bot"},
                }
            ]
        },
    }
    answer = json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {"headRefName": "feature", "reviewThreads": {"nodes": [ours, theirs, settled]}}
                }
            }
        }
    )
    # GitHub answers a page of threads at a time, and the thread on the last page is as much the pull request's.
    pages = [
        {"data": {"repository": {"pullRequest": {"headRefName": "feature", "reviewThreads": {"nodes": nodes}}}}}
        for nodes in ([ours, theirs], [settled])
    ]
    desk.github_answers(rules=[{"match": "reviewThreads", "pages": pages}])
    outcome = desk.post("/sync", {"repo": "someone/somewhere", "pr": 14})
    assert outcome["took"] == 2

    rows = {row["text"]: row for row in desk.get("/comments")}
    brought = rows["could we document this?"]
    assert (brought["path"], brought["line"], brought["endLine"], brought["side"]) == ("sample.py", 10, 12, "new")
    assert brought["who"] == "Milotrince"
    assert [(answer["who"], answer["text"]) for answer in brought["replies"]] == [("someone-else", "seconded")]
    # Recorded as posted and as the pull request's news, which is what lets an agent answer it and hear about it in the
    # first place.
    assert (brought["github"], brought["state"], brought["eventBy"]) == ("posted", "open", "github")
    # A thread the pull request places nowhere is a remark on the file, and one resolved there arrives closed.
    assert rows["a report already dealt with"]["side"] == "file"
    assert rows["a report already dealt with"]["state"] == "resolved"

    # The remark is its author's word: this desk answers in the thread and leaves the wording and the thread to them.
    said = desk.post("/reply", {"seq": brought["seq"], "text": "documented now"}, agent=AGENT)
    assert said["ok"]
    assert not desk.post("/edit", {"seq": brought["seq"], "text": "something else entirely"})["ok"]
    assert not desk.post("/drop", {"seq": brought["seq"], "repo": "someone/somewhere", "pr": 14})["ok"]

    # What this desk wrote in somebody else's thread is still this desk's to send: the answer and the resolution go,
    # and the remark that opened it is left where it stands.
    desk.post("/resolve", {"seq": [brought["seq"]]})
    desk.github_answers(
        rules=[
            {"match": "reviewThreads", "out": answer},
            {"match": "/replies", "out": json.dumps({"id": 640})},
            {
                "match": "resolveReviewThread",
                "out": json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}}),
            },
        ]
    )
    before = len(desk.github_calls())
    outcome = desk.post("/publish", {"seq": [brought["seq"]], "repo": "someone/somewhere", "pr": 14})
    calls = desk.github_calls()[before:]
    assert (outcome["ok"], outcome["replies"], outcome["resolved"]) == (True, 1, 1)
    assert any("/replies" in call and "documented now" in call for call in calls)
    assert "resolveReviewThread" in calls[-1]
    assert not any("could we document this?" in call for call in calls[1:])
    carried = {row["seq"]: row for row in desk.get("/comments")}[brought["seq"]]
    assert [reply["github"] for reply in carried["replies"]] == ["posted", "posted"]
    assert carried["prResolve"] == "done"
    desk.post("/resolve", {"seq": [brought["seq"]], "reopen": True})

    # A second sync finds them already here rather than recording them twice.
    desk.github_answers(rules=[{"match": "reviewThreads", "out": answer}])
    again = desk.post("/sync", {"repo": "someone/somewhere", "pr": 14})
    assert again["took"] == 0
    assert len([row for row in desk.get("/comments") if row["text"] == "could we document this?"]) == 1


def test_a_sync_follows_what_is_edited_held_back_and_deleted_on_the_pull_request(desk):
    thread = {
        "id": "T_edited",
        "isResolved": False,
        "path": "sample.py",
        "line": 44,
        "startLine": None,
        "originalLine": 44,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "id": "PRRC_report",
                    "databaseId": 1101,
                    "body": "a bot's report",
                    "path": "sample.py",
                    "author": {"login": "some-bot"},
                },
                {"databaseId": 1102, "body": "agreed", "path": "sample.py", "author": {"login": "someone-else"}},
            ]
        },
    }
    threads = {
        "data": {"repository": {"pullRequest": {"headRefName": "feature", "reviewThreads": {"nodes": [thread]}}}}
    }
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(threads)}])
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 15})["took"] == 1
    seq = next(row["seq"] for row in desk.get("/comments") if row["text"] == "a bot's report")
    desk.post("/reply", {"seq": seq, "text": "fixed now"}, agent=AGENT)
    desk.github_answers(
        rules=[{"match": "reviewThreads", "out": json.dumps(threads)}, {"match": "/replies", "out": "{}"}]
    )
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 15})["replies"] == 1

    # Their authors edit them there, as a review bot does to mark a remark addressed: the remark keeps its thread and
    # follows the edit, and so does the reply. The reply this desk sent sits in a review GitHub never submitted.
    said = thread["comments"]["nodes"]
    said[0]["body"] = "a bot's report\n\nAddressed in abc1234"
    said[1]["body"] = "agreed, twice"
    said.append({"databaseId": 1103, "body": "fixed now", "state": "PENDING", "author": {"login": "duburcqa"}})
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(threads)}])
    edited = desk.post("/sync", {"repo": "someone/somewhere", "pr": 15})
    assert (edited["took"], edited["brought"]) == (0, 0)
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert row["text"] == "a bot's report\n\nAddressed in abc1234"
    assert [(reply["who"], reply["text"], reply["github"]) for reply in row["replies"]] == [
        ("someone-else", "agreed, twice", "posted"),
        (f"agent:{AGENT}", "fixed now", "failed"),
    ]
    assert "pending" in row["replies"][1]["error"]

    # Sent again, it goes out as a reply of its own, which is the copy the thread is read by from then on.
    desk.github_answers(
        rules=[{"match": "reviewThreads", "out": json.dumps(threads)}, {"match": "/replies", "out": "{}"}]
    )
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 15})["replies"] == 1
    said.append({"databaseId": 1104, "body": "fixed now", "author": {"login": "duburcqa"}})
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(threads)}])
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 15})["brought"] == 0
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert [(reply["github"], reply.get("error")) for reply in row["replies"]] == [("posted", None), ("posted", None)]

    # Missing from what the pull request answers, it is asked about by itself, and stays as it is on any answer but
    # GitHub saying it is gone.
    threads["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"] = []
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(threads)}])
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 15})["gone"] == 0
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["github"] == "posted"

    # Deleted there, the thread is this desk's alone again: local only, its replies with it, and linked to nothing.
    gone = {"data": {"node": None}, "errors": [{"type": "NOT_FOUND", "message": "Could not resolve to a node"}]}
    desk.github_answers(
        rules=[
            {"match": "reviewThreads", "out": json.dumps(threads)},
            {"match": "PRRC_report", "code": 1, "out": json.dumps(gone)},
        ]
    )
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 15})["gone"] == 1
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert (row["github"], row.get("reviewUrl"), row.get("prThread")) == ("none", None, None)
    assert [reply["github"] for reply in row["replies"]] == ["none", "none"]
    assert [reply["text"] for reply in row["replies"]] == ["agreed, twice", "fixed now"]


def test_a_whisper_stays_on_the_desk_whatever_the_thread_sends(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 12, "side": "new", "text": "worth a look"}],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/31#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 31, "seq": [seq]})["ok"]

    desk.post("/reply", {"seq": seq, "text": "come back to this after the rebase", "whisper": True})
    desk.post("/reply", {"seq": seq, "text": "answered on the pull request"}, agent=AGENT)
    desk.post("/reply", {"seq": seq, "text": "and the agent is to widen the test", "whisper": True})

    thread = {
        "id": "T_note",
        "isResolved": False,
        "comments": {
            "nodes": [
                {
                    "databaseId": 910,
                    "body": "worth a look",
                    "path": "sample.py",
                    "createdAt": "2026-08-23T09:00:00Z",
                    "author": {"login": "duburcqa"},
                }
            ]
        },
    }
    desk.github_answers(
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
            },
            {"match": "/replies", "out": json.dumps({"id": 650})},
        ]
    )
    before = len(desk.github_calls())
    outcome = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 31})
    calls = desk.github_calls()[before:]
    assert (outcome["ok"], outcome["replies"]) == (True, 1)
    assert "answered on the pull request" in calls[-1]
    assert not any("come back to this" in call or "widen the test" in call for call in calls)

    # A note stands on the remark or on a reply, and one more note on a note carries that sub-thread on rather than
    # standing inside it. A reply is never turned into a note: it cannot hang on what the pull request has never seen.
    # An anchor naming a note is read through it, so a thread written before that rule reads as it did.
    assert desk.post("/reply", {"seq": seq, "text": "done.", "whisper": True, "on": 1}, agent=AGENT)["ok"]
    assert desk.post("/reply", {"seq": seq, "text": "and again", "whisper": True, "on": 0})["ok"]
    assert not desk.post("/reply", {"seq": seq, "text": "out loud", "on": 0}, agent=AGENT)["ok"]
    assert not desk.post("/reply", {"seq": seq, "text": "nowhere", "on": 9})["ok"]

    # A note never left, so it is forgotten without asking the pull request anything - but only the last of them, as
    # for a reply: letting go of one further up leaves what stands under it standing against nothing. An agent says
    # which comment and the desk works out which note that is, since the last is the only one it could mean.
    assert not desk.post("/forget", {"seq": seq, "whisper": 0})["ok"]
    told = desk.cli("forget", str(seq)).communicate(timeout=30)[0]
    assert "forgot the last note" in told
    assert [reply["text"] for reply in {row["seq"]: row for row in desk.get("/comments")}[seq]["replies"]] == [
        "come back to this after the rebase",
        "answered on the pull request",
        "and the agent is to widen the test",
        "done.",
    ]

    # Written for this side of the desk, so a note carries no standing and a thread holding one owes nothing more.
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    # What each note is about: the reply it was written on, and the ones with no anchor at all, which stand on the
    # remark.
    assert (row["replies"][3]["who"], row["replies"][3]["whisper"], row["replies"][3]["on"]) == (
        f"agent:{AGENT}",
        True,
        1,
    )
    assert (row["replies"][0]["who"], row["replies"][0]["whisper"], "on" in row["replies"][0]) == ("you", True, False)
    assert [(reply.get("whisper", False), reply["github"]) for reply in row["replies"]] == [
        (True, "none"),
        (False, "posted"),
        (True, "none"),
        (True, "none"),
    ]
    desk.github_answers(
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
            }
        ]
    )
    before = len(desk.github_calls())
    again = desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 31})
    assert (again["ok"], again["sent"]) == (True, 0)
    assert not any("done." in call for call in desk.github_calls()[before:])

    # What may be forgotten is read as the page lays the thread out: the last note on the reply it stands on goes,
    # whatever was said to the thread after it, while a note with a later one standing beside it on the remark stays.
    assert desk.post("/reply", {"seq": seq, "text": "out loud, later"}, agent=AGENT)["ok"]
    assert not desk.post("/forget", {"seq": seq, "whisper": 0})["ok"]
    assert desk.post("/forget", {"seq": seq, "whisper": 3})["ok"]
    assert [reply["text"] for reply in {row["seq"]: row for row in desk.get("/comments")}[seq]["replies"]] == [
        "come back to this after the rebase",
        "answered on the pull request",
        "and the agent is to widen the test",
        "out loud, later",
    ]


def test_sending_a_thread_carries_what_it_holds_and_leaves_what_comes_after(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 44, "side": "new", "text": "worth a word"}],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/31#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 31, "seq": [seq]})["ok"]
    desk.post("/reply", {"seq": seq, "text": "said before the send"}, agent=AGENT)

    thread = {
        "id": "T_turn",
        "isResolved": False,
        "comments": {
            "nodes": [
                {
                    "databaseId": 601,
                    "body": "worth a word",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:00:00Z",
                    "author": {"login": "duburcqa"},
                }
            ]
        },
    }
    answers = [
        {
            "match": "reviewThreads",
            "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
        },
        {"match": "/comments/601/replies", "out": json.dumps({"id": 888})},
    ]
    desk.github_answers(rules=answers)
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 31})["replies"] == 1
    assert any("said before the send" in call for call in desk.github_calls())

    # What the thread came to hold afterwards is the reader's to send, so a sync leaves it alone however often it runs.
    desk.post("/reply", {"seq": seq, "text": "said after the send"}, agent=AGENT)
    before = len(desk.github_calls())
    desk.github_answers(rules=answers)
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 31})["ok"]
    assert not any("said after the send" in call for call in desk.github_calls()[before:])
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert [answer["github"] for answer in row["replies"]] == ["posted", "none"]

    # Sent again, it carries what has accumulated since - and what was already there is not said twice.
    desk.github_answers(rules=answers)
    assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 31})["replies"] == 1
    assert len([call for call in desk.github_calls() if "said before the send" in call]) == 1
    assert any("said after the send" in call for call in desk.github_calls())
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert [answer["github"] for answer in row["replies"]] == ["posted", "posted"]


def test_a_file_offered_to_a_box_is_kept_beside_the_log_and_read_back_from_it(desk, shot):
    held = desk.attach("shot.window.png", shot)["image"]
    assert held["kind"] == "image/png"
    # Named by what it holds, so the same screenshot offered twice is one file beside the log.
    assert desk.attach("offered again.png", shot)["image"]["file"] == held["file"]
    # The words that stand in for it are its own name, the extension gone and the dots left reading as spaces.
    assert held["alt"] == "shot window"
    assert read(desk, f"/media/{held['file']}") == (200, shot)
    with pytest.raises(urllib.error.HTTPError) as raised:
        read(desk, "/media/nothing-was-kept.png")
    assert raised.value.code == 404
    # A name carrying a path of its own reaches nothing: every file here is named by its digest.
    with pytest.raises(urllib.error.HTTPError) as climbing:
        read(desk, "/media/..%2Fcomments.jsonl")
    assert climbing.value.code == 404
    # What GitHub renders nothing of, and a file with nothing in it, are refused as they are offered.
    assert desk.attach("notes.txt", shot)["ok"] is False
    assert desk.attach("empty.png", b"")["ok"] is False


def test_a_comment_carries_a_file_to_the_pull_request_and_keeps_a_local_one_here(desk, shot):
    held = desk.attach("shot.window.png", shot)["image"]
    carrying = {"branch": "feature", "path": "sample.py", "line": 44, "side": "new", "text": "this is what I see"}
    seq = desk.post("/comments", {"comments": [{**carrying, "images": [held]}], "github": True})["seqs"][0]
    alone = desk.attach("kept here.png", shot + b"\n")["image"]
    desk.post("/comments", {"comments": [{**carrying, "line": 46, "text": "for me alone", "images": [alone]}]})

    given = "https://github.com/user-attachments/assets/c0ffee01"
    desk.github_answers(
        rules=[
            {"match": "--jq .head.sha", "out": "abc1234\n"},
            {"match": "--jq .id", "out": "1337\n"},
            {"match": "uploads.github.com", "out": json.dumps({"url": given})},
            {"match": "pulls/31/comments", "out": json.dumps({"html_url": "https://github.com/x/y/pull/31#c-1"})},
        ]
    )
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 31, "seq": [seq]})["ok"]
    calls = desk.github_calls()
    uploaded = [call for call in calls if "uploads.github.com" in call]
    assert len(uploaded) == 1
    assert "name=shot.window.png" in uploaded[0]
    assert "content_type=image/png" in uploaded[0]
    assert "repository_id=1337" in uploaded[0]
    assert f"--input {desk.home / 'media' / held['file']}" in uploaded[0]
    # The body posted says on the pull request what the desk says: the words, and a link to the file under them.
    posted = [call for call in calls if "pulls/31/comments" in call][-1]
    assert f"this is what I see\\n\\n![shot window]({given})" in posted
    # A comment kept local keeps its files here, exactly as its text stays here.
    assert not any("kept here" in call or alone["file"] in call for call in calls)
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["images"][0]["url"] == given

    # A reply carries what it was written with, the thread is found by the body it was posted with rather than by its
    # words alone, and the repository an upload is filed under is asked for once however many go out.
    answered = desk.attach("after.png", shot + b"\n\n")["image"]
    desk.post("/reply", {"seq": seq, "text": "and here it is again", "images": [answered]})
    second = "https://github.com/user-attachments/assets/c0ffee02"
    thread = {
        "id": "T_shot",
        "isResolved": False,
        "path": "sample.py",
        "line": 44,
        "startLine": None,
        "originalLine": 44,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 701,
                    "body": f"this is what I see\n\n![shot window]({given})",
                    "path": "sample.py",
                    "createdAt": "2026-08-31T09:00:00Z",
                    "author": {"login": "duburcqa"},
                }
            ]
        },
    }
    reviewed = {
        "match": "reviewThreads",
        "out": json.dumps(
            {"data": {"repository": {"pullRequest": {"headRefName": "feature", "reviewThreads": {"nodes": [thread]}}}}}
        ),
    }
    desk.github_answers(
        rules=[
            {"match": "--jq .id", "out": "1337\n"},
            {"match": "uploads.github.com", "out": json.dumps({"url": second})},
            reviewed,
            {"match": "/comments/701/replies", "out": json.dumps({"id": 9})},
        ]
    )
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 31, "seq": [seq]})["replies"] == 1
    assert f"![after]({second})" in [call for call in desk.github_calls() if "701/replies" in call][-1]
    assert len([call for call in desk.github_calls() if "--jq .id" in call]) == 1
    desk.github_answers(rules=[reviewed])
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 31})["took"] == 0

    # A file that will not go stops the send: a remark whose screenshot is on this desk and nowhere on the pull
    # request is the one thing this desk must not leave behind.
    refused = desk.attach("no.png", shot + b"\n\n\n")["image"]
    said = {**carrying, "line": 48, "text": "one more look", "images": [refused]}
    stubborn = desk.post("/comments", {"comments": [said], "github": True})["seqs"][0]
    before = len(desk.github_calls())
    desk.github_answers(rules=[{"match": "uploads.github.com", "code": 1, "err": "gh: Not Found (HTTP 404)"}])
    outcome = desk.post("/publish", {"repo": "someone/somewhere", "pr": 31, "seq": [stubborn]})
    assert outcome["ok"] is False
    assert "404" in outcome["error"]
    assert not any("pulls/31/comments" in call for call in desk.github_calls()[before:])
    kept = {row["seq"]: row for row in desk.get("/comments")}[stubborn]
    assert kept["github"] == "failed"
    assert "404" in kept["error"]

    # Where to open what the reviewer saw, so an agent reads the picture rather than a word about it.
    printed = desk.cli("comments", "--all").communicate(timeout=60)[0]
    assert f"{desk.home / 'media' / held['file']} (shot.window.png, on the pull request)" in printed
    assert f"({alone['name']}, here only)" in printed


def test_a_thread_named_by_number_reaches_the_pull_request_as_a_link_to_it(desk):
    def remark(line, text, github=True):
        said = {"branch": "feature", "path": "sample.py", "line": line, "side": "new", "text": text}
        return desk.post("/comments", {"comments": [said], "github": github})["seqs"][0]

    first = remark(30, "first remark")
    desk.github_answers(
        rules=[
            {"match": "--jq .head.sha", "out": "abc1234\n"},
            {"match": "pulls/34/comments", "out": json.dumps({"html_url": "https://github.com/x/y/pull/34#r501"})},
        ]
    )
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 34, "seq": [first]})["ok"]
    # Sent in a review, which GitHub answers with where the review is read rather than where the remark is.
    second = remark(32, "second remark")
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/34#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 34, "seq": [second], "summary": "a review"})["ok"]
    local = remark(34, "kept here", github=False)

    text = f"same as [{first}], unlike `[{first}]` in code, and [{local}] which only this desk holds"
    naming = remark(36, text)
    desk.github_answers(
        rules=[
            {"match": "--jq .head.sha", "out": "abc1234\n"},
            {"match": "pulls/34/comments", "out": json.dumps({"html_url": "https://github.com/x/y/pull/34#r701"})},
        ]
    )
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 34, "seq": [naming]})["ok"]
    linked = (
        f"same as [this thread](https://github.com/x/y/pull/34#r501), unlike `[{first}]` in code, "
        f"and [{local}] which only this desk holds"
    )
    assert linked in [call for call in desk.github_calls() if "pulls/34/comments" in call][-1]
    # The desk keeps the words as they were written, its own page linking the number to the thread here.
    assert {row["seq"]: row for row in desk.get("/comments")}[naming]["text"] == text

    # A remark that went out in a review is placed by its thread, read before the reply naming it goes out, and the
    # thread of the remark naming the first is found again by the body it was posted with.
    desk.post("/reply", {"seq": naming, "text": f"and [{second}] too"}, agent=AGENT)

    def thread(name, line, number, body):
        node = {"databaseId": number, "url": f"https://github.com/x/y/pull/34#r{number}", "body": body}
        return {
            "id": name,
            "isResolved": False,
            "path": "sample.py",
            "line": line,
            "startLine": None,
            "originalLine": line,
            "originalStartLine": None,
            "diffSide": "RIGHT",
            "comments": {"nodes": [{**node, "path": "sample.py", "author": {"login": "duburcqa"}}]},
        }

    threads = [
        thread("T_first", 30, 501, "first remark"),
        thread("T_second", 32, 601, "second remark"),
        thread("T_naming", 36, 701, linked),
    ]
    reviewed = {
        "match": "reviewThreads",
        "out": json.dumps(
            {"data": {"repository": {"pullRequest": {"headRefName": "feature", "reviewThreads": {"nodes": threads}}}}}
        ),
    }
    desk.github_answers(rules=[reviewed, {"match": "/comments/701/replies", "out": json.dumps({"id": 702})}])
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 34, "seq": [naming]})["replies"] == 1
    answered = [call for call in desk.github_calls() if "701/replies" in call][-1]
    assert "body=and [this thread](https://github.com/x/y/pull/34#r601) too" in answered
    desk.github_answers(rules=[reviewed])
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 34})["took"] == 0


def test_the_sync_command_says_what_it_brought_back(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 46, "side": "new", "text": "told at the"}],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/33#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 33, "seq": [seq]})["ok"]

    ours = {
        "id": "T_told",
        "isResolved": False,
        "path": "sample.py",
        "line": 46,
        "startLine": None,
        "originalLine": 46,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 990,
                    "body": "told at the",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:00:00Z",
                    "author": {"login": "duburcqa"},
                },
                {
                    "databaseId": 991,
                    "body": "answered there",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:05:00Z",
                    "author": {"login": "someone"},
                },
            ]
        },
    }
    theirs = {
        "id": "T_theirs",
        "isResolved": False,
        "path": "sample.py",
        "line": 47,
        "startLine": None,
        "originalLine": 47,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 992,
                    "body": "written over there",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:10:00Z",
                    "author": {"login": "someone"},
                }
            ]
        },
    }
    desk.github_answers(
        rules=[
            {"match": "repos/someone/somewhere --jq", "out": "someone/somewhere"},
            {
                "match": "pr list",
                "out": json.dumps([{"number": 33, "url": "u", "title": "t", "headRefName": "feature"}]),
            },
            {
                "match": "reviewThreads",
                "out": json.dumps(
                    {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [ours, theirs]}}}}}
                ),
            },
        ]
    )
    gen_diff_data.run(desk.repo, "remote", "add", "origin", "https://github.com/someone/somewhere.git")
    try:
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})["ok"]
        # The pull request the branch is opened as lands after the diffs, since collecting never waits on GitHub, and
        # the state a page polls carries the stamp of what is served. Until it lands, the branch still shows the one an
        # earlier test bound it to.
        until(lambda: (desk.get("/data")["branches"][0]["pr"] or {}).get("number") == 33)
        assert desk.get("/state")["decor"] == desk.get("/data")["decor"]
        told = desk.cli("sync").communicate(timeout=60)[0]
    finally:
        gen_diff_data.run(desk.repo, "remote", "remove", "origin")
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})
    assert "brought 1 reply(ies) back" in told
    assert "took 1 comment(s) in" in told


def test_a_thread_brought_in_is_placed_by_one_numbering_or_the_other(desk):
    # As GitHub reports a thread the diff still holds: a line of its own, and the older numbering it was written at.
    moved = {
        "id": "T_moved",
        "isResolved": False,
        "path": "sample.py",
        "line": 2295,
        "startLine": None,
        "originalLine": 2304,
        "originalStartLine": 2300,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 310,
                    "body": "still in the diff, at a line of its own",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:00:00Z",
                    "author": {"login": "someone"},
                }
            ]
        },
    }
    # And as it reports one the diff has moved past: no line of its own, and a range in the older numbering.
    gone = {
        "id": "T_gone",
        "isResolved": False,
        "path": "sample.py",
        "line": None,
        "startLine": None,
        "originalLine": 44,
        "originalStartLine": 40,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 311,
                    "body": "written against lines the diff has moved past",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:05:00Z",
                    "author": {"login": "someone"},
                }
            ]
        },
    }
    desk.github_answers(
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps(
                    {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [moved, gone]}}}}}
                ),
            }
        ]
    )
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 51})["took"] == 2
    rows = {row["text"]: row for row in desk.get("/comments")}
    # A line of its own is where it sits now, and the range it was written at belongs to the other numbering: taking
    # one from each says a comment runs from 2300 to 2295, which is no range at all.
    here = rows["still in the diff, at a line of its own"]
    assert (here["line"], here["endLine"]) == (2295, 2295)
    there = rows["written against lines the diff has moved past"]
    assert (there["line"], there["endLine"]) == (40, 44)


def test_the_reader_own_words_on_the_pull_request_are_theirs_to_reword(desk):
    thread = {
        "id": "T_mine",
        "isResolved": False,
        "path": "sample.py",
        "line": 52,
        "startLine": None,
        "originalLine": 52,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 320,
                    "body": "written over there, by the reader",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:00:00Z",
                    "author": {"login": "duburcqa"},
                },
                {
                    "databaseId": 321,
                    "body": "and answered over there, by them too",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:05:00Z",
                    "author": {"login": "duburcqa"},
                },
            ]
        },
    }
    desk.github_answers(
        rules=[
            {"match": "api user", "out": "duburcqa"},
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
            },
        ]
    )
    # Who the reader is, learned where everything else about the review is: collecting the diffs, which GitHub answers
    # after the diffs are served.
    assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["feature"]})["ok"]
    until(lambda: desk.get("/data")["viewer"] == "duburcqa")
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 61})["took"] == 1
    seq = {row["text"]: row for row in desk.get("/comments")}["written over there, by the reader"]["seq"]

    # Their own words, wherever they wrote them: rewording is theirs, and so is taking them down.
    assert desk.post("/edit", {"seq": seq, "reply": 0, "text": "better worded"})["ok"]
    assert desk.post("/edit", {"seq": seq, "text": "the remark, better worded"})["ok"]


def test_a_sync_gives_a_date_to_what_was_brought_back_without_one(desk):
    made = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 58, "side": "new", "text": "asked there"}],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/71#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 71, "seq": [seq]})["ok"]

    # As an older sync left them: brought back from the pull request with no date of their own.
    held = desk.home / "comments.jsonl"
    rows = [json.loads(line) for line in held.read_text().splitlines() if line.strip()]
    for row in rows:
        if row["seq"] == seq:
            row["at"] = ""
            row["replies"] = [{"who": "someone", "text": "answered there", "at": "", "github": "posted"}]
    held.write_text("".join(json.dumps(row) + "\n" for row in rows))

    thread = {
        "id": "T_dated",
        "isResolved": False,
        "path": "sample.py",
        "line": 58,
        "startLine": None,
        "originalLine": 58,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 720,
                    "body": "asked there",
                    "path": "sample.py",
                    "createdAt": "2026-08-20T14:03:00Z",
                    "author": {"login": "duburcqa"},
                },
                {
                    "databaseId": 721,
                    "body": "answered there",
                    "path": "sample.py",
                    "createdAt": "2026-08-21T08:12:00Z",
                    "author": {"login": "someone"},
                },
            ]
        },
    }
    desk.github_answers(
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [thread]}}}}}),
            }
        ]
    )
    assert desk.post("/sync", {"repo": "someone/somewhere", "pr": 71})["ok"]

    # The pull request knows when each of them was written, so a sync is where a missing date comes from.
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert row["at"] == "2026-08-20 14:03"
    assert row["replies"][0]["at"] == "2026-08-21 08:12"


def reacted_with(*groups):
    """The reactionGroups GitHub answers with, each `(content, count, viewer_has_reacted)`."""
    return [{"content": c, "viewerHasReacted": mine, "reactors": {"totalCount": n}} for c, n, mine in groups]


def answered(deed, *groups):
    """What GitHub answers an addReaction or removeReaction with."""
    return json.dumps({"data": {deed: {"subject": {"reactionGroups": reacted_with(*groups)}}}})


def pulled(*nodes, line=46):
    """A pull request holding one review thread made of these comments, each `(node id, body, reactionGroups)`."""
    said = [
        {"id": node, "databaseId": index, "body": body, "reactionGroups": groups}
        for index, (node, body, groups) in enumerate(nodes, 970)
    ]
    thread = {
        "id": f"T_{nodes[0][0]}",
        "isResolved": False,
        "path": "sample.py",
        "line": line,
        "startLine": None,
        "originalLine": line,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {"nodes": said},
    }
    return json.dumps(
        {"data": {"repository": {"pullRequest": {"headRefName": "feature", "reviewThreads": {"nodes": [thread]}}}}}
    )


def test_a_reaction_on_a_comment_only_here_stays_here_until_it_is_sent(desk):
    seq = desk.post(
        "/comments",
        {
            "comments": [{"branch": "feature", "path": "sample.py", "line": 44, "side": "new", "text": "react to me"}],
            "github": True,
        },
    )["seqs"][0]
    desk.post("/reply", {"seq": seq, "text": "an answer"}, agent=AGENT)
    desk.github_answers(code=1, err="gh must not be asked")
    for reply, content in ((None, "HEART"), (0, "ROCKET")):
        assert desk.post("/react", {"seq": seq, "reply": reply, "content": content})["ok"]
    # Taking back one the pull request never had owes it nothing.
    desk.post("/react", {"seq": seq, "content": "EYES"})
    desk.post("/react", {"seq": seq, "content": "EYES", "on": False})
    assert not desk.post("/react", {"seq": seq, "content": "SHRUG"})["ok"]
    assert not desk.post("/react", {"seq": seq, "reply": 5, "content": "EYES"})["ok"]
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert row["reactions"] == {"HEART": {"count": 1, "by": ["you"]}}
    assert (row["reactOwed"], row["replies"][0]["reactOwed"]) == ({"HEART": True}, {"ROCKET": True})

    # Sending the thread carries the reactions with it, the reply's included though the send itself posts that reply:
    # the threads read before the send do not hold it yet.
    desk.github_answers(
        out=json.dumps({"html_url": "https://github.com/x/y/pull/54#review-1"}),
        rules=[
            {"match": "subject=PRRC_answer", "out": answered("addReaction", ("ROCKET", 1, True))},
            {"match": "subject=PRRC_remark", "out": answered("addReaction", ("HEART", 1, True))},
            {"match": "reviewThreads", "times": 1, "out": pulled(("PRRC_remark", "react to me", []))},
            {
                "match": "reviewThreads",
                "out": pulled(("PRRC_remark", "react to me", []), ("PRRC_answer", "an answer", [])),
            },
        ],
    )
    before = len(desk.github_calls())
    assert desk.post("/publish", {"repo": "someone/reacting", "pr": 54, "seq": [seq]})["ok"]
    assert len([call for call in desk.github_calls()[before:] if "addReaction" in call]) == 2
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert "reactOwed" not in row and "reactOwed" not in row["replies"][0]
    assert row["replies"][0]["github"] == "posted"
    assert row["reactions"] == {"HEART": {"count": 1, "by": ["you"]}}
    assert row["replies"][0]["reactions"] == {"ROCKET": {"count": 1, "by": ["you"]}}


def test_a_reaction_on_the_pull_request_goes_out_at_once_or_waits_for_the_send(desk):
    where = {"repo": "someone/reacting", "pr": 52}
    thread = pulled(
        ("PRRC_liked", "a remark people liked", reacted_with(("THUMBS_UP", 2, False), ("HEART", 0, False))),
        ("PRRC_reply", "an answer", reacted_with(("ROCKET", 1, False))),
    )
    desk.github_answers(rules=[{"match": "reviewThreads", "out": thread}])
    assert desk.post("/sync", where)["took"] == 1
    row = next(row for row in desk.get("/comments") if row["text"] == "a remark people liked")
    seq = row["seq"]
    assert row["reactions"] == {"THUMBS_UP": {"count": 2, "by": []}}
    assert row["replies"][0]["reactions"] == {"ROCKET": {"count": 1, "by": []}}

    desk.github_answers(rules=[{"match": "addReaction", "out": answered("addReaction", ("THUMBS_UP", 3, True))}])
    assert desk.post("/react", {"seq": seq, "content": "THUMBS_UP", **where})["ok"]
    assert "subject=PRRC_liked" in [call for call in desk.github_calls() if "addReaction" in call][-1]
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["reactions"]["THUMBS_UP"] == {
        "count": 3,
        "by": ["you"],
    }

    # A refusal changes nothing here, and its reason is what the page says.
    refusal = json.dumps({"errors": [{"message": "Resource not accessible"}]})
    desk.github_answers(rules=[{"match": "removeReaction", "out": refusal}])
    taken_back = {"seq": seq, "content": "THUMBS_UP", "on": False, **where}
    assert desk.post("/react", taken_back) == {"ok": False, "error": "Resource not accessible"}

    # Held back, it moves GitHub's count by one and stays owed across a sync, until the send carries it.
    desk.github_answers(code=1, err="gh must not be asked")
    desk.post("/react", {**taken_back, "at_once": False})
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert (row["reactOwed"], row["reactions"]["THUMBS_UP"]) == ({"THUMBS_UP": False}, {"count": 2, "by": []})
    # Undone before the send, it owes the pull request nothing.
    desk.post("/react", {**taken_back, "on": True, "at_once": False})
    assert "reactOwed" not in {row["seq"]: row for row in desk.get("/comments")}[seq]
    desk.post("/react", {**taken_back, "at_once": False})
    held = pulled(
        ("PRRC_liked", "a remark people liked", reacted_with(("THUMBS_UP", 3, True))), ("PRRC_reply", "an answer", [])
    )
    desk.github_answers(rules=[{"match": "reviewThreads", "out": held}])
    desk.post("/sync", where)
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["reactions"]["THUMBS_UP"] == {"count": 2, "by": []}
    desk.github_answers(
        rules=[
            {"match": "removeReaction", "out": answered("removeReaction", ("THUMBS_UP", 2, False))},
            {"match": "reviewThreads", "out": held},
        ]
    )
    assert desk.post("/publish", {**where, "seq": [seq]})["ok"]
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert ("reactOwed" in row, row["reactions"]["THUMBS_UP"]) == (False, {"count": 2, "by": []})


def test_a_reaction_on_a_comment_sent_from_here_finds_it_on_the_pull_request_first(desk):
    where = {"repo": "someone/reacting", "pr": 53}
    seq = desk.post(
        "/comments",
        {
            "comments": [
                {"branch": "feature", "path": "sample.py", "line": 48, "side": "new", "text": "sent, then liked"}
            ],
            "github": True,
        },
    )["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/53#review-1"}))
    desk.post("/publish", {**where, "seq": [seq]})
    assert "prNode" not in {row["seq"]: row for row in desk.get("/comments")}[seq]

    desk.github_answers(
        rules=[
            {"match": "addReaction", "out": answered("addReaction", ("HOORAY", 1, True))},
            {"match": "reviewThreads", "out": pulled(("PRRC_sent", "sent, then liked", []), line=48)},
        ]
    )
    assert desk.post("/react", {"seq": seq, "content": "HOORAY", **where})["ok"]
    row = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert (row["prNode"], row["reactions"]) == ("PRRC_sent", {"HOORAY": {"count": 1, "by": ["you"]}})
    # Naming no pull request cannot reach a comment that is on one.
    assert not desk.post("/react", {"seq": seq, "content": "EYES"})["ok"]
