"""What lets two desks hold one review between them, each able to go without the other for as long as it likes.

A review attached to a desk on another machine (a host) is held by both: whatever is written on either side reaches the
other the next time they reach each other, and nothing written on either side while they could not is lost. Nothing in
here asks GitHub anything: two desks agree on what a review holds by themselves.

Every remark, reply and message of the chat carries a uid from the moment it is written, the desk that wrote it and a
token of its own, and every copy keeps it. The numbers a reader refers to (`[58]` for a thread, `#150` for a message of
the chat) are the numbers of one desk, which numbers what it holds in its own sequence: on their way to another desk the
references a text makes are written by uid, and read back as that desk's own numbers where they arrive.

Each field of each item carries the moment it was last written, on a hybrid clock (see `Clock`), and two copies are
merged field by field, the later write winning. What is only ever added to is merged by adding: replies, the earlier
wordings of an edited text, the replies deleted. A deletion takes only what the deleting side had seen: a reply it
never saw brings the thread back.
"""

import base64
import hashlib
import json
import os
import pathlib
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time

# What a desk keeps to itself: its own numbering, its own news cursor, its grouping of what was submitted together, the
# name it files a review under (a host reads a local branch under a ref of its own), and the clocks, which travel beside
# the fields rather than as one of them.
LOCAL = frozenset(("seq", "batch", "event", "eventBy", "clock", "id", "thread", "on", "review", "branch"))
# What is merged by adding rather than by the later write: the replies, the earlier wordings of a text, and the replies
# and messages deleted.
GROWN = frozenset(("replies", "edits", "gone"))
# What an item is born with and never changes.
BORN = frozenset(("uid", "born"))
# What says where on GitHub a remark or a reply was posted. Two copies posted apart, while their desks could not reach
# each other, carry two different ids: both are kept, the earlier as the item's own and the later as a duplicate to
# take off the pull request (see `posted_twice`).
POSTED = ("prNode", "prComment", "prUrl", "prThread", "reviewUrl")

# Another thread of the review, named by its number in brackets, as the desk reads it (see `MENTION` in serve_diff) and
# a message of the chat named by its number (see the page's message links), and code, where neither is a reference.
MENTION = re.compile(r"(?<![\w\]])\[(\d+)\](?![(\[])")
MESSAGE = re.compile(r"(?<![\w&#])#(\d+)(?!\w)")
CODE = re.compile(r"(```[\s\S]*?(?:```|$)|`[^`\n]+`)")
# A reference on its way between two desks, or one that names something the desk holding it does not hold: a thread or
# a message kept on the desk that wrote it alone. Shown as written, since there is nothing here to link it to.
THREAD_TOKEN = re.compile(r"\[~([\w.-]+)\]")
MESSAGE_TOKEN = re.compile(r"#~([\w.-]+)")


def desk_id(home):
    """The id this desk writes its uids under, drawn once and kept beside its log."""
    kept = pathlib.Path(home) / "desk.id"
    if not kept.exists():
        kept.parent.mkdir(parents=True, exist_ok=True)
        kept.write_text(secrets.token_hex(4) + "\n")
    return kept.read_text().strip()


def desk_name():
    """What this desk is called where another desk says where something came from: the machine it runs on."""
    return socket.gethostname().split(".")[0]


# The digits a stamp opens with: thirteen of milliseconds, five of the counter (see `Clock`).
STAMP_DIGITS = 18


def new_uid(desk):
    return f"{desk}.{secrets.token_hex(5)}"


class Clock:
    """A hybrid logical clock: the wall clock in milliseconds, a counter for what is written within one millisecond,
    and the desk, which settles a tie.

    Read as a string whose order is the order of the writes, so two desks whose wall clocks disagree still agree on
    which of two writes came later: a desk that hears of a later moment than its own moves on to it (see `observe`).
    """

    def __init__(self, desk):
        self.desk = desk
        self.wall = 0
        self.count = 0
        self.lock = threading.Lock()

    def now(self):
        with self.lock:
            wall = int(time.time() * 1000)
            if wall > self.wall:
                self.wall, self.count = wall, 0
            else:
                self.count += 1
            return f"{self.wall:013d}{self.count:05d}.{self.desk}"

    def observe(self, stamp):
        """Move on to a moment another desk has written at, when it is later than any this one has."""
        if not stamp or len(stamp) < STAMP_DIGITS:
            return
        wall, count = int(stamp[:13]), int(stamp[13:STAMP_DIGITS])
        with self.lock:
            self.wall, self.count = max((wall, count), (self.wall, self.count))


def clock_of(item, key):
    """When a field of an item was last written: its own stamp, or when the item was written for one never changed."""
    return (item.get("clock") or {}).get(key) or item.get("born") or ""


def latest(item):
    """The last moment anything of an item was written at."""
    return max([item.get("born") or "", *(item.get("clock") or {}).values()])


def stamp(before, after, now):
    """Stamp every field of an item written since it read as `before`, and every reply added or gone.

    The one place clocks are set: a desk changes an item wherever it likes, and the change is read off the item as it
    is written to disk. A field taken away is stamped too, so its absence travels as a write of its own. A thread
    deleted keeps the uids of the replies it held when it went, which is what tells a reply written elsewhere since,
    that the deleting side never saw, from one it did.
    """
    clock = after.setdefault("clock", {})
    if after.get("state") == "deleted" and before.get("state") != "deleted":
        after["deletedSeen"] = [answer["uid"] for answer in after.get("replies") or () if answer.get("uid")]
    for key in (set(before) | set(after)) - LOCAL - GROWN - BORN:
        if before.get(key) != after.get(key) or (key in before) != (key in after):
            clock[key] = now
    if before.get("edits") != after.get("edits"):
        clock["edits"] = now
    held = {answer.get("uid"): answer for answer in before.get("replies") or ()}
    kept = set()
    for answer in after.get("replies") or ():
        uid = answer.get("uid")
        kept.add(uid)
        if uid in held:
            stamp(held[uid], answer, now)
        else:
            answer.setdefault("born", now)
    gone = [uid for uid in held if uid and uid not in kept]
    if gone:
        after.setdefault("gone", {}).update(dict.fromkeys(gone, now))


def stamp_all(before, after, now):
    """Stamp every item of a list written since it read as `before`, matched by uid: a new item is born now."""
    held = {item.get("uid"): item for item in before if item.get("uid")}
    for item in after:
        if item.get("uid") in held:
            stamp(held[item["uid"]], item, now)
        else:
            item.setdefault("born", now)
            for answer in item.get("replies") or ():
                answer.setdefault("born", now)


def merged(mine, theirs, now, *, revived_by=""):
    """One item as the two copies of it make it together, both in the form they travel in (see `outgoing`).

    Each field is the one written later, the replies and the earlier wordings are both sides' together, and a reply
    deleted on either side is gone unless it was written again after it went. A thread one side deleted without having
    seen a reply the other side holds comes back, open, saying so.
    """
    whole = {key: mine[key] for key in BORN if key in mine}
    clock = {}
    for key in (set(mine) | set(theirs)) - GROWN - BORN - {"clock"}:
        if key in POSTED:
            continue
        ours, other = clock_of(mine, key), clock_of(theirs, key)
        winner = theirs if other > ours else mine
        clock[key] = max(ours, other)
        if key in winner:
            whole[key] = winner[key]
    posted_together(whole, clock, mine, theirs)
    earlier = {(said.get("at"), said.get("text")): said for said in (*mine.get("edits", ()), *theirs.get("edits", ()))}
    if "edits" in mine or "edits" in theirs:
        whole["edits"] = [earlier[key] for key in sorted(earlier, key=lambda key: (key[0] or "", key[1] or ""))]
        clock["edits"] = max(clock_of(mine, "edits"), clock_of(theirs, "edits"))
    gone = {**mine.get("gone", {})}
    for uid, at in theirs.get("gone", {}).items():
        gone[uid] = max(at, gone.get(uid, ""))
    if "replies" in mine or "replies" in theirs:
        answers = {answer["uid"]: answer for answer in mine.get("replies", ())}
        for answer in theirs.get("replies", ()):
            held = answers.get(answer["uid"])
            answers[answer["uid"]] = answer if held is None else merged(held, answer, now)
        kept = []
        for uid, answer in answers.items():
            # Written again after it was deleted, on a side that had not heard of the deletion: kept, and no longer
            # deleted anywhere.
            if uid in gone and latest(answer) <= gone[uid]:
                continue
            gone.pop(uid, None)
            kept.append(answer)
        # Stable, so replies written before they carried a clock keep the order they were written in.
        whole["replies"] = sorted(kept, key=lambda answer: answer.get("born") or "")
    if gone:
        whole["gone"] = gone
    # Only what was written since the item was: a clock standing at its birth says nothing, and kept it would read as
    # a change the first time the item is merged.
    whole["clock"] = {key: at for key, at in clock.items() if at and at != whole.get("born")}
    unseen = set(answer["uid"] for answer in whole.get("replies", ())) - set(whole.get("deletedSeen") or ())
    if whole.get("state") == "deleted" and unseen:
        whole["state"] = "open"
        whole["revived"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "by": revived_by}
        whole["clock"]["state"] = whole["clock"]["revived"] = now
        whole.pop("deletedSeen", None)
    return whole


def posted_together(whole, clock, mine, theirs):
    """Write where on GitHub an item was posted, from what both copies say.

    Posted on one side alone, it is where that side posted it. Posted on both, apart, the earlier post is the item's own
    and the later one, by GitHub's own numbering, is a duplicate kept under `dupes` until it is taken off (see
    `posted_twice`). A duplicate already taken off stays out.
    """
    sides = [side for side in (mine, theirs) if side.get("prComment") or side.get("prNode")]
    dupes = {}
    for side in (mine, theirs):
        for dupe in side.get("dupes") or ():
            dupes[dupe.get("prNode")] = {**dupes.get(dupe.get("prNode"), {}), **dupe}
    cleared = {*mine.get("dupesCleared", ()), *theirs.get("dupesCleared", ())}
    if sides:
        sides.sort(key=lambda side: (side.get("prComment") is None, side.get("prComment") or 0))
        first = sides[0]
        for key in POSTED:
            if key in first:
                whole[key] = first[key]
                clock[key] = max(clock_of(mine, key), clock_of(theirs, key))
        for side in sides[1:]:
            if side.get("prNode") != first.get("prNode"):
                dupe = {key: side[key] for key in POSTED if key in side}
                dupes[dupe.get("prNode")] = {**dupes.get(dupe.get("prNode"), {}), **dupe}
    else:
        # Posted nowhere yet: where a thread stands on the pull request is any other field, the later write winning.
        for key in POSTED:
            ours, other = clock_of(mine, key), clock_of(theirs, key)
            winner = theirs if other > ours else mine
            if key in winner:
                whole[key] = winner[key]
                clock[key] = max(ours, other)
    whole.pop("dupes", None)
    whole.pop("dupesCleared", None)
    kept = [dupe for node, dupe in dupes.items() if node not in cleared and node != whole.get("prNode")]
    if kept:
        whole["dupes"] = kept
    if cleared:
        whole["dupesCleared"] = sorted(cleared)


def merged_all(mine, theirs, now, *, revived_by=""):
    """Every item of two copies of a list, merged by uid (see `merged`), in the order they were written.

    An item brought back from the pull request by one desk under its GitHub id, and written on the other desk under
    its own uid before being posted, is one item: the desk's uid stands and the copy under the GitHub id goes.
    """
    items = {item["uid"]: item for item in mine}
    for item in theirs:
        held = items.get(item["uid"])
        items[item["uid"]] = item if held is None else merged(held, item, now, revived_by=revived_by)
    items = folded(items)
    for item in items.values():
        if item.get("replies"):
            item["replies"] = list(folded({answer["uid"]: answer for answer in item["replies"]}).values())
    return sorted(items.values(), key=lambda item: item.get("born") or "")


def folded(items):
    """Items keyed by uid, each one brought back from the pull request folded into the item it is a copy of."""
    by_node = {item["prNode"]: uid for uid, item in items.items() if item.get("prNode") and not uid.startswith("gh.")}
    for uid in [uid for uid in items if uid.startswith("gh.")]:
        owner = by_node.get(uid[3:])
        if owner is not None:
            brought = items.pop(uid)
            # Whatever was said under the copy brought back stays said, under the item it was a copy of.
            held = {answer["uid"] for answer in items[owner].get("replies") or ()}
            extra = [answer for answer in brought.get("replies") or () if answer["uid"] not in held]
            if extra:
                items[owner]["replies"] = sorted(
                    [*items[owner].get("replies", ()), *extra], key=lambda answer: answer.get("born") or ""
                )
    return items


def references(text, threads, messages):
    """A text with the threads and the messages it names by number written as the other mapping says.

    `threads` and `messages` map what is written to what it becomes: a number to a uid on the way out, a uid to a
    number on the way in. A name the mapping does not hold is left as it is, so a reference to something the
    receiving desk does not hold stays the token it travelled as.
    """
    if not text:
        return text
    pieces = CODE.split(text)
    for index in range(0, len(pieces), 2):
        prose = pieces[index]
        prose = MENTION.sub(lambda found: f"[~{threads[found[1]]}]" if found[1] in threads else found[0], prose)
        prose = MESSAGE.sub(lambda found: f"#~{messages[found[1]]}" if found[1] in messages else found[0], prose)
        prose = THREAD_TOKEN.sub(lambda found: f"[{threads[found[1]]}]" if found[1] in threads else found[0], prose)
        prose = MESSAGE_TOKEN.sub(lambda found: f"#{messages[found[1]]}" if found[1] in messages else found[0], prose)
        pieces[index] = prose
    return "".join(pieces)


def worded(item, threads, messages):
    """An item, with its words and the earlier wordings, references included, written as the mapping says."""
    copy = dict(item)
    if copy.get("text"):
        copy["text"] = references(copy["text"], threads, messages)
    if copy.get("edits"):
        copy["edits"] = [{**said, "text": references(said.get("text"), threads, messages)} for said in copy["edits"]]
    for key in ("xrefs",):
        if copy.get(key):
            copy[key] = {threads.get(name, name): link for name, link in copy[key].items()}
    return copy


def outgoing_row(row, threads, messages):
    """One thread as it travels: its fields, without what this desk keeps to itself, references and the reply each
    answer hangs on named by uid."""
    copy = worded({key: value for key, value in row.items() if key not in LOCAL}, threads, messages)
    copy["clock"] = dict(row.get("clock") or {})
    replies = row.get("replies") or []
    copy["replies"] = []
    for answer in replies:
        said = worded({key: value for key, value in answer.items() if key not in LOCAL}, threads, messages)
        said["clock"] = dict(answer.get("clock") or {})
        on = answer.get("on")
        if isinstance(on, int) and 0 <= on < len(replies):
            said["onUid"] = replies[on]["uid"]
        copy["replies"].append(said)
    return copy


def incoming_row(copy, threads, messages):
    """One thread as it arrived, as this desk holds it: references read back as its own numbers, and each answer
    hanging on the reply its uid names, by place."""
    row = worded(copy, threads, messages)
    replies = []
    for said in row.get("replies") or ():
        answer = worded(said, threads, messages)
        replies.append(answer)
    places = {answer["uid"]: index for index, answer in enumerate(replies)}
    for answer in replies:
        on = answer.pop("onUid", None)
        answer.pop("on", None)
        if on in places:
            answer["on"] = places[on]
    row["replies"] = replies
    return row


def outgoing_message(message, threads, messages, uids):
    """One message of the chat as it travels: its thread and the message it answers named by uid."""
    copy = worded({key: value for key, value in message.items() if key not in LOCAL}, threads, messages)
    copy["clock"] = dict(message.get("clock") or {})
    copy["threadUid"] = uids.get(message.get("thread"))
    if message.get("on") is not None:
        copy["onUid"] = uids.get(message["on"])
    # A report is a file on the desk that pinned it, which no other desk can open: what travels is that it was pinned.
    if copy.get("report", {}).get("key"):
        named = pathlib.PurePosixPath(copy["report"]["source"]).name
        copy["report"] = {"title": f"{named} (on {desk_name()})", "elsewhere": True}
    return copy


def incoming_message(copy, threads, messages, ids):
    """One message of the chat as it arrived, as this desk holds it: its thread and the message it answers by this
    desk's own numbers, which `ids` gives for each uid."""
    message = worded(copy, threads, messages)
    thread, on = message.pop("threadUid", None), message.pop("onUid", None)
    message["thread"] = ids.get(thread)
    message.pop("on", None)
    if on in ids:
        message["on"] = ids[on]
    return message


def digest(items):
    """One string standing for what a list of items says, in the form they travel in, whatever order it is held in."""
    said = json.dumps(sorted(items, key=lambda item: item.get("uid") or ""), sort_keys=True)
    return hashlib.sha1(said.encode()).hexdigest()[:16]


def git(root, *words, env=None, data=None):
    done = subprocess.run(
        ["git", "-C", str(root), *words],
        capture_output=True,
        input=data,
        env={**os.environ, **(env or {})},
        timeout=600,
        check=False,
    )
    if done.returncode != 0:
        said = (done.stderr or done.stdout).decode(errors="replace").strip()
        raise RuntimeError(f"git {words[0]}: {said[:300]}")
    return done.stdout.decode(errors="replace").strip()


def snapshot(root, ref):
    """The commit a host is to read a local review from: the ref itself, or, for the branch checked out with work on
    disk, a commit on top of it holding that work, made without touching the index or the working tree.

    The work is what the desk shows of it, the changes to tracked files (see `gen_diff_data.collect`).
    """
    head = git(root, "rev-parse", ref)
    current = git(root, "rev-parse", "--abbrev-ref", "HEAD")
    if current != ref or not git(root, "status", "--porcelain", "--untracked-files=no"):
        return head
    with tempfile.TemporaryDirectory() as scratch:
        index = {"GIT_INDEX_FILE": str(pathlib.Path(scratch) / "index")}
        git(root, "read-tree", "HEAD", env=index)
        git(root, "add", "--update", ".", env=index)
        tree = git(root, "write-tree", env=index)
    return git(root, "commit-tree", tree, "-p", head, "-m", "Work on disk, not committed yet")


def bundled(root, tip, held):
    """The commits from what the host holds up to `tip`, as a git bundle, base64 encoded to travel in JSON.

    `held` is a commit the host holds, below which nothing is sent, or None to send the whole history of the tip.
    """
    outgoing = "refs/diffdesk/outgoing"
    git(root, "update-ref", outgoing, tip)
    with tempfile.TemporaryDirectory() as scratch:
        file = pathlib.Path(scratch) / "review.bundle"
        git(root, "bundle", "create", str(file), outgoing, *([f"^{held}"] if held and held != tip else []))
        return base64.b64encode(file.read_bytes()).decode()


def unbundled(root, data, ref):
    """Take in a bundle sent by `bundled`, its tip written under `ref`, and answer with that tip."""
    with tempfile.TemporaryDirectory() as scratch:
        file = pathlib.Path(scratch) / "review.bundle"
        file.write_bytes(base64.b64decode(data))
        git(root, "fetch", "--quiet", "--force", str(file), f"refs/diffdesk/outgoing:{ref}")
    return git(root, "rev-parse", ref)


def holds(root, commit):
    """Whether a repository holds a commit."""
    try:
        git(root, "cat-file", "-e", f"{commit}^{{commit}}")
    except RuntimeError:
        return False
    return True
