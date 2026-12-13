#!/usr/bin/env python3
# Copyright 2026 Vitaly Reznik
# SPDX-License-Identifier: Apache-2.0
"""Stand: spoken replies — asked by voice, answered by voice.

1. speakable(): links, paths, code and markup are not read aloud; a markdown
   link keeps its words; a long text is cut at a sentence.
2. say.py marks "speak" on a reply that answers a voice note, not on one that
   answers text; --no-speak and --speak override; nothing is marked when
   tts_run is empty (no synthesis installed) or the reply is a file.
3. speak_job(): runs tts_run with the text on stdin and {out} replaced, sends
   the result through sendVoice, removes the file; a failing synthesis sends
   nothing and does not raise.
"""
import contextlib, io, json, pathlib, sys, tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import config as C            # noqa: E402

ok = fail = 0
def check(name, cond, why=""):
    global ok, fail
    if cond: ok += 1; print(f"  OK   {name}")
    else:    fail += 1; print(f"  FAIL {name}: {why}")

tmp = pathlib.Path(tempfile.mkdtemp(prefix="speak-"))
C.OUTBOX, C.SENT, C.REQUESTS, C.SERVED, C.VOICE = (tmp / d for d in
    ("outbox", "sent", "requests", "served", "voice"))
for d in (C.OUTBOX, C.SENT, C.REQUESTS, C.SERVED):
    d.mkdir()

import tg_bridge as B         # noqa: E402

# --- 1. what is read aloud --------------------------------------------------
s = B.speakable("See [the report](https://x.org/r) at `/srv/data/r.md` or "
                "https://x.org/a and ./out/file.txt. **Done**.\n```\ncode()\n```\nBye.")
check("a markdown link keeps its words", "the report" in s, s)
check("links are not read", "http" not in s and "x.org" not in s, s)
check("paths and inline code are not read", "/srv" not in s and "out/file" not in s, s)
check("code blocks are not read", "code()" not in s, s)
check("markup is not read", "*" not in s and "Done" in s, s)
long = "First sentence here. " * 200
cut = B.speakable(long, limit=100)
check("a long text is cut at a sentence", len(cut) <= 100 and cut.endswith("."), repr(cut[-20:]))

# --- 2. say.py marks the reply -----------------------------------------------
import say as S               # noqa: E402
(C.REQUESTS / "10-1.json").write_text(json.dumps({"text": "hi", "voice": "/v/10.ogg"}))
(C.REQUESTS / "11-1.json").write_text(json.dumps({"text": "hi"}))
body = tmp / "reply.txt"; body.write_text("an answer", encoding="utf-8")

def queued(name, *args, tts=("synth", "{out}")):
    C.TTS_RUN = list(tts)
    with contextlib.redirect_stdout(io.StringIO()):
        S.main([str(body), "--chat", "1", "--name", name, "--no-wait", *args])
    p = C.OUTBOX / f"{name}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

check("a reply to a voice note is marked speak", queued("a", "--answers", "10-1").get("speak") is True)
check("a reply to a text note is not", "speak" not in queued("b", "--answers", "11-1"))
check("--no-speak overrides", "speak" not in queued("c", "--answers", "10-1", "--no-speak"))
check("--speak forces it", queued("d", "--answers", "11-1", "--speak").get("speak") is True)
check("no tts_run, no mark", "speak" not in queued("e", "--answers", "10-1", tts=()))

# --- 3. speak_job ------------------------------------------------------------
sent = []
B.send_file = lambda chat, path, caption="", as_photo=False, as_voice=False: (
    sent.append((chat, path.read_bytes(), as_voice)) or {"ok": True})
synth = tmp / "synth.py"
synth.write_text("import sys; open(sys.argv[1], 'wb').write(b'OggS' + sys.stdin.read().encode())\n")
C.TTS_RUN = [sys.executable, str(synth), "{out}"]
with contextlib.redirect_stdout(io.StringIO()):
    B.speak_job(7, "Hello there, see https://x.org.")
check("the synthesis is sent as a voice note", len(sent) == 1 and sent[0][2] is True, sent)
check("... with the spoken text on stdin, the link dropped",
      sent and sent[0][1].startswith(b"OggS") and b"x.org" not in sent[0][1], sent)
check("... and the file is removed", not list(C.VOICE.glob("reply-*")), list(C.VOICE.glob("*")))
sent.clear()
C.TTS_RUN = [sys.executable, "-c", "import sys; sys.exit(3)", "{out}"]
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    B.speak_job(7, "Hello.")
check("a failing synthesis sends nothing and says so", not sent and "FAILED" in buf.getvalue(), buf.getvalue())

import shutil; shutil.rmtree(tmp, ignore_errors=True)
print(f"\nspeak: {ok} OK, {fail} FAIL")
sys.exit(1 if fail else 0)
