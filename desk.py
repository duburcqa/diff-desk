"""One entry point for the diff desk: serve a branch for review, then pick up the comments it collects.

Every command that writes, and the watch, is made by an agent naming itself, with --as <name> before the command or
DIFF_DESK_AGENT in the environment: what it writes is recorded as that agent's, and its watch wakes on what everyone
else says.

desk.py serve --dir <repo> --base <ref> [refs ...]   collect the diffs and serve them (blocks)
desk.py serve --stack <tip> [--local]                serve a stack, each branch against the one below it
desk.py serve ... --take                             serve it even where a desk holds another review
desk.py --as astra watch [--since N] [--once]        print whatever anyone else says, as they say it
desk.py --as astra watch --chat                      the same, for the chat alone
desk.py comments [--all]                             what has been submitted, unresolved unless --all
desk.py remark '#3243' path.py:12-14 "..."           open a thread on lines of a review, as the agent's [--old]
desk.py reply 3 "why it happens ..."                 answer a comment without closing it
desk.py reply 3 --whisper "look at this again"       leave a whisper, which never reaches the pull request
desk.py reply 3 --whisper --on 0 "done."             answer what was said at [0], here and nowhere else
desk.py forget 3                                     let go of the last whisper on a comment
desk.py edit 3 "what I actually meant ..."           rewrite a comment, keeping what it said before
desk.py edit 3 --reply 0 "worded better ..."         rewrite one reply of a comment, by its place in the thread
desk.py bind 3 4 [--local]                           aim comments at the pull request, or keep them local
desk.py publish 3 4                                  send those threads to it whole, which nothing else does
desk.py sync                                         bring back what the pull request holds
desk.py resolve 3 4 --answer "fixed in abc1234"      answer and close; --reopen puts them back
desk.py refs --dir <repo> --base <ref>               the branches ahead of a base, and the open pull requests
desk.py tailnet [--off]                              reach the desk from the other devices of your tailnet, or stop
desk.py home                                         the home page listing every desk of this machine
desk.py chat                                         the threads of the chat, newest last
desk.py chat 3                                       one thread of the chat, as plain text to keep or read back
desk.py say 3 "..."                                  say something in a thread of the chat
desk.py say 3 "..." --on 12                          answer message #12 of the thread, read under it
desk.py say --edit 12 "..."  /  say --drop 12        reword or delete message #12, said by you
desk.py say 3 "Benchmark" --report out/report.html   pin a report under the thread, opened in place in the chat
desk.py say --pin 12  /  say --unpin 12              pin message #12 over its thread, or take the pin off
desk.py say --react 12 EYES  /  --unreact 12 EYES   react to message #12 (THUMBS_UP, HEART, EYES, ...), or take it back
desk.py say --new "title" "..."                      open a thread of the chat
desk.py say --new "title" --review '#3243' "..."     open one under a review, which goes wherever the review goes
desk.py host --dir <repo>                            serve as a host other desks attach reviews to (blocks)
desk.py attach <host url> <key> [refs ...]           hold the reviews served here with a host, both ways
desk.py peers                                        the reviews held with a host, and where each stands
desk.py detach <review>                              stop holding a review with its host
desk.py say 3 "..." --attach plot.png                say it with an image or a video; name any other file by its path
"""

import argparse
import http.client
import json
import os
import pathlib
import re
import secrets
import shlex
import subprocess
import sys
import textwrap
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import gen_diff_data
import serve_diff

HERE = pathlib.Path(__file__).parent
URL = f"http://127.0.0.1:{serve_diff.PORT}"
# The agent this runs as, which --as overrides.
AGENT = os.environ.get("DIFF_DESK_AGENT", "")
# How Tailscale is run, which a test replaces with a stand-in, as it does `gh`.
TAILSCALE = shlex.split(os.environ.get("DIFF_DESK_TAILSCALE", "tailscale"))
# The port HTTPS takes where an address names none, which is what makes an address plain.
PLAIN_HTTPS = 443
# Where the home page of the machine stands on the tailnet, beside the desks, each under a path of its own.
HOME_ON_TAILNET = "/diff-desk"


def refresh():
    """Fast-forward this desk to what has been published, and run that instead of what is already loaded.

    Only ever a fast-forward of a clean `main`: the checkout is the user's, so work in progress and any other branch are
    left exactly as they are, with a word about why nothing was taken. Whatever came in is running code, so the process
    hands over to it - and never asks a second time, since a desk relaunched by its own update would fetch for ever.
    """
    if os.environ.get("DIFF_DESK_UPDATED"):
        return
    os.environ["DIFF_DESK_UPDATED"] = "1"
    here = pathlib.Path(__file__).resolve().parent

    def git(*words, quiet=False):
        done = subprocess.run(
            ["git", "-C", str(here), *words], capture_output=True, text=True, timeout=120, check=False
        )
        if done.returncode != 0 and not quiet:
            print(f"not updated: git {words[0]} said {' '.join((done.stderr or done.stdout).split())[:120]}")
        return done.returncode == 0, done.stdout.strip()

    inside, _ = git("rev-parse", "--git-dir", quiet=True)
    if not inside:
        return
    _, branch = git("rev-parse", "--abbrev-ref", "HEAD", quiet=True)
    _, dirty = git("status", "--porcelain", quiet=True)
    if branch != "main" or dirty:
        print(f"not updated: {here} is on {branch or 'a detached head'}{' with uncommitted work' if dirty else ''}")
        return
    fetched, _ = git("fetch", "--quiet", "origin", "main", quiet=True)
    if not fetched:
        # A network that carries HTTPS but not SSH is a normal state of affairs - a locked-down machine, a sandbox, a
        # corporate route - and a desk that quietly serves last week's page because of it is worse than a slow fetch.
        # The published repository is public, so the same fetch over HTTPS needs nothing but the address.
        _, remote = git("remote", "get-url", "origin", quiet=True)
        over_https = re.sub(r"^(?:ssh://)?git@([^:/]+)[:/]", r"https://\1/", remote)
        fetched = over_https != remote and git("fetch", "--quiet", over_https, "main:refs/remotes/origin/main")[0]
    if not fetched:
        print("not updated: neither the remote nor its HTTPS address could be reached")
        return
    _, before = git("rev-parse", "HEAD", quiet=True)
    moved, _ = git("merge", "--ff-only", "--quiet", "origin/main")
    if not moved:
        return
    _, after = git("rev-parse", "HEAD", quiet=True)
    if after == before:
        return
    # Flushed before the exec, which replaces the process: buffered on a pipe, the one word about why the desk restarted
    # would never leave it.
    print(f"updated to {after[:9]}, restarting", flush=True)
    os.execv(sys.executable, [sys.executable, *sys.argv])


def ask(route, payload=None):
    """One request to the running desk, as the agent this runs as, or None when nothing is serving.

    A request the desk refuses for the author it names, or names none, stops here with the desk's reason: nothing
    else this could do would be recorded under the right name.
    """
    headers = {"Content-Type": "application/json"}
    if AGENT:
        headers["X-Desk-Agent"] = AGENT
    request = urllib.request.Request(
        f"{URL}{route}",
        data=json.dumps(payload).encode() if payload is not None else None,
        headers=headers,
        method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as answer:
            return json.loads(answer.read() or b"null")
    except urllib.error.HTTPError as refusal:
        if refusal.code == http.HTTPStatus.FORBIDDEN:
            sys.exit(json.loads(refusal.read() or b"{}").get("error", "the desk refused who this runs as"))
        return None
    # A desk going down as it answers, replaced or stopped, cuts its answer short: nothing is serving.
    except (urllib.error.URLError, OSError, http.client.HTTPException):
        return None


def span(note):
    if note.get("side") == "file":
        return "the file"
    end = note.get("endLine")
    return f"{note['line']}-{end}" if end and end != note["line"] else str(note["line"])


def carried(item, indent):
    """Where to open every file one remark or reply carries, so an agent reads the picture and not a word about it."""
    for image in item.get("images") or ():
        where = "on the pull request" if image.get("url") else "here only"
        print(f"{indent}{serve_diff.MEDIA / image['file']} ({image['name']}, {where})", flush=True)


def reacted(item):
    """The reactions one remark or reply carries, as one line, or nothing when it carries none."""
    held = item.get("reactions") or {}
    return ", ".join(
        f"{content.lower()} {group['count']}" + (f" ({', '.join(group['by'])})" if group["by"] else "")
        for content, group in held.items()
    )


# What relays a watch's output to an agent may cut a long line, or a long run of them, and an agent reads what it is
# shown: words are printed as they were written, line by line and wrapped to this width, and a long message of the chat
# says up front, where no cut reaches, how long it is and where it is read whole.
WATCH_WIDTH = 110
LONG_SAID = 1200


def told(text, indent):
    """Words said, under their heading, as they were written: line by line, each wrapped to the watch's width with the
    indentation it had."""
    for line in str(text).splitlines() or [""]:
        inset = indent + line[: len(line) - len(line.lstrip())]
        wrapped = textwrap.wrap(
            line.strip(),
            WATCH_WIDTH,
            initial_indent=inset,
            subsequent_indent=inset,
            break_long_words=False,
            break_on_hyphens=False,
        )
        for piece in wrapped or [indent]:
            print(piece.rstrip(), flush=True)


def show(note, since=None):
    marks = [note.get("state", "open")]
    if note.get("github", "none") != "none":
        marks.append(f"github {note['github']}")
    if note.get("error"):
        marks.append(f"error {note['error'][:60]}")
    if held := reacted(note):
        marks.append(f"reactions {held}")
    # Flushed as it goes: a watch that keeps running holds its output in a buffer otherwise, and an agent reading
    # along sees a heading with nothing under it.
    print(f"[{note['seq']}] {note.get('branch', '?')} {note['path']}:{span(note)} ({note.get('side')})", flush=True)
    told(note.get("text", ""), "      ")
    print(f"      {' | '.join(marks)}", flush=True)
    carried(note, "      ")
    for index, answer in enumerate(note.get("replies") or []):
        # Numbered as the desk addresses it, so the reply to reword, or the note to answer, is named by what is
        # printed here. A note is said to be one: it is written for this side of the desk, so it guides the work
        # rather than answering the remark, and what it hangs under is said when it is not the remark itself.
        kind = "whisper " if answer.get("whisper") else ""
        on = f" on [{answer['on']}]" if answer.get("on") is not None else ""
        said = f"{kind}{answer['who']}{on}"
        # What woke the agent, marked: a thread is printed whole, so without this the line that is news reads like
        # the ones it has already answered. Its own words are never news to it.
        is_news = since is not None and answer.get("event", 0) > since and answer["who"] != f"agent:{AGENT}"
        news = "*" if is_news else " "
        print(f"     {news}[{index}] {said} {answer['at']}:", flush=True)
        told(answer["text"], "          ")
        carried(answer, "          ")
        if held := reacted(answer):
            print(f"          reactions {held}", flush=True)
        for earlier in answer.get("edits") or []:
            print(f"          was {earlier['at']}: {' '.join(earlier['text'].split())[:80]}", flush=True)
    for earlier in note.get("edits") or []:
        print(f"      was {earlier['at']}: {' '.join(earlier['text'].split())[:80]}", flush=True)


def serving():
    """Which run of the desk is answering, or None where it does not say - an older desk than this one."""
    answer = ask("/serving")
    return (answer or {}).get("desk")


PULL_REF = re.compile(r"^refs/diffdesk/pull/(\d+)$")


def one_ref(ref):
    """A ref as the review it names, so the several ways of asking for one pull request compare as one thing.

    A pull request is served from a ref fetched by number, so the same review is asked for as '3243' by an agent, comes
    back as 'refs/diffdesk/pull/3243' in the payload, and is sent as either by the page. Compared verbatim, a desk would
    read as holding somebody else's review every time it was asked for its own.
    """
    own, dots, ref = str(ref).strip().rpartition("..")
    named = PULL_REF.match(ref)
    number = int(named.group(1)) if named else gen_diff_data.pull_number(ref)
    return f"{own}{dots}" + (f"#{number}" if number is not None else ref)


def held_elsewhere(root, base, refs):
    """The review a running desk is already showing, when that is not the one being asked for.

    The desk is one resource for the whole machine - one port, one store - so a second review served on it takes the
    page away from whoever was reading the first, and says nothing to either of them. What is already being shown is
    therefore asked for before anything is collected.

    Only what an agent runs is held this way. The reader switching source from the page is the point of that panel, so
    a scan asked for there is never refused.
    """
    held = (ask("/state") or {}).get("source")
    if held is None:
        return None
    mine = (pathlib.Path(root).resolve(), base, sorted(one_ref(ref) for ref in refs))
    theirs = (pathlib.Path(held["root"]).resolve(), held["base"], sorted(one_ref(ref) for ref in held["refs"]))
    return None if mine == theirs else held


def _said(payload):
    """What was collected, branch by branch, which is what an agent reads to know the review it just served."""
    files = sum(len(entry["files"]) for entry in payload["branches"])
    print(f"{files} file diffs across {len(payload['branches'])} branch(es), base {payload['base']}")
    for entry in payload["branches"]:
        request = entry["pr"]
        named = f" -> PR #{request['number']} {request['title']}" if request else ""
        print(f"  {entry['ref']}: {len(entry['files'])} files{named}")


def serve(args):
    refresh()
    if args.stack:
        args.refs = [*gen_diff_data.stack_refs(args.dir, args.stack, args.base, local=args.local), *args.refs]
        print(f"stack: {' '.join(args.refs)}")
    held = held_elsewhere(args.dir, args.base, args.refs)
    if held is not None and not args.take:
        shown = ", ".join(held["refs"]) or "every branch ahead"
        sys.exit(
            f"a desk is already serving {shown} from {held['root']} against {held['base']}; serving this would take "
            f"the page away from whoever is reading that. Ask them, or pass --take to serve it anyway."
        )
    # A desk answering with other code than this one is running cannot be brought up to date by being told what to
    # serve: the page it renders comes from the files on disk, and the endpoints answering that page are the ones its
    # process started with. A reader then meets a page asking for something the desk has never had. So it is put down
    # and this one takes over, which is the only way a page and the answers behind it come from the same tool. What it
    # was holding has already been asked about above, so nobody is being taken by surprise here.
    running = (ask("/state") or {}).get("desk")
    if running is not None and running != gen_diff_data.RUNNING:
        print("the desk answering was started from other code; stopping it and serving this review again")
        ask("/stop", {})
        # Waited out on the one answer every desk has ever given, since an older one may not know the newer routes:
        # gone is gone, and the port is not free to bind until it is.
        for _ in range(100):
            if ask("/state") is None:
                break
            time.sleep(0.1)
        else:
            sys.exit("the desk did not stop, so this review is left as it was")

    # A live desk serves the source it holds, collecting again on every page load, so a payload written here would
    # be replaced by the next load: what was asked for is what it must be told to serve. Collecting server-side is
    # also what makes the branch stamp move, which is how the page in front of a reader offers them the refresh.
    if ask("/data") is not None:
        order = {"dir": args.dir, "base": args.base, "refs": args.refs, "stacked": gen_diff_data.STACKED}
        answer = ask("/scan", order)
        if answer is None:
            sys.exit("the desk stopped answering while it was asked to serve this")
        if not answer.get("ok"):
            sys.exit(answer.get("error", "the desk refused to serve this"))
        _said(answer["data"])
        print(f"already serving, now on base {answer['data']['base']}: {URL}")
        return

    payload = gen_diff_data.collect(args.dir, args.base, args.refs)
    if not payload["branches"]:
        sys.exit(f"nothing ahead of {args.base} in {args.dir}")
    home = gen_diff_data.home()
    gen_diff_data.write_whole(home / "diff_data.json", json.dumps(payload, separators=(",", ":")))
    template = (HERE / "diff_desk_template.html").read_text()
    gen_diff_data.write_whole(home / "diff_desk.html", gen_diff_data.render_page(template, payload))
    _said(payload)
    serve_diff.main(serve_diff.Source(args.dir, args.base, args.refs), started_by=args.owner or None)


def stop(args):
    """Stop the desk, which is how one is put down: a signal leaves whoever is reading it with a page that answers
    nothing, and takes with it every other review the same desk holds.

    An owner names whoever started a desk, so a lifecycle that ends - a shell, an agent, a job - stops the desk it
    opened and leaves alone one that somebody else is still reading.
    """
    state = ask("/state")
    if state is None:
        print("nothing is serving")
        return
    if args.owner and state.get("startedBy") != args.owner:
        print(f"left running: this desk was not started by {args.owner}")
        return
    held = state.get("source")
    if not args.owner and held is not None and not args.take:
        shown = ", ".join(held["refs"]) or "every branch ahead"
        sys.exit(
            f"the desk is serving {shown} from {held['root']} against {held['base']}; stopping it takes the page "
            f"away from whoever is reading that. Ask them, or pass --take to stop it anyway."
        )
    ask("/stop", {})
    print("stopped")
    # A desk put down takes its address on the tailnet with it, which would otherwise answer with nothing. Tailscale is
    # asked only where the reader put the desk there: a desk never put on the tailnet never runs it.
    asked = on_tailnet()
    if asked.exists():
        tailscale("serve", f"--https={PLAIN_HTTPS}", f"--set-path={asked.read_text().strip()}", "off")
        asked.unlink()
        leave_home_on_tailnet()
        print("and taken off the tailnet")


def leave_home_on_tailnet():
    """Take the home page off the tailnet once no desk is left there, where it would list nothing to reach."""
    if not any(desk["tailnet"] for desk in serve_diff.running_desks()):
        tailscale("serve", f"--https={PLAIN_HTTPS}", f"--set-path={HOME_ON_TAILNET}", "off")


def home(args):
    """Serve the home page of the machine, which lists every desk running on it. The first desk to come up starts it
    on its own, so this is for a home page wanted before any desk, or after it went."""
    serve_diff.home_main()


def tailscale(*words):
    """Run Tailscale's command line, or None where it is not installed."""
    try:
        return subprocess.run([*TAILSCALE, *words], capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def on_tailnet():
    """The record that the reader put the desk on this port on the tailnet, holding the path it is reached at there,
    which exists only while it is there."""
    return serve_diff.HOME / f"tailnet.{serve_diff.PORT}"


def tailnet(args):
    """Reach the desk from the other devices of your tailnet, a phone included, or stop.

    Tailscale serves the desk over HTTPS at this machine's name on the tailnet, with no port to type, under a path drawn
    at random: a device of the tailnet reaches the desk only once it is given the address, and every desk of this
    machine has a path of its own beside whatever else the address serves. The path is kept while the desk stays on the
    tailnet, so an address kept on a phone keeps working. The desk itself keeps answering on 127.0.0.1 alone: the
    devices of the tailnet reach it through Tailscale, and nothing else does. A page opened there is the reader's, as a
    page opened here is.
    """
    port = serve_diff.PORT
    record = on_tailnet()
    if args.off:
        if not record.exists():
            sys.exit("the desk is not on the tailnet")
        done = tailscale("serve", f"--https={PLAIN_HTTPS}", f"--set-path={record.read_text().strip()}", "off")
        if done is None or done.returncode != 0:
            sys.exit(
                f"Tailscale did not take it off: {(done.stderr if done else 'tailscale is not installed').strip()}"
            )
        record.unlink()
        leave_home_on_tailnet()
        print("no longer on the tailnet")
        return
    if ask("/data") is None:
        sys.exit("nothing is serving; start with 'desk.py serve' first")
    path = record.read_text().strip() if record.exists() else f"/{secrets.token_urlsafe(16)}"
    done = tailscale("serve", "--bg", f"--https={PLAIN_HTTPS}", f"--set-path={path}", f"http://127.0.0.1:{port}")
    if done is None:
        sys.exit("tailscale is not installed, or not on the PATH (DIFF_DESK_TAILSCALE names it otherwise)")
    if done.returncode != 0:
        sys.exit(f"Tailscale refused to serve it: {(done.stderr or done.stdout).strip()}")
    record.write_text(f"{path}\n")
    # And the home page of the machine beside it, at a path a phone keeps, which lists every desk there.
    home_at = f"http://127.0.0.1:{serve_diff.HOME_PORT}"
    tailscale("serve", "--bg", f"--https={PLAIN_HTTPS}", f"--set-path={HOME_ON_TAILNET}", home_at)
    status = tailscale("status", "--json")
    name = json.loads(status.stdout)["Self"]["DNSName"].rstrip(".") if status and status.returncode == 0 else None
    # With its closing slash: the page names everything it asks for relative to where it was opened.
    print(f"on the tailnet: https://{name}{path}/" if name else f"on the tailnet, under {path}/")
    print(f"every desk of this machine: https://{name}{HOME_ON_TAILNET}/" if name else f"home under {HOME_ON_TAILNET}/")


def resume_from(asked, stopped, waiting, latest):
    """Where a watch picks up: what it was told to read from, else where the last one stopped, else before the oldest
    thing still open, else the end of what has been said."""
    if asked is not None:
        return asked
    if stopped is not None:
        return stopped
    if waiting:
        return min(waiting) - 1
    return latest


def watch(args):
    """Block until someone other than this agent says something, then print it. This is how an agent picks up a review.

    What it follows is the log's event cursor rather than the comment numbers, so a reply on a comment the agent has
    already read wakes it just as a new comment does - and the reviewer's answer to a question is not lost because the
    comment it hangs on is old news. The reader, every other agent and the pull request are all someone else.

    Where it stopped is kept by the desk, per agent, so watching again carries on from there. That is what makes a watch
    that stops at the first word usable: an agent arms it, is woken, answers, and arms it again, with the same reply
    never waking it twice - whereas one starting over from the oldest open comment reported what had just been dealt
    with, each time. Waiting is the desk's: it holds each request open until there is news, so a word wakes the watch
    the moment it is written, and the page shows the agent as watching meanwhile.
    """
    if ask("/data") is None:
        sys.exit("nothing is serving; start with 'desk.py serve' first")
    # A watch on the chat alone has no thread of the diff to start before.
    sent = [] if args.chat else ask("/comments") or []
    # One desk holds every review it was given, so an agent works one of them: what the others say is another agent's
    # to answer, and waking on it would carry that agent's news past it unheard.
    branches = tuple(args.branch or ())
    if branches:
        sent = [row for row in sent if row.get("branch") in branches]
    named = "".join(f"&branch={urllib.parse.quote(branch)}" for branch in branches)
    named += "&chat=1" if args.chat else ""
    stopped = ask(f"/heard?{named[1:]}")
    # Anything still open is unaddressed, whenever it arrived, so a first watch starts before it rather than after: a
    # cursor set to the end swallows whatever was written while the last batch was being worked on.
    waiting = [row.get("event", row["seq"]) for row in sent if row.get("state") == "open"]
    said = (ask("/chat") or {}).get("messages") or []
    latest = max([row.get("event", row["seq"]) for row in sent] + [message["event"] for message in said], default=0)
    since = resume_from(args.since, (stopped or {}).get("event"), waiting, latest)
    # A desk restarted since the last watch is said once and then watched: this one is being armed now, against the
    # desk now answering, so it is reading what exists rather than the run before it. Stopping here instead would
    # cost every agent an arming cycle after each restart, and an agent that does not spend it hears nothing.
    running = serving()
    reviews = ", ".join(branches) if branches else "every review"
    reviews = f"the chat of {reviews}" if args.chat else reviews
    if (stopped or {}).get("restarted"):
        print("the desk has been restarted since the last watch; this one follows the desk now serving", flush=True)
    print(f"watching {reviews} as {AGENT} for anything said past event {since}", flush=True)
    deadline = time.monotonic() + args.timeout if args.timeout else None
    # Never returns of its own accord: a reviewer says one thing, then another, and a watch that stopped at the first
    # left every word after it unheard - which is what happened before it kept going.
    while deadline is None or time.monotonic() < deadline:
        if serving() not in (None, running):
            print("the desk has been restarted; arm the watch again", flush=True)
            return
        left = serve_diff.WAIT_LONGEST
        if deadline is not None:
            left = min(left, deadline - time.monotonic())
        answer = ask(f"/news?since={since}&wait={max(left, 0):.1f}{named}")
        if answer is None:
            # Gone for a moment, a restart in progress or a desk put down: asked again once it answers.
            time.sleep(1)
            continue
        heard = report(answer["rows"], answer.get("chat") or [], since)
        if heard is not None:
            since = heard
            if args.once:
                return
    print("nothing said within the timeout")


def report(fresh, said, since):
    """Print the comments with news and the messages of the chat a watch was woken by, and answer with the last event
    they reach, or None when there was nothing."""
    if fresh:
        print(f"{len(fresh)} comment(s) with news:", flush=True)
        for note in fresh:
            show(note, since)
    if said:
        print(f"{len(said)} chat message(s):", flush=True)
        for message in said:
            spoken(message)
    return max((item["event"] for item in fresh + said), default=None)


def spoken(message):
    """One message of the chat, under the thread it was said in, as a watch reports it."""
    opened = " (new thread)" if message["id"] == message["thread"] else ""
    print(f"chat [{message['thread']}] {message['title']}{opened}", flush=True)
    who = message["who"].removeprefix("agent:")
    answering = f" (answering #{message['on']})" if message.get("on") else ""
    text = message["text"]
    whole = f", {len(text)} characters, `chat {message['thread']}` prints it whole" if len(text) > LONG_SAID else ""
    print(f"      #{message['id']} {who} {message['at']}{answering}{whole}:", flush=True)
    told(text, "        ")
    carried(message, "          ")


def chat(args):
    """The threads of the chat, or one of them whole as plain text, which is what is kept of a conversation."""
    if args.thread is not None:
        request = urllib.request.Request(f"{URL}/chat/export?thread={args.thread}")
        try:
            with urllib.request.urlopen(request, timeout=30) as answer:
                print(answer.read().decode(), end="")
        except urllib.error.HTTPError as refusal:
            sys.exit(refusal.read().decode())
        except (urllib.error.URLError, OSError):
            sys.exit("nothing is serving")
        return
    held = ask("/chat")
    if held is None:
        sys.exit("nothing is serving")
    threads = {}
    for message in held["messages"]:
        threads.setdefault(message["thread"], []).append(message)
    print(f"{len(threads)} chat thread(s)")
    for number, thread in threads.items():
        last = thread[-1]
        who = last["who"].removeprefix("agent:")
        print(f"  [{number}] {thread[0]['title']} - {len(thread)} message(s), last by {who} {last['at']}")


def written(words):
    """The words of a message as given on the command line, or read whole from standard input when given as `-`.

    Read from standard input, a message reaches the desk as written: a shell expands every `$` of an argument it reads
    in double quotes, which takes the math of a message apart.
    """
    return sys.stdin.read().strip() if list(words) == ["-"] else " ".join(words)


def change_message(args):
    """Reword, delete, pin, unpin or react to a message of the chat, as 'say' is asked to."""
    if args.react or args.unreact:
        number, content = args.react or args.unreact
        route, order, done = (
            "/chat/react",
            {"id": int(number), "content": content.upper(), "on": bool(args.react)},
            f"reacted {content.upper()} to" if args.react else f"took {content.upper()} back from",
        )
    elif args.pin is not None or args.unpin is not None:
        number = args.pin or args.unpin
        route, order, done = (
            "/chat/pin",
            {"id": number, "pinned": args.pin is not None},
            "pinned" if args.pin else "unpinned",
        )
    elif args.edit is not None:
        route, order, done = "/chat/edit", {"id": args.edit, "text": written(args.words)}, "reworded"
    else:
        route, order, done = "/chat/drop", {"id": args.drop}, "deleted"
    outcome = ask(route, order)
    if outcome is None:
        sys.exit("nothing is serving")
    if not outcome.get("ok"):
        sys.exit(outcome.get("error", "the change was refused"))
    print(f"{done} message #{order['id']}")


def say(args):
    """Say something in a thread of the chat, open a new one under a title, or reword or delete a message said."""
    words = list(args.words)
    if any(number is not None for number in (args.edit, args.drop, args.pin, args.unpin, args.react, args.unreact)):
        change_message(args)
        return
    if not words:
        sys.exit("say what: the thread's number then the message, or the message alone with --new")
    order = {"title": args.new} if args.new is not None else {}
    if args.review is not None:
        if args.new is None:
            sys.exit("a thread is opened under a review: --review goes with --new")
        order["review"] = review_named(args.review)
    if args.new is None:
        if not words[0].isdigit() or not words[1:]:
            sys.exit("name the thread to say it in, then the message, or open a thread with --new <title>")
        order["thread"] = int(words.pop(0))
    if args.on is not None:
        order["on"] = args.on
    if args.report is not None:
        is_web = args.report.startswith(("http://", "https://"))
        order["report"] = args.report if is_web else str(pathlib.Path(args.report).resolve())
    order["text"] = written(words)
    # Each file is kept on the desk first, as a box of the page keeps what is dropped into it, and the message then
    # carries what the desk calls it.
    order["images"] = [kept_on_desk(pathlib.Path(path)) for path in args.attach or ()]
    outcome = ask("/chat", order)
    if outcome is None:
        sys.exit("nothing is serving")
    if not outcome.get("ok"):
        sys.exit(outcome.get("error", "the message was refused"))
    print(f"said [{outcome['id']}] in chat thread [{outcome['thread']}]")


def kept_on_desk(given):
    """Keep one file on the desk, as a box of the page keeps what is dropped into it, and answer with what the desk
    calls it."""
    request = urllib.request.Request(
        f"{URL}/media?name={urllib.parse.quote(given.name)}",
        data=given.read_bytes(),
        headers={"Content-Type": "application/octet-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as answer:
            held = json.loads(answer.read())
    except (urllib.error.URLError, OSError):
        sys.exit("nothing is serving")
    if not held.get("ok"):
        sys.exit(held.get("error", f"{given.name} was not kept"))
    return held["image"]


def review_named(wanted):
    """The name the desk files a review under, from a ref or a pull request as it is asked for, or as given where the
    desk serves no such review."""
    data = ask("/data") or {"branches": []}
    named = (wanted, wanted.removeprefix("#"))
    for entry in data["branches"]:
        number = (entry.get("pr") or {}).get("number")
        if entry["ref"] in named or str(number) in named:
            return f"#{number}" if number else entry["ref"]
    return wanted


def host(args):
    """Serve this repository as a host: a desk that other desks attach reviews to, and that holds them while they are
    away (see `peer`).

    It serves the reviews attached to it and nothing else, its own branches left out, and keeps serving across a
    restart. Put on the tailnet unless asked not to, so a laptop and a phone reach it, and it prints the command that
    attaches a review to it.
    """
    refresh()
    held = serve_diff.read_json(serve_diff.ATTACHED)
    refs = [record["wanted"] for record in held.values()]
    for record in held.values():
        if record.get("pull") and record["ref"].startswith("refs/diffdesk/peer/"):
            gen_diff_data.STACKED[record["ref"]] = record["pull"]
    if ask("/data") is not None:
        sys.exit("a desk already answers on this port: stop it first, or give the host a port of its own")
    # Drawn before the host answers, so whoever reads it once the host is up never finds it missing.
    serve_diff.peer_key()
    payload = (
        gen_diff_data.collect(args.dir, args.base, refs) if refs else gen_diff_data.nothing_served(args.dir, args.base)
    )
    home = gen_diff_data.home()
    gen_diff_data.write_whole(home / "diff_data.json", json.dumps(payload, separators=(",", ":")))
    template = (HERE / "diff_desk_template.html").read_text()
    gen_diff_data.write_whole(home / "diff_desk.html", gen_diff_data.render_page(template, payload))
    threading.Thread(target=hosting, args=(args,), daemon=True).start()
    serve_diff.main(serve_diff.Source(args.dir, args.base, refs), started_by=args.owner or "host", is_host=True)


def hosting(args):
    """Once the host answers: put it on the tailnet, and say how a review is attached to it."""
    while ask("/data") is None:
        time.sleep(0.2)
    url = f"http://127.0.0.1:{serve_diff.PORT}"
    if not args.no_tailnet:
        path = on_tailnet()
        tailnet(argparse.Namespace(off=False))
        status = tailscale("status", "--json")
        if path.exists() and status is not None and status.returncode == 0:
            name = json.loads(status.stdout)["Self"]["DNSName"].rstrip(".")
            url = f"https://{name}{path.read_text().strip()}"
    print(
        f"attach a review from another desk with: desk.py attach {url} {serve_diff.peer_key()} [refs ...]", flush=True
    )


def attach(args):
    """Hold the reviews this desk serves with a host, both ways, from now on (see `peer`)."""
    outcome = ask("/peers/attach", {"url": args.url, "token": args.token, "refs": args.refs})
    if outcome is None:
        sys.exit("nothing is serving; start with 'desk.py serve' first")
    if not outcome.get("ok"):
        sys.exit(outcome.get("error", "the host refused it"))
    for held in outcome["attached"]:
        print(f"{held['review']} is held with {args.url}, which reads it as {held['remote']}")


def peers(args):
    """The reviews this desk holds with a host, and where each stands with it."""
    held = (ask("/peers") or {}).get("peers")
    if held is None:
        sys.exit("nothing is serving")
    if not held:
        print("no review is held with a host")
    for key, standing in held.items():
        if standing.get("ok"):
            said = f"in step since {standing['at']}"
        elif "ok" in standing:
            said = f"out of reach: {standing.get('error')}"
        else:
            said = "not reached yet"
        print(f"{key} with {standing['url']} as {standing.get('remote')}: {said}")


def detach(args):
    """Stop holding a review with its host: both keep what they hold of it, and neither hears of the other again."""
    outcome = ask("/peers/detach", {"review": review_named(args.review)})
    if outcome is None:
        sys.exit("nothing is serving")
    if not outcome.get("ok"):
        sys.exit(outcome.get("error"))
    print(f"{args.review} is no longer held with its host")


def comments(args):
    rows = ask("/comments")
    if rows is None:
        sys.exit("nothing is serving")
    rows = rows if args.all else [row for row in rows if row.get("state") == "open"]
    print(f"{len(rows)} comment(s){'' if args.all else ' unresolved'}")
    for note in rows:
        show(note)


def sync(args):
    data = ask("/data")
    if data is None:
        sys.exit("nothing is serving")
    branch = next((entry for entry in data["branches"] if entry["pr"]), None)
    if branch is None:
        sys.exit("no branch under review has a pull request")
    outcome = ask("/sync", {"repo": data["upstream"], "pr": branch["pr"]["number"]})
    if not outcome.get("ok"):
        sys.exit(outcome.get("error", "the sync was refused"))
    print(
        f"brought {outcome['brought']} reply(ies) back, took {outcome['took']} comment(s) in, "
        f"closed {outcome['closed']} here, {outcome['gone']} deleted there"
    )


def publish(args):
    """Send the named comments to the pull request, which is the only way anything leaves this desk from here.

    It names what it sends, every time. Recording a comment and binding one both say where a remark is meant to go;
    neither sends it, and nothing sends it on a timer, so a review written here waits to be asked for.
    """
    data = ask("/data")
    if data is None:
        sys.exit("nothing is serving")
    branch = next((entry for entry in data["branches"] if entry["pr"]), None)
    if branch is None:
        sys.exit("no branch under review has a pull request")
    number = branch["pr"]["number"]
    outcome = ask("/publish", {"repo": data["upstream"], "pr": number, "seq": args.seq})
    if not outcome.get("ok"):
        sys.exit(outcome.get("error", "the post was refused"))
    where = f" {outcome['url']}" if outcome.get("url") else ""
    carried = f", {outcome['replies']} reply(ies)" if outcome.get("replies") else ""
    closed = f", {outcome['resolved']} resolved there" if outcome.get("resolved") else ""
    print(f"sent {outcome['sent']} comment(s){carried}{closed} to PR #{number}{where}")


def bind(args):
    outcome = ask("/bind", {"seq": args.seq, "github": not args.local})
    if outcome is None:
        sys.exit("nothing is serving")
    print(f"{outcome['bound']} comment(s) now {'local only' if args.local else 'bound for the pull request'}")


def edit(args):
    outcome = ask("/edit", {"seq": args.seq, "text": written(args.text), "reply": args.reply})
    if outcome is None:
        sys.exit("nothing is serving")
    if not outcome.get("ok"):
        sys.exit(outcome.get("error", "the edit was refused"))
    named = f"[{outcome['seq']}]" if args.reply is None else f"reply {args.reply} of [{outcome['seq']}]"
    print(f"rewrote {named}, {outcome['edits']} earlier wording(s) kept")


def remark(args):
    """Open a thread on a range of lines of a served review, written as the agent's.

    The thread reads as the agent's on the page, wakes the watches of everyone else, and is sent to the pull request
    only by a press on its Sync, as a remark of the reader's is.
    """
    data = ask("/data")
    if data is None:
        sys.exit("nothing is serving")
    entry = next(
        (entry for entry in data["branches"] if args.branch in (entry["ref"], f"#{(entry['pr'] or {}).get('number')}")),
        None,
    )
    if entry is None:
        sys.exit(f"{args.branch} is not under review")
    path, _, span = args.at.rpartition(":")
    first, _, last = span.partition("-")
    line, end = int(first), int(last or first)
    side = "old" if args.old else "new"
    file = next((file for file in entry["files"] if file["path"] == path), None)
    if file is None:
        sys.exit(f"{path} is not in the diff of {entry['ref']}")
    # The lines a remark can stand on are the ones the diff shows on its side: removed ones on the old side, added and
    # unchanged ones on the new, each numbered on that side.
    rows = [row for row in file["lines"] if row[0] != "h" and (row[0] == "d") == (side == "old")]
    placed = [row[1] if side == "old" else row[2] for row in rows]
    if line not in placed or end not in placed or end < line:
        sys.exit(f"{path}:{span} is not a range of lines the diff shows on the {side} side")
    top, bottom = placed.index(line), placed.index(end)
    note = {
        "branch": entry["ref"],
        "review": f"#{entry['pr']['number']}" if entry["pr"] else entry["ref"],
        "path": path,
        "line": line,
        "endLine": end,
        "side": side,
        "anchor": rows[bottom][3],
        "around": {
            "above": [row[3] for row in rows[max(0, top - 3) : top]],
            "below": [row[3] for row in rows[bottom + 1 : bottom + 4]],
        },
        "text": written(args.text),
        "images": [],
    }
    outcome = ask("/comments", {"comments": [note], "github": False})
    if outcome is None:
        sys.exit("nothing is serving")
    print(f"opened [{outcome['seq']}] on {path}:{span} ({side})")


def reply(args):
    order = {"seq": args.seq, "text": written(args.text), "whisper": args.whisper}
    if args.on is not None:
        order["on"] = args.on
    outcome = ask("/reply", order)
    if outcome is None:
        sys.exit("nothing is serving")
    if not outcome.get("ok"):
        sys.exit(outcome.get("error", "the reply was refused"))
    said = "whispered on" if args.whisper else "replied to"
    print(f"{said} [{outcome['seq']}], now {outcome['replies']} reply(ies) on it")


def forget(args):
    """Let go of the last note on a comment, which is the only one that can go: what stands under it would be left
    standing against nothing."""
    held = ask("/comments")
    if held is None:
        sys.exit("nothing is serving")
    said = next((row.get("replies") or [] for row in held if row["seq"] == args.seq), None)
    if said is None:
        sys.exit(f"no comment numbered {args.seq}")
    outcome = ask("/forget", {"seq": args.seq, "whisper": len(said) - 1})
    if not (outcome or {}).get("ok"):
        sys.exit((outcome or {}).get("error", "the note is still there"))
    print(f"forgot the last note on [{args.seq}], {len(said) - 1} thing(s) still said in it")


def resolve(args):
    outcome = ask("/resolve", {"seq": args.seq, "answer": args.answer, "resolved": not args.reopen})
    if outcome is None:
        sys.exit("nothing is serving")
    print(f"{'reopened' if args.reopen else 'closed'} {outcome['resolved']} comment(s)")


def refs(args):
    where = f"/refs?dir={urllib.parse.quote(args.dir)}&base={urllib.parse.quote(args.base)}"
    info = ask(where) or {
        "current": gen_diff_data.run(args.dir, "rev-parse", "--abbrev-ref", "HEAD").strip(),
        "upstream": gen_diff_data.canonical_repo(args.dir),
        "refs": gen_diff_data.ahead_refs(args.dir, args.base),
    }
    print(f"{args.dir} on {info['current']}, upstream {info['upstream'] or '(none)'}")
    for row in info["refs"]:
        print(f"  {row['ref']}  {row['ahead']} commit(s) ahead of {args.base}")
    for row in info.get("pulls") or []:
        print(f"  #{row['number']}  {row['title']}")


parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument(
    "--as",
    dest="agent",
    default=AGENT,
    help="the agent running this, whose name what it writes is recorded under; DIFF_DESK_AGENT by default",
)
jobs = parser.add_subparsers(dest="job", required=True)

job = jobs.add_parser("serve", help="collect the diffs and serve the review page")
job.add_argument(
    "refs",
    nargs="*",
    help="branches to review, or pull requests as numbers (3243, #3243, pr/3243); every branch ahead of the base "
    "when omitted. Write one as base..ref to read it against a base of its own, such as the branch below it in a stack",
)
job.add_argument("--dir", default=".", help="the repository to read")
job.add_argument("--base", default="upstream/main", help="the ref to diff against")
job.add_argument(
    "--stack",
    metavar="TIP",
    help="serve the stack of pull requests ending at the branch TIP, each branch against the one below it",
)
job.add_argument(
    "--local", action="store_true", help="read the branches of --stack locally rather than as their pushed heads"
)
job.add_argument(
    "--take",
    action="store_true",
    help="serve this even where a desk is already holding another review, replacing what it shows",
)
job.add_argument(
    "--owner",
    default="",
    help="a label for whoever is starting this desk, which 'stop --owner' matches against so that only they put it "
    "down; anyone may stop an unowned desk",
)
job.set_defaults(run=serve)

job = jobs.add_parser(
    "stop",
    help="stop the running desk",
    description="A desk is put down this way rather than by signal: one desk holds every review it was given, so "
    "killing it takes the page away from everyone reading any of them, with nothing said on either side.",
)
job.add_argument(
    "--owner", default="", help="stop the desk only if it was started under this label, and leave anyone else's running"
)
job.add_argument("--take", action="store_true", help="stop it even though it is holding a review someone is reading")
job.set_defaults(run=stop)

job = jobs.add_parser(
    "watch",
    help="block until someone else says something",
    description="Reports to stdout, so an agent has to be reading that stream: redirected to a file, the watch runs "
    "and reports to nobody.",
)
job.add_argument(
    "--since", type=int, default=None, help="event to resume from; where the last watch stopped by default"
)
job.add_argument(
    "--branch",
    action="append",
    help="only wake on what is said about this review, and leave the rest to whoever is watching it; repeatable",
)
job.add_argument("--once", action="store_true", help="stop after the first thing said, rather than keeping watch")
job.add_argument("--chat", action="store_true", help="hear the chat alone, and nothing said on the threads of the diff")
job.add_argument("--timeout", type=float, default=0.0, help="give up after this many seconds; 0 waits forever")
job.set_defaults(run=watch)

job = jobs.add_parser("comments", help="what has been submitted")
job.add_argument("--all", action="store_true", help="include the ones already addressed")
job.set_defaults(run=comments)

job = jobs.add_parser("publish", help="send the named comments to the pull request")
job.add_argument("seq", nargs="+", type=int, help="the comments to send, by number; nothing is sent unnamed")
job.set_defaults(run=publish)

job = jobs.add_parser("sync", help="bring back what the pull request holds")
job.set_defaults(run=sync)

job = jobs.add_parser("bind", help="aim comments at the pull request, or keep them local")
job.add_argument("seq", nargs="+", type=int)
job.add_argument("--local", action="store_true", help="keep them out of the pull request instead")
job.set_defaults(run=bind)

job = jobs.add_parser("edit", help="rewrite a comment or one of its replies, keeping what it said before")
job.add_argument("seq", type=int)
job.add_argument("text", nargs="+", help="the new wording, or - to read it from standard input")
job.add_argument(
    "--reply", type=int, default=None, help="rewrite this reply of the comment instead, by its place in the thread"
)
job.set_defaults(run=edit)

job = jobs.add_parser("remark", help="open a thread on lines of a review, as the agent's")
job.add_argument("branch", help="the review, as its ref or its pull request (#3243)")
job.add_argument("at", help="the lines, as path:line or path:line-endLine")
job.add_argument("text", nargs="+", help="the remark, shown on the page, or - to read it from standard input")
job.add_argument("--old", action="store_true", help="stand on removed lines, numbered as they were")
job.set_defaults(run=remark)

job = jobs.add_parser("reply", help="answer a comment without closing it")
job.add_argument("seq", type=int)
job.add_argument(
    "text", nargs="+", help="the reply, shown under the comment on the page, or - to read it from standard input"
)
job.add_argument(
    "--whisper", action="store_true", help="leave it as a whisper, which stays on this desk whatever is sent"
)
job.add_argument("--on", type=int, help="answer what was said at this place in the thread rather than the remark")
job.set_defaults(run=reply)

job = jobs.add_parser("forget", help="let go of the last whisper on a comment")
job.add_argument("seq", type=int)
job.set_defaults(run=forget)

job = jobs.add_parser("resolve", help="answer and close comments, or reopen them")
job.add_argument("seq", nargs="+", type=int)
job.add_argument("--answer", default="", help="the closing reply, shown under the comment on the page")
job.add_argument("--reopen", action="store_true", help="put the comments back to open instead")
job.set_defaults(run=resolve)

job = jobs.add_parser("chat", help="the threads of the chat, or one of them as plain text")
job.add_argument("thread", nargs="?", type=int, help="the thread to print whole")
job.set_defaults(run=chat)

job = jobs.add_parser("say", help="say something in a thread of the chat, or open one")
job.add_argument(
    "words",
    nargs="*",
    help="the thread's number then the message in markdown, or the message alone with --new or --edit; - as the message"
    " reads it from standard input",
)
job.add_argument("--new", metavar="TITLE", help="open a new thread under this title")
job.add_argument(
    "--review",
    metavar="REF",
    help="open the new thread under this review, so it goes to the host the review is held with; local otherwise",
)
job.add_argument("--on", type=int, metavar="N", help="answer message #N of the thread, read under it")
job.add_argument("--edit", type=int, metavar="N", help="reword message #N, said by you, with the words given")
job.add_argument("--drop", type=int, metavar="N", help="delete message #N, said by you")
job.add_argument(
    "--report",
    metavar="SOURCE",
    help="pin a report under the thread: a file (an HTML page, a PDF, a plot) or a web address",
)
job.add_argument("--pin", type=int, metavar="N", help="pin message #N over its thread")
job.add_argument("--unpin", type=int, metavar="N", help="take the pin off message #N")
job.add_argument("--react", nargs=2, metavar=("N", "KIND"), help="react to message #N: THUMBS_UP, HEART, EYES, ...")
job.add_argument("--unreact", nargs=2, metavar=("N", "KIND"), help="take your reaction KIND back from message #N")
job.add_argument(
    "--attach", action="append", metavar="PATH", help="an image or a video the message carries; repeatable"
)
job.set_defaults(run=say)

job = jobs.add_parser(
    "tailnet",
    help="reach the desk from the other devices of your tailnet, a phone included",
    description="Tailscale serves the running desk over HTTPS on this machine's name on the tailnet, to the devices "
    "of the tailnet alone. 'desk.py stop' takes it off as well.",
)
job.add_argument("--off", action="store_true", help="take the desk off the tailnet")
job.set_defaults(run=tailnet)

job = jobs.add_parser(
    "home",
    help="serve the home page listing every desk of this machine, which the first desk starts on its own",
    description=f"The home page answers on 127.0.0.1:{serve_diff.HOME_PORT} (DIFF_DESK_HOME_PORT names another port) "
    "and goes once no desk has been running for a while.",
)
job.set_defaults(run=home)

job = jobs.add_parser(
    "host",
    help="serve as a host that other desks attach reviews to, and that holds them while they are away",
    description="Serves the reviews attached to it and nothing else. Put on the tailnet unless --no-tailnet, and "
    "prints the command that attaches a review to it.",
)
job.add_argument("--dir", default=".", help="the repository the attached reviews are read in")
job.add_argument("--base", default="upstream/main")
job.add_argument("--no-tailnet", action="store_true", help="answer on 127.0.0.1 alone")
job.add_argument("--owner", default="", help="a label for whoever is starting this host, as 'serve --owner' takes")
job.set_defaults(run=host)

job = jobs.add_parser("attach", help="hold the reviews served here with a host, both ways")
job.add_argument("url", help="where the host answers, as 'desk.py host' prints it")
job.add_argument("token", help="the host's key, as 'desk.py host' prints it")
job.add_argument(
    "refs", nargs="*", help="the reviews to hold there, as refs or pull requests; every one served if none"
)
job.set_defaults(run=attach)

job = jobs.add_parser("peers", help="the reviews held with a host, and where each stands")
job.set_defaults(run=peers)

job = jobs.add_parser("detach", help="stop holding a review with its host")
job.add_argument("review", help="the review, as its ref or its pull request (#3243)")
job.set_defaults(run=detach)

job = jobs.add_parser("refs", help="the branches ahead of a base, and the open pull requests")
job.add_argument("--dir", default=".")
job.add_argument("--base", default="upstream/main")
job.set_defaults(run=refs)

if __name__ == "__main__":
    known = parser.parse_args()
    AGENT = known.agent
    known.run(known)
