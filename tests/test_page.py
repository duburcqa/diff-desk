"""The page, driven in every engine available: selecting lines, commenting on a range, and filling the gaps.

Pointer handling and sticky positioning differ between engines, so these run per engine rather than once. A missing
engine is skipped, never silently dropped from the run.
"""

import base64
import json
import math
import os
import pathlib
import re
from urllib.parse import quote

import pytest

import gen_diff_data
from conftest import AGENT, FIRST_EDIT, SECOND_EDIT, attached, until

playwright = pytest.importorskip("playwright.sync_api")

ENGINES = ("chromium", "webkit", "firefox")
STEP = 20
# The file the reader is on: the card whose head sits nearest the bar floating over the top of the page.
NEAREST = """() => {
  const covered = document.querySelector('header').getBoundingClientRect().bottom;
  const cards = [...document.querySelectorAll('section.file')];
  const near = cards.map((card) => Math.abs(card.getBoundingClientRect().top - covered));
  return cards[near.indexOf(Math.min(...near))].dataset.path;
}"""


@pytest.fixture(scope="module")
def play():
    with playwright.sync_playwright() as running:
        yield running


# An engine's run stands alone - its own browser, and, in a parallel run, its own desk - so each is a group of its own
# and the three go side by side.
@pytest.fixture(scope="module", params=[pytest.param(kind, marks=pytest.mark.xdist_group(kind)) for kind in ENGINES])
def browser(play, request):
    kind = getattr(play, request.param)
    # Chromium keeps the scrollbar a reader with scrollbars shown sees, standing over the right edge of the window.
    shown = {"ignore_default_args": ["--hide-scrollbars"]} if request.param == "chromium" else {}
    try:
        yield kind.launch(**shown)
    except playwright.Error:
        # A machine may carry the system browser rather than the bundled build.
        try:
            yield kind.launch(channel="chrome" if request.param == "chromium" else request.param, **shown)
        except playwright.Error as error:
            pytest.skip(f"{request.param} is not installed: {error}")


@pytest.fixture
def page(browser, desk):
    # A tick is kept twice over, by the desk and by the browser, and a test that leaves one behind leaves the next
    # reading a file already folded away and counted. Its own context is what gives a test an empty browser, and the
    # desk is asked to drop what it holds once the page that ticked is gone.
    context = browser.new_context(viewport={"width": 1500, "height": 900})
    opened = context.new_page()
    problems = []
    opened.on("pageerror", lambda error: problems.append(str(error)))
    opened.goto(f"{desk.url}/", wait_until="load")
    # A file marked reviewed is folded, so readiness is a card being drawn rather than any given row being visible.
    opened.wait_for_selector("section.file")
    opened.wait_for_function("() => document.querySelectorAll('tr[data-line]').length > 0")
    yield opened
    assert problems == []
    context.close()
    desk.post("/reviewed", {"drop": list(desk.get("/reviewed")["marks"])})


@pytest.fixture
def phone(browser, desk):
    """The page on a phone: a screen the width of one, read by touch."""
    context = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
    opened = context.new_page()
    problems = []
    opened.on("pageerror", lambda error: problems.append(str(error)))
    opened.goto(f"{desk.url}/", wait_until="load")
    opened.wait_for_selector("section.file")
    opened.wait_for_function("() => document.querySelectorAll('tr[data-line]').length > 0")
    yield opened
    assert problems == []
    context.close()
    desk.post("/reviewed", {"drop": list(desk.get("/reviewed")["marks"])})


# The words a folded message or comment shows, drawn by the page beside the words it already holds.
PSEUDO = "(gist) => getComputedStyle(gist, '::before').content"

# Which of the screens of a phone are up, as the page says it.
SHOWN = """{
  files: !document.body.classList.contains('hide-files'),
  chat: document.body.classList.contains('chat-open'),
  log: document.getElementById('log').dataset.open === 'true',
}"""


def swipe(page, selector, direction, release=True):
    """Draw a finger across the first element matching, to the right for a direction of 1 and to the left for -1.

    Without `release`, the finger stays down at the end of its way across.
    """
    page.evaluate(
        """([selector, direction, release]) => {
          const node = [...document.querySelectorAll(selector)].find((each) => {
            const box = each.getBoundingClientRect();
            return box.height && box.bottom > 100 && box.top < innerHeight / 2;
          });
          const box = node.getBoundingClientRect();
          const y = Math.max(box.top, 100) + 10;
          // Built by hand rather than as a TouchEvent, which not every engine lets a page construct: the page reads the
          // fingers of an event and where they stand, which is all this carries.
          const touch = (kind, touches, changed) => {
            const event = new Event(kind, { bubbles: true });
            Object.defineProperty(event, 'touches', { value: touches });
            Object.defineProperty(event, 'changedTouches', { value: changed });
            node.dispatchEvent(event);
          };
          const [from, to] = direction > 0 ? [100, 300] : [300, 100];
          touch('touchstart', [{ clientX: from, clientY: y }], [{ clientX: from, clientY: y }]);
          touch('touchmove', [{ clientX: to, clientY: y }], [{ clientX: to, clientY: y }]);
          if (release) touch('touchend', [], [{ clientX: to, clientY: y }]);
        }""",
        [selector, direction, release],
    )


def settle(page):
    """Give the page the two frames a scroll or a resize takes to be laid out, since the next read is of that layout."""
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")


def at_rest(page, frames=5):
    """Wait for the page to stop moving: where it is scrolled and where the hit stands unchanged over several frames.

    A step leaves work behind it - the files it brought near are built, and the boxes in them sized to what they hold a
    frame later - and the browser holds the reader's place through it only to the pixel. Where a step left the reader
    is read once that is over.
    """
    page.wait_for_function(
        """(frames) => new Promise((done) => {
          let last = null;
          let still = 0;
          const look = () => {
            const hit = document.querySelector('tr.hit');
            const now = `${window.scrollY}|${hit ? hit.getBoundingClientRect().top : ''}`;
            still = now === last ? still + 1 : 0;
            last = now;
            if (still >= frames) done(true);
            else requestAnimationFrame(look);
          };
          requestAnimationFrame(look);
        })""",
        arg=frames,
    )


def comments_reach(page):
    """Wait for the page to have read the comments, which it draws its cards a second time for.

    Cards are drawn as soon as the diff is in hand and again once the comments answer, so a card read before the
    answer says what the page knew without them - open or folded for the wrong reason either way.
    """
    page.wait_for_function("() => notes.live")
    settle(page)


def reached(page, want):
    """Wait for a pick to have brought the file it names under the bar, which is where it leaves the reader.

    Read once the aim has landed and the page has stopped moving: the files it flew past are built at the landing, and
    the file passes under the bar on the way to where the page then puts it back.
    """
    page.wait_for_function("() => reaching === null")
    at_rest(page)
    page.wait_for_function(f"(want) => ({NEAREST})() === want", arg=want)


def keys_reach(page):
    """Wait for the focus to have left every box, since a letter typed into a box is the box's and not a shortcut.

    Closing the picker blurs the box it carries, and the focus is only gone from it a task later in some engines: a
    shortcut pressed before then is typed into the box instead, and nothing at all happens on the page.
    """
    page.wait_for_function("() => !['INPUT', 'SELECT', 'TEXTAREA'].includes(document.activeElement.tagName)")


def rows(page, kind=""):
    return page.locator(f"tr{kind}[data-line]")


def flip(page, setting):
    """Flip one choice of how the diff is shown, from the settings panel, which is closed again after."""
    page.locator("#settingsopen").click()
    page.locator(f"#{setting}").click()
    page.locator("#settingsopen").click()


def sample(page):
    """The card of the file both hunks live in, so a range never spans two files by accident."""
    return page.locator("section.file").filter(has=page.locator("text=sample.py")).first


def read(page, seq):
    """Bring a thread in front of the reader and redraw, which is what makes its replies count as read."""
    page.evaluate("(seq) => document.getElementById(`note-${seq}`).scrollIntoView({block: 'center'})", seq)
    # Having been seen is reported by an observer, so the redraw waits on that word rather than on a guessed pause.
    page.wait_for_function(
        "(seq) => { const box = document.querySelector(`#note-${seq} .thread`);"
        " return !box.dataset.answers || heard[seq] >= Number(box.dataset.answers); }",
        arg=seq,
    )
    page.evaluate("() => render()")


def wide(page):
    """The card of the file no test comments on, which is where a drag finds rows with nothing hanging between them.

    Brought into view first: the page holds the lines of what the reader is near, so a card far down the review has its
    header and nothing else until somebody goes to it.
    """
    card = page.locator("section.file[data-path='wide.py']")
    card.scroll_into_view_if_needed()
    card.locator("tr[data-line]").first.wait_for()
    return card


def submit(page, text):
    """Write the comment, add it to the review, and send the batch: recording happens on the send, not the write.

    The tray empties only once the desk has answered for the batch, so the comment can be read back the moment this
    returns.
    """
    page.locator("tr[data-composer='true'] textarea").fill(text)
    page.locator("tr[data-composer='true'] button.solid:not(.direct)").click()
    page.wait_for_selector("#tray[data-open='true']")
    page.locator("#traysend").click()
    page.wait_for_function("() => document.getElementById('tray').dataset.open === 'false'")


def aim(page, text):
    """Open a box on the last added line of the file under review and write the comment, without sending it."""
    line = sample(page).locator("tr.a[data-line]").last
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    page.wait_for_selector("tr[data-composer='true']")
    page.locator("tr[data-composer='true'] textarea").fill(text)
    return line


def colour(page, token):
    """The colour a CSS custom property of the page resolves to, as the engine computes colours."""
    return page.evaluate(
        """(token) => {
          const probe = document.createElement('span');
          probe.style.color = `var(${token})`;
          document.body.append(probe);
          const color = getComputedStyle(probe).color;
          probe.remove();
          return color;
        }""",
        token,
    )


def submit_alone(page, text):
    """Send one comment straight from the box, without it waiting in the review tray.

    The box goes as soon as it is sent rather than when the desk answers, so a caller reading the log back waits for
    what it is looking for.
    """
    page.locator("tr[data-composer='true'] textarea").fill(text)
    page.locator("tr[data-composer='true'] button.solid.direct").click()
    page.wait_for_function("() => document.querySelectorAll(\"tr[data-composer='true']\").length === 0")


OFFER = """([given, name, how, where]) => {
  const raw = Uint8Array.from(atob(given), (letter) => letter.charCodeAt(0));
  const file = new File([raw], name, { type: "image/png" });
  // A real transfer where the engine has one, and what the page reads off it where it has not.
  let carried;
  try {
    carried = new DataTransfer();
    carried.items.add(file);
  } catch (error) {
    carried = { files: [file] };
  }
  const event = new Event(how, { bubbles: true, cancelable: true });
  Object.defineProperty(event, how === "paste" ? "clipboardData" : "dataTransfer", { value: carried });
  document.querySelector(where).dispatchEvent(event);
}"""


def offer(page, shot, name, how, box):
    """Give one image to a box as a browser gives it: pasted into what is being written, or dropped onto the box."""
    carrying = page.locator(f"{box} .carrying > span").count()
    # A paste reaches what is being written in, a drop reaches the box around it, which is where each is listened for.
    page.evaluate(OFFER, [base64.b64encode(shot).decode(), name, how, f"{box} textarea" if how == "paste" else box])
    page.wait_for_function(
        "([where, held]) => document.querySelectorAll(`${where} .carrying > span`).length === held",
        arg=[box, carrying + 1],
    )


def drag(page, first, last, column):
    """Press on one row and pull to another, the way a hand does it: in small steps, over the given column.

    A cursor cannot leave the window, so a target below the fold is reached by holding near the edge until the page has
    scrolled it into view, then releasing on it - which is also what exercises the drag's own edge scrolling.
    """
    where = {"pin": "button.pin", "rail": "td.ln", "code": "td.code"}[column]
    # Press on something in view, the way a hand has to: mid-viewport, clear of the header floating over the top.
    first.evaluate("node => node.scrollIntoView({block: 'center'})")
    settle(page)
    if column == "pin":
        first.locator("td.code").first.hover()
    start = first.locator(where).first.bounding_box()
    x0, y0 = start["x"] + start["width"] / 2, start["y"] + start["height"] / 2
    tall = page.viewport_size["height"]
    page.mouse.move(x0, y0)
    page.mouse.down()
    for _ in range(60):
        end = last.locator("td.code" if column == "pin" else where).first.bounding_box()
        y1 = end["y"] + end["height"] / 2
        x1 = end["x"] + end["width"] / 2 if column != "pin" else x0
        if 40 < y1 < tall - 40:
            page.mouse.move(x1, y1)
            break
        # Out of view in whichever direction: hold near that edge and let the page scroll the target in.
        page.mouse.move(x0, 20 if y1 <= 40 else tall - 20)
        page.wait_for_timeout(40)
    # What the range holds at the moment of release, which is what the release must not change.
    held = page.locator("tr.sel").count()
    page.mouse.up()
    page.wait_for_selector("body.dragging", state="detached")
    return held, page.locator("tr.sel").count()


@pytest.mark.parametrize("column", ["pin", "rail"])
@pytest.mark.parametrize("upward", [False, True])
def test_dragging_lines_selects_the_range_and_opens_the_box(page, column, upward):
    # Within one file: a range belongs to a single diff, so the rows are taken from one card rather than by position.
    lines = wide(page).locator("tr[data-line]")
    first, last = (lines.nth(9), lines.nth(2)) if upward else (lines.nth(2), lines.nth(9))
    held, kept = drag(page, first, last, column)
    assert held >= 4
    # The release must not shrink what was selected: a trailing click aimed at a line would collapse it.
    assert kept == held
    assert page.locator("tr[data-composer='true']").count() == 1


def test_one_range_covers_removed_and_added_lines_together(page, desk):
    card = sample(page)
    removed = card.locator("tr.d[data-line]").first
    added = card.locator("tr.a[data-line]").first
    drag(page, removed, added, "pin")
    picked = page.evaluate("""() => {
      const chosen = [...document.querySelectorAll('tr.sel')];
      return {removed: chosen.filter((row) => row.classList.contains('d')).length,
              added: chosen.filter((row) => row.classList.contains('a')).length};
    }""")
    assert picked["removed"] >= 1 and picked["added"] >= 1

    # A line range is only expressible on one side, so a range touching added lines is anchored there.
    submit(page, "both sides at once")
    note = desk.get("/comments")[-1]
    assert note["side"] == "new"
    assert note["line"] <= FIRST_EDIT <= (note["endLine"] or note["line"])
    assert note["text"] == "both sides at once"


def test_clicking_one_line_comments_on_that_line_alone(page, desk):
    line = sample(page).locator("tr.a[data-line]").last
    where = int(line.get_attribute("data-line"))
    assert where == SECOND_EDIT
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    assert page.locator("tr.sel").count() == 1
    submit(page, "this line only")
    note = desk.get("/comments")[-1]
    assert note["text"] == "this line only"
    assert note["line"] == where
    assert not note.get("endLine") or note["endLine"] == note["line"]


def test_a_thread_can_be_answered_rewritten_closed_and_reopened_from_the_page(page, desk):
    line = sample(page).locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    submit(page, "the remark as first written")
    seq = desk.get("/comments")[-1]["seq"]
    thread = page.locator(f"#note-{seq}")

    thread.locator("textarea").fill("a reply from the reviewer")
    thread.locator("button.ghost").filter(has_text="Reply").click()
    page.wait_for_function(f"() => document.querySelectorAll('#note-{seq} .reply').length === 1")
    said = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert [(reply["who"], reply["text"]) for reply in said["replies"]] == [("you", "a reply from the reviewer")]

    thread = page.locator(f"#note-{seq}")
    thread.locator(".line:not(.reply) button.edit").click()
    thread.locator("textarea").first.fill("the remark, rewritten")
    thread.locator("button.solid").filter(has_text="Save").click()
    page.wait_for_function(
        f"() => document.querySelector('#note-{seq} .thread > .line .said .text')?.textContent"
        " === 'the remark, rewritten'"
    )
    rewritten = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert rewritten["text"] == "the remark, rewritten"
    # Rewriting keeps what it said before, so an edit never silently rewrites history.
    assert [earlier["text"] for earlier in rewritten["edits"]] == ["the remark as first written"]

    page.locator(f"#note-{seq} button.solid").filter(has_text="Resolve").click()
    page.wait_for_selector(f"#note-{seq} .thread.folded")
    assert {row["seq"]: row for row in desk.get("/comments")}[seq]["state"] == "resolved"
    # A resolved thread folds to its remark alone: its replies and its actions are one click away, never discarded.
    folded = page.locator(f"#note-{seq} .thread.folded")
    assert folded.count() == 1
    assert page.locator(f"#note-{seq} .reply").count() == 0
    assert page.locator(f"#note-{seq} textarea").count() == 0
    page.locator(f"#note-{seq} button.tiny").filter(has_text="resolved").click()
    page.wait_for_selector(f"#note-{seq} .thread.folded", state="detached")
    assert page.locator(f"#note-{seq} .thread.folded").count() == 0
    assert page.locator(f"#note-{seq} .reply").count() == 1
    page.locator(f"#note-{seq} button.ghost").filter(has_text="Reopen").click()
    page.wait_for_selector(f"#note-{seq} .thread.done", state="detached")
    reopened = {row["seq"]: row for row in desk.get("/comments")}[seq]
    assert reopened["state"] == "open"
    # Closing and reopening leave the thread exactly as it was: no reply invented, none dropped.
    assert reopened["text"] == "the remark, rewritten"
    assert [reply["text"] for reply in reopened["replies"]] == ["a reply from the reviewer"]


def test_a_box_takes_a_screenshot_pasted_dropped_or_picked_and_the_thread_shows_it(page, desk, shot):
    line = sample(page).locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    composer = "tr[data-composer='true']"
    offer(page, shot, "pasted.png", "paste", f"{composer} .notebox")
    offer(page, shot + b"\n", "dropped.png", "drop", f"{composer} .notebox")
    # The third way in: the button beside the words, which opens the picker every browser has.
    page.locator(f"{composer} input[type=file]").set_input_files(
        {"name": "picked.png", "mimeType": "image/png", "buffer": shot + b"\n\n"}
    )
    page.wait_for_function(f'() => document.querySelectorAll("{composer} .carrying > span").length === 3')
    # What was attached can be left out again before the comment is written.
    page.evaluate(f"() => document.querySelector(\"{composer}\").scrollIntoView({{block: 'center'}})")
    page.locator(f"{composer} .carrying > span").nth(1).locator("button.drop").click()
    page.wait_for_function(f'() => document.querySelectorAll("{composer} .carrying > span").length === 2')
    submit(page, "this is what I see")

    note = desk.get("/comments")[-1]
    assert [image["name"] for image in note["images"]] == ["pasted.png", "picked.png"]
    # Kept beside the log rather than in it, since the page reads the whole log on every poll.
    assert all("url" not in image for image in note["images"])
    seq = note["seq"]
    # Shown where it was written, and read back off the desk: an image the page never got the bytes of has no width.
    page.wait_for_function(
        "(seq) => { const shown = [...document.querySelectorAll(`#note-${seq} img.carries`)];"
        " return shown.length === 2 && shown.every((image) => image.complete && image.naturalWidth === 64); }",
        arg=seq,
    )
    opens = page.locator(f"#note-{seq} .said a").first.get_attribute("href")
    assert opens.endswith(f"media/{note['images'][0]['file']}")

    # Every box a reviewer writes in takes one, an answer to a thread included.
    thread = page.locator(f"#note-{seq}")
    thread.locator("textarea").fill("and here it is again")
    offer(page, shot + b"\n\n\n", "answered.png", "paste", f"#note-{seq} .line.actions")
    thread.locator("button.ghost").filter(has_text="Reply").click()
    page.wait_for_function(f"() => document.querySelectorAll('#note-{seq} .reply').length === 1")
    said = {row["seq"]: row for row in desk.get("/comments")}[seq]["replies"][0]
    assert [image["name"] for image in said["images"]] == ["answered.png"]
    page.wait_for_function(
        "(seq) => [...document.querySelectorAll(`#note-${seq} img.carries`)].every((image) => image.complete)", arg=seq
    )
    # Drawn again, as the poll draws the page, the thread stands at its height from the first frame: its pictures keep
    # the room they took while they are decoded again, rather than growing back under the reader.
    heights = page.evaluate(
        """(seq) => {
          const before = document.getElementById(`note-${seq}`).getBoundingClientRect().height;
          render();
          return [before, document.getElementById(`note-${seq}`).getBoundingClientRect().height];
        }""",
        seq,
    )
    assert abs(heights[0] - heights[1]) < 1


def test_one_comment_can_be_sent_without_a_batch(page, desk):
    line = sample(page).locator("tr.a[data-line]").first
    where = int(line.get_attribute("data-line"))
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    before = len(desk.get("/comments"))
    submit_alone(page, "sent straight from the box")
    # The box goes the moment it is sent rather than when the desk has it, so what is asked here is waited for.
    until(lambda: len(desk.get("/comments")) == before + 1)
    rows = desk.get("/comments")
    # Recorded on its own, and the tray is never involved.
    assert len(rows) == before + 1
    assert rows[-1]["text"] == "sent straight from the box"
    assert rows[-1]["line"] == where
    assert page.locator("#tray[data-open='true']").count() == 0


def test_a_file_hands_its_path_to_the_clipboard(page):
    # What the page hands the clipboard is recorded rather than read back from it: a clipboard is the one thing on the
    # page that belongs to the machine, and every engine guards it differently.
    page.evaluate("""() => {
      window.copied = [];
      navigator.clipboard.writeText = (text) => {
        window.copied.push(text);
        return Promise.resolve();
      };
    }""")
    card = sample(page)
    button = card.locator(".filehead .copy")
    card.locator(".filehead").hover()
    button.click()
    # Said on the button for a moment, which is how the reader knows the path was taken.
    page.wait_for_selector(".filehead .copy[data-copied]")
    assert page.evaluate("() => window.copied") == ["sample.py"]
    # Each icon says in words what it is, which is what the page shows under the cursor.
    tips = card.locator(".filehead .icon").evaluate_all("(icons) => icons.map((icon) => icon.dataset.tip)")
    assert tips == ["Copy this path", "Show every line of this file", "Comment on this file"]
    # Copying is not folding: the card is left as it was found.
    assert card.get_attribute("data-open") == "true"


def test_code_is_read_as_the_language_a_file_name_gives_it(page):
    read = """(path) => {
      const card = [...document.querySelectorAll('section.file')].find((node) => node.dataset.path === path);
      return [...card.querySelectorAll('tr[data-line] td.code')].map((cell) => ({
        said: cell.textContent,
        painted: [...cell.querySelectorAll('span')].map((span) => `${span.className}:${span.textContent}`),
      }));
    }"""
    rows = page.evaluate(read, "added.py")
    # A docstring, a comment, a string and a number, each said in its own colour - and the second line of the docstring
    # holds nothing that says it is one, so a line coloured on its own would read it as code.
    assert [row["painted"] for row in rows] == [
        ['hljs-string:"""What it is for,'],
        ['hljs-string:said over two lines."""'],
        ["hljs-comment:# said about the file"],
        ['hljs-string:"brand new"'],
        ["hljs-number:42"],
    ]
    # Colouring a line does not rewrite it, which is what keeps a selection copyable as the code it was.
    assert [row["said"] for row in rows] == [
        '"""What it is for,',
        'said over two lines."""',
        "# said about the file",
        'name = "brand new"',
        "count = 42",
    ]

    # A hunk cut inside a docstring, its quotes lying outside the lines shown: every line of it is still read as the
    # string it stands in, on both sides of the edit.
    first_hunk = page.evaluate(read, "sample.py")[: 2 * 3 + 2]
    assert first_hunk[3]["said"] == f"line {FIRST_EDIT}"
    assert all(row["painted"] == [f"hljs-string:{row['said']}"] for row in first_hunk)

    # The hunk grown up to the top of the file starts in code, and is read from there: the lines above the docstring
    # read as code, the docstring as the string it is, and the code below it as code again.
    card = page.locator("section.file").filter(has=page.locator("text=sample.py")).first
    with page.expect_response(lambda answer: "/lines" in answer.url):
        card.locator("button.expand").first.click()
    settle(page)
    grown = page.evaluate(read, "sample.py")[: FIRST_EDIT + 4]
    assert [row["said"] for row in grown[:4]] == ["line 1", "line 2", "line 3", "line 4"]
    assert all(row["painted"] == [f"hljs-number:{row['said'][5:]}"] for row in grown[:4])
    assert all(row["painted"] == [f"hljs-string:{row['said']}"] for row in grown[4:])

    # A name that gives no language leaves the lines as they read: 'def' there is a word like any other.
    assert page.evaluate(read, "notes.txt") == [
        {"said": "def not_code", "painted": []},
        {"said": "def not_code either", "painted": []},
    ]


def test_the_file_list_follows_the_folders(page):
    folders = page.locator("#filelist .folder")
    assert folders.count() >= 1
    names = [name.strip() for name in page.locator("#filelist .foldername .name").all_inner_texts()]
    # A chain of single-child directories is one row, so a deep path does not cost a level of nesting per segment.
    assert "pkg/sub" in names
    shelf = page.locator("#filelist .folder").filter(has=page.locator(".foldername", has_text="pkg/sub")).first
    assert shelf.get_attribute("data-open") == "true"
    inside = shelf.locator(".fileitem")
    assert inside.count() >= 1
    # Whatever depth a file sits at, its bar and its count stand in one column: the row spans the panel, and only its
    # indentation moves. A row sized to its own name would put every count wherever that name happened to end.
    columns = page.evaluate("""() => {
      const rows = [...document.querySelectorAll('#filelist .fileitem')];
      const edge = (row, part, side) => Math.round(row.querySelector(part).getBoundingClientRect()[side]);
      return {
        depths: new Set(rows.map((row) => parseInt(getComputedStyle(row).paddingLeft))).size,
        statRight: new Set(rows.map((row) => edge(row, '.stat', 'right'))).size,
        barLeft: new Set(rows.map((row) => edge(row, '.bar', 'left'))).size,
      };
    }""")
    assert columns["depths"] >= 2
    assert columns["statRight"] == 1
    assert columns["barLeft"] == 1

    # A folder folds away, and stays folded across reloads so a deep diff can be read a directory at a time.
    shelf.locator(".foldername").first.click()
    assert shelf.get_attribute("data-open") == "false"
    page.reload(wait_until="load")
    page.wait_for_selector("#filelist .folder")
    again = page.locator("#filelist .folder").filter(has=page.locator(".foldername", has_text="pkg/sub")).first
    assert again.get_attribute("data-open") == "false"
    # Walking onto a file inside a folded folder reveals it rather than marking something out of sight.
    page.keyboard.press("j")
    page.keyboard.press("j")
    page.wait_for_selector("#filelist .fileitem[data-current='true']")
    current = page.locator("#filelist .fileitem[data-current='true']")
    assert current.count() == 1
    assert current.first.is_visible()
    again.locator(".foldername").first.click()
    page.evaluate("() => localStorage.removeItem('diffdesk.folded')")


def test_a_folder_is_reviewed_at_once_from_a_box_shown_while_hovered(page, desk):
    shelf = page.locator("#filelist .folder").filter(has=page.locator(".foldername", has_text="pkg/sub")).first
    head = shelf.locator(":scope > .folderhead")
    box = head.locator(".folderseen input")
    assert not box.is_visible()
    head.hover()
    assert box.is_visible()
    box.check()
    # Every file the folder holds is ticked as its own box would tick it, and the folder reads as reviewed.
    page.wait_for_selector("#filelist .folder[data-done='true']")
    assert shelf.get_attribute("data-done") == "true"
    assert set(shelf.locator(".fileitem").evaluate_all("(rows) => rows.map((row) => row.dataset.done)")) == {"true"}
    assert page.locator("section.file[data-path='pkg/sub/deep.py']").get_attribute("data-done") == "true"
    # The page tells the desk after it has drawn the tick, so the desk is waited for rather than read at once.
    until(lambda: any(mark.endswith("pkg/sub/deep.py") for mark in desk.get("/reviewed")["marks"]))

    # Unticked, the folder and its files are open again.
    head.hover()
    box.uncheck()
    page.wait_for_selector("#filelist .folder[data-done='true']", state="detached")
    assert set(shelf.locator(".fileitem").evaluate_all("(rows) => rows.map((row) => row.dataset.done)")) == {"false"}
    until(lambda: not any(mark.endswith("pkg/sub/deep.py") for mark in desk.get("/reviewed")["marks"]))


def test_a_comment_keeps_its_code_and_its_line_breaks(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    pasted = "Try this instead:\n\n```python\nif x:\n    return math.pi * r**2\n```\n\nand call `area()` after."
    desk.post("/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": pasted}])
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    thread = page.locator(".thread").filter(has=page.locator("pre code")).first
    block = thread.locator("pre code").first
    # The fence becomes a code block keeping its indentation, and its language line is a label rather than code.
    assert block.inner_text() == "if x:\n    return math.pi * r**2"
    assert "python" not in block.inner_text()
    assert thread.locator("code", has_text="area()").count() == 1
    # Text a reviewer pastes is text: it never becomes part of the page.
    hostile = "<script>window.broken = 1</script> and <b>bold</b>"
    desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": hostile}]
    )
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    assert page.evaluate("() => window.broken") is None
    assert page.locator(".thread b").count() == 0
    assert page.locator(".thread .said", has_text="<b>bold</b>").count() >= 1

    # What a pull request holds is read for what it says: a badge for the word it stands for, a heading in bold, and the
    # subscripts that carried the picture gone. The address it was fetched from is never asked for from this page. The
    # markers a bot hides in its comment stay hidden, what it folds stays folded behind its summary, and the code it
    # suggests is said to be a suggestion.
    reported = (
        "<!-- bot:run=1 -->\n"
        "**<sub><sub>![P2 Badge](https://img.shields.io/badge/P2-yellow)</sub></sub> Mind the shift**\n\nsaid why.\n\n"
        "<details>\n<summary>Prompt for agents</summary>\n\n```text\nfix the shift\n```\n\n</details>\n\n"
        "```suggestion\n    shifted = x << 1\n    return shifted\n```"
    )
    desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": reported}]
    )
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    told = page.locator(".thread .said", has_text="Mind the shift").first
    assert told.locator("strong").inner_text() == "P2 Mind the shift"
    assert told.locator("img").count() == 0
    for markup in ("<sub>", "![", "shields.io", "**", "<!--", "bot:run", "<details>", "<summary>"):
        assert markup not in told.inner_text()
    folded = told.locator("details")
    assert folded.locator("summary").inner_text() == "Prompt for agents"
    assert not folded.evaluate("(details) => details.open")
    assert folded.locator("pre code").text_content() == "fix the shift"
    suggested = told.locator("pre", has_text="return shifted")
    assert suggested.locator("code").inner_text() == "    shifted = x << 1\n    return shifted"
    # Lines indented alike start in the same column, the first one included.
    starts = suggested.locator("code").evaluate(
        """(code) => [0, code.textContent.indexOf("\\n") + 1].map((offset) => {
          const range = document.createRange();
          range.setStart(code.firstChild, offset);
          range.setEnd(code.firstChild, offset + 1);
          return range.getBoundingClientRect().left;
        })"""
    )
    assert abs(starts[0] - starts[1]) < 0.5
    assert suggested.evaluate("(pre) => getComputedStyle(pre, '::before').content") == '"Suggested change"'
    # A block is never held by an inline box, whose split around it leaves the room of a scrollbar the code block
    # grows by unaccounted for, so the bar is drawn over the line below.
    assert suggested.evaluate(
        """(pre) => {
          for (let box = pre.parentElement; !box.classList.contains('said'); box = box.parentElement)
            if (getComputedStyle(box).display === 'inline') return false;
          return true;
        }"""
    )


def test_a_comment_is_laid_out_in_paragraphs_lists_and_tables(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    # A reply is laid out the way the pull request lays it out: paragraphs, lists nested by indentation and hanging off
    # their markers, a table with its columns aligned, a heading, and emphasis, closing over the code it holds. A marker
    # typed inside a word is the word's, and points typed flush under a numbered item are that item's own.
    laid = (
        "Every difference:\n\n### Setters\n\n1. Setter on a *rigid* entity\n- main: ~~slept~~ a full reset\n"
        "- branch: syncs `right away`\n2. Paused step\n   carried on\n\n   a paragraph of its own\n\n"
        "| entry | main | branch |\n|:--|:-:|--:|\n| `step` | **sleeps** | repaints |\n\n"
        "- [x] done\n- [ ] snake_case_name and a*b*c stay as typed\n\n---\nsaid at https://example.com/x.\n\n"
        "**Why not move `qd_to_torch`:** see [`area()`](https://example.com/a)"
    )
    desk.post("/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": laid}])
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    told = page.locator(".thread .said", has_text="Every difference").first
    assert told.locator("p.heading.h3").inner_text() == "Setters"
    numbered = told.locator("ol")
    assert numbered.count() == 1
    assert numbered.locator(":scope > li").count() == 2
    points = numbered.locator(":scope > li").first.locator(":scope > ul > li")
    assert points.count() == 2
    assert points.first.locator("s").inner_text() == "slept"
    assert points.nth(1).locator("code").inner_text() == "right away"
    assert numbered.locator(":scope > li").first.locator("em").inner_text() == "rigid"
    second = numbered.locator(":scope > li").nth(1)
    assert second.locator(":scope > span").inner_text() == "Paused step\ncarried on"
    assert second.locator(":scope > p").inner_text() == "a paragraph of its own"
    # Wrapped words start under the item's first word rather than under its marker.
    item = points.first.evaluate(
        """(li) => { const range = document.createRange(); range.selectNodeContents(li);
          return [range.getClientRects()[0].left, li.getBoundingClientRect().left]; }"""
    )
    assert item[0] >= item[1]
    grid = told.locator("table")
    assert grid.locator("th").all_inner_texts() == ["entry", "main", "branch"]
    assert grid.locator("td").all_inner_texts() == ["step", "sleeps", "repaints"]
    assert grid.locator("td strong").inner_text() == "sleeps"
    assert [cell.evaluate("(td) => getComputedStyle(td).textAlign") for cell in grid.locator("td").all()] == [
        "left",
        "center",
        "right",
    ]
    assert [box.get_attribute("data-checked") for box in told.locator("li.task .tick").all()] == ["true", "false"]
    assert "snake_case_name and a*b*c stay as typed" in told.inner_text()
    assert told.locator("hr").count() == 1
    assert told.locator("a", has_text="https://example.com/x").get_attribute("href") == "https://example.com/x"
    held = told.locator("strong", has_text="Why not move")
    assert held.inner_text() == "Why not move qd_to_torch:"
    assert held.locator("code").inner_text() == "qd_to_torch"
    assert told.locator("a[href='https://example.com/a'] code").inner_text() == "area()"
    for markup in ("###", "~~", "|", "[x]", "**", "`"):
        assert markup not in told.inner_text()


def test_a_local_comment_can_be_turned_towards_the_pull_request(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    # Turning a comment towards a pull request needs one to be there, so this arms its own rather than reading
    # whichever one another test happened to leave bound.
    # The pull request is there to be turned towards; posting to it is refused, which is the standing this reads back.
    desk.github_answers(
        code=1,
        err="gh: Not Found (HTTP 404)",
        rules=[
            {"match": "repos/someone/somewhere --jq", "out": "someone/somewhere"},
            {"match": "pr list", "out": json.dumps([{"number": 18, "url": "u", "title": "t", "headRefName": branch}])},
        ],
    )
    gen_diff_data.run(desk.repo, "remote", "add", "origin", "https://github.com/someone/somewhere.git")
    try:
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})["ok"]
        until(lambda: (desk.get("/data")["branches"][0]["pr"] or {}).get("number") == 18)
        made = desk.post(
            "/comments",
            [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "local first"}],
        )
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        thread = page.locator(f"#note-{made['seq']}")
        # Where it stands is said, not offered: pressing it sends nothing, and Sync is the one way out.
        standing = thread.locator(".mark", has_text="local only").first
        assert standing.evaluate("(it) => it.tagName") == "SPAN"
        standing.click()
        assert {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]["github"] == "none"
        # The decision is changeable after the fact, so a comment written before deciding does not have to be
        # rewritten.
        thread.locator(".actions button.ghost", has_text="Sync").first.click()
        # A draw replaces the mark rather than rewriting it, so what is waited for is the text of whichever is there.
        page.wait_for_function(
            "(seq) => { const mark = document.querySelector(`#note-${seq} button.mark`);"
            " return mark !== null && mark.textContent.trim() !== 'local only'; }",
            arg=made["seq"],
        )
        standing = {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]["github"]
        assert standing in ("pending", "failed", "refused")
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        back = page.locator(f"#note-{made['seq']} button.mark").first
        assert back.inner_text() != "local only"
        back.click()
        page.wait_for_function(
            "(seq) => [...document.querySelectorAll(`#note-${seq} .mark`)]"
            ".some((it) => it.textContent.trim() === 'local only')",
            arg=made["seq"],
        )
        assert {row["seq"]: row for row in desk.get("/comments")}[made["seq"]]["github"] == "none"
        assert (
            page.locator(f"#note-{made['seq']} .mark", has_text="local only").first.evaluate("(it) => it.tagName")
            == "SPAN"
        )
    finally:
        gen_diff_data.run(desk.repo, "remote", "remove", "origin")
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})


def test_a_folded_thread_says_what_it_is_about_even_when_it_is_only_code(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    made = desk.post(
        "/comments",
        [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "```py\nreturn 1\n```"}],
    )
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made['seq']} .thread")
    # Resolved by the reader, which is what folds a thread to its remark, and what is checked here is that remark.
    page.locator(f"#note-{made['seq']} button.solid").filter(has_text="Resolve").click()
    page.wait_for_selector(f"#note-{made['seq']} .thread.folded")
    said = page.locator(f"#note-{made['seq']} .said").first
    # Folded to one line, and a comment made only of code still says what it is about rather than showing nothing.
    assert said.inner_text().strip() == "return 1"
    # Everything hanging under a diff is sized to what is on screen, so nothing sits beyond the right edge.
    fits = page.evaluate(f"""() => {{
      const thread = document.querySelector('#note-{made["seq"]} .thread');
      const body = thread.closest('.body');
      return thread.getBoundingClientRect().width <= body.clientWidth + 1;
    }}""")
    assert fits


def test_code_and_comments_stay_legible_in_every_theme(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    made = desk.post(
        "/comments",
        [
            {
                "branch": branch,
                "path": "sample.py",
                "line": SECOND_EDIT,
                "side": "new",
                "text": "words, not a code line, see https://example.com/notes",
            }
        ],
    )
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made['seq']} .thread")
    # Resolved, which paints a thread the green of an added line: the case where its own ground tells the reader nothing
    # and the delimiter is all there is to go on.
    page.locator(f"#note-{made['seq']} button.solid").filter(has_text="Resolve").click()
    page.wait_for_selector(f"#note-{made['seq']} .thread.done")
    # Shown whole again: the reader's own resolve folds a thread, and a folded one carries no box to reply in.
    page.locator(f"#note-{made['seq']} button.tiny").filter(has_text="resolved").click()
    page.wait_for_selector(f"#note-{made['seq']} .thread:not(.folded) .actions textarea")

    read = """({theme, seq}) => {
      const root = document.documentElement;
      if (theme) root.dataset.theme = theme;
      else delete root.dataset.theme;
      // A token is a string until something is painted with it, and a ratio needs the channels it resolves to.
      const probe = document.createElement("span");
      document.body.append(probe);
      const painted = (token) => {
        probe.style.color = getComputedStyle(root).getPropertyValue(token).trim();
        return getComputedStyle(probe).color;
      };
      const lit = (colour) => {
        const parts = colour.match(/[\\d.]+/g).slice(0, 3).map(Number);
        const [r, g, b] = parts.map((v) => (v / 255 <= 0.04045 ? v / 255 / 12.92 : ((v / 255 + 0.055) / 1.055) ** 2.4));
        return 0.2126 * r + 0.7152 * g + 0.0722 * b;
      };
      const against = (fore, back) => {
        const [high, low] = [lit(fore), lit(back)].sort((one, two) => two - one);
        return (high + 0.05) / (low + 0.05);
      };
      const tokens = {};
      for (const name of ["--ink", "--muted", "--faint", "--surface", "--surface-sunk", "--add-ink", "--add-bg",
                          "--del-ink", "--del-bg", "--rule", "--rule-strong", "--accent"]) {
        tokens[name] = painted(name);
      }
      probe.remove();
      const thread = document.querySelector(`#note-${seq} .thread`);
      const row = thread.closest("tr");
      const body = thread.closest(".body");
      const style = getComputedStyle(thread);
      const box = thread.getBoundingClientRect();
      const held = row.getBoundingClientRect();
      const view = body.getBoundingClientRect();
      const code = [...body.querySelectorAll("tr[data-line] td.code")].map(
        (cell) => cell.getBoundingClientRect().height
      );
      return {
        tokens,
        code: against(tokens["--ink"], tokens["--surface"]),
        added: against(tokens["--add-ink"], tokens["--add-bg"]),
        removed: against(tokens["--del-ink"], tokens["--del-bg"]),
        muted: against(tokens["--muted"], tokens["--surface"]),
        // The quietest grey of the lot carries the line numbers, on the rail they are printed against.
        faint: against(tokens["--faint"], tokens["--surface-sunk"]),
        addTint: against(tokens["--add-bg"], tokens["--surface"]),
        delTint: against(tokens["--del-bg"], tokens["--surface"]),
        outline: ["Top", "Right", "Bottom", "Left"].map((side) => parseFloat(style[`border${side}Width`])),
        radius: parseFloat(style.borderTopLeftRadius),
        lifted: style.boxShadow !== "none",
        airAbove: Math.round(box.top - held.top),
        airBelow: Math.round(held.bottom - box.bottom),
        fill: style.backgroundColor,
        link: (() => {
          const said = getComputedStyle(thread.querySelector("a"));
          return { ink: said.color, contrast: against(said.color, style.backgroundColor) };
        })(),
        edge: style.borderTopColor,
        band: getComputedStyle(row.querySelector("td")).backgroundColor,
        codeFill: getComputedStyle(document.querySelector("tr.a td.code")).backgroundColor,
        changed: ["a", "d"].map((kind) => {
          const said = getComputedStyle(document.querySelector(`tr.${kind} td.code`));
          return against(said.color, said.backgroundColor);
        }),
        leftGap: Math.round(box.left - view.left),
        rightGap: Math.round(view.right - box.right),
        codeSpread: Math.max(...code) - Math.min(...code),
        reply: (() => {
          const box = thread.querySelector(".actions textarea");
          const said = getComputedStyle(box);
          return { ink: said.color, ground: said.backgroundColor };
        })(),
      };
    }"""

    arms = {}
    for name, scheme, theme in (("system", "dark", None), ("toggled", "light", "dark"), ("light", "light", None)):
        page.emulate_media(color_scheme=scheme)
        arms[name] = page.evaluate(read, {"theme": theme, "seq": made["seq"]})
    # Dark is written twice, for the system setting and for the explicit toggle, and the two must say the same thing.
    assert arms["system"]["tokens"] == arms["toggled"]["tokens"]

    for seen in (arms["system"], arms["toggled"]):
        # Code is read letter by letter, on the card and on a changed line's own tint alike, so it carries the contrast
        # of print rather than the minimum that passes for large text. What is only a label may sit one step quieter.
        assert seen["code"] >= 7
        assert seen["added"] >= 7
        assert seen["removed"] >= 7
        assert seen["muted"] >= 4.5
        assert seen["faint"] >= 4.5
        # A changed line says so by its ground, and a ground the eye cannot separate from the card says nothing. No
        # standard covers this: a diff tint is a wash by design, and the bar is the step at which a wash is seen at all.
        assert seen["addTint"] >= 1.05
        assert seen["delTint"] >= 1.05

    for seen in arms.values():
        # An added or removed line is read like any other, so it is printed in the page's own ink over its tint rather
        # than in a shade of it.
        assert min(seen["changed"]) >= 7
        # The box a reply is written in is dressed by the page like every other, or it paints the browser's own white
        # over a dark thread - the one patch a reader cannot read at all.
        assert seen["reply"]["ink"] == seen["tokens"]["--ink"]
        assert seen["reply"]["ground"] == seen["tokens"]["--surface"]
        # A link is painted in the theme's accent rather than the browser's own blue, which is pitched for a white
        # ground and all but vanishes on a dark thread.
        assert seen["link"]["ink"] == seen["tokens"]["--accent"]
        assert seen["link"]["contrast"] >= 4.5
        # Outlined all round rather than on the left alone, rounded and lifted: a card over the diff, in either theme.
        assert min(seen["outline"]) >= 1
        assert seen["outline"][3] >= 3
        assert seen["radius"] > 0
        assert seen["lifted"]
        # The air above and below belongs to the comment's own row, so the code around it keeps the height it had. Code
        # rows sit within a pixel of each other across engines, an order below the air a leak of it would add.
        assert seen["airAbove"] >= 4
        assert seen["airBelow"] >= 4
        assert seen["codeSpread"] <= 1
        # Still flush with the view at both edges, which is what keeps everything the thread carries reachable.
        assert seen["leftGap"] == 0
        assert seen["rightGap"] == 0
        # Resolved, it is washed the green of an added line: the outline and the row's ground showing above and below
        # are then the whole of the delimiter, so both have to differ from what fills it.
        assert seen["fill"] == seen["codeFill"]
        assert seen["edge"] != seen["fill"]
        assert seen["band"] != seen["fill"]


def test_a_comment_stays_inside_the_view_when_the_diff_is_scrolled(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    long = "A remark long enough to need clipping: " + "the quick brown fox jumps over the lazy dog. " * 12
    desk.post("/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": long}])
    page.reload(wait_until="load")
    page.wait_for_selector(".thread")
    spare = page.evaluate(
        """() => {
          const table = document.querySelector('.body .thread').closest('table');
          return [...table.querySelectorAll('td.ln')].filter((cell) => cell.textContent).map((cell) => {
            const text = document.createRange();
            text.selectNodeContents(cell);
            return Math.round(cell.getBoundingClientRect().width - text.getBoundingClientRect().width);
          });
        }"""
    )
    # The comment spans the whole card, and the room it takes beyond the code goes to the code, each line number
    # keeping the width it needs.
    assert spare and max(spare) <= 40, spare
    # Narrow enough that the diff's own lines overflow, which is when a comment used to be dragged off with them.
    page.set_viewport_size({"width": 820, "height": 900})
    page.reload(wait_until="load")
    page.wait_for_selector(".thread")
    for shift in (0, 400):
        held = page.evaluate(
            """(shift) => {
              // A comment on a line, which is the one that hangs inside the scrolling diff.
              const thread = document.querySelector('.body .thread');
              const body = thread.closest('.body');
              body.scrollTo({left: shift});
              return new Promise((done) => setTimeout(() => {
                const seen = body.getBoundingClientRect();
                const box = thread.getBoundingClientRect();
                const line = thread.querySelector('.line');
                done({
                  leftGap: Math.round(box.left - seen.left),
                  rightGap: Math.round(seen.right - box.right),
                  lastInside: Math.round(line.lastElementChild.getBoundingClientRect().right) <= Math.round(seen.right),
                });
              }, 250));
            }""",
            shift,
        )
        # Flush with what is on screen at any scroll position, so nothing it carries is ever out of reach.
        assert held["leftGap"] == 0
        assert held["rightGap"] == 0
        assert held["lastInside"]
    page.set_viewport_size({"width": 1500, "height": 900})


def test_a_card_reaches_as_far_across_once_its_lines_are_let_go_of(page):
    # Narrow enough that the lines overflow, short enough that a card leaves the reach that keeps it built.
    page.set_viewport_size({"width": 160, "height": 400})
    page.reload(wait_until="load")
    page.wait_for_selector("tr[data-line]")
    held = page.evaluate(
        """() => new Promise((done) => {
          const body = document.querySelector('section.file .body');
          const rows = () => body.querySelectorAll('tr[data-line]').length;
          const across = () => Math.round(body.scrollWidth);
          const built = {rows: rows(), across: across(), room: Math.round(body.clientWidth)};
          window.scrollTo(0, document.body.scrollHeight);
          setTimeout(() => {
            const gone = {rows: rows(), across: across()};
            window.scrollTo(0, 0);
            setTimeout(() => done({built, gone, back: {rows: rows(), across: across()}}), 400);
          }, 400);
        })"""
    )
    page.set_viewport_size({"width": 1500, "height": 900})
    # The lines have to overflow for the question to mean anything, and the card has to have been let go of.
    assert held["built"]["across"] > held["built"]["room"]
    assert held["built"]["rows"] and not held["gone"]["rows"]
    # However often it comes and goes, it reaches the same distance, so its scrollbar never appears on its own.
    assert held["gone"]["across"] == held["built"]["across"]
    assert held["back"]["across"] == held["built"]["across"]


def test_a_pending_comment_can_be_sent_on_its_own_from_the_tray(page, desk):
    lines = sample(page).locator("tr.a[data-line]")
    for index, text in ((0, "the first remark"), (1, "the second remark")):
        line = lines.nth(index)
        line.locator("td.code").first.hover()
        line.locator("button.pin").first.click()
        page.locator("tr[data-composer='true'] textarea").fill(text)
        page.locator("tr[data-composer='true'] button.solid:not(.direct)").click()
    assert page.locator("#traylist li").count() == 2
    before = len(desk.get("/comments"))

    # Pressing a pending remark goes to the lines it was written on, wherever the reader had scrolled to, and to that
    # remark: the second one, which another pending beside it is not to be mistaken for.
    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    page.locator("#traylist li .goes").nth(1).click()
    assert "the second remark" in page.locator(".thread.found").inner_text()
    page.wait_for_function("() => reaching === null")
    page.wait_for_function(
        """() => {
          const box = document.getElementById(`note-${state.reached.seq}`).getBoundingClientRect();
          return box.top > 0 && box.bottom < window.innerHeight;
        }"""
    )
    assert "the second remark" in page.locator(f"#note-{page.evaluate('() => state.reached.seq')}").inner_text()

    page.locator("#traylist li button.tiny").first.click()
    # One leaves, the rest stay pending: a review is not held up by the comment still being thought about.
    page.wait_for_function("() => document.querySelectorAll('#traylist li').length === 1")
    until(lambda: len(desk.get("/comments")) == before + 1)
    assert page.locator("#tray").get_attribute("data-open") == "true"
    rows = desk.get("/comments")
    assert len(rows) == before + 1
    assert rows[-1]["text"] == "the first remark"
    page.locator("#traydrop").click()


def test_the_comments_panel_reads_by_batch_or_by_what_moved_last(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    made = [
        desk.post(
            "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": text}]
        )["seq"]
        for text in (f"the older batch, number {len(desk.get('/comments')) + 1}", "the newer batch")
    ]
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")

    # By batch, each remark sits under the submission it went out in, which is what a batch says and all it says.
    assert page.locator("#logrows .batch").count() >= 2
    older = page.locator(".logrow:has-text('the older batch')").first
    assert older.evaluate("(row) => row.closest('.batch').querySelector('b').textContent").startswith("batch")

    # The last submission is what the panel opens on, so the batches read from the newest down.
    heads = page.locator("#logrows .batchhead b").all_inner_texts()
    numbered = [int(head.split()[-1]) for head in heads if head.lower().startswith("batch")]
    assert len(numbered) >= 2, "two submissions are what makes their order sayable"
    assert numbered == sorted(numbered, reverse=True)

    # A reply carries no batch of its own: answering the older thread leaves the batches as they were.
    desk.post("/reply", {"seq": made[0], "text": "answered long after"}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.wait_for_function(
        """(seq) => [...document.querySelectorAll('.logrow')].length > 0 &&
             notes.sent.some((note) => note.seq === seq && (note.replies || []).length)""",
        arg=made[0],
    )
    page.select_option("#logsort", "thread")
    # Read by what moved last, the thread just answered comes first, wherever its remark was submitted.
    assert "the older batch" in page.locator("#logrows .logrow").first.inner_text()
    assert page.locator("#logrows .batch").count() == 0

    # And how the page is being read outlives the reload: the panel open, its listing sorted as it was, the header
    # hiding what it hid. A refresh comes to a reload once the desk has been served over, and it must not cost the
    # reader their place.
    flip(page, "hideclosed")
    # The file list folds from its own head, the diff takes the width it held, and a rail at the edge brings it back.
    # The bar holds one row in a laptop window, with nothing in it that is not a control.
    page.set_viewport_size({"width": 1200, "height": 900})
    assert page.locator("#brand").count() == 0 and page.locator("header").bounding_box()["height"] < 70
    held = page.evaluate("() => document.getElementById('main').getBoundingClientRect().width")
    page.locator("aside #hidefiles").click()
    page.wait_for_selector("aside", state="hidden")
    assert page.evaluate("() => document.getElementById('main').getBoundingClientRect().width") > held
    assert page.locator("#showfiles").is_visible()
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    assert page.locator("#log").get_attribute("data-open") == "true"
    assert page.locator("#logsort").input_value() == "thread"
    assert page.locator("#hideclosed").get_attribute("aria-pressed") == "true"
    assert page.evaluate("() => document.body.classList.contains('hide-closed')")
    assert page.locator("#hidefiles").get_attribute("aria-pressed") == "true"
    assert not page.locator("aside").is_visible()
    page.locator("#showfiles").click()
    page.wait_for_selector("aside", state="visible")
    page.select_option("#logsort", "batch")
    page.set_viewport_size({"width": 1500, "height": 900})


def test_a_comment_resolved_here_does_not_claim_the_pull_request_agrees(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    made = desk.post(
        "/comments",
        {
            "comments": [
                {
                    "branch": branch,
                    "path": "sample.py",
                    "line": FIRST_EDIT,
                    "side": "new",
                    "text": "a remark of its own",
                }
            ],
            "github": True,
        },
    )
    seq = made["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/3#review-2"}))
    desk.post("/publish", {"repo": "someone/somewhere", "pr": 3, "seq": [seq]})
    # Whatever the page sweeps in the background cannot reach GitHub, so the pull request is left unasked.
    desk.github_answers(code=1, err="dial tcp: lookup api.github.com: no such host")
    desk.post("/resolve", {"seq": [seq]}, agent=AGENT)
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")

    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    row = page.locator("#logrows .logrow").filter(has_text="a remark of its own").first
    row.wait_for()
    marks = row.locator(".mark").all_inner_texts()
    # Closed here and posted there, but the thread on the pull request is not resolved - and the page must say so.
    # Being closed is said by the colour the row is drawn in, and the pull request's disagreement by a mark of its own.
    assert row.get_attribute("data-state") == "resolved"
    assert "on the PR" in marks
    assert [mark for mark in marks if mark.startswith("not resolved there")]
    assert "resolved there" not in marks
    page.locator("#logclose").click()


def test_marking_a_file_reviewed_from_inside_it_brings_reading_back_to_the_next_one(page):
    # Short enough that one file fills more than the view, which is when folding it can carry the reader forwards.
    page.set_viewport_size({"width": 1200, "height": 420})
    card = sample(page)
    path = card.get_attribute("data-path")
    started = page.evaluate(
        """(path) => {
          const node = document.querySelector(`section.file[data-path="${CSS.escape(path)}"]`);
          window.scrollTo(0, node.offsetTop + node.offsetHeight * 0.6);
          return Math.round(window.scrollY);
        }""",
        path,
    )
    card.locator("input[type=checkbox]").check()
    page.wait_for_selector(f"section.file[data-path='{path}'][data-done='true']")
    settle(page)
    placed = page.evaluate(
        """(path) => {
          const node = document.querySelector(`section.file[data-path="${CSS.escape(path)}"]`);
          const after = node.nextElementSibling;
          const page = document.scrollingElement;
          return {
            header: Math.round(document.querySelector('header').getBoundingClientRect().bottom),
            head: Math.round(node.getBoundingClientRect().top),
            next: after ? Math.round(after.getBoundingClientRect().top) : null,
            folded: node.dataset.open,
            scroll: Math.round(window.scrollY),
            atEnd: Math.round(page.scrollTop + page.clientHeight) >= Math.round(page.scrollHeight) - 2,
          };
        }""",
        path,
    )
    assert placed["folded"] == "false"
    # Reading resumes at the file just folded away, with the next one under it: nothing between is scrolled past. Where
    # the document has run out of room below - the last file of a diff - it comes only as near the top as that allows.
    assert placed["head"] >= placed["header"] - 1
    if not placed["atEnd"]:
        assert placed["head"] <= placed["header"] + 40
    if placed["next"] is not None:
        assert placed["next"] > placed["head"]
    assert placed["scroll"] < started
    card.locator("input[type=checkbox]").uncheck()
    page.set_viewport_size({"width": 1500, "height": 900})


def test_a_file_opened_by_hand_stays_open_when_the_page_redraws(page):
    card = page.locator("section.file").first
    card.locator("input[type=checkbox]").check()
    page.wait_for_selector("section.file[data-done='true'][data-open='false']")

    # Opened to look at what is inside it, a reviewed file must stay open: the page redraws itself while it is read.
    card.locator(".filehead").first.click()
    assert card.get_attribute("data-open") == "true"
    page.evaluate("() => render()")
    assert card.get_attribute("data-open") == "true"

    # Folding one that is not reviewed lasts just as long.
    card.locator("input[type=checkbox]").uncheck()
    card.locator(".filehead").first.click()
    assert card.get_attribute("data-open") == "false"
    page.evaluate("() => render()")
    assert card.get_attribute("data-open") == "false"
    card.locator(".filehead").first.click()


def test_reviewed_files_fold_one_by_one_or_all_at_once(page):
    card = page.locator("section.file").first
    # Folded and opened again by hand, which leaves a decision on record for the key to override.
    card.locator(".filehead").first.click()
    card.locator(".filehead").first.click()
    assert card.get_attribute("data-open") == "true"

    page.locator("body").press("r")
    page.wait_for_selector("section.file[data-done='true'][data-open='false']")
    page.locator("body").press("r")
    page.wait_for_selector("section.file[data-done='false'][data-open='true']")

    # Reviewed files opened again to be read, folded all at once by the key or the button over the file list, the files
    # left to review staying open.
    cards = page.locator("section.file")
    reviewed = [cards.nth(0), cards.nth(1)]
    for held in reviewed:
        held.locator("input[type=checkbox]").check()
        held.locator(".filehead").first.click()
        assert held.get_attribute("data-open") == "true"
    left = cards.nth(2)
    assert left.get_attribute("data-open") == "true"

    def fold_from_the_rail():
        # The list hidden, its button to fold stands on the rail that brings the list back, under that one.
        page.locator("aside #hidefiles").click()
        shown, under = page.locator("#showfiles").bounding_box(), page.locator("#railfold").bounding_box()
        assert abs(under["x"] - shown["x"]) <= 1 and under["y"] >= shown["y"] + shown["height"]
        page.locator("#railfold").click()
        page.locator("#showfiles").click()

    folds = (lambda: page.locator("body").press("z"), lambda: page.locator("#foldreviewed").click(), fold_from_the_rail)
    for fold in folds:
        fold()
        page.wait_for_selector("section.file[data-done='true'][data-open='true']", state="detached")
        assert page.locator("section.file[data-done='true'][data-open='false']").count() == len(reviewed)
        assert left.get_attribute("data-open") == "true"
        reviewed[0].locator(".filehead").first.click()
        assert reviewed[0].get_attribute("data-open") == "true"


def test_the_reviewed_box_answers_the_pointer_by_its_border_and_fills_once_ticked(page):
    label = page.locator("section.file").first.locator(".filehead .seen")
    box = label.locator("input")
    look = (
        "(it) => { const style = getComputedStyle(it); "
        "return [style.outlineStyle, style.borderTopColor, style.backgroundColor]; }"
    )
    page.mouse.move(0, 0)
    idle = box.evaluate(look)
    # Under the pointer, anywhere on its label, its border darkens: the ring is the keyboard focus's alone.
    label.hover()
    until(lambda: box.evaluate("(it) => it.matches(':hover')"))
    hovered = box.evaluate(look)
    assert hovered[0] == "none"
    assert hovered[1] != idle[1]
    # Ticked, it is filled with the green of what is done, its border with it.
    box.check()
    ink = page.evaluate(
        "() => { const probe = document.body.appendChild(document.createElement('i'));"
        " probe.style.color = 'var(--add-ink)'; const color = getComputedStyle(probe).color;"
        " probe.remove(); return color; }"
    )
    ticked = box.evaluate(look)
    assert ticked[0] == "none"
    assert ticked[1] == ticked[2] == ink
    box.uncheck()


def test_the_path_box_lists_what_it_matches_for_picking_by_name(page):
    page.set_viewport_size({"width": 1200, "height": 600})
    page.locator("#q").click()
    page.wait_for_selector("#palette:not([hidden])")
    listed = page.locator("#picks .pick")
    # One panel, centred, carrying the box being typed in: the caret is there rather than in the bar.
    assert page.evaluate("() => document.activeElement.id") == "pq"
    box = page.locator("#palette").bounding_box()
    assert abs((box["x"] + box["width"] / 2) - page.evaluate("() => document.documentElement.clientWidth") / 2) < 2
    paths = page.evaluate("() => [...document.querySelectorAll('section.file')].map((card) => card.dataset.path)")
    assert listed.count() == len(paths)
    # The name stands on its own and the directory beside it, which is how a file is recognised in a list of many.
    assert listed.first.locator("b").inner_text() == paths[0].split("/")[-1]

    # Typing narrows the list to what it matches, and the first match is the one waiting to be taken. The diff behind
    # it keeps every file: the list is what is being searched.
    page.locator("#pq").fill("deep")
    page.wait_for_function("() => document.querySelectorAll('#picks .pick').length === 1")
    assert listed.first.get_attribute("data-on") == "true"
    assert "pkg/sub" in listed.first.locator(".where").inner_text()
    assert page.locator("section.file").count() == len(paths)

    # Taken with the keyboard: the list closes and the file it named is what the reader is brought to, with every
    # other file still around it.
    page.locator("#pq").press("Enter")
    page.wait_for_selector("#palette", state="hidden")
    reached(page, "pkg/sub/deep.py")
    assert page.evaluate(NEAREST) == "pkg/sub/deep.py"
    assert page.locator("section.file").count() == len(paths)

    # Reopened with the shortcut, the name typed for the pick is gone: the list starts whole. Stepped through with the
    # arrows, and taken by a press on the row itself.
    keys_reach(page)
    page.keyboard.press("/")
    page.wait_for_selector("#palette:not([hidden])")
    assert page.locator("#pq").input_value() == ""
    assert listed.count() == len(paths)
    page.locator("#pq").press("ArrowDown")
    assert listed.nth(1).get_attribute("data-on") == "true"
    page.locator("#pq").press("ArrowUp")
    assert listed.first.get_attribute("data-on") == "true"
    wanted = listed.nth(2).get_attribute("data-path")
    listed.nth(2).click()
    page.wait_for_selector("#palette", state="hidden")
    reached(page, wanted)
    assert page.evaluate(NEAREST) == wanted

    # Escape closes the list and leaves the review as it was, and what was typed is offered again, selected, when it
    # reopens. Closed, the keyboard is the page's again: a caret left in the box that has just gone swallows every
    # shortcut, and the next '/' would be typed into something the reader cannot see.
    page.keyboard.press("/")
    page.wait_for_selector("#palette:not([hidden])")
    page.locator("#pq").fill("deep")
    page.locator("#pq").press("Escape")
    page.wait_for_selector("#palette", state="hidden")
    assert page.evaluate("() => document.activeElement.id") != "pq"
    assert page.locator("section.file").count() == len(paths)
    page.keyboard.press("/")
    page.wait_for_selector("#palette:not([hidden])")
    box = page.locator("#pq")
    assert page.evaluate("() => document.activeElement.id") == "pq"
    assert box.evaluate("(box) => box.value.slice(box.selectionStart, box.selectionEnd)") == "deep"
    page.locator("#pq").press("Escape")
    page.wait_for_selector("#palette", state="hidden")


def test_a_file_pressed_in_the_list_is_taken_through_a_redraw_of_it(page):
    keys_reach(page)
    page.keyboard.press("/")
    page.wait_for_selector("#palette:not([hidden])")
    listed = page.locator("#picks .pick")
    wanted = listed.nth(2).get_attribute("data-path")
    # The diff answering a filter redraws the list behind the reader's back, and a press it lands in the middle of is
    # still a click on the row it started on.
    listed.nth(2).hover()
    page.mouse.down()
    page.evaluate("() => render()")
    page.mouse.up()
    page.wait_for_selector("#palette", state="hidden")
    reached(page, wanted)
    assert page.evaluate(NEAREST) == wanted


def test_the_settings_are_grouped_and_each_says_what_it_does_when_pointed_at(page):
    page.locator("#settingsopen").click()
    page.wait_for_selector("#settings[data-open='true']")
    groups = page.locator("#settings .group")
    assert groups.locator("h3").all_text_contents() == ["Desks", "Diff", "Comments", "GitHub"]
    held = groups.evaluate_all(
        "(all) => all.map((group) => [...group.querySelectorAll('.setting[id]')].map((row) => row.id))"
    )
    assert held == [
        [],
        ["ctx", "semantic", "hidedeleted", "wrap", "hidedone"],
        ["hideclosed", "onlyunread", "authorsrow"],
        ["reactnow"],
    ]

    # The panel lists names alone: what a setting does is said beside it once its row is pointed at, in sight, clear of
    # every control the panel holds and inside the window.
    tip = page.locator("#settingtip")
    shown = "() => getComputedStyle(document.getElementById('settingtip')).opacity === '1'"
    assert not page.evaluate(shown)
    page.locator("#ctx").hover()
    page.wait_for_function(shown)
    assert "added and removed lines" in tip.inner_text()
    seen = """(tip) => {
      const box = tip.getBoundingClientRect();
      tip.style.pointerEvents = 'auto';
      const at = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
      tip.style.pointerEvents = '';
      return at === tip;
    }"""
    assert tip.evaluate(seen)
    told = tip.bounding_box()
    panel = page.locator("#settings .body").bounding_box()
    assert told["x"] + told["width"] <= panel["x"] or told["x"] >= panel["x"] + panel["width"]
    assert told["x"] >= 0 and told["x"] + told["width"] <= page.viewport_size["width"]

    # It follows the row pointed at, and is justified as every tooltip is, whichever setting it describes.
    measured = """(tip) => {
      const range = document.createRange();
      range.selectNodeContents(tip);
      return [tip.textContent, [...range.getClientRects()].map((line) => line.width)];
    }"""
    for setting in ["semantic", "hidedone", "hideclosed", "onlyunread", "reactnow"]:
        said = page.locator(f"#{setting} small").text_content()
        page.locator(f"#{setting}").hover()
        page.wait_for_function("(said) => document.getElementById('settingtip').textContent === said", arg=said)
        text, lines = tip.evaluate(measured)
        assert len(lines) == 1 or (max(lines[:-1]) - min(lines[:-1]) < 1 and 0.4 * lines[0] <= lines[-1] < lines[0]), (
            text
        )
    # Level with the row, and gone once the panel is left.
    row = page.locator("#reactnow").bounding_box()
    told = tip.bounding_box()
    assert abs((told["y"] + told["height"] / 2) - (row["y"] + row["height"] / 2)) < 2
    page.mouse.move(0, page.viewport_size["height"] - 1)
    page.wait_for_function(f"() => !({shown})()")
    page.locator("#settingsopen").click()


def test_the_controls_answer_the_pointer(page):
    tip = page.locator("#tip")
    # A control says what it does a beat after the pointer reaches it, a disabled one included, under it and inside the
    # window.
    assert page.locator("#moved").is_disabled()
    page.locator("#moved").hover(force=True)
    page.wait_for_selector("#tip:not([hidden])", timeout=1000)
    assert tip.inner_text() == "Refresh the diffs once the branch has moved on"
    told, refresh = tip.bounding_box(), page.locator("#moved").bounding_box()
    assert told["y"] >= refresh["y"] + refresh["height"]
    # Inside the page, clear of the scrollbar standing over the right edge of the window.
    assert told["x"] >= 0 and told["x"] + told["width"] <= page.evaluate("() => document.documentElement.clientWidth")
    # Moving on to the next control, it says the next thing at once, and nothing once the pointer leaves them.
    page.locator("#cnext").hover(force=True)
    page.wait_for_function("() => document.getElementById('tip').textContent === 'Next comment'", timeout=200)
    page.mouse.move(5, page.viewport_size["height"] - 5)
    page.wait_for_selector("#tip", state="hidden")

    # A step that leads somewhere takes a dark blue border and a grey fill under the pointer.
    look = "(button) => [getComputedStyle(button).borderTopColor, getComputedStyle(button).backgroundColor]"
    rest = page.locator("#pnext").evaluate(look)
    page.locator("#pnext").hover()
    page.wait_for_function(
        """(rest) => {
          const style = getComputedStyle(document.getElementById('pnext'));
          return style.borderTopColor !== rest[0] && style.backgroundColor !== rest[1];
        }""",
        arg=rest,
        timeout=1000,
    )

    # A quiet button comes forward under the pointer.
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    close = page.locator("#logclose")
    rest = close.evaluate("(button) => getComputedStyle(button).color")
    close.hover()
    page.wait_for_function(
        "(rest) => getComputedStyle(document.getElementById('logclose')).color !== rest", arg=rest, timeout=1000
    )

    # Words that wrap are justified, every line but the last flush with both edges, and the last one, left as it is,
    # shorter than them while filling two fifths of the box. One line, where an engine's fonts fit them, stays as is.
    page.locator("#logorder").hover()
    page.wait_for_selector("#tip:not([hidden])", timeout=1000)
    lines = tip.evaluate(
        """(tip) => {
          const range = document.createRange();
          range.selectNodeContents(tip);
          return [...range.getClientRects()].map((line) => line.width);
        }"""
    )
    assert len(lines) == 1 or (max(lines[:-1]) - min(lines[:-1]) < 1 and 0.4 * lines[0] <= lines[-1] < lines[0])
    close.click()


def test_a_thread_named_by_its_number_is_a_link_and_lists_the_threads_naming_it(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    named = desk.post(
        "/comments",
        [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "the one named"}],
    )["seq"]
    naming = desk.post(
        "/comments",
        [
            {
                "branch": branch,
                "path": "pkg/sub/deep.py",
                "line": 2,
                "side": "new",
                "text": f"see [{named}], and [99999] is nobody",
            }
        ],
    )["seq"]
    # Named in a reply too, and named in code, which is code rather than a mention.
    also = desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "another"}]
    )["seq"]
    desk.post("/reply", {"seq": also, "text": f"as in [{named}], unlike `[{naming}]`"}, agent=AGENT)
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{named} .thread")
    try:
        # A number naming a thread of the review is a link to it, and one naming nothing stays as it was written.
        link = page.locator(f"#note-{naming} a.xref")
        assert link.all_inner_texts() == [f"[{named}]"]
        assert "[99999] is nobody" in page.locator(f"#note-{naming} .said").first.inner_text()
        assert page.locator(f"#note-{also} a.xref").all_inner_texts() == [f"[{named}]"]

        # The thread named lists, beside its buttons, the threads naming it; code names nothing.
        listed = page.locator(f"#note-{named} .mentions .chip")
        assert listed.all_inner_texts() == [f"[{naming}]", f"[{also}]"]
        assert page.locator(f"#note-{naming} .mentions").count() == 0

        # Followed, a link lands on the thread it names, where the thread it was followed from stands out.
        link.click()
        page.wait_for_function(
            """(seq) => {
              const box = document.getElementById(`note-${seq}`).getBoundingClientRect();
              return box.top >= 0 && box.top < window.innerHeight;
            }""",
            arg=named,
        )
        assert page.locator(f"#note-{named} .mentions .chip.from").all_inner_texts() == [f"[{naming}]"]

        # And one listed there goes back the other way.
        listed.filter(has_text=f"[{also}]").click()
        page.wait_for_function(
            """(seq) => {
              const box = document.getElementById(`note-${seq}`).getBoundingClientRect();
              return box.top >= 0 && box.top < window.innerHeight;
            }""",
            arg=also,
        )
    finally:
        for seq in (named, naming, also):
            desk.post("/drop", {"seq": seq})


def test_comments_are_filtered_by_their_author_and_stepped_through(page, desk):
    ours = desk.post(
        "/comments",
        {"comments": [{"branch": "feature", "path": "sample.py", "line": 30, "side": "new", "text": "kept in view"}]},
    )["seqs"][0]
    thread = {
        "id": "T_by_author",
        "isResolved": False,
        "path": "sample.py",
        "line": 160,
        "startLine": None,
        "originalLine": 160,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 951,
                    "body": "left out by author",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:00:00Z",
                    "author": {"login": "elsewho"},
                }
            ]
        },
    }
    pulled = {"data": {"repository": {"pullRequest": {"headRefName": "feature", "reviewThreads": {"nodes": [thread]}}}}}
    desk.github_answers(rules=[{"match": "reviewThreads", "out": json.dumps(pulled)}])
    desk.post("/sync", {"repo": "someone/byauthor", "pr": 41})
    desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
    theirs = next(row["seq"] for row in desk.get("/comments") if row["text"] == "left out by author")
    page.reload(wait_until="load")
    comments_reach(page)

    # Only unread: one read before it is switched on leaves, and one read while it is on stays under the reader.
    read(page, ours)
    flip(page, "onlyunread")
    assert not page.locator(f"#note-{ours}").is_visible()
    page.evaluate(f"() => goTo('{theirs}')")
    page.wait_for_function(f"() => reaching === null && {theirs} in heard")
    page.evaluate("() => render()")
    assert page.locator(f"#note-{theirs}").is_visible()
    flip(page, "onlyunread")
    assert page.locator(f"#note-{ours}").is_visible()

    # By where each stands: ours is still only on this desk, theirs came from the pull request.
    page.locator("#settingsopen").click()
    for kept, shown, hidden in (("Sent", theirs, ours), ("Local", ours, theirs)):
        page.locator("#sentfilter .chip", has_text=kept).click()
        assert page.locator(f"#note-{shown}").is_visible()
        assert not page.locator(f"#note-{hidden}").is_visible()
    page.locator("#sentfilter .chip", has_text="All").click()
    page.locator("#settingsopen").click()

    def stepped():
        """Every thread the down step reaches from the top of the page, in the order it reaches them."""
        page.evaluate("() => window.scrollTo(0, 0)")
        settle(page)
        reached_seqs = []
        while page.locator("#cnext").is_enabled():
            page.locator("#cnext").click()
            page.wait_for_function("() => reaching === null && state.reached !== null")
            reached_seqs.append(page.evaluate("() => state.reached.seq"))
            at_rest(page)
        return reached_seqs

    both = stepped()
    assert both.index(ours) < both.index(theirs) and page.locator("#cback").is_enabled()

    page.locator("#settingsopen").click()
    page.locator("#authors .chip", has_text="elsewho").click()
    page.locator("#settingsopen").click()
    assert page.locator(f"#note-{ours}").is_visible()
    assert not page.locator(f"#note-{theirs}").is_visible()
    alone = stepped()
    assert ours in alone and theirs not in alone

    # Kept across a reload, as every other choice of how the page is read.
    page.reload(wait_until="load")
    comments_reach(page)
    page.locator("#settingsopen").click()
    assert page.locator("#authors .chip", has_text="elsewho").get_attribute("aria-pressed") == "false"
    page.locator("#authors .chip", has_text="elsewho").click()
    page.locator("#settingsopen").click()
    page.locator(f"#note-{theirs}").wait_for(state="attached")


def test_the_comments_panel_moves_by_its_grip_and_sizes_by_its_corner(page):
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    corner = page.locator("#log").bounding_box()

    def drag(handle, dx, dy):
        box = page.locator(handle).bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + dx / 2, y + dy / 2)
        page.mouse.move(x + dx, y + dy)
        page.mouse.up()
        return page.locator("#log").bounding_box()

    # Nothing moves it by mistake: a press on the grip that barely moves, or a drag over the rest of its head.
    assert drag("#logmove", 3, 2) == corner
    assert drag("#log .head strong", -200, -150) == corner
    # Its grip moves it, and its corner sizes it with the place it stands at kept.
    moved = drag("#logmove", -300, -200)
    assert (round(moved["x"] - corner["x"]), round(moved["y"] - corner["y"])) == (-300, -200)
    sized = drag("#logsize", 120, 80)
    assert (round(sized["width"] - moved["width"]), round(sized["height"] - moved["height"])) == (120, 80)
    assert (sized["x"], sized["y"]) == (moved["x"], moved["y"])
    # However far it is dragged, it stays within the window, its grip within reach.
    view = page.viewport_size
    grip = page.locator("#logmove").bounding_box()
    # Let go just inside the window, which is where a release is delivered.
    x, y = grip["x"] + grip["width"] / 2, grip["y"] + grip["height"] / 2
    pushed = drag("#logmove", view["width"] - 2 - x, view["height"] - 2 - y)
    assert pushed["x"] + pushed["width"] <= view["width"] and pushed["y"] + pushed["height"] <= view["height"]

    # Kept for the next load, and put back in its corner by a double click on the grip.
    page.reload(wait_until="load")
    page.wait_for_selector("#log[data-open='true']")
    assert page.locator("#log").bounding_box() == pushed
    page.locator("#logmove").dblclick()
    assert page.locator("#log").bounding_box() == corner
    page.reload(wait_until="load")
    page.wait_for_selector("#log[data-open='true']")
    assert page.locator("#log").bounding_box() == corner
    page.locator("#logclose").click()


def test_the_comments_panel_lists_what_the_filters_keep(page, desk):
    said = {"branch": "feature", "path": "sample.py", "side": "new"}
    kept = desk.post("/comments", {"comments": [{**said, "line": 30, "text": "only on this desk"}]})["seqs"][0]
    sent = desk.post("/comments", {"comments": [{**said, "line": 160, "text": "on the PR"}], "github": True})["seqs"][0]
    desk.github_answers(out=json.dumps({"html_url": "https://github.com/x/y/pull/45#review-1"}))
    assert desk.post("/publish", {"repo": "someone/somewhere", "pr": 45, "seq": [sent]})["ok"]
    page.reload(wait_until="load")
    comments_reach(page)
    # The panel lists the threads the page shows, whichever filter keeps them, and follows each choice as it is made
    # with the panel open.
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    page.locator("#settingsopen").click()
    listed = "#logrows .logrow[data-seq='{}']"
    try:
        for chosen, shown, hidden in (("Sent", sent, kept), ("Local", kept, sent)):
            page.locator("#sentfilter .chip", has_text=chosen).click()
            page.locator(listed.format(hidden)).wait_for(state="detached")
            assert page.locator(listed.format(shown)).count() == 1
            assert not page.locator(f"#note-{hidden}").is_visible()
    finally:
        page.locator("#sentfilter .chip", has_text="All").click()
        for seq in (kept, sent):
            desk.post("/drop", {"seq": seq})


def test_the_next_step_leaves_a_thread_answered_where_it_was_reached(page, desk):
    comments = [
        {"branch": "feature", "path": "sample.py", "line": line, "side": "new", "text": f"stepped past, line {line}"}
        for line in (30, 160)
    ]
    first = desk.post("/comments", {"comments": comments})["seqs"][0]
    page.reload(wait_until="load")
    comments_reach(page)
    page.evaluate(f"() => goTo('{first}')")
    page.wait_for_function(f"() => reaching === null && state.reached && state.reached.seq === {first}")
    # Answered where it was reached, the thread grows under the reader, who is still on it.
    desk.post("/reply", {"seq": first, "text": "answered where it was reached"})
    page.evaluate("() => loadNotes()")
    page.locator(f"#note-{first}").get_by_text("answered where it was reached").wait_for()
    at_rest(page)
    page.locator("#cnext").click()
    page.wait_for_function(f"() => reaching === null && state.reached.seq !== {first}", timeout=5000)


def test_stepping_lands_on_the_file_left_to_review_nearest_the_reader(page):
    page.set_viewport_size({"width": 1200, "height": 500})
    paths = page.evaluate("() => [...document.querySelectorAll('section.file')].map((card) => card.dataset.path)")
    # The first one dealt with, so stepping down from the top has to pass over it.
    page.locator(f"section.file[data-path='{paths[0]}'] input[type=checkbox]").check()
    page.evaluate("() => window.scrollTo(0, 0)")
    settle(page)
    # A step is aimed at its file over several frames, and where the next one goes is counted from where that aim leaves
    # the reader, so each is waited out rather than paused over. The file reaches its line a few frames before the aim
    # is over: the aim checks it stays there, then builds the files it held off and puts the file back. So a step has
    # arrived once the aim is over and the file sits on the line its scroll margin asks for, as near as the page counts.
    landed = """() => {
      const card = document.getElementById(`f${state.current}`);
      const aimed = parseFloat(getComputedStyle(card).scrollMarginTop);
      return reaching === null && Math.abs(card.getBoundingClientRect().top - aimed) < LANDED;
    }"""

    # Nothing above the top of the page, and what lies below it is what is left to review.
    assert page.locator("#pback").is_disabled()
    assert page.locator("#pnext").is_enabled()
    page.locator("#pnext").click()
    page.wait_for_function(landed)
    assert page.evaluate(NEAREST) == paths[1]

    # Stepping down again passes to the one after it, and stepping back up returns to where it came from.
    page.locator("#pnext").click()
    page.wait_for_function(landed)
    assert page.evaluate(NEAREST) == paths[2]
    # What is left to step to is answered a frame after the scroll that arrived, so the buttons are read one later.
    settle(page)
    assert page.locator("#pback").is_enabled()
    page.locator("#pback").click()
    page.wait_for_function(landed)
    assert page.evaluate(NEAREST) == paths[1]

    # Everything dealt with leaves nowhere to step, in either direction.
    for path in paths:
        page.locator(f"section.file[data-path='{path}'] input[type=checkbox]").check()
    settle(page)
    assert page.locator("#pnext").is_disabled()
    assert page.locator("#pback").is_disabled()
    for path in paths:
        page.locator(f"section.file[data-path='{path}'] input[type=checkbox]").uncheck()


def test_a_page_on_its_way_out_asks_for_nothing_more(page, desk):
    # Gone means gone: a request still in flight as the context is torn down is reported by some engines as an error
    # against the page rather than to the caller that caught it, so nothing new is asked for once it is leaving.
    page.evaluate("() => window.dispatchEvent(new PageTransitionEvent('pagehide'))")
    held = len(desk.get("/comments"))
    page.evaluate(
        "() => post('comments', [{branch: 'feature', path: 'sample.py', line: 71, side: 'new', text: 'after it left'}])"
    )
    assert len(desk.get("/comments")) == held
    # And a round of its own asks for nothing either, rather than being stopped only from starting another.
    page.evaluate("() => tick()")
    assert len(desk.get("/comments")) == held

    # A route the desk has no answer for is read as what it means - a desk older than the page it served, which only a
    # restart cures - rather than as whatever the engine calls an answer it could not parse.
    page.evaluate("() => { leaving = false; }")
    said = page.evaluate("() => post('nowhere', {})")
    assert said["ok"] is False
    assert "older code" in said["error"] and "serve the review again" in said["error"]

    # Leaving begins at beforeunload, not at pagehide: between the two the next document is being fetched, which takes
    # the desk as long as collecting the diffs again, and a request started in that window is refused by WebKit and
    # reported as a page error. A round or a refresh fired at beforeunload, after the page has heard it, asks for
    # nothing, the refresh included with the progress it polls for.
    page.evaluate("() => addEventListener('beforeunload', () => { tick(); rescan(true); })")
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")


def test_a_comment_sent_while_the_desk_is_down_waits_in_the_tray_and_goes_once_it_answers(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    gen_diff_data.run(desk.repo, "checkout", "-q", branch)
    try:
        line = sample(page).locator("tr.a[data-line]").last
        line.locator("td.code").first.hover()
        line.locator("button.pin").first.click()
        page.wait_for_selector("tr[data-composer='true']")
        page.locator("tr[data-composer='true'] textarea").fill("sent while the desk was down")

        # The desk stops answering, as one being restarted does. Nothing reaches it, so the comment is the reader's
        # still: pending at its lines and in the tray, which says why, rather than shown as recorded or thrown away.
        page.route("**/comments", lambda route: route.abort())
        page.locator("tr[data-composer='true'] .solid.direct").click()
        page.wait_for_function("() => notes.drafts.length === 1")
        assert page.locator("tr[data-composer='true']").count() == 0
        assert page.locator(".thread.draft", has_text="sent while the desk was down").count() == 1
        assert page.locator("#tray").get_attribute("data-open") == "true"
        assert "kept pending" in page.locator("#trayresult").inner_text()
        assert page.evaluate("() => notes.live") is False

        # The desk answers again, and the reader sends what waited: recorded now, and read as any other thread.
        page.unroute("**/comments")
        page.locator("#traysend").click()
        page.wait_for_function("() => notes.drafts.length === 0 && notes.live")
        recorded = [
            row
            for row in desk.get("/comments")
            if row["text"] == "sent while the desk was down" and row["state"] != "deleted"
        ]
        assert len(recorded) == 1
        page.wait_for_selector(f"#note-{recorded[0]['seq']} .thread:not(.draft)")
        desk.post("/drop", {"seq": recorded[0]["seq"]})
    finally:
        gen_diff_data.run(desk.repo, "checkout", "-q", "main")


def test_a_comment_is_refused_only_once_the_lines_it_was_aimed_at_have_moved(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    aside = desk.repo / "notes.txt"
    kept_aside = aside.read_text()
    try:
        # The branch under review is not the one checked out, so its lines are read from the ref itself: work on disk
        # that lights the refresh, on the checked-out branch's copy of a file this one rewrites, leaves a remark aimed.
        aim(page, "read from the ref, whatever the disk says")
        aside.write_text(kept_aside + "SAID_ON_THE_BASE = 1\n")
        page.evaluate("() => tick()")
        page.wait_for_function("() => !document.getElementById('moved').disabled")
        page.locator("tr[data-composer='true'] .solid:not(.direct)").click()
        page.wait_for_function("() => notes.drafts.length === 1")
        assert page.locator("tr[data-composer='true']").count() == 0
    finally:
        aside.write_text(kept_aside)

    gen_diff_data.run(desk.repo, "checkout", "-q", branch)
    elsewhere = desk.repo / "added.py"
    written = desk.repo / "sample.py"
    kept_elsewhere, kept = elsewhere.read_text(), written.read_text()
    try:
        aim(page, "this line reads oddly")

        # Work elsewhere moves the branch without touching these lines, so the remark still says what it was aimed at.
        elsewhere.write_text(kept_elsewhere + "SAID_WHILE_WRITING = 1\n")
        page.evaluate("() => tick()")
        page.wait_for_function("() => !document.getElementById('moved').disabled")
        page.locator("tr[data-composer='true'] .solid:not(.direct)").click()
        page.wait_for_function("() => notes.drafts.length === 2")
        assert page.locator("tr[data-composer='true']").count() == 0

        # The line the next remark is written on is the one that moves, so that one is neither sent nor thrown away.
        aimed = aim(page, "and this one is aimed at moved lines").locator("td.code").first.inner_text().strip()
        written.write_text(kept.replace(aimed, f"{aimed}  # written over while the box was open"))
        before = len(desk.get("/comments"))
        page.locator("tr[data-composer='true'] .solid:not(.direct)").click()
        held = page.locator("tr[data-composer='true']")
        page.wait_for_selector("tr[data-composer='true'] .notebox[data-stale='true']")
        assert held.locator("textarea").input_value() == "and this one is aimed at moved lines"
        assert "have moved" in held.locator(".status").inner_text().lower()
        assert page.evaluate("() => notes.drafts.length") == 2

        # What it says is read at a glance: the ink a removed line is printed in, heavier than the keys beside it.
        inked = page.evaluate(
            """() => {
              const said = document.querySelector("tr[data-composer='true'] .status");
              const probe = document.createElement('span');
              probe.style.color = 'var(--del-ink)';
              document.body.append(probe);
              const wanted = getComputedStyle(probe).color;
              probe.remove();
              const style = getComputedStyle(said);
              return { color: style.color, wanted, weight: Number(style.fontWeight) };
            }"""
        )
        assert inked["color"] == inked["wanted"]
        assert inked["weight"] >= 600

        # Sending it on its own is refused the same way, and posts nothing.
        held.locator(".solid.direct").click()
        assert held.locator("textarea").input_value() == "and this one is aimed at moved lines"
        assert len(desk.get("/comments")) == before
    finally:
        written.write_text(kept)
        elsewhere.write_text(kept_elsewhere)
        gen_diff_data.run(desk.repo, "checkout", "-q", "main")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})
        page.evaluate("() => { notes.drafts.length = 0; }")


def test_a_file_changed_since_it_was_reviewed_opens_itself(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    card = page.locator("section.file[data-path='added.py']")
    card.locator("input[type=checkbox]").check()
    page.wait_for_selector("section.file[data-path='added.py'][data-open='false']")

    gen_diff_data.run(desk.repo, "checkout", "-q", branch)
    written = desk.repo / "added.py"
    kept = written.read_text()
    try:
        written.write_text(kept + "SAID_ON_DISK = 1\n")
        # Refreshed rather than reloaded, so the fold the reader just made is still remembered when the diff arrives.
        # The page only looks for news on its own timer, so that round is driven here rather than waited out.
        page.evaluate("() => tick()")
        page.wait_for_function("() => !document.getElementById('moved').disabled")
        page.locator("#moved").click()
        page.wait_for_function(
            "() => { const it = document.getElementById('moved'); return it.disabled && !it.dataset.busy; }"
        )
        # Reviewed and folded, then changed: the reader has not seen this diff, so it is not folded away for them.
        again = page.locator("section.file[data-path='added.py']")
        assert again.get_attribute("data-open") == "true"
        assert "changed since review" in again.locator(".filehead").inner_text().lower()
        # Said as a label, which looks the same under the pointer: only what can be pressed on its own lights up.
        label = again.locator(".filehead", has_text="changed since review").first.get_by_text("changed since review")
        look = (
            "(it) => { const style = getComputedStyle(it); return [style.color, style.borderColor, style.background]; }"
        )
        before = label.evaluate(look)
        label.hover()
        assert label.evaluate(look) == before

        # Folded by hand on this diff, it stays folded through the redraws.
        again.locator(".filehead").first.click()
        page.evaluate("() => render()")
        assert again.get_attribute("data-open") == "false"

        # Ticked on the diff that changed, one press is what it takes: the box holds and the file counts as read.
        box = again.locator("input[type=checkbox]")
        box.click()
        page.wait_for_function("() => render() || true")
        assert box.is_checked()
        assert "changed since review" not in again.locator(".filehead").first.inner_text().lower()

        # A press that lands beside the tick, in the header's own padding, still ticks rather than folding the file.
        box.click()
        page.wait_for_selector("section.file[data-path='added.py'][data-open='true']")
        assert not again.locator("input[type=checkbox]").is_checked()
        head = again.locator(".filehead").first.bounding_box()
        page.mouse.click(head["x"] + head["width"] - 4, head["y"] + head["height"] / 2)
        page.wait_for_function("() => render() || true")
        assert again.locator("input[type=checkbox]").is_checked()
    finally:
        written.write_text(kept)
        gen_diff_data.run(desk.repo, "checkout", "-q", "main")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        page.locator("section.file[data-path='added.py'] input[type=checkbox]").uncheck()


def test_a_resolved_thread_answered_since_opens_itself(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    saying = f"answered after settling, number {len(desk.get('/comments')) + 1}"
    submit(page, saying)
    made = desk.get("/comments")[-1]["seq"]
    # Resolved by the reader, so folded to its remark, and folded still when they open the page again.
    page.locator(f"#note-{made} button.solid").filter(has_text="Resolve").click()
    page.wait_for_selector(f"#note-{made} .thread.folded")
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    assert page.locator(f"#note-{made} .thread.folded").count() == 1

    desk.post("/reply", {"seq": made, "text": "one more thing about it"}, agent=AGENT)
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    # Answered since, which the reader has not read: the thread shows what was said rather than hiding it.
    assert page.locator(f"#note-{made} .thread.folded").count() == 0
    assert "one more thing about it" in page.locator(f"#note-{made}").inner_text()

    # Read now, and folded when they come back to it: what was brought to them stands whole while they are on the
    # page it was brought to, so nothing they are reading closes under them.
    read(page, made)
    assert page.locator(f"#note-{made} .thread.folded").count() == 0

    # Folded by hand before coming back: the press is the reader saying they have read it, so it folds at once and
    # stays folded, with the reply still one click away.
    desk.post("/reply", {"seq": made, "text": "and another, while they read"}, agent=AGENT)
    page.wait_for_function(f"() => document.querySelector('#note-{made}')?.textContent.includes('and another')")
    page.locator(f"#note-{made} button.tiny").filter(has_text="fold").click()
    page.wait_for_selector(f"#note-{made} .thread.folded")
    assert page.locator(f"#note-{made} button.tiny").filter(has_text="resolved, 2 replies").count() == 1
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    page.wait_for_selector(f"#note-{made} .thread.folded")
    assert page.locator(f"#note-{made} .thread.folded").count() == 1


def test_marking_a_file_reviewed_from_above_it_leaves_the_view_alone(page):
    before = page.evaluate("() => { window.scrollTo(0, 0); return Math.round(window.scrollY); }")
    card = page.locator("section.file").first
    card.locator("input[type=checkbox]").check()
    page.wait_for_selector("section.file[data-done='true']")
    # Held a moment past the tick: what is being asked is that nothing moved the reader, so a late scroll must have
    # every chance to show itself.
    page.wait_for_timeout(300)
    # The reader had not reached inside it, so folding it must not move them anywhere.
    assert page.evaluate("() => Math.round(window.scrollY)") == before
    card.locator("input[type=checkbox]").uncheck()


def test_what_changes_above_the_reader_leaves_them_where_they_are(page, desk):
    # A line read in the middle of the view, whole files above it: what grows above it, on its own or drawn anew as the
    # poll draws the page for news, grows out of the reader's sight, in an engine that keeps their place itself or not.
    line = f"section.file[data-path='sample.py'] tr[data-line='{FIRST_EDIT}'][data-side='new']"
    page.locator(line).evaluate("(row) => row.scrollIntoView({ block: 'center' })")
    at_rest(page)
    top = "(line) => document.querySelector(line).getBoundingClientRect().top"
    grown = """(line) => {
      const before = document.querySelector(line).getBoundingClientRect().top;
      const covered = document.querySelector('header').getBoundingClientRect().bottom;
      const cards = [...document.querySelectorAll('section.file')];
      const more = document.createElement('div');
      more.style.height = '300px';
      cards.find((card) => card.getBoundingClientRect().bottom < covered).append(more);
      return before;
    }"""
    before = page.evaluate(grown, line)
    at_rest(page)
    assert abs(page.evaluate(top, line) - before) < 1

    # A thread written above, then answered, each heard by the poll.
    branch = page.evaluate("() => data.branches[0].ref")
    made = desk.post(
        "/comments", [{"branch": branch, "path": "pkg/sub/deep.py", "line": 2, "side": "new", "text": "above"}]
    )["seq"]
    try:
        for said in (None, "and answered\nat length\nover lines"):
            if said:
                desk.post("/reply", {"seq": made, "text": said}, agent=AGENT)
            before = page.evaluate(top, line)
            page.evaluate("() => tick()")
            page.wait_for_selector(f"#note-{made}", state="attached")
            at_rest(page)
            assert abs(page.evaluate(top, line) - before) < 1
    finally:
        desk.post("/drop", {"seq": made})


def test_a_redraw_leaves_the_reader_where_they_were(page, desk):
    line = sample(page).locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    submit(page, f"answered at length before a redraw, number {len(desk.get('/comments')) + 1}")
    made = desk.get("/comments")[-1]["seq"]
    # Four screens of answer, read from well inside it.
    rows = page.evaluate("() => Math.ceil(window.innerHeight / 18) * 4")
    answer = "\n\n".join(f"paragraph {index} of the answer" for index in range(rows))
    desk.post("/reply", {"seq": made, "text": answer}, agent=AGENT)
    page.evaluate("() => loadNotes().then(() => drawNews())")
    page.wait_for_function(
        "(seq) => document.querySelector(`#note-${seq} .thread`).getBoundingClientRect().height"
        " > 2.5 * window.innerHeight",
        arg=made,
    )
    page.evaluate("(seq) => document.getElementById(`note-${seq}`).scrollIntoView({block: 'start'})", made)
    page.evaluate("() => window.scrollBy(0, 2.5 * window.innerHeight)")
    at_rest(page)
    # What the file stood at when it was last let go of, before the thread grew: a redraw reserves a card at that.
    page.evaluate("() => heights.set('sample.py', 40)")
    where = "(seq) => Math.round(document.getElementById(`note-${seq}`).getBoundingClientRect().top)"
    before = page.evaluate(where, made)
    page.evaluate("() => render()")
    at_rest(page)
    assert abs(page.evaluate(where, made) - before) <= 1


def test_copying_a_selection_of_lines_yields_the_code_alone(page):
    page.evaluate("""() => {
      window.__copied = null;
      document.addEventListener('copy', (event) => {
        window.__copied = event.clipboardData.getData('text/plain');
      });
    }""")
    wanted = page.evaluate("""() => {
      const card = [...document.querySelectorAll('section.file')].find((node) => node.textContent.includes('deep.py'));
      const rows = [...card.querySelectorAll('.body tr[data-line]')];
      const range = document.createRange();
      range.setStart(rows[0].querySelector('td.code'), 0);
      const last = rows[rows.length - 1].querySelector('td.code');
      range.setEnd(last, last.childNodes.length);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      document.execCommand('copy');
      return rows.map((row) => row.querySelector('td.code').textContent);
    }""")
    copied = page.evaluate("() => window.__copied")
    # The code of the selected lines, and nothing the diff put beside it: no line numbers, no markers.
    assert copied == "\n".join(wanted)
    assert not any(line.strip().startswith(("+", "-")) and line.strip() in "+-" for line in copied.split("\n"))
    # Indentation is what makes pasted code usable, so it survives.
    assert any(line.startswith("    ") for line in copied.split("\n"))
    page.evaluate("() => window.getSelection().removeAllRanges()")


def test_copying_a_single_line_yields_the_code_alone(page):
    page.evaluate("""() => {
      window.__copied = null;
      document.addEventListener('copy', (event) => {
        window.__copied = event.clipboardData.getData('text/plain');
      });
    }""")
    wanted = page.evaluate("""() => {
      const row = document.querySelectorAll('section.file .body tr[data-line]')[2];
      const range = document.createRange();
      range.selectNode(row);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      document.execCommand('copy');
      return row.querySelector('td.code').textContent;
    }""")
    # One line is the common case, and it carries the numbers just as a span of rows does.
    assert page.evaluate("() => window.__copied") == wanted
    page.evaluate("() => window.getSelection().removeAllRanges()")


def test_copying_lines_in_the_semantic_view_yields_one_version(page):
    # The view is a choice that outlives a reload, so it is turned on only where it is off, and left as it was found.
    was_on = page.locator("#semantic").get_attribute("aria-pressed") == "true"
    if not was_on:
        flip(page, "semantic")
    page.wait_for_function("() => aligned.files !== null")
    page.evaluate("""() => {
      window.__copied = null;
      document.addEventListener('copy', (event) => {
        window.__copied = event.clipboardData.getData('text/plain');
      });
    }""")
    copy_rows = """([path, column]) => {
      const card = document.querySelector(`section.file[data-path="${path}"]`);
      card.scrollIntoView();
      const rows = [...card.querySelectorAll('table.aligned tbody tr')].filter((row) => row.querySelector('td.code'));
      const range = document.createRange();
      range.setStart(rows[0].querySelectorAll('td.code')[column], 0);
      const last = rows[rows.length - 1].querySelectorAll('td.code')[column];
      range.setEnd(last, last.childNodes.length);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      document.execCommand('copy');
      // The code each line shows, without the badges its statement carries beside it.
      const shown = rows
        .map((row) => row.querySelectorAll('td.code')[column])
        .filter((cell) => !cell.matches('.pad'))
        .map((cell) => {
          const code = cell.cloneNode(true);
          for (const badge of code.querySelectorAll('.sbadge')) badge.remove();
          return code.textContent;
        });
      return [window.__copied, shown.join('\\n')];
    }"""
    for path in ("added.py", "pkg/sub/deep.py"):
        page.locator(f"section.file[data-path='{path}'] table.aligned").first.wait_for()
    # A file the branch adds has nothing on its old side: what is copied is its new version line by line, with no
    # blank line between them for the side that lacks it.
    copied, shown = page.evaluate(copy_rows, ["added.py", 1])
    assert copied == shown
    assert copied.startswith('"""What it is for,\nsaid over two lines."""\n# said about the file\nname = "brand new"\n')
    # Started on either side, a copy takes that version alone.
    for column, version in ((0, "    return 1"), (1, "    return 2")):
        copied, shown = page.evaluate(copy_rows, ["pkg/sub/deep.py", column])
        assert copied == shown
        assert copied.startswith(f"def area(r):\n{version}\nthree")
    page.evaluate("() => window.getSelection().removeAllRanges()")
    if not was_on:
        flip(page, "semantic")


def test_text_found_in_the_semantic_view_is_marked_on_its_line_and_side(page):
    was_on = page.locator("#semantic").get_attribute("aria-pressed") == "true"
    if not was_on:
        flip(page, "semantic")
    page.wait_for_function("() => aligned.files !== null")
    page.keyboard.press("Control+f")
    page.wait_for_selector("#find:not([hidden])")
    marked = """() => {
      const row = document.querySelector('tr.hit');
      const found = 'highlights' in CSS ? CSS.highlights.get('found-hit') : null;
      const range = found ? [...found][0] : null;
      const cell = range ? range.startContainer.parentElement.closest('td.code') : null;
      return {
        path: row.closest('section.file').dataset.path,
        old: row.dataset.oldNo || null,
        new: row.dataset.newNo || null,
        words: range ? range.toString() : null,
        side: cell ? cell.dataset.side : null,
      };
    }"""
    # A line only the new version holds, beside an empty old side: the row is that line's, and its words are marked.
    page.locator("#fq").fill("brand new")
    page.wait_for_function("() => document.getElementById('fcount').textContent === '1/1'")
    hit = page.evaluate(marked)
    assert (hit["path"], hit["new"]) == ("added.py", "4")
    assert hit["words"] in (None, "brand new") and hit["side"] in (None, "new")
    # A line the branch removed is found on the old side.
    page.locator("#fq").fill("return 1")
    page.wait_for_function("() => document.getElementById('fcount').textContent === '1/1'")
    hit = page.evaluate(marked)
    assert (hit["path"], hit["old"]) == ("pkg/sub/deep.py", "2")
    assert hit["words"] in (None, "return 1") and hit["side"] in (None, "old")
    page.locator("#fq").press("Escape")
    page.wait_for_selector("#find", state="hidden")
    if not was_on:
        flip(page, "semantic")


def test_a_letter_held_with_a_modifier_is_left_to_the_browser(page):
    page.evaluate("""() => {
      window.__taken = {};
      document.addEventListener('keydown', (event) => {
        window.__taken[event.key] = event.defaultPrevented;
      });
      // The whole of one line, since a cell holds a node per coloured run rather than one stretch of text.
      const cell = document.querySelector('section.file .body tr[data-line] td.code');
      const range = document.createRange();
      range.selectNodeContents(cell);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
    }""")
    before = page.evaluate("() => String(window.getSelection())")
    for combination in ("Meta+c", "Control+c", "Meta+r", "Meta+j", "Meta+k"):
        page.keyboard.press(combination)
    page.wait_for_function("() => 'k' in window.__taken")
    taken = page.evaluate("() => window.__taken")
    # Copy, reload and the rest belong to the browser: taking them left the shortcut doing nothing in their place.
    assert not any(taken.values()), taken
    assert page.locator("tr[data-composer='true']").count() == 0
    assert page.evaluate("() => String(window.getSelection())") == before

    # The same letters alone are still this page's own.
    page.evaluate("() => { window.__taken = {}; }")
    page.keyboard.press("c")
    page.wait_for_function("() => 'c' in window.__taken")
    assert page.evaluate("() => window.__taken.c") is True
    page.keyboard.press("Escape")
    for _ in range(page.locator("tr[data-composer='true']").count()):
        page.locator("tr[data-composer='true'] button.ghost").first.click()


def test_the_panel_marks_what_holds_something_unread(page, desk):
    lines = sample(page).locator("tr.a[data-line]")
    for index, said in ((0, "the one that gets an answer"), (1, "the one that does not")):
        line = lines.nth(index)
        line.locator("td.code").first.hover()
        line.locator("button.pin").first.click()
        submit(page, said)
    # The last of each: the desk keeps what every earlier test said, this one included when it is run again.
    written = list(reversed(desk.get("/comments")))
    answered = next(note for note in written if note["text"] == "the one that gets an answer")

    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    # Both have been read, so neither is news.
    # Only the two written here: the desk holds whatever the rest of the suite has said on this branch.
    quiet = next(note for note in written if note["text"] == "the one that does not")
    answered_row = page.locator(f"#logrows .logrow[data-seq='{answered['seq']}']")
    quiet_row = page.locator(f"#logrows .logrow[data-seq='{quiet['seq']}']")
    answered_row.wait_for()
    assert answered_row.get_attribute("data-unread") == "false"
    assert quiet_row.get_attribute("data-unread") == "false"

    desk.cli("reply", str(answered["seq"]), "answered while the reader was elsewhere").communicate(timeout=180)
    page.wait_for_selector(f"#logrows .logrow[data-seq='{answered['seq']}'][data-unread='true']")
    assert quiet_row.get_attribute("data-unread") == "false"

    # Asked for in the settings, the listing keeps only what is unread, as the diff does: a thread already read when it
    # is asked for leaves.
    page.locator("#logclose").click()
    flip(page, "onlyunread")
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    quiet_row.wait_for(state="detached")
    page.locator("#logclose").click()


def test_a_thread_taller_than_the_screen_counts_as_read_once_it_fills_it(page, desk):
    line = sample(page).locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    saying = f"answered at length, number {len(desk.get('/comments')) + 1}"
    submit(page, saying)
    made = desk.get("/comments")[-1]["seq"]
    # Four screens of answer: a thread that tall never has 40% of itself on screen at once.
    rows = page.evaluate("() => Math.ceil(window.innerHeight / 18) * 4")
    answer = "\n\n".join(f"paragraph {index} of the answer" for index in range(rows))
    desk.post("/reply", {"seq": made, "text": answer}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.wait_for_function(
        "(seq) => document.querySelector(`#note-${seq} .thread`).getBoundingClientRect().height"
        " > 2.5 * window.innerHeight",
        arg=made,
    )
    page.evaluate("(seq) => document.getElementById(`note-${seq}`).scrollIntoView({block: 'start'})", made)
    page.evaluate("() => window.scrollBy(0, window.innerHeight)")
    page.wait_for_function(
        "(seq) => heard[seq] >= Number(document.querySelector(`#note-${seq} .thread`).dataset.answers)", arg=made
    )


def test_a_thread_with_nowhere_to_go_is_read_in_the_panel(page, desk):
    # Written on a file the diff no longer holds, which is what a comment becomes once the change it stands on is
    # undone: there is no card to be taken to, and a row that answers a press with nothing reads as broken.
    branch = page.evaluate("() => data.branches[0].ref")
    made = desk.post(
        "/comments",
        {
            "comments": [
                {
                    "branch": branch,
                    "path": "gone/undone.py",
                    "line": 3,
                    "side": "new",
                    # Carrying a suggestion wider than the panel, which is what a review bot proposes.
                    "text": f"written on a change that has gone\n\n```suggestion\nwide = 1  # {'x' * 300}\n```",
                }
            ],
            "github": False,
        },
    )
    seq = made["seqs"][0]
    desk.cli("reply", str(seq), "and answered afterwards").communicate(timeout=180)
    # Resolved, which is how a thread reads once it has been dealt with, and how it is folded away to an outline.
    desk.post("/resolve", {"seq": [seq], "resolved": True})
    page.wait_for_function(f"() => ((mine().find((note) => note.seq === {seq}) || {{}}).replies || []).length === 1")

    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    row = page.locator(f"#logrows .logrow[data-seq='{seq}']")
    # Hovered, a resolved row is lit at its border in its own green, which is how it reads: the accent would read as
    # another state on a green ground.
    row.hover()
    assert row.evaluate("(row) => getComputedStyle(row).borderTopColor") == colour(page, "--add-ink")
    row.click()
    # The thread opens where it is, so what was said in it can still be read.
    thread = page.locator(".logthread")
    thread.wait_for()
    assert "and answered afterwards" in thread.inner_text()
    # Held to the width of the panel whatever the suggestion carries, which scrolls in its own box: the box to answer
    # in and the presses under it stay within reach.
    reach = page.evaluate(
        """() => {
          const holder = document.querySelector('.logthread');
          const edge = holder.getBoundingClientRect().right;
          const boxes = [...holder.querySelectorAll('.thread .actions textarea, .thread .actions button')];
          const past = boxes.filter((box) => box.getBoundingClientRect().right > edge + 0.5);
          return { boxes: boxes.length, past: past.length, spill: holder.scrollWidth - holder.clientWidth };
        }"""
    )
    assert reach["boxes"] > 0
    assert reach["past"] == 0
    assert reach["spill"] <= 0
    # The remark takes the width of the thread, its controls on a row of their own above it: beside them, in a panel
    # this narrow, it was left a column a few words wide.
    room = page.evaluate(
        """() => {
          const head = document.querySelector('.logthread .thread > .line:first-child');
          const words = head.querySelector(':scope > .said').getBoundingClientRect();
          const tools = head.querySelector(':scope > .tools').getBoundingClientRect();
          return { share: words.width / head.getBoundingClientRect().width, above: tools.bottom <= words.top + 1 };
        }"""
    )
    assert room["share"] > 0.99
    assert room["above"]
    # And read once it is shown, which is what the press on its row was for.
    page.wait_for_function(f"() => (JSON.parse(localStorage.getItem('diffdesk.heard') || '{{}}'))[{seq}] === 1")

    # Hidden with the resolved threads of the diff, it is still shown here: the press on its row asked to read it.
    flip(page, "hideclosed")
    page.wait_for_selector("body.hide-closed")
    assert page.locator(".logthread").get_by_text("and answered afterwards").is_visible()
    flip(page, "hideclosed")
    page.wait_for_function("() => !document.body.classList.contains('hide-closed')")

    # Answered from where it is read: the reply stands in the thread at once and the box is emptied, so nothing
    # invites a second press. Asked of the answer itself rather than of the poll, which redraws the panel later.
    thread.locator("textarea").first.fill("answered from the panel")
    thread.locator("button.ghost").filter(has_text="Reply").click()
    page.wait_for_function(
        "() => document.querySelector('.logthread')?.innerText.includes('answered from the panel')", timeout=3000
    )
    assert thread.locator("textarea").first.input_value() == ""

    # Folded away, as a thread reads once it has been dealt with, and opened again: what it holds is what the reader
    # pressed it for, so it is shown whole rather than as the outline it was folded to.
    thread.locator("button.tiny", has_text="fold").click()
    row.click()
    row.click()
    assert page.locator(".logthread").get_by_text("and answered afterwards").is_visible()

    # Listed thread by thread, where a thread opened in the panel stands among the rows rather than inside a batch of
    # its own, and with more rows than the panel can hold, which is what a review looks like by the end of one.
    filling = desk.post(
        "/comments",
        [
            {"branch": branch, "path": "added.py", "line": 1, "side": "new", "text": f"one of many, {index}"}
            for index in range(24)
        ],
    )["seqs"]
    page.locator("#logsort").select_option("thread")
    page.wait_for_function("() => document.querySelectorAll('#logrows .logrow').length > 20")
    # Shown at the height of what it holds: a scrolling list is free to shrink what it holds, and a thread shrunk to
    # its border reads as a press that did nothing.
    stood = page.evaluate(
        """() => {
          const holder = document.querySelector('.logthread');
          const said = holder.querySelector('.thread');
          return { holder: holder.getBoundingClientRect().height, said: said.getBoundingClientRect().height };
        }"""
    )
    assert stood["said"] > 0
    assert stood["holder"] >= stood["said"]
    for gone in filling:
        desk.post("/drop", {"seq": gone})
    page.locator("#logsort").select_option("batch")
    # Pressed once the page has let go of every dropped row: the poll removes them as it hears of them, and a row
    # moving under the press lands it on another one.
    page.wait_for_function(
        "(gone) => !gone.some((seq) => document.querySelector(`#logrows .logrow[data-seq='${seq}']`))", arg=filling
    )

    row.click()
    assert page.locator(".logthread").count() == 0
    desk.post("/drop", {"seq": seq})
    page.locator("#logclose").click()


def test_a_file_can_be_commented_on_as_a_whole(page, desk):
    card = sample(page)
    path = card.locator(".path").first.inner_text()
    before = len(desk.get("/comments"))
    card.locator(".filehead button[data-tip='Comment on this file']").click()
    page.locator(".filenote.writing textarea").fill("this file wants splitting in two")
    page.locator(".filenote.writing button.solid.direct").click()
    page.wait_for_function("() => document.querySelectorAll('.filenote.writing').length === 0")
    until(lambda: len(desk.get("/comments")) == before + 1)
    note = desk.get("/comments")[-1]
    # Tied to the file and to no line of it, which is what makes it a remark about the file.
    assert note["path"] == path
    assert note["side"] == "file"
    assert note["line"] == 0
    assert note["text"] == "this file wants splitting in two"

    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    again = sample(page)
    # Shown under the file's own header, where it was written, rather than against a line it does not have. Named by
    # the comment it is, since a file may carry remarks written before this one.
    thread = again.locator(f'.filenote[data-seq="{note["seq"]}"] .thread').first
    assert "this file wants splitting in two" in thread.inner_text()
    assert "the file" in thread.locator(".who").first.inner_text()
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    assert "the file" in page.locator("#logrows .logrow").filter(has_text="wants splitting").first.inner_text()
    page.locator("#logclose").click()


def test_a_review_keeps_its_comments_and_ticks_however_it_is_opened(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    knows = [
        {"match": "repos/someone/somewhere --jq", "out": "someone/somewhere"},
        {
            "match": "pr list",
            "out": json.dumps([{"number": 21, "url": "u", "title": "the same work", "headRefName": branch}]),
        },
        {
            "match": "pr view",
            "out": json.dumps(
                {"number": 21, "url": "u", "title": "the same work", "headRefName": branch, "baseRefName": "main"}
            ),
        },
    ]
    desk.github_answers(rules=knows)
    gen_diff_data.run(desk.repo, "remote", "add", "origin", "https://github.com/someone/somewhere.git")
    try:
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})["ok"]
        until(lambda: (desk.get("/data")["branches"][0]["pr"] or {}).get("number") == 21)
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        # A comment and a tick, made while the review is open on its branch. The remark comes first: ticking folds the
        # file away, and a folded file has no lines to reach.
        card = sample(page)
        name = card.locator(".path").first.inner_text()
        line = card.locator("tr.a[data-line]").first
        line.locator("td.code").first.hover()
        line.locator("button.pin").first.click()
        submit(page, "said on the branch")
        card.locator("input[type=checkbox]").check()
        page.wait_for_selector("section.file[data-path='sample.py'][data-done='true']")

        # The same review, opened from the head fetched by number instead of from the branch.
        gen_diff_data.run(desk.repo, "update-ref", "refs/diffdesk/pull/21", branch)
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": ["#21"]})["ok"]
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        again = page.locator("section.file").filter(has=page.locator(f"text={name}")).first
        # Same work, so the same history: the file is still ticked, and the remark is still there under it.
        assert again.get_attribute("data-done") == "true"
        assert again.get_attribute("data-open") == "false"
        again.locator("button.grow").click()
        again.locator(".body").first.wait_for()
        assert "said on the branch" in again.inner_text()
        # The log is what this review holds, so finding the remark there is the history being attributed to it.
        page.locator("#logopen").click()
        page.wait_for_selector("#log[data-open='true']")
        assert page.locator("#logrows .logrow").filter(has_text="said on the branch").count() >= 1
        page.locator("#logclose").click()

        # GitHub stops answering, which is also what a merged pull request leaves behind: the listing no longer names
        # one for this ref. The desk holds on to the number it was told, so the same work is still the same review. A
        # tick left under the branch name meanwhile - by an agent that ran before the pull request was known - is older
        # news than the review's own, so the file still reads as read, and ticking it settles it under one name.
        desk.post("/reviewed", {"marks": {f"{branch} {name}": "0000stale0000"}})
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})["ok"]
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        unanswered = page.locator("section.file").filter(has=page.locator(f"text={name}")).first
        assert unanswered.get_attribute("data-done") == "true"
        unanswered.locator("input[type=checkbox]").uncheck()
        page.wait_for_selector(f"section.file[data-path='{name}'][data-done='false']")
        unanswered.locator("input[type=checkbox]").check()
        page.wait_for_selector(f"section.file[data-path='{name}'][data-done='true']")
        # Waited for, as the desk hears of a tick after the page draws it.
        until(lambda: [held for held in desk.get("/reviewed")["marks"] if held.endswith(name)] == [f"#21 {name}"])
    finally:
        gen_diff_data.run(desk.repo, "update-ref", "-d", "refs/diffdesk/pull/21")
        gen_diff_data.run(desk.repo, "remote", "remove", "origin")
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})


def test_the_log_reaches_a_comment_and_leaves_what_is_settled_out(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    # Worded uniquely: each engine runs against the same desk, and a shared wording would find the other's row.
    saying = f"worth reaching, number {len(desk.get('/comments')) + 1}"
    submit(page, saying)
    made = desk.get("/comments")[-1]["seq"]

    # A file folded away still holds its comment, and the panel goes to it.
    card.locator("input[type=checkbox]").check()
    page.wait_for_selector("section.file[data-path='sample.py'][data-done='true']")
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    page.locator("#logrows .logrow").filter(has_text=saying).first.click()
    # The aim takes a frame or two to be taken, so the arrival is waited for rather than guessed at.
    page.wait_for_function(
        """(seq) => {
          const thread = document.getElementById(`note-${seq}`);
          if (!thread) return false;
          const box = thread.getBoundingClientRect();
          const covered = document.querySelector("header").getBoundingClientRect().bottom;
          return box.top >= covered && box.bottom < window.innerHeight;
        }""",
        arg=made,
        timeout=8000,
    )
    reached = page.evaluate(
        """(seq) => {
          const thread = document.getElementById(`note-${seq}`);
          if (!thread) return null;
          const box = thread.getBoundingClientRect();
          const covered = document.querySelector("header").getBoundingClientRect().bottom;
          return {
            open: thread.closest('section.file').dataset.open,
            panelShut: document.getElementById('log').dataset.open,
            inView: box.top >= covered && box.bottom < window.innerHeight,
          };
        }""",
        made,
    )
    assert reached is not None
    assert reached["open"] == "true"
    assert reached["panelShut"] == "false"
    assert reached["inView"]
    card.locator("input[type=checkbox]").uncheck()

    # Gone to and scrolled away from at once with the wheel, the page is the reader's: what puts the thread under them
    # stops rather than pulling them back to it.
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    page.locator("#logrows .logrow").filter(has_text=saying).first.click()
    # Over the diff, which the wheel scrolls, rather than over a box that scrolls on its own.
    page.mouse.move(page.viewport_size["width"] / 2, page.viewport_size["height"] / 2)
    page.mouse.wheel(0, 2000)
    at_rest(page)
    page.wait_for_timeout(500)
    off = """(seq) => {
      const box = document.getElementById(`note-${seq}`).getBoundingClientRect();
      const covered = document.querySelector('header').getBoundingClientRect().bottom;
      return box.bottom <= covered || box.top >= window.innerHeight;
    }"""
    assert page.evaluate(off, made)

    # Settled here, it stays listed, as it stays in the diff.
    desk.post("/resolve", {"seq": [made]}, agent=AGENT)
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    page.locator("#logrows .logrow").filter(has_text=saying).first.click()
    page.locator(f"#note-{made}").wait_for(state="visible")
    # Gone to in order to be read: a settled thread the reader has been shown is folded away to its outline, and
    # arriving at it shows every word instead of folding it back under them.
    assert page.locator(f"#note-{made} .thread.folded").count() == 0
    # The page redraws itself every few seconds, and what the reader was brought to has to survive that: a reveal held
    # on the row alone goes with the row.
    page.evaluate("() => render()")
    page.locator(f"#note-{made}").wait_for(state="visible")
    assert page.locator(f"#note-{made} .thread.folded").count() == 0

    # Settled threads pile up as a review goes on, so they can be taken out of the diff and the listing altogether.
    flip(page, "hideclosed")
    page.locator(f"#note-{made}").wait_for(state="hidden")
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    assert page.locator("#logrows .logrow").filter(has_text=saying).count() == 0
    page.locator("#logclose").click()


def test_a_resolved_thread_with_news_stays_until_read_and_scrolled_past(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    saying = f"settled, then answered, number {len(desk.get('/comments')) + 1}"
    made = desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": saying}]
    )["seq"]
    desk.post("/resolve", {"seq": [made]}, agent=AGENT)
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made} .thread")
    thread = page.locator(f"#note-{made}")
    # The thread as the page holds it now: drawn again once the comments are read, the one first drawn is gone.
    shown = "(seq) => document.getElementById(`note-${seq}`).scrollIntoView({ block: 'center' })"
    page.evaluate(shown, made)
    heard = f"(answers) => (JSON.parse(localStorage.getItem('diffdesk.heard') || '{{}}'))[{made}] === answers"
    page.wait_for_function(heard, arg=0)
    try:
        # Read, it is hidden with the other resolved threads.
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        flip(page, "hideclosed")
        thread.wait_for(state="hidden")

        # Answered since, out of the reader's sight, it is news again: it is back in the diff until it has been read and
        # scrolled past, and in the listing until it has been read.
        page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        assert page.evaluate(
            "(seq) => document.getElementById(`note-${seq}`).getBoundingClientRect().bottom < 0"
            " || !document.getElementById(`note-${seq}`).getClientRects().length",
            made,
        )
        desk.post("/reply", {"seq": made, "text": "news on a settled thread"}, agent=AGENT)
        page.evaluate("() => tick()")
        thread.wait_for(state="visible")
        page.locator("#logopen").click()
        page.wait_for_selector("#log[data-open='true']")
        assert page.locator("#logrows .logrow").filter(has_text=saying).count() == 1
        page.locator("#logclose").click()
        page.evaluate(shown, made)
        page.wait_for_function(heard, arg=1)
        assert thread.is_visible()
        # Read, it leaves the listing at once, while the diff keeps it under the reader until it is scrolled past.
        page.locator("#logopen").click()
        page.wait_for_selector("#log[data-open='true']")
        assert page.locator("#logrows .logrow").filter(has_text=saying).count() == 0
        page.locator("#logclose").click()

        # Scrolled past, and drawn again the moment it is left, as the poll draws the page for news, it goes, and leaves
        # the reader where they were. The poll draws in a task of its own, after the reader's scroll has been heard. The
        # place is the line under the bar as the reader left it, found again by what it is once the page is rebuilt.
        anchored = page.evaluate(
            """async (seq) => {
              window.scrollBy(0, document.getElementById(`note-${seq}`).getBoundingClientRect().bottom + 200);
              await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
              const covered = document.querySelector('header').getBoundingClientRect().bottom;
              window.heldKey = lineKey(diffAt(covered + 1));
              const top = document.querySelector(window.heldKey).getBoundingClientRect().top;
              render();
              return top;
            }""",
            made,
        )
        thread.wait_for(state="hidden")
        held = "() => document.querySelector(window.heldKey).getBoundingClientRect().top"
        assert abs(page.evaluate(held) - anchored) < 1
    finally:
        desk.post("/drop", {"seq": made})


def test_the_log_says_where_every_comment_stands(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    desk.post(
        "/comments",
        {
            "comments": [
                {"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "for a PR"}
            ],
            "github": True,
        },
    )
    desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "local"}]
    )
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    marks = set(page.locator("#logrows .mark").all_inner_texts())
    assert "waiting for GitHub" in marks
    assert "local only" in marks
    # What is owed is offered for sending, rather than being discoverable only in a log file.
    assert page.locator("#logretry").is_enabled()
    # Said by the dot and by what the button holds, since the label itself never changes width.
    assert page.locator("#logdot").get_attribute("data-on") == "true"
    said = page.locator("#logopen").get_attribute("data-tip")
    assert "waiting for GitHub" in said
    # A native tooltip carries no markup, so the count reads as a number rather than as tags around one.
    assert re.match(r"\d+ comments?, \d+ resolved\b", said)
    assert "<" not in said
    # A long report in the footer wraps in its own span, so every label beside it stays on one line.
    page.evaluate(
        """() => {
          document.getElementById("logresult").textContent =
            "Brought back 0 reply(ies), took 1 comment(s) in, closed 0 here, and left every other thread as it stood";
        }"""
    )
    one_line = page.locator("#logclose").bounding_box()["height"]
    for name in ("logretry", "logbind", "logsend", "logsync"):
        assert page.locator(f"#{name}").bounding_box()["height"] == one_line
    page.locator("#logclose").click()


def test_a_comment_follows_the_line_it_was_written_against(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    was = int(line.get_attribute("data-line"))
    code = line.locator("td.code").first.inner_text()
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    submit(page, "about this very line")
    note = desk.get("/comments")[-1]
    # The line it was written against is remembered, which is what lets it be found again.
    assert note["anchor"] == code
    assert note["line"] == was

    # The diff moves under it: the same code now sits further down, and something else holds the old line number.
    page.evaluate(
        """([path, code, was]) => {
          const file = view().files.find((entry) => entry.path === path);
          const at = file.lines.findIndex((row) => row[3] === code);
          file.lines.splice(at, 0, ['c', 0, was, 'something inserted above'], ['c', 0, was + 1, 'and another']);
          for (let i = at + 2; i < file.lines.length; i += 1) {
            if (file.lines[i][0] !== 'h' && file.lines[i][2]) file.lines[i][2] += 2;
          }
          render();
        }""",
        [card.locator(".path").first.inner_text(), code, was],
    )
    # Waited for: a file's lines are built again a frame after the redraw, once the page sees them in reach.
    shown = page.wait_for_function(
        """() => {
          const threads = [...document.querySelectorAll('.thread')];
          const thread = threads.find((node) => node.textContent.includes('about this very line'));
          if (!thread) return null;
          // Other comments may sit between: the line this one hangs under is the nearest row above that holds code.
          let row = thread.closest('tr').previousElementSibling;
          while (row && !row.querySelector('td.code')) row = row.previousElementSibling;
          if (!row) return null;
          const marks = [...thread.querySelectorAll('.mark')].map((mark) => mark.textContent);
          return {above: row.querySelector('td.code').textContent, marks};
        }"""
    ).json_value()
    # It hangs under the code it was written about, wherever that ended up, and is not taken for one left behind.
    assert shown["above"] == code
    assert not any(mark == "code moved on" for mark in shown["marks"])


def test_a_comment_whose_line_left_the_diff_is_kept_and_marked(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    gone = desk.post(
        "/comments",
        [{"branch": branch, "path": "sample.py", "line": 9999, "side": "new", "text": "anchored to a vanished line"}],
    )["seqs"][0]
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    page.wait_for_function("() => document.querySelectorAll('.thread.stale').length > 0")
    stale = page.locator(f"#note-{gone} .thread.stale")
    # Kept with its file and marked, never dropped from the page and never resolved on its behalf.
    assert "anchored to a vanished line" in stale.inner_text()
    assert stale.locator(".mark.outdated").first.inner_text() == "code moved on"
    kept = next(row for row in desk.get("/comments") if row["line"] == 9999)
    assert kept["state"] == "open"

    # A comment written against a line the diff still numbers, whose text has since gone, is left behind just the same:
    # the number alone cannot tell, and unmarked it would read as a remark about whatever took that place.
    held = page.evaluate(
        "() => {"
        "  const file = data.branches[0].files.find((entry) => entry.path === 'sample.py');"
        "  const row = file.lines.find((entry) => entry[0] === 'c');"
        "  return {line: row[2], text: row[3]};"
        "}"
    )
    made = desk.post(
        "/comments",
        [
            {
                "branch": branch,
                "path": "sample.py",
                "line": held["line"],
                "side": "new",
                "text": "written against a line since rewritten",
                "anchor": "a line this diff never held",
            }
        ],
    )["seqs"][0]
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    lost = page.locator(f"#note-{made}")
    assert lost.locator(".mark.outdated").first.inner_text() == "code moved on"
    # Once, not twice: its recorded line still exists, and it used to be drawn there as well as where it now hangs.
    assert page.locator(f"#note-{made}").count() == 1
    # Left where it was written rather than packed at the foot of the file, so it keeps the place it was about.
    placed = page.evaluate(
        "(seq) => {"
        "  const note = document.getElementById(`note-${seq}`);"
        "  const rows = [...note.closest('tbody').querySelectorAll('tr')];"
        "  let above = note.previousElementSibling;"
        "  while (above && !above.dataset.line) above = above.previousElementSibling;"
        "  return {isLast: rows[rows.length - 1] === note, above: above && above.dataset.line};"
        "}",
        made,
    )
    assert placed == {"isLast": False, "above": str(held["line"])}

    # Written with the lines around it, a comment whose own lines have changed hangs where they were, right above the
    # first line that followed it and still reads the same, wherever the numbering has since put that line.
    pair = page.evaluate(
        "() => {"
        "  const file = data.branches[0].files.find((entry) => entry.path === 'sample.py');"
        "  const rows = file.lines.filter((entry) => entry[0] !== 'h' && entry[0] !== 'd');"
        "  const at = rows.findIndex((row, i) => i > 0 && rows[i - 1][2] === row[2] - 1);"
        "  return {before: rows[at - 1][2], following: rows[at][3]};"
        "}"
    )
    moved = desk.post(
        "/comments",
        [
            {
                "branch": branch,
                "path": "sample.py",
                "line": pair["before"] + 40,
                "side": "new",
                "text": "written on lines since rewritten, with their neighbours",
                "anchor": "a line this diff never held",
                "around": {"above": [], "below": [pair["following"]]},
            }
        ],
    )["seqs"][0]
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{moved}")
    hung = page.evaluate(
        "(seq) => {"
        "  let above = document.getElementById(`note-${seq}`).previousElementSibling;"
        "  while (above && !above.dataset.line) above = above.previousElementSibling;"
        "  return above && above.dataset.line;"
        "}",
        moved,
    )
    assert hung == str(pair["before"])
    # And a comment written from the page carries its neighbours with it.
    line = sample(page).locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    submit(page, "carried with its neighbours")
    carried = desk.get("/comments")[-1]
    assert carried["around"]["below"] and carried["around"]["above"]


def test_a_release_the_page_never_sees_does_not_leave_it_dragging(page):
    line = rows(page).nth(2)
    # The comments earlier tests left can push the line near the foot of the view, and a press dragged out of the window
    # reaches Firefox as a motion with no button held, which ends the drag before the test looks.
    line.evaluate("node => node.scrollIntoView({block: 'center'})")
    settle(page)
    line.locator("td.code").first.hover()
    box = line.locator("button.pin").first.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + 60)
    assert page.locator("body.dragging").count() == 1
    # A release outside the window is never delivered; the next motion with no button held has to end the drag, or
    # every later hover keeps extending a range nobody is holding.
    page.evaluate("""() => document.dispatchEvent(
      new PointerEvent('pointermove', {clientX: 40, clientY: 40, buttons: 0, bubbles: true})
    )""")
    assert page.locator("body.dragging").count() == 0
    page.mouse.up()


def test_dragging_across_the_code_selects_the_code(page):
    lines = sample(page).locator("tr[data-line]")
    lines.nth(2).evaluate("node => node.scrollIntoView({block: 'center'})")
    settle(page)
    one = lines.nth(2).locator("td.code").first.bounding_box()
    four = lines.nth(5).locator("td.code").first.bounding_box()
    page.mouse.move(one["x"] + 20, one["y"] + one["height"] / 2)
    page.mouse.down()
    for step in range(1, 11):
        page.mouse.move(one["x"] + 20 + step * 8, one["y"] + (four["y"] - one["y"]) * step / 10)
        page.wait_for_timeout(10)
    page.mouse.up()
    # Dragging over code is how code is copied, so it selects text and starts no range and no comment box.
    assert page.evaluate("() => String(window.getSelection()).length") > 10
    assert page.locator("tr.sel").count() == 0
    assert page.locator("tr[data-composer='true']").count() == 0


def test_a_gap_can_be_filled_and_leaves_no_bare_delimiter(page):
    card = page.locator("section.file").filter(has=page.locator("text=sample.py")).first
    before = card.locator("tr.c").count()
    gap = card.locator("button.expand").first
    assert "+" in gap.inner_text() or "all" in gap.inner_text()
    # The lines a gap holds are fetched, so the answer arriving is what says the click is done with.
    with page.expect_response(lambda answer: "/lines" in answer.url):
        gap.click()
    settle(page)
    assert card.locator("tr.c").count() > before
    # A line brought in is the file's own, numbered identically on both sides, which is what makes it commentable.
    brought = page.evaluate("""() => {
      const cards = [...document.querySelectorAll('section.file')];
      const card = cards.find((node) => node.textContent.includes('sample.py'));
      const row = card.querySelector('tr.c[data-line]');
      return {
        side: row.dataset.side,
        numbers: [...row.querySelectorAll('td.ln')].map((cell) => cell.textContent),
        text: row.querySelector('td.code').textContent,
      };
    }""")
    assert brought["side"] == "new"
    assert brought["numbers"] == [brought["numbers"][0]] * 2
    assert brought["text"] == f"line {brought['numbers'][0]}"
    bare = page.evaluate(
        """() => [...document.querySelectorAll('tr.h')].filter((row) => !row.querySelector('button')).length"""
    )
    assert bare == 0


def test_expanding_every_gap_reaches_the_whole_file(page):
    card = page.locator("section.file").filter(has=page.locator("text=sample.py")).first
    for _ in range(12):
        buttons = card.locator("button.expand")
        if not buttons.count():
            break
        # Waited on the answer rather than on the rows, since the last press of all fills nothing: it is the one that
        # learns where the file ends, and what it has to show for itself is the offer going away.
        with page.expect_response(lambda answer: "/lines" in answer.url):
            buttons.first.click()
        settle(page)
    shown = page.evaluate("""() => {
      const cards = [...document.querySelectorAll('section.file')];
      const card = cards.find((node) => node.textContent.includes('sample.py'));
      const seen = new Set();
      for (const row of card.querySelectorAll('tr[data-side="new"]')) seen.add(Number(row.dataset.line));
      return {lines: seen.size, first: Math.min(...seen), last: Math.max(...seen)};
    }""")
    assert shown["first"] == 1
    assert shown["lines"] >= SECOND_EDIT
    # Nothing below the last line, so nothing is offered: a button that answers with nothing reads as a dead one.
    assert card.locator("button.expand").count() == 0

    # One click asks for the same thing the walk above spelled out gap by gap, so the file reads whole either way.
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    again = page.locator("section.file").filter(has=page.locator("text=sample.py")).first
    again.locator(".filehead button[data-tip='Show every line of this file']").click()
    page.wait_for_function(
        """(wanted) => {
          const cards = [...document.querySelectorAll('section.file')];
          const card = cards.find((node) => node.textContent.includes('sample.py'));
          return card.querySelectorAll('tr[data-side="new"]').length >= wanted;
        }""",
        arg=shown["lines"],
    )


def test_a_branch_with_a_pull_request_says_which_and_opens_it(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    knows = [
        {"match": "repos/someone/somewhere --jq", "out": "someone/somewhere"},
        {
            "match": "pr list",
            "out": json.dumps(
                [
                    {
                        "number": 7,
                        "url": "https://github.com/someone/somewhere/pull/7",
                        "title": "A tidy change",
                        "headRefName": branch,
                    }
                ]
            ),
        },
    ]
    desk.github_answers(rules=knows)
    gen_diff_data.run(desk.repo, "remote", "add", "origin", "https://github.com/someone/somewhere.git")
    # A second review beside it, with a remark of its own, so what the comments panel shows can be told apart.
    gen_diff_data.run(desk.repo, "branch", "other", branch)
    desk.post(
        "/comments",
        [
            {
                "branch": "other",
                "path": "sample.py",
                "line": FIRST_EDIT,
                "side": "new",
                "text": "said on the other branch",
            }
        ],
    )
    try:
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch, "other"]})["ok"]
        until(lambda: (desk.get("/data")["branches"][0]["pr"] or {}).get("number") == 7)
        page.reload(wait_until="load")
        page.wait_for_selector(".tab")
        tab = page.locator(".tab").first
        # Hovering says what the pull request is; the mark shows that the chosen tab now leads to it.
        assert "A tidy change" in tab.get_attribute("data-tip")
        assert "https://github.com/someone/somewhere/pull/7" in tab.get_attribute("data-tip")
        assert tab.get_attribute("aria-selected") == "true"
        assert tab.locator(".away").count() == 1

        # What the page asks the browser to open, rather than following it: a test must reach no further than itself.
        page.evaluate("""() => {
          window.__opened = [];
          window.open = (url) => {
            window.__opened.push(url);
            return null;
          };
        }""")
        tab.click()
        assert page.evaluate("() => window.__opened") == ["https://github.com/someone/somewhere/pull/7"]

        # The comments panel reads the review being shown, and follows the tab the moment it is chosen.
        page.locator("#logopen").click()
        page.wait_for_selector("#log[data-open='true']")
        assert page.locator("#logrows .logrow").filter(has_text="said on the other branch").count() == 0
        page.locator(".tab").nth(1).click()
        rows = page.locator("#logrows .logrow").all_inner_texts()
        assert rows and all("said on the other branch" in row for row in rows)
        page.locator("#logclose").click()
    finally:
        gen_diff_data.run(desk.repo, "remote", "remove", "origin")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})
        gen_diff_data.run(desk.repo, "branch", "-D", "other")
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})


def test_a_branch_is_read_against_a_base_of_its_own_chosen_in_the_source_panel(page, desk, tmp_path):
    branch = desk.get("/data")["branches"][0]["ref"]
    gen_diff_data.run(desk.repo, "branch", "upper", branch)
    gen_diff_data.run(desk.repo, "worktree", "add", "-q", str(tmp_path / "upper"), "upper")
    try:
        (tmp_path / "upper" / "stacked.py").write_text("on top\n")
        gen_diff_data.run(tmp_path / "upper", "add", "-A")
        gen_diff_data.run(tmp_path / "upper", "commit", "-q", "-m", "stack a file")
        page.locator("#sourceopen").click()
        page.wait_for_selector("#srcrefs label")
        upper = page.locator("#srcrefs label").filter(has=page.locator("input[value='upper']"))
        # Choosing a base picks the branch as well, and the branch is sent written against it.
        upper.locator("select").select_option(branch)
        assert upper.locator("input").is_checked()
        with page.expect_request(lambda asked: asked.url.endswith("/scan")) as asked:
            page.locator("#srcscan").click()
        assert sorted(asked.value.post_data_json["refs"]) == sorted([branch, f"{branch}..upper"])
        until(lambda: [entry.get("baseRef") for entry in desk.get("/data")["branches"]] == ["main", branch])
        assert [entry["path"] for entry in desk.get("/data")["branches"][1]["files"]] == ["stacked.py"]

        # The tab says what the branch is read against when hovered, and the panel opens on the base chosen.
        page.reload(wait_until="load")
        page.wait_for_selector(".tab")
        assert "against" not in (page.locator(".tab").nth(0).get_attribute("data-tip") or "")
        assert f"against {branch}" in page.locator(".tab").nth(1).get_attribute("data-tip")
        # A branch read against the tab before it continues a stack, drawn as one chain.
        assert page.locator("#tabs .tabsep").count() == 1
        page.locator("#sourceopen").click()
        page.wait_for_selector("#srcrefs label")
        assert upper.locator("select").input_value() == branch
        with page.expect_request(lambda asked: asked.url.endswith("/scan")) as asked:
            page.locator("#srcscan").click()
        assert sorted(asked.value.post_data_json["refs"]) == sorted([branch, f"{branch}..upper"])

        # A branch served that is not a local one, such as a fork's, is listed all the same, on the base it is read
        # against.
        gen_diff_data.run(desk.repo, "update-ref", "refs/remotes/fork/upper", "upper")
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch, f"{branch}..fork/upper"]})[
            "ok"
        ]
        page.reload(wait_until="load")
        page.locator("#sourceopen").click()
        page.wait_for_selector("#srcrefs label")
        forked = page.locator("#srcrefs label").filter(has=page.locator("input[value='fork/upper']"))
        assert forked.locator("input").is_checked()
        assert forked.locator("select").input_value() == branch

        # A branch read against one it does not build on is marked, and says what it shows instead.
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [f"upper..{branch}"]})["ok"]
        page.reload(wait_until="load")
        page.wait_for_selector(".tab .aside")
        assert "not on upper" in page.locator(".tab").first.get_attribute("data-tip")
    finally:
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})
        gen_diff_data.run(desk.repo, "worktree", "remove", "--force", str(tmp_path / "upper"))
        gen_diff_data.run(desk.repo, "branch", "-D", "upper")
        gen_diff_data.run(desk.repo, "update-ref", "-d", "refs/remotes/fork/upper")


def test_the_source_panel_stands_clear_of_the_diff(page):
    page.locator("#sourceopen").click()
    page.wait_for_selector("#srcrefs label")
    standing = page.evaluate("""() => {
      const panel = document.getElementById('source');
      const box = panel.getBoundingClientRect();
      const middle = document.elementFromPoint(Math.round(box.left + box.width / 2), Math.round(box.top + 40));
      return {
        visible: panel.offsetParent !== null || getComputedStyle(panel).position === 'fixed',
        clipped: box.height < 40 || box.width < 40,
        onTop: Boolean(middle && middle.closest('#source')),
        belowBar: Math.round(box.top) >= Math.round(document.querySelector('header').getBoundingClientRect().bottom),
      };
    }""")
    # The bar scrolls sideways, so a panel hanging out of it would be clipped by that: it stands outside the bar, over
    # the diff rather than behind it.
    assert standing["visible"]
    assert not standing["clipped"]
    assert standing["onTop"]
    assert standing["belowBar"]
    page.locator("#sourceopen").click()


def test_the_source_panel_lists_what_can_be_reviewed(page):
    page.locator("#sourceopen").click()
    page.wait_for_selector("#srcrefs label")
    listed = page.locator("#srcrefs label")
    assert listed.count() >= 1
    assert "feature" in listed.first.inner_text()
    # The branch under review is already ticked, so a rescan does not silently drop it.
    assert listed.first.locator("input").is_checked()
    # Pull requests are listed only where there are any, so a plain local repository shows branches alone.
    assert page.locator("#srcpulls label").count() == 0
    page.locator("#srcfilter").fill("nothing matches this")
    assert page.locator("#srcrefs label").count() == 1
    page.locator("#srcfilter").fill("")


def test_a_file_changed_since_it_was_reviewed_says_so_where_the_count_is(page, desk):
    card = sample(page)
    card.locator("input[type=checkbox]").check()
    page.wait_for_selector("section.file[data-path='sample.py'][data-done='true']")
    assert "reopened" not in page.locator("#ptext").inner_text().lower()

    # The same file, its diff moved on: the tick is dropped, and the count says how many were dropped rather than
    # quietly falling back to zero reviewed.
    page.evaluate("""() => {
      const file = view().files.find((entry) => entry.path.endsWith('sample.py'));
      file.digest = 'moved-on';
      render();
    }""")
    # Read case-insensitively: the label is set in capitals by the style, not by what is written into it.
    reads = page.locator("#ptext").inner_text().lower()
    assert "1 reopened" in reads
    assert page.locator("#ptext").get_attribute("data-stale") == "true"
    assert "changed since they were reviewed" in page.locator("#ptext").get_attribute("data-tip")
    # The tick is kept, so the file still shows it was read once and says the diff has moved since - and it survives the
    # next render rather than being cleared by the very act of noticing it.
    page.evaluate("() => render()")
    assert "1 reopened" in page.locator("#ptext").inner_text().lower()
    assert card.get_attribute("data-done") == "false"
    assert "changed since review" in card.inner_text().lower()
    listed = page.locator("#filelist .fileitem[data-stale='true']")
    assert listed.count() == 1
    card.locator("input[type=checkbox]").uncheck()


def test_text_is_found_across_the_whole_diff_folded_files_included(page):
    # In the dark, where a bar drawn on the page's own surface is one more black box among the dark ones.
    page.emulate_media(color_scheme="dark")
    # Put away and hidden: reviewed, with the reviewed files hidden, its rows are nowhere on the page.
    card = page.locator("section.file[data-path='pkg/sub/deep.py']")
    card.locator("input[type=checkbox]").check()
    page.wait_for_selector("section.file[data-path='pkg/sub/deep.py'][data-done='true']")
    flip(page, "hidedone")
    page.wait_for_selector("body.hide-done")
    assert not card.is_visible()
    try:
        page.keyboard.press("Control+f")
        page.wait_for_selector("#find:not([hidden])")
        # Found in the file put away, which is opened and shown for it, with the line brought in front of the reader.
        page.locator("#fq").fill("return 2")
        page.wait_for_function("() => document.getElementById('fcount').textContent === '1/1'")
        assert card.get_attribute("data-open") == "true"
        hit = page.locator("tr.hit")
        assert hit.count() == 1 and "return 2" in hit.inner_text()
        box = hit.bounding_box()
        assert box["y"] >= 0 and box["y"] + box["height"] <= page.viewport_size["height"]
        # Seen as found: the row is painted over its own kind, an added line here, and the words themselves where the
        # engine paints ranges. The box is the page's own, not the browser's.
        painted = page.evaluate(
            """() => {
              const cell = document.querySelector('tr.hit td.code');
              const found = 'highlights' in CSS ? CSS.highlights.get('found-hit') : null;
              const words = found ? [...found].map((range) => range.toString()) : null;
              const box = getComputedStyle(document.getElementById('fq'));
              const lum = (node) => {
                const [r, g, b] = getComputedStyle(node).backgroundColor.match(/[\\d.]+/g).map(Number);
                const lin = (v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; };
                return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
              };
              const lift = (lum(document.getElementById('find')) + 0.05) / (lum(document.body) + 0.05);
              const bar = document.getElementById('find').getBoundingClientRect();
              const gap = bar.top - document.querySelector('header').getBoundingClientRect().bottom;
              const glyph = parseFloat(getComputedStyle(document.getElementById('fnext')).fontSize);
              const active = document.activeElement.id;
              const image = getComputedStyle(cell).backgroundImage;
              return { image, words, radius: box.borderRadius, width: bar.width, lift, gap, glyph, active };
            }"""
        )
        assert painted["image"] != "none" and painted["words"] in (None, ["return 2"]) and painted["radius"] == "6px"
        # Narrow, as the browser's own find is, with the toggles inside the box and the keyboard in it; standing off
        # the dark page rather than on its surface, clear of the header, with buttons large enough to press.
        assert (
            painted["width"] < 400
            and painted["active"] == "fq"
            and painted["lift"] >= 1.2
            and painted["gap"] >= 4
            and painted["glyph"] >= 14
        )
        # Counted over every file, and stepped through with Enter, backwards with Shift held.
        page.locator("#fq").fill("rewritten")
        page.wait_for_function("() => document.getElementById('fcount').textContent === '1/9'")

        # Read in its case, as whole words, or as a pattern when asked, and a pattern that does not parse is said so.
        # Each step turns a mode with its button or its key, writes into the box, and reads the count and the box.
        counted = "(want) => document.getElementById('fcount').textContent === want"
        steps = [
            ("#fcase", "Rewritten", "0/0", "false"),
            ("#fcase", None, "1/9", "false"),
            ("#fword", "rewrit", "0/0", "false"),
            (None, "rewritten", "1/9", "false"),
            # Bounded only where it begins or ends with a word character: the space leading this one is the boundary.
            (None, " rewritten", "1/9", "false"),
            ("#fword", None, "1/9", "false"),
            ("Alt+KeyR", "re.*ten$", "1/9", "false"),
            (None, "(", "?", "true"),
            ("#fregex", None, "1/1", "false"),
            (None, "rewritten", "1/9", "false"),
        ]
        for turn, text, count, bad in steps:
            if turn and turn.startswith("#"):
                page.locator(turn).click()
            elif turn:
                page.locator("#fq").press(turn)
            if text is not None:
                page.locator("#fq").fill(text)
            page.wait_for_function(counted, arg=count)
            assert page.locator("#fq").get_attribute("data-bad") == bad
        page.locator("#fq").press("Enter")
        assert page.locator("#fcount").inner_text() == "2/9"
        page.locator("#fq").press("Shift+Enter")
        assert page.locator("#fcount").inner_text() == "1/9"
        assert page.locator("tr.hit").count() == 1
        # Closed, nothing of it is left on the page, and the letter opens it again from the page itself.
        page.locator("#fq").press("Escape")
        page.wait_for_selector("#find", state="hidden")
        assert page.locator("tr.hit").count() == 0
        keys_reach(page)
        page.keyboard.press("f")
        page.wait_for_selector("#find:not([hidden])")
        page.locator("#fq").press("Escape")
        page.wait_for_selector("#find", state="hidden")
    finally:
        flip(page, "hidedone")
        page.wait_for_function("() => !document.body.classList.contains('hide-done')")
        card.locator("input[type=checkbox]").uncheck()


def test_what_the_threads_say_is_found_when_asked(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    # Worded after the one line it hangs under, which nothing else in the review says.
    words = f"line {FIRST_EDIT} rewritten"
    said = {"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": f"{words}, and why"}
    made = desk.post("/comments", [said])["seq"]
    desk.post("/reply", {"seq": made, "text": f"{words} twice over"}, agent=AGENT)
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made} .thread")
    counted = "(want) => document.getElementById('fcount').textContent === want"
    shown = f"#note-{made} .text.hit"
    try:
        # The code alone by default, as the browser's own find reads the page.
        page.keyboard.press("Control+f")
        page.locator("#fq").fill(words)
        page.wait_for_function(counted, arg="1/1")

        # Asked, what the threads say is read too: each remark and reply a hit of its own, found right after the line
        # its thread hangs under, its words marked where they are said, in a thread the settings hide as well.
        page.locator("#settingsopen").click()
        page.locator("#authors .chip", has_text="you").click()
        page.locator("#settingsopen").click()
        page.wait_for_function(f"() => document.getElementById('note-{made}').dataset.filtered === 'true'")
        page.locator("#fthreads").click()
        page.wait_for_function(counted, arg="1/3")
        assert page.locator("tr.hit").evaluate("(row) => row.dataset.line") == str(FIRST_EDIT)
        page.locator("#fq").press("Enter")
        page.wait_for_function(counted, arg="2/3")
        assert page.locator(shown).get_attribute("data-part") == "0"
        assert page.locator(shown).is_visible()
        page.locator("#fq").press("Enter")
        assert page.locator(shown).get_attribute("data-part") == "1"

        # Pressed again, the threads are read instead of the code: the line found before is no hit any more.
        page.locator("#fq").press("Alt+KeyT")
        page.wait_for_function(counted, arg="1/2")
        assert page.locator("tr.hit").count() == 0
        assert page.locator(shown).get_attribute("data-part") == "0"
        assert page.locator("#fthreads").get_attribute("aria-pressed") == "true"

        # And once more, it reads the code alone again.
        page.locator("#fq").press("Alt+KeyT")
        page.wait_for_function(counted, arg="1/1")
        assert page.locator("#fthreads").get_attribute("aria-pressed") == "false"
        page.locator("#fq").press("Escape")
    finally:
        desk.post("/drop", {"seq": made})


def test_the_chat_is_found_when_asked_by_a_box_standing_over_the_diff(page, desk):
    words = f"quadrature residual {len(desk.get('/chat')['messages']) + 1}"
    thread = desk.post("/chat", {"title": "Found in the chat", "text": f"the {words} holds"}, agent=AGENT)["thread"]
    desk.post("/chat", {"thread": thread, "text": "said in between"})
    desk.post("/chat", {"thread": thread, "text": f"and the {words} again"}, agent="astra")
    page.evaluate("() => loadNotes()")
    counted = "(want) => document.getElementById('fcount').textContent === want"

    # Right under the file head standing under the bar, resting at the top of the page or pinned further down, with
    # nothing of the diff between the two.
    under = """() => {
      const header = document.querySelector('header').getBoundingClientRect().bottom;
      const head = [...document.querySelectorAll('.filehead')]
        .map((held) => held.getBoundingClientRect())
        .find((box) => box.height && box.bottom > header);
      return document.getElementById('find').getBoundingClientRect().top - head.bottom;
    }"""
    page.evaluate("() => window.scrollTo(0, 0)")
    page.keyboard.press("Control+f")
    page.wait_for_selector("#find:not([hidden])")
    assert 0 <= page.evaluate(under) <= 6
    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight / 2)")
    page.wait_for_function(f"() => {{ const gap = ({under})(); return gap >= 0 && gap <= 6; }}")

    # The diff alone by default: the words are nowhere in it.
    page.locator("#fq").fill(words)
    page.wait_for_function(counted, arg="0/0")
    # Asked, the chat is read too: it opens on the thread holding the words, marked where they are said.
    page.locator("#fq").press("Alt+KeyM")
    page.wait_for_function(counted, arg="1/2")
    assert page.evaluate("() => document.body.classList.contains('chat-open')")
    assert page.locator("#chattitle").inner_text() == "Found in the chat"
    hit = page.locator("#chatrows .msg .text.hit")
    assert words in hit.inner_text() and hit.is_visible()
    page.locator("#fq").press("Enter")
    page.wait_for_function(counted, arg="2/2")
    assert "again" in page.locator("#chatrows .msg .text.hit").inner_text()
    box, files = page.locator("#find").bounding_box(), page.locator("section.file").first.bounding_box()
    # Flush with the right edge of the files it reads.
    assert abs((box["x"] + box["width"]) - (files["x"] + files["width"])) <= 1
    assert box["x"] + box["width"] <= page.locator("#chat").bounding_box()["x"]
    page.locator("#fq").press("Escape")
    assert page.locator("#chatrows .text.hit").count() == 0


def test_the_find_box_widens_as_its_edge_is_dragged(page):
    page.keyboard.press("Control+f")
    page.wait_for_selector("#find:not([hidden])")
    # Hung below the file head pinned under the bar, whose tick stays within reach while the hits are stepped through.
    assert page.evaluate(
        """() => {
          const tick = document.querySelector('section.file .filehead .seen');
          const box = tick.getBoundingClientRect();
          const under = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
          return tick.contains(under) && document.getElementById('find').getBoundingClientRect().top >= box.bottom;
        }"""
    )
    # Nothing asked yet, the count says as much in the form it always takes.
    assert page.locator("#fcount").inner_text() == "0/0"
    box = page.locator("#find .search")
    narrow = box.bounding_box()["width"]
    # Pulled left by its edge, the box widens by as much, the bar staying where it ends on the right.
    edge = page.locator("#fgrip").bounding_box()
    right = page.locator("#find").bounding_box()
    page.mouse.move(edge["x"] + edge["width"] / 2, edge["y"] + edge["height"] / 2)
    page.mouse.down()
    page.mouse.move(edge["x"] + edge["width"] / 2 - 150, edge["y"] + edge["height"] / 2, steps=5)
    page.mouse.up()
    assert abs(box.bounding_box()["width"] - (narrow + 150)) < 1
    bar = page.locator("#find").bounding_box()
    assert abs(bar["x"] + bar["width"] - (right["x"] + right["width"])) < 1
    # Kept for the next time the page is opened, and never narrower than it is drawn.
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    page.keyboard.press("Control+f")
    page.wait_for_selector("#find:not([hidden])")
    assert abs(box.bounding_box()["width"] - (narrow + 150)) < 1
    edge = page.locator("#fgrip").bounding_box()
    page.mouse.move(edge["x"] + edge["width"] / 2, edge["y"] + edge["height"] / 2)
    page.mouse.down()
    page.mouse.move(edge["x"] + 400, edge["y"] + edge["height"] / 2, steps=5)
    page.mouse.up()
    assert abs(box.bounding_box()["width"] - narrow) < 1
    page.locator("#fq").press("Escape")


def test_every_hit_is_marked_and_one_in_sight_keeps_the_view(page):
    page.keyboard.press("Control+f")
    page.wait_for_selector("#find:not([hidden])")
    page.locator("#fq").fill("rewritten")
    page.wait_for_function("() => document.getElementById('fcount').textContent.endsWith('/9')")
    # Stepping to a hit already in sight leaves the view where it is, so the hits the reader follows stay put.
    while page.locator("tr.hit").evaluate("row => row.closest('section.file').dataset.path") != "wide.py":
        page.locator("#fq").press("Enter")
    # Every hit is marked at once where the engine paints ranges: the whole block rewritten in the file stepped into.
    marked = page.evaluate(
        """() => {
          const found = 'highlights' in CSS ? CSS.highlights.get('found') : null;
          if (!found) return null;
          const paths = [...found].map((range) => range.startContainer.parentElement.closest('section.file'));
          return paths.filter((card) => card && card.dataset.path === 'wide.py').length;
        }"""
    )
    assert marked in (None, 7)
    # Read from the middle of the screen, so the next hit of the block is in sight whatever the earlier steps left the
    # view on: a hit stepped to from another file may land on the bottom edge, the next one just under it.
    page.locator("tr.hit").evaluate("(row) => row.scrollIntoView({ block: 'center' })")
    at_rest(page)
    scrolled = page.evaluate("() => window.scrollY")
    page.locator("#fq").press("Enter")
    assert page.locator("tr.hit").evaluate("row => row.closest('section.file').dataset.path") == "wide.py"
    at_rest(page)
    assert page.evaluate("() => window.scrollY") == scrolled
    page.locator("#fq").press("Escape")
    page.wait_for_selector("#find", state="hidden")


def test_a_box_that_grows_to_fit_shows_no_bar_to_drag(page, desk):
    line = sample(page).locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    written = page.locator("tr[data-composer='true'] textarea")
    bar = "() => getComputedStyle(document.querySelector(\"tr[data-composer='true'] textarea\")).overflowY"
    written.fill("short enough to fit")
    assert page.evaluate(bar) == "hidden"

    # Longer than the box may grow: the bar comes back, since there is then something left to reach.
    written.fill("\n".join(f"line {index} of a remark that goes past what the box may grow to" for index in range(80)))
    assert page.evaluate(bar) == "auto"
    page.keyboard.press("Escape")


@pytest.mark.parametrize("width", [1900, 1400, 1100, 900, 760])
def test_the_top_bar_keeps_every_control_in_the_window(page, width):
    page.set_viewport_size({"width": width, "height": 900})
    settle(page)
    bar = page.evaluate("""() => {
      const head = document.querySelector('header');
      const box = head.getBoundingClientRect();
      const kids = [...head.children].filter((node) => node.offsetParent !== null);
      return {
        height: Math.round(box.height),
        tallest: Math.max(...kids.map((node) => Math.round(node.getBoundingClientRect().height))),
        items: kids.length,
        overflowing: head.scrollWidth > head.clientWidth,
        outside: kids.filter((node) => node.getBoundingClientRect().right > box.right + 1).length,
        headVar: parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--head')),
      };
    }""")
    # Every control is in the window at every width: nothing sits off the right edge, and there is nothing to scroll
    # sideways to reach - what does not fit folds onto another line instead.
    assert bar["items"] >= 6
    assert bar["outside"] == 0
    assert not bar["overflowing"]
    # What the page shifts its sticky heads by is what the bar actually measures, however many lines it took.
    assert bar["headVar"] == bar["height"]
    # A bar as tall as its tallest control is a bar on one line. Font metrics differ between machines, so only the two
    # ends are pinned: the widest window here holds one line, and the narrowest cannot hold these controls in one.
    if width >= 1900:
        assert bar["height"] <= bar["tallest"] + 22
    if width <= 760:
        assert bar["height"] > bar["tallest"] + 22
    page.set_viewport_size({"width": 1500, "height": 900})


def test_long_lines_wrap_under_their_indentation_once_asked(page):
    # An indented line far wider than its file, which scrolls sideways for it, and a line some way under it.
    page.evaluate("""() => {
      const code = [...document.querySelectorAll('td.code')].find((cell) => cell.style.getPropertyValue('--lead'));
      code.textContent += ' + another_term'.repeat(30);
      code.dataset.long = '';
      const rows = [...document.querySelectorAll('tr[data-line]')];
      rows[rows.indexOf(code.closest('tr')) + 4].dataset.anchor = '';
    }""")
    overflow = """() => Math.max(
      ...[...document.querySelectorAll('section.file .body')].map((body) => body.scrollWidth - body.clientWidth),
      document.documentElement.scrollWidth - document.documentElement.clientWidth,
    )"""
    assert page.evaluate(overflow) > 0
    # The line at the top of the screen stays there as a line above it grows taller.
    anchor = page.locator("tr[data-anchor]")
    anchor.evaluate("""(row) => {
      const bar = document.querySelector('header').getBoundingClientRect().bottom;
      window.scrollTo(0, row.getBoundingClientRect().top + window.scrollY - bar);
    }""")
    held = anchor.bounding_box()["y"]
    # How wide the long line is laid out on one line, which says how many lines it cannot wrap into fewer than, whatever
    # the fonts of the machine make of it.
    unwrapped = page.locator("td.code[data-long]").evaluate("""(code) => {
      const range = document.createRange();
      range.selectNodeContents(code);
      return range.getBoundingClientRect().width;
    }""")
    flip(page, "wrap")
    page.wait_for_selector("body.wrap")
    assert page.evaluate(overflow) <= 0
    assert abs(anchor.bounding_box()["y"] - held) <= 1
    # It wraps onto lines that hang two columns under its indentation, its first line starting where it always did.
    long = page.locator("td.code[data-long]")
    across = long.evaluate("(code) => code.clientWidth")
    assert unwrapped > 2 * across
    # The lines it was laid out on, one box of its text each, however tall a line of these fonts is.
    lines = long.evaluate("""(code) => {
      const range = document.createRange();
      range.selectNodeContents(code);
      return new Set([...range.getClientRects()].map((box) => Math.round(box.top))).size;
    }""")
    assert lines >= math.ceil(unwrapped / across)
    lead, padding, indent = long.evaluate("""(code) => {
      const style = getComputedStyle(code);
      const lead = Number(code.style.getPropertyValue('--lead'));
      return [lead, parseFloat(style.paddingLeft), parseFloat(style.textIndent)];
    }""")
    assert padding + indent == pytest.approx(4, abs=0.5)
    assert -indent > lead * 5
    # The choice outlives a reload.
    page.reload(wait_until="load")
    page.wait_for_function("() => document.querySelectorAll('tr[data-line]').length > 0")
    assert page.locator("#wrap").get_attribute("aria-pressed") == "true"
    assert page.evaluate("() => document.body.classList.contains('wrap')")


def test_the_page_reads_on_a_phone(phone):
    # Nothing runs off a screen nothing scrolls sideways: every line of every file wraps within it.
    laid = phone.evaluate("""() => ({
      page: document.documentElement.scrollWidth,
      tables: [...document.querySelectorAll('section.file')].map((card) => {
        const table = card.querySelector('table');
        return table ? table.getBoundingClientRect().width - card.getBoundingClientRect().width : 0;
      }),
    })""")
    assert laid["page"] <= 390
    assert max(laid["tables"]) <= 0
    # One column of numbers, a removed line showing its old number in it.
    numbers = phone.evaluate("""() => [...document.querySelectorAll('tr[data-line]')].map((row) => {
      const shown = [...row.querySelectorAll('td.ln')].filter((cell) => cell.getClientRects().length);
      const cell = shown[0];
      const before = getComputedStyle(cell, '::before').content.replace(/^none$/, '').replaceAll('"', '');
      return [shown.length, row.dataset.line, before + cell.textContent];
    })""")
    assert {count for count, _, _ in numbers} == {1}
    assert all(line == shown for _, line, shown in numbers)
    # A file head is a single row, its words left to a menu.
    assert max(box["height"] for box in (head.bounding_box() for head in phone.locator(".filehead").all())) <= 40
    # Its tick stands clear of the edge, where a scrollbar would cover it.
    assert 390 - phone.locator(".filehead .seen input").first.bounding_box()["x"] - 18 >= 14
    # The line a hunk opens in is read before the buttons opening the lines around it, which stand under it.
    order = phone.evaluate("""() => {
      const at = [...document.querySelectorAll('tr.h .at')].find((line) => line.textContent.trim());
      const button = at.closest('tr').querySelector('button.expand');
      return [at.getBoundingClientRect().bottom, button.getBoundingClientRect().top];
    }""")
    assert order[0] <= order[1]
    # The bar scrolls away with the page, and a file head sticks under the dock in its place.
    phone.evaluate("""() => {
      const cards = [...document.querySelectorAll('section.file')];
      const tall = cards.reduce((one, other) => (other.offsetHeight > one.offsetHeight ? other : one));
      window.scrollTo(0, window.scrollY + tall.getBoundingClientRect().top + 20);
    }""")
    settle(phone)
    held = phone.evaluate("""() => {
      const bar = document.querySelector('header').getBoundingClientRect();
      const dock = document.getElementById('dock').getBoundingClientRect();
      const head = [...document.querySelectorAll('.filehead')].map((node) => node.getBoundingClientRect())
        .find((box) => box.bottom > dock.bottom);
      return { bar: bar.bottom, dock: dock.bottom, head: head.top };
    }""")
    assert held["bar"] <= 0
    assert abs(held["head"] - held["dock"]) <= 1
    # Turned on its side, a phone is still one: the dock stands at its top and nothing runs off the side.
    phone.set_viewport_size({"width": 844, "height": 390})
    settle(phone)
    assert phone.locator("#dock").bounding_box()["y"] == 0
    assert phone.evaluate("() => document.documentElement.scrollWidth") <= 844


def test_a_phone_shows_one_screen_at_a_time_and_goes_back_from_it(phone, desk):
    # The dock stands along the top of the screen, and each screen it opens takes all of the screen under it, down to
    # the tabs along the foot where they stand.
    assert phone.locator("#dock").bounding_box()["y"] == 0

    def fills(selector):
        width, height = phone.evaluate("() => [document.documentElement.clientWidth, innerHeight]")
        under = round(phone.locator("#dock").bounding_box()["height"])
        # The tabs along the foot stand there only while there are tabs, and leave no row otherwise.
        foot = round((phone.locator("#tabbar").bounding_box() or {"height": 0})["height"])
        return tuple(round(value) for value in phone.locator(selector).bounding_box().values()) == (
            0,
            under,
            width,
            height - under - foot,
        )

    def shown():
        return phone.evaluate(f"() => ({SHOWN})")

    assert shown() == {"files": False, "chat": False, "log": False}
    phone.tap("#dockfiles")
    assert fills("aside")
    # The diff under it is out of sight too, so nothing of it shows where the keyboard leaves room around the screen.
    assert not phone.locator("#main").is_visible()
    # The page under it stays still: a wheel over the dock, which scrolls nothing of its own, moves nothing.
    box = phone.locator("#dock").bounding_box()
    phone.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    phone.mouse.wheel(0, 600)
    phone.wait_for_timeout(200)
    assert phone.evaluate("() => scrollY") == 0
    # The file list is a way through the diff, opened from the diff's own row: the diff stays the view up.
    assert phone.get_attribute("#dockfiles", "aria-pressed") == "true"
    assert phone.get_attribute("#dockdiff", "aria-pressed") == "true"
    # The phone's own back closes the screen rather than leaving the page.
    phone.go_back()
    phone.wait_for_selector("aside", state="hidden")
    assert phone.locator("section.file").count()
    # A file picked from the list is the one then in front of the reader, the list gone with a single step back
    # being left to take.
    phone.tap("#dockfiles")
    last = phone.locator("#filelist .fileitem").last
    picked = last.get_attribute("data-index")
    last.tap()
    phone.wait_for_selector("aside", state="hidden")
    phone.wait_for_function("(at) => state.current === Number(at)", arg=picked)
    phone.wait_for_function("() => history.state === null")
    # One screen at a time: the chat takes the place of the comments, and one step back is the diff again.
    phone.tap("#docklog")
    assert fills("#log")
    assert phone.get_attribute("#dockdiff", "aria-pressed") == "false"
    phone.tap("#dockchat")
    assert fills("#chat")
    assert shown() == {"files": False, "chat": True, "log": False}
    assert phone.get_attribute("#dockchat", "aria-pressed") == "true"
    phone.go_back()
    phone.wait_for_function("() => !document.body.classList.contains('chat-open')")
    assert shown() == {"files": False, "chat": False, "log": False}
    # The settings open from the dock's first row, and close on the way back as the screens do.
    # The settings take the screen under the dock as the other screens do, the diff's icon no longer marked.
    phone.tap("#docksettings")
    assert (fills("#settings"), phone.get_attribute("#dockdiff", "aria-pressed")) == (True, "false")
    phone.go_back()
    phone.wait_for_function("() => document.getElementById('settings').dataset.open === 'false'")
    # What the bar does, the dock's '...' does as well, and the find box opened from there, which a phone has no key
    # for, closes on the way back too.
    phone.tap("#dockmore")
    phone.locator("#sheet button", has_text="Find in the diff").tap()
    assert phone.locator("#fq").is_visible()
    phone.go_back()
    phone.wait_for_selector("#find", state="hidden")
    # A swipe across a screen closes it the way it covers the diff: the file list back to the left, the chat to the
    # right.
    for button, gone, swept in [("#dockfiles", "files", -1), ("#dockchat", "chat", 1)]:
        phone.tap(button)
        assert shown()[gone]
        swipe(phone, "#filelist" if gone == "files" else "#chatrows", swept)
        phone.wait_for_function(f"(gone) => !({SHOWN})[gone]", arg=gone)


def test_a_phone_keeps_the_chat_above_its_keyboard(phone, desk):
    said = " ".join(["A long word on where things stand."] * 30)
    thread = desk.post("/chat", {"title": "Keyboard", "text": said}, agent=AGENT)["thread"]
    for _ in range(3):
        desk.post("/chat", {"thread": thread, "text": said}, agent=AGENT)
    phone.evaluate("() => loadNotes()")
    phone.tap("#dockchat")
    phone.locator(f".chat .topic[data-thread='{thread}']").tap()
    phone.locator("#chattext").wait_for()
    rows = "document.getElementById('chatrows')"
    at_foot = f"() => {rows}.scrollHeight - {rows}.scrollTop - {rows}.clientHeight < 2"
    phone.wait_for_function(at_foot)
    # A phone scrolls what is in sight down by the height of its keyboard: the chat spans what is left in sight, the box
    # to write in at its foot, and takes the screen again once the keyboard is down. The reader stays at the foot of the
    # thread, through the sizes the keyboard reports on its way up, the smallest of which leaves no room at all.
    phone.tap("#chattext")
    keyboard = 323
    phone.evaluate(
        """async (keyboard) => {
          for (const height of [innerHeight - keyboard - 300, innerHeight - keyboard]) {
            const seen = { height, offsetTop: keyboard, addEventListener() {} };
            Object.defineProperty(window, 'visualViewport', { configurable: true, value: seen });
            fitKeyboard();
            await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
          }
        }""",
        keyboard,
    )
    height = phone.evaluate("() => innerHeight")
    chat, say = phone.locator("#chat").bounding_box(), phone.locator("#chat .say").bounding_box()
    assert (round(chat["y"]), round(chat["y"] + chat["height"])) == (keyboard, height)
    assert round(say["y"] + say["height"]) == height
    phone.wait_for_function(at_foot)
    phone.evaluate("() => { delete window.visualViewport; fitKeyboard(); }")
    chat, dock = phone.locator("#chat").bounding_box(), phone.locator("#dock").bounding_box()
    assert (round(chat["y"]), round(chat["y"] + chat["height"])) == (round(dock["height"]), height)
    phone.wait_for_function(at_foot)


def test_a_phone_reaches_the_latest_message_of_a_thread_in_one_tap(phone, desk):
    thread = desk.post("/chat", {"title": "Down to the latest", "text": "the first word"}, agent=AGENT)["thread"]
    for line in range(12):
        desk.post("/chat", {"thread": thread, "text": f"word {line}: " + "words " * 60}, agent=AGENT)
    phone.evaluate("() => loadNotes()")
    phone.tap("#dockchat")
    phone.locator(f".chat .topic[data-thread='{thread}']").tap()
    phone.wait_for_selector(".chat .msg")
    rows = "document.getElementById('chatrows')"
    below = f"() => {rows}.scrollHeight - {rows}.scrollTop - {rows}.clientHeight"
    # Opened on its latest word, nothing to reach: the way down is offered once the reader has gone up the thread, the
    # box to write in giving its room to the messages meanwhile, and back with the latest word in sight above it.
    assert not phone.locator("#chatfoot").is_visible()
    assert phone.locator("#chatsay").is_visible()
    phone.evaluate("() => { document.getElementById('chatrows').scrollTop = 0; }")
    phone.locator("#chatfoot").wait_for()
    phone.locator("#chatsay").wait_for(state="hidden")
    phone.wait_for_function("() => document.getElementById('chatrows').scrollTop === 0")
    phone.tap("#chatfoot")
    phone.locator("#chatsay").wait_for()
    phone.wait_for_function(f"() => ({below})() < 2")
    phone.locator("#chatfoot").wait_for(state="hidden")
    # Scrolled gently back and forth near the foot, the box changes once each way rather than at every move, and the
    # messages stay where the reader put them.
    for distance, is_shown in ((40, True), (70, False), (40, False), (10, True), (40, True)):
        phone.evaluate(
            f"() => {{ const rows = {rows}; rows.scrollTop = rows.scrollHeight - rows.clientHeight - {distance}; }}"
        )
        phone.locator("#chatsay").wait_for(state="visible" if is_shown else "hidden")
        assert round(phone.evaluate(below)) == distance


def test_a_phone_leaves_a_chat_thread_the_way_it_leaves_a_screen(phone, desk):
    thread, other = (
        desk.post("/chat", {"title": title, "text": "a word"}, agent=AGENT)["thread"]
        for title in ("Stepped into", "Stepped across")
    )
    phone.evaluate("() => loadNotes()")
    phone.tap("#dockchat")
    # The chat takes no row of the dock: a new thread is the first entry of its list, and a thread has neither a title
    # nor a button back to the list, named by a tab once there are two of them to go between, a bubble telling it from
    # a file.
    assert not phone.locator("#dock .viewbar").is_visible()
    assert phone.locator(".chat #chatrows > *").first.inner_text() == "+ New thread"
    topic = phone.locator(f".chat .topic[data-thread='{thread}']")
    topic.tap()
    phone.wait_for_selector(".chat .msg")
    assert not phone.locator("#chatnew").is_visible()
    assert not phone.locator("#chattitle").is_visible()
    # What a message can be asked to do stands in view, a finger having no pointer to show it by.
    assert phone.locator(".chat .msg .acts .answer").first.is_visible()
    assert not phone.locator("#chatback").is_visible()
    assert not phone.locator("#chattabs").is_visible()
    phone.go_back()
    phone.locator(f".chat .topic[data-thread='{other}']").tap()
    phone.wait_for_function("(other) => chat.open === other", arg=other)
    tabs = phone.locator("#chattabs .ftab.threadtab")
    assert tabs.locator(".name").all_inner_texts() == ["Stepped into", "Stepped across"]
    assert tabs.locator("svg").count() == 2
    tabs.first.locator(".name").tap()
    phone.wait_for_function("(thread) => chat.open === thread", arg=thread)
    # Out of a thread, back to the list, by the phone's back gesture, and one more step back is the diff.
    phone.go_back()
    topic.wait_for()
    assert phone.evaluate("() => chat.open") is None
    phone.go_back()
    phone.wait_for_function("() => !document.body.classList.contains('chat-open')")
    # By the chat's own tab, pressed again, and by a swipe to the right, which closes the chat once on its list.
    phone.tap("#dockchat")
    topic.tap()
    phone.wait_for_selector(".chat .msg")
    phone.tap("#dockchat")
    topic.wait_for()
    topic.tap()
    phone.wait_for_selector(".chat .msg")
    swipe(phone, "#chatrows", 1)
    topic.wait_for()
    swipe(phone, "#chatrows", 1)
    phone.wait_for_function("() => !document.body.classList.contains('chat-open')")
    phone.wait_for_function("() => history.state === null")
    # A line of the diff named in the chat is shown on the diff, the chat making way for it.
    named = {"title": "Named on a phone", "text": f"see `sample.py:{FIRST_EDIT}`"}
    thread = desk.post("/chat", named, agent=AGENT)["thread"]
    phone.evaluate("() => loadNotes()")
    phone.tap("#dockchat")
    phone.tap(f".chat .topic[data-thread='{thread}']")
    phone.tap(".chat .msg a.xref")
    phone.wait_for_selector(f"section.file[data-path='sample.py'] tr.flash[data-line='{FIRST_EDIT}']")
    assert phone.evaluate(f"() => ({SHOWN})") == {"files": False, "chat": False, "log": False}


def test_a_phone_keeps_the_controls_of_the_comments_in_the_dock(phone):
    phone.tap("#docklog")
    # Their head stands in the dock's second row: the grouping as one icon flipping between the two, and what the
    # panel sends and brings back behind a '...', the comments staying up under the sheet it opens.
    assert phone.locator("#logcount").bounding_box()["y"] < phone.locator("#dock").bounding_box()["height"]
    assert not phone.locator("#logsort").is_visible()
    grouped = phone.evaluate("() => document.getElementById('logsort').value")
    phone.tap("#logflip")
    assert phone.evaluate("() => document.getElementById('logsort').value") != grouped
    assert not phone.locator("#logretry").is_visible()
    phone.tap("#logmore")
    labels = phone.locator("#sheet .items button").all_inner_texts()
    assert labels == ["Retry failures", "Send local", "Sync threads", "Bring back"]
    assert phone.evaluate("() => document.getElementById('log').dataset.open") == "true"
    phone.tap("#logflip")


def test_a_phone_closes_a_report_on_the_way_back(phone, desk, tmp_path):
    report = tmp_path / "report.html"
    report.write_text("<h1>Benchmark</h1>")
    thread = desk.post("/chat", {"title": "Reported on a phone", "text": "read it"}, agent=AGENT)["thread"]
    desk.post("/chat", {"thread": thread, "text": "Benchmark", "report": str(report)}, agent=AGENT)
    phone.evaluate("() => loadNotes()")
    phone.tap("#dockchat")
    phone.tap(f".chat .topic[data-thread='{thread}']")
    # Two to a line, which leaves the thread its room.
    (tmp_path / "second.html").write_text("<h1>Second</h1>")
    desk.post("/chat", {"thread": thread, "text": "Second", "report": str(tmp_path / "second.html")}, agent=AGENT)
    phone.evaluate("() => loadNotes()")
    phone.wait_for_function("() => document.querySelectorAll('#chatreports .reportpin').length === 2")
    tops = [round(pin.bounding_box()["y"]) for pin in phone.locator("#chatreports .reportpin").all()]
    assert tops[0] == tops[1]
    phone.locator("#chatreports .reportchip").first.tap()
    assert phone.locator("#chatviewer").is_visible()
    # The phone's back closes the report, leaving the thread it stood over in front of the reader.
    phone.go_back()
    phone.wait_for_selector("#chatviewer", state="hidden")
    assert phone.evaluate("() => chat.open") == thread


def test_a_phone_steps_through_the_files_from_its_dock_and_by_swiping(phone):
    count = phone.locator("#filelist .fileitem").count()
    assert count >= 3
    assert phone.locator("#dockprev").is_disabled()
    phone.tap("#docknext")
    phone.wait_for_function("() => state.current === 1")
    assert not phone.locator("#dockprev").is_disabled()
    # Reviewed from the dock: the file the reader is on, and said so by the dock.
    phone.tap("#dockdone")
    phone.wait_for_function("() => document.getElementById('dockdone').getAttribute('aria-pressed') === 'true'")
    path = phone.evaluate("() => inTreeOrder(view().files)[1].path")
    assert phone.get_attribute(f'section.file[data-path="{path}"]', "data-done") == "true"
    phone.tap("#dockprev")
    phone.wait_for_function("() => state.current === 0")
    assert phone.get_attribute("#dockdone", "aria-pressed") == "false"
    # A swipe across the code to the left turns to the next file, to the right back to the one before, the file it
    # turns to named at the edge it comes in from while the finger is down.
    swipe(phone, "section.file td.code", -1, release=False)
    assert phone.inner_text("#turn") == f"{path.split('/')[-1]} \u203a"
    swipe(phone, "section.file td.code", -1)
    phone.wait_for_function("() => state.current === 1")
    swipe(phone, "section.file td.code", 1)
    phone.wait_for_function("() => state.current === 0")
    # Every file gone to has a tab, a tap away: the two stepped between, back and forth.
    names = [phone.evaluate(f"() => inTreeOrder(view().files)[{index}].path") for index in (0, 1)]
    assert phone.locator("#filetabs .ftab").evaluate_all("(tabs) => tabs.map((tab) => tab.dataset.key)") == names[::-1]
    phone.locator(f'#filetabs .ftab[data-key="{names[1]}"] .name').tap()
    phone.wait_for_function("() => state.current === 1")
    phone.locator(f'#filetabs .ftab[data-key="{names[0]}"] .name').tap()
    phone.wait_for_function("() => state.current === 0")
    # Closed, a tab goes, the file on screen staying as one passed through.
    phone.locator(f'#filetabs .ftab[data-key="{names[1]}"] .shut').tap()
    assert phone.locator(f'#filetabs .ftab[data-key="{names[1]}"]').count() == 0


def test_a_phone_picks_lines_by_tapping_their_numbers_and_comments_on_them(phone):
    card = sample(phone)
    lines = card.locator("tr[data-line][data-side='new']")
    first, last = lines.nth(1), lines.nth(3)
    numbers = [int(row.get_attribute("data-line")) for row in (first, last)]
    name = card.get_attribute("data-path").split("/")[-1]
    # A tap picks a line, and a tap on another line of the same file stretches the pick to it.
    first.locator("td.ln").nth(1).tap()
    assert phone.locator("#selbar").is_visible()
    assert phone.inner_text("#selwhat") == f"Line {numbers[0]} of {name}"
    last.locator("td.ln").nth(1).tap()
    assert phone.inner_text("#selwhat") == f"Lines {numbers[0]}-{numbers[1]} of {name}"
    # Every row between them, the removed lines among them included.
    seqs = [int(row.get_attribute("data-seq")) for row in (first, last)]
    assert card.locator("tr.sel").count() == seqs[1] - seqs[0] + 1
    # The bar stands along the foot of the screen.
    bar = phone.locator("#selbar").bounding_box()
    assert phone.evaluate("() => innerHeight") - 20 <= bar["y"] + bar["height"] <= phone.evaluate("() => innerHeight")
    # Its button opens the box on the lines picked, and gives way to it.
    phone.tap("#selcomment")
    box = card.locator("tr[data-composer] textarea")
    assert box.get_attribute("placeholder") == f"Comment on {name}, lines {numbers[0]}\u2013{numbers[1]}"
    assert not phone.locator("#selbar").is_visible()
    assert box.bounding_box()["width"] <= 390
    card.locator("tr[data-composer] button", has_text="Cancel").tap()
    # A tap on the one line picked lets it go, and so does the bar's own button.
    first.locator("td.ln").nth(1).tap()
    first.locator("td.ln").nth(1).tap()
    assert card.locator("tr.sel").count() == 0
    assert not phone.locator("#selbar").is_visible()
    last.locator("td.ln").nth(1).tap()
    phone.tap("#selclear")
    assert card.locator("tr.sel").count() == 0
    assert not phone.locator("#selbar").is_visible()
    # What a file head does beside its tick waits behind its '...', in a sheet rising from the foot of the screen.
    card.locator(".filehead .more").tap()
    assert phone.inner_text("#sheettitle").startswith(card.get_attribute("data-path"))
    phone.locator("#sheet button", has_text="Comment on the file").tap()
    assert card.locator(".filenote.writing textarea").is_visible()
    card.locator(".filenote.writing button", has_text="Cancel").tap()


def test_a_phone_folds_the_review_being_written_to_a_bar(phone):
    card = sample(phone)
    card.locator("tr[data-line][data-side='new']").nth(1).locator("td.ln").nth(1).tap()
    phone.tap("#selcomment")
    card.locator("tr[data-composer] textarea").fill("held for the review")
    card.locator("tr[data-composer] button", has_text="Add to review").tap()
    # A bar along the foot of the screen: what it holds and the button sending it, nothing more.
    tray = phone.locator("#tray")
    tray.wait_for()
    assert tray.bounding_box()["height"] <= 56
    assert phone.locator("#traysend").is_visible()
    assert not phone.locator("#traylist").is_visible()
    # Its head unfolds it whole, and the phone's back folds it again.
    phone.tap("#trayhead")
    assert phone.locator("#traylist").is_visible()
    assert phone.locator("#traydrop").is_visible()
    phone.go_back()
    phone.wait_for_function("() => document.getElementById('tray').dataset.folded === 'true'")
    phone.on("dialog", lambda dialog: dialog.accept())
    phone.evaluate("() => document.getElementById('traydrop').click()")
    phone.wait_for_function("() => document.getElementById('tray').dataset.open === 'false'")


def test_a_phone_keeps_the_buttons_of_a_thread_behind_its_menu(phone, desk):
    branch = phone.evaluate("() => data.branches[0].ref")
    saying = f"tucked away, number {len(desk.get('/comments')) + 1}"
    desk.post("/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": saying}])
    made = desk.get("/comments")[-1]["seq"]
    desk.post("/reply", {"seq": made, "text": "and answered"}, agent=AGENT)
    try:
        phone.evaluate("() => loadNotes().then(render)")
        thread = phone.locator(f"#note-{made}")
        thread.wait_for()
        # The words take the width, their buttons out of sight, until the '...' of a line brings that line's out.
        # The whisper switch and the check that resolves stand as icons at the centre of their buttons.
        off = thread.locator(".line.actions .iconword").evaluate_all(
            """(buttons) => buttons.map((button) => {
              const box = button.getBoundingClientRect();
              const icon = button.querySelector('svg').getBoundingClientRect();
              return Math.max(
                Math.abs(icon.left + icon.width / 2 - box.left - box.width / 2),
                Math.abs(icon.top + icon.height / 2 - box.top - box.height / 2),
              );
            })"""
        )
        assert len(off) == 2
        assert max(off) < 0.5
        head, reply = thread.locator(".thread > .line").first, thread.locator(".line.reply").first
        assert not head.locator(".tools button.edit").is_visible()
        assert not reply.locator("button.edit").is_visible()
        head.locator(".said > .more").tap()
        assert head.locator(".tools button.edit").is_visible()
        assert not reply.locator("button.edit").is_visible()
        reply.locator(".said > .more").tap()
        assert reply.locator("button.edit").is_visible()
        # Kept out across a redraw of the thread, and put away by the same '...'.
        phone.evaluate("() => { drawnFor = null; render(); }")
        assert head.locator(".tools button.edit").is_visible()
        head.locator(".said > .more").tap()
        assert not head.locator(".tools button.edit").is_visible()
    finally:
        desk.post("/drop", {"seq": made})


def test_a_phone_keeps_the_rarer_actions_of_a_message_behind_its_menu(phone, desk):
    thread = desk.post("/chat", {"title": "Acted on from a phone", "text": "a word"}, agent=AGENT)["thread"]
    phone.evaluate("() => loadNotes()")
    phone.tap("#dockchat")
    phone.tap(f".chat .topic[data-thread='{thread}']")
    acts = phone.locator(".chat .msg .acts").first
    # The answer and the reaction, the ones used all the time, stand in view, and the rest behind a '...' that gives
    # way to them.
    assert acts.locator(".answer").is_visible()
    assert acts.locator(".reactit").is_visible()
    assert not acts.locator(".edit").is_visible()
    acts.locator(".moreacts").tap()
    assert acts.locator(".edit").is_visible()
    assert not acts.locator(".moreacts").is_visible()
    # Put away by a tap anywhere else, as a menu is.
    phone.locator(".chat .msg .said").first.tap()
    assert not acts.locator(".edit").is_visible()
    assert acts.locator(".moreacts").is_visible()


@pytest.mark.parametrize("width", [1500, 1000, 760])
def test_the_pinned_file_head_clears_the_page_header(page, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.evaluate("""() => {
      const cards = [...document.querySelectorAll('section.file')];
      const tall = cards.reduce((one, other) => (other.offsetHeight > one.offsetHeight ? other : one));
      window.scrollTo(0, tall.offsetTop + tall.offsetHeight / 2);
    }""")
    settle(page)
    look = page.evaluate("""() => {
      const header = document.querySelector('header').getBoundingClientRect();
      const pinned = [...document.querySelectorAll('.filehead')]
        .map((node) => node.getBoundingClientRect())
        .filter((box) => box.top >= -1 && box.top < 260)
        .sort((one, other) => one.top - other.top)[0];
      const under = document.elementFromPoint(Math.round(header.width / 2), Math.round(header.bottom + 4));
      const held = under && under.closest('.filehead');
      const rest = [...document.querySelectorAll('.filehead')].find((node) => node !== held);
      return {
        bottom: header.bottom,
        top: pinned ? pinned.top : null,
        head: Boolean(held),
        corners: held ? getComputedStyle(held).borderTopLeftRadius : null,
        rest: getComputedStyle(rest).borderTopLeftRadius,
      };
    }""")
    assert look["top"] is not None
    # A head hidden behind the page header leaves a hunk delimiter standing where the file name should be.
    assert look["top"] >= look["bottom"] - 1
    assert look["head"]
    # Held under the bar, its corners are square, as the bar's lower edge is; a head at rest keeps the card's.
    assert (look["corners"], look["rest"]) == ("0px", "7px")


def test_marking_a_file_reviewed_outlives_the_browser_it_was_made_in(page, desk):
    card = sample(page)
    card.locator("input[type=checkbox]").check()
    page.wait_for_selector("section.file[data-path='sample.py'][data-done='true']")
    assert card.get_attribute("data-done") == "true"
    # Reviewed folds the diff away, which is the point of the tick.
    assert card.get_attribute("data-open") == "false"
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    again = sample(page)
    assert again.get_attribute("data-done") == "true"

    # The desk is where the tick is kept, so a browser that forgot everything - another profile, a cleared site, the
    # page opened from a file - reads the review as it was left.
    assert [mark.split(" ", 1)[1] for mark in desk.get("/reviewed")["marks"]] == ["sample.py"]
    page.evaluate("() => localStorage.clear()")
    page.reload(wait_until="load")
    page.wait_for_selector("section.file[data-path='sample.py'][data-done='true']")

    forgotten = sample(page)
    forgotten.locator("input[type=checkbox]").uncheck()
    page.wait_for_selector("section.file[data-path='sample.py'][data-done='false']")
    assert forgotten.get_attribute("data-done") == "false"
    until(lambda: desk.get("/reviewed")["marks"] == {})


def test_a_reply_can_be_rewritten_and_a_comment_and_its_last_reply_deleted_from_the_page(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    saying = f"written to be deleted, number {len(desk.get('/comments')) + 1}"
    submit(page, saying)
    made = desk.get("/comments")[-1]["seq"]
    desk.post("/reply", {"seq": made, "text": "first answer"}, agent=AGENT)
    desk.post("/reply", {"seq": made, "text": "second answer"}, agent=AGENT)
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made} .line.reply")
    thread = page.locator(f"#note-{made}")

    # Only the last reply carries a way out, and taking it leaves the comment and what was said before it.
    page.on("dialog", accept := lambda dialog: dialog.accept())
    assert thread.locator(".line.reply button.drop").count() == 1
    thread.locator(".line.reply button.drop").click()
    page.wait_for_function("(seq) => document.querySelectorAll(`#note-${seq} .line.reply`).length === 1", arg=made)
    kept = {row["seq"]: row for row in desk.get("/comments")}[made]
    assert [answer["text"] for answer in kept["replies"]] == ["first answer"]

    # A reply carries the same Edit as the remark it answers, and rewriting it keeps what it said before as its own.
    thread.locator(".line.reply button.edit").click()
    thread.locator(".line.reply textarea").first.fill("better worded")
    thread.locator(".line.reply button.solid").filter(has_text="Save").click()
    # The line being written into holds no said text at all, so the wait outlives it rather than tripping over it.
    page.wait_for_function(
        "(seq) => document.querySelector(`#note-${seq} .line.reply .said .text`)?.textContent === 'better worded'",
        arg=made,
    )
    reworded = {row["seq"]: row for row in desk.get("/comments")}[made]
    assert [answer["text"] for answer in reworded["replies"]] == ["better worded"]
    assert [earlier["text"] for earlier in reworded["replies"][0]["edits"]] == ["first answer"]
    # The remark it answers is left as it was written: the two are rewritten apart.
    assert reworded["text"] == saying

    # A button that deletes reads as one: a pill shaped as the ones beside it, its cross at its centre, drawn in the
    # colour of what is removed, and filling with it when pointed at.
    remove = thread.locator(".thread > .line button.drop").first
    drawn = remove.evaluate(
        """(button) => {
          const beside = button.closest('.line').querySelector('button.tiny:not(.drop):not(.reactadd)');
          const box = button.getBoundingClientRect();
          const mark = button.querySelector('svg').getBoundingClientRect();
          const off = Math.max(
            Math.abs(mark.x + mark.width / 2 - (box.x + box.width / 2)),
            Math.abs(mark.y + mark.height / 2 - (box.y + box.height / 2)),
          );
          return {
            color: getComputedStyle(button).color,
            height: box.height === beside.getBoundingClientRect().height,
            round: getComputedStyle(button).borderRadius === getComputedStyle(beside).borderRadius,
            centred: off < 0.5,
          };
        }"""
    )
    assert drawn == {"color": colour(page, "--del-ink"), "height": True, "round": True, "centred": True}
    rest = remove.evaluate("(button) => getComputedStyle(button).backgroundColor")
    remove.hover()
    page.wait_for_function(
        "([seq, rest]) => getComputedStyle(document.querySelector(`#note-${seq} .thread > .line button.drop`))"
        ".backgroundColor !== rest",
        arg=[made, rest],
    )

    # Dropping the comment itself takes it off the page and out of the panel, and the log says it is gone.
    remove.click()
    page.wait_for_function("(seq) => !document.getElementById(`note-${seq}`)", arg=made)
    assert {row["seq"]: row for row in desk.get("/comments")}[made]["state"] == "deleted"
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    assert page.locator("#logrows .logrow").filter(has_text=saying).count() == 0
    page.locator("#logclose").click()

    # A comment not sent yet is removed only once the reader says so, since nothing else holds what it says.
    page.remove_listener("dialog", accept)
    aim(page, "pending, then removed")
    page.locator("tr[data-composer='true'] .solid:not(.direct)").click()
    page.wait_for_function("() => notes.drafts.length === 1")
    pending = page.locator(".thread.draft", has_text="pending, then removed").locator("button.drop")
    page.once("dialog", lambda dialog: dialog.dismiss())
    pending.click()
    assert page.evaluate("() => notes.drafts.length") == 1
    page.once("dialog", lambda dialog: dialog.accept())
    pending.click()
    page.wait_for_function("() => notes.drafts.length === 0")


def test_a_comment_does_not_shift_the_columns_of_the_diff_it_hangs_under(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    submit(page, f"hanging under the diff, number {len(desk.get('/comments')) + 1}")

    # The page redraws itself while it is read, and a comment sized to nothing would fill the table and move every
    # column under it.
    # Read off the card the comment hangs in, since which cards hold their lines at a given moment is the reader's
    # position rather than the diff's shape.
    widths = page.evaluate(
        """async () => {
          const gutter = () => Math.round(document.querySelector('section.file[data-path="sample.py"] td.ln')
            .getBoundingClientRect().width);
          const seen = [gutter()];
          render();
          seen.push(gutter());
          await new Promise(requestAnimationFrame);
          await new Promise(requestAnimationFrame);
          seen.push(gutter());
          return seen;
        }"""
    )
    assert widths[0] > 0
    assert len(set(widths)) == 1

    # Folding the file leaves its body with no room to report, which must not be taken for a width its comment should
    # have: sized to nothing the comment fills the table, the code column collapses and the page stretches. Sampled
    # frame by frame, since what this costs the reader is one flash of a diff laid out wrongly.
    folded = page.evaluate(
        """async () => {
          const card = document.querySelector('section.file[data-path="sample.py"]');
          // The card's own shape, since the height of the page also answers for what its neighbours are holding at
          // the moment it is read, and what is asked here is what this card does with its comment.
          const shape = () => {
            const cell = card.querySelector('td.ln').getBoundingClientRect();
            return `${Math.round(cell.width)}|${Math.round(card.getBoundingClientRect().height)}`;
          };
          // Read where the reader stands: the page keeps the lines of the files near the reader alone, and a card
          // folded far from there is let go of for good.
          card.scrollIntoView({ block: "start" });
          await new Promise(requestAnimationFrame);
          const was = shape();
          card.dataset.open = "false";
          await new Promise((done) => setTimeout(done, 150));
          card.dataset.open = "true";
          // Opened this way, the rows come back when the card is next seen to be near the reader, a frame or several
          // later on a slow machine: what is sampled is the card once it holds them again.
          for (let i = 0; i < 120 && !card.querySelector('td.ln'); i++) await new Promise(requestAnimationFrame);
          const seen = [];
          for (let i = 0; i < 12; i++) {
            await new Promise(requestAnimationFrame);
            seen.push(shape());
          }
          return { was, seen: [...new Set(seen)] };
        }"""
    )
    assert folded["seen"] == [folded["was"]]


def test_a_branch_that_has_moved_on_offers_a_refresh_that_keeps_the_place(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    assert page.locator("#moved").is_disabled()

    gen_diff_data.run(desk.repo, "checkout", "-q", branch)
    written = desk.repo / "added.py"
    kept = written.read_text()
    try:
        written.write_text(kept + "SAID_ON_DISK = 1\n")
        # Offered rather than taken: the diff under the reader is only rebuilt when they ask for it.
        # The page only looks for news on its own timer, so that round is driven here rather than waited out.
        page.evaluate("() => tick()")
        page.wait_for_function("() => !document.getElementById('moved').disabled")
        assert "SAID_ON_DISK" not in page.locator("#main").inner_text()

        # Coloured like a file whose diff has moved on: the same news, so the same colour draws the eye to it.
        painted = page.evaluate(
            """() => {
              const style = getComputedStyle(document.getElementById('moved'));
              const root = getComputedStyle(document.documentElement);
              return [style.color, root.getPropertyValue('--stale').trim()];
            }"""
        )
        assert painted[0] == page.evaluate(
            "(hex) => { const probe = document.createElement('span');"
            " probe.style.color = hex; document.body.append(probe);"
            " const said = getComputedStyle(probe).color; probe.remove(); return said; }",
            painted[1],
        )

        # Pressing it is acknowledged while the diffs are collected, and it stays exactly where and what it was.
        working = page.evaluate(
            """async () => {
              const button = document.getElementById('moved');
              const box = button.getBoundingClientRect();
              const going = rescan(true);
              const said = { busy: button.dataset.busy, label: button.textContent, off: button.disabled };
              await going;
              const after = button.getBoundingClientRect();
              return { ...said, width: Math.round(box.width) === Math.round(after.width), settled: button.disabled };
            }"""
        )
        assert working["busy"] == "true"
        assert working["label"] == "Refresh"
        assert working["off"] is True
        assert working["width"] is True
        assert working["settled"] is True
        assert "SAID_ON_DISK" in page.locator("#main").inner_text()
        # The branch being read is still the one being read.
        assert page.evaluate("() => data.branches[state.branch].ref") == branch

        # A desk published over since this page was rendered is the same news about the page itself, so the refresh
        # is offered for that too - and taking it loads the page again, which is the only thing that can carry the
        # script the desk has moved on to.
        page.evaluate("() => { data.desk = 'a desk this page was never rendered by'; }")
        page.evaluate("() => tick()")
        page.wait_for_function("() => !document.getElementById('moved').disabled")
        page.evaluate("() => { window.__stillHere = true; }")
        page.locator("#moved").click()
        page.wait_for_function("() => window.__stillHere === undefined")
        assert page.evaluate("() => data.desk") is not None
    finally:
        written.write_text(kept)
        gen_diff_data.run(desk.repo, "checkout", "-q", "main")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")


def test_a_page_load_shows_at_once_and_brings_the_diffs_up_to_date(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    gen_diff_data.run(desk.repo, "checkout", "-q", branch)
    written = desk.repo / "added.py"
    kept = written.read_text()
    # The collect is held back for as long as the test likes, standing for a branch that takes long to read. Held only
    # once the page in front of the test is done bringing itself up to date, so what is held is the reload's own.
    page.wait_for_load_state("networkidle")
    held = []
    # Playwright takes a handler of its own making only, never a method of a list.
    page.route("**/scan", lambda route: held.append(route))  # noqa: PLW0108
    try:
        written.write_text(kept + "SAID_ON_DISK = 1\n")
        page.reload(wait_until="load")
        # Drawn from what the desk last built before anything is collected, with the bar saying a collect is under way.
        page.wait_for_selector("section.file")
        page.wait_for_function(
            "() => { const bar = document.getElementById('loading');"
            " return bar.dataset.on === 'true' && bar.getBoundingClientRect().width > 0; }"
        )
        assert "SAID_ON_DISK" not in page.locator("#main").inner_text()
        # The browser hands the held request over while it is being driven, which waiting on the page does.
        for _ in range(100):
            if held:
                break
            page.wait_for_timeout(50)

        # Once collected, the diffs as they stood then are drawn in place. Work saved while they were collected is news
        # the page has not drawn, so the refresh stays on offer rather than the page being taken for up to date.
        answer = held[0].fetch()
        written.write_text(kept + "SAID_ON_DISK = 1\nSAID_MEANWHILE = 1\n")
        held[0].fulfill(response=answer)
        page.wait_for_function("() => document.getElementById('main').innerText.includes('SAID_ON_DISK')")
        page.wait_for_function("() => document.getElementById('loading').dataset.on === 'false'")
        assert "SAID_MEANWHILE" not in page.locator("#main").inner_text()
        assert not page.locator("#moved").is_disabled()
        assert page.evaluate("() => data.branches[state.branch].ref") == branch
    finally:
        page.unroute("**/scan")
        written.write_text(kept)
        gen_diff_data.run(desk.repo, "checkout", "-q", "main")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")


def test_a_comment_waiting_to_be_sent_survives_a_refresh_and_a_reload(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    saying = f"waiting to be sent, number {len(desk.get('/comments')) + 1}"
    page.locator("tr[data-composer='true'] textarea").fill(saying)
    page.locator("tr[data-composer='true'] button.solid:not(.direct)").click()
    page.wait_for_selector("#tray[data-open='true']")
    try:
        # Rebuilding the diff must not throw away words that have been written and not yet sent.
        page.evaluate("() => rescan(true)")
        page.wait_for_function("() => document.getElementById('tray').dataset.open === 'true'")
        assert saying in page.locator("#traylist").inner_text()

        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        assert page.locator("#tray").get_attribute("data-open") == "true"
        assert saying in page.locator("#traylist").inner_text()
        # Still a draft, so nothing of it has reached the log.
        assert all(saying != row["text"] for row in desk.get("/comments"))
    finally:
        # Tolerant of an empty tray, so a draft that did not survive is reported by the assertion that looked for it.
        if page.locator("#tray").get_attribute("data-open") == "true":
            page.locator("#traydrop").click()


def test_a_reply_being_written_survives_the_page_redrawing_itself(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    saying = f"answered while writing, number {len(desk.get('/comments')) + 1}"
    submit(page, saying)
    made = desk.get("/comments")[-1]["seq"]
    page.locator(f"#note-{made} button.solid").filter(has_text="Resolve").click()
    page.wait_for_selector(f"#note-{made} .thread.folded")

    # A resolved thread is folded to its remark, and a reply half written into it is words not yet finished.
    thread = page.locator(f"#note-{made}")
    thread.locator("button.tiny").first.click()
    box = thread.locator("textarea").first
    box.fill("half of what I mean")
    page.evaluate("() => render()")
    assert page.locator(f"#note-{made} textarea").first.input_value() == "half of what I mean"

    # Sent, it is said rather than waiting to be, so the box comes back empty.
    page.locator(f"#note-{made} textarea").first.fill("all of what I mean")
    page.locator(f"#note-{made} .actions button.ghost").first.click()
    page.wait_for_function(
        "(seq) => (document.querySelectorAll(`#note-${seq} .line.reply`).length || 0) >= 1", arg=made
    )
    assert page.locator(f"#note-{made} textarea").first.input_value() == ""
    assert "all of what I mean" in thread.inner_text()

    # A round that hears nothing new leaves the cards as they stand, so a press in flight lands where it was aimed; one
    # that hears a reply draws it. Given a few rounds to settle first, since one may still be bringing back what the
    # pull request holds, which is news of its own.
    standing = "async () => { const it = document.querySelector('section.file'); await tick(); return it.isConnected; }"
    assert any(page.evaluate(standing) for _ in range(4))
    desk.post("/reply", {"seq": made, "text": "said from elsewhere meanwhile"}, agent=AGENT)
    assert not page.evaluate(standing)
    assert "said from elsewhere meanwhile" in thread.inner_text()

    # A reviewer mid-review: a remark open in a box, another pending in the tray, and the keyboard in the find bar. None
    # of it is drawn again by the round, so none of it holds back the reply it hears.
    aim(page, "pending in the tray")
    page.locator("tr[data-composer='true'] .solid:not(.direct)").click()
    page.wait_for_function("() => notes.drafts.length === 1")
    aim(page, "still being written")
    page.keyboard.press("ControlOrMeta+f")
    page.locator("#fq").fill("def")
    try:
        desk.post("/reply", {"seq": made, "text": "heard mid-review"}, agent=AGENT)
        page.evaluate("() => tick()")
        assert "heard mid-review" in thread.inner_text()
        assert page.locator("tr[data-composer='true'] textarea").input_value() == "still being written"
        assert page.evaluate("() => document.activeElement.id") == "fq"

        # A reply typed in a thread is built anew by a redraw, which would take the keyboard from it: what is heard
        # meanwhile is drawn by the first round after the keyboard has left it.
        page.locator(f"#note-{made} .line.actions:not(.aside) textarea").first.focus()
        desk.post("/reply", {"seq": made, "text": "heard while typing"}, agent=AGENT)
        page.evaluate("() => tick()")
        assert "heard while typing" not in thread.inner_text()
        page.evaluate("() => document.activeElement.blur()")
        page.evaluate("() => tick()")
        assert "heard while typing" in thread.inner_text()
    finally:
        page.evaluate("() => closeFind()")
        page.locator("tr[data-composer='true'] button.ghost", has_text="Cancel").first.click()
        page.locator("#traydrop").click()


def test_a_box_takes_the_height_of_what_is_written_into_it(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    box = page.locator("tr[data-composer='true'] textarea")
    settle(page)
    one = box.bounding_box()["height"]
    box.fill("\n".join(f"line {index} of a long remark" for index in range(8)))
    settle(page)
    many = box.bounding_box()["height"]
    # Grown to what it holds, and back down when it holds less.
    assert many > one
    box.fill("one line again")
    settle(page)
    assert abs(box.bounding_box()["height"] - one) < 2

    # Never past what leaves the diff readable, whatever is pasted into it.
    box.fill("\n".join(f"line {index} of something very long" for index in range(200)))
    settle(page)
    assert box.bounding_box()["height"] <= page.evaluate("() => window.innerHeight") * 0.45 + 2
    page.keyboard.press("Escape")

    # A box built out of sight, in a thread the header hides, is the size of a line once the thread is shown: measured
    # while hidden it would be a sliver. Written here, the remark is one its author has read, so settled it is hidden.
    aim(page, "built hidden")
    submit(page, "built hidden")
    made = desk.get("/comments")[-1]["seq"]
    desk.post("/resolve", {"seq": [made]}, agent=AGENT)
    flip(page, "hideclosed")
    page.evaluate("() => loadNotes().then(render)")
    page.wait_for_selector(f"#note-{made} textarea", state="attached")
    assert not page.locator(f"#note-{made}").is_visible()
    flip(page, "hideclosed")
    page.wait_for_selector(f"#note-{made} textarea")
    settle(page)
    assert page.locator(f"#note-{made} textarea").bounding_box()["height"] >= 24
    desk.post("/drop", {"seq": made})


def test_a_reply_quoting_a_passage_shows_it_as_a_quote(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    saying = f"quoted back at me, number {len(desk.get('/comments')) + 1}"
    submit(page, saying)
    made = desk.get("/comments")[-1]["seq"]
    desk.post(
        "/reply",
        {
            "seq": made,
            "text": (
                "> the passage being answered\n> and the rest of it\n\nwhat I make of it, with `code` in it\n\n"
                "> copied from the middle of a line\n        and carried on below it\n          one step further\n\n"
                "and the last word"
            ),
        },
        agent=AGENT,
    )
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")

    quoted = page.locator(f"#note-{made} .line.reply blockquote")
    assert quoted.count() == 2
    # One passage, not one quote per line, and the marks that made it are gone. Read paragraph by paragraph: WebKit
    # gives a block closing on a paragraph the breaks after that paragraph whenever more of the page follows it.
    assert quoted.first.locator(":scope > p").all_inner_texts() == ["the passage being answered\nand the rest of it"]
    # Lines pasted below a single mark belong to its passage, rid of the indentation they were copied with.
    passage = quoted.nth(1).locator(":scope > p").all_inner_texts()
    assert passage == ["copied from the middle of a line\nand carried on below it\n  one step further"]
    answer = page.locator(f"#note-{made} .line.reply .said .text").first.inner_text()
    assert "what I make of it" in answer
    assert ">" not in answer
    assert page.locator(f"#note-{made} .line.reply code").first.inner_text() == "code"
    # A reply to one message rather than to the end of the thread starts with that message quoted.
    page.locator(f"#note-{made} .thread > .line .tools button.answer").click()
    box = page.locator(f"#note-{made} .line.actions:not(.aside) textarea")
    assert box.input_value() == f"> {saying}\n\n"
    box.fill("")


def test_a_thread_whispers_from_its_box_when_asked(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    submit(page, f"whispered about, number {len(desk.get('/comments')) + 1}")
    made = desk.get("/comments")[-1]["seq"]
    actions = page.locator(f"#note-{made} .line.actions:not(.aside)")
    # Switched to whispering, the box says so, and what it sends stays on this desk.
    actions.locator("button.hush").click()
    assert actions.locator("textarea").get_attribute("placeholder") == "Whisper, kept on this desk"
    actions.locator("textarea").fill("between us")
    actions.locator("button", has_text="Reply").click()
    until(lambda: len({row["seq"]: row for row in desk.get("/comments")}[made].get("replies") or []) == 1)
    # Kept whispering across the redraw the reply brings, until switched back to the open.
    actions.locator("button.hush").click()
    actions.locator("textarea").fill("for everyone")
    actions.locator("button", has_text="Reply").click()
    until(lambda: len({row["seq"]: row for row in desk.get("/comments")}[made].get("replies") or []) == 2)
    replies = {row["seq"]: row for row in desk.get("/comments")}[made]["replies"]
    assert [(reply["text"], bool(reply.get("whisper"))) for reply in replies] == [
        ("between us", True),
        ("for everyone", False),
    ]
    desk.post("/drop", {"seq": made})


def test_a_recorded_comment_shows_the_number_it_is_referred_to_by(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    saying = f"referred to by number, number {len(desk.get('/comments')) + 1}"
    submit(page, saying)
    made = desk.get("/comments")[-1]["seq"]

    # An agent answers by number, so the number is on the thread rather than only in the panel.
    head = page.locator(f"#note-{made} .thread > .line .who").first
    assert head.inner_text().startswith(f"[{made}]")


def test_a_comment_being_written_out_of_sight_is_listed_in_the_tray(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    made = desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "to answer"}]
    )["seq"]
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made} .thread")
    reply = page.locator(f"#note-{made} .line.actions:not(.aside) textarea")
    reply.fill("half an answer")
    aim(page, "half a remark")
    remark = page.locator("tr[data-composer='true'] textarea")
    try:
        # In sight, the words are where the reader left them, and the tray says nothing of them.
        remark.scroll_into_view_if_needed()
        page.evaluate("() => drawUnsent()")
        assert "half a remark" not in page.locator("#unsentlist").text_content()

        # Scrolled to the far end of the review from the file they are written in, both are listed, and nothing of a
        # review being sent is shown, since none is pending.
        page.evaluate(
            """() => {
              const card = document.querySelector("section.file[data-path='sample.py']");
              const top = card.getBoundingClientRect().top + window.scrollY;
              window.scrollTo(0, top > 2 * window.innerHeight ? 0 : document.documentElement.scrollHeight);
            }"""
        )
        page.wait_for_selector("#tray[data-open='true'] #unsent:not([hidden])")
        listed = page.locator("#unsentlist li")
        page.wait_for_function("() => document.querySelectorAll('#unsentlist li').length === 2")
        assert "half a remark" in listed.filter(has_text="sample.py L").inner_text()
        assert "half an answer" in listed.filter(has_text=f"[{made}] reply").inner_text()
        assert not page.locator("#traysend").is_visible()

        # Pressed, an entry brings the reader back to its box with the keyboard in it, and leaves the list.
        listed.filter(has_text="half a remark").locator(".goes").click()
        page.wait_for_function("() => document.activeElement.closest('tr[data-composer]') !== null")
        assert remark.input_value() == "half a remark"
        page.wait_for_function("() => !document.getElementById('unsentlist').textContent.includes('half a remark')")
        page.evaluate(
            """() => {
              const card = document.querySelector("section.file[data-path='sample.py']");
              const top = card.getBoundingClientRect().top + window.scrollY;
              window.scrollTo(0, top > 2 * window.innerHeight ? 0 : document.documentElement.scrollHeight);
            }"""
        )
        page.wait_for_function("() => document.querySelectorAll('#unsentlist li').length === 2")
        listed.filter(has_text="half an answer").locator(".goes").click()
        page.wait_for_function(f"() => document.activeElement.closest('#note-{made}') !== null")
        assert page.evaluate("() => document.activeElement.value") == "half an answer"
        page.wait_for_function("() => !document.getElementById('unsentlist').textContent.includes('half an answer')")
    finally:
        reply.fill("")
        page.locator("tr[data-composer='true'] button.ghost", has_text="Cancel").first.click()
        desk.post("/drop", {"seq": made})


def test_a_file_comment_being_written_outlives_the_poll(page, desk):
    card = sample(page)
    card.locator(".filehead button[data-tip='Comment on this file']").first.click()
    page.wait_for_selector(".filenote.writing")
    page.locator(".filenote.writing textarea").fill("about the file as a whole")

    # The page redraws itself while it is read, and the box a comment is being written in must survive that.
    page.evaluate("() => { document.getElementById('main').blur(); document.activeElement.blur(); }")
    page.evaluate("() => tick()")
    # Held a moment past the round: what is being asked is that the box was left alone, so a redraw that would take it
    # away must have every chance to happen.
    page.wait_for_timeout(200)
    assert page.locator(".filenote.writing").count() == 1
    assert page.locator(".filenote.writing textarea").input_value() == "about the file as a whole"
    page.locator(".filenote.writing button.ghost", has_text="Cancel").first.click()


def test_a_comment_can_be_reached_by_its_number(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    saying = f"reached by number, number {len(desk.get('/comments')) + 1}"
    submit(page, saying)
    made = desk.get("/comments")[-1]["seq"]
    # Settled and in a file marked reviewed, which is everything that would keep it out of sight.
    page.locator(f"#note-{made} button.solid").filter(has_text="Resolve").click()
    page.wait_for_selector(f"#note-{made} .thread.folded")
    card.locator("input[type=checkbox]").check()
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")

    # '#' from anywhere asks for a number, and the number is the one an agent refers to the comment by.
    page.keyboard.press("#")
    assert page.evaluate("() => document.activeElement.id") == "goto"
    page.keyboard.type(str(made))
    page.keyboard.press("Enter")
    page.wait_for_function(
        """(seq) => {
          const thread = document.getElementById(`note-${seq}`);
          if (!thread) return false;
          const box = thread.getBoundingClientRect();
          const covered = document.querySelector("header").getBoundingClientRect().bottom;
          return box.top >= covered && box.bottom < window.innerHeight;
        }""",
        arg=made,
        timeout=8000,
    )
    assert saying in page.locator(f"#note-{made}").inner_text()
    # Unfolded, not merely on screen: a settled thread folds to an outline of its remark, which is not reading it.
    assert page.locator(f"#note-{made} .thread.folded").count() == 0
    assert page.locator(f"#note-{made} .actions").count() == 1

    # Shown for being gone to rather than for good: with the settled threads hidden, scrolled out of sight or the header
    # asked again, it is hidden as well.
    flip(page, "hideclosed")
    page.locator(f"#note-{made}").wait_for(state="hidden")
    page.keyboard.press("#")
    page.keyboard.type(str(made))
    page.keyboard.press("Enter")
    page.locator(f"#note-{made}").wait_for(state="visible")
    size = page.viewport_size
    page.set_viewport_size({"width": size["width"], "height": 300})
    # Scrolled once the aim is over, since it keeps the thread under the reader for a few frames after it lands.
    at_rest(page, frames=10)
    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    page.locator(f"#note-{made}").wait_for(state="hidden")
    page.set_viewport_size(size)
    page.keyboard.press("#")
    page.keyboard.type(str(made))
    page.keyboard.press("Enter")
    page.locator(f"#note-{made}").wait_for(state="visible")
    flip(page, "hideclosed")
    flip(page, "hideclosed")
    page.locator(f"#note-{made}").wait_for(state="hidden")
    flip(page, "hideclosed")

    # A number no comment answers to says so rather than going anywhere.
    page.keyboard.press("#")
    page.keyboard.type("999999")
    page.keyboard.press("Enter")
    assert page.locator("#goto.lost").count() == 1
    page.locator("section.file[data-path='sample.py'] input[type=checkbox]").uncheck()


def test_a_file_holding_an_unread_comment_opens_itself(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    card = page.locator("section.file[data-path='added.py']")
    card.locator("input[type=checkbox]").check()
    page.wait_for_selector("section.file[data-path='added.py'][data-open='false']")
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    comments_reach(page)
    # Reviewed and read: nothing asks for it to be open.
    assert page.locator("section.file[data-path='added.py']").get_attribute("data-open") == "false"

    # Away while it arrives, since a poll landing on an open page would show it and reading it is what folds the file
    # away again: what is being asked here is what the reader finds on coming back.
    page.goto("about:blank")
    arrived = desk.post(
        "/comments",
        [{"branch": branch, "path": "added.py", "line": 1, "side": "new", "text": "arrived after you read it"}],
    )["seqs"][0]
    page.go_back(wait_until="load")
    page.wait_for_selector("section.file")
    comments_reach(page)
    # A remark the reader has never been shown is not hidden behind a file they had finished with.
    again = page.locator("section.file[data-path='added.py']")
    assert again.get_attribute("data-open") == "true"
    assert "arrived after you read it" in again.inner_text()

    # Shown once, it stops asking: the file goes back to being folded away. Brought in front of the reader, as below.
    read(page, arrived)
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    comments_reach(page)
    assert page.locator("section.file[data-path='added.py']").get_attribute("data-open") == "false"

    # One that arrives already settled is unread too, so it opens its file and shows the thread rather than an outline.
    # Away while it arrives, as above: a poll landing on the open page shows it, and what is asked here is what the
    # reader finds on coming back.
    page.goto("about:blank")
    made = desk.post(
        "/comments",
        [{"branch": branch, "path": "added.py", "line": 1, "side": "new", "text": "settled before you saw it"}],
    )["seqs"][0]
    desk.post("/resolve", {"seq": [made]}, agent=AGENT)
    page.go_back(wait_until="load")
    page.wait_for_selector("section.file")
    comments_reach(page)
    assert page.locator("section.file[data-path='added.py']").get_attribute("data-open") == "true"
    assert page.locator(f"#note-{made} .thread.folded").count() == 0
    assert "settled before you saw it" in page.locator(f"#note-{made}").inner_text()

    # Read now, so the file closes again - and it holds its header alone until something asks for its lines. Brought
    # in front of the reader first: the file's first line holds every thread earlier tests left there, and a thread
    # below the fold has not been read.
    read(page, made)
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    comments_reach(page)
    card = page.locator("section.file[data-path='added.py']")
    assert card.get_attribute("data-open") == "false"
    assert card.locator(".body table").count() == 0

    # Opened again, the thread is folded to its remark: it has been shown once and it is settled, so what is left of it
    # is a line saying so rather than the whole exchange.
    card.locator(".filehead .grow").click()
    page.wait_for_selector(f"#note-{made} .thread")
    assert page.locator(f"#note-{made} .thread.done").count() == 1
    assert page.locator(f"#note-{made} .thread.folded").count() == 1
    page.locator("section.file[data-path='added.py'] input[type=checkbox]").uncheck()


def test_the_panel_buttons_never_move(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    named = ["moved", "logopen", "logretry", "logbind", "logsync", "logclose"]
    widths = page.evaluate(
        "(named) => named.map((id) => Math.round(document.getElementById(id).getBoundingClientRect().width))", named
    )
    assert all(width > 0 for width in widths)

    desk.post(
        "/comments",
        {
            "comments": [
                {"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "waiting to go"}
            ],
            "github": True,
        },
    )
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    # Open as it was left, and something is waiting now, which changes what can be pressed but never where anything is.
    page.wait_for_selector("#log[data-open='true']")
    after = page.evaluate(
        "(named) => named.map((id) => Math.round(document.getElementById(id).getBoundingClientRect().width))", named
    )
    assert after == widths
    assert page.locator("#logdot").get_attribute("data-on") == "true"
    # The dot is out of the flow, so the label it is shown beside stays centred in its button.
    centred = page.evaluate(
        """() => {
          const button = document.getElementById('logopen');
          const range = document.createRange();
          range.selectNodeContents(button.firstChild);
          const words = range.getBoundingClientRect();
          const box = button.getBoundingClientRect();
          return Math.abs((words.left + words.right) / 2 - (box.left + box.right) / 2);
        }"""
    )
    assert centred < 1.5
    page.locator("#logclose").click()


def test_a_sync_that_could_not_happen_says_so_where_the_reader_is(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    knows = [
        {"match": "repos/someone/somewhere --jq", "out": "someone/somewhere"},
        {"match": "pr list", "out": json.dumps([{"number": 7, "url": "u", "title": "t", "headRefName": branch}])},
    ]
    desk.github_answers(rules=knows)
    gen_diff_data.run(desk.repo, "remote", "add", "origin", "https://github.com/someone/somewhere.git")
    try:
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})["ok"]
        until(lambda: (desk.get("/data")["branches"][0]["pr"] or {}).get("number") == 7)
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        assert page.locator("#toast").get_attribute("data-open") == "false"

        # GitHub refuses the sync, and the panel it happened in is not where the reader is looking.
        desk.github_answers(rules=[{"match": "graphql", "code": 1, "err": "gh: Bad credentials (HTTP 401)"}, *knows])
        page.locator("#logopen").click()
        page.wait_for_selector("#log[data-open='true']")
        page.locator("#logsync").click()
        page.wait_for_selector("#toast[data-open='true']", timeout=30000)
        assert page.locator("#toastwhere").inner_text() == "PR #7"
        assert page.locator("#toastmark").inner_text() == "sync failed"
        assert "401" in page.locator("#toastsaid").inner_text()
        # Said on one line, so the whole of the reason is held on the row for a window too narrow to show it.
        assert "401" in page.locator("#toast").get_attribute("data-tip")
        assert page.locator("#toast").bounding_box()["height"] < 40

        # It stays until dismissed, since a reason worth reading is worth reading at leisure.
        page.locator("#logclose").click()
        assert page.locator("#toast").get_attribute("data-open") == "true"
        page.locator("#toast").click()
        assert page.locator("#toast").get_attribute("data-open") == "false"
    finally:
        gen_diff_data.run(desk.repo, "remote", "remove", "origin")
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")


def test_a_reply_below_the_fold_is_not_taken_for_read(page, desk):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    saying = f"answered out of sight, number {len(desk.get('/comments')) + 1}"
    submit(page, saying)
    made = desk.get("/comments")[-1]["seq"]
    # Resolved by the reader, so folded, then answered by an agent: it shows itself again until they have had it.
    page.locator(f"#note-{made} button.solid").filter(has_text="Resolve").click()
    page.wait_for_selector(f"#note-{made} .thread.folded")
    desk.post("/reply", {"seq": made, "text": "settled it"}, agent=AGENT)
    page.evaluate("() => loadNotes()")

    # Redrawn twice with the thread out of the reader's view: building it is what used to count as reading it, so the
    # second redraw is where a thread wrongly marked read folds itself away.
    away = page.evaluate(
        """async (seq) => {
          const seen = [];
          for (let visit = 0; visit < 2; visit += 1) {
            window.scrollTo(0, 0);
            document.getElementById(`note-${seq}`).scrollIntoView({block: 'center'});
            window.scrollBy(0, window.innerHeight * 3);
            render();
            await new Promise((done) => setTimeout(done, 250));
            seen.push(Boolean(document.querySelector(`#note-${seq} .thread.folded`)));
          }
          return seen;
        }""",
        made,
    )
    assert away == [False, False]
    assert "settled it" in page.locator(f"#note-{made}").inner_text()

    # Brought in front of the reader, it counts as read, and reads as dealt with when they come back to it.
    read(page, made)
    assert page.locator(f"#note-{made} .thread.folded").count() == 0
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    page.wait_for_selector(f"#note-{made} .thread.folded")
    assert page.locator(f"#note-{made} .thread.folded").count() == 1


def test_a_comment_written_on_the_pull_request_shows_whose_it_is_and_is_answered_rather_than_rewritten(page, desk):
    sample(page)
    thread = {
        "id": "T_from_review",
        "isResolved": False,
        "path": "sample.py",
        "line": FIRST_EDIT,
        "startLine": None,
        "originalLine": FIRST_EDIT,
        "originalStartLine": None,
        "diffSide": "RIGHT",
        "comments": {
            "nodes": [
                {
                    "databaseId": 501,
                    "body": "written on the pull request",
                    "path": "sample.py",
                    "createdAt": "2026-08-22T09:00:00Z",
                    "author": {"login": "Milotrince"},
                }
            ]
        },
    }
    desk.github_answers(
        rules=[
            {
                "match": "reviewThreads",
                "out": json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {"headRefName": "feature", "reviewThreads": {"nodes": [thread]}}
                            }
                        }
                    }
                ),
            }
        ]
    )
    try:
        desk.post("/sync", {"repo": "someone/somewhere", "pr": 21})
        # One comment however many syncs this desk has served: a thread already here is recognised, not recorded again.
        (brought,) = [row for row in desk.get("/comments") if row["text"] == "written on the pull request"]
        seq = brought["seq"]
        page.evaluate("() => loadNotes()")
        page.wait_for_selector(f"#note-{seq}")

        # Read like any other, and answered rather than reworded: the remark is its author's word on the copy everyone
        # reads, so the page offers the reply and withholds what would put words in their mouth.
        head = page.locator(f"#note-{seq} .thread > .line").first
        assert head.locator(".who .seq").inner_text() == f"[{seq}]"
        # Whose remark it is stands in the line; when it was said and where it stands are what hovering says.
        assert head.locator(".who .by").inner_text() == "Milotrince"
        assert head.locator(".who").get_attribute("data-tip") == "2026-08-22 09:00, submitted on the pull request"
        assert head.locator("button.edit").count() == 0
        assert head.locator("button.drop").count() == 0
        assert page.locator(f"#note-{seq} .actions button.ghost").filter(has_text="Reply").count() == 1
    finally:
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")


def test_a_remark_an_agent_wrote_reads_as_its_own_and_stays_this_desks_to_change(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    seq = desk.post(
        "/comments",
        {"branch": branch, "path": "sample.py", "line": SECOND_EDIT, "side": "new", "text": "seen by an agent"},
        agent=AGENT,
    )["seq"]
    page.evaluate("() => loadNotes()")
    page.wait_for_selector(f"#note-{seq}")

    head = page.locator(f"#note-{seq} .thread > .line").first
    assert head.locator(".who .by").inner_text() == AGENT
    assert "agent" in head.locator(".who .by").get_attribute("class")
    assert head.locator(".who").get_attribute("data-tip").endswith("submitted here")
    # Written on this desk, so the reader may reword it or take it back before anything sends it.
    assert head.locator("button.edit").count() == 1
    assert head.locator("button.drop").count() == 1


def test_a_thread_says_what_it_owes_the_pull_request_and_sends_it_when_asked(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    knows = [
        {"match": "repos/someone/somewhere --jq", "out": "someone/somewhere"},
        {"match": "pr list", "out": json.dumps([{"number": 41, "url": "u", "title": "t", "headRefName": branch}])},
    ]
    desk.github_answers(rules=knows)
    gen_diff_data.run(desk.repo, "remote", "add", "origin", "https://github.com/someone/somewhere.git")
    try:
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})["ok"]
        until(lambda: (desk.get("/data")["branches"][0]["pr"] or {}).get("number") == 41)
        made = desk.post(
            "/comments",
            [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "a thread to send"}],
        )["seq"]
        desk.post("/reply", {"seq": made, "text": "answered here first"}, agent=AGENT)
        page.reload(wait_until="load")
        page.wait_for_selector(f"#note-{made} .line.reply")

        # A note is written into the thread and stays there: it is read as a note rather than as somebody's answer,
        # it carries no standing, and what the thread owes the pull request is what it was without it.
        page.locator(f"#note-{made} .filehead, #note-{made} .line").first.hover()
        page.locator(f"#note-{made} .line:not(.reply) button.whisperon").click()
        page.locator(f"#note-{made} .line.actions.aside textarea").fill("come back to this after the rebase")
        page.locator(f"#note-{made} .line.actions.aside button").filter(has_text="Reply").click()
        page.wait_for_selector(f"#note-{made} .line.reply.aside:not(.actions)")
        aside = page.locator(f"#note-{made} .line.reply.aside:not(.actions)")
        assert aside.locator(".mark.aside").inner_text() == "whisper"
        assert aside.locator(".who").inner_text() == "you"

        # One for every comment: the note about the remark carries the remark's, and the reply carries its own while
        # nothing stands on it.
        assert page.locator(f"#note-{made} button.whisperon").count() == 2
        assert aside.locator("button.whisperon").count() == 1
        aside.locator("button.whisperon").click()
        page.locator(f"#note-{made} .line.actions.aside textarea").fill("done.")
        page.locator(f"#note-{made} .line.actions.aside button").filter(has_text="Reply").click()
        page.wait_for_function(
            "(seq) => document.querySelectorAll(`#note-${seq} .line.reply.aside:not(.actions)`).length === 2", arg=made
        )
        stepped = page.locator(f"#note-{made} .line.reply.aside:not(.actions)").nth(1)
        assert stepped.evaluate("(line) => parseInt(line.style.marginLeft)") > 0
        assert page.locator(f"#note-{made} .line.reply.aside .mark:not(.aside)").count() == 0

        # What pressing it would do is what it says, so the reader sends a thread knowing what leaves this desk.
        sending = page.locator(f"#note-{made} .actions button.ghost").filter(has_text="Sync").first
        assert "the remark and 1 reply" in sending.get_attribute("data-tip")

        landed = {
            "id": "T_page",
            "isResolved": False,
            "path": "sample.py",
            "line": FIRST_EDIT,
            "startLine": None,
            "originalLine": FIRST_EDIT,
            "originalStartLine": None,
            "diffSide": "RIGHT",
            "comments": {
                "nodes": [
                    {
                        "databaseId": 701,
                        "body": "a thread to send",
                        "path": "sample.py",
                        "createdAt": "2026-08-22T09:00:00Z",
                        "author": {"login": "duburcqa"},
                    }
                ]
            },
        }
        desk.github_answers(
            rules=[
                {"match": "pulls/41/reviews", "out": json.dumps({"html_url": "https://github.com/x/y/pull/41#r1"})},
                {
                    "match": "reviewThreads",
                    "out": json.dumps(
                        {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": [landed]}}}}}
                    ),
                },
                {"match": "/comments/701/replies", "out": json.dumps({"id": 702})},
                *knows,
            ]
        )
        sending.click()
        # Sent, the thread owes nothing, so the button it was sent with is gone and the reply says it is on the PR.
        page.wait_for_function(
            """(seq) => {
              const buttons = document.querySelectorAll(`#note-${seq} .actions button`);
              return ![...buttons].some((button) => button.textContent === "Sync");
            }""",
            arg=made,
        )
        assert page.locator(f"#note-{made} .line.reply:not(.aside) .mark").first.inner_text() == "on the PR"
        row = {row["seq"]: row for row in desk.get("/comments")}[made]
        assert (row["github"], row["replies"][0]["github"]) == ("posted", "posted")
        assert (row["replies"][1]["whisper"], row["replies"][1]["github"]) == (True, "none")

        # A reply reworded once it is on the pull request owes the thread again, and the button says what it carries.
        assert desk.post("/edit", {"seq": made, "reply": 0, "text": "answered here, better"})["ok"]
        page.reload(wait_until="load")
        resend = page.locator(f"#note-{made} .actions button.ghost").filter(has_text="Sync").first
        assert resend.get_attribute("data-tip") == "Send 1 rewording to PR #41"
        assert page.locator(f"#note-{made} .line.reply:not(.aside) .mark.outdated").inner_text() == "rewording not sent"
    finally:
        gen_diff_data.run(desk.repo, "remote", "remove", "origin")
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")


def test_the_comments_panel_sends_one_thread_from_its_row_and_every_thread_the_pull_request_holds(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    knows = [
        {"match": "repos/someone/somewhere --jq", "out": "someone/somewhere"},
        {"match": "pr list", "out": json.dumps([{"number": 42, "url": "u", "title": "t", "headRefName": branch}])},
    ]
    desk.github_answers(rules=knows)
    gen_diff_data.run(desk.repo, "remote", "add", "origin", "https://github.com/someone/somewhere.git")
    try:
        assert desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})["ok"]
        until(lambda: (desk.get("/data")["branches"][0]["pr"] or {}).get("number") == 42)
        # Named apart from anything this desk already holds: the same thread sent once owes nothing the second time.
        held = len(desk.get("/comments"))
        texts = [f"already on the PR, number {held + 1}", f"and this one too, number {held + 2}"]
        made = [
            desk.post(
                "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": text}]
            )["seq"]
            for text in texts
        ]
        threads = [
            {
                "id": f"T_row{number}",
                "isResolved": False,
                "path": "sample.py",
                "line": FIRST_EDIT,
                "startLine": None,
                "originalLine": FIRST_EDIT,
                "originalStartLine": None,
                "diffSide": "RIGHT",
                "comments": {
                    "nodes": [
                        {
                            "databaseId": 800 + number,
                            "body": text,
                            "path": "sample.py",
                            "createdAt": "2026-08-22T09:00:00Z",
                            "author": {"login": "duburcqa"},
                        }
                    ]
                },
            }
            for number, text in enumerate(texts)
        ]
        answering = [
            {"match": "pulls/42/reviews", "out": json.dumps({"html_url": "https://github.com/x/y/pull/42#r1"})},
            {
                "match": "reviewThreads",
                "out": json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": threads}}}}}),
            },
            {"match": "/replies", "out": json.dumps({"id": 900})},
            *knows,
        ]
        desk.github_answers(rules=answering)
        for seq in made:
            assert desk.post("/publish", {"seq": [seq], "repo": "someone/somewhere", "pr": 42})["ok"]
        for seq in made:
            desk.post("/reply", {"seq": seq, "text": f"answered after the send, {seq}"}, agent=AGENT)
        page.reload(wait_until="load")
        page.locator("#logopen").click()
        page.wait_for_selector("#log[data-open='true']")

        # One thread out of its own row, saying what pressing it would carry.
        row = page.locator(f".logrow:has-text('{texts[0]}')").first
        sending = row.locator(".mark.act").first
        assert "1 reply" in sending.get_attribute("data-tip")
        desk.github_answers(rules=answering)
        sending.click()
        page.wait_for_function(
            """(text) => ![...document.querySelectorAll('.logrow')].some(
                 (row) => row.textContent.includes(text) && row.querySelector('.mark.act'))""",
            arg=texts[0],
        )
        rows = {row["seq"]: row for row in desk.get("/comments")}
        assert rows[made[0]]["replies"][0]["github"] == "posted"
        assert rows[made[1]]["replies"][0]["github"] == "none"

        # Then every thread the pull request already holds, which is the sweep worth having once several have moved on.
        desk.github_answers(rules=answering)
        assert page.locator("#logsend").is_enabled()
        page.locator("#logsend").click()
        until(lambda: {row["seq"]: row for row in desk.get("/comments")}[made[1]]["replies"][0]["github"] == "posted")
    finally:
        gen_diff_data.run(desk.repo, "remote", "remove", "origin")
        desk.github_answers(code=1, err="gh: Not Found (HTTP 404)")
        desk.post("/scan", {"dir": str(desk.repo), "base": "main", "refs": [branch]})
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")


def test_a_comment_being_written_survives_the_reader_walking_away_from_it(page):
    # Short enough that a file the reader has left is well outside what the page holds around them.
    page.set_viewport_size({"width": 1200, "height": 380})
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    path = page.evaluate("() => data.branches[0].files[0].path")
    card = page.locator(f"section.file[data-path='{path}']")
    line = card.locator("tr.a[data-line]").first
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    page.locator("tr[data-composer] textarea").fill("half written, and worth keeping")

    # Away to the end of the review and back: the lines the box hangs among are what a walk away lets go of, and the
    # words go with them unless the card holding them is kept.
    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    page.wait_for_timeout(400)
    assert card.locator(".body[data-filled='true']").count() == 1
    page.evaluate("() => window.scrollTo(0, 0)")
    page.wait_for_timeout(400)
    assert page.locator("tr[data-composer] textarea").input_value() == "half written, and worth keeping"


def test_a_comment_being_written_survives_the_gap_beside_it_being_filled(page):
    card = sample(page)
    line = card.locator("tr.a[data-line]").first
    number = line.get_attribute("data-line")
    line.locator("td.code").first.hover()
    line.locator("button.pin").first.click()
    page.locator("tr[data-composer] textarea").fill("half written, and worth keeping")
    with page.expect_response(lambda answer: "/lines" in answer.url):
        card.locator("button.expand").first.click()
    settle(page)
    # The card is built again around the lines brought in, and the box goes on hanging under the line it was opened
    # on, its words and the line picked for it kept, however far down the card that line now sits.
    box = page.locator("tr[data-composer]")
    assert box.count() == 1
    assert box.locator("textarea").input_value() == "half written, and worth keeping"
    assert box.evaluate("node => node.previousElementSibling.dataset.line") == number
    assert page.locator("tr.sel").count() == 1
    assert page.locator("tr.sel").first.get_attribute("data-line") == number


def test_a_comment_being_written_survives_another_being_sent(page):
    card = sample(page)
    lines = card.locator("tr.a[data-line]")
    number = lines.nth(0).get_attribute("data-line")
    lines.nth(0).locator("td.code").first.hover()
    lines.nth(0).locator("button.pin").first.click()
    page.locator("tr[data-composer] textarea").fill("half written, and worth keeping")
    lines.nth(1).locator("td.code").first.hover()
    lines.nth(1).locator("button.pin").first.click()
    assert page.locator("tr[data-composer]").count() == 2
    # Sent from the second box on its own, then added to the review from a third: the page is drawn again either way,
    # and the first box has to come through both with its words, under its line.
    page.locator("tr[data-composer] textarea").nth(1).fill("said and gone")
    page.locator("tr[data-composer] button.solid.direct").nth(1).click()
    page.wait_for_function("() => document.querySelectorAll('tr[data-composer]').length === 1")
    lines.nth(1).locator("td.code").first.hover()
    lines.nth(1).locator("button.pin").first.click()
    page.locator("tr[data-composer] textarea").nth(1).fill("kept for the review")
    page.locator("tr[data-composer] button.solid:not(.direct)").nth(1).click()
    page.wait_for_selector("#tray[data-open='true']")
    box = page.locator("tr[data-composer]")
    assert box.count() == 1
    assert box.locator("textarea").input_value() == "half written, and worth keeping"
    assert box.evaluate("node => node.previousElementSibling.dataset.line") == number
    assert page.evaluate("() => document.activeElement.closest('tr[data-composer]') !== null")


def test_a_note_being_written_survives_the_poll_redrawing_its_thread(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    made = desk.post(
        "/comments",
        [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": "a thread to note on"}],
    )["seq"]
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made} .thread")
    page.locator(f"#note-{made} .line").first.hover()
    page.locator(f"#note-{made} .line:not(.reply) button.whisperon").click()
    page.locator(f"#note-{made} .line.actions.aside textarea").fill("half a note, and worth keeping")
    # A reply landing meanwhile, and the poll that reads it once the box has lost the keyboard: the thread is drawn
    # again around the reply, and the box has to come through with its words, still on the remark.
    desk.post("/reply", {"seq": made, "text": "answered from elsewhere"}, agent=AGENT)
    # On the bar's own padding: a press on the bar is what drops the keyboard, and one landing in the filter would
    # only move it there.
    page.locator("header").click(position={"x": 4, "y": 4})
    page.evaluate("() => tick()")
    page.wait_for_selector(f"#note-{made} .line.reply:not(.aside)")
    box = page.locator(f"#note-{made} .line.actions.aside")
    assert box.count() == 1
    assert box.locator("textarea").input_value() == "half a note, and worth keeping"
    assert box.evaluate("(line) => line.previousElementSibling.matches('.line:not(.reply)')")
    box.locator("button").filter(has_text="Reply").click()
    page.wait_for_selector(f"#note-{made} .line.reply.aside:not(.actions)")
    assert page.locator(f"#note-{made} .line.actions.aside").count() == 0
    assert "half a note, and worth keeping" in page.locator(f"#note-{made} .line.reply.aside .said").inner_text()


def test_reaching_a_comment_in_a_file_far_from_the_reader_lands_on_it(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    # Written on the first file of the review, which is what a reader standing at the end of it is nowhere near.
    path = page.evaluate("() => data.branches[0].files[0].path")
    line = page.evaluate(
        "(path) => (data.branches[0].files.find((file) => file.path === path).lines.find((row) => row[0] !== 'h'))[2]",
        path,
    )
    saying = f"far from where the reader stands, number {len(desk.get('/comments')) + 1}"
    made = desk.post("/comments", [{"branch": branch, "path": path, "line": line, "side": "new", "text": saying}])[
        "seq"
    ]
    # Short enough that the top of the review is well beyond what the page holds around a reader at the end of it.
    page.set_viewport_size({"width": 1200, "height": 380})
    page.reload(wait_until="load")
    page.wait_for_selector("section.file")
    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    page.wait_for_timeout(400)
    assert page.locator(f"section.file[data-path='{path}'] .body[data-filled='true']").count() == 0

    # One press: the file is built for it, and the thread is where the reader is looking rather than a screenful below.
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    page.locator(".logrow").filter(has_text=saying).first.click()
    # Built for the press rather than for the arrival: waiting on the scroll to bring the file within reach leaves the
    # aim pointing at a card holding nothing, which is how a jump used to land a screenful short of the thread.
    assert page.locator(f"#note-{made}").count() == 1
    # Redrawn the moment the aim sets off, which is what the poll does every few seconds: the thread the reader pressed
    # for is a new node afterwards, and an aim holding on to the old one reads the rect of something detached, which
    # carries the reader off to wherever that answers with.
    page.evaluate("() => render()")
    # Where the aim says it leaves it: the middle of what the reader can see, or as near as the page can be scrolled
    # when the thread is at the very top of it. Merely being somewhere on screen is what a chase that gives up halfway
    # also achieves, which is why what the aim promises is what is asked for.
    centred = """(seq) => {
      const box = document.getElementById(`note-${seq}`);
      if (!box) return null;
      const covered = document.querySelector('header').getBoundingClientRect().bottom;
      const rect = box.getBoundingClientRect();
      const middle = Math.max(0, (window.innerHeight - covered - rect.height) / 2);
      const off = rect.top - covered - middle;
      return Math.abs(off) < 4 || window.scrollY === 0 ? Math.round(window.scrollY) + 1 : null;
    }"""
    assert until(lambda: page.evaluate(centred, made), seconds=6.0)

    # Still centred once the files the jump flew past have been built: each one stands at what its lines measure rather
    # than at what was reserved for them, and settling them under the reader is what walked the page away from the
    # comment they pressed for, one file at a time, for as long as the aim kept chasing it. Where the page holds the
    # thread by scrolling a few pixels for it, it is the thread's place that is asked after, not the scroll's.
    page.wait_for_timeout(900)
    assert page.evaluate(centred, made)
    assert page.evaluate(
        """(seq) => {
          const box = document.getElementById(`note-${seq}`).getBoundingClientRect();
          const covered = document.querySelector('header').getBoundingClientRect().bottom;
          return box.top >= covered - 2 && box.bottom <= window.innerHeight + 2;
        }""",
        made,
    )

    # A thread taller than the view is reached at what was said last, which stands in the middle: centring the whole
    # thread leaves its latest reply below the view.
    for number in range(6):
        desk.post("/reply", {"seq": made, "text": f"answer {number}\n\nwith\n\nseveral\n\nlines"}, agent=AGENT)
    desk.post("/reply", {"seq": made, "text": "said last"}, agent=AGENT)
    page.evaluate("() => tick()")
    page.wait_for_selector(f"#note-{made} .line.reply:has-text('said last')")
    assert page.evaluate(
        "(seq) => document.getElementById(`note-${seq}`).getBoundingClientRect().height > window.innerHeight", made
    )
    page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
    page.locator("#logopen").click()
    page.wait_for_selector("#log[data-open='true']")
    page.locator(".logrow").filter(has_text=saying).first.click()
    latest = """(seq) => {
      const replies = document.querySelectorAll(`#note-${seq} .line.reply`);
      const rect = replies[replies.length - 1].getBoundingClientRect();
      const covered = document.querySelector('header').getBoundingClientRect().bottom;
      const off = rect.top - covered - Math.max(0, (window.innerHeight - covered - rect.height) / 2);
      return Math.abs(off) < 4;
    }"""
    assert until(lambda: page.evaluate(latest, made), seconds=6.0)
    page.wait_for_timeout(900)
    assert page.evaluate(latest, made)


def test_going_back_from_a_comment_returns_to_the_place_left(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    # Written on the first file of the review, far from a reader standing at the end of it.
    path = page.evaluate("() => data.branches[0].files[0].path")
    line = page.evaluate(
        "(path) => (data.branches[0].files.find((file) => file.path === path).lines.find((row) => row[0] !== 'h'))[2]",
        path,
    )
    said = {"branch": branch, "path": path, "line": line, "side": "new", "text": "gone to and come back from"}
    made = desk.post("/comments", [said])["seq"]
    # Threads on the files the reader passes between the two places, each with a box to reply in: enough of them that
    # going back builds again a file let go of on the way, and a box drawn at a size it does not keep moves the place
    # the reader is put back on. Dropped afterwards, since the files they lengthen are where later tests look.
    passing = []
    try:
        for passed, count in (("added.py", 8), ("sample.py", 24)):
            numbers = page.evaluate(
                "(path) => data.branches[0].files.find((file) => file.path === path).lines"
                ".filter((row) => row[0] !== 'h' && row[2]).map((row) => row[2])",
                passed,
            )
            threads = [
                {"branch": branch, "path": passed, "line": number, "side": "new", "text": "passed by"}
                for number in numbers[-count:]
            ]
            passing += desk.post("/comments", threads)["seqs"]
        page.set_viewport_size({"width": 1200, "height": 380})
        page.reload(wait_until="load")
        page.wait_for_selector("section.file")
        assert page.locator("#goback").is_disabled()
        # The file under the bar and how far it has been scrolled under it, which is what the reader is reading.
        standing = """() => {
          const covered = document.querySelector('header').getBoundingClientRect().bottom;
          const cards = [...document.querySelectorAll('section.file')];
          const card = cards.find((one) => one.getBoundingClientRect().bottom > covered);
          return [card.dataset.path, Math.round(card.getBoundingClientRect().top - covered)];
        }"""
        places = []
        for start in ("() => window.scrollTo(0, document.body.scrollHeight)", "() => window.scrollTo(0, 0)"):
            page.evaluate(start)
            page.wait_for_timeout(400)
            places.append(page.evaluate(standing))
            page.locator("#goto").fill(str(made))
            page.locator("#goto").press("Enter")
            page.wait_for_function("(seq) => document.querySelector(`#note-${seq} .thread.found`)", arg=made)
            page.wait_for_timeout(900)

        # Back where the reader was before each jump, one jump at a time, by the key or the button joined to the box
        # that goes to a comment, and nowhere further once every jump is undone.
        backs = (
            ("keydown", lambda: page.locator("body").press("b")),
            ("click", lambda: page.locator("#goback").click()),
        )
        for (kind, back), left in zip(backs, reversed(places), strict=True):
            # A file built at another height than it stood at moves everything below it on the frame after the jump,
            # which fonts make happen on some machines and not others: the place is aimed at until it lands, wherever
            # that is. Moved on that frame rather than after a delay, which a loaded machine stretches past the landing.
            page.evaluate(
                """(kind) => document.addEventListener(kind, () => requestAnimationFrame(() => {
                  document.querySelector('section.file').style.marginTop = '150px';
                }), { once: true })""",
                kind,
            )
            back()
            # Waited out by what the page says rather than by a guessed pause: a loaded machine delivers frames slowly,
            # and the aim corrects one frame in two until it lands.
            page.wait_for_function("() => reaching === null && !centring")
            reached = page.evaluate(standing)
            page.evaluate("() => { document.querySelector('section.file').style.marginTop = ''; }")
            assert reached[0] == left[0]
            assert abs(reached[1] - left[1]) <= 2
        assert page.locator("#goback").is_disabled()
    finally:
        for seq in passing:
            desk.post("/drop", {"seq": seq})


def test_a_remark_and_a_reply_both_say_when_they_were_said_and_where_they_were_written(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    saying = f"asked when and where, number {len(desk.get('/comments')) + 1}"
    made = desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": saying}]
    )["seq"]
    desk.post("/reply", {"seq": made, "text": "answered here"}, agent=AGENT)
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made} .line.reply")

    # Written here and answered here, so both say so, each with the time it was said.
    head = page.locator(f"#note-{made} .thread > .line").first
    assert head.locator(".who").get_attribute("data-tip").endswith(", submitted here")
    # Said by the tag alone: the words of the remark beside it say nothing when pointed at.
    head.locator(".said .text").hover()
    page.wait_for_timeout(600)
    assert page.locator("#tip").is_hidden()
    answer = page.locator(f"#note-{made} .line.reply .who").first
    assert answer.get_attribute("data-tip").endswith(", submitted here")
    assert re.match(r"^[0-9]", answer.get_attribute("data-tip"))

    # Where it was written stands whatever becomes of it: sending it to the pull request is what the mark on the right
    # of the line is for, and a remark written here reads as written here for as long as it exists.
    page.evaluate(
        """(seq) => {
          const note = notes.sent.find((one) => one.seq === seq);
          note.github = 'posted';
          note.replies[0].github = 'posted';
          render();
        }""",
        made,
    )
    assert (
        page.locator(f"#note-{made} .thread > .line .who").first.get_attribute("data-tip").endswith(", submitted here")
    )
    assert page.locator(f"#note-{made} .line.reply .who").first.get_attribute("data-tip").endswith(", submitted here")


def test_a_reply_says_whose_it_is_in_its_own_voice(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    saying = f"answered in two voices, number {len(desk.get('/comments')) + 1}"
    made = desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": saying}]
    )["seq"]
    desk.post("/reply", {"seq": made, "text": "said by an agent"}, agent=AGENT)
    desk.post("/reply", {"seq": made, "text": "> quoted\n\nsaid by the reader"})
    desk.post("/reply", {"seq": made, "text": "said by another agent"}, agent="astra")
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made} .line.reply")

    # The name is read in the colour of the rule down the side of its reply, and neither takes the ink of the words:
    # whose words they are is the one thing a reader picks out of a thread at a glance.
    told = page.evaluate(
        """(seq) =>
          [...document.querySelectorAll(`#note-${seq} .line.reply`)].map((line) => ({
            name: getComputedStyle(line.querySelector('.who')).color,
            rule: getComputedStyle(line).borderLeftColor,
            words: getComputedStyle(line.querySelector('.said .text')).color,
          }))""",
        made,
    )
    assert len(told) == 3
    assert [row["name"] == row["rule"] for row in told] == [True, True, True]
    assert [row["name"] != row["words"] for row in told] == [True, True, True]
    # The reader and each agent in a voice of their own: two agents never read as one.
    assert len({row["name"] for row in told}) == 3


def test_a_reply_pressed_twice_while_it_is_out_is_said_once(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    saying = f"answered under a slow server, number {len(desk.get('/comments')) + 1}"
    made = desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": saying}]
    )["seq"]
    page.reload(wait_until="load")
    page.wait_for_selector(f"#note-{made}")

    # A server that takes its time leaves the page looking frozen, which is exactly when a reader presses again.
    page.route("**/reply", lambda route: page.wait_for_timeout(600) or route.continue_())
    thread = page.locator(f"#note-{made}")
    thread.locator("textarea").first.fill("said once under a slow server")
    send = thread.locator("button.ghost").filter(has_text="Reply")
    for _ in range(4):
        send.dispatch_event("click")
    page.wait_for_function(f"() => document.querySelectorAll('#note-{made} .reply').length === 1")
    page.wait_for_timeout(900)

    said = {row["seq"]: row for row in desk.get("/comments")}[made]
    assert [reply["text"] for reply in said["replies"]] == ["said once under a slow server"]

    # The same holds for whatever asks, button or not: two identical exchanges at once are one exchange.
    page.evaluate(
        """(seq) => {
          const saying = { seq, text: 'said once by two callers', who: 'you' };
          return Promise.all([post('reply', saying), post('reply', saying)]);
        }""",
        made,
    )
    page.wait_for_timeout(900)
    twice = {row["seq"]: row for row in desk.get("/comments")}[made]
    assert [reply["text"] for reply in twice["replies"]] == [
        "said once under a slow server",
        "said once by two callers",
    ]


def test_the_semantic_view_faces_both_versions_and_comments_on_the_line_shown(page, desk):
    # Folding deleted code is a choice of the semantic view, offered once that view is on.
    assert page.locator("#hidedeleted").is_disabled()
    flip(page, "semantic")
    assert page.locator("#hidedeleted").is_enabled()
    page.wait_for_function("() => aligned.files !== null")
    card = page.locator("section.file[data-path='pkg/sub/deep.py']")
    card.scroll_into_view_if_needed()
    edited = card.locator("table.aligned tr[data-new-no='2']")
    edited.wait_for()
    assert edited.locator("td.code").first.inner_text() == "    return 1"
    assert edited.locator("td.code .tok").all_inner_texts() == ["1", "2"]
    # A deleted class is shown line by line, with no bar to open first.
    bar = card.locator("tr.sfold.deleted")
    deleted = card.locator("table.aligned tr[data-old-no='6']")
    assert deleted.is_visible() and not bar.is_visible()
    assert deleted.locator("td.code").first.inner_text() == "class Square:"
    # Folding deleted code puts every block of it behind its bar, which opens that one block alone.
    flip(page, "hidedeleted")
    assert bar.is_visible() and not deleted.is_visible()
    assert "lines deleted: Square" in bar.inner_text()
    bar.click()
    assert deleted.is_visible() and not bar.is_visible()
    # Asked again, the fold takes in the block opened by hand, and it holds across a reload.
    flip(page, "hidedeleted")
    flip(page, "hidedeleted")
    assert not deleted.is_visible()
    page.reload(wait_until="load")
    page.wait_for_function("() => aligned.files !== null")
    card.scroll_into_view_if_needed()
    bar.wait_for()
    assert not deleted.is_visible()
    flip(page, "hidedeleted")
    assert deleted.is_visible()
    # A file that is no Python is still read as a line diff.
    sample(page).scroll_into_view_if_needed()
    sample(page).locator("tr[data-line]").first.wait_for()
    assert sample(page).locator("table.aligned").count() == 0
    # The lines of a file the reader has gone well past are let go, so they are come back to before being commented on.
    card.scroll_into_view_if_needed()
    edited.wait_for()
    edited.locator("td.code").last.hover()
    edited.locator("button.pin").click()
    submit(page, "on the new return")
    note = until(lambda: next((note for note in desk.get("/comments") if note["text"] == "on the new return"), None))
    assert (note["path"], note["line"], note["side"]) == ("pkg/sub/deep.py", 2, "new")
    # The reader's choice of view outlives a reload.
    page.reload()
    page.wait_for_selector("section.file")
    assert page.locator("#semantic").get_attribute("aria-pressed") == "true"
    # Left behind, the comment would reopen a file other tests fold away.
    desk.post("/drop", {"seq": note["seq"]})


def test_a_remark_and_a_reply_are_reacted_to_from_the_page(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    saying = f"worth an emoji, number {len(desk.get('/comments')) + 1}"
    made = desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": saying}]
    )["seq"]
    desk.post("/reply", {"seq": made, "text": "said by an agent"}, agent=AGENT)
    desk.post("/react", {"seq": made, "reply": 0, "content": "EYES"})
    page.reload(wait_until="load")
    thread = page.locator(f"#note-{made}")

    # A reaction is shown with its count, and pressing the reader's own takes it back.
    seen = thread.locator(".line.reply .react.mine[data-content='EYES']")
    assert seen.inner_text() == "\U0001f440 1"
    seen.click()
    page.wait_for_selector(f"#note-{made} .line.reply .react[data-content='EYES']", state="detached")

    # The remark's is picked from the smiley, and the setting decides whether it waits for the thread's send.
    page.locator("#settingsopen").click()
    page.locator("#reactnow").click()
    page.locator("#settingsopen").click()
    head = thread.locator(".thread > .line").first
    head.locator("button.reactadd").click()
    head.locator("button.reactadd").click()
    assert head.locator(".reacts.picking").count() == 0
    head.locator("button.reactadd").click()
    with page.expect_request("**/react") as asked:
        head.locator(".reacts.picking .react[data-content='HOORAY']").click()
    assert asked.value.post_data_json["at_once"] is False
    page.wait_for_selector(f"#note-{made} .thread > .line .react.mine[data-content='HOORAY']")
    row = {row["seq"]: row for row in desk.get("/comments")}[made]
    assert row["reactions"] == {"HOORAY": {"count": 1, "by": ["you"]}}
    assert row["replies"][0]["reactions"] == {}


def test_the_file_list_follows_the_file_scrolled_onto(page):
    current = "() => document.querySelector('.fileitem[data-current=\"true\"] .name')?.dataset.tip"
    # The diff reads down in the order the list does, each folder's folders before its own files.
    listed = page.evaluate(
        "() => [...document.querySelectorAll('#filelist .fileitem .name')].map((name) => name.dataset.tip)"
    )
    assert listed == page.evaluate(
        "() => [...document.querySelectorAll('section.file')].map((card) => card.dataset.path)"
    )
    first, second = page.evaluate(
        "() => [...document.querySelectorAll('section.file')].map((card) => card.dataset.path)"
    )[:2]
    page.locator(".fileitem .name", has_text=first.split("/")[-1]).first.click()
    page.wait_for_function("() => reaching === null")
    assert page.evaluate(current) == first

    # Scrolled by hand until the second file's head reaches the bar, the list moves its pick there.
    page.wait_for_function(
        """(path) => {
          const card = document.querySelector(`section.file[data-path="${path}"]`);
          const covered = document.querySelector('header').getBoundingClientRect().bottom;
          window.scrollBy(0, card.getBoundingClientRect().top - covered);
          return document.querySelector('.fileitem[data-current="true"] .name')?.dataset.tip === path;
        }""",
        arg=second,
        polling=100,
    )
    # And back, past the first file's head.
    page.evaluate("() => window.scrollTo(0, 0)")
    page.wait_for_function(f"(path) => ({current})() === path", arg=first)

    # A reviewed file hidden by the setting is passed over, as if it were not there.
    page.evaluate(
        "(path) => { document.querySelector(`section.file[data-path='${path}']`).dataset.done = 'true'; }", second
    )
    page.evaluate("() => document.body.classList.add('hide-done')")
    third = page.evaluate("() => [...document.querySelectorAll('section.file')].map((card) => card.dataset.path)")[2]
    try:
        page.wait_for_function(
            """(path) => {
              const card = document.querySelector(`section.file[data-path="${path}"]`);
              const covered = document.querySelector('header').getBoundingClientRect().bottom;
              window.scrollBy(0, card.getBoundingClientRect().top - covered);
              return document.querySelector('.fileitem[data-current="true"] .name')?.dataset.tip === path;
            }""",
            arg=third,
            polling=100,
        )
        page.evaluate("() => window.scrollBy(0, -40)")
        page.wait_for_function(f"(path) => ({current})() === path", arg=first)
    finally:
        page.evaluate("() => document.body.classList.remove('hide-done')")


def test_the_chat_stands_beside_the_diff_and_names_its_lines(page, desk):
    title = f"Beside the diff, number {len(desk.get('/chat')['messages']) + 1}"
    thread = desk.post("/chat", {"title": title, "text": f"jitter shows on `sample.py:{FIRST_EDIT}`"}, agent=AGENT)[
        "thread"
    ]
    # Watched by the agent that opened the thread, named where its words are read in their own colour.
    watching = desk.cli("watch", "--timeout", "30")
    until(lambda: AGENT in desk.get("/watching")["agents"])
    page.evaluate("() => loadNotes()")
    wide = page.locator("#main").bounding_box()["width"]

    # A column of its own, which pushes the diff over rather than covering any of it.
    page.locator("#chatopen").click()
    topic = page.locator(f".chat .topic[data-thread='{thread}']")
    topic.wait_for()
    narrow, beside = page.locator("#main").bounding_box(), page.locator("#chat").bounding_box()
    assert narrow["width"] < wide - 300
    assert narrow["x"] + narrow["width"] <= beside["x"] + 1
    # What an agent said and the reader has not had on screen is marked, until the thread is opened.
    assert topic.locator(".dot").get_attribute("data-on") == "true"
    topic.click()
    page.wait_for_selector(".chat .msg")
    assert page.locator(".chat .msg .who").first.inner_text().startswith(AGENT)

    colour = "(node) => getComputedStyle(node).color"
    try:
        named = page.locator("#chatwho .name").filter(has_text=AGENT)
        named.wait_for()
        assert named.evaluate(colour) == page.locator(".chat .msg .who").first.evaluate(colour)
    finally:
        watching.terminate()
        watching.wait(timeout=30)

    # The box and its button side by side, and a wheel turned past the end of the messages, or over the box or the head,
    # leaves the diff behind the chat where it is.
    box, send = page.locator("#chattext").bounding_box(), page.locator("#chatsend").bounding_box()
    assert send["x"] >= box["x"] + box["width"] and send["y"] < box["y"] + box["height"]
    # And nothing under them but the padding of the box they stand in.
    column = page.locator("#chat").bounding_box()
    assert column["y"] + column["height"] - (box["y"] + box["height"]) <= 10
    page.locator("#chatrows").evaluate("(talk) => { talk.scrollTop = talk.scrollHeight; }")
    before = page.evaluate("() => scrollY")
    for turned in ("#chatrows", "#chattext", "#chatwho"):
        held = page.locator(turned).bounding_box()
        page.mouse.move(held["x"] + held["width"] / 2, held["y"] + held["height"] / 2)
        page.mouse.wheel(0, 600)
    page.wait_for_timeout(300)
    assert abs(page.evaluate("() => scrollY") - before) <= 1

    # Written from the chat, it is the reader's.
    page.locator("#chattext").fill("on it")
    page.locator("#chatsend").click()
    page.wait_for_function("() => document.querySelectorAll('.chat .msg').length === 2")
    said = [message for message in desk.get("/chat")["messages"] if message["thread"] == thread]
    assert (said[-1]["who"], said[-1]["text"]) == ("you", "on it")

    # A line of the diff named in backticks goes to that line.
    page.locator(".chat .msg a.xref").first.click()
    page.wait_for_selector(f"section.file[data-path='sample.py'] tr.flash[data-line='{FIRST_EDIT}']")

    page.locator("#chatback").click()
    assert page.locator(f".chat .topic[data-thread='{thread}'] .dot").get_attribute("data-on") == "false"
    # Left open, it is open again on the next load.
    page.reload(wait_until="load")
    page.wait_for_selector(f".chat .topic[data-thread='{thread}']")
    assert page.locator("#chatopen").get_attribute("aria-pressed") == "true"


def test_the_desks_of_the_machine_are_reached_from_each_other_and_from_their_home(page, desk, mounted):
    home = f"http://127.0.0.1:{os.environ['DIFF_DESK_HOME_PORT']}/"
    # Listed in the settings: the home page of the machine first, then every desk, the one this page is marked.
    page.locator("#settingsopen").click()
    page.wait_for_selector("#deskslist .deskrow")
    assert page.locator("#deskslist .deskrow").first.get_attribute("href") == home
    here = page.locator("#deskslist .deskrow[aria-current='page']")
    assert here.locator(".name").inner_text() == pathlib.Path(desk.repo).name
    # And on the home page, each desk a way to it.
    until(lambda: desk.get("/desks")["desks"])
    page.goto(home, wait_until="load")
    page.wait_for_selector(f"a.desk[href='{desk.url}/']")
    assert page.locator(f"a.desk[href='{desk.url}/'] .name").inner_text() == pathlib.Path(desk.repo).name
    # What the address of the home page asks of a desk, the figures of a phone's layout for one, is carried on to it.
    page.goto(f"{home}?layout", wait_until="load")
    page.wait_for_selector(f"a.desk[href='{desk.url}/?layout']")
    # Reached under a path of its own, as the tailnet serves it, and named without its closing slash, as a phone keeps
    # it typed: it lists the desks all the same, everything it asks for being under that path.
    page.goto(mounted(home.rstrip("/"), "/diff-desk"), wait_until="load")
    page.wait_for_selector(".desk")
    assert page.evaluate("() => location.pathname") == "/diff-desk/"


def test_the_file_list_and_the_chat_are_widened_from_their_edge(page):
    page.locator("#chatopen").click()
    page.locator("#chat .head").wait_for()

    def drag(grip, panel, by):
        box = page.locator(grip).bounding_box()
        x, y = box["x"] + box["width"] / 2, box["y"] + 200
        diff = page.locator("#main").bounding_box()["width"]
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + by / 2, y)
        page.mouse.move(x + by, y)
        # While it is dragged the panel follows the pointer over the diff, which keeps its width, so the diff is laid
        # out again once, when the panel is let go, rather than at every move.
        page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
        assert abs(page.locator(panel).bounding_box()["width"] - (start[panel] + abs(by))) <= 2
        assert page.locator("#main").bounding_box()["width"] == diff
        page.mouse.up()

    start = {panel: page.locator(panel).bounding_box()["width"] for panel in ("aside", "#chat")}
    files, chat = start["aside"], start["#chat"]
    # Each follows its edge, and the diff between them gives way.
    drag("#filesgrip", "aside", 80)
    drag("#chatgrip", "#chat", -100)
    widened = page.locator("aside").bounding_box()["width"], page.locator("#chat").bounding_box()["width"]
    assert abs(widened[0] - (files + 80)) <= 2
    assert abs(widened[1] - (chat + 100)) <= 2
    main, chat_box = page.locator("#main").bounding_box(), page.locator("#chat").bounding_box()
    assert main["x"] >= page.locator("aside").bounding_box()["x"] + widened[0] - 1
    assert main["x"] + main["width"] <= chat_box["x"] + 1

    # Kept for the next load.
    page.reload(wait_until="load")
    page.locator("#chat .head").wait_for()
    assert abs(page.locator("aside").bounding_box()["width"] - widened[0]) <= 2
    assert abs(page.locator("#chat").bounding_box()["width"] - widened[1]) <= 2


def test_an_answer_asked_for_before_another_never_replaces_it(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    # The comments as they stood when the poll asked, handed back only once a later read has been taken.
    held = []

    def hold(route):
        if route.request.method == "GET" and not held:
            held.append((route, route.fetch()))
        else:
            route.fallback()

    page.route("**/comments", hold)
    page.evaluate("() => { window.older = loadNotes(); }")
    # Waited for through the page, which is what lets the route be handed the request.
    for _ in range(200):
        if held:
            break
        page.wait_for_timeout(50)
    assert held
    saying = f"recorded while an older read was on its way, number {len(desk.get('/comments')) + 1}"
    made = desk.post(
        "/comments", [{"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new", "text": saying}]
    )["seqs"][0]
    page.evaluate("() => loadNotes()")
    route, stale = held[0]
    route.fulfill(response=stale)
    page.evaluate("() => window.older")
    assert page.evaluate("(seq) => notes.sent.some((note) => note.seq === seq)", made)


def test_a_table_of_measurements_reads_as_prose(page, desk):
    measured = (
        # A norm written in code holds pipes of its own, which are no edge of a cell.
        "| case | Compatibility, max over x/y/z | Max residual | LSQR | Correction `|δ|` |\n|---|---|---|---|---|\n"
        "| lattice | 2.3e-13 | 1.0e-11 | istop 1, 5,514 iterations | -0.82 |\n"
        "| displaced interior | 1.5e-11 | **1.6e-11** | istop 1, 10,046 iterations | 1.415 |"
    )
    title = f"Measured, number {len(desk.get('/chat')['messages']) + 1}"
    thread = desk.post("/chat", {"title": title, "text": measured}, agent=AGENT)["thread"]
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{thread}']").click()
    page.wait_for_selector(".chat .msg table")
    # A table of measurements reads as prose: a figure is never split at its sign or its exponent, and a column is never
    # narrower than its longest word.
    laid = page.evaluate(
        """() => {
          const table = document.querySelector('.chat .msg table');
          const figures = [...table.querySelectorAll('.figure')];
          const head = [...table.querySelectorAll('th')].find((cell) => cell.textContent.startsWith('Compatibility'));
          const word = document.createRange();
          word.setStart(head.firstChild, 0);
          word.setEnd(head.firstChild, 'Compatibility'.length);
          return {
            mono: getComputedStyle(table.querySelector('td')).fontFamily.includes('monospace'),
            figures: figures.map((figure) => figure.textContent),
            split: figures.filter((figure) => figure.getClientRects().length > 1).length,
            word: word.getClientRects().length,
          };
        }"""
    )
    assert not laid["mono"]
    assert {"2.3e-13", "1.6e-11", "-0.82"} <= set(laid["figures"])
    assert (laid["split"], laid["word"]) == (0, 1)
    assert page.locator(".chat .msg table th").last.inner_text() == "Correction |δ|"


def test_a_message_of_the_chat_is_named_by_its_number(page, desk):
    named = desk.post("/chat", {"title": "Where it was said", "text": "the spectral reading holds"}, agent=AGENT)["id"]
    naming = desk.post(
        "/chat", {"title": "Where it is named", "text": f"as in #{named}, unlike `#{named}` or #999999"}, agent="astra"
    )["id"]
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{naming}']").click()
    message = page.locator(f".chat .msg[data-id='{naming}']")
    message.wait_for()
    # Each message wears the number it is named by, beside who said it and when.
    assert message.locator(".who .num").inner_text() == f"#{naming}"
    # And hands the clipboard what it says as it was written, recorded rather than read back (see the copy of a path).
    page.evaluate("""() => {
      window.copied = [];
      navigator.clipboard.writeText = (text) => {
        window.copied.push(text);
        return Promise.resolve();
      };
    }""")
    message.hover()
    message.locator(".acts .copy").click()
    assert page.evaluate("() => window.copied") == [f"as in #{named}, unlike `#{named}` or #999999"]
    # Named outside code, and naming a message that exists, it is a link; anything else stays words.
    assert message.locator("a.xref").all_inner_texts() == [f"#{named}"]
    message.locator("a.xref").click()
    reached = page.locator(f".chat .msg[data-id='{named}']")
    reached.wait_for()
    assert page.locator("#chattitle").inner_text() == "Where it was said"
    assert "flash" in reached.get_attribute("class")
    assert reached.is_visible()


def test_a_message_of_the_chat_is_answered_folded_reworded_and_taken_back(page, desk):
    opened = desk.post("/chat", {"title": "Answered on the page", "text": "Which tolerance?"}, agent=AGENT)
    thread = opened["thread"]
    desk.post("/chat", {"thread": thread, "text": "the default one", "on": opened["id"]}, agent="astra")
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{thread}']").click()
    first = page.locator(f".chat .msg[data-id='{opened['id']}']")
    first.wait_for()
    # An answer stands under what it answers, a step in.
    depth = "(line) => getComputedStyle(line).marginLeft"
    answer = page.locator(".chat .msg").nth(1)
    assert float(answer.evaluate(depth).removesuffix("px")) > float(first.evaluate(depth).removesuffix("px"))
    # Answered from the page: the box says what it answers, and the message sent stands under it.
    first.hover()
    first.locator(".acts .answer").click()
    assert page.inner_text("#chatanswerwhat").startswith(f"Answering {AGENT} #{opened['id']}")
    page.locator("#chattext").fill("the tighter one, then")
    page.locator("#chatsend").click()
    page.wait_for_function("() => document.querySelectorAll('.chat .msg').length === 3")
    mine = [message for message in desk.get("/chat")["messages"] if message["thread"] == thread][-1]
    assert mine["on"] == opened["id"]
    assert not page.locator("#chatanswering").is_visible()
    # Folded, a message keeps its words and puts its answers out of sight until unfolded, saying how many they are.
    first.locator(".foldmsg").click()
    assert first.locator(".gist").evaluate(PSEUDO) == '"2 answers"'
    assert first.locator(".said").is_visible()
    assert page.locator(".chat .msg:visible").count() == 1
    first.locator(".foldmsg").click()
    assert page.locator(".chat .msg:visible").count() == 3
    # One nobody answered has nothing to fold.
    assert not page.locator(".chat .msg").last.locator(".foldmsg").is_visible()
    # Reworded and deleted by the reader, who keeps the desk, whoever said it: an agent's message offers both as well.
    assert first.locator(".acts .edit").count() == first.locator(".acts .drop").count() == 1
    own = page.locator(f".chat .msg[data-id='{mine['id']}']")
    own.hover()
    # Under the pointer, every action shows at once: they are out of sight until then, so nothing waits behind a '...'.
    assert not own.locator(".acts .moreacts").is_visible()
    own.locator(".acts .edit").click()
    own.locator("textarea").fill("the tighter one, surely")
    own.locator("button", has_text="Save").click()
    page.wait_for_function(
        "(id) => document.querySelector(`.chat .msg[data-id='${id}'] .said`).innerText.includes('surely')",
        arg=mine["id"],
    )
    page.on("dialog", lambda dialog: dialog.accept())
    own.hover()
    own.locator(".acts .drop").click()
    page.wait_for_function("(id) => !document.querySelector(`.chat .msg[data-id='${id}']`)", arg=mine["id"])


def test_a_chat_thread_drawn_again_keeps_the_reader_where_they_were(page, desk, tmp_path):
    # Each message shows a file it names, which lands a moment after the thread is drawn and grows the message.
    notes = tmp_path / "notes.md"
    notes.write_text("# Notes of the run\n\nWhat the run measured, step by step.\n")
    opened = desk.post("/chat", {"title": "Read in the middle", "text": "the first word"}, agent=AGENT)
    for line in range(24):
        said = f"line {line}, in {notes}: " + "words " * 30
        desk.post("/chat", {"thread": opened["thread"], "text": said}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    page.wait_for_selector(".chat .msg")
    # Read in the middle of the thread, scrolled to by the reader.
    rows = page.locator("#chatrows")
    box = rows.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, -1200)
    page.wait_for_timeout(300)
    standing = """() => {
      const room = document.getElementById('chatrows').getBoundingClientRect();
      const lines = [...document.querySelectorAll('.chat .msg')];
      const line = lines.find((msg) => msg.getBoundingClientRect().bottom > room.top);
      return [line.dataset.id, Math.round(line.getBoundingClientRect().top)];
    }"""
    before = page.evaluate(standing)
    # A word said meanwhile draws the thread again, and the reader stays on the message they were reading.
    desk.post("/chat", {"thread": opened["thread"], "text": "said meanwhile"}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.wait_for_function("() => document.querySelectorAll('.chat .msg').length === 26")
    page.wait_for_timeout(600)
    assert page.evaluate(standing) == before


def test_a_long_chat_thread_is_built_from_its_foot_as_it_is_read(page, desk):
    opened = desk.post("/chat", {"title": "A long one", "text": "the first word"}, agent=AGENT)
    for line in range(129):
        desk.post("/chat", {"thread": opened["thread"], "text": f"word {line}"}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    page.wait_for_selector(".chat .msg")
    # Its latest words alone, which is what it is opened for, and what stands above them said.
    drawn = page.locator(".chat .msg")
    assert drawn.count() == 60
    assert drawn.last.locator(".said").inner_text() == "word 128"
    assert page.locator(".chat .earlier").inner_text() == "70 earlier messages"
    # Scrolled up to, the earlier ones are built in their turn, the message being read left where it stood.
    # Scrolled by the reader, which a wheel says: a scroll the page makes by itself leaves the reader held where the
    # thread put them, at its foot.
    read = """() => {
      const rows = document.getElementById('chatrows');
      rows.dispatchEvent(new WheelEvent('wheel', { deltaY: -1 }));
      rows.scrollTop = 0;
      const room = rows.getBoundingClientRect();
      const lines = [...document.querySelectorAll('.chat .msg')];
      const line = lines.find((msg) => msg.getBoundingClientRect().bottom > room.top);
      return [line.dataset.id, line.getBoundingClientRect().top - room.top];
    }"""
    offset = """(id) => document.querySelector(`.chat .msg[data-id='${id}']`).getBoundingClientRect().top
      - document.getElementById('chatrows').getBoundingClientRect().top"""
    for count in (120, 130):
        line, top = page.evaluate(read)
        page.wait_for_function("(count) => document.querySelectorAll('.chat .msg').length === count", arg=count)
        assert abs(page.evaluate(offset, line) - top) < 1
    assert page.locator(".chat .earlier").count() == 0
    # Reached from elsewhere, a message above the ones built is built with them, and shown.
    page.evaluate("() => { chat.open = null; drawChat(); }")
    page.evaluate("(id) => reachMessage(id)", opened["id"])
    first = page.locator(f".chat .msg[data-id='{opened['id']}']")
    assert first.locator(".said").inner_text() == "the first word"
    assert first.is_visible()


def test_a_message_said_in_a_thread_is_added_under_it(page, desk):
    opened = desk.post("/chat", {"title": "Added to", "text": "the first word"}, agent=AGENT)
    second = desk.post("/chat", {"thread": opened["thread"], "text": "the second word"}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    page.locator(f".chat .msg[data-id='{second['id']}']").wait_for()
    page.evaluate(f"() => {{ window.held = document.querySelector(`.chat .msg[data-id='{opened['id']}']`); }}")
    # Said at its foot, a message is added under the thread, the messages already drawn left as they stand: drawing
    # them all again, previews included, is what kept a message sent waiting.
    third = desk.post("/chat", {"thread": opened["thread"], "text": "the third word"}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator(f".chat .msg[data-id='{third['id']}']").wait_for()
    order = "() => [...document.querySelectorAll('.chat .msg')].map((line) => Number(line.dataset.id))"
    assert page.evaluate(order) == [opened["id"], second["id"], third["id"]]
    held = f"() => window.held === document.querySelector(`.chat .msg[data-id='{opened['id']}']`)"
    assert page.evaluate(held)
    # An answer to an earlier message stands under the message it answers.
    answer = desk.post("/chat", {"thread": opened["thread"], "text": "an answer", "on": opened["id"]}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator(f".chat .msg[data-id='{answer['id']}']").wait_for()
    assert page.evaluate(order) == [opened["id"], answer["id"], second["id"], third["id"]]


def test_a_chat_thread_opens_on_its_latest_word(page, desk):
    opened = desk.post("/chat", {"title": "Read from its latest word", "text": "the first word"}, agent=AGENT)
    for line in range(6):
        desk.post("/chat", {"thread": opened["thread"], "text": f"read {line}: " + "words " * 80}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    page.wait_for_selector(".chat .msg")
    # At its foot, where its latest word fits in the view.
    at_foot = """() => {
      const rows = document.getElementById('chatrows');
      return rows.scrollHeight - rows.scrollTop - rows.clientHeight;
    }"""
    assert page.evaluate(at_foot) <= 1
    page.evaluate("() => openChat(null)")
    # A latest word taller than the view is read from its top rather than met by its end.
    latest = desk.post("/chat", {"thread": opened["thread"], "text": "long: " + "words " * 600}, agent=AGENT)["id"]
    page.evaluate("() => loadNotes()")
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    page.wait_for_selector(f".chat .msg[data-id='{latest}']")
    page.wait_for_timeout(300)
    gap = page.evaluate(
        """(id) => document.querySelector(`.chat .msg[data-id="${id}"]`).getBoundingClientRect().top
          - document.getElementById('chatrows').getBoundingClientRect().top""",
        latest,
    )
    assert 0 <= gap <= 12


def test_a_message_of_the_chat_is_reacted_to_from_beside_it(page, desk):
    opened = desk.post("/chat", {"title": "Reacted to on the page", "text": "the jitter is gone"}, agent=AGENT)
    desk.cli("say", "--react", str(opened["id"]), "EYES").communicate(timeout=60)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    message = page.locator(f".chat .msg[data-id='{opened['id']}']")
    message.wait_for()
    # Shown under the message, who gave it said when pointed at.
    eyes = message.locator(".reacts:not(.picking) .react[data-content='EYES']")
    assert eyes.inner_text() == "\U0001f440 1"
    assert AGENT in eyes.get_attribute("data-tip")
    # Given from beside the message, picked among them all, and taken back by a press on it.
    message.hover()
    message.locator(".acts .reactit").click()
    message.locator(".reacts.picking .react[data-content='HEART']").click()
    page.wait_for_selector(f".chat .msg[data-id='{opened['id']}'] .react.mine[data-content='HEART']")
    message.locator(".react.mine[data-content='HEART']").click()
    page.wait_for_selector(f".chat .msg[data-id='{opened['id']}'] .react[data-content='HEART']", state="detached")


def test_the_chat_pins_messages_over_a_thread_and_opens_its_reports_in_place(page, desk, tmp_path):
    report = tmp_path / "report.html"
    ran = (
        '<p id="ran"></p><script>document.getElementById("ran").textContent = "ran"</script>'
        '<canvas id="wide" width="3000" height="30"></canvas>'
    )
    named = "Contact jitter over every tolerance, with the spectra, the stored checks and the restart"
    report.write_text(f'<!doctype html><head><title>{named}</title></head><h1 id="said">Benchmark</h1>{ran}')
    opened = desk.post("/chat", {"title": "Read this first", "text": "the jitter is the warm start"}, agent=AGENT)
    thread = opened["thread"]
    pinning = {"thread": thread, "text": f"Pinned {report}, with every run", "report": str(report)}
    pinned = desk.post("/chat", pinning, agent=AGENT)["id"]
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{thread}']").click()
    first = page.locator(f".chat .msg[data-id='{opened['id']}']")
    first.wait_for()
    # Pinned from beside it, a message stands over the thread, a press there going back to it.
    assert not page.locator("#chatpins").is_visible()
    first.hover()
    first.locator(".acts .pinit").click()
    page.wait_for_selector("#chatpins .pinned")
    assert page.inner_text("#chatpins .pinned") == f"{AGENT}: the jitter is the warm start"
    # A report stands under the thread, and opens in place of the chat, filling it, its page in a sandbox.
    chip = page.locator("#chatreports .reportchip")
    assert chip.locator("span").inner_text() == named
    # The message pinning it is shown by the report's card alone, the report it names shown nowhere else.
    assert page.locator(f".chat .msg[data-id='{pinned}'] .reportcard").count() == 1
    assert page.locator(f".chat .msg[data-id='{pinned}'] .previews").count() == 0
    # Named by its own title, cut short to leave the thread its room.
    assert page.locator("#chatreports .reportpin").bounding_box()["width"] <= 280
    # Never opened, it carries a dot, which opening it takes away.
    lit = "(dot) => getComputedStyle(dot).opacity"
    assert chip.locator(".dot").evaluate(lit) == "1"
    chip.click()
    frame = page.locator("#chatviewframe")
    # Within the chat's border.
    shown, held = page.locator("#chatviewer").bounding_box(), page.locator("#chat").bounding_box()
    assert all(abs(shown[side] - held[side]) <= 1 for side in ("x", "y", "width", "height"))
    assert "allow-same-origin" not in frame.get_attribute("sandbox")
    # Its scripts run, a report being as often a page that draws its own plots, and a figure wider than the viewer fits
    # it, the report keeping the standards mode its doctype asks for.
    assert page.frame_locator("#chatviewframe").locator("html").evaluate(
        """() => [
          document.getElementById('said').textContent,
          document.getElementById('ran').textContent,
          document.getElementById('wide').getBoundingClientRect().width <= innerWidth,
          document.compatMode,
        ]"""
    ) == ["Benchmark", "ran", True, "CSS1Compat"]
    # Scrolled under the pointer, it scrolls alone: read to its end, it carries nothing on into the diff behind it.
    box = page.locator("#chatviewer").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, 3000)
    page.wait_for_timeout(300)
    assert page.evaluate("() => scrollY") == 0
    # Closed from its top right corner, the chat it stood over is as it was.
    page.locator("#chatviewclose").click()
    assert not page.locator("#chatviewer").is_visible()
    assert first.is_visible()
    assert chip.locator(".dot").evaluate(lit) == "0"
    # Written again by its agent, it carries the dot again.
    os.utime(report, ns=(0, report.stat().st_mtime_ns + 5_000_000_000))
    page.evaluate("() => loadNotes()")
    page.wait_for_function(f"() => ({lit})(document.querySelector('#chatreports .reportchip .dot')) === '1'")
    # Every pin is taken off by its cross, the report under the thread and the message over it alike.
    page.locator("#chatreports .reportpin .unpin").click()
    page.wait_for_selector("#chatreports", state="hidden")
    page.locator("#chatpins .pinrow").hover()
    page.locator("#chatpins .pinrow .unpin").click()
    page.wait_for_selector("#chatpins", state="hidden")
    assert not any(message.get("pinned") for message in desk.get("/chat")["messages"] if message["thread"] == thread)


def test_a_link_in_a_report_opens_another_site_in_a_tab_of_its_own(page, desk, site, tmp_path):
    report = tmp_path / "plan.html"
    (tmp_path / "audit.html").write_text('<h1 id="audit">Audit</h1>')
    links = f'<a id="away" href="{site}/page.html">site</a><a id="here" href="audit.html">audit</a>'
    report.write_text(f'<h1 id="plan">Plan</h1>{links}')
    thread = desk.post("/chat", {"title": "Planned", "text": f"The plan {report}", "report": str(report)}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{thread['thread']}']").click()
    page.locator("#chatreports .reportchip").click()
    inside = page.frame_locator("#chatviewframe")
    inside.locator("#plan").wait_for()
    # Another site opens in a tab of its own, out of the report's sandbox, where its scripts run: shown in the viewer, a
    # site that refuses to be framed left it blank. The report stays where it was read.
    with page.context.expect_page() as opened:
        inside.locator("#away").click()
    away = opened.value
    away.wait_for_load_state()
    assert away.url == f"{site}/page.html"
    assert away.evaluate("() => typeof localStorage.length") == "number"
    away.close()
    # A page of the report itself opens in the viewer.
    inside.locator("#here").click()
    inside.locator("#audit").wait_for()


def test_math_in_a_message_of_the_chat_is_drawn(page, desk):
    said = (
        "The energy identity $\\Delta(K + U) = \\langle v_+, d \\rangle_M$ holds, and in full\n\n"
        "$$\\frac{1}{2} \\|q\\|_M^2 = \\sum_i m_i q_i^2$$\n\n"
        "while `$not_math$` is code and it costs $5 and $10."
    )
    opened = desk.post("/chat", {"title": "With math", "text": said}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    message = page.locator(f".chat .msg[data-id='{opened['id']}']")
    message.wait_for()
    # Drawn within its line and on a line of its own, its underscores read as subscripts rather than as emphasis.
    drawn = "(id) => document.querySelectorAll(`.chat .msg[data-id='${id}'] .katex`).length === 2"
    page.wait_for_function(drawn, arg=opened["id"])
    assert message.locator(".math.display .katex-display").count() == 1
    assert message.locator("em").count() == 0
    # Code stays code, and money stays words.
    assert message.locator("code").inner_text() == "$not_math$"
    assert "costs $5 and $10." in message.locator(".said").inner_text()
    # Said at the foot of a long thread, it stretches nothing outside it: the page ends where the diff does.
    for line in range(40):
        desk.post("/chat", {"thread": opened["thread"], "text": f"word {line}"}, agent=AGENT)
    last = desk.post("/chat", {"thread": opened["thread"], "text": said}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.wait_for_function(f"() => document.querySelectorAll(`.chat .msg[data-id='{last['id']}'] .katex`).length === 2")
    main = "document.getElementById('main').getBoundingClientRect().bottom + scrollY"
    assert page.evaluate(f"() => document.documentElement.scrollHeight - ({main})") < 1


def test_the_previews_of_a_message_are_tabs_over_one_at_a_time(page, desk, tmp_path):
    notes = [tmp_path / f"pressure_evidence_of_the_scaled_solve_{index}.md" for index in range(1, 5)]
    for note in notes:
        note.write_text(f"# The {note.stem} note\n\nWhat it says.\n")
    said = "Read " + ", ".join(str(note) for note in notes)
    opened = desk.post("/chat", {"title": "Tabbed", "text": said}, agent=AGENT)
    paper = tmp_path / "paper.pdf"
    paper.write_bytes(b"%PDF-1.4\n%%EOF\n")
    few = desk.post("/chat", {"thread": opened["thread"], "text": f"And {notes[0]}, {paper}"}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    message = page.locator(f".chat .msg[data-id='{opened['id']}']")
    tabs = message.locator(".previewtab")
    tabs.first.wait_for()
    cards = "(id) => document.querySelectorAll(`.chat .msg[data-id='${id}'] .card .title`).length === 4"
    # Named as the words of the message name them, the first shown and the others out of sight.
    assert tabs.locator(".tablabel").all_inner_texts() == [f"link#{index}" for index in range(1, 5)]
    shown = message.locator(".preview:not([hidden])")
    page.wait_for_function(cards, arg=opened["id"])
    first = "The pressure_evidence_of_the_scaled_solve_1 note"
    assert (shown.count(), shown.locator(".title").inner_text()) == (1, first)
    # More tabs than the strip shows: a chevron leads to them, and none is offered toward the start.
    earlier, later = message.locator(".tabshift").first, message.locator(".tabshift").last
    later.wait_for()
    # Across alone: nothing of the strip stands below its room, which a swipe on a phone would scroll it down by.
    assert message.locator(".previewtabs").evaluate("(strip) => strip.scrollHeight <= strip.clientHeight")
    assert not earlier.is_visible()
    sight = "(id) => document.querySelector(`.chat .msg[data-id='${id}'] .previewtabs`).getBoundingClientRect().right"
    assert tabs.last.bounding_box()["x"] > page.evaluate(sight, opened["id"])
    later.click()
    earlier.wait_for()
    # Another picked by its tab, and kept as the thread is drawn again, in sight.
    tabs.last.click()
    assert shown.locator(".title").inner_text() == "The pressure_evidence_of_the_scaled_solve_4 note"
    page.evaluate("() => { chat.drawn = null; drawChat(); }")
    page.wait_for_function(cards, arg=opened["id"])
    assert shown.locator(".title").inner_text() == "The pressure_evidence_of_the_scaled_solve_4 note"
    strip = message.locator(".previewtabs").bounding_box()
    picked = tabs.last.bounding_box()
    assert strip["x"] - 1 <= picked["x"] and picked["x"] + picked["width"] <= strip["x"] + strip["width"] + 1
    # Tabs that fit take no chevron. A PDF out of sight is loaded once its tab is picked: a viewer laid out out of sight
    # fits its pages to no width and keeps them as thumbnails.
    fitting = page.locator(f".chat .msg[data-id='{few['id']}']")
    assert fitting.locator(".previewtab").count() == 2
    assert not fitting.locator(".tabshift").first.is_visible()
    assert fitting.locator("iframe.pdf").get_attribute("src") is None
    fitting.locator(".previewtab").last.click()
    assert fitting.locator("iframe.pdf").get_attribute("src").endswith("#toolbar=0&view=FitH")
    # Its frame grows from its corner as a box to write in does, and keeps the height it is given as the thread is drawn
    # again.
    # A height given by its corner is the one the browser sets on it, as here.
    assert fitting.locator(".viewbox").evaluate("(view) => getComputedStyle(view).resize") == "vertical"
    fitting.locator(".viewbox").evaluate("(view) => { view.style.height = '400px'; }")
    page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))")
    page.evaluate("() => { chat.drawn = null; drawChat(); }")
    assert fitting.locator(".viewbox").bounding_box()["height"] == 400
    # Out of sight behind another tab, it stays laid out at its width, so its document is not loaded again when shown.
    fitting.locator(".previewtab").first.click()
    width = "(frame) => frame.getBoundingClientRect().width"
    assert abs(fitting.locator("iframe.pdf").evaluate(width) - fitting.locator(".previews").bounding_box()["width"]) < 3


def test_a_file_named_alone_is_found_in_the_folders_its_message_names(page, desk, tmp_path):
    # A table naming its files alone, under the folders the message names.
    videos, elsewhere = tmp_path / "videos", tmp_path / "elsewhere"
    for folder in (videos, elsewhere):
        folder.mkdir()
        (folder / "rerun.py").write_text("print('run')\n")
    (videos / "resting.mp4").write_bytes(b"not much of a video")
    rows = "| `resting.mp4` | resting column |\n| `rerun.py` | the script |\n| `missing.mp4` | not rendered |"
    tabled = f"All in `{videos}/`, beside `{elsewhere}/`:\n\n| file | scene |\n| --- | --- |\n{rows}"
    opened = desk.post("/chat", {"title": "Named alone", "text": tabled}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    named = page.locator(f".chat .msg[data-id='{opened['id']}']")
    named.wait_for()
    # A name in one of them is a link to the file there, shown under the message labelled by its name. A name found in
    # several of them, or in none, names nothing and stays words.
    assert named.locator("a.ondisk").all_inner_texts() == [f"{videos}/", f"{elsewhere}/", "resting.mp4"]
    assert named.locator("a.ondisk").last.get_attribute("data-tip") == str(videos / "resting.mp4")
    assert named.locator(".linklabel").all_inner_texts() == ["resting.mp4"]
    # At its first frame rather than as a dark box.
    shown = f"file?path={quote(str(videos / 'resting.mp4'), safe='')}#t=0.1"
    assert named.locator(".previews video").get_attribute("src") == shown
    # Several files of one folder written as a shell writes them: the folder and each file a link of its own, and each
    # file shown under the message.
    both = f"Both: `{videos}/{{resting.mp4,rerun.py}}`"
    braced = desk.post("/chat", {"thread": opened["thread"], "text": both}, agent=AGENT)
    both = page.locator(f".chat .msg[data-id='{braced['id']}']")
    both.locator(".previewtab").last.wait_for()
    assert both.locator("code a.ondisk").all_inner_texts() == [f"{videos}/", "resting.mp4", "rerun.py"]
    assert both.locator("code a.ondisk").last.get_attribute("data-tip") == str(videos / "rerun.py")
    assert both.locator(".previewtab").all_inner_texts() == ["link#1 resting.mp4", "link#2 rerun.py"]
    # A file named on another machine, a cluster's, is shown under no message, and its path in the words is no link,
    # saying why when pointed at.
    away = desk.post("/chat", {"thread": opened["thread"], "text": "See /mnt/cluster/run/probe.py"}, agent=AGENT)
    absent = page.locator(f".chat .msg[data-id='{away['id']}']")
    absent.locator(".said .ondisk.absent").wait_for()
    assert absent.locator(".said .ondisk.absent").inner_text() == "/mnt/cluster/run/probe.py"
    assert absent.locator(".said .ondisk.absent").get_attribute("data-tip") == "Not on this machine"
    assert absent.locator(".previews, a.ondisk").count() == 0


def test_a_file_opened_from_another_device_is_shown_in_the_desk(browser, desk, tmp_path):
    script = tmp_path / "probe.py"
    script.write_text("print('pass 6')\n")
    opened = desk.post("/chat", {"title": "From afar", "text": f"The probe: {script}"}, agent=AGENT)
    # Another device reaches the desk under a name of its own, as a phone does through the tailnet.
    context = browser.new_context(viewport={"width": 1500, "height": 900})
    far = context.new_page()

    def forwarded(route):
        route.fulfill(response=route.fetch(url=route.request.url.replace("http://desk.example", desk.url)))

    far.route("http://desk.example/**", forwarded)
    try:
        far.goto("http://desk.example/", wait_until="load")
        far.wait_for_selector("section.file")
        far.evaluate("(id) => reachMessage(id)", opened["id"])
        # Opened in the desk, in place of the chat with the way back to it, where a tab of its own left a phone's app
        # with no way back. Code is drawn by the page in its own colours, as a card unfolds it: a phone in its dark
        # scheme draws plain text white, which the frame of the viewer showed on white.
        far.locator(f".chat .msg[data-id='{opened['id']}'] .card .title").click()
        far.locator("#chatviewer").wait_for()
        assert far.locator("#chatviewtitle").inner_text() == "probe.py"
        assert far.locator("#chatviewtext .whole code").inner_text().strip() == "print('pass 6')"
        assert not far.locator("#chatviewframe").is_visible()
        far.locator("#chatviewclose").click()
        far.locator("#chatviewer").wait_for(state="hidden")
    finally:
        context.close()


def test_a_file_named_in_the_chat_is_read_whole_from_its_card(page, desk, tmp_path):
    script = tmp_path / "audit_pairs.py"
    widest = "# " + "a long comment, " * 30 + "and its end\n"
    script.write_text("".join(f"def step_{index}():\n    return {index}\n" for index in range(40)) + widest)
    opened = desk.post("/chat", {"title": "Read whole", "text": f"The audit: {script}"}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{opened['thread']}']").click()
    card = page.locator(f".chat .msg[data-id='{opened['id']}'] .card")
    card.locator(".readall").wait_for()
    # Across the width of the message, its lines having the room to read.
    room = page.locator(f".chat .msg[data-id='{opened['id']}'] .previews").bounding_box()["width"]
    assert abs(card.bounding_box()["width"] - room) < 1
    # Shown by its first lines, and unfolded in place, whole and coloured as its kind, without being saved.
    assert card.locator(".lines").inner_text().startswith("def step_0():")
    card.locator(".readall").click()
    whole = card.locator(".whole code")
    whole.wait_for()
    assert whole.inner_text().strip() == script.read_text().strip()
    assert whole.locator(".hljs-keyword").count() > 0
    # In the thread at its full length, its long lines wrapped: nothing of it scrolls inside the card, where a bar would
    # stand beside the chat's or at the end of the file.
    clipped = "(box) => box.scrollWidth > box.clientWidth + 1 || box.scrollHeight > box.clientHeight + 1"
    assert not any(box.evaluate(clipped) for box in (card.locator(".whole"), card.locator(".whole pre")))
    # Kept unfolded as a message said since draws the thread again.
    later = desk.post("/chat", {"thread": opened["thread"], "text": "said since"}, agent=AGENT)
    page.evaluate("() => loadNotes()")
    page.locator(f".chat .msg[data-id='{later['id']}']").wait_for()
    whole.wait_for()
    assert whole.inner_text().strip() == script.read_text().strip()
    # Folded again by the same press, and kept folded as the thread is drawn again.
    card.locator(".readall").click()
    assert card.locator(".whole").count() == 0
    page.evaluate("() => { chat.drawn = null; drawChat(); }")
    page.wait_for_timeout(300)
    assert card.locator(".whole").count() == 0
    # A markdown file reads as it is laid out, to its last paragraph, in place of the first lines the card says of it.
    notes = tmp_path / "profiling.md"
    notes.write_text("# Profiling\n\n" + "\n\n".join(f"Paragraph {index} of the measurements." for index in range(12)))
    told = desk.post("/chat", {"thread": opened["thread"], "text": f"The notes: {notes}"}, agent=AGENT)
    card = page.locator(f".chat .msg[data-id='{told['id']}'] .card")
    card.locator(".readall").click()
    whole = card.locator(".whole")
    whole.locator("p").last.wait_for()
    assert whole.locator("p").last.inner_text() == "Paragraph 11 of the measurements."
    assert whole.locator(".text").evaluate("(text) => text.scrollHeight <= text.clientHeight + 1")
    assert not card.locator(".words > .text").is_visible()


def test_a_thread_of_the_comments_folds_its_replies_away(page, desk):
    branch = page.evaluate("() => data.branches[0].ref")
    saying = f"folded away, number {len(desk.get('/comments')) + 1}"
    on = {"branch": branch, "path": "sample.py", "line": FIRST_EDIT, "side": "new"}
    made, alone = desk.post("/comments", [{**on, "text": saying}, {**on, "text": f"{saying}, unanswered"}])["seqs"]
    desk.post("/reply", {"seq": made, "text": "answered at length\n\nover two paragraphs"}, agent=AGENT)
    try:
        page.reload(wait_until="load")
        page.wait_for_selector(f"#note-{made} .line.reply")
        head = page.locator(f"#note-{made} .thread > .line").first.locator(".said")
        reply = page.locator(f"#note-{made} .line.reply").first
        # Folded, a thread keeps its remark and puts its replies out of sight, saying how many they are, and is kept
        # folded across a reload.
        head.locator(":scope > .foldmsg").click()
        assert not reply.is_visible()
        assert head.locator(".text").is_visible()
        assert head.locator(".gist").evaluate(PSEUDO) == '"1 reply"'
        page.reload(wait_until="load")
        page.wait_for_selector(f"#note-{made} .line.reply", state="attached")
        assert not reply.is_visible()
        head.locator(":scope > .foldmsg").click()
        assert reply.is_visible()
        # A remark nobody answered has nothing to fold.
        assert not page.locator(f"#note-{alone} .said > .foldmsg").is_visible()
    finally:
        desk.post("/drop", {"seq": made})
        desk.post("/drop", {"seq": alone})


def test_a_message_of_the_chat_carries_files_and_shows_its_links(page, desk, site, shot, tmp_path):
    plot = tmp_path / "plot.png"
    plot.write_bytes(shot)
    title = f"Carried, number {len(desk.get('/chat')['messages']) + 1}"
    thread = desk.post("/chat", {"title": title, "text": "the run is done"}, agent=AGENT)["thread"]
    derivation = tmp_path / "derivation.md"
    derivation.write_text("# The gap transport\n\nThe exact gap increment vanishes at the fixed point.\n")
    said = f"@{AGENT} @you the benchmark is at {site}/page.html, the plot at {plot} and the derivation in {derivation}."
    said += f" Everything is in `{tmp_path}/`."
    linked = desk.post("/chat", {"thread": thread, "text": said}, agent="astra")["id"]
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{thread}']").click()
    page.wait_for_selector(".chat .card .title")

    # A mention of an author who has said something here is read in their colour.
    ink = "(node) => getComputedStyle(node).color"
    mention = page.locator(".chat .msg .mention", has_text=f"@{AGENT}")
    assert mention.evaluate(ink) == page.locator(".chat .msg .who").first.evaluate(ink)
    # The reader is read in their own colour too, whoever's message names them.
    assert page.locator(".chat .msg .mention", has_text="@you").evaluate(ink) == colour(page, "--add-ink")
    # Its links are shown under it: a page by what it says of itself, an image on disk as the image, and a markdown file
    # on disk by its first heading and its first words.
    page.wait_for_function("() => document.querySelectorAll('.chat .card .title').length === 2")
    assert page.locator(".chat .card .title").all_text_contents() == ["Standing-wave benchmark", "The gap transport"]
    gist = "The exact gap increment vanishes at the fixed point."
    assert page.locator(".chat .card .text").last.text_content() == gist
    # Each across the width of the message, a page's card as a file's, so the previews of one message stand alike.
    previews = page.locator(f".chat .msg[data-id='{linked}'] .previews")
    assert (
        abs(previews.locator(".preview:not([hidden]) .card").bounding_box()["width"] - previews.bounding_box()["width"])
        < 1
    )
    shown = "(img) => img.complete && img.naturalWidth"
    page.wait_for_function(f"() => ({shown})(document.querySelector('.chat .previews img.carries'))")
    assert page.locator(".chat .previews img.carries").evaluate(shown) == 64

    # A link shown under the message reads as the label of its preview there, numbered in the order the message names
    # them, the whole of it said when pointed at. A path on disk in its words is a link as well, and so is a folder
    # closing on its slash, which nothing shows and which keeps its words.
    shortened = page.locator(f".chat .msg[data-id='{linked}'] a.short")
    assert shortened.all_inner_texts() == ["link#1", "link#2", "link#3"]
    tips = [link.get_attribute("data-tip") for link in shortened.all()]
    assert tips == [f"{site}/page.html", str(plot), str(derivation)]
    labels = page.locator(f".chat .msg[data-id='{linked}'] .previewtab .tablabel")
    assert labels.all_inner_texts() == ["link#1", "link#2", "link#3"]
    assert f"{tmp_path}/" in page.locator(".chat .msg a.ondisk").all_inner_texts()

    # An image or a video is put in the box as in any box, and goes with the message, shown where it stands. Any other
    # file is named by its path, a link opening it with this machine's application for its kind.
    notes = tmp_path / "measured.csv"
    notes.write_text("case,mm\nlattice,0.8\n")
    page.locator("#chatbuttons input[type=file]").set_input_files([str(plot)])
    page.wait_for_function("() => document.querySelectorAll('.chat .say .carrying > span').length === 1")
    page.locator("#chattext").fill(f"and the plot itself, the numbers in `{notes}`")
    page.locator("#chatsend").click()
    page.wait_for_function("() => document.querySelectorAll('.chat .msg').length === 3")
    sent = [message for message in desk.get("/chat")["messages"] if message["thread"] == thread][-1]
    assert (sent["who"], len(sent["images"])) == ("you", 1)
    last = page.locator(".chat .msg").last.locator("img.carries")
    page.wait_for_function(f"(seen) => ({shown})(seen)", arg=last.element_handle())
    named = page.locator(".chat .msg").last.locator("a.ondisk")
    # Shown under the message by its first lines, it reads as the label of its preview, the whole path when pointed at.
    assert (named.inner_text(), named.get_attribute("data-tip")) == ("link#1", str(notes))
    named.click()
    opened = desk.home / "opened.log"
    until(lambda: opened.exists() and str(notes) in opened.read_text().splitlines())
    assert page.locator(".chat .say .carrying img").count() == 0


def test_a_review_held_with_a_host_reads_there_and_a_thread_opened_there_comes_back(browser, pair):
    here, _ = attached(pair)
    order = {"review": here, "branch": here, "path": "sample.py", "line": FIRST_EDIT, "side": "new"}
    pair.laptop.post("/comments", {**order, "text": "read on the phone"})
    context = browser.new_context(viewport={"width": 1500, "height": 900})
    opened = context.new_page()
    problems = []
    opened.on("pageerror", lambda error: problems.append(str(error)))
    try:
        # The host, as a phone reaches it once the laptop has gone: the review, and what the laptop said on it.
        until(lambda: any(row.get("text") == "read on the phone" for row in pair.host.get("/comments")), seconds=30)
        opened.goto(f"{pair.host.url}/", wait_until="load")
        opened.wait_for_selector("section.file")
        opened.locator(".thread .said", has_text="read on the phone").first.wait_for()
        # A thread of the chat opened there is opened under the review on screen, and so reaches the laptop.
        opened.locator("#chatopen").click()
        opened.locator("#chatnew").click()
        opened.locator("#chatname").fill("Asked from the metro")
        opened.locator("#chattext").fill("why does line ten move?")
        opened.locator("#chatsend").click()

        def back_on_the_laptop():
            said = pair.laptop.get("/chat")["messages"]
            return next((message for message in said if message.get("title") == "Asked from the metro"), None)

        assert until(back_on_the_laptop, seconds=30)["review"] == here
        # And the laptop's settings say where the review stands with its host.
        opened.goto(f"{pair.laptop.url}/", wait_until="load")
        opened.wait_for_selector("section.file")
        opened.locator("#settingsopen").click()
        opened.locator("#deskslist").get_by_text("in step since").wait_for()
        assert problems == []
    finally:
        context.close()


def test_many_branches_scroll_in_their_row_rather_than_widen_a_phone_page(phone):
    # Branches enough to run far past a phone's width, as a desk serving a whole stack has.
    phone.evaluate("""() => {
      const tabs = document.getElementById('tabs');
      for (let at = 0; at < 12; at += 1) {
        const tab = Object.assign(document.createElement('button'), { className: 'tab' });
        tab.textContent = `branch-with-a-long-name-${at}`;
        tabs.append(tab);
      }
    }""")
    settle(phone)
    widths = phone.evaluate("""() => ({
      page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      tabs: document.getElementById('tabs').scrollWidth - document.getElementById('tabs').clientWidth,
      edge: document.getElementById('tabs').getBoundingClientRect().right - document.documentElement.clientWidth,
    })""")
    # A page wider than the screen is zoomed out whole by a phone's browser, to show what overflows.
    assert widths["page"] <= 0
    assert widths["edge"] <= 0
    assert widths["tabs"] > 0


@pytest.mark.parametrize(("width", "height", "is_phone"), [(669, 869, True), (744, 1133, False)])
def test_a_foldable_opened_flat_reads_as_a_phone_and_a_tablet_does_not(browser, desk, width, height, is_phone):
    context = browser.new_context(viewport={"width": width, "height": height}, has_touch=True)
    opened = context.new_page()
    try:
        opened.goto(f"{desk.url}/", wait_until="load")
        opened.wait_for_selector("section.file")
        # A phone holds its views in the dock along the top of the screen, and a tablet in the bar of the desk.
        assert opened.locator("#dock").is_visible() == is_phone
        assert opened.locator("#chatopen").is_visible() != is_phone
    finally:
        context.close()


def test_a_status_column_beside_a_phone_page_holds_none_of_its_controls(phone):
    # The column a foldable keeps along its right edge for its clock, which a home screen app runs under and is told of
    # as an inset.
    phone.evaluate("() => document.documentElement.style.setProperty('--safe-right', '84px')")
    settle(phone)
    reach = """() => {
      const edge = document.documentElement.clientWidth - 84;
      const shown = [...document.querySelectorAll('button, input, select, textarea, a')].filter((node) => {
        const box = node.getBoundingClientRect();
        const isInSight = box.bottom > 0 && box.top < innerHeight && getComputedStyle(node).visibility !== 'hidden';
        return box.width && box.height && isInSight;
      });
      return Math.max(...shown.map((node) => node.getBoundingClientRect().right)) - edge;
    }"""
    for view in ("#dockdiff", "#dockchat", "#docksettings"):
        phone.locator(view).tap()
        settle(phone)
        assert phone.evaluate(reach) <= 0, view


def test_a_row_of_long_branch_names_gives_way_rather_than_push_the_bar_onto_two_lines(page):
    # As wide as a laptop's screen, with branches whose names take more of it than the bar has to spare.
    page.set_viewport_size({"width": 1300, "height": 900})
    named = [f"a-branch-with-a-rather-long-name-{at}" for at in range(6)]
    page.evaluate(
        """(named) => {
          data.branches = named.map((blurb) => ({ ...data.branches[0], blurb, pr: null, aside: false }));
          state.branch = 2;
          renderTabs();
        }""",
        named,
    )
    settle(page)
    # Every control stays on the bar's one line, the last of them in the window.
    tops = page.evaluate(
        """() => [...document.querySelectorAll('header > :not(#loading)')]
          .filter((node) => node.offsetWidth)
          .map((node) => Math.round(node.getBoundingClientRect().top + node.offsetHeight / 2))"""
    )
    assert max(tops) - min(tops) <= 2, tops
    last = page.locator("#chatopen").bounding_box()
    assert last["x"] + last["width"] <= 1300
    tabs = page.locator("#tabs .tab")
    cut = "(tab) => { const tail = tab.querySelector('.tail'); return tail.scrollWidth > tail.clientWidth; }"
    # The branch being read keeps its whole name, the others give way from their ends, their first letters kept.
    assert not tabs.nth(2).evaluate(cut)
    assert tabs.nth(0).evaluate(cut)
    assert tabs.nth(0).locator(".lead").inner_text() == named[0][:8]
    # A name cut short says itself whole when pointed at.
    tabs.nth(0).hover()
    assert named[0] in tabs.nth(0).get_attribute("data-tip")
    page.set_viewport_size({"width": 1500, "height": 900})


def test_a_report_of_words_is_drawn_in_the_scheme_of_the_page(page, desk, tmp_path):
    # In the dark, where a frame showing the file as plain text drew it white on white.
    page.emulate_media(color_scheme="dark")
    report = tmp_path / "draft.md"
    report.write_text("# Description\n\nSolvers are **registered** by their own declaration.\n")
    opened = desk.post("/chat", {"title": "The draft", "text": "a draft to read"}, agent=AGENT)
    thread = opened["thread"]
    pinning = {"thread": thread, "text": f"Draft pinned ({report}).", "report": str(report)}
    pinned = desk.post("/chat", pinning, agent=AGENT)["id"]
    page.evaluate("() => loadNotes()")
    page.locator("#chatopen").click()
    page.locator(f".chat .topic[data-thread='{thread}']").click()
    message = page.locator(f".chat .msg[data-id='{pinned}']")
    message.wait_for()
    # Under its message, it is shown as any file of words its message names, read in place there.
    message.locator(".previews .card .readall").wait_for()
    assert message.locator(".reportcard").count() == 0
    # Opened from under the thread, the page draws it, as the markdown it is, in the colours of the page.
    page.locator("#chatreports .reportchip").click()
    text = page.locator("#chatviewtext")
    heading = text.locator(".heading.h1")
    heading.wait_for()
    assert not page.locator("#chatviewframe").is_visible()
    assert heading.inner_text() == "Description"
    assert text.locator("strong").inner_text() == "registered"
    ground = page.locator("#chatviewer").evaluate("(viewer) => getComputedStyle(viewer).backgroundColor")
    assert heading.evaluate("(said) => getComputedStyle(said).color") != ground
    page.locator("#chatviewclose").click()
