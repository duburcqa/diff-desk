"""A repository to review and a desk serving it, both built from scratch so no checkout or network is involved."""

import atexit
import base64
import functools
import http.server
import json
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
# The agent the suite writes and watches as, wherever a test plays the part of one rather than of the reader.
AGENT = "scribe"

# Git may reach nothing but the disk here, so the fetch a pull request ref asks for fails at once instead of spending
# the better part of a minute resolving a repository that only the stand-in for gh knows about.
os.environ["GIT_ALLOW_PROTOCOL"] = "file"
# The desk's own modules run in this process too, and settle where they keep their files and how they reach GitHub as
# they are imported. So this process gets a home of its own and no GitHub before any of them is: the reader's desk and
# their login are never a test's to touch, whatever a background answer lands on.
os.environ["DIFF_DESK_HOME"] = tempfile.mkdtemp(prefix="diff-desk-tests-")
atexit.register(shutil.rmtree, os.environ["DIFF_DESK_HOME"], ignore_errors=True)
os.environ["DIFF_DESK_GH"] = "false"
# Nor is the record of the desks running on the machine, nor its home page, which a test's desk would otherwise join and
# start on the reader's port.
os.environ["DIFF_DESK_DESKS"] = os.path.join(os.environ["DIFF_DESK_HOME"], "desks")

import gen_diff_data  # noqa: E402  (the package under test lives beside its tests)

# The two lines the fixture branch rewrites, far enough apart to leave a gap between the hunks they produce.
FIRST_EDIT = 10
SECOND_EDIT = 150
FILE_LINES = 200


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)


def until(question, seconds=10.0):
    """Wait for a state the desk reports rather than for a guessed number of milliseconds."""
    limit = time.monotonic() + seconds
    while time.monotonic() < limit:
        answer = question()
        if answer:
            return answer
        time.sleep(0.1)
    raise AssertionError("the desk never reported it")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# The home page the suite's desks start, on a port of its own (see DIFF_DESK_DESKS above).
os.environ["DIFF_DESK_HOME_PORT"] = str(free_port())

# The resolver of DOIs the suite's desks ask, on a port of its own (see `resolver`).
DOI_PORT = free_port()
os.environ["DIFF_DESK_DOI_RESOLVER"] = f"http://127.0.0.1:{DOI_PORT}"


@pytest.fixture(scope="session")
def repo(tmp_path_factory):
    """A branch that rewrites two distant lines of a long file, so hunks, a gap between them, and both sides exist."""
    root = tmp_path_factory.mktemp("repo")
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "desk@example.com")
    git(root, "config", "user.name", "Desk")
    body = [f"line {number}" for number in range(1, FILE_LINES + 1)]
    # A docstring around the first edit, opened and closed outside the lines its hunk shows, so the page has to be
    # told the hunk starts inside a string to read those lines as one.
    body[FIRST_EDIT - 6] = body[FIRST_EDIT + 4] = '"""'
    (root / "sample.py").write_text("\n".join(body) + "\n")
    (root / "kept.py").write_text("untouched\n")
    # A file whose name gives no language, which the page has nothing to read it as.
    (root / "notes.txt").write_text("def not_code\n")
    # A second long file, which no test comments on: a drag needs a stretch of rows with nothing hanging between them,
    # and comments accumulate in this desk by design - the file they are written on runs out of clean stretches.
    (root / "wide.py").write_text("\n".join(f"wide {number}" for number in range(1, 41)) + "\n")
    # A file a couple of directories down, so the file list has a tree to draw and a chain to fold.
    (root / "pkg" / "sub").mkdir(parents=True)
    # Indented, so a test can tell whether copying a selection keeps the indentation that makes code usable.
    # Followed by a class the branch deletes, long enough for the desk to sum it up rather than show it line by line.
    # Without a bracket in it, since a test counts what a search for one finds.
    (root / "pkg" / "sub" / "deep.py").write_text(
        "def area(r):\n    return 1\nthree\n\n\nclass Square:\n"
        + "".join(f"    side_{number} = {number}\n" for number in range(1, 9))
    )
    git(root, "add", "-A")
    git(root, "commit", "-m", "the file under review")
    git(root, "checkout", "-q", "-b", "feature")
    body[FIRST_EDIT - 1] = f"line {FIRST_EDIT} rewritten"
    body[SECOND_EDIT - 1] = f"line {SECOND_EDIT} rewritten"
    (root / "sample.py").write_text("\n".join(body) + "\n")
    # Written as code rather than as a line of prose, so a test can tell whether the page reads it as code: a comment,
    # a string, a number, and a docstring whose second line holds nothing that says it is one.
    (root / "added.py").write_text(
        '"""What it is for,\nsaid over two lines."""\n# said about the file\nname = "brand new"\ncount = 42\n'
    )
    wide = [f"wide {number}" for number in range(1, 41)]
    # A block of lines rather than one, so its single hunk holds rows enough for a drag to cross several of them.
    for number in range(18, 25):
        wide[number - 1] = f"wide {number} rewritten"
    (root / "wide.py").write_text("\n".join(wide) + "\n")
    (root / "pkg" / "sub" / "deep.py").write_text("def area(r):\n    return 2\nthree\n")
    (root / "notes.txt").write_text("def not_code either\n")
    git(root, "add", "-A")
    git(root, "commit", "-m", "rewrite two lines and add a file")
    git(root, "checkout", "-q", "main")
    # A branch sitting exactly at the base, to pin what happens when a ref has nothing to review.
    git(root, "branch", "parked", "main")
    return root


class Desk:
    """A running desk, addressed by URL and answering about the repository it was pointed at."""

    def __init__(self, url, repo, home):
        self.url = url
        self.repo = repo
        self.home = home

    def github_answers(self, code=0, out="", err="", rules=()):
        """What the stand-in for gh replies to the next call, so every arm of a post can be exercised in place.

        A rule is `{"match": <text found in the arguments>, "out"/"err"/"code": ...}`, for a run where resolving a
        repository, listing its pull requests and posting a review must be answered differently. It may also carry
        `"times": N` to answer only its first N matches, which is how a call is made to fail once and then succeed.
        """
        reply = {"code": code, "out": out, "err": err, "rules": list(rules)}
        (self.home / "fake_gh.spent").unlink(missing_ok=True)
        (self.home / "fake_gh.json").write_text(json.dumps(reply))

    def github_calls(self):
        """Everything the stand-in for gh was asked, in order, so a test can prove a call was made."""
        told = self.home / "fake_gh.log"
        return told.read_text().splitlines() if told.exists() else []

    def get(self, route, agent=None):
        """Ask the desk something, as the agent named where the question is an agent's own."""
        request = urllib.request.Request(f"{self.url}{route}", headers={"X-Desk-Agent": agent} if agent else {})
        with urllib.request.urlopen(request, timeout=30) as answer:
            return json.loads(answer.read() or b"null")

    def as_reader(self):
        """The cookie the page carries, which is what makes a request the reader's, read once the page has been
        served."""
        key = self.home / "reader.key"
        if not key.exists():
            self.page()
        return f"diff_desk_reader_{self.url.rsplit(':', 1)[1]}={key.read_text().strip()}"

    def cli(self, *words, agent=AGENT):
        """Run desk.py against this desk, as an agent would from the command line."""
        return subprocess.Popen(
            [sys.executable, str(ROOT / "desk.py"), *words],
            cwd=ROOT,
            env={
                **os.environ,
                "DIFF_DESK_HOME": str(self.home),
                "DIFF_DESK_PORT": self.url.rsplit(":", 1)[1],
                "DIFF_DESK_AGENT": agent,
            },
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def page(self):
        """The page itself, as a browser asks for it, which is what a reload does."""
        with urllib.request.urlopen(f"{self.url}/", timeout=60) as answer:
            return answer.read().decode()

    def attach(self, name, raw):
        """Offer one file to the desk as the page does: the bytes as the body, under the name it arrived with."""
        request = urllib.request.Request(
            f"{self.url}/media?name={urllib.parse.quote(name)}",
            data=raw,
            headers={"Content-Type": "application/octet-stream"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=60) as answer:
            return json.loads(answer.read())

    def post(self, route, payload, agent=None):
        """Ask the desk to change something, as the reader by default, or as the agent named."""
        named = {"X-Desk-Agent": agent} if agent else {"Cookie": self.as_reader()}
        request = urllib.request.Request(
            f"{self.url}{route}",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", **named},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=60) as answer:
            body = answer.read()
            return json.loads(body) if body else None


@pytest.fixture(scope="session")
def desk(repo, tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    port = free_port()
    # Said to a file rather than to a pipe: nothing here reads the desk as it talks, and a pipe nobody empties fills up
    # and stops the server mid-answer once a long enough session has been served.
    told = (home / "serve.log").open("w")
    process = subprocess.Popen(
        [sys.executable, str(ROOT / "desk.py"), "serve", "--dir", str(repo), "--base", "main", "feature"],
        cwd=ROOT,
        env={
            **os.environ,
            "DIFF_DESK_HOME": str(home),
            "DIFF_DESK_PORT": str(port),
            # GitHub is answered for by a stand-in, so posting is exercised without a network or a login.
            "DIFF_DESK_GH": f"{sys.executable} {ROOT / 'tests' / 'fake_gh.py'}",
            "FAKE_GH_SCRIPT": str(home / "fake_gh.json"),
            "FAKE_GH_LOG": str(home / "fake_gh.log"),
            # And opening a file on this machine by a stand-in that records it, so a test opens nothing for real.
            "DIFF_DESK_OPENER": f"{sys.executable} {ROOT / 'tests' / 'fake_opener.py'} {home}",
        },
        stdout=told,
        stderr=subprocess.STDOUT,
        text=True,
    )
    running = Desk(f"http://127.0.0.1:{port}", repo, home)
    running.github_answers(code=1, err="gh: Not Found (HTTP 404)")
    for _ in range(200):
        if process.poll() is not None:
            pytest.fail(f"the desk exited: {(home / 'serve.log').read_text()}")
        try:
            running.get("/data")
            break
        except (urllib.error.URLError, OSError):
            time.sleep(0.1)
    else:
        process.kill()
        pytest.fail("the desk never came up")
    yield running
    process.terminate()
    process.wait(timeout=10)
    told.close()


@pytest.fixture(scope="session")
def shot():
    """One image for whatever a comment is made to carry: 64 pixels square, so a thumbnail of it has a real size."""
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAATUlEQVR42u3PQQkAAAgEsItoRKNeBN/CYAWWzP4mICAgICAgICAgICAg"
        "ICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgIHApZQUA4hE4GpMAAAAASUVORK5CYII="
    )


@pytest.fixture(scope="session")
def payload(repo):
    return gen_diff_data.collect(str(repo), "main", ["feature"])


class QuietPage(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


# The citation the resolver gives of the paper the suite names (see Resolver).
CITED = {
    "title": "Smoothed Particle Hydrodynamics With Anisotropic Adaptive Spatial Resolution",
    "container-title": "International Journal for Numerical Methods in Engineering",
    "author": [
        {"given": "Yifan", "family": "Zhang"},
        {"given": "Haonan", "family": "Jiang"},
        {"given": "Yuan", "family": "Lin"},
        {"given": "Can", "family": "Huang"},
    ],
    "issued": {"date-parts": [[2025, 12, 11]]},
    "abstract": "<jats:p>Particles resolve space anisotropically.</jats:p>",
}


class Resolver(http.server.BaseHTTPRequestHandler):
    """doi.org as a program meets it: the citation of a paper when asked for one, and otherwise a redirect to the page
    of its publisher, which refuses programs as most of them do."""

    def do_GET(self):
        if self.path == "/10.1002/nme.70206" and "citationstyles" in self.headers.get("Accept", ""):
            body = json.dumps(CITED).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.citationstyles.csl+json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/refused":
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(302)
            self.send_header("Location", "/refused")
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args):
        pass


class Mounted(http.server.BaseHTTPRequestHandler):
    """What Tailscale does to a page it serves under a path: the path is taken off before the request is forwarded."""

    def do_GET(self):
        mount = self.server.mount
        if self.path != mount and not self.path.startswith(f"{mount}/") and not self.path.startswith(f"{mount}?"):
            self.send_error(404)
            return
        try:
            with urllib.request.urlopen(f"{self.server.target}{self.path[len(mount) :] or '/'}", timeout=30) as answer:
                status, kind, body = answer.status, answer.headers.get("Content-Type", ""), answer.read()
        except urllib.error.HTTPError as refusal:
            status, kind, body = refusal.code, refusal.headers.get("Content-Type", ""), refusal.read()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def mounted():
    """Serve an address under a path of its own, as Tailscale does on the tailnet: `mounted(target, "/path")` answers
    the address the page is reached at there."""
    servers = []

    def mount(target, path):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", free_port()), Mounted)
        server.target, server.mount = target, path
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}{path}"

    yield mount
    for server in servers:
        server.shutdown()


@pytest.fixture(scope="session")
def resolver():
    """The resolver of DOIs the desks ask (see DIFF_DESK_DOI_RESOLVER), answering as doi.org does."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", DOI_PORT), Resolver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield os.environ["DIFF_DESK_DOI_RESOLVER"]
    server.shutdown()


@pytest.fixture
def site(tmp_path):
    """A web page of our own on a port of its own, which a link of the chat is shown by: what it says of itself."""
    (tmp_path / "page.html").write_text(
        '<html><head><title>Not this</title><meta property="og:title" content="Standing-wave benchmark">'
        '<meta property="og:description" content="Energy over five periods">'
        '<meta property="og:image" content="/plot.png">'
        "</head><body></body></html>"
    )
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", free_port()), functools.partial(QuietPage, directory=tmp_path)
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


class Between(http.server.BaseHTTPRequestHandler):
    """The network between a laptop and its host, which a test cuts to put them out of each other's reach."""

    def forward(self):
        if self.server.is_cut:
            self.send_error(502)
            return
        length = int(self.headers.get("Content-Length") or 0)
        request = urllib.request.Request(
            f"{self.server.target}{self.path}",
            data=self.rfile.read(length) if length else None,
            headers={key: value for key, value in self.headers.items() if key in ("Authorization", "Content-Type")},
            method=self.command,
        )
        try:
            with urllib.request.urlopen(request, timeout=600) as answer:
                status, kind, body = answer.status, answer.headers.get("Content-Type", ""), answer.read()
        except urllib.error.HTTPError as refusal:
            status, kind, body = refusal.code, refusal.headers.get("Content-Type", ""), refusal.read()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = forward

    def log_message(self, *args):
        pass


def started(words, home, port, told):
    """A desk started from the command line, answering once it says what it serves."""
    return subprocess.Popen(
        [sys.executable, str(ROOT / "desk.py"), *words],
        cwd=ROOT,
        env={
            **os.environ,
            "DIFF_DESK_HOME": str(home),
            "DIFF_DESK_PORT": str(port),
            "DIFF_DESK_PEER_EVERY": "0.3",
            "DIFF_DESK_PEER_RESTING": "0.5",
            "DIFF_DESK_GH": f"{sys.executable} {ROOT / 'tests' / 'fake_gh.py'}",
            "FAKE_GH_SCRIPT": str(home / "fake_gh.json"),
            "FAKE_GH_LOG": str(home / "fake_gh.log"),
        },
        stdout=told,
        stderr=subprocess.STDOUT,
        text=True,
    )


class Pair:
    """A laptop and its host, and the network between them."""

    def __init__(self, laptop, host, between):
        self.laptop, self.host, self.between = laptop, host, between

    def rows(self, desk, review):
        return [row for row in desk.get("/comments") if row.get("review") == review]

    def held(self, desk, uid):
        return next((row for row in desk.get("/comments") if row.get("uid") == uid), None)


@pytest.fixture(scope="module")
def pair(repo, tmp_path_factory):
    desks, processes, logs = [], [], []
    for side in ("laptop", "host"):
        root = tmp_path_factory.mktemp(f"{side}-repo")
        git(root, "clone", "--quiet", str(repo), ".")
        git(root, "config", "user.email", "desk@example.com")
        git(root, "config", "user.name", "Desk")
        if side == "laptop":
            git(root, "checkout", "--quiet", "feature")
        home, port = tmp_path_factory.mktemp(f"{side}-home"), free_port()
        (home / "fake_gh.json").write_text(json.dumps({"code": 1, "err": "gh: Not Found (HTTP 404)"}))
        told = (home / "serve.log").open("w")
        logs.append(told)
        words = ["serve", "--dir", str(root), "--base", "main", "feature"]
        if side == "host":
            words = ["host", "--dir", str(root), "--base", "main", "--no-tailnet"]
        processes.append(started(words, home, port, told))
        desks.append(Desk(f"http://127.0.0.1:{port}", root, home))
        until(lambda desk=desks[-1]: desk.get("/data") is not None if answers(desk) else False, seconds=60)
    between = http.server.ThreadingHTTPServer(("127.0.0.1", free_port()), Between)
    between.target, between.is_cut = desks[1].url, False
    threading.Thread(target=between.serve_forever, daemon=True).start()
    yield Pair(desks[0], desks[1], between)
    between.shutdown()
    for process in processes:
        process.terminate()
        process.wait(timeout=10)
    for told in logs:
        told.close()


def answers(desk):
    try:
        desk.get("/state")
    except (urllib.error.URLError, OSError):
        return False
    return True


def attached(pair):
    """The feature branch of the laptop attached to the host, once, and what each desk files it under."""
    if not (pair.laptop.home / "peers.json").exists():
        key = (pair.host.home / "peer.key").read_text().strip()
        url = f"http://127.0.0.1:{pair.between.server_address[1]}"
        done = pair.laptop.cli("attach", url, key, "feature")
        out, _ = done.communicate(timeout=120)
        assert done.returncode == 0, out
    record = json.loads((pair.laptop.home / "peers.json").read_text())["feature"]
    return record["key"], record["remote"]
