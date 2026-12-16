"""Serve the diff desk locally: rescan any repository, record every comment, and hand them to agents in order.

Endpoints, all on 127.0.0.1 so nothing is exposed off the machine:
  GET  /                      the page
  GET  /data                  the payload the page renders
  GET  /refs?dir=&base=       branches ahead of a base, for the source picker
  GET  /state                 what the served diffs are built from, so a page can tell the branch has moved on,
                              and the source they came from, so an agent can tell whose review it is holding
  POST /scan                  {dir, base, refs} - regenerate the payload and return it
  GET  /reviewed              which files have been read, so a tick outlives the browser it was made in
  POST /reviewed              {marks, drop} - tick files at the digest they were read at, or untick them
  GET  /comments?since=N      every recorded comment past the cursor, each with its seq and batch
  GET  /serving             which run of the desk is answering, so a watch armed against an older one stops
  GET  /comments?event=N      every comment touched past that event, which is how an agent hears about replies
  GET  /news?since=N&branch=&wait=S
                              what someone other than the agent asking said past that event, held open until there is
                              some or the wait is over, on the reviews named (every one when none is)
  GET  /heard?branch=         where the agent asking last stopped watching those reviews, and whether the desk has
                              restarted since
  GET  /watching              the agents watching the desk right now
  GET  /unfurl?url=           what a link of the chat is shown as: a pull request, an issue or a commit as GitHub
                              names it, a page by the title, words and image it gives of itself
  GET  /file?path=            a file on disk named by its path: shown where a browser shows its kind (an image, a
                              video, a PDF), saved otherwise
  POST /open                  {path} - open a file on disk with the application this machine opens it with, or show it
                              in its folder where opening it would run it, for a page on this machine alone
  GET  /chat                  every message of the chat, threads and all
  POST /chat/edit             {id, text} - reword a message of the chat, by whoever said it or the reader, keeping what
                              it said before
  POST /chat/drop             {id} - delete a message of the chat, by whoever said it or the reader: gone, or a line
                              saying so
                              where answers stand under it
  GET  /chat/export?thread=N  one thread of the chat as plain text, to be kept or read back
  POST /chat                  {thread, title, text, images, on, report} - say something in a thread, answering the
                              message numbered `on` of that thread where it names one, or open a thread with a title;
                              `report` (an absolute path on disk or a web address) pins a report under the thread
  POST /chat/pin              {id, pinned} - pin a message of the chat over its thread, or take the pin off
  GET  /report/<key>/<file>   the files of a report pinned in the chat, read from the folder it stands in
  POST /comments              {comments: [...], github: bool} - a batch as submitted, or a bare list of comments
  POST /bind                  {seq: [...], github} - mark comments as bound for the pull request, or keep them local
  POST /edit                  {seq, text, reply} - rewrite a comment, or the reply at that place in its thread,
                              keeping what it said before
  POST /reply                 {seq, text} - add a reply to a comment, from the reader or from an agent
  POST /resolve               {seq: [...], answer, resolved} - close comments, or reopen them
  POST /drop                  {seq, reply, repo, pr} - delete a comment, or only its last reply, here and there
  POST /react                 {seq, reply, content, on, at_once, repo, pr} - add or take back an emoji reaction
                              on a remark or a reply: on the pull request at once when it holds that comment, or
                              else owed to the thread's next send
  POST /publish               {repo, pr, summary, seq, resolved} - send those threads whole: the remark if it is not
                              there yet, the replies the pull request does not hold, and the resolution of one closed
                              here. Naming none of them carries on with what a send already failed at, and never sends
                              what was only bound, so nothing first reaches a pull request unasked
  POST /sync                  {repo, pr} - bring back what the pull request holds: replies, what it says is resolved,
                              and the comments written there that this desk has none of
  POST /media?name=           the bytes of one image or video a comment or a message of the chat is to carry, kept
                              beside the log
  GET  /media/<file>          one file kept that way, which is what the page shows a comment carrying
  GET  /semantic?dir=&oldrev=&rev=&path=...
                              the Python files named, old and new, lined up by statement for the semantic view

Every request that writes to the log says who is making it, and the desk records that author rather than anything the
request body claims. The reader is the page: serving it hands the browser a cookie holding a key kept in the desk's
home, scoped to this port, which every request of the page then carries. An agent names itself in an `X-Desk-Agent`
header and is recorded as `agent:<name>`. Every agent stands where every other does, and the reader's word is the only
one told apart. A request naming nobody is refused. Everything on the machine can read the desk's home, so the key
keeps a request from being recorded as the reader's by mistake, which is all a desk on 127.0.0.1 can promise.

The chat is where the reader and the agents talk outside any line of the diff: threads by topic, each opened with a
title, written in the same markdown as comments, naming a thread of the review as `[N]` and a line as `path:line` in
backticks. It shares the log's event cursor, so a watch hears it as it hears the comments. A message wakes an agent when
it opens a thread, when the agent has already spoken in its thread, or when it names the agent as `@name`: several
agents share a desk, and a conversation between two of them is nobody else's to be woken by.

Deleting is the one thing that does discard: a dropped comment leaves the page and every exchange with the pull
request, and a dropped reply is gone from the thread. What was posted is deleted on the pull request first, so a
deletion that could not be made there leaves both copies as they were rather than hiding a remark that is still on it.

Nothing leaves this desk on its own. A sync listens: it brings back the replies a thread holds, takes the pull
request's word on what is resolved, and records the comments written there. What this desk holds goes out one thread at
a time, when the reader sends it, and carries the thread as it reads at that moment - a reply written afterwards waits
for them to send it again.

A comment is a thread: a remark plus replies from anyone, each stamped with who wrote it and whether the pull
request holds it - `none` while it is only here, `posted` once it is there, `failed` when a send did not land, with its
reason. The remark is the reviewer's own unless a sync brought it in from the pull request, in which case it carries the
author who wrote it there and stays their word: this desk answers and resolves it, and leaves its wording and its
existence to them. A reply
leaves the thread open; only resolving closes it, either side may do so, and a resolved thread keeps its text and every
reply - closing it hides nothing and deletes nothing. Rewriting a comment, or any reply written here, keeps every
earlier wording under `edits`, and one already posted is flagged as having moved on from what the pull request holds
rather than silently disagreeing with it. A reply brought back from the pull request is left as its author wrote it.

Closing a comment here closes nothing there. Sending the thread does, and where that stands is tracked apart under
`prResolve` - `done` once GitHub confirms it, `failed` when the attempt did not happen, with its reason. A thread closed
here whose thread is still open there says so rather than reading as resolved everywhere, and a sync that finds it open
there corrects a claim this desk could no longer stand behind.

A comment carries files as well as words: an image or a video pasted, dropped or picked into any box a reviewer writes
in. Nine types, which is what GitHub's upload takes from a token - a browser's comment box takes more by uploading
through a session, and a file this desk could not send is one the pull request could never hold. The bytes are kept
beside the log, one file named by the digest of what it holds, and the comment keeps that name rather than the bytes,
since the page reads the whole log on every poll. A comment kept local keeps its files here exactly as its text stays
here. One going out is uploaded to GitHub's asset store first, and
the body posted is what was written with a link to each file under it - so a screenshot says the same thing on the pull
request as it does on this desk. What GitHub gives for a file is kept on the comment, so a send that failed, and the
send after it, carry the file GitHub already holds rather than another copy of it, and every body compared against the
pull request - a thread not yet known by its id, a reply told from one already there - is compared as it was posted.

A comment also carries where it stands with the pull request, apart from whether it is resolved: `none` when it was
never meant to go there, `pending` while it still owes a post, `failed` after an attempt worth trying again, `refused`
when GitHub rejected the comment itself and retrying cannot help, `posted` once it landed. A failure and a refusal both
keep their reason. The log on disk is written before GitHub is contacted, so a post that does not land loses nothing.
"""

import contextlib
import hashlib
import hmac
import html
import http.cookies
import json
import mimetypes
import os
import pathlib
import re
import secrets
import select
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import gen_diff_data
import peer
import semantic


class Source(NamedTuple):
    """Where the served diffs come from: the repository, what they are taken against, and which refs are shown."""

    root: str
    base: str
    refs: list


class Serving:
    """What is being served, so a page load can collect it again and a page can be told it has moved on.

    Named at startup and renamed by every scan, since a scan is how the reader chooses what to review.

    Who started it is kept beside what it holds, so an agent on its way out can stop the desk it opened and leave
    one opened by another agent running, with the reviews that agent is still reading.
    """

    source = None
    started_by = None
    server = None
    # Whether this desk is a host, serving the reviews other desks attach to it and nothing else (see `desk.py host`).
    is_host = False
    # What GitHub adds to the served payload, stamped (see gen_diff_data.decorate), so a page can tell it has changed.
    decor = None


HERE = pathlib.Path(__file__).parent
HOME = gen_diff_data.home()
PAGE = HOME / "diff_desk.html"
TEMPLATE = HERE / "diff_desk_template.html"
VENDOR = (HERE / "vendor").resolve()
DATA = HOME / "diff_data.json"
NOTES = HOME / "comments.jsonl"
TICKS = HOME / "reviewed.json"
HEARD = HOME / "heard.json"
CHAT = HOME / "chat.jsonl"
PULLS = HOME / "pulls.json"
MEDIA = HOME / "media"
# The reviews this desk holds with a desk on another machine, a host, by the name it files each under, and the reviews
# other desks hold with this one, by the name this desk files each under (see `peer`).
PEERS = HOME / "peers.json"
ATTACHED = HOME / "attached.json"
# The key a desk attaching a review to this one proves it was given the right to, printed by `desk.py host`.
PEER_KEY = HOME / "peer.key"
# When each file of a review was ticked or unticked, so two desks agree on which came last.
TICK_CLOCKS = HOME / "reviewed.clock.json"
DESK_ID = peer.desk_id(HOME)
CLOCK = peer.Clock(DESK_ID)
# How often a review held with a host is brought up to date with it while nothing is written on either side, and how
# long a host that did not answer is left alone before it is asked again, in seconds.
PEER_EVERY = float(os.environ.get("DIFF_DESK_PEER_EVERY", "10"))
PEER_RESTING = float(os.environ.get("DIFF_DESK_PEER_RESTING", "30"))
PORT = int(os.environ.get("DIFF_DESK_PORT", "8787"))
# Every desk running on this machine keeps a record here, wherever it keeps its own files, which is what the home page
# lists (see `home_main`). `DIFF_DESK_DESKS` names another place, as a test does.
DESKS = pathlib.Path(os.environ.get("DIFF_DESK_DESKS", pathlib.Path.home() / ".claude" / "diff-desk" / "desks"))
# The port of the home page, one for the machine, and how long it stays once no desk is left running, in seconds.
HOME_PORT = int(os.environ.get("DIFF_DESK_HOME_PORT", "8786"))
HOME_LINGER = 10
HOME_PAGE = HERE / "home_template.html"
HOME_ICON = HERE / "home_icon.png"
# Where the reader's key is kept: across restarts, since a page outlives the desk that served it and is still the
# reader's when the desk comes back. The cookie carrying it is named after the port, as a browser keeps one cookie per
# host whatever its port, and two desks would otherwise each refuse the page of the other.
READER_KEY = HOME / "reader.key"
READER_COOKIE = f"diff_desk_reader_{PORT}"
AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")
# The requests that write to the log, each recorded under its author.
AUTHORED = (
    "/comments",
    "/bind",
    "/edit",
    "/reply",
    "/resolve",
    "/drop",
    "/react",
    "/forget",
    "/publish",
    "/sync",
    "/chat",
    "/chat/edit",
    "/chat/drop",
    "/chat/pin",
    "/chat/react",
)
# Who an author recorded in the log can be, apart from an agent and the pull request's own authors: the reader, the
# pull request as a whole for what a sync brings in, and the desk itself for its own bookkeeping, which wakes nobody.
READER, GITHUB, DESK = "you", "github", "desk"
# How long an agent between two of its waits still counts as watching: the gap between a wait answered and the next
# one asked for.
WATCH_GAP = 5.0
# The longest a request waiting for news is held, which keeps it well inside the timeout of whoever is asking.
WAIT_LONGEST = 25.0

# What GitHub's upload takes, and the type it is told for each: a file of any other kind is refused as it is offered
# rather than at the send, where the comment written around it would be what failed. The endpoint answers every type
# outside this list with `content_type is not included in the list of allowed content types`, whatever a browser's own
# comment box accepts.
ATTACHABLE = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
}
# What a browser shows inline of a file on disk a message names: anything else is saved.
SHOWABLE = {**ATTACHABLE, ".pdf": "application/pdf"}
# Files on disk whose own words make the card a message shows for them (see `disk_card`), how much of each is read for
# it, and how many of its words the card holds.
WORDED = {".md", ".markdown", ".txt", ".html", ".htm"}
# Files on disk whose first lines make their card, read as they are written: code, logs, data and configuration.
LINED = {
    *(".py", ".log", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".csv", ".tsv", ".sh", ".cfg", ".ini", ".rst"),
    *(".js", ".ts", ".c", ".cc", ".cpp", ".h", ".hpp", ".cu", ".rs", ".go", ".sql", ".xml"),
}
LINES_SHOWN = 8
WORDS_READ = 65536
WORDS_SHOWN = 300
# What opens a file on this machine with the application it opens that kind with, `DIFF_DESK_OPENER` naming another.
OPENER = shlex.split(os.environ.get("DIFF_DESK_OPENER", "open" if sys.platform == "darwin" else "xdg-open"))
# How long the opener is given to say it found no application for a file, in seconds.
OPEN_WAIT = 5
# Kinds a machine runs rather than shows when it opens them: one of these named in a message is shown in its folder
# instead, so a message cannot run anything with a click.
RUNNABLE = {
    ".app",
    ".applescript",
    ".bash",
    ".bat",
    ".cmd",
    ".command",
    ".csh",
    ".desktop",
    ".dmg",
    ".exe",
    ".fish",
    ".jar",
    ".js",
    ".ksh",
    ".mpkg",
    ".pkg",
    ".pl",
    ".prefpane",
    ".ps1",
    ".py",
    ".pyw",
    ".rb",
    ".scpt",
    ".sh",
    ".terminal",
    ".tool",
    ".url",
    ".webloc",
    ".workflow",
    ".zsh",
}
# A pull request, an issue or a commit on GitHub, which `gh` names better than its page does to a stranger.
GITHUB_LINK = re.compile(r"https://github\.com/([\w.-]+)/([\w.-]+)/(pull|issues|commit)/(\w+)")
# What `gh` is asked to say of a commit, and of an issue or a pull request (an issue to the API, merged or not).
COMMIT_SAYS = '{title: (.commit.message | split("\\n")[0]), who: (.author.login // .commit.author.name)}'
ISSUE_SAYS = "{title, state, who: .user.login, merged: .pull_request.merged_at}"
# How much of a page is read for what it says of itself, and how long it is waited for: its head is all that is wanted.
PAGE_READ = 512 * 1024
PAGE_WAIT = 5.0
# What a page of a report pinned in the chat is given first (see '_report'): its pictures fit the width it is read at,
# and a link to another site opens in a tab of its own. Followed inside the chat's viewer, a site that refuses to be
# shown in a frame, as GitHub does, left the viewer blank. A link within the report stays in the viewer.
REPORT_FIT = (
    b"<style>img, video, canvas, svg { max-width: 100%; height: auto; }</style>\n"
    b"<script>addEventListener('click', (event) => {"
    b" const link = event.target.closest && event.target.closest('a[href]');"
    b" if (link && link.origin !== location.origin && !link.target) { link.target = '_blank'; link.rel = 'noopener'; }"
    b" }, true);</script>\n"
)
# A paper named by its DOI, at doi.org or in the address of its publisher's page, which most publishers refuse to show a
# program: the resolver says what it is, asked for its citation rather than its page.
DOI_RESOLVER = os.environ.get("DIFF_DESK_DOI_RESOLVER", "https://doi.org")
DOI = re.compile(r"\b(10\.\d{4,9}/[^\s?#]+)")
# The authors a paper's card names before saying there are more.
CITED_AUTHORS = 3
# The most GitHub takes of each kind. What it takes of a video is the account's own allowance, which cannot be known
# before asking, so this is the generous bound and GitHub refuses the rest.
CAPS = {"image": 10 * 1024 * 1024, "video": 100 * 1024 * 1024}
# Where GitHub keeps what a comment carries, whichever kind of comment carries it: a review comment has no upload of
# its own, so this one is asked for every attachment that goes out. It is told the repository to file the asset under,
# and answers a URL for it.
ASSETS = "https://uploads.github.com/user-attachments/assets"

# Another thread of the review, named by its number in brackets, as the page reads it (see `MENTION` in the page): never
# the text of a link, and never inside code, which `CODE` splits out of what is said.
MENTION = re.compile(r"(?<![\w\]])\[(\d+)\](?![(\[])")
CODE = re.compile(r"(```[\s\S]*?(?:```|$)|`[^`\n]+`)")


def read_notes():
    """Every recorded comment, numbered: a row written before the cursor existed is numbered by its position."""
    if not NOTES.exists():
        return []
    rows = [json.loads(line) for line in NOTES.read_text().splitlines() if line.strip()]
    for index, row in enumerate(rows, start=1):
        row.setdefault("seq", index)
        row.setdefault("batch", 0)
        row.setdefault("state", "open")
        row.setdefault("github", "none")
        row.setdefault("replies", [])
        row.setdefault("edits", [])
        row.setdefault("prResolve", "none")
        if row.get("endLine") and row.get("line") and row["endLine"] < row["line"]:
            row["line"], row["endLine"] = row["endLine"], row["line"]
        # A row written before the cursor existed is as old as its position says.
        row.setdefault("event", row["seq"])
        row.setdefault("eventBy", READER)
        # Written when the desk knew one agent and called it the session: every one of those was a Claude session.
        if row.get("who") == "session":
            row["who"] = "agent:claude"
        if row["eventBy"] == "session":
            row["eventBy"] = DESK
        for answer in row["replies"]:
            if answer.get("who") == "session":
                answer["who"] = "agent:claude"
            # A reply written before it had a standing of its own: one already on the pull request stands as posted, and
            # one written here stands local, which is what it would have been given had it been written now. One brought
            # back before it was stamped says where it is in its standing, so the words that stood for a time go.
            already = answer.pop("posted", False) or answer["at"] == "on the PR"
            answer.setdefault("github", "posted" if already else "none")
            if answer["at"] == "on the PR":
                answer["at"] = ""
    return identified(rows)


def identified(rows):
    """Every remark and reply carrying its uid (see `peer`), the ones written before uids existed given one now.

    Derived from what never changes about an item, so it reads the same until it is written down: a remark by its
    number, a reply by its author, when it was said and its first wording, and anything brought back from the pull
    request by the id GitHub gave it, which is the same on every desk that brought it back.
    """
    for row in rows:
        if not row.get("uid"):
            foreign = row.get("prNode") and not written_here(row.get("who"))
            row["uid"] = f"gh.{row['prNode']}" if foreign else f"{DESK_ID}.s{row['seq']}"
        counted = {}
        for answer in row.get("replies") or ():
            if answer.get("uid"):
                continue
            if answer.get("prNode") and not written_here(answer.get("who")):
                answer["uid"] = f"gh.{answer['prNode']}"
                continue
            first = (answer.get("edits") or [answer])[0].get("text")
            key = hashlib.sha1(json.dumps([answer.get("who"), answer.get("at"), first]).encode()).hexdigest()[:10]
            counted[key] = counted.get(key, 0) + 1
            answer["uid"] = f"{row['uid']}.{key}" + (f"-{counted[key]}" if counted[key] > 1 else "")
    return rows


def written_here(who):
    """Whether words are this desk's own, the reader's or an agent's, which it may reword, delete and send."""
    return who in (None, READER) or who.startswith("agent:")


def reader_key():
    """The key a page proves it is the reader's with, made the first time it is asked for."""
    if not READER_KEY.exists():
        gen_diff_data.write_whole(READER_KEY, secrets.token_urlsafe(32))
    return READER_KEY.read_text().strip()


def attached(name, raw):
    """Keep one file a comment or a message of the chat is to carry beside the log, and say what it is called there, or
    why it was refused.

    Named by the digest of what it holds, so the same screenshot pasted into two comments is one file and a name the
    reviewer never chose cannot land on another's. Both carry what GitHub's upload takes, images and videos: a file of
    any other kind is named by its path in what is written, which the page opens where it is read (see '/file').
    """
    suffix = pathlib.Path(name).suffix.lower()
    kind = ATTACHABLE.get(suffix)
    if kind is None:
        offered = suffix or "a file with no extension"
        taken = " ".join(sorted(ATTACHABLE))
        return None, f"GitHub's upload takes none of {offered}, whatever a browser's comment box takes: {taken}"
    if not raw:
        return None, f"{name} holds nothing"
    cap = CAPS["video" if kind.startswith("video/") else "image"]
    if len(raw) > cap:
        return None, f"{name} is {len(raw) // (1024 * 1024)}MB, and GitHub takes {cap // (1024 * 1024)}MB of that kind"
    file = hashlib.sha256(raw).hexdigest()[:16] + suffix
    MEDIA.mkdir(parents=True, exist_ok=True)
    gen_diff_data.write_whole(MEDIA / file, raw)
    # The words that stand in for an image are its own name, as the web uploader has them: the extension goes and the
    # dots left in what remains read as spaces.
    return {"file": file, "name": name, "kind": kind, "alt": pathlib.Path(name).stem.replace(".", " ")}, ""


def carried(order):
    """The files a request says its words carry, each a copy of its own so no two comments hold the same one."""
    return [dict(image) for image in order.get("images") or ()]


def spoken_as(item):
    """One remark or reply as the pull request holds it: what was written, and under it a link to each file it carries.

    Every body sent and every body compared is read through here, so a comment carrying a screenshot travels by what
    was posted for it rather than by its words alone. A file GitHub has no copy of is left out, a link to it standing
    for nothing. A thread named by its number goes out as a link to that thread on GitHub reading "this thread", since
    the number means nothing there, wherever `linked_up` found one for it.
    """
    xrefs = item.get("xrefs") or {}
    pieces = CODE.split(item.get("text") or "")
    pieces[::2] = [
        MENTION.sub(lambda named: f"[this thread]({xrefs[named[1]]})" if named[1] in xrefs else named[0], prose)
        for prose in pieces[::2]
    ]
    links = [
        # A video has no markdown of its own: GitHub plays a bare URL that is a paragraph in itself.
        image["url"] if image["kind"].startswith("video/") else f"![{image['alt']}]({image['url']})"
        for image in item.get("images") or ()
        if image.get("url")
    ]
    return "\n\n".join([said for said in ("".join(pieces), *links) if said])


def wordings(item):
    """Every body one remark or reply may stand under on the pull request: what it says now, and each wording it was
    edited from.

    The copy there keeps the wording it was sent with until the reader sends the thread again. Matching on the current
    wording alone would read that copy as somebody else's word, brought back beside the reworded one.
    """
    return {spoken_as(item)} | {spoken_as(earlier) for earlier in item.get("edits") or ()}


THREADS = """
query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefName
      reviewThreads(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          path
          line
          startLine
          originalLine
          originalStartLine
          diffSide
          comments(first: 50) { nodes { id databaseId url body path state createdAt author { login } ...Reacted } }
        }
      }
    }
  }
}
"""

# The reactions of one comment, by emoji: how many, and whether the reader is among them. The reactors are not named,
# since a page of them under every comment of a pull request costs fifty times what the rest of the query does, and the
# page syncs every few seconds.
REACTED = """
fragment Reacted on Reactable {
  reactionGroups { content viewerHasReacted reactors { totalCount } }
}
"""

THREADS += REACTED

# What GitHub calls each emoji a comment can carry, which is the whole of what it lets anyone react with.
REACTIONS = ("THUMBS_UP", "THUMBS_DOWN", "LAUGH", "HOORAY", "CONFUSED", "HEART", "ROCKET", "EYES")

RESOLVE = "mutation($thread: ID!) { resolveReviewThread(input: {threadId: $thread}) { thread { isResolved } } }"

# A comment whose thread is nowhere on the pull request, which is the one failure decided without asking GitHub.
NOWHERE = "its thread could not be found on the pull request"
# A reply GitHub holds in a review it never submitted, which it shows to its author and to nobody else.
PENDING = "GitHub holds it in a pending review, shown to its author alone"


class Owing(NamedTuple):
    """One thing a pull request is owed: a reply to add to a review thread, or that thread resolved.

    A reply carries the text and the comment that opened the thread, which is what a reply sent on its own is posted
    against; a resolution carries neither.
    """

    thread: str
    comment: int
    body: str


def review_threads(repo, number):
    """Every review thread of a pull request and the ref it is opened on, or nothing and why it could not be read.

    Read page after page: GitHub answers a hundred threads at a time, and a thread left unread is one a send cannot find
    and a sync takes for never written.
    """
    owner, _, name = repo.partition("/")
    variables = ["-F", f"owner={owner}", "-F", f"name={name}", "-F", f"number={number}"]
    query = ["api", "graphql", "--paginate", "--slurp", "-f", f"query={THREADS}", *variables]
    done = gen_diff_data.gh(*query, repeatable=True)
    if done.returncode != 0:
        return None, gen_diff_data.failure_of(done)[:300]
    try:
        pulls = [page["data"]["repository"]["pullRequest"] for page in json.loads(done.stdout)]
        threads = [thread for pull in pulls for thread in pull["reviewThreads"]["nodes"]]
        return Reviewed(threads, pulls[0].get("headRefName") or f"#{number}"), ""
    except (IndexError, KeyError, TypeError, json.JSONDecodeError) as error:
        return None, f"the pull request's threads could not be read: {type(error).__name__}"


def reactions_of(node):
    """The reactions one comment of the pull request carries, by emoji: how many, and the reader when they are among
    them, which is all a sync asks GitHub to name."""
    held = {}
    for group in node.get("reactionGroups") or ():
        count = (group.get("reactors") or {}).get("totalCount")
        if count:
            held[group["content"]] = {"count": count, "by": ["you"] if group.get("viewerHasReacted") else []}
    return held


def merged_reactions(there, owed):
    """What the pull request says a comment carries, with the reader's reactions it is still owed laid over it."""
    held = {content: {"count": group["count"], "by": list(group["by"])} for content, group in there.items()}
    for content, on in owed.items():
        group = held.setdefault(content, {"count": 0, "by": []})
        if on and "you" not in group["by"]:
            group["by"].insert(0, "you")
            group["count"] += 1
        elif not on and "you" in group["by"]:
            group["by"].remove("you")
            group["count"] -= 1
    return {content: group for content, group in held.items() if group["count"]}


def reactions_owed(row):
    """Each remark or reply of a thread that holds reactions the pull request is owed, by its place: None for the
    remark, else the reply's index. A whisper never leaves this desk, and neither do its reactions."""
    items = [(None, row), *enumerate(row.get("replies") or [])]
    return [(index, item) for index, item in items if item.get("reactOwed") and not item.get("whisper")]


def known_by(node):
    """What one comment of the pull request is known by from then on: its node, which a reaction is sent against, where
    it is read, which a thread naming it links to, and the reactions it carries, the pull request's word on them being
    the one everyone reads.

    A comment GitHub answered for without any of them is left as this desk holds it.
    """
    known = {"prNode": node["id"]} if node.get("id") else {}
    if node.get("url"):
        known["prUrl"] = node["url"]
    if "reactionGroups" in node:
        known["reactions"] = reactions_of(node)
    return known


def react_there(subject, content, on):
    """Add or take back the reader's reaction on one comment of the pull request, and answer with the reactions it then
    carries, or nothing and why.

    Either asked twice lands on the same state, so a lost answer costs nothing to ask for again.
    """
    deed = "addReaction" if on else "removeReaction"
    document = (
        "mutation($subject: ID!, $content: ReactionContent!) {"
        f" {deed}(input: {{subjectId: $subject, content: $content}}) {{ subject {{ ...Reacted }} }} }}" + REACTED
    )
    asking = ["api", "graphql", "-f", f"query={document}", "-f", f"subject={subject}", "-f", f"content={content}"]
    done = gen_diff_data.gh(*asking, repeatable=True)
    try:
        answer = json.loads(done.stdout)
    except json.JSONDecodeError:
        return None, gen_diff_data.failure_of(done)[:300] or "GitHub gave no answer"
    if answer.get("errors"):
        return None, " ".join(str(answer["errors"][0].get("message") or answer["errors"])[:300].split())
    subject = ((answer.get("data") or {}).get(deed) or {}).get("subject")
    if subject is None:
        return None, "GitHub did not say what the comment now carries"
    return reactions_of(subject), ""


def resolve_thread(thread):
    """Resolve one review thread, and believe it only when GitHub says it is resolved.

    Judged on the answer rather than on the exit status: a query can come back carrying errors and still be a successful
    request, and this desk must never report a resolution the pull request does not have.
    """
    # A thread already resolved resolves again to the same thing, so a lost answer costs nothing to ask for twice.
    done = gen_diff_data.gh("api", "graphql", "-f", f"query={RESOLVE}", "-F", f"thread={thread}", repeatable=True)
    if done.returncode != 0:
        return False, gen_diff_data.failure_of(done)[:300]
    try:
        answer = json.loads(done.stdout)
    except json.JSONDecodeError:
        return False, f"GitHub answered with something other than an answer: {done.stdout[:120]}"
    if answer.get("errors"):
        return False, " ".join(str(answer["errors"])[:300].split())
    if answer.get("data", {}).get("resolveReviewThread", {}).get("thread", {}).get("isResolved") is True:
        return True, ""
    return False, "GitHub did not report the thread as resolved"


def packed_resolutions(wanted):
    """Resolve every thread at once, under an alias apiece, and read each answer back against the item that asked.

    GraphQL carries as many mutations as a document is given aliases for, and answers them one by one - naming, when one
    of them fails, the alias it failed for. That is what lets a send spend a single request on every resolution it owes
    while each comment still learns the fate of its own. A document of nothing but resolutions can be asked twice on a
    lost answer, each of them landing on the same resolved thread it would have anyway.
    """
    names, fields, arguments = [], [], []
    for index, item in enumerate(wanted):
        names.append(f"$t{index}: ID!")
        # Passed as variables rather than written into the document, so nothing read back can be part of it.
        arguments += ["-f", f"t{index}={item.thread}"]
        fields.append(f"  m{index}: resolveReviewThread(input: {{threadId: $t{index}}}) {{ thread {{ isResolved }} }}")
    document = "mutation({}) {{\n{}\n}}".format(", ".join(names), "\n".join(fields))
    done = gen_diff_data.gh("api", "graphql", "-f", f"query={document}", *arguments, repeatable=True)
    try:
        answer = json.loads(done.stdout)
    except json.JSONDecodeError:
        # No answer at all is the only failure the whole document shares: nothing in it can be told apart.
        told = gen_diff_data.failure_of(done)[:300] or "GitHub gave no answer"
        return [(False, told)] * len(wanted)
    blamed = {}
    for trouble in answer.get("errors") or []:
        named = (trouble.get("path") or [""])[0]
        blamed[named] = " ".join(str(trouble.get("message") or trouble).split())[:300]
    # An error naming no alias is the document's own, so it stands as the reason for whatever came back empty.
    whole = blamed.get("") or "GitHub did not answer for it"
    data = answer.get("data") or {}
    outcome = []
    for index in range(len(wanted)):
        went = ((data.get(f"m{index}") or {}).get("thread") or {}).get("isResolved") is True
        outcome.append((True, "") if went else (False, blamed.get(f"m{index}") or whole))
    return outcome


def carry_out(repo, number, wanted):
    """Everything owed to a pull request, and what became of each item in the order it was given.

    Every reply goes out in a request of its own. Several replies added by one document land in a single review of
    GitHub's making, which submits the first of them and leaves the others pending: held on the pull request, shown to
    their author alone, and read by everyone else as never said. Resolutions carry no such review, so they share one
    request.
    """
    outcome = {}
    resolutions = []
    for index, item in enumerate(wanted):
        if item.body:
            outcome[index] = reply_on_pull(repo, number, item.comment, item.body)
        else:
            resolutions.append(index)
    if len(resolutions) == 1:
        outcome[resolutions[0]] = resolve_thread(wanted[resolutions[0]].thread)
    elif resolutions:
        outcome.update(zip(resolutions, packed_resolutions([wanted[index] for index in resolutions]), strict=True))
    answers = [outcome[index] for index in range(len(wanted))]
    for item, (went, trouble) in zip(wanted, answers, strict=True):
        if not went:
            print(f"{'REPLY' if item.body else 'RESOLVE'} REFUSED {trouble}", flush=True)
    return answers


class Sent(NamedTuple):
    """What sending one thread came to: the replies that went, whether it was resolved there, and what refused."""

    sent: list
    resolved: bool
    trouble: str


def owes_there(row):
    """Whether a thread may still have something of this desk's to carry: a reply the pull request has not been told,
    a remark or reply reworded since it was posted, or a resolution made here. A whisper is written for this side of
    the desk and is no part of what a thread owes.

    Asked before the pull request is read, so a remark with nothing written under it costs no look at the threads and
    cannot be held to have failed for want of one. It answers on what is written here alone, and errs towards looking:
    whether a resolution is really owed is the thread's word, `prResolve` being only what this desk was last told, and
    a desk that believed a resolution had gone would never ask again.
    """
    if any(not answer.get("whisper") and answer.get("github") != "posted" for answer in row.get("replies") or ()):
        return True
    return row.get("state") == "resolved" or bool(reactions_owed(row)) or bool(rewordings_owed(row))


def thread_of(threads, note):
    """The review thread a remark opened: the one it was last found on, or else the one opened by the text it was
    posted with, under any of its wordings.

    The text alone loses a thread whose author edits the remark there, which a review bot does to mark it addressed, so
    a thread once found is known by its id from then on.
    """
    known = next((node for node in threads if note.get("prThread") and node["id"] == note["prThread"]), None)
    if known is not None:
        return known
    spoken = wordings(note)
    return next(
        (node for node in threads if node["comments"]["nodes"] and node["comments"]["nodes"][0]["body"] in spoken), None
    )


def visible(said):
    """The comments of a thread that everyone reading the pull request sees."""
    return [node for node in said if node.get("state") != "PENDING"]


def heard_again(row, thread):
    """Write onto one comment which thread and which comments of it are its own, the words their authors changed
    there, and which of its replies GitHub shows to their author alone.

    Run before anything else a sync or a send reads from the thread, so a remark or a reply reworded there is matched by
    its id and taken for what it now says, rather than brought back as a second remark of the same author.
    """
    said = thread["comments"]["nodes"]
    row["prThread"] = thread["id"]
    login = reader()
    pairs = [(row, said[0])] if said else []
    for answer in row.get("replies", []):
        if answer.get("whisper"):
            continue
        node = next((node for node in said[1:] if answer.get("prComment") == node["databaseId"]), None)
        node = node or next((node for node in said[1:] if node["body"] in wordings(answer)), None)
        if node is None:
            continue
        answer["prComment"] = node["databaseId"]
        if node.get("state") == "PENDING":
            answer["github"], answer["error"] = "failed", PENDING
        pairs.append((answer, node))
    for item, node in pairs:
        known = known_by(node)
        if "reactions" in known:
            known["reactions"] = merged_reactions(known["reactions"], item.get("reactOwed") or {})
        item.update(known)
        # Only somebody else's word follows the pull request: this desk's own is rewritten here, and one rewritten there
        # is still known by its id.
        is_ours = written_here(item.get("who")) or item["who"] == login
        if not is_ours and node["body"] != item["text"]:
            item.setdefault("edits", []).append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "text": item["text"]})
            item["text"] = node["body"]


def react_here(item, content, on):
    """Give or take back the reader's reaction on this desk, and record what it owes the pull request."""
    if not item.get("whisper"):
        owed = item.setdefault("reactOwed", {})
        # Undoing one still owed leaves the pull request as it was, and taking back one it never had owes it nothing.
        if owed.get(content) is (not on) or (not on and item.get("github") != "posted"):
            owed.pop(content, None)
        else:
            owed[content] = on
        if not owed:
            item.pop("reactOwed", None)
    group = item.setdefault("reactions", {}).setdefault(content, {"count": 0, "by": []})
    # Counted by a step rather than by the names held, since GitHub reports how many reacted without naming them.
    if on and "you" not in group["by"]:
        group["by"].append("you")
        group["count"] += 1
    elif not on and "you" in group["by"]:
        group["by"].remove("you")
        group["count"] -= 1
    if group["count"] <= 0:
        del item["reactions"][content]


def settle_reactions(row, reacted):
    """Write onto one thread what GitHub said its comments carry once their owed reactions landed, and forget those."""
    for index, landed in reacted.items():
        replies = row.get("replies") or []
        if index is not None and not 0 <= index < len(replies):
            continue
        item = row if index is None else replies[index]
        owed = {key: on for key, on in (item.get("reactOwed") or {}).items() if key not in landed["landed"]}
        item["reactions"] = merged_reactions(landed["reactions"], owed)
        if owed:
            item["reactOwed"] = owed
        else:
            item.pop("reactOwed", None)


def rewordings_owed(row):
    """Each remark or reply of a thread reworded here since the pull request was given it, by its place: None for the
    remark, else the reply's index.

    Only `_edit` marks one, and it refuses to reword somebody else's word, so what is rewritten on the pull request is
    only ever this desk's own or the reader's.
    """
    items = [(None, row), *enumerate(row.get("replies") or [])]
    return [(index, item) for index, item in items if item.get("editedAfterPost") and not item.get("whisper")]


def rewording(row, thread):
    """What a send owes the pull request for the comments of one thread reworded here: by place, the comment there and
    the wording it is to take, or no comment where the thread holds none of it.

    Read after `heard_again`, which finds each reply on the thread under any of its wordings. The remark is the comment
    that opened the thread.
    """
    said = thread["comments"]["nodes"]
    return [
        (index, said[0]["databaseId"] if index is None else item.get("prComment"), spoken_as(item))
        for index, item in rewordings_owed(row)
    ]


def reword_there(repo, comment, text):
    """Rewrite one review comment of a pull request to the wording given. Says whether it went, and why it did not."""
    if not comment:
        return False, NOWHERE
    where = f"/repos/{repo}/pulls/comments/{comment}"
    # Asking twice sets the same wording twice, so a stumble is asked again whatever it was.
    done = gen_diff_data.gh("api", "-X", "PATCH", where, "-f", f"body={text}", repeatable=True)
    if done.returncode != 0:
        trouble = gen_diff_data.failure_of(done)[:300]
        print(f"REWORD REFUSED {trouble}", flush=True)
        return False, trouble
    return True, ""


def settle_rewording(row, reworded):
    """Write onto one thread what became of the wordings a send carried: a remark or reply whose wording landed is no
    longer owed, and one refused keeps the reason beside its mark.

    A comment reworded again while the send was out still owes the wording it now has.
    """
    for index, text, (went, trouble) in reworded:
        replies = row.get("replies") or []
        if index is not None and not 0 <= index < len(replies):
            continue
        item = row if index is None else replies[index]
        if not went:
            item["editError"] = trouble
        elif spoken_as(item) == text:
            item.pop("editedAfterPost", None)
            item.pop("editError", None)


def owed_by(row, thread, going):
    """What a send owes the pull request for one thread: those replies, and its resolution when it is closed here."""
    said = thread["comments"]["nodes"]
    wanted = [Owing(thread["id"], said[0]["databaseId"], text) for text in going]
    if row.get("state") == "resolved" and not thread["isResolved"]:
        wanted.append(Owing(thread["id"], 0, ""))
    return wanted


def sent_out(wanted, answers):
    """What a send got back, read against what it asked for, in the order it asked."""
    sent, resolved, trouble = [], False, ""
    for item, (went, why) in zip(wanted, answers, strict=True):
        if not item.body:
            resolved = went
        elif went:
            sent.append(item.body)
        if not went:
            trouble = trouble or why
    return Sent(sent, resolved, trouble)


def note_trouble(row, trouble):
    """Say on the comment why a send did not land: on the replies and wordings it would have carried, and on its
    resolution."""
    for answer in row["replies"]:
        if not answer.get("whisper") and answer["github"] != "posted":
            answer["github"] = "failed"
            answer["error"] = trouble
    for _, item in rewordings_owed(row):
        item["editError"] = trouble
    if row.get("state") == "resolved":
        row["prResolve"] = "failed"
        row["prResolveError"] = trouble


def settle_sent(row, thread, going, step):
    """Write what a send came to onto the comment it was asked for: its replies, and where its resolution stands."""
    spoken = {node["body"] for node in visible(thread["comments"]["nodes"])}
    for answer in row["replies"]:
        if answer.get("whisper"):
            continue
        said = spoken_as(answer)
        if said in step.sent or said in spoken:
            answer["github"] = "posted"
            answer.pop("error", None)
        elif said in going:
            answer["github"] = "failed"
            answer["error"] = step.trouble
    if step.resolved or thread["isResolved"]:
        row["prResolve"] = "done"
        row.pop("prResolveError", None)
    elif row.get("state") == "resolved":
        row["prResolve"] = "failed"
        row["prResolveError"] = step.trouble


# What GitHub answered about each repository an upload was filed under, since asking is a request every time.
REPO_IDS = {}


def repository_id(repo):
    """The number GitHub files an upload under for one repository, asked once and remembered."""
    if repo not in REPO_IDS:
        done = gen_diff_data.gh("api", f"repos/{repo}", "--jq", ".id", repeatable=True)
        if done.returncode != 0:
            return 0, gen_diff_data.failure_of(done)[:300]
        try:
            REPO_IDS[repo] = int(done.stdout.strip())
        except ValueError:
            return 0, f"GitHub named no repository to file an upload under for {repo}"
    return REPO_IDS[repo], ""


def sent_up(repo, number, item):
    """Put on GitHub every file one remark or reply carries that it has no copy of yet, and say what refused one.

    The URL is written onto the file as GitHub answers for it, so a send that fails afterwards carries what GitHub
    already holds rather than another copy of it. Uploading takes write access on the repository, which GitHub turns
    down as something not found rather than as something refused, so what it said stands as the reason unread.
    """
    for image in item.get("images") or ():
        if image.get("url"):
            continue
        where = MEDIA / image["file"]
        if not where.is_file():
            return f"{image['name']} is no longer beside the log"
        asked = f"{ASSETS}?name={quote(image['name'])}&content_type={quote(image['kind'])}&repository_id={number}"
        print(f"UPLOAD {image['name']} ({where.stat().st_size} bytes) -> {repo}", flush=True)
        # Given an empty standard input, the bytes being named as a file: the endpoint is told a length, which a body
        # piped in has none of.
        done = gen_diff_data.gh(
            "api",
            "--method",
            "POST",
            asked,
            "-H",
            "Content-Type: application/octet-stream",
            "--input",
            str(where),
            repeatable=False,
            given="",
        )
        if done.returncode != 0:
            return gen_diff_data.failure_of(done)[:300]
        try:
            given = json.loads(done.stdout or "{}").get("url") or ""
        except json.JSONDecodeError:
            given = ""
        if not given:
            return f"GitHub took {image['name']} and named no URL for it"
        image["url"] = given
    return ""


def carried_up(repo, chosen, summary):
    """Put on GitHub every file these threads are about to carry there, and keep on each what it was given.

    Written to the log as GitHub answers, and never with the log held: an upload takes as long as it takes. A file that
    will not go stops the send - a remark whose screenshot is on this desk and nowhere on the pull request is the one
    thing this tool is meant not to leave behind. A whisper carries its files no further than this desk, the pull
    request holding no such thing.
    """
    carrying = [item for row in chosen for item in (row, *(row.get("replies") or ())) if not item.get("whisper")]
    carrying.append(summary)
    if not any(item.get("images") for item in carrying):
        return ""
    number, trouble = repository_id(repo)
    if trouble:
        return trouble
    for item in carrying:
        trouble = sent_up(repo, number, item)
        if trouble:
            break
    # Read against the log again now the uploads are over, by the name each file is kept under: comments recorded while
    # they ran must not be written away, and a reply added since moves no file of another.
    given = {
        (row["seq"], image["file"]): image["url"]
        for row in chosen
        for item in (row, *(row.get("replies") or ()))
        for image in item.get("images") or ()
        if image.get("url")
    }
    with changing() as rows:
        for row in rows:
            for item in (row, *(row.get("replies") or ())):
                for image in item.get("images") or ():
                    if not image.get("url") and (row["seq"], image["file"]) in given:
                        image["url"] = given[row["seq"], image["file"]]
    return trouble


def named_in(text):
    """The threads a text names by number, outside code, each as it is written there."""
    return [mention for prose in CODE.split(text or "")[::2] for mention in MENTION.findall(prose)]


def linked_up(order, chosen, summary):
    """Write onto every remark and reply these threads are about to carry where on GitHub each thread it names is read,
    so it reaches the pull request as a link rather than a number only this desk knows.

    A thread is linked once a pull request holds it, whichever one. A thread this desk alone holds, or one going out in
    this same send, keeps its number as written. The links are kept on what they were written into, as the URL of a
    file it carries is, so the body compared with the pull request's copy later is the one posted, whatever has become
    of the threads named since. A remark that went out in a review is placed by its thread, so the threads of the pull
    request are read first when a thread named here is on it without being placed yet.
    """
    asked = {row["seq"] for row in chosen}
    named = {int(mention) for row in chosen for item in (row, *row["replies"]) for mention in named_in(item["text"])}
    named.update(int(mention) for mention in named_in(summary["text"]))
    if not named:
        return
    with CHANGING:
        rows = read_notes()
    placed = {row["seq"]: row["prUrl"] for row in rows if row.get("prUrl") and row.get("state") != "deleted"}
    unplaced = [
        row
        for row in rows
        if row["seq"] in named - placed.keys() and row.get("github") == "posted" and under_review(row, order)
    ]
    found = {}
    reviewed = review_threads(order["repo"], order["pr"])[0] if unplaced else None
    for row in unplaced if reviewed is not None else ():
        thread = thread_of(reviewed.threads, row)
        if thread is not None and thread["comments"]["nodes"] and thread["comments"]["nodes"][0].get("url"):
            found[row["seq"]] = thread["comments"]["nodes"][0]["url"]
    placed.update(found)
    # Written onto what is about to be sent and onto the log read again, as `carried_up` does: comments recorded
    # meanwhile must not be written away. The links follow from the words alone, so both get the same ones.
    with changing() as fresh:
        for row in (*chosen, *fresh):
            if row["seq"] in found:
                row["prUrl"] = found[row["seq"]]
        sending = [
            item
            for row in (*chosen, *fresh)
            if row["seq"] in asked
            for item in (row, *row["replies"])
            if item.get("github") != "posted" and not item.get("whisper")
        ]
        for item in (summary, *sending):
            xrefs = {mention: placed[int(mention)] for mention in named_in(item["text"]) if int(mention) in placed}
            item.pop("xrefs", None)
            if xrefs:
                item["xrefs"] = xrefs


def anchored(note):
    """Where a remark hangs on the pull request: a whole file, the line it was written on, or a range from one."""
    said = spoken_as(note)
    if note.get("side") == "file":
        return {"path": note["path"], "body": said, "subject_type": "file"}
    side = "LEFT" if note.get("side") == "old" else "RIGHT"
    where = {"path": note["path"], "body": said, "line": note.get("endLine") or note["line"], "side": side}
    if note.get("endLine") and note["endLine"] != note["line"]:
        where["start_line"] = note["line"]
        where["start_side"] = side
    return where


def post_comments(repo, number, sending):
    """Post each remark as a review comment of its own, so the pull request holds nothing but what was written.

    A review carries a body of its own, which GitHub requires and nobody asked for, so a submission with no summary
    goes out without one. Each comment is anchored to the head commit, which is what a comment on a line needs. What
    landed is told by number, with where GitHub put each one.
    """
    asked = gen_diff_data.gh("api", f"repos/{repo}/pulls/{number}", "--jq", ".head.sha", repeatable=False)
    if asked.returncode != 0:
        error = gen_diff_data.failure_of(asked)[:400]
        return {}, "", error, is_refusal(error)
    commit = asked.stdout.strip()
    target = f"repos/{repo}/pulls/{number}/comments"
    print(f"PUBLISH {len(sending)} comment(s) -> {target}", flush=True)
    landed, url = {}, ""
    for note in sending:
        given = {**anchored(note), "commit_id": commit}
        done = gen_diff_data.gh(
            "api", "--method", "POST", target, "--input", "-", repeatable=False, given=json.dumps(given)
        )
        if done.returncode != 0:
            error = gen_diff_data.failure_of(done)[:400]
            return landed, url, error, is_refusal(error)
        landed[note["seq"]] = json.loads(done.stdout or "{}").get("html_url", "")
        url = url or landed[note["seq"]]
    return landed, url, "", False


def post_review(repo, number, summary, sending):
    """Post comments as one review, and say which of them landed, where they landed, and why they did not.

    A summary is a review's body, so a submission carrying one goes out as a review. One that carries none goes out as
    the comments alone, since a review would have to invent a body to hold them. GitHub answers a review with where the
    review is read, so where each of its comments is read waits for the next look at its threads.
    """
    if not summary:
        return post_comments(repo, number, sending)
    review = {"event": "COMMENT", "body": summary, "comments": [anchored(note) for note in sending]}
    target = f"repos/{repo}/pulls/{number}/reviews"
    print(f"PUBLISH {len(review['comments'])} comment(s) -> {target}", flush=True)
    done = gen_diff_data.gh(
        "api", "--method", "POST", target, "--input", "-", repeatable=False, given=json.dumps(review)
    )
    landed = done.returncode == 0
    url = json.loads(done.stdout or "{}").get("html_url", "") if landed else ""
    error = "" if landed else gen_diff_data.failure_of(done)[:400]
    went = dict.fromkeys((note["seq"] for note in sending) if landed else (), "")
    return went, url, error, not landed and is_refusal(error)


def serve_payload(payload):
    """Make this payload the served one: the numbers it names are remembered, then it and the page are written."""
    remembered_pulls(payload["branches"])
    Serving.decor = payload["decor"]
    gen_diff_data.write_whole(DATA, json.dumps(payload, separators=(",", ":")))
    if TEMPLATE.exists():
        gen_diff_data.write_whole(PAGE, gen_diff_data.render_page(TEMPLATE.read_text(), payload))


def redecorate(key):
    """Decorate the served payload again with what GitHub has just answered, and serve it if that changed anything.

    Collecting never waits on GitHub, so what it adds to a page lands after the page did: a page polling the state
    reads the new stamp and takes the decoration from `/data` without collecting the diffs again.
    """
    with BUILDING:
        if not DATA.exists():
            return
        payload = json.loads(DATA.read_text())
        if gen_diff_data.decorate(payload):
            serve_payload(payload)
            print(f"REDECORATED on {key}", flush=True)


gen_diff_data.LISTENERS.append(redecorate)


def delete_comment(repo, comment):
    """Delete one review comment from a pull request, and say why it did not go when it did not."""
    done = gen_diff_data.gh("api", "-X", "DELETE", f"/repos/{repo}/pulls/comments/{comment}", repeatable=True)
    if done.returncode != 0:
        return False, gen_diff_data.failure_of(done)[:300]
    return True, ""


class Reviewed(NamedTuple):
    """What a pull request answers about its review: every thread, and the ref they are opened on."""

    threads: list
    ref: str


class Owed(NamedTuple):
    """What one comment and its thread owe each other, worked out before any of it is asked of GitHub."""

    landed: list
    incoming: list
    settled: bool
    given: tuple | None
    wanted: list
    # When the pull request says each of its comments was written, for anything held here without a stamp of its own.
    stamps: dict = types.MappingProxyType({})


class Reconciled(NamedTuple):
    """What one comment's sync came to: replies each way, how many went out, and where resolution stands."""

    landed: list
    sent: int
    incoming: list
    settled: bool
    given: tuple | None


def deleted_there(node):
    """Whether GitHub says the comment it knows under this node id no longer exists.

    Asked of the comment itself rather than read off a listing it is missing from: any answer but GitHub saying so,
    an empty or unreadable one included, leaves the comment where it stands.
    """
    document = "query($id: ID!) { node(id: $id) { id } }"
    done = gen_diff_data.gh("api", "graphql", "-f", f"query={document}", "-f", f"id={node}", repeatable=True)
    try:
        answer = json.loads(done.stdout)
    except json.JSONDecodeError:
        return False
    if any(error.get("type") == "NOT_FOUND" for error in answer.get("errors") or []):
        return True
    return not answer.get("errors") and "node" in (answer.get("data") or {}) and answer["data"]["node"] is None


def local_again(row):
    """Make a thread the pull request no longer holds this desk's alone again: local only, with its replies.

    Linked to nothing there any more, and resolved, if at all, here alone.
    """
    row["github"], row["prResolve"] = "none", "none"
    for key in ("reviewUrl", "prThread", "prNode", "prComment", "prUrl", "prResolveError", "error"):
        row.pop(key, None)
    for answer in row.get("replies") or []:
        if answer.get("github") == "posted":
            answer["github"] = "none"
            for key in ("prComment", "prNode", "prUrl"):
                answer.pop(key, None)


def heard_from(row, thread):
    """What one comment learns from its thread: which of its replies are on it, what it holds that this desk has not,
    and whether it is resolved there.

    A sync only listens. What this desk holds reaches the pull request when the reader sends that thread, so nothing
    read here is owed back and nothing recorded here is second-guessed: a resolution that has not been sent is a local
    one, not a claim about the pull request, and stands until the reader sends the thread.
    """
    if thread is None:
        return Owed([], [], False, None, [])
    said = visible(thread["comments"]["nodes"])
    # When the pull request says each of these was written, which is the answer for anything this desk holds without
    # one: a reply brought back before it kept them has a date after all, and it is the pull request that knows it.
    stamps = {node["body"]: said_at(node) for node in said}
    return Owed(landed_replies(row, said), incoming(row, said), thread["isResolved"], None, [], stamps)


def reconciled(plan, answers):
    """One comment's sync once GitHub has answered: what it asked for, read back in the order it asked."""
    landed, sent, given = list(plan.landed), 0, plan.given
    for item, (went, trouble) in zip(plan.wanted, answers, strict=True):
        if not item.body:
            given = ("done", "") if went else ("failed", trouble)
        elif went:
            landed.append(item.body)
            sent += 1
    return Reconciled(landed, sent, plan.incoming, plan.settled, given)


def same_repo(first, second):
    """Whether two slugs name one repository: GitHub follows a renamed one to its current name, and so does this.

    A comment keeps the slug its pull request lived under when it was written, and a request names the slug as GitHub
    now answers for it, so a repository renamed in between would otherwise leave its comments out of every send, sync
    and resolution. Each name is read as what GitHub last answered for it (see `gen_diff_data.slug_of`), and as it
    stands where GitHub has never been asked, case aside since GitHub ignores it too.
    """
    named = [(gen_diff_data.REMEMBERED.get(f"slug:{slug}") or slug or "").lower() for slug in (first, second)]
    return named[0] == named[1]


def under_review(row, order):
    """Whether a comment belongs to the review this request is about.

    One log holds every review this desk has ever served, so a request naming a pull request must reach only the
    comments of that pull request. Judged on where a comment was sent, falling back to the branch it was written on for
    one not sent anywhere yet: without this, reviewing one pull request would post, resolve or fail the comments of
    another - and their threads, being nowhere to be found, would be marked as owing a resolution for ever.
    """
    if row.get("prRepo") or row.get("prNumber"):
        return same_repo(row.get("prRepo"), order.get("repo")) and row.get("prNumber") == order.get("pr")
    if row.get("review") and order.get("review"):
        return row["review"] == order["review"]
    # A comment written before a review was named this way is placed by the ref it was written on. A request naming no
    # ref at all is asking about everything it can reach, which is what a bare repository and number mean.
    named = {name for name in (order.get("branch"), order.get("review")) if name}
    if not named:
        return True
    if order.get("pr"):
        named |= {f"refs/diffdesk/pull/{order['pr']}", f"#{order['pr']}"}
    return row.get("branch") in named


def settle(row, landed, incoming, resolved, stamps=()):
    """Write what a sync found onto one comment: replies that are on the pull request, replies brought back from it,
    when the pull request says each was written, and its resolution - the pull request being the copy others read,
    what it says is resolved is resolved."""
    stamps = stamps or {}
    if not row.get("at") and spoken_as(row) in stamps:
        row["at"] = stamps[spoken_as(row)]
    for answer in row.get("replies", []):
        if answer.get("whisper"):
            continue
        if answer["text"] in landed:
            answer["github"] = "posted"
            answer.pop("error", None)
        if not answer.get("at") and spoken_as(answer) in stamps:
            answer["at"] = stamps[spoken_as(answer)]
    if incoming:
        row.setdefault("replies", []).extend(incoming)
    if resolved:
        row["state"] = "resolved"
        row["prResolve"] = "done"


def landed_replies(row, said):
    """The replies of this comment the thread holds already, whether this desk sent them or they were pasted there."""
    spoken = {answer["body"] for answer in said}
    return [
        answer["text"]
        for answer in row["replies"]
        if not answer.get("whisper") and (answer["github"] == "posted" or spoken_as(answer) in spoken)
    ]


def going_out(row, said):
    """What this thread owes the pull request, in the state the thread is in: the replies of it that are not there yet.

    Read at the moment a send is asked for and no later: a reply written afterwards waits for the reader to send the
    thread again, since what leaves this desk is never decided by what happens to be written in it.
    """
    spoken = {answer["body"] for answer in visible(said)}
    return [
        spoken_as(answer)
        for answer in row["replies"]
        if not answer.get("whisper") and answer["github"] != "posted" and spoken_as(answer) not in spoken
    ]


def brought_in(thread, order, ref):
    """One review thread this desk has no record of, as a comment of its own.

    Recorded as posted, which it is, and with the ids of the thread and of its comments, by which replies, resolution
    and deletion find them from then on. It carries its author, which is what tells the reader whose remark it is and
    keeps this desk from rewriting somebody else's words.

    A thread whose lines the diff no longer holds is placed by the lines it was written against; one the pull request
    reports no line for at all is a remark on the file.
    """
    said = thread["comments"]["nodes"]
    if thread["line"]:
        start, line = thread["startLine"] or thread["line"], thread["line"]
    else:
        start, line = thread["originalStartLine"] or thread["originalLine"], thread["originalLine"]
    return {
        "uid": brought_uid(said[0]),
        "branch": ref,
        "review": f"#{order['pr']}",
        "prRepo": order["repo"],
        "prNumber": order["pr"],
        "path": thread["path"],
        "line": start,
        "endLine": line,
        "side": ("new" if thread["diffSide"] == "RIGHT" else "old") if line else "file",
        "anchor": "",
        "text": said[0]["body"],
        "who": author_of(said[0]),
        "at": said_at(said[0]),
        "state": "resolved" if thread["isResolved"] else "open",
        "github": "posted",
        "replies": [
            {
                "uid": brought_uid(answer),
                "who": author_of(answer),
                "text": answer["body"],
                "at": said_at(answer),
                "github": "posted",
                "prComment": answer["databaseId"],
                **known_by(answer),
            }
            for answer in said[1:]
        ],
        "edits": [],
        "prResolve": "done" if thread["isResolved"] else "none",
        "prThread": thread["id"],
        **known_by(said[0]),
    }


def brought_uid(node):
    """The uid of a comment brought back from the pull request: its GitHub id, which every desk bringing it back reads
    the same, so two desks holding one review hold it once (see `peer.folded`)."""
    return f"gh.{node['id']}" if node.get("id") else f"gh.c{node.get('databaseId')}"


def take_in(rows, arriving, order, ref):
    """Record every thread of the pull request this desk has no record of, and answer with the comments they became.

    Numbered as any comment written here is, and all of one sync under one batch, which is what groups them as the
    reading they arrived from.
    """
    seq = max((row.get("seq", 0) for row in rows), default=0)
    group = max((row.get("batch", 0) for row in rows), default=0) + 1
    taken = []
    for thread in arriving:
        seq += 1
        note = brought_in(thread, order, ref)
        note["seq"], note["batch"] = seq, group
        rows.append(note)
        # Somebody else's remark, so it is news for everyone here just as a reply brought back from there is.
        touched(rows, note, GITHUB)
        taken.append(note)
    return taken


def said_at(said):
    """When one comment of the pull request was written, to the minute, which is as fine as a foreign thread needs."""
    return (said.get("createdAt") or "").replace("T", " ")[:16]


def reader():
    """Who GitHub takes the reader for, read off the payload the page is served from.

    Asked for when the diffs are collected and answered from there afterwards: one question to GitHub per collection,
    and the desk and the page agree on whose words are the reader's own without asking twice.
    """
    if not DATA.exists():
        return ""
    try:
        return json.loads(DATA.read_text()).get("viewer") or ""
    except json.JSONDecodeError:
        return ""


def author_of(said):
    """Who wrote one comment on the pull request, or that it came from there when GitHub names nobody."""
    return (said.get("author") or {}).get("login") or "github"


def incoming(row, said):
    """The replies the thread holds that this desk does not, as replies of its own."""
    ours = wordings(row).union(*(wordings(answer) for answer in row.get("replies", [])))
    known = {answer.get("prComment") for answer in row.get("replies", [])}
    return [
        {
            "uid": brought_uid(answer),
            "who": author_of(answer),
            "text": answer["body"],
            "at": said_at(answer),
            "github": "posted",
            "prComment": answer["databaseId"],
            **known_by(answer),
        }
        for answer in said[1:]
        if answer["body"] not in ours and answer["databaseId"] not in known
    ]


def reply_on_pull(repo, number, comment, text):
    """Answer a pull request's review comment in its own thread. Says whether it went out, and why it did not."""
    where = f"repos/{repo}/pulls/{number}/comments/{comment}/replies"
    done = gen_diff_data.gh("api", "--method", "POST", where, "-f", f"body={text}", repeatable=False)
    if done.returncode != 0:
        return False, gen_diff_data.failure_of(done)[:300]
    return True, ""


def is_refusal(error):
    """Whether GitHub rejected the comment itself - a line outside the diff, a request that is gone, no permission.

    Retrying cannot cure any of those, so such a comment is kept with its reason rather than attempted on every sweep.
    Anything else - unreachable, timed out, a server error - stays owed and is tried again.
    """
    return any(code in error for code in ("HTTP 401", "HTTP 403", "HTTP 404", "HTTP 422"))


def latest_event(rows):
    """The last event of the desk, a change to the log or a message of the chat.

    The two share one cursor, so that one watch follows both.
    """
    said = read_chat()
    return max([held.get("event", 0) for held in rows] + [message["event"] for message in said[-1:]], default=0)


def read_chat():
    """Every message of the chat, oldest first, each carrying its uid (see `peer`)."""
    if not CHAT.exists():
        return []
    messages = [json.loads(line) for line in CHAT.read_text().splitlines() if line.strip()]
    for message in messages:
        message.setdefault("uid", f"{DESK_ID}.m{message['id']}")
    return messages


def write_chat(messages, *, merging=False):
    """Write the chat, every change to a message stamped on the clock unless it is what another desk wrote (see
    `write_notes`)."""
    if not merging:
        peer.stamp_all(read_chat(), messages, CLOCK.now())
    gen_diff_data.write_whole(CHAT, "".join(json.dumps(message) + "\n" for message in messages))


# A path on disk in a message, as the page reads one (see ON_DISK_PATH there), and a file named alone in a code span.
DISK_PATH = re.compile(r"(?<![\w:/.~-])((?:~/|/)[\w.@+%~-]+(?:/[\w.@+%~-]+)+/?)")
FILE_NAMED = re.compile(r"`([\w.@+%~-]+\.[A-Za-z0-9]+)`")


def files_named(messages):
    """The messages of the chat, each naming files by their name alone carrying the path of each, as the disk stands
    when asked.

    A name stands for the one file of that name in the folders the message names by their path, which is how a table
    of results names its files under the folder they are all in. A name found in none of them, or in several, names
    nothing.
    """
    for message in messages:
        names = set(FILE_NAMED.findall(message.get("text") or ""))
        if not names:
            continue
        folders = {pathlib.Path(os.path.expanduser(found)) for found in DISK_PATH.findall(message["text"])}
        folders = [folder for folder in folders if folder.is_dir()]
        named = {}
        for name in names:
            held = [folder / name for folder in folders if (folder / name).is_file()]
            if len(held) == 1:
                named[name] = str(held[0])
        if named:
            message["named"] = named
    return messages


def timed_reports(messages):
    """The messages of the chat, each report on disk carrying when its file was last written, in milliseconds, and its
    title, as they stand when asked: an agent writes a report again where it pinned it, and the page marks what changed
    since and names it by its title."""
    for message in messages:
        report = message.get("report") or {}
        if not report.get("key"):
            continue
        try:
            report["at"] = pathlib.Path(report["source"]).stat().st_mtime_ns // 1_000_000
        except OSError:
            # Gone since it was pinned: nothing to mark, and opening it answers with nothing.
            continue
        report["title"] = disk_card(report["source"])["title"]
    return messages


def register_desk():
    """Write this desk's record among the desks of the machine: where it answers and what it serves."""
    DESKS.mkdir(parents=True, exist_ok=True)
    source = Serving.source
    record = {
        "port": PORT,
        "pid": os.getpid(),
        "home": str(HOME),
        "root": str(pathlib.Path(source.root).resolve()) if source else None,
        "refs": list(source.refs) if source else [],
    }
    gen_diff_data.write_whole(DESKS / f"{PORT}.json", json.dumps(record))


def running_desks():
    """The desks running on this machine, by their records, each with the path it is reached at on the tailnet when it
    is there. A record whose process is gone, a desk stopped without being put down, is let go of."""
    desks = []
    for kept in sorted(DESKS.glob("*.json")):
        try:
            record = json.loads(kept.read_text())
        except OSError:
            # Let go of between the listing and the reading, by a desk being put down.
            continue
        try:
            os.kill(record["pid"], 0)
        except ProcessLookupError:
            kept.unlink(missing_ok=True)
            continue
        except PermissionError:
            # Alive, as another user's process.
            pass
        put = pathlib.Path(record["home"]) / f"tailnet.{record['port']}"
        record["tailnet"] = put.read_text().strip() if put.exists() else None
        desks.append(record)
    return desks


def chat_threads(messages):
    """The threads of the chat by number, each the list of its messages, the one opening it first."""
    threads = {}
    for message in messages:
        threads.setdefault(message["thread"], []).append(message)
    return threads


def wakes(message, who, threads):
    """Whether a message of the chat is news to this agent: one opening a thread, one in a thread it has spoken in, or
    one naming it."""
    if message["who"] == who:
        return False
    if message["id"] == message["thread"]:
        return True
    if any(said["who"] == who for said in threads.get(message["thread"], ())):
        return True
    name = who.removeprefix("agent:")
    return re.search(rf"(?<![\w@])@{re.escape(name)}(?![\w.-])", message["text"]) is not None


def spoken_name(who):
    """The name an author is read under: `you` for the reader, an agent by the name it gave, anyone else as recorded."""
    return who.removeprefix("agent:")


class PageSays(HTMLParser):
    """What a page says of itself in its head: its title, and the `og:` and `description` meta of its tags."""

    def __init__(self):
        super().__init__()
        self.meta = {}
        self.title = ""
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        held = dict(attrs)
        if tag == "meta" and held.get("content"):
            name = held.get("property") or held.get("name") or ""
            self.meta.setdefault(name.lower(), held["content"])
        self.in_title = tag == "title"

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data


# What each link has been shown as, for as long as the desk runs: a page redrawn every few seconds asks again.
UNFURLED = {}
UNFURLING = threading.Lock()


def disk_card(path):
    """What a file on disk named in the chat is shown as: a card with the folder it is in, a title and its first words.

    The title is the first heading of a markdown file or the title of a page, and the file's name otherwise. Code, logs
    and data show their first lines as they are written instead of words. Read as it stands when asked, since the agent
    naming it may write it again.
    """
    given = pathlib.Path(path)
    card = {"url": path, "site": given.parent.name or "/", "title": given.name, "text": ""}
    kind = given.suffix.lower()
    if kind in LINED:
        with given.open("rb") as held:
            head = held.read(WORDS_READ).decode("utf-8", errors="replace")
        card["code"] = "\n".join(line[:WORDS_SHOWN] for line in head.splitlines()[:LINES_SHOWN])
        return card
    if kind not in WORDED:
        return card
    with given.open("rb") as held:
        head = held.read(WORDS_READ).decode("utf-8", errors="replace")
    if kind in (".html", ".htm"):
        named = re.search(r"<title[^>]*>(.*?)</title>", head, re.IGNORECASE | re.DOTALL)
        if named and named.group(1).strip():
            card["title"] = html.unescape(" ".join(named.group(1).split()))
        return card
    lines = head.splitlines()
    heading = next((line.lstrip("#").strip() for line in lines if line.startswith("# ")), "")
    if heading:
        card["title"] = heading
    # The first paragraph that is not a heading, as plain words.
    words = []
    for line in lines:
        if line.strip() and not line.startswith("#"):
            words.append(line.strip())
        elif words:
            break
    card["text"] = " ".join(words)[:WORDS_SHOWN]
    return card


def unfurl(url):
    """What a link of the chat is shown as: a card with the site it is on, a title, some words and an image."""
    with UNFURLING:
        if url in UNFURLED:
            return UNFURLED[url]
    named = GITHUB_LINK.match(url)
    card = github_card(url, *named.groups()) if named else page_card(url)
    with UNFURLING:
        UNFURLED[url] = card
    return card


def github_card(url, owner, repo, kind, ident):
    """A pull request, an issue or a commit as GitHub names it, read through `gh`, which names a private one too."""
    if kind == "commit":
        where, shape = f"repos/{owner}/{repo}/commits/{ident}", COMMIT_SAYS
    else:
        where, shape = f"repos/{owner}/{repo}/issues/{ident}", ISSUE_SAYS
    done = gen_diff_data.gh("api", where, "--jq", shape, repeatable=True, budget=PAGE_WAIT)
    label = f"{owner}/{repo}" + (f"@{ident[:9]}" if kind == "commit" else f"#{ident}")
    if done.returncode != 0:
        return {"url": url, "site": "GitHub", "title": label}
    said = json.loads(done.stdout)
    state = "merged" if said.get("merged") else said.get("state")
    words = " by ".join(part for part in (state, said.get("who")) if part)
    return {"url": url, "site": f"GitHub {label}", "title": said.get("title") or label, "text": words}


def page_card(url):
    """A page by the title, the words and the image it gives of itself, a paper by its citation, or by the address it
    leads to where it gives nothing: a link that redirects is named by where it lands."""
    named = DOI.search(unquote(urlparse(url).path))
    is_resolver = urlparse(url).hostname in ("doi.org", "dx.doi.org") or url.startswith(f"{DOI_RESOLVER}/")
    if named and is_resolver:
        return doi_card(url, named.group(1)) or {"url": url, "site": urlparse(url).hostname, "title": url}
    landed, head = url, None
    request = urllib.request.Request(url, headers={"User-Agent": "diff-desk", "Accept": "text/html"})
    try:
        with urllib.request.urlopen(request, timeout=PAGE_WAIT) as answer:
            landed = answer.url
            if answer.headers.get_content_type() == "text/html":
                head = answer.read(PAGE_READ).decode(answer.headers.get_content_charset() or "utf-8", errors="replace")
    except urllib.error.HTTPError as refused:
        landed = refused.url or url
    except (urllib.error.URLError, OSError, ValueError):
        # Unreachable, it is named by its address, below.
        pass
    site = urlparse(landed).hostname or landed
    if head is None:
        return (named and doi_card(url, named.group(1))) or {"url": url, "site": site, "title": landed}
    says = PageSays()
    says.feed(head)
    meta = says.meta
    card = {
        "url": url,
        "site": meta.get("og:site_name") or site,
        "title": " ".join((meta.get("og:title") or says.title or url).split()),
        "text": " ".join((meta.get("og:description") or meta.get("description") or "").split())[:300],
    }
    if meta.get("og:image"):
        card["image"] = urljoin(url, meta["og:image"])
    return card


def doi_card(url, doi):
    """A paper by the citation its DOI resolves to: its title, its journal, its authors and year, and the start of its
    abstract. Nothing where the resolver does not know it."""
    request = urllib.request.Request(
        f"{DOI_RESOLVER}/{doi}",
        headers={"User-Agent": "diff-desk", "Accept": "application/vnd.citationstyles.csl+json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=PAGE_WAIT) as answer:
            said = json.loads(answer.read(PAGE_READ))
    except (urllib.error.URLError, OSError, ValueError):
        return None
    authors = [
        " ".join(filter(None, (who.get("given"), who.get("family")))) or who.get("literal", "")
        for who in said.get("author") or ()
    ]
    named = ", ".join(authors[:CITED_AUTHORS]) + (" et al." if len(authors) > CITED_AUTHORS else "")
    year = (((said.get("issued") or {}).get("date-parts") or [[None]])[0] or [None])[0]
    by = ", ".join(str(part) for part in (named, year) if part)
    # The abstract is marked up as the publisher sends it, its heading included, which the card has no use for.
    abstract = re.sub(r"<[^>]+>", " ", re.sub(r"<jats:title>.*?</jats:title>", "", said.get("abstract") or ""))
    journal = said.get("container-title") or said.get("publisher") or "doi.org"
    return {
        "url": url,
        "site": journal[0] if isinstance(journal, list) else journal,
        "title": " ".join(str(said.get("title") or doi).split()),
        "text": " ".join(f"{by}. {abstract}".split())[:300] if by else " ".join(abstract.split())[:300],
    }


def pin_report(said, source, thread):
    """Pin a report under the message `said` of the messages `thread`, and answer with why it is refused where it is.

    On disk, its folder is served under a key nobody can guess, which is what its own pictures and scripts are asked for
    by (see '_report'). On the web, the page opens the address itself. A thread keeps one pin per report: pinned again,
    which is how an agent says it is updated, it takes the place of the pin it had rather than standing beside it.
    """
    if source.startswith(("http://", "https://")):
        report = {"source": source}
    elif pathlib.Path(source).is_absolute() and pathlib.Path(source).is_file():
        report = {"source": source, "key": secrets.token_urlsafe(16)}
    else:
        return f"no report at {source}: name a file by its absolute path, or a web address"
    for older in thread:
        if (older.get("report") or {}).get("source") == source:
            older["pinned"] = False
    said["report"], said["pinned"] = report, True
    return ""


def chat_export(thread):
    """One thread of the chat as plain markdown: its title, then every message under who said it, when, and the number
    it is referred to by."""
    first = thread[0]
    out = [f"# {first.get('title') or 'Untitled'}", "", f"Chat thread {first['thread']}, {len(thread)} message(s)."]
    for message in thread:
        answering = f", answering #{message['on']}" if message.get("on") else ""
        heading = f"## {spoken_name(message['who'])}, {message['at']}, #{message['id']}{answering}"
        out += ["", heading, "", "(deleted)" if message.get("deleted") else message["text"].rstrip()]
        if message.get("report"):
            out += ["", f"Report{' (pinned)' if message.get('pinned') else ''}: {message['report']['source']}"]
        elif message.get("pinned"):
            out += ["", "(pinned)"]
        out += [f"[{image['name']}]({MEDIA / image['file']})" for image in message.get("images") or ()]
    return "\n".join(out) + "\n"


def touched(rows, row, by):
    """Stamp a row as the latest news, and say who made it.

    An agent follows this rather than the comment numbers: a reply on a comment it has already read is news just as
    much as a new comment, and numbering alone cannot say so. Its own writes are stamped too, so that what it is waiting
    for can be told from what it just did, and the desk's own bookkeeping is stamped as the desk's, which is news to
    nobody.
    """
    row["event"] = latest_event(rows) + 1
    row["eventBy"] = by
    # The last word said carries that stamp too, so an agent woken by a thread can tell which line woke it from the
    # ones it has already read.
    said = row.get("replies") or []
    if said and not said[-1].get("event"):
        said[-1]["event"] = row["event"]


def read_ticks():
    """Which files have been read, as `<review> <path>` against the digest of the diff they were read at."""
    return json.loads(TICKS.read_text()) if TICKS.exists() else {}


def write_ticks(marks, *, merging=False):
    """Write which files have been read, each tick and untick stamped on the clock unless it is what another desk wrote
    (see `write_notes`)."""
    if not merging:
        held, now = read_ticks(), CLOCK.now()
        clocks = read_json(TICK_CLOCKS)
        for key in set(held) | set(marks):
            if held.get(key) != marks.get(key):
                clocks[key] = now
        gen_diff_data.write_whole(TICK_CLOCKS, json.dumps(clocks, indent=1, sort_keys=True))
    gen_diff_data.write_whole(TICKS, json.dumps(marks, indent=1, sort_keys=True))


def read_json(path):
    """A record kept as one JSON object, or an empty one where none has been written yet."""
    return json.loads(path.read_text()) if path.exists() else {}


def stands_on(said, index):
    """The reply a whisper stands on, read through the whispers between, or None for the remark itself.

    A whisper written on a whisper stands where that one stands, and an anchor naming nothing the thread holds as a
    reply stands on the remark. This is how the page lays a thread out, so what it offers to forget and what the desk
    lets go agree.
    """
    on = said[index].get("on")
    while on is not None and 0 <= on < len(said) and said[on].get("whisper"):
        on = said[on].get("on")
    return on if on is not None and 0 <= on < len(said) and not said[on].get("whisper") else None


def remembered_pulls(branches):
    """Fill in the pull request of every ref that has one, and remember what was learnt for the next collect.

    GitHub answers the listing or it does not, and a pull request also leaves it the moment it is merged. Either way the
    ref stops naming a pull request, and since that name is what the ticks and the comments of a review are filed under,
    a review read once as `#3237` would read as an untouched branch afterwards. So a number, once seen for a ref, is the
    ref's number until another one is seen for it.
    """
    known = json.loads(PULLS.read_text()) if PULLS.exists() else {}
    learnt = dict(known)
    for branch in branches:
        if branch["pr"]:
            learnt[branch["ref"]] = branch["pr"]
        elif branch["ref"] in known:
            branch["pr"] = known[branch["ref"]]
    if learnt != known:
        gen_diff_data.write_whole(PULLS, json.dumps(learnt, indent=1, sort_keys=True))


def write_notes(rows, *, merging=False):
    """Write the log, every field changed since it was last written stamped on the clock.

    The one place clocks are set (see `peer.stamp`), so no change made anywhere goes unstamped. What another desk
    wrote is written as it arrived, with the stamps it was written at, which is what `merging` says.
    """
    identified(rows)
    if not merging:
        peer.stamp_all(read_notes(), rows, CLOCK.now())
    gen_diff_data.write_whole(NOTES, "".join(json.dumps(row) + "\n" for row in rows))
    told()


def told():
    """Wake every request waiting for news, so it looks again (see `_news`), and the desk's sync with its hosts."""
    with NEWS:
        Watch.written += 1
        NEWS.notify_all()
    PEERING.set()


class Watch:
    """How often the log has been written, which a wait compares before it sleeps. Changed under `NEWS`."""

    written = 0


# Who is waiting for news: how many requests each agent holds open, and when its last one ended, so an agent between two
# waits still counts as watching (see `WATCH_GAP`). Changed under `NEWS`.
WAITING = {}
WAITED = {}


def watching():
    """The agents watching the desk, by name: those waiting for news now, or a moment ago."""
    now = time.monotonic()
    with NEWS:
        names = {who for who, held in WAITING.items() if held}
        names |= {who for who, ended in WAITED.items() if now - ended < WATCH_GAP}
    return sorted(who.removeprefix("agent:") for who in names)


def heard_as(query):
    """What a watch is kept under: the reviews it hears, and whether it hears the chat alone, which a watch hearing
    everything has to be kept apart from, or each would carry the other past what it has yet to hear."""
    return (*sorted(query.get("branch", [])), *(["~chat"] if query.get("chat", [""])[0] == "1" else []))


def heard_up_to(who, branches, event=None):
    """Where an agent watching these reviews has heard up to, and the run of the desk it heard it from, recorded when an
    event is given and read back otherwise.

    Kept per agent and per set of reviews: one agent catching up carries no other past what it has yet to hear, and one
    watching a review is never carried past what is said about another.
    """
    key = f"{who}|{'|'.join(branches)}"
    with HEARING:
        held = json.loads(HEARD.read_text()) if HEARD.exists() else {}
        if event is not None:
            held[key] = {"event": event, "desk": SERVING}
            gen_diff_data.write_whole(HEARD, json.dumps(held, indent=1, sort_keys=True))
    return held.get(key)


# The desk answers requests on several threads, and every change to the log is a read of the whole of it followed by a
# write of the whole of it. Without holding this, two changes made at once each rewrite the log the other just wrote,
# and a comment recorded in between is simply gone.
CHANGING = threading.Lock()

# Collecting the diffs ends in a write of the payload and of the page, so it is done one at a time for the same reason.
BUILDING = threading.Lock()
# Told of every write to the log, which is what wakes the requests waiting for news.
NEWS = threading.Condition()
HEARING = threading.Lock()
# This run of the desk, as the moment it started answering: a restart carries whatever the tool has become with it.
SERVING = time.strftime("%Y-%m-%d %H:%M:%S")


@contextlib.contextmanager
def changing():
    """The log, held for the length of a change. Never held across a call to GitHub: those take as long as they take."""
    with CHANGING:
        rows = read_notes()
        yield rows
        write_notes(rows)


# The views lined up lately, newest last. A page toggled between scopes asks for each again, and lining up a large
# branch takes seconds; one lock keeps the cards of a view asking at once from lining it up once each.
ALIGNED = {}
ALIGNED_KEPT = 8
ALIGNING = threading.Lock()


# --- A review held with a desk on another machine (see `peer`) ---
#
# A desk attaches a review to a host: the host serves the same review, its code sent to it as a git bundle when the
# review is local work, and the two bring each other up to date whenever they reach each other. The attaching desk does
# all the asking, so a host never has to reach it: it sends what it holds, and the host answers with what the two hold
# together. Both are then the same, until either is written to.

# What a request made on this machine is addressed to, which one through the tailnet never is.
LOOPBACK = ("127.0.0.1", "localhost", "[::1]")

# What a host shows until a review is attached to it: what it is waiting for, and a look every few seconds, which
# reloads it into the review once one is there.
WAITING_PAGE = b"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Diff Desk host</title>
<style>body { font: 15px/1.5 system-ui, sans-serif; background: #11141a; color: #c9d1d9; padding: 2em; }
code { background: #1c2128; padding: 0.1em 0.3em; border-radius: 4px; }</style></head>
<body><h1>Nothing attached yet</h1>
<p>This desk is a host: it serves the reviews other desks attach to it, and none has been yet. From the desk serving
a review, run <code>desk.py attach &lt;this host&gt; &lt;key&gt;</code>, as <code>desk.py host</code>
printed it. This page opens the review as soon as it arrives.</p>
<script>
setInterval(async () => {
  const state = await (await fetch("state", { cache: "no-store" })).json();
  if (state.source && state.source.refs.length) location.reload();
}, 3000);
</script></body></html>
"""

# Woken by every write (see `told`), so what is written reaches the host at once while it answers.
PEERING = threading.Event()
# Where each review held with a host stands, by the name this desk files it under: when it last agreed with the host,
# and why it could not when it did not. Shown on the page and by `desk.py peers`.
PEER_STATUS = {}


def served_again(source):
    """Serve a source: collect its diffs and build the page around them. Answers with the payload, or why not.

    Held from collecting to serving, as a rebuild holds it: an answer from GitHub landing meanwhile decorates what is
    served again (see `redecorate`), and one reading the payload before this wrote would put it back.
    """
    Serving.source = source
    register_desk()
    with BUILDING:
        try:
            if Serving.is_host and not source.refs:
                payload = gen_diff_data.nothing_served(source.root, source.base)
                serve_payload(payload)
                return payload, ""
            payload = gen_diff_data.collect(source.root, source.base, source.refs)
        except Exception as error:  # noqa: BLE001 - whatever went wrong belongs on the page, not in a traceback
            print(f"SCAN FAILED {error}", flush=True)
            return None, f"{type(error).__name__}: {error}"
        if not payload["branches"]:
            return None, f"nothing ahead of {source.base} in {source.root}"
        serve_payload(payload)
    files = sum(len(entry["files"]) for entry in payload["branches"])
    print(f"SCANNED {len(payload['branches'])} branch(es), {files} file diffs", flush=True)
    return payload, ""


def attached_record(key):
    """A review another desk holds with this one, as the merge reads it, or None for one this desk does not hold."""
    held = read_json(ATTACHED).get(key)
    if held is None:
        return None
    number = held.get("pr")
    aliases = sorted({key, held["ref"], *([f"refs/diffdesk/pull/{number}"] if number else [])})
    return {"key": key, "aliases": aliases, "pr": number, "ref": held["ref"]}


def entry_number(entry):
    """The number of the pull request a served ref is opened as, written as a string, or None."""
    number = (entry.get("pr") or {}).get("number")
    return None if number is None else str(number)


def attached_to(entry, url, token):
    """Attach one served ref to a host, and answer with the record this desk keeps of it.

    A pull request served by its number is fetched by the host by its number. Anything else is local work, whose code
    is sent (see `code_sent`).
    """
    number = (entry["pr"] or {}).get("number")
    key = f"#{number}" if number else entry["ref"]
    by_number = entry["ref"].startswith("refs/diffdesk/pull/")
    record = {
        "key": key,
        "url": url,
        "token": token,
        "aliases": sorted({key, entry["ref"], *([f"refs/diffdesk/pull/{number}"] if number else [])}),
        "pr": number,
        "pull": entry["pr"],
        "ref": None if by_number else entry["ref"],
        "branch": entry["ref"],
        "root": Serving.source.root,
        "base": entry["baseRef"],
    }
    if by_number:
        answer = asked_of_peer(url, token, "/peer/attach", {"key": key, "pr": entry["pr"], "desk": DESK_ID})
        record["remote"] = answer["review"]
    else:
        record["remote"] = code_sent(record)
        record["sent"] = gen_diff_data.stamp(record["root"], record["base"], [record["ref"]])
    return record


def peers_held():
    """Every review this desk holds with a host, and where it stands with it."""
    return {
        key: {"url": record["url"], "remote": record.get("remote"), **PEER_STATUS.get(key, {})}
        for key, record in read_json(PEERS).items()
    }


def peer_key():
    """The key a desk attaching a review here proves itself with, drawn the first time it is asked for."""
    if not PEER_KEY.exists():
        gen_diff_data.write_whole(PEER_KEY, secrets.token_urlsafe(24))
    return PEER_KEY.read_text().strip()


def held_in(row, record):
    """Whether a thread belongs to a review held with another desk, by the names this desk reads that review under."""
    if record.get("pr") and row.get("prNumber") == record["pr"]:
        return True
    return row.get("review") == record["key"] or row.get("branch") in record["aliases"]


def chat_opened_in(messages, record):
    """The numbers of the threads of the chat opened under a review."""
    return {
        message["id"]
        for message in messages
        if message["id"] == message["thread"] and message.get("review") == record["key"]
    }


def held_state(record, rows=None, messages=None):
    """A review held with another desk as it travels: its threads, the threads of the chat opened under it, and which of
    its files have been read, each with the moment it was last written (see `peer`)."""
    rows = read_notes() if rows is None else rows
    messages = read_chat() if messages is None else messages
    threads = {str(row["seq"]): row["uid"] for row in rows}
    said = {str(message["id"]): message["uid"] for message in messages}
    uids = {message["id"]: message["uid"] for message in messages}
    opened = chat_opened_in(messages, record)
    marks, clocks = read_ticks(), read_json(TICK_CLOCKS)
    prefix = f"{record['key']} "
    ticks = {
        key[len(prefix) :]: [marks.get(key), clocks.get(key, "")]
        for key in set(marks) | set(clocks)
        if key.startswith(prefix)
    }
    return {
        "rows": [peer.outgoing_row(row, threads, said) for row in rows if held_in(row, record)],
        "chat": [
            peer.outgoing_message(message, threads, said, uids) for message in messages if message["thread"] in opened
        ],
        "ticks": ticks,
    }


def state_digest(state):
    """One string standing for a review as it travels, which two desks compare before sending it whole."""
    return peer.digest([*state["rows"], *state["chat"], {"uid": "ticks", **state["ticks"]}])


def heard_of(state):
    """Move the clock on to the latest moment another desk wrote anything at, so what is written here next is later."""
    stamps = [
        at
        for item in (
            *state["rows"],
            *state["chat"],
            *(answer for row in state["rows"] for answer in row.get("replies", ())),
        )
        for at in (item.get("born"), *(item.get("clock") or {}).values())
        if at
    ]
    stamps += [at for _, at in state["ticks"].values() if at]
    CLOCK.observe(max(stamps, default=""))


class Merge(NamedTuple):
    """One merge of a review with another desk: what this desk held of it as it travels, the threads and the messages
    of the two copies merged, and how this desk numbers them (see `Numbering`)."""

    ours: dict
    rows: list
    chat: list
    numbers: "Numbering"


class Numbering(NamedTuple):
    """How this desk numbers what a merge holds, by uid: every thread and every message of the chat, the ones new to
    this desk included, which are numbered before anything is read back so a reference to one reads as its number."""

    threads: dict
    said: dict
    fresh_rows: dict
    fresh_said: dict


def numbered(rows, messages, merged_rows, merged_chat):
    """Number what a merge brings that this desk does not hold yet, next to everything it does (see `Numbering`)."""
    by_uid = {row["uid"] for row in rows}
    said_uids = {message["uid"] for message in messages}
    seq = max((row.get("seq", 0) for row in rows), default=0)
    number = max((message["id"] for message in messages), default=0)
    fresh_rows = {item["uid"]: (seq := seq + 1) for item in merged_rows if item["uid"] not in by_uid}
    fresh_said = {item["uid"]: (number := number + 1) for item in merged_chat if item["uid"] not in said_uids}
    threads = {row["uid"]: str(row["seq"]) for row in rows} | {uid: str(at) for uid, at in fresh_rows.items()}
    said = {message["uid"]: str(message["id"]) for message in messages}
    said |= {uid: str(at) for uid, at in fresh_said.items()}
    return Numbering(threads, said, fresh_rows, fresh_said)


def rows_taken(record, rows, merge):
    """Write the threads of a merge into the log, and answer with the threads that changed and who changed each.

    A thread this desk holds keeps what it alone knows of it: its number, its batch, its news cursor and the names it
    files its review under. One that is new is numbered here and filed under this desk's names for the review.
    """
    by_uid = {row["uid"]: row for row in rows}
    was = {item["uid"]: item for item in merge.ours["rows"]}
    numbers = merge.numbers
    group = max((row.get("batch", 0) for row in rows), default=0) + 1
    changed = []
    for item in merge.rows:
        row = peer.incoming_row(item, numbers.threads, numbers.said)
        held = by_uid.get(item["uid"])
        if held is None:
            branch = record.get("branch") or record["ref"]
            row.update(seq=numbers.fresh_rows[item["uid"]], batch=group, review=record["key"], branch=branch)
            rows.append(row)
            changed.append((row, row.get("who") or READER))
            continue
        row.update({key: held[key] for key in ("seq", "batch", "event", "eventBy", "review", "branch") if key in held})
        events = {answer["uid"]: answer.get("event") for answer in held.get("replies") or ()}
        for answer in row.get("replies") or ():
            if events.get(answer["uid"]):
                answer["event"] = events[answer["uid"]]
        if item != was.get(item["uid"]):
            before = {answer["uid"] for answer in held.get("replies") or ()}
            added = [answer for answer in row.get("replies") or () if answer["uid"] not in before]
            changed.append((held, (added[-1].get("who") if added else None) or READER))
        held.clear()
        held.update(row)
    # A thread brought back from the pull request that turned out to be one written on a desk is folded into it.
    kept = {item["uid"] for item in merge.rows}
    rows[:] = [row for row in rows if not held_in(row, record) or row["uid"] in kept]
    for row, by in changed:
        touched(rows, row, by)
    return changed


def messages_taken(record, messages, merge, event):
    """Write the messages of a merge into the chat, each new or changed one stamped as news on the shared cursor, which
    stands at `event`."""
    by_uid = {message["uid"]: message for message in messages}
    was = {item["uid"]: item for item in merge.ours["chat"]}
    numbers = merge.numbers
    ids = {uid: int(at) for uid, at in numbers.said.items()}
    for item in merge.chat:
        message = peer.incoming_message(item, numbers.threads, numbers.said, ids)
        held = by_uid.get(item["uid"])
        if held is None:
            message["id"] = numbers.fresh_said[item["uid"]]
            if message["thread"] is None:
                message["thread"] = message["id"]
            if message["thread"] == message["id"]:
                message["review"] = record["key"]
            event += 1
            message["event"] = event
            messages.append(message)
            continue
        message.update({key: held[key] for key in ("id", "thread", "event", "review") if key in held})
        # A report pinned here stays the file it was pinned from: what came back is the word that it was pinned.
        if (held.get("report") or {}).get("key"):
            message["report"] = held["report"]
        if item != was.get(item["uid"]):
            event += 1
            message["event"] = event
        held.clear()
        held.update(message)


def ticks_taken(record, theirs):
    """Write which files of a review another desk has read, each tick or untick standing where it is the later one."""
    marks, clocks = read_ticks(), read_json(TICK_CLOCKS)
    for path, (mark, at) in theirs["ticks"].items():
        key = f"{record['key']} {path}"
        if at > clocks.get(key, ""):
            clocks[key] = at
            if mark is None:
                marks.pop(key, None)
            else:
                marks[key] = mark
    gen_diff_data.write_whole(TICK_CLOCKS, json.dumps(clocks, indent=1, sort_keys=True))
    write_ticks(marks, merging=True)


def taken_together(record, theirs, name):
    """Merge what another desk holds of a review into what this one holds, and write it.

    Whatever is new to this desk is numbered here, as anything written here is, and is news to every watch: the reader
    on another device and the agents of another machine are somebody else, as the reader here is. The references a text
    makes are read back as this desk's own numbers. Anything that merging changes is written as it was stamped where
    it was written, never as a write of this desk's own.
    """
    heard_of(theirs)
    with CHANGING:
        rows, messages = read_notes(), read_chat()
        now = CLOCK.now()
        ours = held_state(record, rows, messages)
        merged_rows = peer.merged_all(ours["rows"], theirs["rows"], now, revived_by=name)
        merged_chat = peer.merged_all(ours["chat"], theirs["chat"], now)
        numbers = numbered(rows, messages, merged_rows, merged_chat)
        merge = Merge(ours, merged_rows, merged_chat, numbers)
        changed = rows_taken(record, rows, merge)
        messages_taken(record, messages, merge, latest_event(rows))
        write_chat(messages, merging=True)
        ticks_taken(record, theirs)
        write_notes(rows, merging=True)
    if changed or numbers.fresh_said:
        print(f"PEER took {len(changed)} thread(s) and {len(numbers.fresh_said)} message(s) from {name}", flush=True)


def carried_files(state):
    """The files kept beside the log that a review held with another desk carries, by the name they are kept under."""
    items = [*state["rows"], *state["chat"]]
    items += [answer for row in state["rows"] for answer in row.get("replies") or ()]
    items += [said for item in list(items) for said in item.get("edits") or ()]
    return {image["file"] for item in items for image in item.get("images") or () if image.get("file")}


def asked_of_peer(url, token, route, body=None, *, timeout=20):
    """Ask another desk something, proving the right to with its key: its answer, or an OSError when it gives none."""
    request = urllib.request.Request(
        f"{url.rstrip('/')}{route}",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="GET" if body is None else "POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as answer:
        said = json.loads(answer.read() or b"null")
    if isinstance(said, dict) and said.get("ok") is False:
        raise OSError(said.get("error") or "the host refused it")
    return said


def code_sent(record):
    """Send a local review's code to its host, its work on disk included, and answer with what the host now files the
    review under.

    Only what the host lacks travels: the commits from where the branch forked from its base, when the host holds that
    commit, which it is asked about first, and the whole history otherwise.
    """
    root, ref = record["root"], record["ref"]
    tip = peer.snapshot(root, ref)
    fork = peer.git(root, "merge-base", record["base"], tip)
    asked = asked_of_peer(record["url"], record["token"], "/peer/holds", {"commits": [fork]})
    data = peer.bundled(root, tip, fork if asked["holds"].get(fork) else None)
    order = {"key": record["key"], "ref": ref, "fork": fork, "bundle": data, "pr": record.get("pull"), "desk": DESK_ID}
    return asked_of_peer(record["url"], record["token"], "/peer/attach", order, timeout=600)["review"]


def duplicate_settled(reviewed, dupe, login, repo):
    """Take one duplicate off the pull request unless somebody answered after it there: answer with "cleared", "kept",
    or None when GitHub refused the deletion and it is to be tried again."""
    thread = next(
        (
            thread
            for thread in reviewed.threads
            if any(node["databaseId"] == dupe.get("prComment") for node in thread["comments"]["nodes"])
        ),
        None,
    )
    said = thread["comments"]["nodes"] if thread else []
    place = next((at for at, node in enumerate(said) if node["databaseId"] == dupe.get("prComment")), None)
    if place is None:
        return "cleared"
    if any(author_of(node) != login for node in said[place + 1 :]):
        return "kept"
    went, _ = delete_comment(repo, dupe["prComment"])
    return "cleared" if went else None


def duplicates_cleared(record):
    """Take off the pull request what two desks each posted of one remark or reply while they could not reach each
    other, keeping the earlier post (see `peer.posted_together`).

    A duplicate somebody has answered on the pull request stays, since taking it off would take the answer's context
    with it: it is marked as kept, which the page says. A duplicate GitHub no longer holds is cleared as it is.
    """
    with CHANGING:
        rows = [row for row in read_notes() if held_in(row, record)]
    owing = [row for row in rows if any(item.get("dupes") for item in (row, *(row.get("replies") or ())))]
    if not owing:
        return
    login = reader()
    settled = {}
    for row in owing:
        reviewed, _ = review_threads(row.get("prRepo"), row.get("prNumber"))
        if reviewed is None:
            continue
        for item in (row, *(row.get("replies") or ())):
            for dupe in item.get("dupes") or ():
                if not dupe.get("kept"):
                    settled[dupe["prNode"]] = duplicate_settled(reviewed, dupe, login, row["prRepo"])
    settled = {node: how for node, how in settled.items() if how}
    if not settled:
        return
    with changing() as fresh:
        for item in [item for row in fresh for item in (row, *(row.get("replies") or ()))]:
            dupes = item.pop("dupes", None) or []
            cleared = {dupe["prNode"] for dupe in dupes if settled.get(dupe.get("prNode")) == "cleared"}
            kept = [
                {**dupe, "kept": True} if settled.get(dupe["prNode"]) == "kept" else dupe
                for dupe in dupes
                if dupe["prNode"] not in cleared
            ]
            if kept:
                item["dupes"] = kept
            if cleared:
                item["dupesCleared"] = sorted({*item.get("dupesCleared", ()), *cleared})
    print(f"DUPLICATES {sum(how == 'cleared' for how in settled.values())} taken off the pull request", flush=True)


def kept_with_host(key, record):
    """Bring one review held with a host up to date with it, both ways: its code when it is local work that moved on,
    then everything written about it, then the files any of that carries."""
    url, token = record["url"], record["token"]
    if record.get("ref"):
        marked = gen_diff_data.stamp(record["root"], record["base"], [record["ref"]])
        if marked != record.get("sent"):
            record["remote"] = code_sent(record)
            record["sent"] = marked
            with CHANGING:
                held = read_json(PEERS)
                held[key] = record
                gen_diff_data.write_whole(PEERS, json.dumps(held, indent=1, sort_keys=True))
    state = held_state(record)
    here = state_digest(state)
    remote = urllib.parse.quote(record["remote"], safe="")
    if record.get("agreed") == here:
        there = asked_of_peer(url, token, f"/peer/digest?review={remote}")["digest"]
        if there == here:
            return
    answer = asked_of_peer(
        url, token, "/peer/exchange", {"review": record["remote"], "name": peer.desk_name(), **state}
    )
    taken_together(record, answer, answer.get("name") or "the host")
    for file in answer.get("missing") or ():
        if (MEDIA / file).is_file():
            request = urllib.request.Request(
                f"{url.rstrip('/')}/media?name={urllib.parse.quote(file)}",
                data=(MEDIA / file).read_bytes(),
                headers={"Content-Type": "application/octet-stream"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=300):
                pass
    state = held_state(record)
    for file in sorted(carried_files(state)):
        if not (MEDIA / file).is_file():
            with urllib.request.urlopen(f"{url.rstrip('/')}/media/{urllib.parse.quote(file)}", timeout=300) as got:
                attached(file, got.read())
    duplicates_cleared(record)
    record["agreed"] = state_digest(held_state(record))
    with CHANGING:
        held = read_json(PEERS)
        if key in held:
            held[key] = record
            gen_diff_data.write_whole(PEERS, json.dumps(held, indent=1, sort_keys=True))


def keep_with_hosts():
    """Keep every review held with a host up to date with it, for as long as the desk runs.

    Woken by every write here and every few seconds otherwise, which is how what is written on the host reaches this
    desk. A host that does not answer is left alone for a while, and nothing is lost meanwhile: both sides keep what
    they wrote until the next time they reach each other.
    """
    resting = {}
    while True:
        PEERING.wait(timeout=PEER_EVERY)
        PEERING.clear()
        for key, record in read_json(PEERS).items():
            if time.monotonic() < resting.get(key, 0):
                continue
            try:
                kept_with_host(key, record)
            except (OSError, RuntimeError, ValueError, KeyError) as trouble:
                resting[key] = time.monotonic() + PEER_RESTING
                PEER_STATUS[key] = {**PEER_STATUS.get(key, {}), "ok": False, "error": str(trouble)[:300]}
                continue
            resting.pop(key, None)
            PEER_STATUS[key] = {"ok": True, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "url": record["url"]}


class Handler(BaseHTTPRequestHandler):
    # Who is making the request, for a request that writes to the log or asks for an agent's news (see `_author`).
    author = None

    def _send(self, code, body=b"", kind="text/plain; charset=utf-8", headers=()):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, payload, code=200):
        self._send(code, json.dumps(payload).encode(), "application/json")

    def _body(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length) or b"{}")

    def _author(self):
        """Who is making this request, and why nobody is when it says nothing the desk can take.

        The reader is whoever holds the key the page was served with. An agent is anyone naming itself in the
        `X-Desk-Agent` header with a name that stands for nobody else.
        """
        cookies = http.cookies.SimpleCookie()
        with contextlib.suppress(http.cookies.CookieError):
            cookies.load(self.headers.get("Cookie", ""))
        held = cookies.get(READER_COOKIE)
        if held is not None and hmac.compare_digest(held.value, reader_key()):
            return READER, ""
        name = (self.headers.get("X-Desk-Agent") or "").strip()
        if not name:
            return None, "say who is writing: an agent names itself with --as <name>, or in the X-Desk-Agent header"
        if not AGENT_NAME.fullmatch(name):
            return None, f"{name!r} cannot name an agent: letters, digits, '.', '_' and '-', at most 40 of them"
        if name.lower() in (READER, GITHUB, DESK, reader().lower()):
            return None, f"{name!r} already stands for someone other than an agent"
        return f"agent:{name}", ""

    def _peer_allowed(self):
        """Whether a request of another desk carries this desk's key, answered with a refusal when it does not."""
        given = self.headers.get("Authorization") or ""
        if hmac.compare_digest(given.encode(), f"Bearer {peer_key()}".encode()):
            return True
        self._json({"ok": False, "error": "that is not this desk's key: ask its host for the one it printed"}, 403)
        return False

    def do_GET(self):
        route = urlparse(self.path)
        query = parse_qs(route.query)
        path = route.path.rstrip("/")
        # What the desk holds and nothing else, answered as it is asked for: which run of the desk is answering, since
        # a watch armed against one that has been restarted is reading a page and a wording that no longer exist, and
        # which files have been read, since a tick outlives the browser it was made in, and how far the diffs being
        # collected have got, which a page waiting on them shows.
        held = {
            "/serving": lambda: {"desk": SERVING},
            "/reviewed": lambda: {"marks": read_ticks()},
            "/progress": lambda: dict(gen_diff_data.COLLECTING),
            "/watching": lambda: {"agents": watching()},
            "/chat": lambda: {"messages": files_named(timed_reports(read_chat()))},
            "/desks": lambda: {"desks": running_desks(), "port": PORT, "homePort": HOME_PORT},
            "/peers": lambda: {"peers": peers_held()},
        }
        # What is answered from the arguments it is asked with.
        asked = {
            "/lines": self._lines,
            "/semantic": self._semantic,
            "/news": self._news,
            "/heard": self._heard,
            "/chat/export": self._export,
            "/unfurl": self._unfurl,
            "/file": self._file,
            "/peer/digest": self._peer_digest,
        }
        # What is answered from the rest of its path: a file a comment carries, a file of a report pinned in the chat.
        prefixed = next(
            (
                (prefix, serving)
                for prefix, serving in (("/media/", self._kept), ("/report/", self._report), ("/vendor/", self._vendor))
                if path.startswith(prefix)
            ),
            None,
        )
        if path in ("", "/index.html"):
            print(f"PAGE served to {self.headers.get('User-Agent', '?')}", flush=True)
            # Sent as it was last built, at once: collecting a long branch takes seconds, and a page held back that
            # long shows nothing at all. The page then brings itself up to date (see 'freshen' in the template). The
            # cookie is what makes every request of the page the reader's, and it lasts as long as a page can stay
            # open, since one restored by a browser coming back is not asked for again.
            key = f"{READER_COOKIE}={reader_key()}; Path=/; Max-Age=31536000; SameSite=Strict; HttpOnly"
            # A host nothing has been attached to yet has no review to lay out, which the page is never without.
            page = (
                WAITING_PAGE if Serving.is_host and not (Serving.source and Serving.source.refs) else PAGE.read_bytes()
            )
            self._send(200, page, "text/html; charset=utf-8", headers=(("Set-Cookie", key),))
        elif path in held:
            self._json(held[path]())
        elif path == "/data":
            self._send(200, DATA.read_bytes(), "application/json")
        elif path == "/refs":
            root = query.get("dir", ["."])[0]
            base = query.get("base", ["upstream/main"])[0]
            upstream = gen_diff_data.canonical_repo(root)
            pulls = gen_diff_data.pull_requests(root, upstream) if upstream else []
            self._json(
                {
                    "root": gen_diff_data.run(root, "rev-parse", "--show-toplevel").strip(),
                    "current": gen_diff_data.run(root, "rev-parse", "--abbrev-ref", "HEAD").strip(),
                    "upstream": upstream,
                    "refs": gen_diff_data.ahead_refs(root, base),
                    "pulls": sorted(pulls, key=lambda row: -row["number"]),
                }
            )
        elif path == "/state":
            source = Serving.source
            marked = gen_diff_data.stamp(source.root, source.base, source.refs) if source else None
            # The source, and not only the stamp it hashes to: an agent about to serve has to tell a desk showing
            # another review from one showing the review it is itself here for, which a stamp alone cannot say.
            self._json(
                {
                    "stamp": marked,
                    "decor": Serving.decor,
                    "desk": gen_diff_data.RUNNING,
                    # Whether the tool on disk has moved on from what this desk is running, which is a restart owed
                    # rather than a reload: the page it renders comes from the newer files, and asks this one for
                    # endpoints it has never had.
                    "stale": gen_diff_data.desk_version() != gen_diff_data.RUNNING,
                    "source": source._asdict() if source else None,
                    "startedBy": Serving.started_by,
                    "peers": peers_held(),
                }
            )
        elif path in asked:
            asked[path](query)
        elif prefixed:
            prefixed[1](route.path[len(prefixed[0]) :])
        elif path == "/favicon.ico":
            self._send(204)
        elif path == "/comments":
            since = int(query.get("since", ["0"])[0])
            event = int(query.get("event", ["0"])[0])
            rows = read_notes()
            if event:
                self._json([row for row in rows if row.get("event", 0) > event])
            else:
                self._json([row for row in rows if row.get("seq", 0) > since])
        else:
            self._send(404)

    def _watcher(self):
        """The agent asking about its watch, or None once the request has been refused for naming none."""
        self.author, refused = self._author()
        if self.author is None or self.author == READER:
            self._json({"ok": False, "error": refused or "news is what an agent waits for"}, 403)
            return None
        return self.author

    def _gone(self):
        """Whether whoever asked has hung up, which a request held open learns only by looking at its connection."""
        readable, _, _ = select.select([self.connection], [], [], 0)
        if not readable:
            return False
        try:
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def _heard(self, query):
        """Where the asking agent last stopped watching the reviews it names, and whether the desk restarted since."""
        if self._watcher() is None:
            return
        stopped = heard_up_to(self.author, heard_as(query)) or {}
        self._json({"event": stopped.get("event"), "restarted": stopped.get("desk", SERVING) != SERVING})

    def _news(self, query):
        """What someone other than the asking agent said past an event, waiting for it when nothing has been said yet.

        That is the comments touched since, and the messages of the chat that wake the agent (see `wakes`).

        Held open until there is some or the wait is over, so an agent blocks on one request rather than asking over and
        over, and counts as watching while it does. What the desk does on its own account is news to nobody. Where the
        agent has heard up to is recorded as it asks and as it is answered, so the next watch it arms carries on from
        there.
        """
        if self._watcher() is None:
            return
        branches = tuple(sorted(query.get("branch", [])))
        since = int(query.get("since", ["0"])[0])
        # A watch on the chat alone hears nothing of the threads of the diff.
        is_chat_only = query.get("chat", [""])[0] == "1"
        kept_as = heard_as(query)
        deadline = time.monotonic() + min(float(query.get("wait", ["0"])[0]), WAIT_LONGEST)
        heard_up_to(self.author, kept_as, since)
        with NEWS:
            WAITING[self.author] = WAITING.get(self.author, 0) + 1
        try:
            while True:
                with NEWS:
                    written = Watch.written
                fresh = [
                    row
                    for row in ([] if is_chat_only else read_notes())
                    if row.get("event", 0) > since
                    and row.get("eventBy") not in (self.author, DESK)
                    and (not branches or row.get("branch") in branches)
                ]
                messages = read_chat()
                threads = chat_threads(messages)
                said = [
                    message for message in messages if message["event"] > since and wakes(message, self.author, threads)
                ]
                left = deadline - time.monotonic()
                if fresh or said or left <= 0:
                    break
                # Asleep only if nothing was written since the log was read, which would otherwise wake nobody, and
                # never long without looking whether the agent is still there: a watch killed while it waits leaves
                # this request behind, which would otherwise take the next word for heard and answer nobody with it.
                with NEWS:
                    if Watch.written == written:
                        NEWS.wait(min(left, 1.0))
                if self._gone():
                    return
        finally:
            with NEWS:
                WAITING[self.author] -= 1
                WAITED[self.author] = time.monotonic()
        if fresh or said:
            heard_up_to(self.author, kept_as, max(item["event"] for item in fresh + said))
        # Each message of the chat goes with the title of its thread, which a message further down does not carry.
        titles = {number: thread[0].get("title", "") for number, thread in threads.items()}
        said = [{**message, "title": titles.get(message["thread"], "")} for message in said]
        self._json({"rows": fresh, "chat": said, "desk": SERVING})

    def _unfurl(self, query):
        """What a link of the chat is shown as, a page of the web or a file on disk named by its absolute path, to the
        page alone, which is the one that shows it."""
        url = query.get("url", [""])[0]
        if self._author()[0] != READER:
            self._send(403)
            return
        given = pathlib.Path(os.path.expanduser(url))
        if given.is_absolute():
            if not given.is_file():
                self._send(404)
                return
            self._json(disk_card(str(given)))
            return
        if not url.startswith(("http://", "https://")):
            self._send(403)
            return
        self._json(unfurl(url))

    def _file(self, query):
        """A file on disk named by an absolute path, to the page alone: shown where a browser shows its kind, saved
        under its own name otherwise, which is how a device reading the desk from elsewhere opens it.

        The page is told it by the cookie it was served, which a page of another site never carries, so nothing but
        this desk's own page is handed a file this way.
        """
        given = pathlib.Path(os.path.expanduser(query.get("path", [""])[0]))
        # Said in words, for a page opened on a phone shows what it is answered and would otherwise stand blank.
        if self._author()[0] != READER:
            self._send(403, b"Files are opened from the desk's own page.\n")
            return
        if not given.is_absolute() or not given.is_file():
            self._send(404, f"Nothing at {given} on the machine the desk runs on.\n".encode())
            return
        # Code, logs, data and words are shown as the plain text they are: saved instead, a phone opens a blank page for
        # them. A page of HTML stays saved, since shown here it would run on the desk's own address.
        is_text = given.suffix.lower() in (LINED | WORDED) - {".html", ".htm"}
        kind = "text/plain; charset=utf-8" if is_text else SHOWABLE.get(given.suffix.lower())
        saved = f"attachment; filename*=UTF-8''{quote(given.name)}"
        self.send_response(200)
        self.send_header("Content-Type", kind or "application/octet-stream")
        self.send_header("Content-Length", str(given.stat().st_size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if kind is None:
            self.send_header("Content-Disposition", saved)
        self.end_headers()
        # Streamed rather than read whole: what a message names may be far larger than anything a comment carries.
        with given.open("rb") as held:
            shutil.copyfileobj(held, self.wfile)

    def _open(self):
        """Open a file or a folder on disk with the application this machine opens its kind with, or show it in its
        folder where opening it would run it, for the page alone and for a page on this machine alone.

        A page read from another device (through the tailnet) is answered no: opening there means saving it, which
        '/file' does. Which machine the page stands on is told by the address it reached the desk at.
        """
        given = pathlib.Path(os.path.expanduser(str(self._body().get("path") or "")))
        host = self.headers.get("Host", "").rsplit(":", 1)[0]
        if self._author()[0] != READER or host not in LOOPBACK:
            self._send(403)
            return
        if not given.is_absolute() or not given.exists():
            self._json({"ok": False, "error": f"nothing at {given}"})
            return
        # A folder may be entered, which is what its execute bit says, and is opened all the same.
        is_runnable = given.suffix.lower() in RUNNABLE or (given.is_file() and os.access(given, os.X_OK))
        shown = [*OPENER, "-R", str(given)] if sys.platform == "darwin" else [*OPENER, str(given.parent)]
        try:
            # A kind no application of this machine opens is shown in its folder as well, where it can be dealt with,
            # rather than nothing happening. The opener says so by failing, which it does at once; one still running
            # after a moment has opened it.
            failed = False
            if not is_runnable:
                opening = subprocess.Popen([*OPENER, str(given)], start_new_session=True, stderr=subprocess.DEVNULL)
                try:
                    failed = opening.wait(timeout=OPEN_WAIT) != 0
                except subprocess.TimeoutExpired:
                    failed = False
            if is_runnable or failed:
                subprocess.Popen(shown, start_new_session=True)
        except OSError as error:
            self._json({"ok": False, "error": f"nothing opens files here: {error}"})
            return
        self._json({"ok": True, "revealed": is_runnable or failed})

    def _export(self, query):
        """One thread of the chat as plain text, which is what an agent keeps of a conversation or reads back later."""
        wanted = query.get("thread", [""])[0]
        thread = chat_threads(read_chat()).get(int(wanted) if wanted.isdigit() else None)
        if thread is None:
            self._send(404, f"no chat thread numbered {wanted}".encode())
            return
        self._send(200, chat_export(thread).encode(), "text/markdown; charset=utf-8")

    def _chat(self):
        """Say something in a thread of the chat, or open a thread with a title and its first message.

        Numbered as the comments are, in a sequence of its own, and stamped on the log's event cursor so a watch hears
        it in order with everything else.
        """
        order = self._body()
        text = (order.get("text") or "").strip()
        title = " ".join((order.get("title") or "").split())
        if not text:
            self._json({"ok": False, "error": "an empty message says nothing"})
            return
        with CHANGING:
            messages = read_chat()
            threads = chat_threads(messages)
            number = max((message["id"] for message in messages), default=0) + 1
            thread = order.get("thread")
            if thread is None and not title:
                refused = "a new thread needs a title, which is what it is found by"
            elif thread is not None and thread not in threads:
                refused = f"no chat thread numbered {thread}"
            # A message answers one of its own thread, which is where it is read under.
            elif order.get("on") is not None and order["on"] not in {
                said["id"] for said in threads.get(thread, ()) if not said.get("deleted")
            }:
                refused = f"no message #{order['on']} in that thread to answer"
            else:
                refused = ""
            if refused:
                self._json({"ok": False, "error": refused})
                return
            said = {
                "id": number,
                "thread": number if thread is None else thread,
                "who": self.author,
                "text": text,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "event": latest_event(read_notes()) + 1,
            }
            if thread is None:
                said["title"] = title
                # The review it is opened under, which decides whether it goes to that review's host (see `peer`).
                if order.get("review"):
                    said["review"] = str(order["review"])
            if order.get("on") is not None:
                said["on"] = order["on"]
            pinned = threads.get(said["thread"], ())
            refused = pin_report(said, str(order["report"]), pinned) if order.get("report") else ""
            if refused:
                self._json({"ok": False, "error": refused})
                return
            if order.get("images"):
                said["images"] = carried(order)
            messages.append(said)
            write_chat(messages)
        told()
        print(f"CHAT [{said['thread']}] {said['who']}: {' '.join(text.split())}", flush=True)
        self._json({"ok": True, "id": said["id"], "thread": said["thread"]})

    def _chat_change(self, order, change):
        """Change one message of the chat, as `change` does to it and the list it stands in, for whoever said it or the
        reader, who keeps the desk.

        Answer with what is refused, or nothing once it is done and written.
        """
        with CHANGING:
            messages = read_chat()
            found = next((message for message in messages if message["id"] == order.get("id")), None)
            if found is None or found.get("deleted"):
                return f"no message #{order.get('id')} to change"
            if self.author != READER and found["who"] != self.author:
                return f"message #{found['id']} is {spoken_name(found['who'])}'s word, theirs or the reader's to change"
            change(found, messages)
            write_chat(messages)
        told()
        return ""

    def _chat_edit(self):
        """Reword a message of the chat, keeping each earlier wording, as a comment keeps its own."""
        order = self._body()
        text = (order.get("text") or "").strip()
        if not text:
            self._json({"ok": False, "error": "an empty message says nothing"})
            return

        def reword(said, messages):
            said.setdefault("edits", []).append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "text": said["text"]})
            said["text"] = text

        refused = self._chat_change(order, reword)
        self._json({"ok": not refused, **({"error": refused} if refused else {})})

    def _chat_pin(self):
        """Pin a message of the chat over its thread, or take the pin off, which is anybody's to do: a pin says what the
        thread is to be read for, and whoever reads it may say so."""
        order = self._body()
        with CHANGING:
            messages = read_chat()
            found = next((message for message in messages if message["id"] == order.get("id")), None)
            if found is None or found.get("deleted"):
                self._json({"ok": False, "error": f"no message #{order.get('id')} to pin"})
                return
            source = (found.get("report") or {}).get("source")
            # A report keeps one pin in its thread, whichever message carries it: taking it off takes off every pin it
            # was given, ones made before a thread kept one per report included, and putting it back moves it there.
            for other in messages:
                is_same = other["thread"] == found["thread"] and (other.get("report") or {}).get("source") == source
                if source and is_same:
                    other["pinned"] = False
            found["pinned"] = bool(order.get("pinned"))
            write_chat(messages)
        told()
        self._json({"ok": True})

    def _chat_react(self):
        """Give or take back a reaction on a message of the chat, as whoever asks, which is anybody's to do.

        Kept as a comment keeps its own, by kind: how many gave it and who.
        """
        order = self._body()
        content = order.get("content")
        if content not in REACTIONS:
            self._json({"ok": False, "error": f"no reaction {content}: one of {', '.join(REACTIONS)}"})
            return
        with CHANGING:
            messages = read_chat()
            found = next((message for message in messages if message["id"] == order.get("id")), None)
            if found is None or found.get("deleted"):
                self._json({"ok": False, "error": f"no message #{order.get('id')} to react to"})
                return
            reactions = found.setdefault("reactions", {})
            given = [who for who in (reactions.get(content) or {}).get("by", []) if who != self.author]
            if order.get("on"):
                given.append(self.author)
            if given:
                reactions[content] = {"count": len(given), "by": given}
            else:
                reactions.pop(content, None)
            if not reactions:
                del found["reactions"]
            write_chat(messages)
        told()
        self._json({"ok": True})

    def _report(self, rest):
        """A file of a report pinned in the chat: the report itself, or anything in the folder it stands in, which is
        what the report reads its pictures and scripts from.

        Named by the key the pin was given rather than by the reader's cookie: the page shows a report in a frame of an
        origin of its own, which keeps the report's scripts away from the desk and its cookie away from them. A page
        of the report runs under that same sandbox wherever it is opened.
        """
        key, _, inside = rest.partition("/")
        pinned = next(
            (message["report"] for message in read_chat() if (message.get("report") or {}).get("key") == key), None
        )
        if not key or pinned is None:
            self._send(404)
            return
        source = pathlib.Path(pinned["source"])
        folder = source.parent.resolve()
        wanted = (folder / unquote(inside)).resolve() if inside else source.resolve()
        if not wanted.is_file() or not wanted.is_relative_to(folder):
            self._send(404)
            return
        kind = mimetypes.guess_type(wanted.name)[0] or "application/octet-stream"
        # A tab a report opens leaves the sandbox: a site sandboxed, with no storage of its own, breaks.
        allowed = "allow-scripts allow-popups allow-popups-to-escape-sandbox allow-forms"
        sandbox = ("Content-Security-Policy", f"sandbox {allowed}")
        body = wanted.read_bytes()
        # Its pictures fit the width it is read at, a report being as often read in the narrow viewer of the chat: one
        # with no rule of its own showed its figures at their own size, far wider than the viewer. Said first in its
        # head, the rule gives way to any size the report sets, and after its doctype, which nothing may come before.
        if kind == "text/html":
            opening = re.search(rb"<head\b[^>]*>|<!doctype[^>]*>", body, re.IGNORECASE)
            at = opening.end() if opening else 0
            body = body[:at] + REPORT_FIT + body[at:]
        self._send(200, body, kind, headers=(sandbox,))

    def _chat_drop(self):
        """Delete a message of the chat. One that opens its thread, or that answers stand under, leaves a line saying it
        was deleted, so the thread keeps its title and the answers what they answer; any other is gone."""
        order = self._body()

        def delete(said, messages):
            if said["id"] == said["thread"] or any(message.get("on") == said["id"] for message in messages):
                for key in ("text", "images", "edits"):
                    said.pop(key, None)
                said["text"] = ""
                said["deleted"] = True
            else:
                messages.remove(said)

        refused = self._chat_change(order, delete)
        self._json({"ok": not refused, **({"error": refused} if refused else {})})

    def _lines(self, query):
        """A slice of a file at a revision, which is how the page fills the gaps between hunks.

        Work on disk is the one revision that can move under a page, and what a gap is asked in is the numbering of the
        diff the page holds. Anchors are how that is answered per gap: the lines the page has on either side of it, at
        the numbers it has them. Each is looked for where the page says it is and then, failing that, wherever it now
        reads - so work written above the gap, which moves every number below it, still fills. What both anchors must
        agree on is the shift, since that is what says the gap still holds the lines it did; when they cannot, or when
        one of them no longer reads at all, the gap has moved under the reader and this says so rather than answering.

        The answer also says which string the slice starts inside, on each side, so a hunk that grew upward is painted
        from where it now starts (see 'gen_diff_data.string_opening'): the new side at the first line answered, the old
        side at 'oldfrom' in the file at 'oldrev', numbered by the diff since a committed revision moves under nobody.

        Asked with 'ref' in place of 'rev', the file is read from what a refresh would build that branch's diff from:
        the work on disk when the branch is checked out, the ref itself otherwise. A page cannot tell the two apart on
        its own, since what it holds about a branch dates from the scan that built it, and a checkout since then is
        exactly the kind of move a page asks about.
        """
        root = pathlib.Path(query.get("dir", ["."])[0])
        rev = query.get("rev", [""])[0]
        ref = query.get("ref", [""])[0]
        if ref and not rev:
            current = gen_diff_data.run(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
            rev = "" if ref == current else ref
        name = query.get("path", [""])[0]
        old_rev = query.get("oldrev", [""])[0]
        old_from = int(query.get("oldfrom", ["0"])[0])
        anchors = json.loads(query.get("anchors", ["[]"])[0])
        text = gen_diff_data.run(root, "show", f"{rev}:{name}") if rev else (root / name).read_text()
        rows = text.split("\n")
        if rows and rows[-1] == "":
            rows.pop()
        shifts = set()
        for number, held in anchors:
            if 0 < number <= len(rows) and rows[number - 1] == held:
                shifts.add(0)
                continue
            reads = [spot + 1 for spot, row in enumerate(rows) if row == held]
            if not reads:
                self._json({"stale": True, "lines": [], "total": 0})
                return
            shifts.add(min(reads, key=lambda spot: abs(spot - number)) - number)
        if len(shifts) > 1:
            self._json({"stale": True, "lines": [], "total": 0})
            return
        shift = shifts.pop() if shifts else 0
        low = max(1, int(query.get("from", ["1"])[0]) + shift)
        high = min(len(rows), int(query.get("to", [str(len(rows))])[0]) + shift)
        opens = ["", ""]
        if name.endswith(".py"):
            old_text = gen_diff_data.file_text(root, old_rev, name) if old_rev else text
            opens = [gen_diff_data.string_opening(old_text, old_from), gen_diff_data.string_opening(text, low)]
        # Reported in the numbering the page asked in, which is what it lays the lines out at.
        self._json(
            {"total": len(rows), "from": low - shift, "to": high - shift, "lines": rows[low - 1 : high], "opens": opens}
        )

    def _semantic(self, query):
        """The files named, read at both revisions and lined up by statement (see 'semantic.align').

        Matching runs across every file at once, which is what lets a function moved from one file to another be found,
        so a view asks for all its Python files in one request. What it answers is kept by what the files read: the
        same texts are answered again at once, while work saved on disk, which changes them, is lined up afresh.
        """
        root = pathlib.Path(query.get("dir", ["."])[0])
        old_rev = query.get("oldrev", [""])[0]
        rev = query.get("rev", [""])[0]
        texts = {
            name: (gen_diff_data.file_text(root, old_rev, name), gen_diff_data.file_text(root, rev, name))
            for name in query.get("path", [])
        }
        said = hashlib.sha1(json.dumps(texts, sort_keys=True).encode()).hexdigest()
        with ALIGNING:
            files = ALIGNED.pop(said, None)
            if files is None:
                files = semantic.align(texts)
            ALIGNED[said] = files
            while len(ALIGNED) > ALIGNED_KEPT:
                ALIGNED.pop(next(iter(ALIGNED)))
        self._json({"files": files})

    def _vendor(self, rest):
        """A file of the libraries the desk carries, which the page loads only when it needs them: KaTeX and its fonts,
        for the math a message writes. Kept beside the desk, so a review reads the same with the network gone, and read
        from that folder alone."""
        held = (VENDOR / unquote(rest)).resolve()
        if not held.is_relative_to(VENDOR) or not held.is_file():
            self._send(404)
            return
        kind = mimetypes.guess_type(held.name)[0] or "application/octet-stream"
        self._send(200, held.read_bytes(), kind)

    def _kept(self, file):
        """One file a comment carries, as the page asks for it.

        Read by the name it is kept under and no other: a name carrying a path of its own would reach whatever the desk
        can read, and every file here is named by the digest of what it holds.
        """
        where = MEDIA / pathlib.PurePosixPath(file).name
        if not where.is_file():
            self._send(404)
            return
        # What a page shows is served to be shown; anything else a message of the chat carries is served to be saved,
        # so nothing kept here is ever run as a page of this desk.
        kind = SHOWABLE.get(where.suffix.lower())
        if kind is None:
            self._send(
                200, where.read_bytes(), "application/octet-stream", headers=(("Content-Disposition", "attachment"),)
            )
            return
        self._send(200, where.read_bytes(), kind)

    def _media(self):
        """Keep the file a reviewer pasted, dropped or picked into a box, and answer with what it is called here.

        The bytes arrive as the body and the name they came under in the query, since what a page holds is a file
        rather than a form. Kept as it is offered rather than as the comment is sent: a reviewer sees at once that the
        screenshot is on the desk, and the comment it goes into carries nothing but its name.
        """
        query = parse_qs(urlparse(self.path).query)
        name = query.get("name", ["attachment"])[0]
        length = int(self.headers.get("Content-Length", 0))
        # Refused on the length it declares, before it is read: nothing GitHub would turn away is carried into memory
        # first.
        if length > CAPS["video"]:
            self._json({"ok": False, "error": f"{name} is larger than anything GitHub takes"})
            return
        held, trouble = attached(name, self.rfile.read(length))
        if trouble:
            print(f"ATTACH REFUSED {trouble}", flush=True)
            self._json({"ok": False, "error": trouble})
            return
        print(f"ATTACHED {held['file']} <- {name}", flush=True)
        self._json({"ok": True, "image": held})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        routes = {
            "/comments": self._record,
            "/media": self._media,
            "/open": self._open,
            "/reviewed": self._reviewed,
            "/scan": self._scan,
            "/bind": self._bind,
            "/edit": self._edit,
            "/reply": self._reply,
            "/resolve": self._resolve,
            "/drop": self._drop,
            "/react": self._react,
            "/forget": self._forget,
            "/publish": self._publish,
            "/sync": self._sync,
            "/chat": self._chat,
            "/chat/edit": self._chat_edit,
            "/chat/drop": self._chat_drop,
            "/chat/pin": self._chat_pin,
            "/chat/react": self._chat_react,
            "/stop": self._stop,
            "/peers/attach": self._peers_attach,
            "/peers/detach": self._peers_detach,
            "/peer/holds": self._peer_holds,
            "/peer/attach": self._peer_attach,
            "/peer/exchange": self._peer_exchange,
        }
        serving = routes.get(path)
        if serving is None:
            self._send(404)
            return
        # What writes to the log is recorded under its author, so a request naming nobody writes nothing.
        if path in AUTHORED:
            self.author, refused = self._author()
            if self.author is None:
                self._json({"ok": False, "error": refused}, 403)
                return
        if path.startswith("/peer/") and not self._peer_allowed():
            return
        # Attaching sends a review's code wherever it is told, so it is asked for on this machine alone.
        if path.startswith("/peers/") and self.headers.get("Host", "").rsplit(":", 1)[0] not in LOOPBACK:
            self._json({"ok": False, "error": "a review is attached from the machine serving it"}, 403)
            return
        serving()

    def _peers_attach(self):
        """Attach reviews this desk serves to a host, which then holds them with this desk (see `peer`).

        A pull request served by its number is fetched there by its number, as here. A local branch is sent there, its
        work on disk included, and sent again whenever it moves on.
        """
        order = self._body()
        url, token = (order.get("url") or "").rstrip("/"), order.get("token") or ""
        payload = json.loads(DATA.read_text()) if DATA.exists() else {"branches": []}
        attached_now = []
        for wanted in order.get("refs") or [entry["ref"] for entry in payload["branches"]]:
            named = (wanted, wanted.removeprefix("#"))
            entry = next(
                (entry for entry in payload["branches"] if entry["ref"] in named or entry_number(entry) in named), None
            )
            if entry is None:
                self._json({"ok": False, "error": f"{wanted} is not under review here"})
                return
            try:
                record = attached_to(entry, url, token)
            except (OSError, RuntimeError, ValueError, KeyError) as trouble:
                self._json({"ok": False, "error": f"the host did not take {wanted}: {trouble}"})
                return
            with CHANGING:
                held = read_json(PEERS)
                held[record["key"]] = record
                gen_diff_data.write_whole(PEERS, json.dumps(held, indent=1, sort_keys=True))
            attached_now.append({"review": record["key"], "remote": record["remote"]})
            print(f"ATTACHED {record['key']} to {url} as {record['remote']}", flush=True)
        PEERING.set()
        self._json({"ok": True, "attached": attached_now})

    def _peers_detach(self):
        """Stop holding a review with its host. Both keep what they hold of it, and neither hears of the other again."""
        order = self._body()
        with CHANGING:
            held = read_json(PEERS)
            gone = held.pop(order.get("review"), None)
            gen_diff_data.write_whole(PEERS, json.dumps(held, indent=1, sort_keys=True))
        PEER_STATUS.pop(order.get("review"), None)
        if gone is None:
            self._json({"ok": False, "error": f"{order.get('review')} is held with no host"})
            return
        self._json({"ok": True})

    def _peer_digest(self, query):
        """The digest of a review held here for another desk (see `state_digest`), which it compares with its own."""
        if self._peer_allowed():
            record = attached_record(query.get("review", [""])[0])
            self._json({"digest": state_digest(held_state(record)) if record else None})

    def _peer_holds(self):
        """Which of the commits named this desk's repository holds, fetching from its remotes first when it lacks any,
        so a desk sending a review's code sends only what is missing."""
        commits = self._body().get("commits") or []
        root = Serving.source.root if Serving.source else "."
        if not all(peer.holds(root, commit) for commit in commits):
            with contextlib.suppress(RuntimeError):
                peer.git(root, "fetch", "--all", "--quiet")
        self._json({"ok": True, "holds": {commit: peer.holds(root, commit) for commit in commits}})

    def _peer_attach(self):
        """Hold a review another desk attaches here: fetch it by number when it is a pull request served that way, else
        take in the bundle of its code, and serve it beside whatever this desk serves already."""
        order = self._body()
        source = Serving.source
        if source is None:
            self._json({"ok": False, "error": "this desk serves no repository to hold a review in"})
            return
        pull = order.get("pr") or {}
        number = pull.get("number")
        if order.get("bundle"):
            ref = f"refs/diffdesk/peer/{order['desk']}/{order['ref']}"
            try:
                peer.unbundled(source.root, order["bundle"], ref)
            except RuntimeError as trouble:
                self._json({"ok": False, "error": str(trouble)})
                return
            wanted = f"{order['fork']}..{ref}"
            if number:
                gen_diff_data.STACKED[ref] = pull
        elif number:
            ref, wanted = f"refs/diffdesk/pull/{number}", str(number)
        else:
            self._json({"ok": False, "error": "neither code nor a pull request to hold"})
            return
        key = f"#{number}" if number else ref
        with CHANGING:
            held = read_json(ATTACHED)
            held[key] = {"wanted": wanted, "ref": ref, "pr": number, "pull": pull or None, "desk": order.get("desk")}
            gen_diff_data.write_whole(ATTACHED, json.dumps(held, indent=1, sort_keys=True))
        refs = [served for served in source.refs if served != wanted and not served.endswith(f"..{ref}")]
        if number:
            refs = [served for served in refs if served not in (str(number), f"#{number}", f"pr/{number}")]
        _, refused = served_again(Source(source.root, source.base, [*refs, wanted]))
        if refused:
            self._json({"ok": False, "error": refused})
            return
        print(f"HOLDING {key} for {order.get('desk')}", flush=True)
        self._json({"ok": True, "review": key})

    def _peer_exchange(self):
        """Merge what another desk holds of a review into what this one holds, and answer with what the two hold
        together, and which of the files it carries this desk lacks."""
        order = self._body()
        record = attached_record(order.get("review"))
        if record is None:
            self._json({"ok": False, "error": f"{order.get('review')} is not held here: attach it first"})
            return
        theirs = {"rows": order.get("rows") or [], "chat": order.get("chat") or [], "ticks": order.get("ticks") or {}}
        taken_together(record, theirs, order.get("name") or "another device")
        state = held_state(record)
        missing = sorted(file for file in carried_files(theirs) if not (MEDIA / file).is_file())
        self._json({**state, "ok": True, "missing": missing, "name": peer.desk_name()})

    def _stop(self):
        """Stop serving, once the answer is on its way out.

        Shutting down blocks until every request in flight is answered, this one included, so it is asked for from a
        thread of its own and this handler is left to finish.
        """
        self._json({"ok": True})
        (DESKS / f"{PORT}.json").unlink(missing_ok=True)
        threading.Thread(target=Serving.server.shutdown, daemon=True).start()

    def _reviewed(self):
        """Record which files have been read, and which have been unticked.

        Marks arrive as `<review> <path>` against the digest of the diff they were read at, and dropped keys as a list.
        A page that has been reading offline sends whatever it kept, which is how a browser's own copy is carried up.

        Dropped first and set second, so a page settling which name a file's tick is filed under can name every key it
        is replacing and the one it wants kept in the same request.
        """
        order = self._body()
        with CHANGING:
            marks = read_ticks()
            for gone in order.get("drop") or []:
                marks.pop(gone, None)
            marks.update(order.get("marks") or {})
            write_ticks(marks)
        set_marks = order.get("marks") or {}
        print(f"REVIEWED {len(set_marks)} set, {len(order.get('drop') or [])} dropped, {len(marks)} held", flush=True)
        self._json({"ok": True, "marks": marks})

    def _scan(self):
        """Rebuild the payload for the requested repository, base and refs, and rebuild the page around it."""
        order = self._body()
        # A refresh names no source and collects again whatever the desk is serving, so a page built on a source that
        # has been replaced since loads the one in place instead of putting its own back.
        serving = Serving.source
        if order.get("dir") or serving is None:
            root = order.get("dir") or "."
            base = order.get("base") or "upstream/main"
            refs = [ref for ref in (order.get("refs") or []) if ref]
            gen_diff_data.STACKED.update(order.get("stacked") or {})
        else:
            root, base, refs = serving.root, serving.base, list(serving.refs)
        print(f"SCAN {root} {base} {refs or '(every branch ahead)'}", flush=True)
        payload, refused = served_again(Source(root, base, refs))
        if refused:
            self._json({"ok": False, "error": refused})
            return
        self._json({"ok": True, "data": payload})

    def _record(self):
        body = self._body()
        # A batch names whether it is bound for GitHub; a bare list, or a lone comment, is the batch of one.
        if isinstance(body, dict) and "comments" in body:
            batch, bound = body["comments"], bool(body.get("github"))
        else:
            batch, bound = (body if isinstance(body, list) else [body]), False
        with changing() as rows:
            seq = max((row.get("seq", 0) for row in rows), default=0)
            group = max((row.get("batch", 0) for row in rows), default=0) + 1
            for note in batch:
                seq += 1
                # A remark is its author's, whatever the request says: the reader's names nobody, an agent's names the
                # agent, and any other author is one a sync brings back from the pull request.
                note.pop("who", None)
                if self.author != READER:
                    note["who"] = self.author
                # When it was written, where the writer did not say: a comment recorded through the API carries no
                # stamp of its own, and a thread with no time on it can say when nothing it holds was said.
                note.setdefault("at", time.strftime("%Y-%m-%d %H:%M:%S"))
                note["seq"] = seq
                note["batch"] = group
                note["state"] = "open"
                note["github"] = "pending" if bound else "none"
                note["replies"] = []
                rows.append(note)
                touched(rows, note, self.author)
        print(f"BATCH {group}: {len(batch)} comment(s) submitted{', bound for GitHub' if bound else ''}", flush=True)
        for note in batch:
            span = str(note.get("line", "?"))
            if note.get("endLine") and note["endLine"] != note.get("line"):
                span += f"-{note['endLine']}"
            text = " ".join(str(note.get("text", "")).split())
            files = "".join(f" +{image['file']}" for image in note.get("images") or ())
            print(f"  COMMENT [{note['seq']}] {note.get('path', '?')}:{span} :: {text}{files}", flush=True)
        self._json({"ok": True, "batch": group, "seq": seq, "seqs": [note["seq"] for note in batch]})

    def _bind(self):
        """Turn recorded comments towards the pull request, or back to local only.

        A comment is often written before deciding whether it should go out, and a refusal or a change of mind should
        not need the comment to be written again, so the decision stays changeable for as long as it has not landed.
        """
        order = self._body()
        wanted = set(order.get("seq") or [])
        bound = bool(order.get("github", True))
        turned = 0
        with changing() as rows:
            for row in rows:
                if row.get("seq") not in wanted or row.get("github") == "posted":
                    continue
                row["github"] = "pending" if bound else "none"
                row.pop("error", None)
                touched(rows, row, DESK)
                if bound and order.get("repo"):
                    # Which pull request it is now headed for, so no other review's sweep picks it up.
                    row["prRepo"], row["prNumber"] = order["repo"], order.get("pr")
                turned += 1
        print(f"BIND {turned} comment(s) {'towards the pull request' if bound else 'back to local only'}", flush=True)
        self._json({"ok": True, "bound": turned})

    def _edit(self):
        """Rewrite a comment, or one of its replies, keeping every earlier wording.

        A reply is named by its place in the thread, which is how the page and a drop already address one, so `reply` 0
        is the first answer and no `reply` at all is the remark that opened the thread. Only what was written here can
        be reworded: a reply carried back from the pull request, and a remark brought in from it, are somebody else's
        word, and rewriting either would put words in their mouth on the one copy everyone reads.
        """
        order = self._body()
        text = (order.get("text") or "").strip()
        if not text:
            self._json({"ok": False, "error": "an empty comment says nothing"})
            return
        index = order.get("reply")
        said, refused = None, None
        with changing() as rows:
            found = next((row for row in rows if row["seq"] == order.get("seq")), None)
            replies = found["replies"] if found is not None else []
            if found is None:
                refused = f"no comment numbered {order.get('seq')}"
            elif index is None and not (written_here(found.get("who")) or found["who"] == reader()):
                refused = f"comment {found['seq']} is {found['who']}'s word, written on the pull request"
            elif index is None:
                said = found
            elif not 0 <= index < len(replies):
                refused = f"comment {found['seq']} has no reply {index}"
            elif not (written_here(replies[index]["who"]) or replies[index]["who"] == reader()):
                refused = f"reply {index} of comment {found['seq']} is {replies[index]['who']}'s word, not this desk's"
            else:
                said = replies[index]
            if said is not None:
                # The files and links it carried stay with the wording that went out with them (see `wordings`).
                kept = {key: said[key] for key in ("images", "xrefs") if said.get(key)}
                earlier = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "text": said["text"], **kept}
                said.setdefault("edits", []).append(earlier)
                said["text"] = text
                # A request that says nothing about files leaves the ones it carries alone, which is what an agent
                # rewording a comment from the command line asks for.
                if "images" in order:
                    said["images"] = carried(order)
                # The pull request keeps the earlier wording until the thread is sent again, which rewrites it there.
                landed = (said["github"] if index is not None else found.get("github")) == "posted"
                if landed:
                    said["editedAfterPost"] = True
                    said.pop("editError", None)
                touched(rows, found, self.author)
        if refused is not None:
            self._json({"ok": False, "error": refused})
            return
        named = "" if index is None else f" reply {index}"
        print(f"EDIT [{found['seq']}]{named} {' '.join(text.split())}", flush=True)
        self._json({"ok": True, "seq": found["seq"], "reply": index, "edits": len(said["edits"])})

    def _reply(self):
        """Add a reply to a comment, from whoever wrote it, or a whisper that stays here. A reply leaves the thread
        open.

        Recorded here and nowhere else: what a thread says reaches the pull request when the reader sends that
        thread, never as a consequence of somebody answering in it. A whisper goes further and never leaves at all: it
        is written for this side of the desk - what to look at again, what an agent is to do - so nothing that decides
        what a thread owes the pull request looks at it.
        """
        order = self._body()
        text = (order.get("text") or "").strip()
        if not text:
            self._json({"ok": False, "error": "an empty reply says nothing"})
            return
        who = self.author
        # What it hangs under: the remark it answers, or one of the words already said in the thread, by its place in
        # it. Nothing that hangs under a whisper can leave either, the pull request holding no such thing to answer.
        on = order.get("on")
        said = {"who": who, "text": text, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "github": "none"}
        if order.get("images"):
            said["images"] = carried(order)
        if on is not None:
            said["on"] = on
        is_whisper = bool(order.get("whisper"))
        with changing() as rows:
            found = next((row for row in rows if row["seq"] == order.get("seq")), None)
            if found is not None:
                said_before = found["replies"]
                if on is not None and not 0 <= on < len(said_before):
                    self._json({"ok": False, "error": f"comment {found['seq']} has nothing said at [{on}]"})
                    return
                if on is not None and said_before[on].get("whisper"):
                    # A reply is never turned into a whisper, nor a whisper into a reply: what is bound for the
                    # pull request cannot hang on something the pull request has never seen.
                    if not is_whisper:
                        self._json({"ok": False, "error": f"[{on}] is a whisper, which the pull request holds none of"})
                        return
                    # A whisper on a whisper carries on where that one stands, so none of them stands inside
                    # another.
                    while on is not None and said_before[on].get("whisper"):
                        on = said_before[on].get("on")
                    said.pop("on", None)
                    if on is not None:
                        said["on"] = on
                if is_whisper:
                    said["whisper"] = True
                # The same words from the same author, right after themselves, are a press repeated while the page
                # looked frozen rather than a second answer: the thread ends with them already and is left as it is.
                repeated = said_before and all(
                    said_before[-1].get(key) == said.get(key) for key in ("who", "text", "whisper", "on", "images")
                )
                if repeated:
                    self._json({"ok": False, "error": f"comment {found['seq']} already ends with these words"})
                    return
                said_before.append(said)
                touched(rows, found, who)
        if found is None:
            self._json({"ok": False, "error": f"no comment numbered {order.get('seq')}"})
            return
        print(f"{'NOTE' if is_whisper else 'REPLY'} [{found['seq']}] {who}: {' '.join(text.split())}", flush=True)
        self._json({"ok": True, "seq": found["seq"], "replies": len(found["replies"])})

    def _resolve(self):
        """Close comments, or reopen them. Anyone may do it, and an answer is kept as a reply of its own."""
        order = self._body()
        wanted = set(order.get("seq") or [])
        answer = (order.get("answer") or "").strip()
        closing = bool(order.get("resolved", True))
        who = self.author
        closed = 0
        with changing() as rows:
            for row in rows:
                if row.get("seq") in wanted:
                    row["state"] = "resolved" if closing else "open"
                    if answer:
                        said = {"who": who, "text": answer, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "github": "none"}
                        if order.get("images"):
                            said["images"] = carried(order)
                        # An answer the thread already ends with, from the same author, is the same answer asked for
                        # twice, as when an agent answers a thread and then closes it with the same words, or asks
                        # again after the desk restarted under it. The thread is closed as asked and says it once.
                        last = row["replies"][-1] if row["replies"] else None
                        repeated = last and all(
                            last.get(key) == said.get(key) for key in ("who", "text", "whisper", "on", "images")
                        )
                        if not repeated:
                            row["replies"].append(said)
                    touched(rows, row, who)
                    closed += 1
        print(f"{'RESOLVED' if closing else 'REOPENED'} {closed} comment(s) by {who}", flush=True)
        self._json({"ok": True, "resolved": closed, "state": "resolved" if closing else "open"})

    def _forget(self):
        """Forget a whisper of a thread, named by its place in it, when nothing stands under it.

        A whisper never left this desk, so nothing has to be asked of the pull request - which is what tells it apart
        from a reply, where a posted one has to be deleted there as well. What may go is the last whisper on what it
        stands on, the remark or one reply, read as the page lays the thread out: a whisper written on a whisper stands
        where that one stands, so letting go of one further up would leave what hangs under it hanging from nothing.
        A reply written after it stands on its own and keeps nothing under the whisper.
        """
        order = self._body()
        seq, at = order.get("seq"), order.get("whisper")
        with changing() as rows:
            found = next((row for row in rows if row["seq"] == seq), None)
            said = (found or {}).get("replies") or []
            is_whisper = isinstance(at, int) and 0 <= at < len(said) and bool(said[at].get("whisper"))
            has_later = is_whisper and any(
                said[index].get("whisper") and stands_on(said, index) == stands_on(said, at)
                for index in range(at + 1, len(said))
            )
            if not is_whisper or has_later:
                found = None
            else:
                said.pop(at)
                # What is said is addressed by its place in the thread, so the places move when one goes: an anchor
                # past it comes back one.
                for answer in said:
                    on = answer.get("on")
                    if on is not None and on > at:
                        answer["on"] = on - 1
                touched(rows, found, self.author)
        if found is None:
            self._json({"ok": False, "error": f"[{at}] is not the last whisper on what it stands on in comment {seq}"})
            return
        print(f"FORGOT whisper [{at}] of [{seq}]", flush=True)
        self._json({"ok": True, "seq": seq, "whisper": at})

    def _react(self):
        """Add or take back one emoji reaction on a remark or a reply, named by its place in the thread as an edit names
        it.

        On a comment the pull request holds, the reader's reaction goes out at the press, as GitHub's own page sends
        it, unless the request asks for it to wait with `at_once` false. One that waits, and one on a comment that is
        only here, is recorded under `reactOwed` and goes out when the thread is sent. Reactions are the reader's alone,
        since the pull request knows the reader's account and no other.
        """
        if self.author != READER:
            self._json({"ok": False, "error": "a reaction is the reader's, the one account the pull request knows"})
            return
        order = self._body()
        content, index, on = order.get("content"), order.get("reply"), order.get("on", True) is not False
        at_once = order.get("at_once", True) is not False
        if content not in REACTIONS:
            self._json({"ok": False, "error": f"GitHub has no reaction named {content!r}"})
            return

        def reacted_on(rows):
            found = next((row for row in rows if row["seq"] == order.get("seq")), None)
            if found is None or found.get("state") == "deleted":
                return found, None, f"no comment numbered {order.get('seq')}"
            if index is None:
                return found, found, ""
            replies = found.get("replies") or []
            if not 0 <= index < len(replies):
                return found, None, f"comment {found['seq']} has no reply {index}"
            return found, replies[index], ""

        with CHANGING:
            found, item, refused = reacted_on(read_notes())
        held = None
        if not refused and at_once and item.get("github") == "posted" and not item.get("whisper"):
            held, refused = self._react_there(order, item, content, on)
        if refused:
            print(f"REACT FAILED {refused}", flush=True)
            self._json({"ok": False, "error": refused})
            return
        with changing() as rows:
            found, item, refused = reacted_on(rows)
            if not refused and held is not None:
                owed = item.get("reactOwed") or {}
                owed.pop(content, None)
                if not owed:
                    item.pop("reactOwed", None)
                item["reactions"] = merged_reactions(held, owed)
            elif not refused:
                react_here(item, content, on)
        if refused:
            self._json({"ok": False, "error": refused})
            return
        named = "" if index is None else f" reply {index}"
        print(f"REACT [{found['seq']}]{named} {'+' if on else '-'}{content}", flush=True)
        self._json({"ok": True, "seq": found["seq"], "reply": index, "reactions": item.get("reactions") or {}})

    def _react_there(self, order, item, content, on):
        """React on the pull request to one comment it holds, finding that comment's node first when this desk has never
        been told it. Answers with the reactions it then carries, or nothing and why."""
        if not (order.get("repo") and order.get("pr")):
            return None, "it is on the pull request, so the pull request has to be named to react to it"
        subject = item.get("prNode")
        if not subject:
            reviewed, trouble = review_threads(order["repo"], order["pr"])
            if reviewed is None:
                return None, trouble
            with changing() as rows:
                found = next((row for row in rows if row["seq"] == order.get("seq")), None)
                thread = thread_of(reviewed.threads, found) if found is not None else None
                if thread is not None:
                    heard_again(found, thread)
                    index = order.get("reply")
                    subject = (found if index is None else found["replies"][index]).get("prNode")
            if not subject:
                return None, NOWHERE
        return react_there(subject, content, on)

    def _drop(self):
        """Delete a comment, or only its last reply, here and on the pull request when it was posted.

        GitHub deletes a review comment whether or not anything answered it, and every reply is a comment of its own, so
        what this desk put there is deleted newest first. Replies written on the pull request itself are left alone, and
        a thread still holding one of them stays there with what remains. A remark brought in from the pull request goes
        no further than its own replies: the thread is its author's, and this desk answers in it rather than clears it.

        The pull request goes first: a deletion that could not be made there leaves the comment here untouched, so the
        two copies never disagree about what is still said.
        """
        order = self._body()
        seq = order.get("seq")
        last_only = bool(order.get("reply"))
        # Told apart like every other change: what an agent drops is its own doing, so a watch is not woken by the very
        # agent that ran it.
        who = self.author
        with CHANGING:
            rows = read_notes()
        found = next((row for row in rows if row["seq"] == seq), None)
        if found is None or found.get("state") == "deleted":
            self._json({"ok": False, "error": f"no comment numbered {seq}"})
            return
        replies = found.get("replies") or []
        if last_only and not replies:
            self._json({"ok": False, "error": "nothing has been said in answer to it"})
            return
        if not last_only and not (written_here(found.get("who")) or found["who"] == reader()):
            self._json({"ok": False, "error": f"comment {seq} is {found['who']}'s word, written on the pull request"})
            return
        # Newest first, so the comment that opened the thread is the last to go.
        going = [replies[-1]] if last_only else [*reversed(replies), found]
        gone = 0
        if found.get("github") == "posted" and order.get("repo") and order.get("pr"):
            reviewed, trouble = review_threads(order["repo"], order["pr"])
            if reviewed is None:
                print(f"DROP FAILED {trouble}", flush=True)
                self._json({"ok": False, "error": trouble})
                return
            thread = thread_of(reviewed.threads, found)
            said = (thread or {"comments": {"nodes": []}})["comments"]["nodes"]
            there = {answer["body"]: answer["databaseId"] for answer in said}
            ids = set(there.values())
            for item in going:
                # By its id once known, else under the wording it was sent with, which a rewording here leaves there.
                comment = item.get("prComment") if item.get("prComment") in ids else None
                comment = comment or next((there[text] for text in wordings(item) if text in there), None)
                if comment is None:
                    continue
                went, trouble = delete_comment(order["repo"], comment)
                if not went:
                    print(f"DROP FAILED {trouble}", flush=True)
                    self._json({"ok": False, "error": trouble, "deleted": gone})
                    return
                gone += 1
        with changing() as fresh:
            row = next((row for row in fresh if row["seq"] == seq), None)
            if row is not None:
                if last_only:
                    row["replies"] = (row.get("replies") or [])[:-1]
                else:
                    row["state"] = "deleted"
                    row["prResolve"] = "none"
                touched(fresh, row, who)
        print(
            f"DROPPED {'the last reply of' if last_only else ''} [{seq}] ({gone} deleted on the pull request)",
            flush=True,
        )
        self._json({"ok": True, "seq": seq, "reply": last_only, "deleted": gone})

    def _publish(self):
        """Send threads to a pull request: their remarks, the replies it does not yet hold, and their resolutions.

        Called with `seq` for what the reader asked to send, and without it to finish what a send already started: a
        sweep carries what failed on its way out, never what has merely been bound. Binding says where a remark is
        meant to go one day; it is not a word about sending it now, and reading it as one is how a comment reaches a
        pull request nobody asked to send it to.

        A thread goes out whole, and that is the only sending there is. Naming one already on the pull request carries
        what has been written in it since, so there is one door out rather than two answering for different parts of
        the same thread - and one answer for what became of it.
        """
        order = self._body()
        wanted = set(order.get("seq") or [])
        with CHANGING:
            rows = read_notes()
        # Named, a thread goes whatever state it is in - naming it is the asking. Unnamed, only a failed attempt is
        # carried on with, so nothing first reaches the pull request without somebody saying so.
        chosen = [
            row
            for row in rows
            if under_review(row, order)
            and row.get("state") != "deleted"
            and (
                row["seq"] in wanted
                if wanted
                else row.get("github") == "failed" and (order.get("resolved") or row.get("state") != "resolved")
            )
        ]
        if wanted and not chosen:
            self._json({"ok": False, "error": f"no comment numbered {', '.join(map(str, sorted(wanted)))}"})
            return
        if not chosen:
            self._json({"ok": True, "sent": 0, "owed": 0, "replies": 0, "resolved": 0})
            return
        # The overall note is a comment of its own on this desk and the review's body on the pull request, so what it
        # carries is uploaded with the threads going out and read into the body the same way theirs is.
        summary = {"text": (order.get("summary") or "").strip(), "images": order.get("summaryImages") or []}
        trouble = carried_up(order["repo"], chosen, summary)
        if trouble:
            with changing() as rows:
                asked = {row["seq"] for row in chosen}
                for row in rows:
                    if row["seq"] in asked and row.get("github") != "posted":
                        row["github"] = "failed"
                        row["error"] = trouble
                        touched(rows, row, DESK)
            print(f"PUBLISHED nothing ({trouble})", flush=True)
            self._json({"ok": False, "error": trouble, "sent": 0, "owed": len(chosen), "replies": 0, "resolved": 0})
            return
        linked_up(order, chosen, summary)
        landed, url, error, missed = self._put_remarks(order, chosen, summary)
        carrying = [row for row in chosen if row["seq"] not in missed and owes_there(row)]
        replies, resolved, trouble = self._carry_threads(order, carrying)
        with CHANGING:
            rows = read_notes()
        still = len([row for row in rows if row.get("github") in ("pending", "failed") and under_review(row, order)])
        told = f"PUBLISHED {len(landed)} comment(s), {replies} reply(ies)" if landed or replies else "PUBLISHED nothing"
        print(f"{told} ({still} still owed) {url}".rstrip(), flush=True)
        self._json(
            {
                "ok": not missed and not trouble,
                "url": url,
                "error": error or trouble,
                "sent": len(landed),
                "owed": still,
                "replies": replies,
                "resolved": resolved,
            }
        )

    def _put_remarks(self, order, chosen, summary):
        """Put on the pull request the remarks of these threads that are not there yet, and record where each stands.

        A remark written on the pull request is its author's word and is already there, so what this desk sends of such
        a thread is only what this desk wrote in it.
        """
        posting = [row for row in chosen if written_here(row.get("who")) and row.get("github") != "posted"]
        if not posting:
            return set(), "", "", set()
        went, url, error, refused = post_review(order["repo"], order["pr"], spoken_as(summary), posting)
        # Comments go out one at a time when they go out without a review, so a failure part way leaves the ones
        # already on the pull request standing as posted rather than owed again.
        landed = set(went)
        missed = {row["seq"] for row in posting} - landed
        # Read again now the call is over: comments recorded while it ran must not be written away.
        with changing() as rows:
            for row in rows:
                if row["seq"] in landed:
                    row["github"] = "posted"
                    row["reviewUrl"] = url
                    if went[row["seq"]]:
                        row["prUrl"] = went[row["seq"]]
                    row.pop("error", None)
                elif row["seq"] in missed:
                    row["github"] = "refused" if refused else "failed"
                    row["error"] = error
                else:
                    continue
                # Where it was sent, so a later sweep for another pull request leaves it alone.
                row["prRepo"], row["prNumber"] = order["repo"], order["pr"]
                touched(rows, row, DESK)
        return landed, url, error, missed

    def _carry_threads(self, order, carrying):
        """Carry out what these threads owe the pull request: the replies it does not hold, the wordings of what was
        reworded here since it went, and their resolutions.

        Every thread is read in one look at the pull request, and what they owe is asked for as `carry_out` says.
        """
        if not carrying:
            return 0, 0, ""
        reviewed, trouble = review_threads(order["repo"], order["pr"])
        owing, plans, reacting, rewriting = [], [], [], []
        for row in carrying:
            thread = None if reviewed is None else thread_of(reviewed.threads, row)
            if thread is None:
                trouble = trouble or NOWHERE
                # Written onto the comment, so the reader sees on the thread why the last send did not land: nothing
                # sweeps up after them, and a failure said only in a log they may not have open is said nowhere.
                with changing() as fresh:
                    for held in fresh:
                        if held["seq"] == row["seq"]:
                            note_trouble(held, trouble)
                            touched(fresh, held, DESK)
                continue
            heard_again(row, thread)
            going = going_out(row, thread["comments"]["nodes"])
            asked = owed_by(row, thread, going)
            plans.append((row["seq"], thread, going, len(owing), len(asked)))
            owing.extend(asked)
            reacting.extend((row, index) for index, _ in reactions_owed(row))
            rewriting.extend((row["seq"], *owed) for owed in rewording(row, thread))
        answers = carry_out(order["repo"], order["pr"], owing)
        reworded = {}
        for seq, index, comment, text in rewriting:
            went = reword_there(order["repo"], comment, text)
            reworded.setdefault(seq, []).append((index, text, went))
            trouble = trouble or went[1]
        reacted, trouble = self._carry_reactions(order, reacting, trouble)
        replies, resolved = 0, 0
        with changing() as fresh:
            for seq, thread, going, at, count in plans:
                step = sent_out(owing[at : at + count], answers[at : at + count])
                replies += len(step.sent)
                resolved += 1 if step.resolved else 0
                trouble = trouble or step.trouble
                for held in fresh:
                    if held["seq"] == seq:
                        heard_again(held, thread)
                        settle_sent(held, thread, going, step)
                        settle_rewording(held, reworded.get(seq) or [])
                        settle_reactions(held, reacted.get(seq) or {})
                        touched(fresh, held, DESK)
        if replies or resolved:
            print(f"SENT {replies} reply(ies)" + (f", {resolved} resolved there" if resolved else ""), flush=True)
        return replies, resolved, trouble

    def _carry_reactions(self, order, reacting, trouble):
        """Give or take back on the pull request each reaction a thread owes it, one request apiece.

        A reply this send has just posted is not in the threads read before it, so the threads are read again for its
        node. Answers, by comment and then by place in the thread, what GitHub said the comment carries after each
        landed, with the emoji that landed; the first refusal stands as the send's trouble when nothing else went wrong
        first.
        """

        def item_at(row, index):
            return row if index is None else row["replies"][index]

        if any(not item_at(row, index).get("prNode") for row, index in reacting):
            reviewed, _ = review_threads(order["repo"], order["pr"])
            for row, _ in reacting:
                thread = None if reviewed is None else thread_of(reviewed.threads, row)
                if thread is not None:
                    heard_again(row, thread)
        reacted = {}
        for row, index in reacting:
            seq, item = row["seq"], item_at(row, index)
            subject = item.get("prNode")
            for content, on in item["reactOwed"].items():
                held, refused = react_there(subject, content, on) if subject else (None, NOWHERE)
                if held is None:
                    trouble = trouble or refused
                    continue
                landed = reacted.setdefault(seq, {}).setdefault(index, {"reactions": held, "landed": set()})
                landed["reactions"] = held
                landed["landed"].add(content)
        return reacted, trouble

    def _sync(self):
        """Bring this desk and the pull request to the same state.

        A sync only listens: replies come back, a thread resolved there is closed here since the pull request is the
        copy everyone else reads, threads written there arrive as comments of their own, and a thread deleted there is
        this desk's alone again, local only with its replies. What this desk holds goes out when the reader sends that
        thread, never as a consequence of a sync. Threads are matched by `thread_of`.
        """
        order = self._body()
        reviewed, trouble = review_threads(order["repo"], order["pr"])
        if reviewed is None:
            print(f"SYNC FAILED {trouble}", flush=True)
            self._json({"ok": False, "error": trouble})
            return
        with CHANGING:
            rows = read_notes()
        posted = {
            row["seq"]: row
            for row in rows
            if row.get("github") == "posted" and row.get("state") != "deleted" and under_review(row, order)
        }
        # Threads opened on the pull request itself, which is where a comment this desk never wrote comes from. Matched
        # the way a thread of its own is matched, so a second sync finds them already here.
        known = set().union(*(wordings(row) for row in rows))
        threads_known = {row.get("prThread") for row in rows if under_review(row, order)}
        arriving = [
            thread
            for thread in reviewed.threads
            if thread["comments"]["nodes"]
            and thread["id"] not in threads_known
            and thread["comments"]["nodes"][0]["body"] not in known
        ]
        threads = {seq: thread_of(reviewed.threads, row) for seq, row in posted.items()}
        # A thread missing from those read is asked about by the remark that opened it, and made local again only on
        # GitHub's word that the remark is gone (see `deleted_there`). Asked before the log is held, as GitHub is.
        deleted = {
            seq
            for seq, row in posted.items()
            if threads[seq] is None and row.get("prNode") and deleted_there(row["prNode"])
        }
        brought, closed, gone = 0, 0, 0
        with changing() as fresh:
            for row in fresh:
                if row["seq"] not in posted:
                    continue
                thread = threads[row["seq"]]
                if row["seq"] in deleted:
                    local_again(row)
                    touched(fresh, row, GITHUB)
                    gone += 1
                    continue
                if thread is not None:
                    heard_again(row, thread)
                step = heard_from(row, thread)
                was_open = row.get("state") != "resolved"
                brought += len(step.incoming)
                closed += 1 if step.settled and was_open else 0
                settle(row, step.landed, step.incoming, step.settled, step.stamps)
                # A reply brought back from the pull request is somebody else's word, so it is news for this side, and
                # so is a thread somebody closed there. A sync that found neither is not news, and saying it is would
                # float every synced thread above the answers written here since, on a page ordered by what is recent.
                if step.incoming:
                    touched(fresh, row, GITHUB)
                elif step.settled and was_open:
                    touched(fresh, row, DESK)
                if step.given:
                    row["prResolve"], trouble = step.given
                    if trouble:
                        row["prResolveError"] = trouble
                    else:
                        row.pop("prResolveError", None)
            taken = take_in(fresh, arriving, order, reviewed.ref)
        told = (
            f"brought {brought} reply(ies) back, took {len(taken)} comment(s) in, closed {closed} here, "
            f"{gone} deleted there"
        )
        print(f"SYNC {told}", flush=True)
        for note in taken:
            where = "the file" if note["side"] == "file" else f"L{note['endLine']}"
            print(f"  FROM THE PULL REQUEST [{note['seq']}] {note['who']} on {note['path']} {where}", flush=True)
        self._json({"ok": True, "brought": brought, "took": len(taken), "closed": closed, "gone": gone})

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    """The desk's server, with a listen queue deep enough for a page and agents asking at once.

    The standard queue holds five connections, and a page firing its requests together with an agent posting comments
    overflows it: the operating system turns the connections it has no room for away, and their requests fail on a
    broken pipe rather than wait their turn.
    """

    request_queue_size = 128


def main(source=None, started_by=None, *, is_host=False):
    Serving.source = source
    Serving.started_by = started_by
    Serving.is_host = is_host
    # The comments may have been written under a name the repository has since left, so GitHub is asked once what each
    # name the log holds stands for now (see `same_repo`).
    for slug in {row["prRepo"] for row in read_notes() if row.get("prRepo")}:
        gen_diff_data.recalled(f"slug:{slug}", gen_diff_data.slug_of, slug)
    # What a review held here for another desk is opened as on GitHub, which a ref of its own cannot say (see
    # `_peer_attach`).
    for held in read_json(ATTACHED).values():
        if held.get("pull") and held["ref"].startswith("refs/diffdesk/peer/"):
            gen_diff_data.STACKED[held["ref"]] = held["pull"]
    threading.Thread(target=keep_with_hosts, daemon=True).start()
    print(f"diff desk on http://127.0.0.1:{PORT}/  (comments -> {NOTES})", flush=True)
    Serving.server = Server(("127.0.0.1", PORT), Handler)
    register_desk()
    start_home()
    Serving.server.serve_forever()


def start_home():
    """Start the home page of the machine, which lists every desk running on it, unless one already answers."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{HOME_PORT}/desks", timeout=2):
            return
    except OSError:
        # Nothing answers there, which is what this is for.
        pass
    told = (HOME / "home.log").open("a")
    subprocess.Popen(
        [sys.executable, str(HERE / "desk.py"), "home"], stdout=told, stderr=subprocess.STDOUT, start_new_session=True
    )


class HomeHandler(Handler):
    """The home page of the machine: the desks running on it, and what makes the page an app on a phone's home screen.

    It holds nothing of any desk, and answers nothing but these.
    """

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/")
        if path == "":
            self._send(200, HOME_PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/desks":
            self._json({"desks": running_desks(), "homePort": HOME_PORT})
        elif path == "/manifest.webmanifest":
            self._send(200, json.dumps(HOME_APP).encode(), "application/manifest+json")
        elif path == "/icon.png":
            self._send(200, HOME_ICON.read_bytes(), "image/png")
        else:
            self._send(404)

    def do_POST(self):
        self._send(404)


# What a phone needs to keep the home page on its home screen and open it with no browser around it. Its scope is the
# whole address, which every desk on the tailnet stands under, so a desk opened from it stays in the app.
HOME_APP = {
    "name": "Diff Desk",
    "short_name": "Diff Desk",
    "start_url": "./",
    "scope": "/",
    "display": "standalone",
    "background_color": "#11141a",
    "theme_color": "#11141a",
    "icons": [{"src": "icon.png", "sizes": "512x512", "type": "image/png", "purpose": "any"}],
}


def home_main():
    """Serve the home page until no desk has been running for a while: it is started by the first desk to come up, and
    goes once the last one has.

    The tool updated under it, it starts again from the new code, as a desk does: nothing else would, the desks it lists
    running on.
    """
    server = Server(("127.0.0.1", HOME_PORT), HomeHandler)
    print(f"diff desk home on http://127.0.0.1:{HOME_PORT}/", flush=True)
    is_behind = threading.Event()

    def linger():
        idle = 0.0
        while idle < HOME_LINGER and not is_behind.is_set():
            time.sleep(1)
            idle = 0.0 if running_desks() else idle + 1
            if gen_diff_data.desk_version() != gen_diff_data.RUNNING:
                is_behind.set()
        server.shutdown()

    threading.Thread(target=linger, daemon=True).start()
    server.serve_forever()
    server.server_close()
    if is_behind.is_set():
        os.execv(sys.executable, [sys.executable, str(HERE / "desk.py"), "home"])


if __name__ == "__main__":
    main()
