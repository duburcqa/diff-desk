"""Collect a git range as reviewable data: whole branch and per commit, for any repository and any base."""

import functools
import hashlib
import io
import itertools
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import tokenize


def github():
    """The command that talks to GitHub. Overridable so a test can answer for it without a network or a login."""
    return shlex.split(os.environ.get("DIFF_DESK_GH", "gh"))


def home():
    """Where the desk keeps its payload, its page and the comments it has collected."""
    where = pathlib.Path(os.environ.get("DIFF_DESK_HOME", pathlib.Path.home() / ".claude" / "diff-desk"))
    where.mkdir(parents=True, exist_ok=True)
    return where


def write_whole(path, content):
    """Replace a file in one step, text or bytes, so a reader finds what it held before or what it holds now.

    Written beside it under a name of its own and moved over it: a file truncated and then written is read empty or
    cut short meanwhile, and two writers sharing one spare name would each move the other's half-written spare.
    """
    handle, spare = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".writing")
    with os.fdopen(handle, "wb" if isinstance(content, bytes) else "w") as out:
        out.write(content)
    os.replace(spare, path)


def run(root, *args):
    """Ask git something. A command that fails answers with nothing, which every caller reads as absence.

    A checkout removed from under a desk still serving it fails too: git is never started in a directory that is gone,
    and a desk asked about it in the background, as when GitHub answers, has nobody to raise to.

    Asked without the locks git takes only to save work for later: `git status` otherwise locks the index to refresh
    it, and a desk reading the branch whenever a page asks would make the reader's own `git checkout` or `git commit`
    fail on that lock.
    """
    try:
        command = ["git", "--no-optional-locks", *args]
        return subprocess.run(command, capture_output=True, text=True, cwd=root, check=False).stdout
    except (FileNotFoundError, NotADirectoryError):
        return ""


# What gh says when the call never left this machine: nothing resolved, nothing connected, no handshake made. GitHub
# cannot have acted on any of these, so repeating them costs nothing whatever the call was.
UNREACHED = ("error connecting", "no such host", "connection refused", "tls handshake")
# What gh says when the answer went missing on the way back, which says nothing about what GitHub did with the call
# first: it may have received it, acted on it, and lost only the answer.
UNANSWERED = ("connection reset", "timeout", "timed out", "deadline exceeded")
# What GitHub itself answered, which says the same however often it is asked.
ANSWERED = ("http 401", "http 403", "http 404", "http 422", "not found", "bad credentials")


def worth_asking_again(told, *, repeatable):
    """Whether a failed gh call is worth making again - and safe to.

    Judged on what gh said, since its exit status is the same whatever went wrong. A call that never left the machine is
    always worth repeating. A call whose answer went missing is repeated only when the caller says asking twice cannot
    be told from asking once: GitHub may have acted on it already, and a second reply or a second review landing on a
    pull request is a mess no failure justifies. A refusal is an answer, and an answer does not change for being asked
    again.
    """
    said = " ".join(told.lower().split())
    if any(phrase in said for phrase in ANSWERED):
        return False
    if any(phrase in said for phrase in UNREACHED):
        return True
    return repeatable and any(phrase in said for phrase in UNANSWERED)


def gh(*args, repeatable, given=None, cwd=None, budget=120):
    """Ask GitHub something, and ask again when what came back was a stumble rather than an answer.

    `repeatable` is the caller's word on whether asking twice can be told from asking once. A read, a resolution and a
    deletion can be repeated whatever went wrong, since asking again is told the same thing. Anything that posts - a
    reply, a review - can only be repeated when the call provably never left the machine.

    Three attempts a fraction of a second apart, all of them inside one budget: a reader is waiting in front of the
    page, so the whole call answers within it however many attempts it takes, and the last attempt is the one that
    reports. Nothing is said to the reader while an earlier attempt is being made good.

    A call that never answers within its budget is an answer too, a failed one saying so, rather than an exception
    thrown at whoever is collecting a page.
    """
    words = [*github(), *args]
    told = None
    ends = time.monotonic() + budget
    for pause in (0.4, 1.2, None):
        # Never nothing, so a budget already spent still leaves the attempt that reports a moment to answer in.
        left = max(1.0, ends - time.monotonic())
        try:
            told = subprocess.run(
                words, input=given, capture_output=True, text=True, cwd=cwd, timeout=left, check=False
            )
        except subprocess.TimeoutExpired:
            told = subprocess.CompletedProcess(words, 1, "", f"no answer from GitHub within {budget:g}s")
            print(f"gh gave no answer within {budget:g}s", flush=True)
            break
        if told.returncode == 0 or pause is None:
            break
        if not worth_asking_again(told.stderr or told.stdout, repeatable=repeatable):
            break
        blip = failure_of(told)[:120]
        print(f"gh stumbled ({blip}); asking again", flush=True)
        time.sleep(pause)
    return told


def failure_of(done):
    """What a failed gh call says went wrong: gh's own line, followed by the reasons GitHub gave.

    gh prints only the status of a refused call, such as `Validation Failed (HTTP 422)`, and leaves the body GitHub
    answered with on standard output, which is where the reasons are: a line outside the diff, a field it does not take.
    """
    try:
        body = json.loads(done.stdout or "null")
    except json.JSONDecodeError:
        body = None
    errors = body.get("errors") if isinstance(body, dict) else None
    reasons = [
        (item.get("message") or " ".join(str(item[key]) for key in ("field", "code") if item.get(key)))
        if isinstance(item, dict)
        else str(item)
        for item in errors or ()
    ]
    status = " ".join((done.stderr or ("" if reasons else done.stdout)).split())
    return ": ".join(part for part in (status, "; ".join(reason for reason in reasons if reason)) if part)


# What GitHub last answered, filed by question, for the life of the desk: the slug a remote's name resolves to, the
# open pull requests of a repository, who the reader is. Everything that decorates a diff is read from here and asked
# again in the background (see `recalled`), so collecting a page never waits on GitHub. The pull request each branch
# is opened as outlives the desk (see `remembered_pulls` in serve_diff), the rest is asked again by the next one.
REMEMBERED = {}
# The questions out right now, and the ones asked again while they were out, which are asked once more as they land:
# a question is never out twice, and nobody who asked is answered with older news than their asking. Both are changed
# under the one lock, so a question landing and one arriving at the same moment never lose each other.
ASKING = set()
WANTED = set()
ASKING_LOCK = threading.Lock()
# The local branch each pull request served by number is read from, filed by number (see `local_head`), so the stamp a
# page polls follows the commits made there as well as the head fetched from GitHub.
LOCAL_HEADS = {}
# Called with the key of every answer that changed what is remembered, which is how a desk learns to decorate what it
# serves again (see serve_diff).
LISTENERS = []


def answered(key, ask, args):
    """Ask GitHub one question, file the answer when there is one and it is news, and ask again while it is wanted."""
    while True:
        told = ask(*args)
        if told is not None and told != REMEMBERED.get(key):
            REMEMBERED[key] = told
            for listener in LISTENERS:
                listener(key)
        with ASKING_LOCK:
            if key not in WANTED:
                ASKING.discard(key)
                return
            WANTED.discard(key)


def recalled(key, ask, *args):
    """What GitHub last answered to `ask(*args)`, filed under `key`, while it is asked again in the background.

    The question is asked over, once it has landed when it is out already, and what is remembered is returned at once:
    the last answer, or None where GitHub has never answered. `ask` answers None for no answer, which leaves what is
    remembered standing. Nothing here waits on GitHub: an answer lands in its own time and the listeners are told (see
    LISTENERS).
    """
    with ASKING_LOCK:
        if key in ASKING:
            WANTED.add(key)
        else:
            ASKING.add(key)
            threading.Thread(target=answered, args=(key, ask, args), daemon=True).start()
    return REMEMBERED.get(key)


def slug_of(named):
    """The slug GitHub files a repository under, followed through renames, or None when it does not answer."""
    told = gh("api", f"repos/{named}", "--jq", ".full_name", repeatable=True, budget=10)
    return (told.stdout.strip() or None) if told.returncode == 0 else None


def canonical_repo(root):
    """The slug pull requests live under, followed through renames so the API does not answer with a redirect.

    The rename is followed in the background and remembered (see `recalled`), and a name GitHub has never answered for
    is taken as it stands, since a page must not lose its links to the pull requests over a failed request. Which
    remotes a repository has is read from disk each time, so one added or removed under the desk is noticed.
    """
    for remote in ("upstream", "origin"):
        url = run(root, "remote", "get-url", remote).strip()
        if not url:
            continue
        match = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
        if not match:
            continue
        named = match.group(1)
        return recalled(f"slug:{named}", slug_of, named) or named
    return ""


PULL = re.compile(r"^(?:#|pr[/-])?(\d+)$", re.IGNORECASE)


def own_base(wanted, base):
    """The base a ref is read against, and the ref: a ref written `base..ref` names its own, any other takes the desk's.

    A stack of branches is reviewed one branch at a time, each against the branch below it, so what each one adds is
    all its page shows. Git refuses `..` in a branch name, so the spelling cannot be mistaken for one.
    """
    own, dots, ref = str(wanted).strip().partition("..")
    return (own or base, ref) if dots and ref else (base, str(wanted).strip())


def pull_number(ref):
    """The pull request a ref names, when it names one rather than a branch."""
    match = PULL.match(str(ref).strip())
    return int(match.group(1)) if match else None


def fetch_pull(root, upstream, number):
    """Bring a pull request's head into a local ref, and describe it.

    Fetched by number through the upstream repository, so neither the fork it lives on nor the branch name it uses has
    to be known, and a head force-pushed since the last look is picked up.

    A head fetched earlier stays reviewable while GitHub is unreachable: whatever cannot be read or fetched falls back
    to what is already on disk, and only a pull request with nothing local behind it is refused.
    """
    local = f"refs/diffdesk/pull/{number}"
    held = run(root, "rev-parse", "--verify", "--quiet", local).strip()
    fetched = {"number": number, "title": f"#{number}", "url": "", "headRefName": local}
    if not upstream:
        if held:
            return local, fetched
        raise RuntimeError(f"#{number} needs a GitHub remote to resolve against, and this repository has none")
    wanted = "number,title,url,headRefName,baseRefName"
    seen = gh("pr", "view", str(number), "--repo", upstream, "--json", wanted, repeatable=True, cwd=root, budget=60)
    read = None
    if seen.returncode == 0:
        try:
            read = json.loads(seen.stdout)
        except json.JSONDecodeError:
            # An answer that is not one is no answer: treated as a failed read rather than crashing the collection.
            read = None
    if read is not None:
        request = read
    elif held:
        print(f"#{number} could not be read from {upstream}; showing the head fetched earlier", flush=True)
        request = fetched
    else:
        told = failure_of(seen)[:200] or "no answer"
        raise RuntimeError(f"#{number} could not be read from {upstream}: {told}")
    brought = subprocess.run(
        ["git", "fetch", "--quiet", f"https://github.com/{upstream}.git", f"+refs/pull/{number}/head:{local}"],
        capture_output=True,
        text=True,
        cwd=root,
        timeout=300,
        check=False,
    )
    if brought.returncode != 0:
        if not held:
            raise RuntimeError(f"#{number} could not be fetched: {' '.join(brought.stderr.split())[:200]}")
        print(f"#{number} could not be fetched; showing the head fetched earlier", flush=True)
    return local, request


def local_head(root, ref, request):
    """The ref a fetched pull request is read from: the local branch it is worked on, when that builds on the fetch.

    A pull request is fetched as GitHub holds it, so the commits made on its branch and not pushed yet would stay out of
    the review until they are. The local branch named after the head of the pull request holds everything the fetch
    does and the work waiting to be pushed whenever the fetched head is one of its ancestors, and it is read instead.
    """
    name = request.get("headRefName") or ""
    if not name or not run(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}").strip():
        return ref
    builds = subprocess.run(["git", "merge-base", "--is-ancestor", ref, f"refs/heads/{name}"], cwd=root, check=False)
    return name if builds.returncode == 0 else ref


def desk_version():
    """What the tool on disk is, as a digest of the code it is made of, so a page can tell it is behind the tool.

    A page holds the script it was rendered with, and serving fast-forwards the desk and restarts into whatever has
    been published since. Nothing about the review changes when that happens, so the branch stamp says nothing, and
    the reader is left pressing a page that was fixed hours ago.
    """
    here = pathlib.Path(__file__).parent
    said = hashlib.sha1()
    pages = ("diff_desk_template.html", "home_template.html")
    for name in (*pages, "gen_diff_data.py", "serve_diff.py", "desk.py", "semantic.py", "peer.py"):
        held = here / name
        said.update(held.read_bytes() if held.exists() else b"")
    return said.hexdigest()[:12]


# What the desk answering is running, taken once as it starts. The files it is made of move on under it - the tool is
# updated while a desk is up - and the page it renders comes from those newer files while the endpoints answering that
# page are the ones this process started with. A page asking for something this desk has never had is the shape of it,
# so the two are kept apart and compared rather than both read off the disk, where they always agree.
RUNNING = desk_version()


def render_page(template, payload):
    """The page as served: the payload and the grammar inlined, stamped with the moment it was built.

    The grammar is the vendored highlight.js, written into the page rather than fetched by it: the desk serves one file
    and a review reads the same with the network gone.
    """
    body = json.dumps(payload, separators=(",", ":")).replace("</script", "<\\/script")
    stamp = time.strftime("built %H:%M:%S")
    grammar = (pathlib.Path(__file__).parent / "vendor" / "highlight.min.js").read_text()
    return template.replace("__DIFF_DATA__", body).replace("__HIGHLIGHT__", grammar).replace("__BUILD__", stamp)


def string_opening(text, line_no):
    """The delimiter opening the Python string a line stands inside, or "" for a line standing in code.

    A hunk is painted on its own and starts wherever the diff cut it, so a line inside a docstring opened above the hunk
    reads as code. Handing the painter the delimiter puts the line back inside its string.
    """
    if line_no < 1:
        return ""
    spans, broken = string_spans(text)
    if broken is not None and line_no > broken:
        return ""
    # The innermost string holding the line, which is the one opened last: a string inside an f-string is read as such.
    inside = max((span for span in spans if span[0] < line_no <= span[1]), default=None)
    return inside[2] if inside else ""


@functools.lru_cache(maxsize=256)
def string_spans(text):
    """The strings of a Python file, each as the line it opens on, the line it closes on and its opening delimiter.

    Also the line the file stops reading as Python at, or None for a file that reads whole: past it no line is said to
    stand inside anything, and an f-string still open there is taken to run up to it. Read once per text, since every
    hunk of a file asks about the same one.
    """
    spans = []
    opened = []
    broken = None
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.STRING:
                delimiter = re.match(r"[rRbBuUfF]*(\"\"\"|'''|\"|')", token.string).group(0)
                spans.append((token.start[0], token.end[0], delimiter))
            elif token.type == tokenize.FSTRING_START:
                opened.append((token.start[0], token.string))
            elif token.type == tokenize.FSTRING_END and opened:
                start, delimiter = opened.pop()
                spans.append((start, token.end[0], delimiter))
    # Tokenizing stops at the first line it cannot read, which is where the file stops reading as Python.
    except tokenize.TokenError as error:
        broken = error.args[1][0]
    except SyntaxError as error:
        broken = error.lineno or 1
    spans.extend((start, broken, delimiter) for start, delimiter in opened)
    return tuple(spans), broken


def file_text(root, rev, path):
    """What a file reads as at a revision, the working tree standing for an empty revision, or "" where it has none."""
    return file_texts(root, [(rev, path)])[(rev, path)]


def file_texts(root, wanted):
    """What files read as at revisions, each wanted as a (revision, path) pair, asked of git all at once.

    The working tree stands for an empty revision, and a file a revision has none of reads as "".
    """
    texts = {}
    asked = []
    for rev, path in dict.fromkeys(wanted):
        if rev:
            asked.append((rev, path))
        else:
            file = pathlib.Path(root) / path
            texts[(rev, path)] = file.read_text(errors="replace") if file.is_file() else ""
    if not asked:
        return texts
    try:
        out = subprocess.run(
            ["git", "cat-file", "--batch=%(objectsize)"],
            input="".join(f"{rev}:{path}\n" for rev, path in asked).encode(),
            capture_output=True,
            cwd=root,
            check=False,
        ).stdout
    except (FileNotFoundError, NotADirectoryError):
        out = b""
    # Each answer is a line holding the size of what was found, then that content and a newline. One naming nothing is
    # a line saying it is missing, and an answer cut short by git failing leaves the rest unanswered.
    at = 0
    for spec in asked:
        end = out.find(b"\n", at)
        header = out[at:end] if end >= 0 else b""
        if header.isdigit():
            size = int(header)
            texts[spec] = out[end + 1 : end + 1 + size].decode(errors="replace")
            at = end + 1 + size + 1
        else:
            texts[spec] = ""
            at = end + 1 if end >= 0 else len(out)
    return texts


def mark_strings(root, files, old_rev, new_rev):
    """Note on each hunk of a Python file the string delimiter its old and its new side start inside.

    The note is a fifth member of the hunk header row (see 'string_opening' for what it holds and why).
    """
    marked = [entry for entry in files if not entry["binary"] and entry["path"].endswith(".py")]
    texts = file_texts(root, [(rev, entry["path"]) for entry in marked for rev in (old_rev, new_rev)])
    for entry in marked:
        for row in entry["lines"]:
            if row[0] == "h":
                sides = [texts[(rev, entry["path"])] for rev in (old_rev, new_rev)]
                row.append([string_opening(text, line_no) for text, line_no in zip(sides, row[1:3], strict=True)])


def parse(diff):
    files = []
    current = None
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            match = re.match(r"diff --git a/(.*) b/(.*)", line)
            path = match.group(2) if match else line
            current = {"path": path, "added": 0, "removed": 0, "lines": [], "binary": False}
            files.append(current)
            continue
        if current is None:
            continue
        if line.startswith("Binary files"):
            current["binary"] = True
            continue
        if line.startswith(("index ", "--- ", "+++ ", "old mode", "new mode", "similarity index", "rename ")):
            continue
        if line.startswith("new file mode"):
            current["state"] = "added"
            continue
        if line.startswith("deleted file mode"):
            current["state"] = "deleted"
            continue
        if line.startswith("@@"):
            match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)", line)
            old_no = int(match.group(1)) if match else 0
            new_no = int(match.group(2)) if match else 0
            current["lines"].append(["h", old_no, new_no, match.group(3).strip() if match else line])
            current["_old"], current["_new"] = old_no, new_no
            continue
        kind = {"+": "a", "-": "d"}.get(line[:1], "c")
        if kind == "a":
            current["lines"].append(["a", 0, current.get("_new", 0), line[1:]])
            current["_new"] = current.get("_new", 0) + 1
            current["added"] += 1
        elif kind == "d":
            current["lines"].append(["d", current.get("_old", 0), 0, line[1:]])
            current["_old"] = current.get("_old", 0) + 1
            current["removed"] += 1
        else:
            current["lines"].append(["c", current.get("_old", 0), current.get("_new", 0), line[1:]])
            current["_old"] = current.get("_old", 0) + 1
            current["_new"] = current.get("_new", 0) + 1
    for entry in files:
        entry.pop("_old", None)
        entry.pop("_new", None)
        # A digest of the hunks, so a page can tell a file it already reviewed from one that moved under it.
        body = "\n".join("".join(str(part) for part in line[:4]) for line in entry["lines"])
        entry["digest"] = hashlib.sha1(body.encode()).hexdigest()[:12]
    return files


def open_pulls(root, upstream):
    """Every open pull request of a repository, each naming the owner and the branch it is opened from, or None.

    One listing, matched locally: asking per ref costs a request each and a single hiccup silently drops that branch's
    link. None is what GitHub not answering comes to.
    """
    listing = ("pr", "list", "--repo", upstream, "--state", "open", "--limit", "200")
    fields = "number,url,title,headRefName,headRepositoryOwner"
    told = gh(*listing, "--json", fields, repeatable=True, cwd=root, budget=15)
    if told.returncode != 0:
        return None
    try:
        rows = json.loads(told.stdout or "[]")
    except json.JSONDecodeError:
        return None
    # The owner is kept as a login alone, which is all a branch is matched on.
    for row in rows:
        row["headOwner"] = ((row.pop("headRepositoryOwner", None) or {}).get("login") or "").lower()
    return rows


def pull_requests(root, upstream):
    """Every open pull request as GitHub last listed them (see `open_pulls` and `recalled`)."""
    return recalled(f"pulls:{upstream}", open_pulls, root, upstream) or []


def owner_of(url):
    """The owner of the GitHub repository a remote URL names, lowercased, or None for a URL elsewhere."""
    match = re.search(r"github\.com[:/]([^/]+)/", url)
    return match.group(1).lower() if match else None


def pull_of(root, ref, requests):
    """The open pull request a local branch is opened as, or None.

    The one opened from where the branch is pushed - the owner and the branch of its upstream - whatever the branch is
    called locally. Without an upstream, or with one no pull request is opened from, the one opened from a branch of the
    same name: from a repository among the remotes of the checkout when there is one, else the only one, since an
    ambiguous name links to nothing rather than to somebody else's work.
    """
    pushed = run(root, "for-each-ref", "--format=%(upstream:remotename)%00%(upstream:remoteref)", f"refs/heads/{ref}")
    remote, _, merged = pushed.strip().partition("\0")
    if remote and merged.startswith("refs/heads/"):
        owner = owner_of(run(root, "remote", "get-url", remote).strip())
        name = merged.removeprefix("refs/heads/")
        for row in requests:
            if (row.get("headOwner"), row["headRefName"]) == (owner, name):
                return row
    same = [row for row in requests if row["headRefName"] == ref]
    owners = {owner_of(url) for url in run(root, "remote", "-v").split()} - {None}
    ours = [row for row in same if row.get("headOwner") in owners]
    return ours[0] if len(ours) == 1 else same[0] if len(same) == 1 else None


def builds_on(root, lower, upper):
    """Whether `upper` holds every commit of `lower`."""
    return subprocess.run(["git", "merge-base", "--is-ancestor", lower, upper], cwd=root, check=False).returncode == 0


# The pull request each branch of a stack is opened as, filed by the ref it is served as, since a stack read from a fork
# has pull requests the upstream listing does not hold (see `decorate`).
STACKED = {}


def stack_pulls(root, remote):
    """Every open pull request of the repository a remote names, keyed by its head branch, or None without an answer."""
    url = run(root, "remote", "get-url", remote).strip()
    match = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
    if not match:
        return None
    listing = ("pr", "list", "--repo", match.group(1), "--state", "open", "--limit", "200")
    told = gh(*listing, "--json", "number,url,title,headRefName,baseRefName", repeatable=True, cwd=root, budget=30)
    if told.returncode != 0:
        return None
    try:
        return {row["headRefName"]: row for row in json.loads(told.stdout or "[]")}
    except json.JSONDecodeError:
        return None


def stack_refs(root, tip, base, *, local=False):
    """The refs of the stack ending at `tip`, bottom first, each but the bottom one written against the branch below.

    The stack is read from the pull requests, following each one's base down from the one opened from `tip`, on the
    first of `origin` and `upstream` that has one. Each branch is read as that remote's pushed head, fetched first, or
    as the local branch with `local`. Without a pull request the stack is the local branches the tip builds on.
    """
    root = str(pathlib.Path(root).expanduser())
    for remote in ("origin", "upstream"):
        pulls = stack_pulls(root, remote) or {}
        if tip not in pulls:
            continue
        chain = [tip]
        while pulls[chain[-1]]["baseRefName"] in pulls and pulls[chain[-1]]["baseRefName"] not in chain:
            chain.append(pulls[chain[-1]]["baseRefName"])
        chain.reverse()
        if not local:
            run(root, "fetch", "--quiet", remote, *chain)
        names = chain if local else [f"{remote}/{name}" for name in chain]
        for name, branch in zip(names, chain, strict=True):
            STACKED[name] = {key: pulls[branch][key] for key in ("number", "url", "title", "headRefName")}
        break
    else:
        # The branches between the base and the tip, which the tip builds on, ordered by how far each is from the base.
        below = [row for row in ahead_refs(root, base) if row["ref"] != tip and builds_on(root, row["ref"], tip)]
        names = [row["ref"] for row in sorted(below, key=lambda row: row["ahead"])] + [tip]
    return [names[0], *(f"{lower}..{upper}" for lower, upper in itertools.pairwise(names))]


def ahead_refs(root, base):
    """Every local branch holding at least one commit the base does not, newest tip first."""
    rows = []
    for name in run(root, "for-each-ref", "--sort=-committerdate", "--format=%(refname:short)", "refs/heads").split():
        count = run(root, "rev-list", "--count", f"{base}..{name}").strip()
        if count not in ("", "0"):
            rows.append({"ref": name, "ahead": int(count)})
    return rows


def stamp(root, base, refs):
    """What the diffs of these refs are built from, in one string: their tips, the base, and the work on disk.

    The work on disk is taken as the content of the change, not as the list of files carrying it: an edit inside a file
    that was already modified - a rename swept through it, a comment rewritten - leaves `git status` saying exactly what
    it said before, and a page comparing that would believe it was up to date while showing the previous diff.

    Cheap enough to ask for every few seconds, which is what lets a page notice the branch has moved on without
    collecting the diffs and rebuilding itself around them.
    """
    root = str(pathlib.Path(root).expanduser())
    pairs = [own_base(wanted, base) for wanted in refs]
    heads = [LOCAL_HEADS.get(pull_number(ref), ref) for _, ref in pairs]
    bases = [own for own, _ in pairs]
    marks = [run(root, "rev-parse", ref).strip() for ref in (base, *bases, *(ref for _, ref in pairs), *heads)]
    marks.append(run(root, "status", "--porcelain").strip())
    marks.append(run(root, "diff", "HEAD").strip())
    return hashlib.sha1("\x1f".join(marks).encode()).hexdigest()[:16]


def login():
    """The login GitHub takes the reader for, or None when it does not answer."""
    done = gh("api", "user", "--jq", ".login", repeatable=True, budget=10)
    return (done.stdout.strip() or None) if done.returncode == 0 else None


def viewer():
    """Who GitHub takes the reader for, so their own words on a pull request read as theirs rather than as a login.

    Nothing is owed if there is nobody to ask: a desk served without `gh` reads every login as a login. Asked in the
    background and remembered (see `recalled`).
    """
    return recalled("viewer", login) or ""


def decorate(payload):
    """Read what GitHub adds to a payload off what it last answered, and say whether any of it changed.

    The slug pull requests live under, who the reader is, and the pull request each branch is opened as. A pull request
    served by number keeps what it was fetched as. The whole of it is stamped into `decor`, which is what a page
    compares to learn that GitHub has answered since the page was built.
    """
    root = payload["root"]
    upstream = canonical_repo(root)
    requests = pull_requests(root, upstream) if upstream else []
    payload["upstream"] = upstream
    payload["viewer"] = viewer()
    for branch in payload["branches"]:
        if not branch["ref"].startswith("refs/diffdesk/pull/"):
            branch["pr"] = pull_of(root, branch["ref"], requests) or STACKED.get(branch["ref"])
    before = payload.get("decor")
    said = [upstream, payload["viewer"], *[(branch["ref"], branch["pr"]) for branch in payload["branches"]]]
    payload["decor"] = hashlib.sha1(json.dumps(said, sort_keys=True).encode()).hexdigest()[:16]
    return payload["decor"] != before


# What each commit changes, by checkout and full commit name, read once: a commit never changes, and reading every
# commit of a long branch again is most of what collecting it would cost. Only the commits the last collect of a
# checkout read are kept, so a desk serving review after review holds no more than the one it shows.
COMMITS = {}
# How far the collect under way has got: one step per commit read and one per ref read whole. A page waiting on it shows
# this rather than nothing. The steps are counted as they become known, so the total grows as each ref is reached.
COLLECTING = {"done": 0, "total": 0}


def collect(root, base, refs):
    """The whole reviewable payload: one entry per ref, each with its per-commit breakdown.

    Read from git, and decorated with what GitHub last answered (see `decorate`), so it never waits on GitHub.
    """
    root = str(pathlib.Path(root).expanduser())
    upstream = canonical_repo(root)
    current = run(root, "rev-parse", "--abbrev-ref", "HEAD").strip()
    refs = list(refs) or [row["ref"] for row in ahead_refs(root, base)]
    data = {
        "root": root,
        "name": pathlib.Path(run(root, "rev-parse", "--show-toplevel").strip() or root).name,
        "baseRef": base,
        "base": run(root, "rev-parse", "--short", base).strip(),
        "branches": [],
    }
    data["stamp"] = stamp(root, base, refs)
    # The process collecting, which is what the state a page polls answers with: the tool on disk may have moved on from
    # it, and a page carrying that would read as behind the very desk that served it, reloading at every refresh.
    data["desk"] = RUNNING
    COLLECTING.update(done=0, total=len(refs))
    read = set()
    for wanted in refs:
        against, asked = own_base(wanted, base)
        number = pull_number(asked)
        request = None
        ref = head = asked
        if number is not None:
            ref, request = fetch_pull(root, upstream, number)
            head = LOCAL_HEADS[number] = local_head(root, ref, request)
        commits = []
        log = run(root, "log", "--format=%h%x1f%H%x1f%s", f"{against}..{head}").strip().split("\n")
        rows = [row.split("\x1f") for row in reversed(log) if row]
        COLLECTING["total"] += sum((root, full) not in COMMITS for _, full, _ in rows)
        for sha, full, subject in rows:
            if (root, full) not in COMMITS:
                files = parse(run(root, "show", "--format=", "--unified=3", full))
                mark_strings(root, files, f"{full}^", full)
                COMMITS[(root, full)] = files
                COLLECTING["done"] += 1
            commits.append({"sha": sha, "subject": subject, "files": COMMITS[(root, full)]})
            read.add((root, full))
        fork = run(root, "merge-base", against, head).strip()
        # What the ref has committed, read from the ref rather than from disk, so work saved there says nothing about
        # where the base stands.
        touched = [row for row in run(root, "diff", "--name-only", fork, head).split("\n") if row]
        carried = bool(touched) and not run(root, "diff", "--name-only", against, head, "--", *touched).strip()
        if carried:
            # The base stands where this ref stands everywhere it touched, so it has taken the work in, squashed or
            # rebased or not. What is left to review is what no commit carries, and reading from the fork point would
            # hand the base its own work back as though it were new.
            whole = run(root, "diff", "--unified=3", "HEAD") if head == current else ""
            revs = ("HEAD", "")
        else:
            # A ref is read from where it forked, so a base that moved on since does not appear in it backwards. One
            # carrying no commit of its own has only the base to be read against, which is the difference it has.
            start = fork if commits else against
            whole = (
                run(root, "diff", "--unified=3", start)
                if head == current
                else run(root, "diff", "--unified=3", start, head)
            )
            revs = (start, "" if head == current else head)
        files = parse(whole)
        mark_strings(root, files, *revs)
        COLLECTING["done"] += 1
        # A ref read against a base of its own that it does not build on, such as a stack not restacked since the branch
        # below it moved, shows everything since they forked.
        aside = against != base and not builds_on(root, against, head)
        # A ref that differs from the base nowhere has nothing to review, whatever it carries in commits.
        if not files:
            continue
        data["branches"].append(
            {
                "ref": ref,
                "baseRef": against,
                "aside": aside,
                "blurb": f"#{number}" if number else ref.split("/")[-1].replace("_", " "),
                "pr": request,
                "tip": run(root, "rev-parse", "--short", head).strip(),
                # Empty means the working tree, which is what the checked-out branch is shown as.
                "rev": "" if head == current else head,
                # What the whole branch is read against: where it forked, or the base when it has nothing of its own.
                "start": revs[0],
                "commits": commits,
                "files": files,
                "dirty": head == current,
            }
        )
    for key in [key for key in COMMITS if key[0] == root and key not in read]:
        del COMMITS[key]
    decorate(data)
    return data


def nothing_served(root, base):
    """The payload of a host no review has been attached to yet: the repository, and no branch."""
    root = str(pathlib.Path(root).expanduser())
    data = {
        "root": root,
        "name": pathlib.Path(run(root, "rev-parse", "--show-toplevel").strip() or root).name,
        "baseRef": base,
        "base": run(root, "rev-parse", "--short", base).strip(),
        "branches": [],
        "stamp": stamp(root, base, []),
        "desk": RUNNING,
    }
    decorate(data)
    return data


if __name__ == "__main__":
    payload = collect(os.environ.get("DIFF_ROOT", "."), os.environ.get("DIFF_BASE", "upstream/main"), sys.argv[1:])
    out = home() / "diff_data.json"
    write_whole(out, json.dumps(payload, separators=(",", ":")))
    template = pathlib.Path(__file__).parent / "diff_desk_template.html"
    write_whole(home() / "diff_desk.html", render_page(template.read_text(), payload))
    print(f"{sum(len(b['files']) for b in payload['branches'])} file diffs, ", end="")
    print(f"{sum(len(b['commits']) for b in payload['branches'])} commits, upstream {payload['upstream'] or '(none)'}")
    print("bytes:", out.stat().st_size)
