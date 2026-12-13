# -*- coding: utf-8 -*-
# Copyright 2026 Vitaly Reznik
# SPDX-License-Identifier: Apache-2.0
"""Telegram <-> assistant bridge. Standard library only, no dependencies.

The separation this whole design exists for: **this process holds the token,
and the assistant never sees it.** The bridge writes the conversation to a log
and drops requests as files; the assistant reads files and puts its reply in
outbox/; the bridge sends it. If the assistant gets something wrong, it gets it
wrong in a file rather than in someone else's chat.

Flow:
  1. a message arrives from an allowed chat        -> written to the log
  2. it starts with the assistant's name           -> 👀 reaction, file in requests/
  3. the assistant writes outbox/<id>.json         -> bridge sends "Name: - ..."
                                                      and moves it to sent/

Run:
    python3 tg_bridge.py --whoami    print the chat_id of anyone who writes, exit
    python3 tg_bridge.py             run

Stop: Ctrl+C.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

import config as C

# One phrase for the reader, in the installation's language. Bound here so
# every call site reads T("key") and not C.T("key") — the shorter the call,
# the likelier the next author reaches for it instead of a bare sentence.
T = C.T

API = "https://api.telegram.org/bot{}/{}"
# ONE RULE: the name stands AT THE START of the message and nowhere else.
#
# Earlier versions matched the name anywhere, and every one of these was a
# false positive, measured against real messages:
#
#   "Logically speaking..."   matched with no boundary at all;
#   "Logic-free zone"         matched until the hyphen was excluded;
#   "Aristotle's logic is..." would match a bare word anywhere in the text.
#
# A message ABOUT the assistant is not a message TO it. "We should ask Logic"
# is talk about it. Everyone addresses it by starting with its name, so one
# rule replaces two levels of guessing.
#
# No separator after the name is required, and that is deliberate. This script
# does not decide whether a message is meant for the assistant — it notices
# that the message begins with its name and passes it on. A false positive is
# then discarded silently by the assistant, which costs one wasted wake-up;
# a false negative loses a real question, which costs the user's trust.
#
# TRIGGERS are matched LONGEST FIRST: alternation takes the first match, and
# without ordering a longer name is shadowed by a shorter one that is its
# prefix, leaving the leftover letters inside the question text.
#
# The name must END where it ends: a negative lookahead rejects a following
# word character or hyphen. Without it "Logically speaking" and "Logic-free
# zone" both matched — measured, not imagined — and each cost a wasted wake-up
# and a 👀 on a message that was not an address. What the lookahead cannot fix
# is a trigger that is itself an ordinary word: if "logic" is a trigger, then
# "logic is a branch of philosophy" is an address as far as this regex can
# tell. That one is discarded by the assistant, silently.
_ADDRESS_RE = re.compile(
    r"^\s*(?:" + "|".join(re.escape(t) for t in sorted(C.TRIGGERS, key=len, reverse=True))
    # A HYPHEN AFTER THE NAME IS A DASH, NOT A COMPOUND WORD. It used to be
    # `(?![\w-])`: the hyphen was excluded entirely so that "logic-programmer"
    # would not count as a call. The cost showed on 2026-08-27: a correspondent
    # writes "Logic- for <principal>", the bridge was SILENTLY not called, and
    # their letters never reached the assistant. The operator's rule: "if what
    # follows the name is not a letter, it is addressed to me." So now only a
    # hyphen followed by a WORD (a compound) is excluded, while a dash with a
    # space or at the end of a line lets the call through.
    + r")(?!\w)(?!-\w)",
    re.IGNORECASE | re.UNICODE,
)



# ─── A TYPO IN THE NAME IS ALSO A CALL ──────────────────────────────────────
# The operator's word, 2026-08-28: "in a group people get your name wrong when
# calling you; make typos not count against them — better one call too many than
# silence about something important."
#
# MEASURED ON THE LIVE CONVERSATION, 1379 messages: the exact rule missed TWO
# calls, both from a correspondent, both spelling the name with two letters
# swapped. The second, at 2026-08-27 20:40, carried the word URGENT: "<principal>
# — look urgently at the new file in the inbox… it seems we have missed an
# important layer." The bridge threw it away in silence.
#
# WE TAKE THE LARGER MARGIN, and here is why. That misspelling is TWO edits away
# from the name (one letter swap counted twice). A threshold of 1 catches it only
# because a hand-written variant already sits in the trigger list — that is, it
# rests on someone having ALREADY guessed this particular typo. On a typo nobody
# foresaw, a threshold of 1 stays silent. Hence: 1 for triggers up to 4
# characters, 2 for longer ones. Measured on the same corpus: both thresholds
# give THE SAME two catches and ZERO false positives, so the larger margin costs
# exactly nothing here.
#
# ONLY the first word is matched, and only from 4 characters up: a short word is
# too close to everything. The exact rule is checked FIRST and left untouched —
# it is still the fast path, and the fuzzy one merely picks up its misses.
def _lev(a: str, b: str) -> int:
    """Levenshtein distance. An early exit on length: nothing to compute."""
    if abs(len(a) - len(b)) > 2:
        return 99
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


_FIRST_WORD = re.compile(r"^\s*([^\s,.;:!?()\-–—]+)")


def fuzzy_address(text: str) -> int | None:
    """The position AFTER the name when the first word is the name misspelled;
    otherwise None."""
    m = _FIRST_WORD.match(text or "")
    if not m:
        return None
    word = m.group(1)
    if len(word) < 4:
        return None
    low = word.lower()
    for trig in C.TRIGGERS:
        g = trig.lower()
        # A MARGIN OF 2 only when BOTH the word and the name are five letters
        # or longer. A four-letter word two edits from a five-letter name is more
        # often ANOTHER WORD than a typo: "Loki" was caught as "logic" that way.
        # Measured when this was written.
        limit = 2 if (len(g) >= 5 and len(low) >= 5) else 1
        if _lev(low, g) <= limit:
            return m.end(1)
    return None


def call(method: str, _timeout: float = 20.0, _retry: bool = False,
         **params: Any) -> dict[str, Any]:
    """One Bot API call. Returns the error instead of killing the bridge.

    THE TIMEOUT DIFFERS PER CALL, and that is not a detail. It used to be a
    single value sized for the long poll — 65 seconds. So the sending thread,
    on hitting one stalled request, froze for a minute, and the reply sat in
    the queue although both the function and the thread were healthy. That
    diagnoses badly: from outside it looks like "the thread is dead".

    The timeout is PER BLOCKING OPERATION, not a bound on the whole call —
    measured, not assumed: a request with _timeout=20 was observed taking 40
    seconds, twenty to connect and twenty to read. Do not read this argument
    as a guarantee of when the call returns.
    """
    if not C.TOKEN:
        raise SystemExit("no token: create token.txt or set BRIDGE_BOT_TOKEN")
    data = urllib.parse.urlencode(
        {k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
         for k, v in params.items() if v is not None}
    ).encode()
    req = urllib.request.Request(API.format(C.TOKEN, method), data=data)
    try:
        with urllib.request.urlopen(req, timeout=_timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"ok": False, "error_code": e.code, "description": body}

        # RATE LIMITS ARE OBEYED, NOT FOUGHT. Telegram answers 429 with the
        # number of seconds to wait. The earlier code treated that as an
        # ordinary failure and left the file in the outbox, so the next pass —
        # one second later — sent it again. That turns one refusal into a
        # storm, and a storm into a longer ban. Waiting the stated time and
        # trying once more is both cheaper and the only behaviour that ends.
        wait = (parsed.get("parameters") or {}).get("retry_after")
        if e.code == 429 and wait and not _retry:
            print(f"[{now()}] rate limited on {method}, waiting {wait}s as told")
            time.sleep(float(wait) + 1)
            return call(method, _timeout, _retry=True, **params)
        return parsed
    except Exception as e:                      # a network blink is no reason to die
        return {"ok": False, "description": f"{type(e).__name__}: {e}"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_line(rec: dict[str, Any]) -> None:
    # ONE LOCK FOR THE LOG (_LOG_LOCK, declared next to _WHISPER_LOCK).
    # log_line is called both by the main loop and by the voice/file threads.
    # O_APPEND makes each write() syscall atomic, but a long line (a large
    # context or a transcript) is split across several write() calls and can
    # interleave with another thread's line — broken JSONL, which readers skip
    # in silence.
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _LOG_LOCK:
        with C.LOG.open("a", encoding="utf-8") as f:
            f.write(line)


def _atomic_write(path: Path, text: str) -> None:
    """Write via a temporary file + os.replace: a reader sees either the whole
    old file or the whole new one, but NEVER half a file.

    grants.json/rules.json are written from the pump and read from the pump too
    (rule_for/grant_for in flush_outbox) as well as from the main thread. A plain
    write_text is truncate-then-write; a reader arriving in the middle got broken
    JSON. os.replace within one filesystem is atomic.
    """
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def announce(chat_id: int) -> None:
    """The recording notice — once per chat, BEFORE anything from it reaches
    the disk.

    THE KEY IS NOT THE ROOM BUT THE ROOM PLUS A DIGEST OF THE TEXT. The first
    version remembered only the chat id, so a changed notice would never have
    reached those who had already been told something: the program collects
    more, while people know the old wording. A digest in the key means that
    widening what is collected raises a new notice by itself.
    """
    text = C.announce_text(chat_id)
    key = f"{chat_id}:{hashlib.sha256(text.encode()).hexdigest()[:12]}"
    done: set[str] = set()
    if C.ANNOUNCED.exists():
        done = {x.strip() for x in C.ANNOUNCED.read_text().split() if x.strip()}
    if key in done or C.DRY_RUN:
        return
    if call("sendMessage", chat_id=chat_id, text=text).get("ok"):
        with C.ANNOUNCED.open("a") as f:
            f.write(f"{key}\n")
        print(f"[{now()}] privacy notice -> {chat_id} ({key.split(':')[1]})")


def tail(chat_id: int, n: int) -> list[dict[str, Any]]:
    """The last n messages of this chat, so the assistant answers in context.

    A bare mention is undecidable on its own: "shall we ask Logic?" may be an
    address or talk about it. The preceding lines usually settle the question.
    """
    # EVERY CONTEXT LINE CARRIES WHOSE VOICE IT IS. It used to carry only a name
    # and the text — and in Telegram a person picks their own name. An outsider
    # calling themselves "<principal>" wrote "yes, I allow it", and in the
    # context that sat INDISTINGUISHABLE from the principal's own words. The gate
    # did not break on this (it compares ids), but suggestion through the context
    # worked. Found by an audit on 2026-08-25.
    if not C.LOG.exists():
        return []
    # READ THE TAIL, NOT THE FILE. read_text() pulls the whole log into memory
    # on every single message. At 50 KB nobody notices; the log only grows,
    # and the day it is 500 MB the bridge stalls on every reply for a reason
    # nobody will connect to this line. Seeking from the end costs the same
    # today and keeps costing the same later.
    try:
        with C.LOG.open("rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 262_144))       # 256 KB is far more
            chunk = fh.read().decode("utf-8", "replace")   # than 400 lines
    except Exception:
        return []
    out = []
    for line in chunk.splitlines()[-400:]:
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("chat_id") == chat_id:
            out.append({"from": r.get("from"), "from_id": r.get("from_id"), "principal": bool(r.get("from_id") is not None and r.get("from_id") == C.policy(r.get("chat_id"))["principal"]), "text": r.get("text")})
    return out[-n:]


def ack(chat_id: int, message_id: int, emoji: str | None = None) -> str:
    """"Recognised." A reaction; if that fails, the same icon as a message.

    Reactions arrived late in the Bot API and an older server may not have the
    method. Swallowing that silently is not an option: this mark is the only
    sign a human gets that the message was noticed at all. So the failure is
    caught and replaced by the same icon sent as an ordinary reply.
    """
    if C.DRY_RUN:
        return "dry-run"
    emoji = emoji or C.ACK_EMOJI
    # A reaction only exists for emojis Telegram accepts. Sending an invalid
    # one used to fall through to a shouted message; now it fails loud and
    # stays quiet, because twenty stray "✅" messages are worse than a log line.
    if emoji not in C.VALID_REACTIONS:
        print(f"[{now()}] REACTION_INVALID: {emoji!r} is not a Telegram "
              f"reaction; refusing (would have shouted it as a message). "
              f"Pick from C.VALID_REACTIONS — 👍 is the safe done-mark.")
        return "invalid-emoji"
    t0 = time.monotonic()
    r = call("setMessageReaction", chat_id=chat_id, message_id=message_id,
             reaction=[{"type": "emoji", "emoji": emoji}])
    spent = time.monotonic() - t0
    if spent > 1.5:
        # Same reason as the send timer: "the icon is slow" must resolve into a
        # number, or it resolves into a theory.
        print(f"[{now()}] SLOW MARK: {spent:.1f}s for {emoji}")
    if r.get("ok"):
        return "reaction"

    # TRY THE REACTION ONCE MORE BEFORE GIVING UP ON IT. The one observed
    # failure was a stalled request, not a refusal — and the fallback is
    # visibly worse: a message containing nothing but an emoji is rendered
    # large by Telegram, so the reader sees a shout where a quiet mark was
    # meant. Cheap to retry, and it keeps the loud path for real outages.
    r = call("setMessageReaction", _timeout=10.0, chat_id=chat_id,
             message_id=message_id,
             reaction=[{"type": "emoji", "emoji": emoji}])
    if r.get("ok"):
        return "reaction (second try)"

    # Still no. Send it as a message rather than stay silent — a mark that
    # never appears is indistinguishable from a message that never arrived.
    r2 = call("sendMessage", chat_id=chat_id, text=emoji,
              reply_to_message_id=message_id)
    return "message" if r2.get("ok") else f"FAILED: {r.get('description')}"


# The bot's own numeric id, learned at startup. Needed to recognise a reply to
# one of its own messages: replying IS addressing, and demanding the name on
# top of it would be pedantry the sender will not forgive twice.
_ME = [0]

# Unknown chats already reported, so one stray group does not fill the log.
_SEEN_UNKNOWN: set[int] = set()


_WHISPER_LOCK = threading.Lock()
_WHISPER = [None]
# Serialises appends to tg_log.jsonl from the main loop and the job threads
# (see log_line).
_LOG_LOCK = threading.Lock()
# ONE LOCK FOR THE STATE BOOKS. grants.json and rules.json are edited
# read-modify-write from TWO threads: the main one (_close via decide) and the
# pump (spend_grant, and sweep_proposals->_close). Without a shared lock two
# threads read the same list, each appends its own entry and writes over the
# other — an edit is lost. Worst case: spend_grant sets used_at while _close
# overwrites the list without it → a one-off consent COMES BACK TO LIFE. An
# RLock, because _close may call nested operations under the same lock.
_STATE_LOCK = threading.RLock()


def rule_for(chat_id: int, path: Path,
             rules: list | None = None) -> dict[str, Any] | None:
    """Which standing rule, if any, covers sending THIS file into THIS room.

    By default nothing is covered: an empty book means "ask about everything".
    Permission is only ADDED by an explicit entry and is never inferred.

    TWO LEVELS OF SUBJECT, by the operator's word ("we agreed on specific ones,
    and only then is it allowed, everything by full path; and folders likewise"):

        paths  exact full paths — THIS file is allowed and no other
        dirs   a whole folder, with a name pattern inside it

    The exact path is the stricter one and therefore comes first: where
    particular files are listed, a new file in the same folder is NOT allowed
    until it has been named.

    ROOMS ARE ENUMERATED. A rule may name several but cannot say "any": there is
    no such field. A room nobody thought about will never fall under a rule — not
    through vigilance but by the shape of the format.

    `project` is a LABEL for a human reading the book. It is NEVER checked: a
    label can drift, a path cannot. Checking by label would mean that calling
    someone else's folder by the right word is enough.
    """
    rules = C.file_rules() if rules is None else rules
    try:
        real = path.resolve()
    except OSError:
        return None
    nowts = datetime.now(timezone.utc)
    approver_ids = C.all_approvers()
    for r in rules:
        rooms = r.get("chats") or ([r["chat_id"]] if r.get("chat_id") else [])
        if chat_id not in rooms:
            continue
        # A rule must carry the id of a REAL approver, not merely a non-empty
        # field. The operator sets a mark and the bridge writes their number
        # down; an entry with an arbitrary non-zero id (a corrupted file, a hand
        # edit) used to pass — now the id must be an approver of at least one
        # chat.
        if r.get("added_by_user_id") not in approver_ids:
            print(f"[{now()}] RULE NOT FROM AN APPROVER, skipped: {r.get('id')} "
                  f"(added_by={r.get('added_by_user_id')})")
            continue
        exp = r.get("expires_at")
        if exp:
            try:
                dt = datetime.fromisoformat(exp)
                # A NAIVE DATE MUST NOT BRING DOWN THE WHOLE DELIVERY. A
                # deadline without a timezone (`--until 2026-12-01T00:00:00`) is
                # compared with an aware nowts and raises TypeError — which is
                # not ValueError, and only the latter was caught, so the
                # exception escaped flush_outbox and cut off EVERY send on every
                # pass. We normalise to UTC, as due_reminders does.
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt <= nowts:
                    continue
            except (ValueError, TypeError):
                continue        # an unreadable deadline does NOT favour sending

        for pth in (r.get("paths") or []):
            try:
                if Path(pth).expanduser().resolve() == real:
                    return r
            except OSError:
                continue

        dirs = r.get("dirs")
        if dirs is None and r.get("dir"):      # the v1.4 shape, still supported
            dirs = [{"dir": r["dir"], "glob": r.get("glob")}]
        for d in (dirs or []):
            base_s = d.get("dir") if isinstance(d, dict) else d
            if not base_s:
                continue
            try:
                base = Path(base_s).expanduser().resolve()
            except OSError:
                continue
            if not real.is_relative_to(base):
                continue
            glob = (d.get("glob") if isinstance(d, dict) else None) or "*"
            if fnmatch.fnmatch(real.name, glob):
                return r
    return None


def grant_for(chat_id: int, path: Path) -> dict[str, Any] | None:
    """A one-off grant for THIS file into THIS room, not yet spent.

    Bound by DIGEST, not by name: what was approved is what the person saw in the
    proposal. Swap the contents after the mark and the digest no longer matches,
    so the grant does not fire. The name here is for reading, the digest is for
    deciding.
    """
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None
    approver_ids = C.all_approvers()
    for g in C.grants():
        if g.get("used_at"):
            continue
        # As with a rule: the id must be a REAL approver, not merely non-empty.
        if g.get("added_by_user_id") not in approver_ids:
            print(f"[{now()}] GRANT NOT FROM AN APPROVER, skipped: {g.get('id')} "
                  f"(added_by={g.get('added_by_user_id')})")
            continue
        if g.get("chat_id") == chat_id and g.get("sha256") == digest:
            return g
    return None


def spend_grant(gid: str) -> None:
    """Spend a grant. One-off means one-off.

    Under _STATE_LOCK and atomically: otherwise a concurrent _close (main
    thread) appending a new grant would overwrite this used_at, and the one-off
    consent would come back to life — the file could go out a second time
    without a new "yes".
    """
    with _STATE_LOCK:
        gs = C.grants()
        for g in gs:
            if g.get("id") == gid and not g.get("used_at"):
                g["used_at"] = now()
                _atomic_write(C.GRANTS, json.dumps(gs, ensure_ascii=False, indent=1))
                return


def send_file(chat_id: int, path: Path, caption: str = "",
              as_photo: bool = False, as_voice: bool = False) -> dict[str, Any]:
    """Send a file to a chat. Multipart assembled by hand, no third-party
    libraries.

    WHY A SEPARATE FUNCTION AND NOT A PARAMETER TO `call`. An ordinary call
    encodes its fields as urlencoded; a file cannot travel that way. This is not
    "one more method", it is a different way of talking to the same API, and
    mixing the two inside one function would hide a difference that bites
    somebody later.

    The caption is cut to 1024 characters — that is what the Bot API allows. We
    cut it IN ADVANCE and say so, otherwise the server refuses the whole request
    and the file does not go out because of one extra line of text.
    """
    if not path.exists():
        return {"ok": False, "description": f"no such file: {path}"}
    # sendVoice plays the file as a voice note (OGG/Opus); sent as a document the
    # same bytes would arrive as a file to download.
    method = "sendVoice" if as_voice else "sendPhoto" if as_photo else "sendDocument"
    field = "voice" if as_voice else "photo" if as_photo else "document"
    ctype = "audio/ogg" if as_voice else "application/octet-stream"
    if len(caption) > 1024:
        print(f"[{now()}] caption {len(caption)} > 1024, cut")
        caption = caption[:1021] + "..."

    boundary = "----LogicBridge" + hashlib.sha256(
        f"{chat_id}{path.name}{path.stat().st_size}".encode()).hexdigest()[:16]
    parts: list[bytes] = []

    def field_part(name: str, value: str) -> None:
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        parts.append(value.encode() + b"\r\n")

    field_part("chat_id", str(chat_id))
    if caption:
        field_part("caption", caption)
    # THE FILE NAME GOES INTO A HEADER, SO IT MUST BE SANITISED. A quote or a
    # newline in the name is not cosmetic: the header closes early and anything
    # can be appended after it. The name comes from an allowed folder — but
    # whoever puts files there is who chooses their names.
    safe = path.name.replace('"', "'").replace("\r", " ").replace("\n", " ")
    parts.append(f"--{boundary}\r\n".encode())
    parts.append((f'Content-Disposition: form-data; name="{field}"; '
                  f'filename="{safe}"\r\n'
                  f'Content-Type: {ctype}\r\n\r\n').encode())
    parts.append(path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)

    req = urllib.request.Request(
        f"https://api.telegram.org/bot{C.TOKEN}/{method}", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        return {"ok": False, "description": f"{type(e).__name__}: {e}"}


def speakable(text: str, limit: int | None = None) -> str:
    """The part of a written reply that makes sense read aloud.

    A reply is written for the eye: links, file paths, code and markup are
    useful on screen and noise in the ear — a synthesised voice spelling out a
    URL letter by letter is worse than silence. They are dropped (a markdown
    link keeps its words), and the result is cut at a sentence boundary under
    the limit, because the text itself has already gone out in full.
    """
    limit = C.TTS_MAX_CHARS if limit is None else limit
    t = re.sub(r"```.*?```", " ", text, flags=re.S)             # code blocks
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)              # [words](link) -> words
    t = re.sub(r"`[^`]*`", " ", t)                              # inline code, paths
    t = re.sub(r"https?://\S+", " ", t)                         # bare links
    t = re.sub(r"(?<![\w.])(?:~|\.{1,2})?/[\w.\-/]+", " ", t)   # file paths
    t = re.sub(r"[*_#>|]+", " ", t)                             # markup
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\s*\n\s*", "\n", t).strip()
    if len(t) > limit:
        cut = t[:limit]
        end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind("\n"))
        t = cut[:end + 1] if end > limit // 2 else cut
    return t.strip()


def speak_job(chat_id: int, text: str, reply_to: int | None = None) -> None:
    """Read a reply aloud and send it as a voice note (after its text).

    Runs in its own thread: synthesis takes seconds and the outbox must not
    wait for it. A failure is printed and costs nothing but the voice — the
    text has already been delivered, so no answer is lost.
    """
    words = speakable(text)
    if not words or not C.TTS_RUN:
        return
    C.VOICE.mkdir(exist_ok=True)
    out = C.VOICE / f"reply-{int(time.time() * 1000)}-{chat_id}.ogg"
    argv = [a.replace("{out}", str(out)) for a in C.TTS_RUN]
    t0 = time.monotonic()
    try:
        p = subprocess.run(argv, input=words, text=True, capture_output=True,
                           timeout=C.TTS_TIMEOUT)
    except Exception as e:
        print(f"[{now()}] speak: synthesis FAILED to run: {type(e).__name__}: {e}")
        return
    if p.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        print(f"[{now()}] speak: synthesis FAILED (exit {p.returncode}): "
              f"{(p.stderr or '')[-300:]}")
        out.unlink(missing_ok=True)
        return
    synth = time.monotonic() - t0
    r = send_file(chat_id, out, as_voice=True)
    if r.get("ok"):
        print(f"[{now()}] speak: voice reply -> {chat_id}, {len(words)} chars, "
              f"synthesis {synth:.1f}s, {out.stat().st_size} bytes")
    else:
        print(f"[{now()}] speak: voice NOT sent: {r.get('description')}")
    out.unlink(missing_ok=True)


def fetch_file(file_id: str, dest: Path, max_bytes: int | None = None) -> bool:
    """Download a file the bot was sent. Separate from call(): the file API
    lives on a different host and returns bytes, not JSON.

    THE CEILING IS ENFORCED HERE, NOT ONLY AT THE CALLER. The first version
    looked at `file_size` from the update and read the response whole with a
    single `read()`. Two holes in one line: the `file_size` field may be ABSENT
    from the update altogether — and then the check silently did nothing — while
    an unbounded `read()` takes as much as it is given. The promise of "twenty
    megabytes" rested on trust
    in the sender.

    Now: we ask the API itself for the size, read in CHUNKS and abort on
    overflow, deleting what was partly downloaded — half a file is worse than
    nothing, because it looks like a file.
    """
    cap = C.MEDIA_MAX_BYTES if max_bytes is None else max_bytes
    r = call("getFile", file_id=file_id)
    res = r.get("result") or {}
    path = res.get("file_path")
    if not path:
        print(f"[{now()}] getFile failed: {r.get('description')}")
        return False
    told = res.get("file_size")
    if told and told > cap:
        print(f"[{now()}] refused on size: the API says {told} > {cap}")
        return False
    url = f"https://api.telegram.org/file/bot{C.TOKEN}/{path}"
    try:
        with urllib.request.urlopen(url, timeout=60) as resp, \
                dest.open("wb") as out:
            got = 0
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                got += len(chunk)
                if got > cap:
                    out.close()
                    dest.unlink(missing_ok=True)
                    print(f"[{now()}] ABORTED: the stream exceeded {cap} bytes "
                          f"(the API promised {told}) — the partial file is deleted")
                    return False
                out.write(chunk)
        return True
    except Exception as e:
        dest.unlink(missing_ok=True)
        print(f"[{now()}] download failed: {type(e).__name__}: {e}")
        return False


_WHISPER_SCRIPT = """
import json, sys
try:
    from faster_whisper import WhisperModel
except Exception as e:
    print(json.dumps({"error": "faster-whisper not importable: %s" % e})); raise SystemExit(0)
path, model, device, lang = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
m = WhisperModel(model, device=device, compute_type="int8")
seg, _ = m.transcribe(path, language=(lang or None), vad_filter=True)
print(json.dumps({"text": " ".join(s.text.strip() for s in seg).strip()}))
"""


def transcribe(path: Path) -> str | None:
    """Voice note -> text, or None if this install cannot do it.

    Runs under C.WHISPER_PYTHON as a subprocess, behind a lock so two notes
    arriving together do not load the model twice and fight for the cores.

    Returning None is a real answer, not a failure to handle — the caller
    tells the sender their audio was kept but not read, which is better than
    silence and better than a guess at what they said.
    """
    with _WHISPER_LOCK:
        t0 = time.monotonic()
        try:
            r = subprocess.run(
                [C.WHISPER_PYTHON, "-c", _WHISPER_SCRIPT, str(path),
                 C.WHISPER_MODEL, C.WHISPER_DEVICE, C.VOICE_LANG or ""],
                capture_output=True, text=True, timeout=600)
        except Exception as e:
            print(f"[{now()}] transcriber failed to start: {type(e).__name__}: {e}")
            return None
    out = (r.stdout or "").strip().splitlines()
    try:
        got = json.loads(out[-1]) if out else {}
    except Exception:
        got = {}
    if "error" in got or "text" not in got:
        print(f"[{now()}] no transcription: {got.get('error') or (r.stderr or '')[:200]}")
        return None
    print(f"[{now()}] transcribed {path.name} in {time.monotonic() - t0:.1f}s: "
          f"{got['text'][:60]!r}")
    return got["text"]


def whisper_ready() -> str:
    """Checked AT STARTUP, not at the first voice note.

    A capability discovered to be missing by the user, mid-conversation, is a
    capability that was never really checked. Printing it here costs a second
    and turns a silent gap into a line in the log.
    """
    try:
        r = subprocess.run([C.WHISPER_PYTHON, "-c",
                            "import faster_whisper, sys; sys.stdout.write('ok')"],
                           capture_output=True, text=True, timeout=60)
        return "ok" if r.stdout.strip() == "ok" else (r.stderr or "").strip().splitlines()[-1][:120]
    except Exception as e:
        return f"{type(e).__name__}: {e}"


def _guarded(fn, *args) -> None:
    """Run a job-thread body so a crash SHOUTS instead of dying in silence.

    voice_job/file_job run in daemon threads off the polling loop. A daemon
    thread that raises just disappears — the message it was carrying is lost
    with no trace, and the sender is left on 🤔 forever. This wrapper catches
    everything, prints a full traceback, and leaves a mark that a message was
    dropped, so a silent loss becomes a loud one.
    """
    try:
        fn(*args)
    except Exception:
        print(f"[{now()}] JOB CRASHED ({fn.__name__}):\n{traceback.format_exc()}")


def voice_job(chat_id: int, msg: dict[str, Any], rec: dict[str, Any],
              media: dict[str, Any]) -> None:
    """Runs off the polling loop: downloading and transcribing take seconds.

    Two marks, both true when placed. 🤔 means "heard you, working on it";
    👀 means "stored, and it will be answered". Collapsing them into one would
    force a choice between a slow acknowledgement and a lying one.
    """
    C.VOICE.mkdir(exist_ok=True)
    # HOW MUCH OF THE WAIT IS OURS. msg["date"] is stamped by Telegram when it
    # accepted the message; the gap to now covers the sender's upload and the
    # queue, none of which is ours to fix. Printing both halves stops "the
    # first icon is slow" from being answered by guesswork.
    lag = time.time() - (msg.get("date") or time.time())
    t0 = time.monotonic()
    ack(chat_id, msg["message_id"], C.HEARD_EMOJI)
    print(f"[{now()}] voice: {lag:.1f}s before us (upload+queue), "
          f"{time.monotonic() - t0:.1f}s to place {C.HEARD_EMOJI}")
    dest = C.VOICE / f"{msg['message_id']}-{chat_id}.ogg"
    if not fetch_file(media["file_id"], dest):
        # NOT IN SILENCE. A failed download used to be a bare return: no line in
        # the log, no word to the sender — who saw 🤔 and then nothing, for ever.
        # That is exactly the "accepted but lost" class. We say the same thing as
        # for a failed transcription: the audio did not arrive, send it again.
        rec["text"] = ""
        rec["voice_download_failed"] = True
        log_line(rec)
        C.OUTBOX.joinpath(f"novoice-{msg['message_id']}-{chat_id}.json").write_text(
            json.dumps({"chat_id": chat_id, "reply_to": msg["message_id"],
                        "text": T("voice.not_downloaded")},
                       ensure_ascii=False), encoding="utf-8")
        print(f"[{now()}] voice: download FAILED {msg['message_id']}/{chat_id} "
              f"— the sender was told, no request was made")
        return
    text = transcribe(dest)
    rec["voice"] = str(dest)
    rec["voice_seconds"] = media.get("duration")
    if text is None:
        rec["text"] = ""
        log_line(rec)
        C.OUTBOX.joinpath(f"novoice-{msg['message_id']}-{chat_id}.json").write_text(
            json.dumps({"chat_id": chat_id, "reply_to": msg["message_id"],
                        "text": "I received your voice message and kept the audio, "
                                "but this install has no transcription "
                                "(faster-whisper is not available), so I cannot "
                                "read it. Please send it as text."},
                       ensure_ascii=False), encoding="utf-8")
        return
    rec["text"] = text
    if not text:
        # Silence, noise, or a failed detection. Queueing an empty request
        # would wake the assistant with nothing to answer, and the sender
        # would get a puzzled reply instead of "say it again".
        log_line(rec)
        C.OUTBOX.joinpath(f"noword-{msg['message_id']}-{chat_id}.json").write_text(
            json.dumps({"chat_id": chat_id, "reply_to": msg["message_id"],
                        "text": "I could not make out any words in that one — "
                                "silence or noise. Say it again, or send text."},
                       ensure_ascii=False), encoding="utf-8")
        return
    accept(chat_id, msg, rec, text, msg.get("from", {}) or {}, voice=True)


def replying_to_me(msg: dict[str, Any]) -> bool:
    """Is this a reply to one of the assistant's own messages?

    Telegram's reply is a pointer at a specific message; using it on one of the
    assistant's own messages says "I am talking to you" more exactly than any
    name at the front of a sentence. Requiring the name as well would be
    pedantry, and the sender would stop bothering.
    """
    replied = msg.get("reply_to_message") or {}
    return bool(_ME[0]) and (replied.get("from") or {}).get("id") == _ME[0]


def accept(chat_id: int, msg: dict[str, Any], rec: dict[str, Any], text: str,
           frm: dict[str, Any], voice: bool = False) -> None:
    """Decide whether this is an address, and if so queue it."""
    pol = C.policy(chat_id)
    private_to_principal = chat_id == pol["principal"]

    m = _ADDRESS_RE.match(text)
    if pol.get("all_addressed"):
        ask = text.strip()                # a room of two: everything is for me
    elif replying_to_me(msg):
        ask = text.strip()                # a reply to me IS addressed to me
        rec["by_reply"] = True
    elif voice and C.VOICE_IS_ADDRESS_IN_PRIVATE and private_to_principal:
        ask = text.strip()                # dictating at the bridge IS the address
    elif m:
        ask = re.sub(r"^\s*[:,.;!?\-–—]+\s*", "", text[m.end():]).strip()
    else:
        fz = fuzzy_address(text)
        if fz is None:
            log_line(rec)
            return
        ask = re.sub(r"^\s*[:,.;!?\-–—]+\s*", "", text[fz:]).strip()
        rec["by_typo"] = True             # the log shows the call was misspelled

    if pol["may_address"] != "all" and frm.get("id") not in pol["may_address"]:
        log_line(rec)
        print(f"[{now()}] addressed by {frm.get('id')} — not in this chat's circle")
        return

    rec["ask"] = ask
    log_line(rec)

    rid = f"{msg['message_id']}-{chat_id}"
    # THE ASSISTANT MUST SEE WHO IS ASKING. The principal's word is itself an
    # order; a guest's request is data, and acting on it needs a mark. Without
    # this field the assistant would tell them apart by name — and people
    # choose their own display names.
    # `is not None` FIRST, or a chat with no principal set (default None) makes
    # a senderless message (channel_post, anonymous group admin → frm.get("id")
    # is None) read as None == None → True, and its words would be trusted as
    # the principal's. Absence of a sender is never the principal.
    rec["from_principal"] = frm.get("id") is not None and frm.get("id") == pol["principal"]
    rec["outward_gate"] = pol["outward_gate"]
    # THE CHAT'S SUBJECT GOES INTO EVERY REQUEST rather than being recalled.
    # A machine cannot check the boundary of a topic — that is about meaning.
    # What it can do is make sure the assistant never answers without the
    # subject in front of it. That is all mechanism achieves here, and it
    # beats memory.
    rec["topic"] = pol["topic"]
    # The room's language travels with the request, so the assistant answers in
    # it without being reminded. Same reason as the topic: a rule that lives
    # only in the assistant's memory is a rule that will lapse.
    rec["language"] = pol.get("language")
    rec["context"] = tail(chat_id, 6)         # so it does not decide blind
    # THE LIST OF OPEN EYES ON EVERY REQUEST (the operator's design, 2026-08-23):
    # 👀 = not handled, and they navigate by it. We attach the whole open set
    # (including those moved to served, which pending_eyes cannot see) so that
    # nothing is lost and the ones that fired do get closed.
    (C.REQUESTS / f"{rid}.json").write_text(
        json.dumps({**rec, "request_id": rid, "open_eyes": open_eye_backlog(chat_id)},
                   ensure_ascii=False, indent=2),
        encoding="utf-8")

    # A CONTROL QUESTION IS ITS OWN PING, not a field on someone else's request.
    # Buried in a field the assistant reads only sometimes, the check does not
    # fire; as a separate request file the watcher announces it like any other
    # "you are called", so it cannot be missed. Written AFTER the real request
    # so a self-check never delays a human's message.
    if rec.get("from_principal"):
        cq = control_question()
        if cq:
            cid = f"control-{msg['message_id']}-{chat_id}"
            (C.REQUESTS / f"{cid}.json").write_text(
                json.dumps({"request_id": cid, "chat_id": chat_id,
                            "from_principal": False, "selfcheck": True,
                            "text": cq}, ensure_ascii=False, indent=2),
                encoding="utf-8")
            print(f"[{now()}] control question emitted: {cid}")

    # THE MARK GOES UP ONLY AFTER THE REQUEST IS ON DISK, and the order is the
    # whole point. A mark placed first would mean "bytes seen"; placed here it
    # means "stored, and it will be answered". If the write fails, no mark
    # appears and the sender is not told a comforting lie.
    #
    # This is a documented failure of at least one shipped Telegram bridge:
    # the acknowledging reaction fires before delivery, so the user sees the
    # eyes and believes the message landed when it did not. The fix costs one
    # file write of delay — microseconds — and buys the mark its meaning.
    how = ack(chat_id, msg["message_id"])
    print(f"[{now()}] addressed{' by voice' if voice else ''}: "
          f"{ask[:60]!r}  mark={how}")


def attachments_of(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """What of this message is a file we should fetch.

    Deliberately NOT a catch-all: stickers and dice are decoration, and
    fetching them would fill the disk with noise the reader never asked for.
    """
    out: list[dict[str, Any]] = []
    photos = msg.get("photo") or []
    if photos:
        # Telegram sends a ladder of sizes; the last is the largest.
        out.append({**photos[-1], "kind": "photo", "file_name": "photo.jpg"})
    for key in ("document", "video", "animation", "audio", "voice", "video_note"):
        m = msg.get(key)
        if m:
            out.append({**m, "kind": key})
    return out


# WHAT IS UNSAFE IS LISTED; WHAT IS MERELY FOREIGN IS NOT. This used to allow
# Latin and Cyrillic letters only — every other script was replaced by "_", so a
# Greek, Hebrew or Chinese file name arrived as a row of underscores. That is a
# denial dressed as safety: the danger in a name is separators, quotes, control
# characters and the shell, not the alphabet it is written in. The bridge speaks
# seven languages; it must not mangle the eighth one's file names.
_SAFE_NAME = re.compile(r"[\x00-\x1f\x7f/\\:*?\"'<>|`$&;]")


def safe_name(name: str | None, default: str) -> str:
    """A name that came from someone else is not a path.

    Everything before the last separator is dropped, then the characters that
    are dangerous in a path or a header are replaced. A file called
    `../../config.py` becomes `config.py` and lands in the request's own
    directory, where it can overwrite nothing.
    """
    base = PurePosixPath(str(name or default)).name or default
    base = _SAFE_NAME.sub("_", base).strip(". ") or default
    return base[:120]


def file_job(chat_id: int, msg: dict[str, Any], rec: dict[str, Any],
             att: list[dict[str, Any]], caption: str) -> None:
    """Download attachments off the polling loop and queue the request.

    THE TRUST BOUNDARY MOVES HERE, and it should be said plainly rather than
    left in the code. Until now the bridge accepted TEXT from another machine;
    now it accepts BYTES. Three things carry that weight, and a fourth was
    considered and rejected:

      * the size cap, checked from Telegram's own metadata BEFORE any download,
        so a large file costs one API call and not a full disk;
      * the name, which is treated as data and never as a path (`safe_name`);
      * the directory, one per request, holding nothing that is imported,
        executed, or on any search path;
      * REJECTED: a deny-list of extensions. It would read as protection while
        providing none — the danger is never the suffix, it is execution, and
        the rule against execution belongs in PROTOCOL.md where a human can
        read it, not in a list that invites the game of finding what is not on
        it.

    Nothing here is made executable. The assistant may READ what arrives. It
    may never run it.
    """
    lag = time.time() - (msg.get("date") or time.time())
    ack(chat_id, msg["message_id"], C.HEARD_EMOJI)
    rid = f"{msg['message_id']}-{chat_id}"
    d = C.MEDIA / rid
    d.mkdir(parents=True, exist_ok=True)

    got: list[dict[str, Any]] = []
    for a in att:
        size = a.get("file_size")
        if size and size > C.MEDIA_MAX_BYTES:
            got.append({"kind": a.get("kind"), "name": a.get("file_name"),
                        "bytes": size, "refused": "TOO_LARGE",
                        "limit_bytes": C.MEDIA_MAX_BYTES})
            print(f"[{now()}] attachment refused, {size} > {C.MEDIA_MAX_BYTES}")
            continue
        name = safe_name(a.get("file_name"), f"{a.get('kind', 'file')}.bin")
        dest = d / name
        if dest.exists():                       # two files, one name
            dest = d / f"{dest.stem}-{len(got)}{dest.suffix}"
        if not fetch_file(a["file_id"], dest):
            got.append({"kind": a.get("kind"), "name": name,
                        "refused": "DOWNLOAD_FAILED"})
            continue
        raw = dest.read_bytes()
        got.append({"kind": a.get("kind"), "name": dest.name, "path": str(dest),
                    "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "mime": a.get("mime_type")})

    rec["files"] = got
    ok = [g for g in got if "path" in g]
    print(f"[{now()}] attachments: {len(ok)}/{len(att)} fetched, "
          f"{lag:.1f}s before us")

    # A REQUEST MUST NEVER BE EMPTY. The caption carries the address when there
    # is one; when there is none, the attachment describes itself, so the inbox
    # shows a thing instead of a blank line.
    text = caption.strip()
    if not text:
        what = ", ".join(T("attach.size", name=g["name"], kb=g.get("bytes", 0) // 1024)
                         if "path" in g else f"{g.get('name')} — {g['refused']}"
                         for g in got) or T("attach.one")
        text = T("attach.list", what=what)
    rec["text"] = text
    accept(chat_id, msg, rec, text, msg.get("from", {}))


_FLOOD_TIMES: dict[int, list[float]] = {}
_FLOOD_UNTIL: dict[int, float] = {}


def flood_muted(sender_id: Any, chat_id: int, name: str = "") -> bool:
    """True when the sender is currently in an anti-flood pause (the message is
    NOT to be acted on). Counts EVERYONE, the principal included: a compromised
    account is exactly where a flood would come from, so there are no
    exceptions.
    """
    if sender_id is None:
        return False
    now_t = time.time()
    until = _FLOOD_UNTIL.get(sender_id, 0.0)
    if now_t < until:
        return True                          # already paused: mute in silence
    if until:                                # the pause is over: tidy up
        _FLOOD_UNTIL.pop(sender_id, None)
    # BOUND THE GROWTH. Without this the dictionaries keep an entry for everyone
    # who ever wrote and are never cleared — unlike _SEEN_UNKNOWN, which resets
    # at 500. A daemon that lives for months leaks slowly. We drop those whose
    # window is empty and who are not currently paused.
    if len(_FLOOD_TIMES) > 500:
        for k in [k for k, v in _FLOOD_TIMES.items()
                  if (not v or now_t - max(v) > C.FLOOD_T)
                  and _FLOOD_UNTIL.get(k, 0.0) <= now_t]:
            _FLOOD_TIMES.pop(k, None)
            _FLOOD_UNTIL.pop(k, None)
    times = [x for x in _FLOOD_TIMES.get(sender_id, ()) if now_t - x < C.FLOOD_T]
    times.append(now_t)
    _FLOOD_TIMES[sender_id] = times
    if len(times) > C.FLOOD_N:
        _FLOOD_UNTIL[sender_id] = now_t + C.FLOOD_K * 60
        _FLOOD_TIMES[sender_id] = []
        who = name or str(sender_id)
        if not C.DRY_RUN:
            call("sendMessage", chat_id=chat_id,
                 text=f"{C.REPLY_PREFIX} " + T("flood.muted", who=who, minutes=C.FLOOD_K))
        print(f"[{now()}] FLOOD: {sender_id} in {chat_id} muted for {C.FLOOD_K} min")
        return True
    return False




# ── EXTERNAL HANDLERS ──────────────────────────────────────────────────────
# The extension point. The bridge carries no feature of its operator's own; an
# installation-specific command is an external program named in settings.json.
# The contract is deliberately the smallest thing that works, so a handler can
# be written in any language:
#
#   in  (stdin)  one JSON object: what was said, by whom, where.
#   out (stdout) one JSON object: {"text": "...", "files": ["/abs/path", ...]}
#   exit 0 = fine. Anything else, or unparsable output, is reported as a
#   failure to the person who typed the command — never swallowed.
#
# Nothing is trusted from the far side: the text is capped, the file list is
# capped, each path must be an existing regular file, and the whole run is
# killed on a timeout. A handler that hangs must not take the bridge with it.
HANDLER_TEXT_MAX = 3800          # Telegram hard limit is 4096; leave room
HANDLER_FILES_MAX = 10


def handler_payload(h: dict[str, Any], chat_id: int, msg: dict[str, Any],
                    m: "re.Match[str]", text: str) -> dict[str, Any]:
    """Everything the handler is told. Kept flat and boring on purpose."""
    frm = msg.get("from") or {}
    named = {k: v for k, v in (m.groupdict() or {}).items() if v is not None}
    return {
        "command": h["command"],
        "text": text,
        "arg": (named.get("arg") or "").strip(),
        "groups": [g for g in (m.groups() or ()) if g is not None],
        "named": named,
        "chat_id": chat_id,
        "chat_type": (msg.get("chat") or {}).get("type"),
        "message_id": msg.get("message_id"),
        "from": {"id": frm.get("id"),
                 "name": frm.get("username") or frm.get("first_name") or ""},
        "bridge": {"root": str(C.ROOT), "bot_name": C.BOT_NAME},
    }


def handler_job(h: dict[str, Any], chat_id: int, msg: dict[str, Any],
                m: "re.Match[str]", text: str) -> None:
    """Run one declared external handler and deliver what it gives back."""
    name = h["command"]
    try:
        r = subprocess.run(h["run"], input=json.dumps(handler_payload(h, chat_id, msg, m, text),
                                                     ensure_ascii=False),
                           capture_output=True, text=True, timeout=h["timeout"])
    except subprocess.TimeoutExpired:
        call("sendMessage", chat_id=chat_id,
             text=T("handler.timeout", command=name, seconds=int(h["timeout"])))
        print(f"[{now()}] handler {name}: timeout after {h['timeout']}s")
        return
    except OSError as e:                      # not installed, not executable
        call("sendMessage", chat_id=chat_id,
             text=T("handler.cannot_run", command=name, error=str(e)))
        return

    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip()[-300:]
        call("sendMessage", chat_id=chat_id,
             text=T("handler.failed", command=name, code=r.returncode, tail=tail))
        print(f"[{now()}] handler {name}: exit {r.returncode}")
        return

    out = (r.stdout or "").strip()
    try:
        # A handler may print progress before its answer; the ANSWER is the last
        # JSON object. Taking the whole stream would make any stray line fatal.
        data = json.loads(out) if out.startswith("{") else json.loads(out.splitlines()[-1])
        if not isinstance(data, dict):
            raise ValueError("top level is not an object")
    except (ValueError, IndexError) as e:
        call("sendMessage", chat_id=chat_id,
             text=T("handler.bad_output", command=name, error=str(e), tail=out[-200:]))
        print(f"[{now()}] handler {name}: unparsable output")
        return

    txt = str(data.get("text") or "")
    if len(txt) > HANDLER_TEXT_MAX:
        txt = txt[:HANDLER_TEXT_MAX] + T("handler.truncated")
    files = [Path(str(f)).expanduser() for f in (data.get("files") or [])][:HANDLER_FILES_MAX]

    if txt:
        call("sendMessage", chat_id=chat_id, text=txt)
    for f in files:
        if f.is_file():
            send_file(chat_id, f, caption=str(data.get("caption") or "")[:1024])
        else:
            call("sendMessage", chat_id=chat_id, text=T("handler.no_such_file", path=str(f)))
    if not txt and not files:
        call("sendMessage", chat_id=chat_id, text=T("handler.said_nothing", command=name))


def handler_for(text: str, chat_id: int, chat: dict[str, Any]):
    """The declared handler this message is for, or (None, None).

    WHERE IS CHECKED HERE, not inside the job: a handler that may not run in
    this chat must not even learn that the message existed.
    """
    for h in C.HANDLERS:
        m = h["re"].match(text or "")
        if not m:
            continue
        if h["where"] == "principal_private" and not (
                chat.get("type") == "private"
                and chat_id == C.policy(chat_id).get("principal")):
            continue
        return h, m
    return None, None


# ── REQUEST HOOKS ──────────────────────────────────────────────────────────
# The second extension point (settings.json -> on_request). A handler answers a
# command; a request hook is only TOLD that a request has appeared in
# requests/. It never speaks in the chat and the bridge never waits on it.
#
# WHY A WATCH OVER THE FOLDER AND NOT A CALL AT EACH WRITE. Requests are written
# from eight places — a message, a reaction, a verdict, a service notice, a
# letter from the watched folder and more. A hook called from each of them
# would miss the ninth, written tomorrow: the same reason queue_watch.py reads a
# request's chat from its file and never from its name. So one thread lists
# requests/ once a second and tells the hooks about every name it has not seen,
# whoever wrote it.
#
#   in  (stdin)  {"event": "new_requests" | "bridge_started",
#                 "requests": [{"name", "chat_id", "file"}], "bridge": {...}}
#   out          ignored. A non-zero exit or a timeout is printed, never
#                retried. The request itself stays in requests/, so a failed
#                hook loses the ring, never the request.
#
# THE FIRST PASS RINGS ONCE, WITH NO NAMES. A consumer that was waiting while
# the bridge was down must look at the queue itself: the bridge cannot know
# what that consumer missed, and listing everything already there would ring
# for requests dealt with long ago.
REQUEST_HOOK_TICK = 1.0


def _request_chat_id(f: Path):
    """A request's chat_id from its file; None when unreadable or absent."""
    try:
        return json.loads(f.read_text(encoding="utf-8")).get("chat_id")
    except (ValueError, OSError, AttributeError):
        return None


def run_request_hook(h: dict[str, Any], payload: dict[str, Any]) -> None:
    """Run one hook. Whatever happens to it is printed; nothing is raised."""
    who = Path(h["run"][0]).name
    try:
        r = subprocess.run(h["run"], input=json.dumps(payload, ensure_ascii=False),
                           capture_output=True, text=True, timeout=h["timeout"])
    except subprocess.TimeoutExpired:
        print(f"[{now()}] request hook {who}: timeout after {h['timeout']}s")
        return
    except OSError as e:                      # not installed, not executable
        print(f"[{now()}] request hook {who}: cannot run: {e}")
        return
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip()[-300:]
        print(f"[{now()}] request hook {who}: exit {r.returncode} {tail}")


def request_hooks_tick(seen: "set[str] | None") -> "set[str]":
    """One pass over requests/: tell every hook what is new since `seen`.

    Returns the names present now. A name that leaves and comes back is new
    again — queue_watch.py forgets names the same way, so both sides agree on
    what "new" means. Split from the loop so a stand can drive it pass by pass.
    """
    names = {p.stem: p for p in C.REQUESTS.glob("*.json")}
    if seen is None:
        event, fresh = "bridge_started", []
    else:
        event, fresh = "new_requests", sorted(set(names) - seen)
    if seen is None or fresh:
        payload = {
            "event": event,
            "requests": [{"name": n, "chat_id": _request_chat_id(names[n]),
                          "file": str(names[n])} for n in fresh],
            "bridge": {"root": str(C.ROOT), "bot_name": C.BOT_NAME},
        }
        for h in C.REQUEST_HOOKS:
            run_request_hook(h, payload)
    return set(names)


def request_hooks_loop() -> None:
    seen = None
    while True:
        try:
            seen = request_hooks_tick(seen)
        except Exception as e:
            print(f"[{now()}] request hooks failed: {type(e).__name__}: {e}")
        time.sleep(REQUEST_HOOK_TICK)


def handle(update: dict[str, Any], whoami: bool) -> None:
    msg = update.get("message") or update.get("channel_post")
    if not msg:
        return
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    text = msg.get("text") or msg.get("caption") or ""

    if whoami:
        print(f"  chat_id={chat_id}  type={chat.get('type')}  "
              f"title={chat.get('title') or chat.get('username') or chat.get('first_name')}")
        return

    # THE FILTER SITS BEFORE THE WRITE: a chat that is not allowed never
    # reaches the disk at all, not even the log.
    #
    # One exception, and it is deliberately narrow: the chat's ID, TYPE and
    # TITLE are printed to the console log — never the message, never the
    # sender. Without it, adding a new group is a dead end: the filter hides
    # the very number needed to allow the chat, and the operator is left
    # writing into a void wondering why nothing answers. The identifier of a
    # room is not its contents.
    if not C.allowed(chat_id):
        if chat_id not in _SEEN_UNKNOWN:
            if len(_SEEN_UNKNOWN) > 500:
                _SEEN_UNKNOWN.clear()      # a set that only grows is a leak
            _SEEN_UNKNOWN.add(chat_id)
            title = chat.get("title") or chat.get("first_name") or "?"
            print(f"[{now()}] message from a chat that is NOT allowed: "
                  f"chat_id={chat_id} type={chat.get('type')} "
                  f"title={title} — add it to chats.json to let it in")
            # AND A TRACE ON DISK, not only in the log: otherwise a refusal is
            # indistinguishable from the message never existing. See
            # C.NEEDS_WHITELIST.
            try:
                C.NEEDS_WHITELIST.mkdir(parents=True, exist_ok=True)
                (C.NEEDS_WHITELIST / f"{chat_id}.json").write_text(
                    json.dumps({
                        "chat_id": chat_id,
                        "type": chat.get("type"),
                        "title": title,
                        "first_seen": now(),
                        "first_text": (msg.get("text") or msg.get("caption") or "")[:400],
                        "from": (msg.get("from") or {}).get("first_name"),
                        "why": "chat is not in chats.json — its messages are DISCARDED",
                        "how_to_admit": "add this chat_id to chats.json and restart the bridge",
                    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            except Exception as e:                       # the disk must not kill the bridge
                print(f"[{now()}] could not write needs_whitelist: {e}")
        return

    # Once per chat: say that this chat is logged — before the first line of
    # it is stored, not after.
    announce(chat_id)

    frm = msg.get("from", {})
    rec = {
        "at": now(),
        "chat_id": chat_id,
        "chat": chat.get("title") or chat.get("username") or chat.get("first_name"),
        "message_id": msg.get("message_id"),
        "from": frm.get("username") or frm.get("first_name"),
        "from_id": frm.get("id"),
        "text": text,
    }

    # ANTI-FLOOD, and it does NOT spare the principal: a compromised account is
    # exactly where a flood would come from, so an exception here would be the
    # hole. Past the limit the message is logged but NOT acted on (no download,
    # no request).
    if flood_muted(frm.get("id"), chat_id,
                   frm.get("username") or frm.get("first_name") or ""):
        log_line(rec)
        return

    # A voice note has no text at all: before this, none of the matching below
    # could ever fire and the message vanished without a trace the sender
    # could see. Transcription happens off this thread — it takes seconds and
    # the polling loop must not wait for it.
    media = msg.get("voice") or msg.get("video_note") or msg.get("audio")
    if media and not text:
        threading.Thread(target=_guarded, args=(voice_job, chat_id, msg, rec, media),
                         daemon=True).start()
        return

    # AN ATTACHMENT WITHOUT A CAPTION ARRIVED AS AN EMPTY REQUEST — and that has
    # already cost one lost image: on 2026-08-21 a screenshot from a third party
    # landed in the inbox as emptiness and was closed as "nothing to answer". The
    # bridge read only text and caption; everything else did not exist for it.
    att = attachments_of(msg)
    if att:
        threading.Thread(target=_guarded, args=(file_job, chat_id, msg, rec, att, text),
                         daemon=True).start()
        return

    # EXTERNAL HANDLERS COME BEFORE accept: a declared command is a call to a
    # program, not a message to the assistant, and it creates no request. It is
    # logged like everything else — a command is an event too.
    h, hm = handler_for(text or "", chat_id, chat)
    if h:
        log_line({**rec, "handler": h["command"], "arg": (text or "")[:200]})
        threading.Thread(target=_guarded, args=(handler_job, h, chat_id, msg, hm, text or ""),
                         daemon=True).start()
        return

    accept(chat_id, msg, rec, text, frm)


def handle_reaction(mr: dict[str, Any]) -> None:
    """The principal's reaction to one of the assistant's messages.

    MEASURED, not assumed: the Bot API documentation says a bot must be an
    administrator of the chat to receive message_reaction, and whether that
    extends to private chats is unclear. It was tested — in a private chat
    reactions arrive with no admin rights. In a GROUP this is untested.

    This is the mechanism behind the consent gate: a proposal is acted on not
    because it arrived, but because the principal marked it. Absence of a mark
    is refusal, never consent.
    """
    chat_id = (mr.get("chat") or {}).get("id")
    if not C.allowed(chat_id):
        return
    emoji = [e.get("emoji") for e in mr.get("new_reaction", []) if e.get("type") == "emoji"]
    user = mr.get("user") or {}
    uid = user.get("id")
    # REACTIONS GO THROUGH THE ANTI-FLOOD TOO. It stood only on the path of
    # messages, while a reaction appends a line to reactions.jsonl and to
    # bridge.out — neither of them rotated. 20 000 reactions from an outsider
    # went through in 0.9 s (audit, 2026-08-25): about 13 MiB a day, and a full
    # disk killed the bridge through a corrupted offset. An approver's mark
    # matters, but not enough to be accepted without counting.
    if uid is not None and uid not in C.policy(chat_id)["approvers"] \
            and flood_muted(uid, chat_id, user.get("first_name") or ""):
        return
    rec = {"at": now(), "chat_id": chat_id, "message_id": mr.get("message_id"),
           "emoji": emoji, "user_id": uid, "name": user.get("first_name"),
           "approver": uid in C.policy(chat_id)["approvers"]}
    # ROTATION. The file grew without limit, and _seen() reads it WHOLE on every
    # check — so it also slowed the bridge down as it grew.
    _rx = C.ROOT.joinpath("reactions.jsonl")
    try:
        if _rx.exists() and _rx.stat().st_size > 8 * 1024 ** 2:
            _rx.replace(C.ROOT / "reactions.jsonl.1")
            print(f"[{now()}] the reaction log was rotated (8 MB)")
    except OSError as e:
        print(f"[{now()}] the reaction log was NOT rotated: {type(e).__name__}: {e}")
    with _rx.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    who = "PRINCIPAL" if rec["approver"] else f"outsider ({uid})"
    print(f"[{now()}] reaction {emoji} on {mr.get('message_id')} by {who}")

    # THE BRIDGE'S OWN REACTIONS ARE NOT EVENTS. Without this the bridge would
    # answer its own acknowledgement with another acknowledgement, forever.
    if uid == _ME[0]:
        return

    mid = mr.get("message_id")
    if (C.PROPOSALS / f"{chat_id}-{mid}.json").exists() or \
            (C.DECIDED / f"{chat_id}-{mid}.json").exists():
        decide(chat_id, mid, emoji, rec["approver"], uid)
        return

    # A REACTION IS AN ACT, NOT NOISE. An earlier version marked it seen and
    # stopped there, reasoning that it carried no instruction. That threw away
    # meaning: 👍 on a claim is agreement, 👎 is dissent, and a reaction chosen
    # instead of words is still a choice. The bridge marks it seen at once and
    # wakes the assistant, which then decides how — or whether — to answer.
    #
    # Deciding NOT to answer is part of the job. A mark that closes an exchange
    # should not reopen it: answering a 👍 with a paragraph is how a light
    # signal turns back into a conversation nobody can end.
    if rec["approver"] and emoji:
        ack(chat_id, mid)
        C.REQUESTS.joinpath(f"reaction-{chat_id}-{mid}.json").write_text(
            json.dumps({"at": now(), "chat_id": chat_id, "message_id": mid,
                        "from": user.get("first_name"), "from_id": uid,
                        "from_principal": True, "reaction": emoji,
                        "on_my_message": what_i_said(chat_id, mid),
                        "text": f"reaction {' '.join(emoji)}",
                        "ask": T("reaction.ask", emoji=" ".join(emoji)),
                        "topic": C.policy(chat_id).get("topic"),
                        "language": C.policy(chat_id).get("language"),
                        "context": tail(chat_id, 4)}, ensure_ascii=False, indent=2),
            encoding="utf-8")


def what_i_said(chat_id: int, message_id: int) -> str:
    """The text of the assistant's own message that was reacted to.

    Without it a reaction is a thumb pointing at nothing: the assistant would
    know that something was approved of, but not what.
    """
    for f in C.SENT.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("sent_message_id") == message_id and d.get("chat_id") == chat_id:
            return (d.get("text") or "")[:600]
    return ""


def _close(pf: Path, prop: dict[str, Any], verdict: str,
           uid: int | None = None, emoji: list[str] | None = None) -> None:
    """Record the verdict and take it out of pending — decided only once.

    THE DECISION ARTIFACT CARRIES WHO DECIDED. The gate's whole claim is that
    a mark transfers responsibility to an identifiable human; an authorization
    record that does not name that human does not support the claim it is made
    of. It was reconstructible from the reaction log, which is not the same
    thing: the record consumed downstream must be self-contained.

    `uid` is None for an expiry — nobody decided, the proposal lapsed — and
    that is recorded as such rather than left blank.

    DECIDED ONLY ONCE, UNDER THE LOCK. Two paths race to close one proposal —
    a mark (decide, main thread) and expiry (sweep_proposals, pump). Whoever
    takes _STATE_LOCK first decides; the loser sees the decision already
    recorded (or pf already gone) and returns. So a grant minted by APPROVED
    is never overwritten by a late EXPIRED, nor the reverse — no mixed state
    where the consent log says EXPIRED yet a grant exists.
    """
    with _STATE_LOCK:
        # The sign of "already decided" is the presence of DECIDED/pf.name. It
        # is written FIRST among the final steps of _close_locked (before the pf
        # unlink), and both closers are serialised on _STATE_LOCK, so the second
        # one always finds it in place. Also checking pf.exists() is unnecessary
        # and harmful: a unit test calls _close with a synthetic pf that has no
        # file on disk, and that is legitimate.
        if (C.DECIDED / pf.name).exists():
            return
        _close_locked(pf, prop, verdict, uid, emoji)


def _close_locked(pf: Path, prop: dict[str, Any], verdict: str,
                  uid: int | None = None, emoji: list[str] | None = None) -> None:
    """Implementation of _close; always called holding _STATE_LOCK."""
    prop["verdict"] = verdict
    prop["decided_at"] = now()
    prop["decided_by_user_id"] = uid
    prop["decision_reaction"] = emoji
    prop["decision_event_at"] = now()
    prop["proposal_message_id"] = prop.get("message_id")
    prop["proposal_chat_id"] = prop.get("chat_id")
    # A STANDING RULE IS BORN HERE AND NOWHERE ELSE. A proposal may carry a
    # rule; it enters the book only together with the numeric id of whoever set
    # the mark, the mark itself and the proposal's number. The assistant
    # PROPOSES a rule and never writes one — the same prohibition stated for
    # warrants: the constrained party does not manufacture the object that
    # constrains it.
    # A BATCH. One mark — one DELIVERY into ONE room, with every file in it
    # named by its digest. This is not "a to-do list under a single tick": five
    # files of one delivery are one matter with five parts, and five different
    # matters still may not be joined this way.
    if verdict == "APPROVED" and prop.get("batch") and uid:
        try:
            gs = C.grants()
            n = len(gs)
            for i, item in enumerate(prop["batch"]["files"], 1):
                gs.append({"id": f"G{n + i:03d}",
                           "chat_id": prop["batch"]["chat_id"],
                           "name": item["name"], "sha256": item["sha256"],
                           "bytes": item.get("bytes"),
                           "added_at": now(), "added_by_user_id": uid,
                           "decision_reaction": emoji,
                           "proposal_message_id": prop.get("message_id"),
                           "used_at": None})
            _atomic_write(C.GRANTS, json.dumps(gs, ensure_ascii=False, indent=1))
            print(f"[{now()}] BATCH ALLOWED: {len(prop['batch']['files'])} "
                  f"files -> {prop['batch']['chat_id']} (mark by {uid})")
        except Exception as e:
            print(f"[{now()}] the batch was NOT recorded: {type(e).__name__}: {e}")

    if verdict == "APPROVED" and prop.get("rule") and uid:
        try:
            rules = C.file_rules()
            rule = dict(prop["rule"])
            rule.update({"id": f"R{len(rules) + 1:03d}",
                         "added_at": now(), "added_by_user_id": uid,
                         "decision_reaction": emoji,
                         "proposal_message_id": prop.get("message_id")})
            rules.append(rule)
            _atomic_write(C.RULES, json.dumps(rules, ensure_ascii=False, indent=1))
            where = ", ".join(str(d.get("dir")) for d in (rule.get("dirs") or [])) \
                or ", ".join(rule.get("paths") or []) or rule.get("dir") or "?"
            rooms = rule.get("chats") or [rule.get("chat_id")]
            print(f"[{now()}] RULE ADDED {rule['id']} "
                  f"«{rule.get('project') or '—'}»: {where} -> {rooms} "
                  f"(mark by {uid})")
        except Exception as e:
            print(f"[{now()}] the rule was NOT recorded: {type(e).__name__}: {e}")

    # THE DECISION RECORD is written atomically and FIRST among the final
    # steps: its presence is what _close's idempotence checks, so it must land
    # whole before pf disappears. os.replace leaves no half file.
    _atomic_write(C.DECIDED / pf.name, json.dumps(prop, ensure_ascii=False))
    pf.unlink(missing_ok=True)
    # Wake the assistant by the same path an ordinary message wakes it.
    C.REQUESTS.joinpath(f"verdict-{pf.stem}.json").write_text(
        json.dumps({"at": now(), "chat_id": prop["chat_id"],
                    "message_id": prop["message_id"], "from": "GATE",
                    # The APPROVER's numeric id, not the chat's. The chat id
                    # named a room; only this names a person.
                    "from_id": uid,
                    "decided_by_user_id": uid,
                    "decision_reaction": emoji,
                    "decision_event_at": prop["decision_event_at"],
                    "proposal_message_id": prop.get("proposal_message_id"),
                    "proposal_chat_id": prop.get("proposal_chat_id"),
                    "text": f"{verdict}: {prop['one_line']}",
                    "ask": f"{verdict}: {prop['one_line']}",
                    "action": prop.get("action"), "verdict": verdict,
                    "target_chat": prop.get("target_chat"),
                    "context": []}, ensure_ascii=False), encoding="utf-8")


def decide(chat_id: int, message_id: int | None, emoji: list[str],
           approver: bool, uid: int | None) -> None:
    """A mark on a pending proposal is an order. Nothing else is."""
    pf = C.PROPOSALS / f"{chat_id}-{message_id}.json"
    if not pf.exists():
        return                       # a reaction to an ordinary message, not the gate
    prop = json.loads(pf.read_text(encoding="utf-8"))
    if not approver:
        # Not silently: an outsider marking the gate is an event, not noise.
        print(f"[{now()}] OUTSIDER marked proposal {pf.stem} (uid {uid}) — not an order")
        return
    if datetime.now(timezone.utc) > datetime.fromisoformat(prop["expires"]):
        _close(pf, prop, "EXPIRED")
        C.OUTBOX.joinpath(f"stale-{pf.stem}.json").write_text(
            json.dumps({"chat_id": chat_id, "reply_to": message_id,
                        "text": "that proposal has expired — the mark does not "
                                "count. If it is still wanted, I will hang it "
                                "again."},
                       ensure_ascii=False), encoding="utf-8")
        return
    approve = bool(set(emoji) & C.APPROVE_EMOJI)
    reject = bool(set(emoji) & C.REJECT_EMOJI)

    # AN AMBIGUOUS VERDICT IS NEVER PERMISSION.
    #
    # The first version read "APPROVED if any approve emoji, else REFUSED if
    # any reject emoji". A reaction set containing BOTH therefore resolved to
    # APPROVED, because the approve branch was tested first. For a consent
    # gate that is a fail-open: the one direction an unclear signal must never
    # take is the permissive one.
    #
    # Telegram permits more than one reaction on a message, so the set really
    # can contain both. The proposal stays pending, nothing is executed, and
    # the principal is told — an ambiguity that vanished silently would be
    # indistinguishable from never having marked at all.
    if approve and reject:
        print(f"[{now()}] AMBIGUOUS mark on {pf.stem}: {emoji} — refusing to "
              f"read this as permission; proposal stays pending")
        C.OUTBOX.joinpath(f"ambiguous-{pf.stem}.json").write_text(
            json.dumps({"chat_id": chat_id, "reply_to": message_id,
                        "text": "your reaction carries both an approval and a "
                                "refusal, so I am not treating it as either. "
                                "The proposal is still pending — clear the marks "
                                "and leave exactly one."},
                       ensure_ascii=False), encoding="utf-8")
        return

    verdict = "APPROVED" if approve else "REFUSED" if reject else None
    if verdict is None:
        return                       # not a verdict: the proposal stays pending
    # THE BRIDGE PLACES THE MARK, NOT THE ASSISTANT — waiting for the assistant
    # to wake would make "seen" arrive ten seconds late and stop meaning seen.
    #
    # But it places it AFTER the verdict is written, never before. "Mark
    # accepted" must mean the verdict is recorded; a mark that goes up first
    # would confirm receipt of something that a failed write then loses.
    #
    # (An earlier revision of this comment said "before", left behind when the
    # order was corrected and the code moved on without it. A comment that
    # teaches the inverse of the code is worse than no comment: the next reader
    # trusts it, and the reader after that restores the bug to match. Found by
    # Arkadiy Miteiko's source review of v0.2.)
    _close(pf, prop, verdict, uid=uid, emoji=emoji)
    print(f"[{now()}] mark accepted: {verdict} by {uid} — "
          f"{ack(chat_id, message_id)}")



def _seen(chat_id: int, message_id: int) -> bool:
    """Did the PRINCIPAL react to this exact message? Any emoji counts.

    To place a reaction you must have opened the message, so a reaction — 👍
    or anything else — proves it was seen. That is the whole ack signal an
    escalating reminder waits for.

    THE REACTOR MUST BE AN APPROVER, not just anyone. In a group the reminder
    hangs in, an outsider — or another AI — could put any emoji on the bot's
    message and silently retire an escalation the principal never saw. So we
    require `approver`, which handle_reaction already stamps on every record
    (uid in approvers). This also excludes the bridge's OWN marks: it is not
    an approver, so its 👀 never counts as "the principal saw it".
    """
    log = C.ROOT / "reactions.jsonl"
    if message_id is None or not log.exists():
        return False
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("chat_id") == chat_id and rec.get("message_id") == message_id \
                and rec.get("emoji") and rec.get("approver"):
            return True
    return False


def control_question() -> str | None:
    """On every SELFCHECK_EVERY-th message from the principal, return the text
    of a control question (present); otherwise None. Counts via a counter file.
    Fully guarded: any misfire -> None, and the delivery never suffers."""
    # THE SWITCH IS EXPLICIT, NOT A CONSEQUENCE OF DIVISION. SELFCHECK_EVERY = 0
    # means "do not ask"; without this line, n % 0 below would raise
    # ZeroDivisionError, the blanket except would swallow it, and the check would
    # die IN SILENCE while writing a log line on every message. Exactly the
    # failure the comment twenty lines below warns about.
    # AN EMPTY COMMAND MEANS "THERE IS NO SUCH INSTRUMENT", not "run nothing".
    # The path to the checker lives in an installation's settings; a stranger
    # does not have one.
    if not getattr(C, "SELFCHECK_PRESENT", None):
        return None
    if getattr(C, "SELFCHECK_EVERY", 0) <= 0:
        return None
    try:
        n = 0
        if C.SELFCHECK_COUNT.exists():
            n = int(C.SELFCHECK_COUNT.read_text().strip() or "0")
        n += 1
        C.SELFCHECK_COUNT.write_text(str(n))
        if n % C.SELFCHECK_EVERY != 0:
            return None
        r = subprocess.run(C.SELFCHECK_PRESENT, capture_output=True,
                           text=True, timeout=8)
        out = (r.stdout or "").strip()
        # THE CHECK HAS NO RIGHT TO DIE IN SILENCE. A non-zero exit code raises
        # no exception: an empty stdout came back as None, and to the operator
        # that is indistinguishable from "the fifth message has not come round
        # yet". One corrupted line in state.json (a file outside git) switched
        # the check off FOR EVER with no sign at all. Found by an audit on
        # 2026-08-25 — inside the very instrument that exists to catch me
        # confident and wrong.
        if r.returncode != 0 or not out:
            err = (r.stderr or "").strip().splitlines()[-1:] or ["empty answer"]
            print(f"[{now()}] SELFCHECK DID NOT ANSWER (exit {r.returncode}): {err[0][:160]}")
            return (f"{getattr(C, 'REPLY_PREFIX', '')} "
                    + T("selfcheck.silent", code=r.returncode, error=err[0][:200]))
        return out
    except Exception as e:
        print(f"[{now()}] selfcheck skipped: {type(e).__name__}: {e}")
        return None


def due_reminders() -> None:
    """Send whatever has come due.

    The schedule lives in the BRIDGE, not in the assistant, and that is the
    point: a reminder that hangs on the assistant waking up dies with its
    session — while a person was counting on it. The bridge survives a closed
    window and a reboot.

    Parsing human time ("in an hour", "tomorrow at nine") is the assistant's
    job; it writes an exact UTC stamp here. The bridge only waits and sends.

    ESCALATION. A reminder with "ack": true does not retire after one send.
    A sent reminder that was never seen is a reminder that failed — from the
    outside "delivered" and "missed" look the same. So the bridge resends it
    every "every_min" minutes UNTIL the principal reacts to it (👍 = "I saw
    it"), and only then falls silent. A safety cap ("max_tries") stops it from
    nagging forever if no one ever answers — and it says so out loud rather
    than vanishing.
    """
    now_ts = datetime.now(timezone.utc)

    def retire(f: Path, why: str, resp: dict | None = None) -> None:
        """Retire, and leave the receipt IN the file.

        A retired reminder used to prove nothing on its own: the id Telegram
        returned was thrown away, so `sent_reminders/` recorded only that this
        code had decided to move the file. Reading it back later, the delivery
        could be inferred from the code path and nowhere else — and a record
        whose only witness is the code that wrote it is the shape of evidence
        this whole protocol exists to stop. The id goes in before the rename."""
        try:
            if resp is not None:
                r = json.loads(f.read_text(encoding="utf-8"))
                r["sent_message_id"] = resp.get("result", {}).get("message_id")
                r["sent_at"] = now_ts.isoformat(timespec="seconds")
                r["retired"] = why
                f.write_text(json.dumps(r, ensure_ascii=False), encoding="utf-8")
        except Exception as e:                  # a receipt must never lose the
            print(f"[{now()}] receipt not stamped on {f.name}: {e}")  # message
        f.rename(C.SENT_REMINDERS / f.name)
        print(f"[{now()}] reminder retired ({why}): {f.name}")

    for f in sorted(C.REMINDERS.glob("*.json")):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
            when = datetime.fromisoformat(r["at"])
        except Exception as e:
            print(f"[{now()}] malformed reminder {f.name}: {e}")
            continue
        # text/chat_id ARE CHECKED HERE rather than met as a KeyError below. The
        # try used to cover only loads+at; a reminder with `at` but without
        # text/chat_id raised KeyError outside it → the exception escaped
        # due_reminders, and EVERY reminder after the broken one in sorted()
        # went unsent — on that pass and on every pass after. One broken file
        # silenced the whole queue.
        if not r.get("text") or r.get("chat_id") is None:
            print(f"[{now()}] malformed reminder {f.name}: no text/chat_id")
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        if when > now_ts:
            continue
        if not C.allowed(r.get("chat_id")):
            print(f"[{now()}] REFUSED: reminder {f.name} targets a chat not allowed")
            continue

        ack = bool(r.get("ack"))
        # already delivered once and now acknowledged? fall silent.
        if ack and r.get("last_msg_id") and _seen(r["chat_id"], r["last_msg_id"]):
            print(f"[{now()}] reminder acknowledged 👍 -> {r['chat_id']}: {r['text'][:40]}")
            retire(f, "acknowledged")
            continue

        tries = int(r.get("tries", 0))
        max_tries = int(r.get("max_tries", 24))   # 24 × 5 min ≈ 2 hours
        if ack and tries >= max_tries:
            give_up = (f"{C.REPLY_PREFIX} "
                       + T("reminder.gave_up", tries=tries, text=r["text"]))
            if not C.DRY_RUN:
                call("sendMessage", chat_id=r["chat_id"], text=give_up)
            print(f"[{now()}] reminder CAPPED unacked -> {r['chat_id']}: {r['text'][:40]}")
            retire(f, "capped-unacked")
            continue

        again = "  " + T("reminder.again") if tries else ""
        text = f"{C.REPLY_PREFIX} reminder: {r['text']}{again}"
        resp = None if C.DRY_RUN else call("sendMessage", chat_id=r["chat_id"], text=text)
        if C.DRY_RUN or (resp and resp.get("ok")):
            if ack:
                r["tries"] = tries + 1
                if resp:
                    r["last_msg_id"] = resp.get("result", {}).get("message_id")
                every = int(r.get("every_min", 5))
                r["at"] = (now_ts + timedelta(minutes=every)).isoformat()
                f.write_text(json.dumps(r, ensure_ascii=False), encoding="utf-8")
                print(f"[{now()}] reminder sent (try {r['tries']}, awaiting 👍) "
                      f"-> {r['chat_id']}: {r['text'][:40]}")
            else:
                retire(f, "sent once", resp or {})
                print(f"[{now()}] reminder sent -> {r['chat_id']}: {r['text'][:50]}")


_EYE_CACHE: dict = {}                          # {chat_id: (ts, [message_id, ...])}


def open_eye_backlog(chat_id: int) -> list:
    """The message_ids of this chat that carry 👀 (a request was made) and are NOT
    closed through answers.

    The operator's design, 2026-08-23: the list of open eyes is attached to EVERY
    request to me (👀 = not handled; they navigate by it). This catches eyes that
    moved to served, which pending_eyes — scanning only requests/ — cannot see and
    of which 115 had piled up in one session. Counted from FILES (not from state,
    so the two cannot drift apart), with a 10 s cache so as not to scan on every
    message. `closed` comes from sent/+outbox/ (my answers with answers), `got`
    from requests/+served/ (the requests that received a 👀).
    """
    cached = _EYE_CACHE.get(chat_id)
    if cached and time.time() - cached[0] < 10:
        return cached[1]
    got, closed = set(), set()
    name_re = re.compile(rf"^(\d+)-{chat_id}\.json$")
    # A 👀 on YOUR message is the request <mid>-<chat>.json. BUT the 👀 the bridge
    # puts on MY message in reply to the principal's reaction is filed as
    # reaction-<chat>-<mid>.json (mid at the END) — the same open eye, but by name
    # it did not match <mid>-<chat>, so it was invisible to the list and hung for
    # ever (a bug found by the operator on 2026-08-24). We count it too, keyed by
    # mid.
    rx_re = re.compile(rf"^reaction-{chat_id}-(\d+)\.json$")
    for base in (C.REQUESTS, C.SERVED):
        for f in base.glob(f"*-{chat_id}.json"):
            m = name_re.match(f.name)
            if m:
                got.add(int(m.group(1)))
        for f in base.glob(f"reaction-{chat_id}-*.json"):
            m = rx_re.match(f.name)
            if m:
                got.add(int(m.group(1)))
    ans_re = re.compile(rf"^(\d+)-{chat_id}$")
    ansrx_re = re.compile(rf"^reaction-{chat_id}-(\d+)$")
    for base in (C.SENT, C.OUTBOX):
        for f in base.glob("*.json"):
            try:
                item = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            for a in (item.get("answers") or []):
                mm = ans_re.match(str(a)) or ansrx_re.match(str(a))
                if mm:
                    closed.add(int(mm.group(1)))
    ids = sorted(got - closed)
    _EYE_CACHE[chat_id] = (time.time(), ids)
    return ids


def pending_eyes() -> None:
    """Show the ASSISTANT the list of OPEN EYES — what is still not done.

    The operator's design, 2026-08-23: the 👀 is the only indicator of "not
    answered", and it must not be put out automatically (the signal would go out
    while the matter would not). So the bridge does NOT put it out; it merely
    holds the list of what is hanging under the assistant's nose, reliably, as a
    separate ping, like the control questions — so that it does not rest on
    memory. Each eye is closed only by a REAL answer (the answers field: it
    changes the mark and moves the request to served in one go).
    """
    open_ = []
    for f in sorted(C.REQUESTS.glob("*.json")):
        if f.name.startswith(("reaction-", "verdict-", "needsfile-", "control-", "emoji-notice-",
                              "pending-eyes-")):
            continue
        if time.time() - f.stat().st_mtime < C.EYES_AFTER_MIN * 60:
            continue                            # still fresh: give it a chance
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        open_.append((f.stem, (r.get("text") or r.get("ask") or "")
                      .replace("\n", " ")[:40]))
    existing = sorted(C.REQUESTS.glob("pending-eyes-*.json"))
    if not open_:
        for e in existing:                      # nothing hanging: drop the old list
            e.rename(C.SERVED / e.name)
        return
    key = ",".join(i for i, _ in open_)
    for e in existing:                          # the same set is already shown: leave it
        try:
            if json.loads(e.read_text(encoding="utf-8")).get("eyes_key") == key:
                return
        except Exception:
            pass
    for e in existing:                          # the set changed: replace it
        e.unlink(missing_ok=True)
    lines = "\n".join(f"    {i}  {t}" for i, t in open_)
    stem = f"pending-eyes-{int(time.time())}"
    C.REQUESTS.joinpath(f"{stem}.json").write_text(json.dumps({
        "request_id": stem, "chat_id": None, "from_principal": False,
        "selfcheck": True, "eyes_key": key,
        "text": T("eyes.open", count=len(open_), lines=lines)},
        ensure_ascii=False), encoding="utf-8")
    print(f"[{now()}] open eyes shown to the assistant: {key}")


_VERSION = re.compile(r"[_\-. ]?v\d+(?:\.\d+)*(?=\.[^.]+$|$)", re.I)


def explain_gone(gone: list, current: list) -> tuple:
    """WHY A FILE LEFT, where the folder itself says so (a correspondent's suggestion, 2026-10-04: six files
    reported GONE had in fact been replaced by v0.2 and moved to _Archive). Two checks, both on the CURRENT
    listing, nothing guessed:
      superseded — the same folder now holds a file whose name differs only by a version token
                   (LEGION_X.md -> LEGION_X_v0.2.md, plan_v1.pdf -> plan_v2.pdf);
      archived   — a file of the same name now lies under a folder called *archive*.
    Everything else stays GONE with the old cautious wording: the watch still cannot tell who removed it.
    -> (superseded [(old, new)], archived [(old, where)], gone [old])"""
    cur = set(current)
    sup, arc, rest = [], [], []
    for f in gone:
        d, name = (f.rsplit("/", 1) if "/" in f else ("", f))
        base = _VERSION.sub("", name).lower()
        newer = sorted(c for c in cur if (c.rsplit("/", 1)[0] if "/" in c else "") == d
                       and _VERSION.sub("", c.rsplit("/", 1)[-1]).lower() == base and c != f)
        moved = sorted(c for c in cur if c.rsplit("/", 1)[-1] == name
                       and any("archive" in part.lower() for part in c.split("/")[:-1]))
        if newer:
            sup.append((f, newer[0]))
        elif moved:
            arc.append((f, moved[0]))
        else:
            rest.append(f)
    return sup, arc, rest


def mail_watch() -> None:
    """A watch over a shared folder — IT LIVES IN THE BRIDGE, not in the
    assistant's session.

    The watch used to be started by the assistant's own monitor and had to be set
    up again every session. On 2026-08-24 the cost of that was measured: the
    watch process was ALIVE (left over from a previous session) while its events
    no longer reached the current one — from outside, "stalled" and "deaf" look
    the same. The bridge is a systemd service and outlives sessions; the
    guarantee hangs here and no longer depends on anyone remembering to start it.

    Three things, once a minute:
      1) mirror both sides into the mirror folder from settings (rsync WITHOUT
         --delete: a deletion in the shared folder does not reach the mirror);
      2) a new letter on the incoming side -> put a call into requests/, that is,
         call the assistant through THE SAME channel as Telegram questions;
      3) a disappearance from the outgoing side = the other side took it — also
         an event.

    What has been shown is remembered in MAILWATCH_STATE, so the same thing is
    not announced every minute. The FIRST run silently remembers everything
    already lying there: a watch must not begin work by shouting about letters
    dealt with a week ago.
    """
    if not (C.MAILWATCH_IN and C.MAILWATCH_OUT and C.MAILWATCH_MIRROR):
        return                    # not configured in settings.json: stay silent
    if not C.MAILWATCH_IN.exists():
        return
    def _listing(d: Path) -> list:
        if not d.exists():
            return []
        return sorted(str(p.relative_to(d)) for p in d.rglob("*") if p.is_file())

    def _signatures(d: Path) -> dict:
        """relative path -> [size, mtime_ns] of every file on the incoming side."""
        out = {}
        if d.exists():
            for p in d.rglob("*"):
                try:
                    if p.is_file():
                        st = p.stat()
                        out[str(p.relative_to(d))] = [st.st_size, st.st_mtime_ns]
                except OSError:
                    pass
        return out

    def _root_listing() -> dict:
        """relative path -> [size, mtime_ns] for every file in the shared folder
        that lies OUTSIDE its two sides; hidden names are skipped at any depth.
        The two sides are pruned, not filtered: they are not walked twice."""
        out = {}
        root = C.MAILWATCH_ROOT
        if not root or not root.exists():
            return out
        sides = {s.resolve() for s in (C.MAILWATCH_IN, C.MAILWATCH_OUT) if s}
        for dirpath, dirnames, filenames in os.walk(root):
            d = Path(dirpath)
            dirnames[:] = [n for n in dirnames if not n.startswith(".")
                           and (d / n).resolve() not in sides]
            for n in filenames:
                if n.startswith("."):
                    continue
                f = d / n
                try:
                    st = f.stat()
                    out[str(f.relative_to(root))] = [st.st_size, st.st_mtime_ns]
                except OSError:
                    pass
        return out

    # 1) the mirror only adds, never deletes
    # The mirror keeps each watched folder under ITS OWN NAME. Two installations
    # name their folders differently, and hard-coding one operator's names put a
    # stranger's directory layout into a public package.
    for src, dst in ((C.MAILWATCH_IN, C.MAILWATCH_MIRROR / C.MAILWATCH_IN.name),
                     (C.MAILWATCH_OUT, C.MAILWATCH_MIRROR / C.MAILWATCH_OUT.name)):
        if src.exists():
            dst.mkdir(parents=True, exist_ok=True)
            try:
                subprocess.run(["rsync", "-a", f"{src}/", f"{dst}/"],
                               check=False, capture_output=True, timeout=120)
            except Exception as e:
                print(f"[{now()}] the mail mirror did not run: {type(e).__name__}: {e}")

    # 1c) THE ROOT GOES INTO THE MIRROR TOO, at the mirror's top level, the two
    # sides excluded (they are mirrored above under their own names). A mirror
    # that lies inside the root would copy itself into itself for ever — that is
    # refused aloud rather than attempted.
    if C.MAILWATCH_ROOT and C.MAILWATCH_ROOT.exists():
        r, m = C.MAILWATCH_ROOT.resolve(), C.MAILWATCH_MIRROR.resolve()
        if m == r or r in m.parents:
            print(f"[{now()}] the root is NOT mirrored: the mirror {m} lies inside it")
        else:
            ex = ["--exclude=.*"]
            for side in (C.MAILWATCH_IN, C.MAILWATCH_OUT):
                try:
                    ex.append(f"--exclude=/{side.resolve().relative_to(r)}/")
                except ValueError:
                    pass                    # that side lives elsewhere
            try:
                subprocess.run(["rsync", "-a", *ex, f"{r}/", f"{m}/"],
                               check=False, capture_output=True, timeout=120)
            except Exception as e:
                print(f"[{now()}] the root mirror did not run: {type(e).__name__}: {e}")

    # 1b) THE MIRROR'S HISTORY. rsync without --delete does not remove files, but
    # it does overwrite CHANGED ones — so "the mirror only adds" was a comfort
    # rather than the truth: today's overwrite it mirrored obediently. A commit on
    # every pass makes every past state reachable.
    #
    # The repository sits on the mirror and NOT in the cloud folder: that one
    # syncs .git file by file without a transaction, and the other side syncs it
    # too. A git failure must not bring the watch down — hence the broad except
    # and the silence in the ordinary case.
    try:
        if (C.MAILWATCH_MIRROR / ".git").is_dir():
            g = ["git", "-C", str(C.MAILWATCH_MIRROR)]
            subprocess.run(g + ["add", "-A"], check=False, capture_output=True, timeout=120)
            r = subprocess.run(g + ["diff", "--cached", "--quiet"],
                               check=False, capture_output=True, timeout=60)
            if r.returncode != 0:                  # there is something to record
                subprocess.run(g + ["commit", "-q", "-m",
                                    f"exchange: snapshot {now()}"],
                               check=False, capture_output=True, timeout=120)
    except Exception as e:
        print(f"[{now()}] the mirror history was not recorded: {type(e).__name__}: {e}")

    # 1a) WHAT HAS BEEN HANDED OVER IS READ-ONLY. Added 2026-09-08 by the
    # operator's word, after an edited package was copied OVER one already
    # delivered and the handed-over bytes vanished at once from the folder, from
    # the mirror and from the working copy.
    #
    # We take the write bit off FILES and leave directories writable — and that
    # is not a detail: a file disappearing from the outgoing folder is a tracked
    # event ("they took it OR we deleted it"), and locking the directory would
    # break that along with the cloud sync. A file, however, can no longer be
    # overwritten: a stray `cp` now refuses LOUDLY instead of quietly erasing the
    # evidence.
    #
    # Only the outgoing side: that is OURS. The other side writes into the
    # incoming one.
    # Only what is older than SETTLE: a file being written right now must not be
    # locked — a delivery must not trip over its own protection.
    SETTLE = 300.0
    if C.MAILWATCH_OUT.exists():
        for f in C.MAILWATCH_OUT.rglob("*"):
            try:
                if not f.is_file() or time.time() - f.stat().st_mtime < SETTLE:
                    continue
                m = f.stat().st_mode
                if m & 0o222:                      # still writable: lock it
                    f.chmod(m & ~0o222)
            except OSError:
                pass                               # someone else's permissions are not ours

    cur_in, cur_out = _listing(C.MAILWATCH_IN), _listing(C.MAILWATCH_OUT)
    sig_in = _signatures(C.MAILWATCH_IN)
    root_now = _root_listing()
    root_path = str(C.MAILWATCH_ROOT) if C.MAILWATCH_ROOT else None
    first_run = not C.MAILWATCH_STATE.exists()
    try:
        st = json.loads(C.MAILWATCH_STATE.read_text(encoding="utf-8")) if not first_run else {}
    except Exception:
        st, first_run = {}, True
    # THE STATE BELONGS TO ITS FOLDERS. Change a path in settings and the old
    # listing suddenly describes somewhere else: every file of the previous
    # folder reads as "gone", and the watch announces hundreds of disappearances
    # that never happened. Measured 2026-09-10 on the test bot — one message with
    # three hundred lines, which is exactly the noise that gets a watch switched
    # off. So the state records WHICH folders it was taken from, and a change of
    # path re-baselines in silence, like a first run, saying so once in the log.
    paths = {"in": str(C.MAILWATCH_IN), "out": str(C.MAILWATCH_OUT)}
    moved = not first_run and st.get("paths") not in (None, paths)
    if first_run or moved:
        C.MAILWATCH_STATE.write_text(json.dumps(
            {"in": cur_in, "out": cur_out, "paths": paths, "in_sig": sig_in,
         "root": root_now, "root_path": root_path},
            ensure_ascii=False), encoding="utf-8")
        why = "the watched folders changed" if moved else "started"
        print(f"[{now()}] the mail watch {why}: {len(cur_in)} letters already "
              f"there (silently)")
        return

    new_in = [f for f in cur_in if f not in set(st.get("in", []))]
    gone_out = [f for f in st.get("out", []) if f not in set(cur_out)]
    # A CHANGE UNDER THE SAME NAME IS A LETTER TOO. The listing compared names
    # only, so a document sent again under its old name read as nothing at all,
    # while what had been read before was no longer what lay there. The mark is
    # size and mtime. A state written before signatures existed has none: that
    # pass records them in silence rather than calling every file changed.
    old_sig = st.get("in_sig")
    edited_in = [] if not isinstance(old_sig, dict) else sorted(
        f for f, sg in sig_in.items() if f in old_sig and list(old_sig[f]) != list(sg))
    # THE ROOT HAS ITS OWN BASELINE. A state from before the root was watched
    # (or from another root) re-signs the root in silence and leaves the two
    # sides alone: adding a key must not cost the inbox its own events.
    root_prev = st.get("root") if st.get("root_path") == root_path else None
    if root_path and not isinstance(root_prev, dict):
        new_root, changed_root, gone_root = [], [], []
        print(f"[{now()}] the mail watch took the shared folder's root: "
              f"{len(root_now)} files already there (silently)")
    else:
        root_prev = root_prev or {}
        new_root = sorted(f for f in root_now if f not in root_prev)
        changed_root = sorted(f for f in root_now
                              if f in root_prev and list(root_prev[f]) != list(root_now[f]))
        gone_root = sorted(f for f in root_prev if f not in root_now)
    C.MAILWATCH_STATE.write_text(json.dumps(
        {"in": cur_in, "out": cur_out, "paths": paths, "in_sig": sig_in,
         "root": root_now, "root_path": root_path},
        ensure_ascii=False), encoding="utf-8")
    # PRIVATE FOLDERS leave the general call (see PRIVATE_FOLDERS in config).
    # A new or changed file under a folder's `watch` becomes its own chat-less
    # call — it falls to the private session, not to the mail zone.
    def _in(f: str, base: str) -> bool:
        return f == base or f.startswith(base + "/")
    for pf in C.PRIVATE_FOLDERS:
        w = pf["path"] + ("/" + pf["watch"] if pf["watch"] else "")
        hit_new = [f for f in new_root if _in(f, w)]
        hit_changed = [f for f in changed_root if _in(f, w)]
        if not (hit_new or hit_changed):
            continue
        chunks = [T("mail.private_label", folder=pf["path"])]
        if hit_new:
            chunks.append(T("mail.arrived", folder=w) + "\n"
                          + "\n".join(f"    {f}" for f in hit_new))
        if hit_changed:
            chunks.append(T("mail.edited", folder=w) + "\n"
                          + "\n".join(f"    {f}" for f in hit_changed))
        chunks.append(T("mail.data_not_orders"))
        stem = f"privatefolder-{time.time_ns() // 1_000_000}"
        while C.REQUESTS.joinpath(f"{stem}.json").exists():   # two in one millisecond
            time.sleep(0.002)
            stem = f"privatefolder-{time.time_ns() // 1_000_000}"
        C.REQUESTS.joinpath(f"{stem}.json").write_text(json.dumps({
            "request_id": stem, "chat_id": None, "from_principal": False,
            "selfcheck": False, "text": "\n\n".join(chunks)},
            ensure_ascii=False), encoding="utf-8")
        print(f"[{now()}] private folder {pf['path']}: {len(hit_new)} new, {len(hit_changed)} changed")
    if C.PRIVATE_FOLDERS:
        mine = lambda f: any(_in(f, pf["path"]) for pf in C.PRIVATE_FOLDERS)
        new_root = [f for f in new_root if not mine(f)]
        changed_root = [f for f in changed_root if not mine(f)]
        gone_root = [f for f in gone_root if not mine(f)]
    if not (new_in or gone_out or edited_in or new_root or changed_root or gone_root):
        return

    # THE PREVIOUS CALL STAYS UNTIL IT IS ANSWERED. It used to be moved to served/
    # the moment a newer letter arrived, "or mail notes pile up in the inbox" —
    # but the newer call lists only what is NEW, so an unanswered earlier letter
    # left the queue with nobody having read it. A watcher that wakes once per
    # call, and is away while it handles one, makes that gap routine. A pile of
    # unanswered mail is a fact to be seen, not noise to be hidden.

    parts = []
    if new_in:
        parts.append(T("mail.arrived", folder=C.MAILWATCH_IN.name) + "\n"
                     + "\n".join(f"    {f}" for f in new_in))
    if edited_in:
        parts.append(T("mail.edited", folder=C.MAILWATCH_IN.name) + "\n"
                     + "\n".join(f"    {f}" for f in edited_in))
    sup_r, arc_r, gone_root = explain_gone(gone_root, list(root_now))
    for keyed, files in (("mail.arrived", new_root), ("mail.edited", changed_root),
                         ("mail.gone", gone_root)):
        if files:
            parts.append(T(keyed, folder=C.MAILWATCH_ROOT.name) + "\n"
                         + "\n".join(f"    {f}" for f in files))
    sup_o, arc_o, gone_out = explain_gone(gone_out, cur_out)
    for sup, arc, folder in ((sup_r, arc_r, C.MAILWATCH_ROOT), (sup_o, arc_o, C.MAILWATCH_OUT)):
        if folder is None:
            continue
        if sup:
            parts.append(T("mail.superseded", folder=folder.name) + "\n"
                         + "\n".join(f"    {a}  ->  {b}" for a, b in sup))
        if arc:
            parts.append(T("mail.archived", folder=folder.name) + "\n"
                         + "\n".join(f"    {a}  ->  {b}" for a, b in arc))
    if gone_out:
        # NOT "THEY TOOK IT". The watch sees only a snapshot of the folder
        # before and after, and cannot tell "the counterparty took it" from "we
        # deleted it ourselves". While the wording was assertive, my own cleanup
        # of __pycache__ from a delivered package was reported as "the
        # correspondent took nine files" — that is, the instrument was
        # manufacturing false evidence about ANOTHER PERSON'S BEHAVIOUR. My own
        # trace is not their trace.
        parts.append(T("mail.gone", folder=C.MAILWATCH_OUT.name) + "\n"
                     + "\n".join(f"    {f}" for f in gone_out))
    parts.append(T("mail.data_not_orders"))

    # ── BINDING A FOLDER TO A ROOM ─────────────────────────────────────────
    # A correspondent, 2026-09-01: messages of ONE topic falling into the shared
    # room were breaking their working channel. Now a folder event is announced
    # IN ITS OWN room — and ONLY there: whatever matched no pattern goes into no
    # room at all. Silence is worth more than completeness here: the room was
    # created for separation, not for a second general stream.
    for room in C.FOLDER_ROOMS:
        pattern = room["match"]
        mine_in = [f for f in new_in if pattern in f]
        mine_gone = [f for f in gone_out if pattern in f]
        if not (mine_in or mine_gone):
            continue
        chunks = []
        if mine_in:
            chunks.append(T("mail.appeared", folder=C.MAILWATCH_IN.name) + "\n"
                         + "\n".join(f"    {f}" for f in mine_in))
        if mine_gone:
            # the same caution as above: my trace is not distinguishable from theirs
            chunks.append(T("mail.gone_yours", folder=C.MAILWATCH_OUT.name) + "\n"
                         + "\n".join(f"    {f}" for f in mine_gone))
        try:
            C.OUTBOX.joinpath(f"folder-{room['name']}-{time.time_ns()//1_000_000}.json"
                              ).write_text(json.dumps({
                "chat_id": room["chat_id"], "done_emoji": "👍",
                "text": T("mail.room_event", match=pattern) + "\n\n"
                        + "\n\n".join(chunks),
            }, ensure_ascii=False), encoding="utf-8")
            print(f"[{now()}] folder -> room {room['name']}: "
                  f"{len(mine_in)} appeared, {len(mine_gone)} gone")
        except Exception as e:
            print(f"[{now()}] the folder-to-room binding {room['name']} failed: "
                  f"{type(e).__name__}: {e}")
    # MILLISECONDS, not seconds: two events in the same second produced ONE
    # name, and the previous call was silently overwritten on its way to served
    # (caught by test_mail_watch).
    stem = f"mailwatch-{time.time_ns() // 1_000_000}"
    C.REQUESTS.joinpath(f"{stem}.json").write_text(json.dumps({
        "request_id": stem, "chat_id": None, "from_principal": False,
        "selfcheck": False, "text": C.MAILWATCH_LABEL + "\n" + "\n\n".join(parts)},
        ensure_ascii=False), encoding="utf-8")
    print(f"[{now()}] mail: {len(new_in)} new, {len(edited_in)} changed, {len(gone_out)} taken; "
          f"root: {len(new_root)} new, {len(changed_root)} changed, {len(gone_root)} gone")


# ── A WEBSITE'S CONTACT FORM ───────────────────────────────────────────────
CONTACT_TEXT_MAX = 3000      # characters of a message shown in the chat; the queue keeps all
CONTACT_PER_SCAN = 10        # filed per pass, oldest first; the rest on the next pass
CONTACT_SEEN_KEEP = 5000     # ids remembered; the server itself returns at most 500
CONTACT_TIMEOUT = 20.0       # seconds for one fetch
_CONTACT_COND = [None]       # the last condition said in the log


def _contact_say(cond: str, line: str) -> None:
    """Say a condition ONCE, when it changes. A server that is down for an hour
    must not write sixty identical lines: noise that hides a real breakage
    costs more than the breakage (the same pit as the nudge, above)."""
    if _CONTACT_COND[0] != cond:
        _CONTACT_COND[0] = cond
        print(f"[{now()}] contact watch: {line}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib carries every header — Authorization included — across a redirect,
    to whatever host the redirect names. A bearer token must reach exactly the
    URL the installation configured, so a redirect is an error, not a hop."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def contact_url_refusal(url: str) -> str | None:
    """None if the token may be sent to this URL; else why not. HTTPS only —
    plain http just to this machine (a local server, a stand)."""
    u = urllib.parse.urlsplit(url)
    if u.scheme == "https" and u.hostname:
        return None
    if u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"):
        return None
    return "the url is not https — the token would cross the network in clear; nothing sent"


def contact_fetch(url: str, token: str) -> list[dict]:
    """GET the site's inbox with the bearer token; the list of message dicts.
    Raises on anything that is not {"ok": true, "messages": [...]}."""
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json",
        "User-Agent": "LogicBridge-contact-watch"})
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(req, timeout=CONTACT_TIMEOUT) as r:
        data = json.loads(r.read(8 * 1024 * 1024).decode("utf-8"))
    if not isinstance(data, dict) or data.get("ok") is not True \
            or not isinstance(data.get("messages"), list):
        raise ValueError("the answer is not {ok: true, messages: [...]}")
    return [m for m in data["messages"] if isinstance(m, dict)]


def _contact_key(m: dict) -> str:
    """The message's id; for an entry with none, a digest of the entry itself —
    such an entry is still filed once, never skipped and never filed every
    minute."""
    i = m.get("id")
    if isinstance(i, (str, int)) and str(i).strip():
        return str(i).strip()
    return "h-" + hashlib.sha256(json.dumps(m, sort_keys=True, ensure_ascii=False)
                                 .encode("utf-8")).hexdigest()[:16]


def contact_watch() -> None:
    """A website's contact form — the messages are fetched by the BRIDGE.

    Why here: the operator's word, 2026-10-30 — "we must not miss a message and
    must read it", and it hangs on the bridge, which already runs as a systemd
    service and outlives sessions, rather than on one more process. The same
    reasoning as mail_watch: a watch inside the assistant's session dies with it.

    Each pass: GET the site's inbox with the bearer token (from token_file, read
    every pass so a new token needs no restart, never printed); for every message
    not yet in CONTACTWATCH_STATE, oldest first:
      (a) ONE call in requests/ (contact-<ms>, chat_id None) — the same channel
          as a Telegram question — marked as DATA FROM THE PUBLIC: anyone on the
          internet can type into the form, so its text is never the principal's
          word, whatever it claims;
      (b) ONE item in the outbox to chat_id, so a person sees it in Telegram;
      then, and only then, the id is recorded as seen. Write-then-mark: a crash
      between the two re-delivers the message rather than losing it.

    THE FIRST RUN IS NOT SILENT — unlike mail_watch, on purpose. The mail watch
    swallows what is already there because a shared folder is full of letters
    dealt with long ago, and shouting about them gets the watch switched off.
    The form's inbox holds nothing that was read anywhere else: the only reader
    of a message is this watch. A silent first run would mark as read exactly
    the messages written while the watch was not yet running — the very ones it
    exists to deliver. So on the first run every message present is new. The
    flood this could cause is bounded instead by CONTACT_PER_SCAN: the rest
    come on the next passes, oldest first, none skipped.

    Failures (no token, 401, network, a malformed answer) are said once per
    change of condition, mark nothing, and are retried on the next pass.
    """
    if not C.CONTACTWATCH_URL:
        return                    # not configured in settings.json: stay silent
    why = contact_url_refusal(C.CONTACTWATCH_URL)
    if why:
        _contact_say("bad-url", why)
        return
    token = ""
    if C.CONTACTWATCH_TOKEN_FILE:
        try:
            token = C.CONTACTWATCH_TOKEN_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
    if not token:
        _contact_say("no-token", "the token file is missing or empty "
                     "(contact_watch.token_file) — nothing fetched")
        return

    def scrub(s: str) -> str:
        return s.replace(token, "***")

    try:
        msgs = contact_fetch(C.CONTACTWATCH_URL, token)
    except urllib.error.HTTPError as e:
        hint = " — the token is refused" if e.code in (401, 403) else ""
        _contact_say(f"http-{e.code}", f"the server answered HTTP {e.code}{hint}; "
                     f"nothing marked, retrying every {int(C.CONTACTWATCH_SCAN)} s")
        return
    except Exception as e:
        _contact_say(f"error-{type(e).__name__}", scrub(
            f"the fetch failed ({type(e).__name__}: {e}); nothing marked, "
            f"retrying every {int(C.CONTACTWATCH_SCAN)} s"))
        return

    first_run = not C.CONTACTWATCH_STATE.exists()
    seen: list[str] = []
    if not first_run:
        try:
            seen = [str(x) for x in json.loads(
                C.CONTACTWATCH_STATE.read_text(encoding="utf-8")).get("seen", [])]
        except Exception as e:
            # A broken state re-delivers rather than loses: duplicates in the
            # chat are a nuisance, a missed message is the failure itself.
            print(f"[{now()}] contact watch: the state file did not parse ({e}) — "
                  f"treating every message on the server as new")
            seen = []
    known = set(seen)
    fresh = []
    for m in msgs:
        k = _contact_key(m)
        if k not in known:
            known.add(k)
            fresh.append((k, m))
    _contact_say("ok", f"reading the site's inbox: {len(msgs)} on the server, "
                 f"{len(fresh)} new{' (first run: all of them count)' if first_run else ''}")
    if first_run and not fresh:
        _atomic_write(C.CONTACTWATCH_STATE, json.dumps({"seen": []}))
    for k, m in fresh[:CONTACT_PER_SCAN]:
        try:
            stem = contact_deliver(k, m)
        except Exception as e:
            print(f"[{now()}] contact watch: filing {k} failed "
                  f"({type(e).__name__}: {scrub(str(e))}) — not marked, retried next pass")
            return
        seen.append(k)
        _atomic_write(C.CONTACTWATCH_STATE,
                      json.dumps({"seen": seen[-CONTACT_SEEN_KEEP:]}, ensure_ascii=False))
        print(f"[{now()}] contact watch: message {k} filed as {stem}")
    if len(fresh) > CONTACT_PER_SCAN:
        print(f"[{now()}] contact watch: {len(fresh) - CONTACT_PER_SCAN} more wait "
              f"for the next pass")


def contact_deliver(key: str, m: dict) -> str:
    """File one contact message: the call in requests/, then the chat notice.
    Returns the call's stem. Raises if either write fails — the caller then
    does NOT mark it seen."""
    def field(name: str, cap: int) -> str:
        v = m.get(name)
        return (str(v) if v is not None else "").strip()[:cap]

    name, email = field("name", 200) or "?", field("email", 300) or "?"
    when = field("time", 64) or "?"
    body = str(m.get("message") if m.get("message") is not None else "").strip()
    header = T("contact.header", name=name, email=email, time=when, id=key)
    stem = f"contact-{time.time_ns() // 1_000_000}"
    while C.REQUESTS.joinpath(f"{stem}.json").exists():   # two in one millisecond
        time.sleep(0.002)
        stem = f"contact-{time.time_ns() // 1_000_000}"
    warn = T("contact.public_data")
    # THE WARNING STANDS ON BOTH SIDES OF THE TEXT: a long message must not push
    # the only reminder of whose words these are out of the reader's view.
    _atomic_write(C.REQUESTS / f"{stem}.json", json.dumps({
        "request_id": stem, "chat_id": None, "from_principal": False,
        "selfcheck": False,
        "text": (T("contact.label") + "\n" + warn + "\n\n" + header + "\n\n"
                 + body + "\n\n" + warn)},
        ensure_ascii=False))
    shown = body
    if len(body) > CONTACT_TEXT_MAX:
        shown = body[:CONTACT_TEXT_MAX].rstrip() + "\n\n" + T(
            "contact.truncated", shown=CONTACT_TEXT_MAX, total=len(body), request=stem)
    if C.CONTACTWATCH_CHAT is None:
        print(f"[{now()}] contact watch: no contact_watch.chat_id — {stem} is in the "
              f"queue only, nobody is told in a chat")
        return stem
    if not C.allowed(C.CONTACTWATCH_CHAT):
        print(f"[{now()}] contact watch: chat {C.CONTACTWATCH_CHAT} is not on the allow "
              f"list — the notice will be refused (outbox/rejected/); {stem} is in the queue")
    # no_marker: a relayed notice, not the assistant's reply — it owes the
    # reader no action marker of its own.
    _atomic_write(C.OUTBOX / f"{stem}.json", json.dumps({
        "chat_id": C.CONTACTWATCH_CHAT, "no_marker": True,
        "text": T("contact.label") + "\n" + header + "\n\n" + shown},
        ensure_ascii=False))
    return stem


def contact_loop() -> None:
    """The contact watch on a thread of its own. A fetch may wait CONTACT_TIMEOUT
    seconds for a server that does not answer; on the pump's thread that wait
    would hold every reply in the outbox behind it. Never dies: a failure is
    logged and the next pass comes."""
    while True:
        try:
            contact_watch()
        except Exception as e:
            _contact_say(f"crash-{type(e).__name__}",
                         f"the pass crashed: {type(e).__name__}: {e}")
        time.sleep(C.CONTACTWATCH_SCAN)


def nudge_unanswered() -> None:
    """Tell the person their message was accepted but NOBODY PICKED IT UP.

    The 👀 mark means "stored, and it will be answered". That is a promise. If
    the assistant is not running there is nobody to keep it, and the person will
    not learn this: from outside, "being read" and "being forgotten" look the
    same.

    So the bridge, the one party here that is certainly alive, speaks for itself.
    ONCE per message — otherwise the reminder becomes a nuisance and gets
    switched off.
    """
    cutoff = time.time() - C.NUDGE_AFTER_MIN * 60
    for f in sorted(C.REQUESTS.glob("*.json")):
        if f.name.startswith(("verdict-", "needsfile-", "reaction-", "control-", "pending-eyes-", "mailwatch-",
                              "privatefolder-")):
            continue                       # these are my own notes, not their waiting
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if r.get("nudged") or f.stat().st_mtime > cutoff:
            continue
        chat_id, mid = r.get("chat_id"), r.get("message_id")
        if not C.allowed(chat_id):
            continue
        mins = int((time.time() - f.stat().st_mtime) / 60)
        text = f"{C.REPLY_PREFIX} " + T("nudge.nobody_took_it", minutes=mins)
        # RETRYING A PERMANENT ERROR FOR EVER — the same pit already described
        # above for the queue. Measured 2026-08-30: when Telegram no longer
        # serves the original message, a reply to it gets "message to be replied
        # not found". That is NOT a temporary failure, but `nudged` was never
        # set, so every pass tried again — the log filled with dozens of lines
        # and the operator concluded the bridge had died. Noise that masks a real
        # breakage costs more than the breakage.
        #
        # The order now: first as before, as a reply. If that fails for this
        # reason, send THE SAME THING unattached to any message: it has to be
        # said either way, and the attachment is decoration. And if even that
        # fails, mark it LOUDLY and stop hammering.
        res = {"ok": True} if C.DRY_RUN else call(
            "sendMessage", chat_id=chat_id, text=text, reply_to_message_id=mid)
        if not res.get("ok") and "replied" in str(res.get("description", "")):
            res = call("sendMessage", chat_id=chat_id, text=text)
            if res.get("ok"):
                print(f"[{now()}] NUDGE UNATTACHED: {f.stem} — Telegram no "
                      f"longer serves the original message, said without a reply")
        # WE COUNT ATTEMPTS RATHER THAN GUESS WHAT IS PERMANENT. Telegram
        # returns both temporary troubles (timeout, 429, 5xx) and permanent ones
        # (chat not found, bot blocked). Listing the permanent ones from memory
        # is the same guessing we do not allow ourselves elsewhere. So we simply
        # bound the number of attempts: the temporary has time to pass, the
        # permanent stops hammering.
        if not res.get("ok"):
            r["nudge_tries"] = int(r.get("nudge_tries", 0)) + 1
            f.write_text(json.dumps(r, ensure_ascii=False, indent=2),
                         encoding="utf-8")
            if r["nudge_tries"] >= NUDGE_TRIES:
                print(f"[{now()}] NUDGE FAILED {r['nudge_tries']} times, "
                      f"NOT TRYING AGAIN: {f.stem} — {res.get('description')}")
                res = {"ok": True, "_gave_up": True,
                       "description": res.get("description")}
            else:
                print(f"[{now()}] nudge failed ({r['nudge_tries']}/"
                      f"{NUDGE_TRIES}): {f.stem} — {res.get('description')}")
        if res.get("ok"):
            r["nudged"] = now()
            if res.get("_gave_up"):
                r["nudge_failed"] = str(res.get("description") or "permanent error")
            f.write_text(json.dumps(r, ensure_ascii=False, indent=2),
                         encoding="utf-8")
            print(f"[{now()}] NOBODY TO PICK IT UP: {f.stem}, {mins} min, said in chat")


NUDGE_TRIES = 3   # nudge attempts, then a loud refusal


def rotate_log() -> None:
    """The chat log does not grow for ever: past LOG_MAX_BYTES it moves into a
    single backup (.1) and starts again. Cheap, and it will not quietly fill the
    disk within a year."""
    try:
        if C.LOG.exists() and C.LOG.stat().st_size > C.LOG_MAX_BYTES:
            bak = C.LOG.with_suffix(C.LOG.suffix + ".1")
            if bak.exists():
                bak.unlink()
            C.LOG.rename(bak)
            print(f"[{now()}] log rotated: {C.LOG.name} -> {bak.name} "
                  f"(>{C.LOG_MAX_BYTES} bytes)")
    except OSError as e:
        print(f"[{now()}] rotate_log: {type(e).__name__}: {e}")


def sweep_old_files() -> None:
    """Throw away what nobody will ever look at again.

    Voice notes are the reason: a minute of audio is a hundred kilobytes, and
    nothing ever deleted them. A bridge that quietly fills a disk over a year
    is a bridge that stops one morning for a reason nobody connects to voice
    messages. Transcripts stay in the log; only the audio goes.
    """
    cutoff = time.time() - C.KEEP_DAYS * 86400
    for folder in (C.VOICE, C.SENT, C.SERVED):
        if not folder.exists():
            continue
        for f in folder.iterdir():
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass

    # SERVICE WAKE-UP REQUESTS IN requests/ — otherwise they accumulate without
    # end. reaction-/control-/verdict-/pending-eyes- live exactly once
    # (pending_eyes and nudge already skip them, so there are no false eyes) but
    # never leave — measured at about 20 a day on a live machine. We move them
    # into served/ by age. needsfile- is left alone: it is a file awaiting the
    # operator's consent.
    scut = time.time() - C.SERVICE_REQUEST_KEEP_HOURS * 3600
    if C.REQUESTS.exists():
        for f in C.REQUESTS.glob("*.json"):
            if not f.name.startswith(("reaction-", "control-", "emoji-notice-",
                                      "verdict-", "pending-eyes-")):
                continue
            try:
                if f.stat().st_mtime < scut:
                    f.rename(C.SERVED / f.name)
            except OSError:
                pass


def sweep_media(root: Path | None = None, budget: int | None = None,
                pending: set[str] | None = None) -> list[str]:
    """Attachments are cleared on OVERFLOW, not by age.

    The operator's word: a file sent six months ago may still be needed while
    forty of today's are not. Age does not know what matters; volume is at least
    honest.

    Three rules, and the second is the important one:

    1. A request's DIRECTORY is deleted whole. The attachments of one message are
       one thing; throwing half of them away leaves something incomprehensible.
    2. **A request's directory that has NOT been answered yet is never touched.**
       Otherwise the sweep eats exactly what is lying there waiting for me, and
       the inbox shows a link into emptiness.
    3. Every deletion is printed with its size. A silent sweep is
       indistinguishable from a loss, and a loss is later explained by anything
       at all.

    Returns the list of what was cleared, so the caller need not guess.
    """
    root = root or C.MEDIA
    budget = C.MEDIA_BUDGET_BYTES if budget is None else budget
    if not root.exists():
        return []
    items = []
    total = 0
    for d in sorted(root.iterdir()):
        if not d.is_dir():
            continue
        size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
        total += size
        items.append((d.stat().st_mtime, size, d))
    if total <= budget:
        return []

    if pending is None:
        pending = {p.stem for p in C.REQUESTS.glob("*.json")}
    items.sort(key=lambda x: x[0])            # oldest first
    removed: list[str] = []
    for _, size, d in items:
        if total <= budget:
            break
        if d.name in pending:
            continue                          # awaiting an answer: leave it
        shutil.rmtree(d, ignore_errors=True)
        total -= size
        removed.append(d.name)
        print(f"[{now()}] media sweep: cleared {d.name}, {size} bytes, "
              f"{total} of {budget} left")
    if total > budget:
        # Say it out loud rather than quietly accept it: the space has run out
        # and there is nothing to clear, because everything left is awaiting an
        # answer. That is about me, not about the disk.
        print(f"[{now()}] media sweep: still {total} > {budget}, "
              f"the rest awaits an answer — clear the inbox")
    return removed


def sweep_proposals() -> None:
    """Clear expired proposals. Silence is not consent — expiry means no."""
    nowt = datetime.now(timezone.utc)
    for pf in sorted(C.PROPOSALS.glob("*.json")):
        try:
            prop = json.loads(pf.read_text(encoding="utf-8"))
            if nowt <= datetime.fromisoformat(prop["expires"]):
                continue
        except Exception:
            continue
        _close(pf, prop, "EXPIRED")
        print(f"[{now()}] cleared expired proposal {pf.stem}")


LIMIT = 4000          # Telegram's own cap is 4096; leave room for the prefix


def split_for_telegram(text: str) -> list[str]:
    """One message, or several that read as one.

    Splits on blank lines first, then single lines, then hard characters.
    Anything else — refusing to send, or truncating — loses the reader either
    the message or the end of it, silently.
    """
    if len(text) <= LIMIT:
        return [text]
    out, cur = [], ""
    for para in text.split("\n\n"):
        if len(cur) + len(para) + 2 <= LIMIT:
            cur = f"{cur}\n\n{para}" if cur else para
            continue
        if cur:
            out.append(cur); cur = ""
        while len(para) > LIMIT:
            cut = para.rfind("\n", 0, LIMIT)
            if cut < LIMIT // 2:
                cut = LIMIT
            out.append(para[:cut]); para = para[cut:].lstrip("\n")
        cur = para
    if cur:
        out.append(cur)
    return out


def clear_inbox(item: dict[str, Any], mark_done: bool = False) -> None:
    """Bookkeeping after a send — and it must NEVER raise.

    It runs AFTER the message has already gone out. On 2026-10-08 an outbox
    item named its answers as integers ([8978, 8980]); rid.startswith() raised,
    pump() swallowed it, the file stayed in the outbox and was sent again every
    second — 46 duplicate copies in a group. Delivery had happened;
    only the bookkeeping failed, and a bookkeeping failure must cost a log line,
    not a resend. So: ids are coerced to str, and anything that still breaks
    is reported and swallowed HERE, where the caller goes on to move the file
    to sent/.
    """
    try:
        item = dict(item)
        item["answers"] = [str(a) for a in (item.get("answers") or [])]
        _clear_inbox(item, mark_done)
    except Exception as e:
        print(f"[{now()}] CLEAR_INBOX FAILED after delivery ({e!r}) — "
              f"answers {item.get('answers')} stay open; the message is NOT resent")
        traceback.print_exc()


def _clear_inbox(item: dict[str, Any], mark_done: bool = False) -> None:
    """Move every request this reply names out of the inbox.

    A request leaves requests/ only by being NAMED, whatever form the answer
    took — words or a mark. The inbox must agree with what actually happened,
    or it becomes another thing to remember rather than a thing to consult.

    AND THE EYES COME OFF. 👀 means "accepted, not yet done"; leaving it on a
    message that has just been answered makes the mark lie, and a mark that
    sometimes lies stops being read. Doing it here rather than by hand is the
    whole point: the rule was written and then broken one message later, which
    is what happens to every rule that depends on being remembered.
    """
    for rid in (item.get("answers") or []):
        req = C.REQUESTS / f"{rid}.json"
        # MARK FIRST, THEN MOVE. Renaming the request into served BEFORE the
        # 👍 was placed meant a failed ack left the inbox empty (nothing for
        # pending_eyes to surface) while 👀 still burned on the phone — done
        # in the record, not-done to the human. Placing the mark first keeps
        # the two in step; the move happens either way, because a named
        # request IS answered and must leave the inbox.
        if mark_done:
            try:
                # SPLIT FROM THE LEFT. A group's chat id is NEGATIVE, so the
                # request id reads "284--100987654321" — and splitting from the
                # right cut it at the id's own minus sign, giving message id
                # "284-", which is not a number. The failure was caught and
                # swallowed, so in groups the eyes simply never came off and
                # nothing said why.
                #
                # The message id is always a positive integer and always
                # first, so the first hyphen is the only safe boundary. A
                # "verdict-..." id carries no message and still fails int()
                # below (skipped, as it should). But "reaction-<chat>-<mid>"
                # DOES carry one — the 👀 the bridge put on MY message when the
                # principal reacted to it — so parse mid off the END (rsplit,
                # so a negative group chat in the middle stays intact) and close
                # that eye like any other (variant 1, curator 2026-08-24).
                if rid.startswith("reaction-"):
                    chat, mid = rid[len("reaction-"):].rsplit("-", 1)
                else:
                    mid, chat = rid.split("-", 1)
                done = item.get("done_emoji") or "👍"
                # AN INVALID done_emoji USED TO LEAVE 👀 IN PLACE. ack() refuses
                # an emoji Telegram does not accept and returns without touching
                # the reaction, so the assistant read the request as answered
                # while the eye stayed open on the phone — 26 piled up that way
                # in one session before this was found. Substitute the safe mark
                # so the eye ALWAYS closes, and tell the assistant in a FILE (it
                # never reads the stdout log where REACTION_INVALID is printed).
                if done not in C.VALID_REACTIONS:
                    note = C.REQUESTS / f"emoji-notice-{int(time.time()*1000)}.json"
                    note.write_text(json.dumps({
                        "request_id": note.stem, "chat_id": None,
                        "from_principal": False, "selfcheck": True,
                        "text": (f"INVALID done_emoji {done!r} on {rid}: Telegram "
                                 f"does not accept it, used 👍 instead. Take "
                                 f"done_emoji ONLY from config.VALID_REACTIONS "
                                 f"(👍 by default) — otherwise the eye does not "
                                 f"close on the phone.")},
                        ensure_ascii=False), encoding="utf-8")
                    print(f"[{now()}] done_emoji {done!r} invalid -> 👍; note {note.name}")
                    done = "👍"
                how = ack(int(chat), int(mid), done)
                # LOGGED, because an action nobody can see is an action nobody
                # can check. This one was placed correctly and left no trace,
                # so the only way to know it happened was to look at the phone.
                print(f"[{now()}] done {done} -> {chat}/{mid}: {how}")
            except (ValueError, KeyError):
                pass                  # ids like "verdict-..." carry no message
        if req.exists():
            req.rename(C.SERVED / req.name)


def outgoing_prefix(pol: dict[str, Any], item: dict[str, Any]) -> str:
    """Which signature this message carries.

    AN EMPTY CAPTION IS A CHOICE, NOT AN OMISSION. `or` would silently restore the
    name: "" is falsy in Python, so a chat configured to speak without a
    signature would keep signing. Testing for the KEY distinguishes "not
    configured" from "configured to nothing", and that distinction is the whole
    of the setting.

    Only the assistant's OWN speech can be unsigned, and only where the reader
    already knows who is speaking. The two outward signatures — words carried
    out of this chat, and the principal's words in translation — are chosen
    first and are not affected: a text that travels must say whose it is.
    """
    if item.get("no_marker"):          # meant to be copied out of this chat
        return pol.get("copy_prefix") or C.COPY_PREFIX
    if item.get("relay"):              # the principal's words, not mine
        return pol.get("relay_prefix") or C.RELAY_PREFIX
    return pol["reply_prefix"] if "reply_prefix" in pol else C.REPLY_PREFIX


def compose(prefix: str, text: str) -> str:
    """Signature and text, without the leading space an empty prefix would leave."""
    return f"{prefix} {text}" if prefix else text


def flush_outbox() -> None:
    """Drain the assistant's outbox: marks first, then replies.

    Two kinds of file, and the order matters. `*.react.json` is "taken up" and
    should land as early as possible. `*.json` is the reply itself, which
    arrives later anyway.
    """
    # TAKING A MARK BACK. The bridge places 👀 on anything that begins with the
    # name, because deciding whether a message is really an address takes
    # judgement and judgement is slow. So the mark means "recognised, queued",
    # and the assistant — once awake — removes it if the message was not for
    # it after all. Without this the icon would slowly become a lie: present
    # on messages nobody ever answered.
    #
    # Two stages, and that is the point: the bridge is fast and dumb, the
    # assistant is slow and can judge. Neither has to be both.
    for f in sorted(C.OUTBOX.glob("*.unreact.json")):
        try:
            item = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            f.unlink(missing_ok=True); continue
        if C.allowed(item.get("chat_id")) and not C.DRY_RUN:
            call("setMessageReaction", chat_id=item["chat_id"],
                 message_id=item["message_id"], reaction=[])
            print(f"[{now()}] mark withdrawn — not addressed to me: "
                  f"{item['chat_id']}/{item['message_id']}")
        f.unlink(missing_ok=True)

    for f in sorted(C.OUTBOX.glob("*.react.json")):
        try:
            item = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            f.unlink(missing_ok=True); continue
        if C.allowed(item.get("chat_id")):
            # An emoji chosen by the assistant REPLACES the bridge's automatic
            # 👀 — a bot may hold only one reaction per message. That is the
            # point rather than a limitation: the eyes mean "received and
            # stored", and once the assistant has actually read the thing, a
            # chosen mark says more, and says it instead of a paragraph.
            how = ack(item["chat_id"], item["message_id"], item.get("emoji"))
            print(f"[{now()}] mark {item.get('emoji') or C.ACK_EMOJI} -> "
                  f"{item['chat_id']}/{item['message_id']}: {how}")
            # A MARK IS AN ANSWER TOO. Only word-replies used to clear the
            # inbox, so a request answered with 👍 sat there looking unserved.
            # Two ways of answering and one way of recording it is how the
            # record and the truth drift apart.
            #
            # BUT ONLY IF THE MARK ACTUALLY LANDED. If ack failed — invalid
            # emoji, or the whole thing FAILED with no fallback message — then
            # nothing is visible to the human, and clearing the inbox anyway
            # would record "answered" over a message that shows no answer at
            # all. Leave it open and say why. ("message" fallback DID reach
            # them, so that still clears.)
            if how == "invalid-emoji" or how.startswith("FAILED"):
                print(f"[{now()}] THE MARK DID NOT LAND ({how}) — not closing the "
                      f"request, the eye stays: {item.get('answers')}")
            else:
                clear_inbox(item)
        f.unlink(missing_ok=True)

    # EDITING ONE OF THE ASSISTANT'S OWN MESSAGES. Telegram allows a bot to
    # edit only what the bot itself sent — a user's message is untouchable, so
    # "rewrite my text in place" is not available at any price.
    #
    # Useful anyway: a translation that needs another pass updates in place
    # instead of growing a thread of near-identical drafts.
    #
    # A PROPOSAL IS NEVER EDITABLE, and that is not a detail. If the text of a
    # proposal could change after it was hung, the principal would approve
    # version A and version B would be what gets acted on — the mark would
    # certify nothing. One mark belongs to one exact text; a changed text needs
    # a new proposal and a new mark.
    for f in sorted(C.OUTBOX.glob("*.edit.json")):
        try:
            item = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            f.unlink(missing_ok=True); continue
        chat_id, mid = item.get("chat_id"), item.get("message_id")
        stem = f"{chat_id}-{mid}.json"
        if not C.allowed(chat_id):
            print(f"[{now()}] REFUSED: edit {f.name} targets a chat not allowed")
            f.unlink(missing_ok=True); continue
        if (C.PROPOSALS / stem).exists() or (C.DECIDED / stem).exists():
            print(f"[{now()}] REFUSED: {stem} carries a proposal — hang a new one "
                  f"instead of editing the text a mark refers to")
            f.unlink(missing_ok=True); continue
        if not C.DRY_RUN:
            r = call("editMessageText", chat_id=chat_id, message_id=mid,
                     text=f"{C.REPLY_PREFIX} {item.get('text', '').strip()}")
            print(f"[{now()}] edited {chat_id}/{mid}: "
                  f"{'ok' if r.get('ok') else r.get('description')}")
        f.unlink(missing_ok=True)

    for f in sorted(C.OUTBOX.glob("*.json")):
        if (f.name.endswith(".react.json") or f.name.endswith(".unreact.json")
                or f.name.endswith(".edit.json")):
            continue
        try:
            item = json.loads(f.read_text(encoding="utf-8"))
        except Exception as e:
            # NEITHER SWALLOW IT IN SILENCE NOR STORM FOR EVER. Broken JSON used
            # to stay in the outbox and be re-read every second without end — the
            # answer neither delivered nor returned to the assistant as broken.
            # But the first misfire may be a half-written file (write_text is
            # truncate then write), so we quarantine only what has not healed
            # within a few seconds — the half-write window is microseconds, 5 s
            # is generous.
            try:
                stale = time.time() - f.stat().st_mtime > 5
            except OSError:
                stale = False
            if stale:
                (C.OUTBOX / "rejected").mkdir(exist_ok=True)
                f.rename(C.OUTBOX / "rejected" / f.name)
                print(f"[{now()}] OUTBOX REJECTED — broken JSON ({e}): "
                      f"{f.name} -> rejected/")
            else:
                print(f"[{now()}] malformed outbox file {f.name}: {e} "
                      f"(fresh — waiting, it may be a half-write)")
            continue
        chat_id, text = item.get("chat_id"), (item.get("text") or "").strip()
        if not C.allowed(chat_id):
            # A REAL refusal (chat not on the list) goes to rejected — otherwise
            # the file hangs and storms the log for ever. BUT only if the list
            # loaded AT ALL: with a broken chats.json allowed() is falsely False
            # for everyone, and a blind quarantine would pour the whole outbox
            # into rejected. An empty list = a broken or missing config = do not
            # quarantine, wait for the fix.
            if C._chats():
                (C.OUTBOX / "rejected").mkdir(exist_ok=True)
                item["_rejected"] = f"chat {chat_id} is not on the allow list"
                (C.OUTBOX / "rejected" / f.name).write_text(
                    json.dumps(item, ensure_ascii=False, indent=1),
                    encoding="utf-8")
                f.unlink(missing_ok=True)
                print(f"[{now()}] OUTBOX REJECTED — chat {chat_id} not allowed: "
                      f"{f.name} -> rejected/")
            else:
                print(f"[{now()}] REFUSED (chats.json empty/broken?): {f.name} "
                      f"-> {chat_id}; NOT quarantining, waiting for the config fix")
            continue
        # A LOUD REFUSAL FOR AN UNRECOGNISED SHAPE. An answer is {text} or
        # {file, text}. An item with neither (say "path" instead of "file",
        # "caption" instead of "text") used to fall into silence and the message
        # was lost unnoticed. Lost is worse than rejected: it goes to
        # outbox/rejected/ with a reason and a line in the log — not into
        # nowhere.
        if not text and not item.get("file"):
            (C.OUTBOX / "rejected").mkdir(exist_ok=True)
            item["_rejected"] = ("unrecognised shape: 'text' or 'file' is required "
                                 "(it is 'file', not 'path'; 'text', not 'caption'). "
                                 "keys: " + ",".join(sorted(item)))
            (C.OUTBOX / "rejected" / f.name).write_text(
                json.dumps(item, ensure_ascii=False, indent=1), encoding="utf-8")
            f.unlink(missing_ok=True)
            print(f"[{now()}] OUTBOX REJECTED — unrecognised shape "
                  f"(keys {sorted(item)}): {f.name} -> rejected/")
            continue
        # ANSWERS ARE REQUEST IDS, AS STRINGS — checked BEFORE the send. An id
        # is "<message_id>-<chat_id>", the stem of a requests/ file; a bare
        # number names no request and closes no eye. Rejected with a reason so
        # the writer learns, rather than sent and left half-recorded (the
        # 2026-10-08 resend loop began with answers [8978, 8980]).
        ans = item.get("answers")
        if ans is not None and (not isinstance(ans, list)
                                or not all(isinstance(a, str) and a for a in ans)):
            (C.OUTBOX / "rejected").mkdir(exist_ok=True)
            item["_rejected"] = ("'answers' must be a list of request-id strings "
                                 "like \"284--100987654321\" (the requests/ file "
                                 f"stem), got {ans!r}")
            (C.OUTBOX / "rejected" / f.name).write_text(
                json.dumps(item, ensure_ascii=False, indent=1), encoding="utf-8")
            f.unlink(missing_ok=True)
            print(f"[{now()}] OUTBOX REJECTED — bad answers {ans!r}: "
                  f"{f.name} -> rejected/")
            continue
        # A FILE IN THE QUEUE. The request was "send the file here into the
        # chat"; before v1.3.0 the bridge could only do text, and that was an
        # honest refusal rather than an oversight: it had ACCEPTED files since
        # v1.1.0 but did not give them back. Now both directions work.
        if item.get("file"):
            fp = Path(item["file"])
            # THE GATE ON A FILE. Sending a file is not sending a letter: it
            # leaves whole, it cannot be amended afterwards, and getting the room
            # wrong costs more. So everything a standing rule does not cover is
            # asked about.
            rule = rule_for(chat_id, fp)
            grant = None if rule else grant_for(chat_id, fp)
            if rule is None and grant is None:
                print(f"[{now()}] FILE NOT SENT: {fp.name} -> {chat_id} "
                      f"is covered by no rule — a proposal is needed")
                # OUT OF THE QUEUE, NOT RENAMED IN PLACE. The first version
                # left a refused file in the outbox under a new name — and the
                # next pass renamed it again, and again, growing the prefix and
                # trying to send it for ever. Exactly the pit already described
                # above for messages longer than 4096 characters; I walked into
                # it a second time, in the same file, on the same day.
                C.NEEDS_CONSENT.mkdir(exist_ok=True)
                dest = C.NEEDS_CONSENT / f.name
                f.rename(dest)
                # AND TELL ME, RATHER THAN PUT IT ASIDE IN SILENCE. The first
                # version simply moved the file away: no line in the inbox, no
                # way back. That made a dead end built for safety's sake — and a
                # dead end nobody knows about is indistinguishable from a loss.
                rid = f"needsfile-{dest.stem}"
                C.REQUESTS.joinpath(f"{rid}.json").write_text(json.dumps({
                    "at": now(), "chat_id": chat_id, "from": "GATE",
                    "from_id": None, "message_id": None,
                    "text": T("gate.file_waiting", path=fp),
                    "ask": T("gate.no_rule", path=fp, chat=chat_id,
                             command=f"./propose.py --batch {shlex.quote(str(fp))} "
                                     f"--to {chat_id} --why '<why>'"),
                    "needs_consent_file": str(dest), "path": str(fp),
                    "target_chat": chat_id, "context": []},
                    ensure_ascii=False), encoding="utf-8")
                continue
            r = send_file(chat_id, fp, item.get("text", "")[:1024],
                          as_photo=bool(item.get("as_photo")))
            if r.get("ok"):
                # THE LOG OF WHAT WENT OUT UNDER A RULE. A rule settles the
                # question IN ADVANCE, so the only check left is AFTERWARDS — and
                # it must exist, or a standing permission becomes a blind spot.
                # One line per send, with the rule's number.
                who = (rule or grant).get("id")
                kind = "rule" if rule else "grant"
                if grant:
                    spend_grant(who)
                with C.ROOT.joinpath("sent_by_rule.log").open(
                        "a", encoding="utf-8") as lg:
                    lg.write(f"{now()}\t{who}\t{chat_id}\t"
                             f"{fp}\t{fp.stat().st_size}\n")
                print(f"[{now()}] file sent under {kind} "
                      f"{who} -> {chat_id}: {fp.name}, "
                      f"{fp.stat().st_size} bytes")
                # A FILE IS ALSO AN ANSWER, AND THE EYE MUST GO OUT. The text
                # branch closes the named request through clear_inbox; the file
                # branch silently dropped the answers field — the file went out
                # while the request hung, the 👀 stayed lit, twenty minutes later
                # a false "nobody picked it up" nudge flew, and pending_eyes
                # poked at that request for ever. The same class of failure:
                # "did it (the file left) ≠ recorded it (the request is open)".
                clear_inbox(item, mark_done=True)
                item["sent_at"] = now()
                f.rename(C.SENT / f.name)
            else:
                print(f"[{now()}] file NOT sent: {r.get('description')}")
                f.rename(C.SENT / f"failed-{f.name}")
            continue

        if not text:
            f.unlink(); continue
        # "relay": these are the principal's words, not the assistant's.
        #
        # THE SIGNATURE FOLLOWS THE LANGUAGE OF THE ROOM. A Cyrillic name in
        # the middle of an English sentence trips the reader exactly where he
        # is working out whose words these are — and in a room whose subject is
        # attribution, that is the worst possible place to trip him. Each chat
        # may therefore carry its own pair of prefixes.
        pol = C.policy(chat_id)
        prefix = outgoing_prefix(pol, item)
        # "no_marker": a message meant to be COPIED ELSEWHERE — a translation,
        # a draft to forward — carries no action marker, because the marker
        # would travel with it into someone else's inbox. The exemption is
        # DECLARED in the file rather than inferred from the text: a silent
        # exemption is how a rule stops applying without anyone deciding that
        # it should.
        # The marker answers "is anything owed by the PRINCIPAL", so it belongs
        # in the principal's own chat and nowhere else. A greeting addressed to
        # a guest in a room does not owe him a marker, and stamping one there
        # would turn a discipline into a tic.
        pol_now = C.policy(chat_id)
        speaks_to_principal = chat_id == pol_now.get("principal")
        if speaks_to_principal and len(text) >= C.MARKER_MIN_CHARS and \
                not item.get("no_marker") and \
                not any(m in text.upper() for m in C.NEEDS_MARKER):
            print(f"[{now()}] NO ACTION MARKER on a {len(text)}-char reply — "
                  f"the reader has to work out for himself whether he is owed "
                  f"anything")
        body = compose(prefix, text)
        if C.DRY_RUN:
            print(f"[{now()}] DRY-RUN, not sent -> {chat_id}: {body[:80]}")
            f.rename(C.SENT / f.name); continue
        # TIMING THE SEND is not a luxury. Twice in one day "the assistant is
        # slow" turned out to be a stalled request, and both times the cause
        # was INFERRED rather than seen. Now a slow send leaves a trace, and
        # next time there will be a number here instead of a guess.
        # TELEGRAM REFUSES ANYTHING OVER 4096 CHARACTERS, and the refusal is
        # permanent: the first version left the file in the outbox, so it was
        # retried every second forever, filling the log and blocking whatever
        # queued behind it. A message that cannot be sent as one is split
        # rather than retried, on paragraph boundaries where possible so the
        # break falls where the reader would have paused anyway.
        chunks = split_for_telegram(body)
        if len(chunks) > 1:
            print(f"[{now()}] long message split into {len(chunks)} parts "
                  f"({len(body)} chars)")

        t0 = time.monotonic()
        for i, chunk in enumerate(chunks):
            r = call("sendMessage", chat_id=chat_id, text=chunk,
                     reply_to_message_id=item.get("reply_to") if i == 0 else None)
            if not r.get("ok"):
                break
            if i + 1 < len(chunks):
                time.sleep(0.4)
        spent = time.monotonic() - t0
        if spent > 3.0:
            print(f"[{now()}] SLOW SEND: {spent:.1f}s (threshold 3s)")
        if r.get("ok"):
            # REMEMBER THE NUMBER OF WHAT WE SENT. Without it a later edit has
            # nothing to aim at: the log records incoming messages, and the
            # assistant would be editing by guesswork.
            mid_sent = (r.get("result") or {}).get("message_id")
            item["sent_message_id"] = mid_sent
            item["sent_at"] = now()
            # ASKED BY VOICE, ANSWERED BY VOICE: say.py marks "speak" when the
            # reply answers a voice note. The voice follows the text, never
            # replaces it, and goes in its own thread.
            if item.get("speak") and C.TTS_RUN:
                threading.Thread(target=_guarded, args=(speak_job, chat_id, text),
                                 daemon=True).start()
            prop = item.get("proposal")
            if prop:
                # Binding the proposal to the MESSAGE ID is mandatory: the
                # mark arrives on a message, not on a file. Without the
                # binding there is nothing to attach the consent to, and
                # "approved in general" is not consent.
                mid = (r.get("result") or {}).get("message_id")
                if mid:
                    born = datetime.now(timezone.utc)
                    C.PROPOSALS.joinpath(f"{chat_id}-{mid}.json").write_text(
                        json.dumps({"chat_id": chat_id, "message_id": mid,
                                    "action": prop.get("action"),
                                    "one_line": prop.get("one_line") or text,
                                    "target_chat": prop.get("target_chat"),
                                    # THE FIELD WAS LOST HERE. A proposal was
                                    # written by an allow list of fields, and
                                    # "rule" was not in it: the rule reached the
                                    # message and died before reaching the
                                    # decision. The mark was set, the verdict was
                                    # APPROVED, and NOTHING reached the book — in
                                    # silence, because the writing branch simply
                                    # never fired. Found on the very first live
                                    # rule.
                                    "rule": prop.get("rule"),
                                    "batch": prop.get("batch"),
                                    "created": born.isoformat(timespec="seconds"),
                                    "expires": (born + timedelta(
                                        hours=C.PROPOSAL_TTL_HOURS)).isoformat(
                                        timespec="seconds")},
                                   ensure_ascii=False), encoding="utf-8")
                    print(f"[{now()}] proposal pending: {chat_id}-{mid}")
                else:
                    print(f"[{now()}] WARNING: proposal without message_id — no mark can reach it")
            # AN ANSWERED REQUEST LEAVES THE INBOX. Without this, requests/
            # only ever grows and there is no way to see what is still owed —
            # the assistant's own attention becomes the only record of what it
            # has replied to, and attention is exactly what fails when two
            # things arrive at once. It happened: two requests came together,
            # one was answered, the other silently dropped, and the sender had
            # to ask whether he had been heard.
            clear_inbox(item, mark_done=True)
            C.SENT.joinpath(f.name).write_text(
                json.dumps(item, ensure_ascii=False), encoding="utf-8")
            f.unlink(missing_ok=True)
            print(f"[{now()}] sent -> {chat_id} (msg {mid_sent})")
            # A short pause between sends. Telegram tolerates about one
            # message per second to the same chat; a queue of replies would
            # otherwise leave as a burst and earn a 429 for no gain — nobody
            # reads five messages in the same second anyway.
            time.sleep(0.4)
        else:
            # THE REPLY LINK IS DECORATION; THE DELIVERY IS THE POINT.
            # Measured 2026-08-30: one file, a reply to message 3489 in a group,
            # sat in the queue from 11:19 and produced ABOUT SEVEN THOUSAND "NOT
            # sent" lines — Telegram no longer serves that message, while the
            # queue tried again on every pass. The log was buried so deep that a
            # genuine breakage drowned in it and the operator concluded the
            # bridge had died. Noise that masks a breakage costs more than the
            # breakage.
            #
            # So: if it failed because of the link, send THE SAME THING without
            # it. If it failed outright, count the attempts and after
            # OUTBOX_TRIES move it to rejected/ with a reason. A number, not a
            # list of Telegram's "permanent" errors: listing those from memory is
            # the same guessing.
            desc = str(r.get("description") or "")
            if item.get("reply_to") and "replied" in desc:
                r = call("sendMessage", chat_id=chat_id, text=chunk,
                         disable_web_page_preview=True)
                if r.get("ok"):
                    print(f"[{now()}] SENT WITHOUT A REPLY LINK: {f.name} — "
                          f"Telegram no longer serves the original message")
                    item["_reply_dropped"] = desc
                    clear_inbox(item, mark_done=True)
                    C.SENT.joinpath(f.name).write_text(
                        json.dumps(item, ensure_ascii=False), encoding="utf-8")
                    f.unlink(missing_ok=True)
                    time.sleep(0.4)
                    continue
                desc = str(r.get("description") or desc)
            tries = int(item.get("_tries", 0)) + 1
            item["_tries"] = tries
            if tries >= OUTBOX_TRIES:
                (C.OUTBOX / "rejected").mkdir(exist_ok=True)
                item["_rejected"] = f"did not go out in {tries} attempts: {desc}"
                (C.OUTBOX / "rejected" / f.name).write_text(
                    json.dumps(item, ensure_ascii=False, indent=1),
                    encoding="utf-8")
                f.unlink(missing_ok=True)
                print(f"[{now()}] GAVE UP AFTER {tries} ATTEMPTS -> rejected/: "
                      f"{f.name} — {desc}")
            else:
                f.write_text(json.dumps(item, ensure_ascii=False),
                             encoding="utf-8")
                print(f"[{now()}] NOT sent ({tries}/{OUTBOX_TRIES}): {desc}")


OUTBOX_TRIES = 5   # send attempts, then rejected/ with a reason


def main() -> int:
    whoami = "--whoami" in sys.argv
    for d in (C.REQUESTS, C.OUTBOX, C.SENT, C.REMINDERS, C.SENT_REMINDERS,
              C.PROPOSALS, C.DECIDED, C.VOICE, C.SERVED, C.MEDIA,
              C.NEEDS_CONSENT):
        d.mkdir(exist_ok=True)
    if whoami:
        print("Write to the bot now (and in any group you want). Ctrl+C to exit.\n")
    else:
        print(f"Bridge running. DRY_RUN={C.DRY_RUN}, allowed chats: "
              f"{len(C.all_chats())}")
        if C.DRY_RUN:
            print("  DRY_RUN: nothing is sent and no reactions are placed.")
        me = call("getMe")
        _ME[0] = (me.get("result") or {}).get("id") or 0
        print(f"  bot id {_ME[0] or 'UNKNOWN — replies will not count as addressing'}")
        ready = whisper_ready()
        print(f"  voice: {'transcription available' if ready == 'ok' else 'NO transcription — ' + ready}"
              f"  [{C.WHISPER_PYTHON}]")
        if not C.all_chats():
            print("  WARNING: chats.json is empty or missing — everything "
                  "will be ignored. Run ./setup.py")

    # THE OUTBOX IS DRAINED BY A SEPARATE THREAD.
    #
    # flush_outbox() used to be called after getUpdates, which blocks on the
    # long poll for up to POLL_TIMEOUT seconds. So a reply could sit in the
    # queue for a minute, and it looked like the assistant was slow when it
    # was the bridge. Receiving and sending are independent tasks; tying them
    # to one loop was the mistake.
    nonlocal_tick = [0.0, 0.0, 0.0]
    if not whoami:
        def pump() -> None:
            while True:
                try:
                    flush_outbox()
                except Exception as e:
                    print(f"[{now()}] send failed: {type(e).__name__}: {e}")
                nonlocal_tick[0] += C.OUTBOX_SCAN
                nonlocal_tick[1] += C.OUTBOX_SCAN
                nonlocal_tick[2] += C.OUTBOX_SCAN
                if nonlocal_tick[2] >= C.MAILWATCH_SCAN:
                    nonlocal_tick[2] = 0.0
                    try:
                        mail_watch()
                    except Exception as e:
                        print(f"[{now()}] the mail watch crashed: {type(e).__name__}: {e}")
                if nonlocal_tick[0] >= C.REMINDER_SCAN:
                    nonlocal_tick[0] = 0.0
                    try:
                        due_reminders()
                    except Exception as e:
                        print(f"[{now()}] reminders failed: {type(e).__name__}: {e}")
                if nonlocal_tick[1] >= C.PROPOSAL_SCAN:
                    nonlocal_tick[1] = 0.0
                    try:
                        sweep_proposals()
                    except Exception as e:
                        print(f"[{now()}] expiry sweep failed: {type(e).__name__}: {e}")
                    # sweep_old_files WAS WRITTEN AND NEVER CALLED. Its
                    # docstring promised that voice would not pile up for ever;
                    # the promise held only because the bridge was young and had
                    # not lived thirty days yet. Found 2026-08-22 while building
                    # the attachment sweep — looking for one thing, finding its
                    # neighbour.
                    try:
                        nudge_unanswered()
                        pending_eyes()
                        rotate_log()
                        sweep_old_files()
                        sweep_media()
                    except Exception as e:
                        print(f"[{now()}] sweep failed: {type(e).__name__}: {e}")
                time.sleep(C.OUTBOX_SCAN)
        threading.Thread(target=pump, daemon=True).start()

    # THE TAMPER WATCH STANDS BEFORE THE FIRST NETWORK CALL AND BEFORE THE
    # OFFSET IS READ. The bridge serves the consent gate — that is, it decides
    # what counts as permission. Running as unknown code is worse for it than not
    # running. A warning will not do here: it is addressed to a reader who may
    # not be there. Hence a refusal, its own exit code and a durable record.
    if not whoami and not C.DRY_RUN:
        try:
            import drift
            ok, detail = drift.check()
            if not ok:
                with drift.REFUSALS.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(detail, ensure_ascii=False) + "\n")
                print(f"[{now()}] TAMPER REFUSAL: {detail.get('reason')} — "
                      f"not starting. Details in {drift.REFUSALS.name}; "
                      f"if the state is right, approve it: ./drift.py --approve")
                return drift.EXIT_DRIFT
            print(f"  no tampering: {detail['files']} files match")
        except Exception as e:
            # A broken watch is also a refusal. A watch that lets things
            # through when it is itself broken guards only in fair weather.
            print(f"[{now()}] THE TAMPER WATCH IS BROKEN: {type(e).__name__}: "
                  f"{e} — not starting")
            return 91

    # THE REQUEST HOOKS START AFTER THE TAMPER WATCH: a bridge that refuses to
    # run must not ring "started" to anyone waiting on it.
    if not whoami and C.REQUEST_HOOKS:
        threading.Thread(target=request_hooks_loop, daemon=True).start()
        print(f"  request hooks: {len(C.REQUEST_HOOKS)}")

    # THE CONTACT WATCH STARTS AFTER THE TAMPER WATCH TOO: its first act is a
    # network call carrying a token, and code that is refused must not make it.
    # Its own thread, not the pump's: see contact_loop.
    if not whoami and C.CONTACTWATCH_URL:
        threading.Thread(target=contact_loop, daemon=True).start()
        print(f"  contact watch: every {int(C.CONTACTWATCH_SCAN)} s")

    # AN EMPTY OR BROKEN offset IS NO REASON NOT TO START. It used to be written
    # non-atomically: an interruption (power, OOM, a full disk) between the
    # truncate and the write left zero bytes, and the start died on int('') — so
    # a service with Restart=always stayed down FOR EVER, until a human came.
    # Found by an audit on 2026-08-25. A broken offset now reads as 0: losing a
    # few old messages is not frightening, failing to start is.
    try:
        offset = int(C.OFFSET.read_text().strip()) if C.OFFSET.exists() else 0
    except (ValueError, OSError) as e:
        print(f"[{now()}] the offset is broken ({type(e).__name__}) — starting from zero")
        offset = 0
    while True:
        r = call("getUpdates", _timeout=C.POLL_TIMEOUT + 15, offset=offset,
                 timeout=C.POLL_TIMEOUT,
                 allowed_updates=["message", "channel_post", "message_reaction"])
        if not r.get("ok"):
            print(f"[{now()}] getUpdates: {r.get('description')}")
            time.sleep(5); continue
        for upd in r.get("result", []):
            offset = upd["update_id"] + 1
            if "message_reaction" in upd:
                try:
                    handle_reaction(upd["message_reaction"])
                except Exception as e:
                    print(f"[{now()}] reaction failed: {type(e).__name__}: {e}")
                continue
            try:
                handle(upd, whoami)
            except Exception as e:            # one bad message must not kill the bridge
                print(f"[{now()}] update {upd.get('update_id')} failed: "
                      f"{type(e).__name__}: {e}")
        _atomic_write(C.OFFSET, str(offset))   # tmp + replace, as for grants and rules
        time.sleep(0.2)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nstopped")
