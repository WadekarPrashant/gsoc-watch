# -*- coding: utf-8 -*-
"""GSoC issue watcher - cloud edition (runs on GitHub Actions).

Watches every GSoC organisation's GitHub for issues that are genuinely free
to claim, and pushes a phone notification when one appears.

Scope: orgs.json holds ~300 GitHub owners derived from the GSoC program API
for 2020-2026. Searching them one at a time would cost 300 requests a run,
so owners are batched 20 to a query -- GitHub ORs repeated `org:` qualifiers,
which brings a full sweep down to ~16 searches.

Volume is the real design constraint. Those orgs open ~900 issues a day, and
notifying on all of them is the same as notifying on none. So an issue has to
clear three gates before it can reach your phone:

  1. not machine-generated (error trackers, fuzzers and CI bots file a lot)
  2. either beginner-labelled anywhere, or any issue in a FOCUS org
  3. genuinely free -- no open linked PR, no live claim

Only issues that clear gate 2 are vetted, which keeps us well inside the
1,000 requests/hour that GITHUB_TOKEN gets inside Actions.

Env vars:
  GITHUB_TOKEN      required - provided automatically by Actions
  TELEGRAM_TOKEN    Telegram bot token (preferred channel)
  TELEGRAM_CHAT_ID  your chat id
  NTFY_TOPIC        optional ntfy fallback
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# Issue titles carry emoji. On a Windows console that is cp1252 and a bare
# print() raises UnicodeEncodeError -- which, before notify() is reached,
# silently costs you the alert.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
# State lives in the repo because the Action needs it to survive between
# runs, and the Action commits it every 30 minutes. That makes the tracked
# copy a moving target: a local run used to dirty the same file and every
# `git pull` then conflicted. Point a local run somewhere gitignored:
#   WATCH_STATE=local-seen.json WATCH_LATEST=local-latest.md python watch.py
STATE = os.environ.get("WATCH_STATE") or os.path.join(HERE, "seen.json")
LATEST = os.environ.get("WATCH_LATEST") or os.path.join(HERE, "latest.md")
ORGS = os.path.join(HERE, "orgs.json")

TOKEN = os.environ.get("GITHUB_TOKEN", "")
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")

# Orgs where ANY real issue is worth hearing about, not just beginner-labelled
# ones. Keep this list short -- every name here adds to the daily volume.
# godotengine REMOVED 2026-12-03: not a GSoC org since 2022 (3/7: 2020-22,
# confirmed absent from the official 2023/24/25/26 org lists), and its raw
# issue firehose was ~60% of every sweep.
FOCUS = {
    "zulip", "matplotlib", "learningequality", "oppia",
    "RocketChat", "numpy", "scikit-learn", "pandas-dev", "OWASP",
    "openfoodfacts", "AOSSIE-Org", "CCExtractor", "python-gsoc",
}

# Repos polled separately from the new-issue sweep, because an OLD issue can
# become takeable with no "new issue" event to catch. Each maps to the extra
# query terms that define "takeable here"; the base is always
# `repo:X is:issue is:open no:assignee`.
#
#   cve-lite-cli has a claim bot: an issue is unclaimable until a maintainer
#   strips `needs triage` AND it carries a qualifying label. The gap between
#   that and someone else's /assign-me has been as short as one minute.
#
#   owasp-ctf-in-a-box has NO bot, so the first comment effectively wins.
#   `comments:0` is the real window -- once anyone has asked, it is gone.
#   Lost #877 this way: filed 6h before the sweep saw it, claimed at 1h.
# `-linked:pr` matters more than anything else here: an issue can show
# no assignee and no comments while someone's PR already closes it, and
# both bots then refuse the claim. It cut cve-lite from 9 hits to 3 and
# ctf-in-a-box from 2 to 0, every excluded one a false alarm.
WATCH_REPOS = {
    "OWASP/cve-lite-cli":
        '-label:"needs triage" -linked:pr '
        'label:"help wanted","good first issue","first-timers-only"',
    "OWASP/owasp-ctf-in-a-box":
        "comments:0 -linked:pr",
}

# How many issues a single Telegram message will list before summarising.
MAX_PUSH = 12
# Never look further back than this, however long the watcher was down.
MAX_LOOKBACK_H = 72
BATCH = 20

BEGINNER = re.compile(
    r"good.?first|beginner|newcomer|starter|first.?timer|first.?contribution|"
    r"easy|low.hanging|sprintable|help.?wanted|up.?for.?grabs|"
    r"difficulty.?:?\s*(easy|low)|e-easy|d-easy", re.I)

# Error trackers, fuzzers and CI bots file issues around the clock. They are
# open and unassigned, so every "is it free?" test says yes -- but none of
# them is a contribution opportunity.
NOISE_TITLE = re.compile(
    r"^(ActionView|ActiveRecord|ActiveSupport|ActionController|PG::|Mysql2::|"
    r"NoMethodError|TypeError|NameError|ArgumentError|Errno|SystemStackError|"
    r"ZeroDivisionError|KeyError|Redis::|Net::|OpenSSL::|"
    r"\[fuzz|FAIL:|CI failure|Nightly|\[CI\]|Flaky test|Build failure)|"
    r"^\W*(\U0001F6D1|✅|\U0001F7E7).*\b(is down|is back up|degraded)\b|"
    # Release chores are real issues that only a maintainer can do: cutting a
    # tag, bumping a version, publishing. They carry no labels, so in a focus
    # org they sail through every other gate.
    # Requires the word "release" -- an earlier version keyed on a leading
    # verb plus a version number and swallowed "Make the v1 lockfile parser
    # handle hoisting", which is a real bug report.
    r"^(make|cut|prepare|publish|do) (the )?.{0,24}\brelease\b|"
    r"^tag v?\d|"
    r"^release v?\d|^bump (the )?version|^\[?release\]?:", re.I)
NOISE_LABEL = re.compile(
    r"code-scan|generated by fuzzer|devel-(vm|host)|admin-issue|maintainer-issue|"
    r"anneal|autotest|automated|dependencies|renovate|dependabot", re.I)
# Some projects explicitly do not want AI-assisted contributions.
AI_BANNED = re.compile(r"not for ai|no.?ai\b|ai.?free", re.I)

# OWASP is the campaign's primary org: every issue in every OWASP repo is
# wanted, labelled or not, and again when triage changes it. owasp_sweep()
# owns them; the generic sweep below skips the owner so nothing doubles up.
PRIMARY_OWNER = "OWASP"
# A claim bot answers a failed /assign-me in its own comment. Without this,
# the contributor's OWN refused claim marked the issue taken for good:
# cve-lite-cli#1907 was filed here, /assign-me was refused for "needs
# triage", the watcher never spoke again, and it was lost to someone else
# 2h30m after a maintainer triaged it and added `help wanted`.
BOT_REFUSAL = re.compile(
    r"hasn't been triaged yet|has not been triaged yet|"
    r"isn't open for claiming|is not open for claiming|"
    r"already assigned to someone else|can't be claimed|cannot be claimed|"
    r"you're already assigned to|a maintainer needs to assign", re.I)
TRIAGE_LABEL = re.compile(r"needs.?triage|awaiting.?triage|untriaged", re.I)
# Learning Equality stamps a banner into the issue body itself, and a bot
# turns away anyone who asks anyway. The issue is open, unassigned, labelled
# "good first issue" -- and still not yours to take. Other projects word it
# the same way, so this is worth reading everywhere, not just for them.
NOT_OPEN = re.compile(
    r"not open (for|to) contribution|do not (work on|claim) this|"
    r"internal (use|only)|maintainers only|not accepting (prs|pull requests|"
    r"contributions)", re.I)
# English drops the subject when offering to do something: "Happy to open a
# draft PR", "Can take this on", "Will send a patch shortly". SELF_PR and
# BODY_CLAIM both insist on an explicit I/we, so every one of those reads as
# unclaimed. The offer is anchored to a sentence start, because mid-sentence
# the same words usually belong to someone else -- "ping me if you are happy
# to open a PR" is an invitation.
ELIDED_CLAIM = re.compile(
    r"(?:^|[.!?\n]\s*|^\s*[-*]\s*)"
    r"(?:happy|glad|willing|keen|planning|intending)\s+to\s+"
    r"(?:open|submit|send|file|raise|put up|prepare|draft|do|take|work on)\b"
    r"|(?:^|[.!?\n]\s*)(?:will|can)\s+(?:open|submit|send|file|raise|put up|"
    r"prepare)\s+(?:a|the|my)?\s*(?:draft\s+)?(?:pr|pull request|patch|fix)\b",
    re.I | re.M)

# "Please assign this to me." No pronoun, no verb phrase -- an imperative, so
# neither BODY_CLAIM (wants I/we) nor ELIDED_CLAIM (wants "glad to ...") sees
# it. Unambiguous wherever it appears, so it is safe to read anywhere.
ASSIGN_ME = re.compile(
    r"\bassign\s+(this|it|that|the)?\s*(issue|ticket|task|one|bug|pr)?\s*to\s+me\b|"
    r"\bassign\s+me\b|\bplease\s+assign\s+(this|it|me)\b|\bkindly\s+assign\b", re.I)

# Labels that mean somebody already holds it, whatever the assignee field says.
CLAIM_LABEL = re.compile(
    r"community-contribution-in-progress|contribution-in-progress|"
    r"in.?progress|being.?worked|claimed|assigned", re.I)
# Whole repos that never contain a codeable task: proposal trackers, RFC
# queues, idea lists. A FOCUS org would otherwise flood us with these --
# godot-proposals alone files several feature wishes a day.
NOISE_REPO = re.compile(
    r"[-_.](proposals?|rfcs?|roadmap|ideas|meta|website|homepage|blog|"
    r"handbook|wiki|upptime|uptime|status|monitoring)$|^\.github$|"
    r"^(gsoc|ideas|proposals)$", re.I)

CLAIM = re.compile(
    # Slash commands are how claims are made in bot-run repos, and they are
    # the shortest possible comment -- no prose for a word-based pattern to
    # catch. "/assign @someone" counts too: a maintainer handing it to a
    # third party means it is just as taken.
    r"(^|\s)/(assign(-me|\s+me|\s+@\S+)?|take|claim|self-assign)\b|"
    r"(@\w*bot\s+claim|\bclaim(ing|ed)?\b|\bi.{0,3}ll take\b|working on (this|it)|"
    r"assign (this |it |that |the )?(issue|ticket|task|one|bug)? ?to me|"
    r"like to work on|can i work|i am working|i.{0,3}m working|"
    r"pick(ing)? (this|it|that)? ?up|started work|"
    # People rarely say "I claim this". They say it a dozen other ways, and
    # every miss here reads as an unclaimed issue -- the costliest error we
    # make, because it sends someone to duplicate live work.
    r"take a stab|have a go\b|give (this|it) a (try|go|shot)|"
    r"(i|we).{0,3}d like to (take|try|tackle|attempt|have)|"
    r"interested in (working|taking|contributing to this)|"
    r"may i (work|take|try)|let me (take|try|handle)|"
    r"i.{0,3}ll (work on|have a|give|start)|"
    r"(taking|tackling|attempting) (this|it)\b|"
    r"assign(ed)? it to me|work on this issue)", re.I)
ABANDON = re.compile(
    r"(abandon|unassigned from this issue|no longer (working|active)|"
    r"not working on (this|it)|dropping this|free to (take|claim))", re.I)
SELF_PR = re.compile(
    r"((i|we)\s*(can|will|'ll|would be happy to|am happy to|intend to|plan to|"
    r"would like to|plan on)\s*(open|submit|send|file|put up|raise|make|"
    r"prepare|do)\s*(a|the|my)?\s*(pr|pull request|patch|fix)|"
    r"\bpr incoming\b|\bpatch incoming\b|i have a (fix|patch|pr)\b|"
    r"(i|we)\s*(can|will|'ll)\s*fix (this|it)\b)", re.I)

# A reporter who files a careful bug report very often ends it with "I'd like
# to work on this". That is a claim, but it lives in the BODY, where only
# SELF_PR used to look -- and SELF_PR wants the words "pull request". So the
# issue read as unclaimed and went out as an alert. Needs first person: a
# maintainer writing "if you'd like to work on this, comment below" is an
# invitation, the exact opposite, and must not match.
BODY_CLAIM = re.compile(
    r"\b(i|we)\b[^.!?\n]{0,48}?\b(would like to|'d like to|will|'ll|plan to|"
    r"intend to|am going to|going to|want to|can|"
    # "I'd be glad to work on this if it is assigned to me" -- the politest
    # form, and the one that reads least like a claim while being one.
    # The "be/am" is often missing because the clause is joined on: "I'm new
    # to the project and happy to submit a pull request". First person is
    # still there, just further back, so the window before this does the work.
    r"(be|am|'m)? ?(glad|happy|willing|keen|pleased|available) to)\b[^.!?\n]{0,40}?"
    r"\b(work(ing)? on (this|it)|take (this|it)|tackle (this|it)|"
    r"attempt (this|it)|pick (this|it) up|open(ing)? (a|the) (pr|pull request)|"
    r"submit(ting)? (a|the) (pr|pull request)|rais(e|ing) (a|the) (pr|pull request)|"
    r"fix (this|it))\b", re.I)


def api(path, retries=2, paginate=False):
    """GET a GitHub API path, returning None if it ultimately fails.

    paginate=True follows the Link rel="next" header and concatenates every
    page. That matters more than it looks: an issue's timeline includes every
    label change and reference it has ever collected, so on a long-lived issue
    the open PR that proves it is taken can easily sit past the first 100
    events. Reading only page 1 reports such an issue as free.
    """
    url = "https://api.github.com" + path
    out = []
    while url:
        page = link = None
        for attempt in range(retries + 1):
            try:
                resp = urllib.request.urlopen(urllib.request.Request(
                    url, headers={"Authorization": f"Bearer {TOKEN}",
                                  "Accept": "application/vnd.github+json",
                                  "User-Agent": "gsoc-watch"}), timeout=60)
                page = json.load(resp)
                link = resp.headers.get("Link", "")
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == retries:
                    print(f"  ! {exc} ({path[:70]})", flush=True)
                    return None
                time.sleep(3 * (attempt + 1))
        if not paginate or not isinstance(page, list):
            return page
        out.extend(page)
        nxt = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
        url = nxt.group(1) if nxt else None
    return out


def search(query, pages=3):
    """Run a search, following pages. Search is rate limited separately
    (30/min), so this sleeps between calls rather than risking a 403."""
    items = []
    for page in range(1, pages + 1):
        r = api("/search/issues?per_page=100&page=%d&q=%s"
                % (page, urllib.parse.quote(query)))
        time.sleep(2.2)
        if not r:
            break
        items.extend(r.get("items", []))
        if len(r.get("items", [])) < 100:
            break
    return items


def is_free(repo, num, body="", author=""):
    """Returns True/False, or None if the API calls failed. None matters: a
    failed call must NOT be read as "free", and the issue must stay unseen
    so the next run re-checks it."""
    if (SELF_PR.search(body or "") or BODY_CLAIM.search(body or "")
            or ELIDED_CLAIM.search(body or "") or ASSIGN_ME.search(body or "")
            or NOT_OPEN.search(body or "")):
        return False

    timeline = api(f"/repos/{repo}/issues/{num}/timeline?per_page=100",
                   paginate=True)
    if timeline is None:
        return None
    for ev in timeline:
        if ev.get("event") in ("cross-referenced", "connected"):
            src = (ev.get("source") or {}).get("issue") or {}
            if src.get("pull_request") and src.get("state") == "open":
                return False

    comments = api(f"/repos/{repo}/issues/{num}/comments?per_page=100",
                   paginate=True)
    if comments is None:
        return None
    last_claim = last_release = None
    for idx, c in enumerate(comments):
        cbody = c.get("body") or ""
        if author and c["user"]["login"] == author and SELF_PR.search(cbody):
            return False
        if ABANDON.search(cbody):
            last_release = c["created_at"]
        # ASSIGN_ME was only ever read against the body, but "Please do assign
        # me the issue" is far more often a comment. CLAIM misses it because
        # the object comes before "me" rather than after it.
        # A bot never claims an issue, and the claim bot's own refusal says
        # "can't be claimed", which the CLAIM pattern would otherwise read
        # as a claim. ABANDON above still applies to bots: that is how the
        # release notices arrive.
        elif ((c.get("user") or {}).get("type") != "Bot"
              and (CLAIM.search(cbody) or ASSIGN_ME.search(cbody))):
            # A claim the bot turned down leaves the issue free. The refusal
            # is the next comment, it comes from a bot, and it says so.
            nxt = comments[idx + 1] if idx + 1 < len(comments) else None
            refused = (nxt is not None
                       and (nxt.get("user") or {}).get("type") == "Bot"
                       and BOT_REFUSAL.search(nxt.get("body") or ""))
            if not refused:
                last_claim = c["created_at"]
    if last_claim is None:
        return True
    if last_release and last_release > last_claim:
        return True
    # Two weeks with no PR is the threshold Zulip's own docs use for calling
    # an assigned issue abandoned; it is a fair rule of thumb elsewhere too.
    age = (datetime.now(timezone.utc)
           - datetime.fromisoformat(last_claim.replace("Z", "+00:00"))).days
    return age > 14


def send_telegram(new, extra=0):
    lines = ["*%d GSoC issue%s free to claim*" % (len(new), "s" if len(new) > 1 else ""), ""]
    for i in new:
        title = re.sub(r"[\[\]*_`]", "", i["title"])[:90]
        if i.get("primary") == "triaged":
            tag = " *- JUST TRIAGED, /assign-me NOW*"
        elif i.get("primary") == "labels changed":
            tag = " *- labels changed*"
        elif i.get("primary"):
            tag = " *- OWASP, new*"
        elif i.get("claimable"):
            tag = " *- JUST BECAME CLAIMABLE, /assign-me NOW*"
        else:
            tag = " _(beginner)_" if i.get("beginner") else ""
        lines.append(f"[{i['repo']}#{i['num']}]({i['url']}){tag}")
        lines.append(title)
        lines.append("")
    if extra:
        lines.append(f"_...and {extra} more in latest.md_")
    payload = json.dumps({"chat_id": TG_CHAT, "text": "\n".join(lines),
                          "parse_mode": "Markdown",
                          "disable_web_page_preview": True}).encode("utf-8")
    urllib.request.urlopen(urllib.request.Request(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
        data=payload, headers={"Content-Type": "application/json"}), timeout=30)


def send_ntfy(new, extra=0):
    if len(new) == 1:
        i = new[0]
        title, body, click = f"Free issue: {i['repo']}", f"#{i['num']} {i['title']}", i["url"]
    else:
        title = f"{len(new) + extra} free GSoC issues"
        body = "\n".join(f"{i['repo']}#{i['num']} {i['title'][:70]}" for i in new[:5])
        click = new[0]["url"]
    urllib.request.urlopen(urllib.request.Request(
        f"{NTFY_SERVER}/{NTFY_TOPIC}", data=body.encode("utf-8"),
        headers={"Title": title.encode("ascii", "replace").decode(),
                 "Priority": "high", "Tags": "rocket", "Click": click}), timeout=30)


def notify(new, extra=0):
    sent = False
    if TG_TOKEN and TG_CHAT:
        try:
            send_telegram(new, extra)
            print(f"telegram: pushed {len(new)} (+{extra} summarised)", flush=True)
            sent = True
        except Exception as exc:  # noqa: BLE001
            print(f"  ! telegram failed: {exc}", flush=True)
    if NTFY_TOPIC:
        try:
            send_ntfy(new, extra)
            sent = True
        except Exception as exc:  # noqa: BLE001
            print(f"  ! ntfy failed: {exc}", flush=True)
    if not sent:
        print("WARNING: no notification channel configured or all failed", flush=True)


def interesting(labels, owner):
    """Gate 2. Returns (keep, is_beginner)."""
    joined = " ".join(labels)
    if AI_BANNED.search(joined):
        return False, False
    if NOISE_LABEL.search(joined) or CLAIM_LABEL.search(joined):
        return False, False
    beg = bool(BEGINNER.search(joined))
    return (beg or owner in FOCUS), beg


def owasp_sweep(prev, stamp):
    """Every OWASP issue, labels or not, on open AND again when triage lands.

    `prev` maps "owner/repo#n" to the label signature last seen. An issue is
    pushed when it is new to us, and again whenever its labels change, which
    is what triage looks like from the outside. Returns (hits, new_state).

    The first run only records. There are ~2700 open unassigned OWASP issues
    and nobody wants them in one message.
    """
    # `prev is None` means the key has never been written. An empty dict is a
    # real seeded state: testing truthiness instead would re-seed every run
    # and the pass would never push anything.
    seeding = prev is None
    state, hits = dict(prev or {}), []
    # `-linked:pr` is the one filter that stays. "Every issue, labels or
    # not" does not mean issues whose author already has a PR open on
    # them: legacy2mcp#204, #205 and #206 were each pushed as new while
    # PR #207, by the same person, was already linked to close all three.
    q = (f"org:{PRIMARY_OWNER} is:issue is:open no:assignee "
         f"-linked:pr updated:>={stamp}")
    for it in search(q, pages=5):
        m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/issues/",
                     it["html_url"])
        if not m:
            continue
        repo = f"{m.group(1)}/{m.group(2)}"
        key = f"{repo}#{it['number']}"
        sig = ",".join(sorted(l["name"] for l in it.get("labels", [])))
        was = state.get(key)
        state[key] = sig
        if seeding or was == sig:
            continue
        if was is None:
            why = "new"
        elif TRIAGE_LABEL.search(was) and not TRIAGE_LABEL.search(sig):
            why = "triaged"
        else:
            why = "labels changed"
        hits.append({"repo": repo, "num": it["number"], "title": it["title"],
                     "url": it["html_url"], "created": it["created_at"],
                     "beginner": bool(BEGINNER.search(sig)), "primary": why})
    if seeding:
        print(f"  OWASP pass seeded with {len(state)} issues, none pushed",
              flush=True)
    # Keep the file bounded. A dropped key simply alerts once more if it returns.
    if len(state) > 6000:
        state = dict(sorted(state.items())[-6000:])
    return hits, state



def newly_claimable(already):
    """Issues in WATCH_REPOS that have just become takeable.

    Independent of the new-issue sweep: its own state key, its own query, and
    it never touches `seen`. One search call per repo. An issue only appears
    here once -- after that its key lives in `claimable_seen`.
    """
    out, keys = [], set()
    for repo, extra in WATCH_REPOS.items():
        q = f"repo:{repo} is:issue is:open no:assignee {extra}"
        for it in search(q, pages=1):
            key = f"{repo}#{it['number']}"
            keys.add(key)
            if key in already:
                continue
            # The query only proves nobody is assigned. It cannot see a fix
            # that already merged without closing the issue, or a cross-
            # referenced open PR. cve-lite-cli#1590 passed every filter here
            # while being fixed and parked: open, unassigned, `help wanted`,
            # no linked PR, and the author asking a maintainer to close it.
            v = is_free(repo, it["number"], it.get("body") or "",
                        (it.get("user") or {}).get("login", ""))
            if not v:
                # None means the API failed. Neither it nor a False lands in
                # `already`, so a transient failure is retried next run.
                continue
            out.append({"repo": repo, "num": it["number"],
                        "title": it["title"], "url": it["html_url"],
                        "beginner": True, "claimable": True})
    return out, keys


def main():
    if not TOKEN:
        print("ERROR: GITHUB_TOKEN not set")
        return 1

    if "--test" in sys.argv:
        print("Sending a test notification...", flush=True)
        notify([{"repo": "zulip/zulip-terminal", "num": 687, "beginner": True,
                 "title": "TEST - notification path is working",
                 "url": "https://github.com/zulip/zulip-terminal/issues/687"}])
        return 0

    owners = json.load(open(ORGS, encoding="utf-8"))["owners"]
    state = {"seen": [], "free": [], "last_scan": None}
    if os.path.exists(STATE):
        try:
            state = json.load(open(STATE, encoding="utf-8"))
        except (OSError, ValueError):
            pass
    seen = set(state.get("seen", []))

    now = datetime.now(timezone.utc)
    floor = now - timedelta(hours=MAX_LOOKBACK_H)
    since = floor
    if state.get("last_scan"):
        try:
            since = max(floor, datetime.fromisoformat(state["last_scan"]))
        except ValueError:
            pass
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{len(owners)} owners, issues created since {stamp}", flush=True)

    raw = {}
    for b in range(0, len(owners), BATCH):
        chunk = owners[b:b + BATCH]
        q = (" ".join(f"org:{o}" for o in chunk)
             + f" is:issue is:open no:assignee created:>={stamp}")
        for it in search(q):
            m = re.match(r"https?://github\.com/([^/]+)/([^/]+)/issues/",
                         it["html_url"])
            if m:
                raw[f"{m.group(1)}/{m.group(2)}#{it['number']}"] = (it, m.group(1))
    print(f"{len(raw)} new issues found", flush=True)

    # Gates 1 and 2, before spending any request on vetting.
    shortlist = []
    for key, (it, owner) in raw.items():
        if key in seen:
            continue
        labels = [l["name"] for l in it.get("labels", [])]
        if NOISE_TITLE.search(it["title"]):
            continue
        if NOISE_REPO.search(key.rsplit("#", 1)[0].split("/")[-1]):
            continue
        # The primary org has its own pass with no label gate at all.
        if owner == PRIMARY_OWNER:
            continue
        keep, beg = interesting(labels, owner)
        if not keep:
            continue
        repo, num = key.rsplit("#", 1)
        shortlist.append({"repo": repo, "num": int(num), "title": it["title"],
                          "url": it["html_url"], "created": it["created_at"],
                          "labels": labels, "beginner": beg, "owner": owner,
                          "body": it.get("body") or "",
                          "author": (it.get("user") or {}).get("login", "")})
    print(f"{len(shortlist)} worth vetting", flush=True)

    free, evaluated = [], set()
    for c in shortlist:
        v = is_free(c["repo"], c["num"], c["body"], c["author"])
        if v is None:
            continue                       # leave unseen; re-check next run
        evaluated.add(f"{c['repo']}#{c['num']}")
        if v:
            free.append(c)
    free.sort(key=lambda c: (not c["beginner"], c["created"]))

    # Separate pass: gated repos where an OLD issue just became claimable.
    # Failures here must not cost us the new-issue results, so it is wrapped.
    # Primary org: everything, labelled or not, and again when triage lands.
    # Wrapped like the pass below so a failure cannot cost us the main sweep.
    owasp_state = state.get("owasp")   # None until the first run
    try:
        owasp_hits, owasp_state = owasp_sweep(owasp_state, stamp)
    except Exception as exc:  # noqa: BLE001
        print(f"  ! OWASP pass failed: {exc}", flush=True)
        owasp_hits, owasp_state = [], (owasp_state or {})
    if owasp_hits:
        print(f"{len(owasp_hits)} OWASP issue(s) new or retriaged", flush=True)
        for c in owasp_hits:
            print(f"   >>> [{c['primary']}] {c['repo']}#{c['num']} "
                  f"{c['title'][:60]}", flush=True)

    claim_seen = set(state.get("claimable_seen", []))
    try:
        just_claimable, still_claimable = newly_claimable(claim_seen)
    except Exception as exc:  # noqa: BLE001
        print(f"  ! claimable pass failed: {exc}", flush=True)
        just_claimable, still_claimable = [], claim_seen
    if just_claimable:
        print(f"{len(just_claimable)} JUST BECAME CLAIMABLE", flush=True)
        for c in just_claimable:
            print(f"   >>> {c['repo']}#{c['num']} {c['title'][:60]}", flush=True)
    # Drop keys that are no longer claimable so they alert again if they return.
    # Only forget keys when the query actually answered. A rate-limited or
    # failed search returns nothing, and intersecting with that wiped the
    # memory, so the same issues were re-announced as "JUST BECAME CLAIMABLE"
    # run after run (#1461, #1462 and #1463 arrived four times).
    if still_claimable:
        claim_seen &= still_claimable
    claim_seen |= {f"{c['repo']}#{c['num']}" for c in just_claimable}

    json.dump({"seen": sorted(seen | evaluated)[-4000:],
               "owasp": owasp_state,
               "free": sorted(f"{c['repo']}#{c['num']}" for c in free),
               "claimable_seen": sorted(claim_seen),
               "last_scan": now.isoformat(),
               "updated": now.isoformat()},
              open(STATE, "w", encoding="utf-8"), indent=1)

    with open(LATEST, "w", encoding="utf-8") as fh:
        fh.write(f"# GSoC watcher\n\nLast run: {now:%Y-%m-%d %H:%M} UTC  \n"
                 f"Watching **{len(owners)}** GSoC org GitHubs.\n\n")
        fh.write(f"Scanned issues opened since {stamp}: **{len(raw)}** new, "
                 f"**{len(shortlist)}** passed the noise/interest filter, "
                 f"**{len(free)}** genuinely free.\n\n")
        if free:
            fh.write("## Free to claim\n\n")
            for c in free:
                star = " **[beginner]**" if c["beginner"] else ""
                fh.write(f"- [{c['repo']}#{c['num']}]({c['url']}){star} "
                         f"{c['title']}\n")

    # Claimable items go first: they have a minutes-long window, new issues
    # do not. Both ride the same Telegram message so volume is unchanged.
    # owasp_sweep covers all of org:OWASP and WATCH_REPOS holds OWASP repos
    # too, so one issue can surface in both. The claimable tag is the
    # stronger signal, so it wins and the OWASP copy is dropped.
    claimable_keys = {f"{c['repo']}#{c['num']}" for c in just_claimable}
    owasp_hits = [c for c in owasp_hits
                  if f"{c['repo']}#{c['num']}" not in claimable_keys]
    push = just_claimable + owasp_hits + free
    if push:
        print(f"{len(free)} free issue(s), {len(just_claimable)} newly claimable",
              flush=True)
        for c in free[:20]:
            print(f"   {c['repo']}#{c['num']} {c['title'][:70]}", flush=True)
        notify(push[:MAX_PUSH], max(0, len(push) - MAX_PUSH))
    else:
        print("nothing new and free this run", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
