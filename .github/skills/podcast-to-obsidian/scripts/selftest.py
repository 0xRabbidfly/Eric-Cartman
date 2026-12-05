"""Self-checks for the podcast-to-obsidian fixes. Run: python _selftest.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from lib import rss, note_generator as ng  # noqa: E402
from lib import manifest as mf  # noqa: E402
from lib import loop_detect as ld  # noqa: E402
import pipeline  # noqa: E402

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name} {detail}")
        failures.append(name)


print("\n[1] RSS charset decoding")
# Raw cp1252 byte 0x92 = right single quotation mark. Invalid as UTF-8.
cp = (b'<?xml version="1.0" encoding="ISO-8859-1"?><rss><title>OpenAI'
      b'\x92s Week</title></rss>')
out = rss._decode_feed(cp)
check("declared cp1252 keeps curly apostrophe", "’" in out and "�" not in out, repr(out[40:70]))

u8 = '<?xml version="1.0" encoding="UTF-8"?><rss><title>OpenAI’s</title></rss>'.encode("utf-8")
check("utf-8 feed still decodes", "’" in rss._decode_feed(u8))

bare = b"Jensen\x92s AGI"  # no declaration, not valid utf-8
check("undeclared cp1252 falls back cleanly", "�" not in rss._decode_feed(bare), repr(rss._decode_feed(bare)))

check("http charset header is honoured",
      "’" in rss._decode_feed(b"OpenAI\x92s", "windows-1252"))


print("\n[2] Summary validation catches truncated responses")
good = {"tldr": "x", "key_ideas": [1, 2, 3], "deep_dives": [1], "quotes": [1],
        "backlinks": {"people": ["a"]}}
check("complete summary passes", ng._validate_summary(good) == [])
# backlinks is the last key in the schema, so it's what a token-cap cutoff loses
lost_tail = dict(good); lost_tail.pop("backlinks")
check("missing trailing key rejected", ng._validate_summary(lost_tail) != [])
check("too-few key_ideas rejected", ng._validate_summary({**good, "key_ideas": [1]}) != [])
check("non-dict rejected", ng._validate_summary("nope") != [])


print("\n[3] Chunking covers the whole transcript")
sample = "\n".join(f"line {i} " + " ".join(["word"] * 20) for i in range(3000))
total_words = len(sample.split())
chunks = ng._chunk_transcript(sample)
check("long transcript is split", len(chunks) > 1, f"got {len(chunks)}")
check("first line in first chunk", sample.splitlines()[0] in chunks[0])
check("LAST line in LAST chunk", sample.splitlines()[-1] in chunks[-1])
joined_words = sum(len(c.split()) for c in chunks)
check("no content dropped", joined_words >= total_words, f"{joined_words} vs {total_words}")
check("short transcript stays single", len(ng._chunk_transcript("a b c")) == 1)


print("\n[4] Coverage targets scale with runtime")
short = ng._coverage_targets(3000)                      # ~17 min
long_ = ng._coverage_targets(29299)                     # ~167 min
check("short episode gets fewer ideas", short["n_key_ideas"] != long_["n_key_ideas"],
      f"{short['n_key_ideas']} vs {long_['n_key_ideas']}")
check("long episode gets more deep dives", long_["n_deep_dives"] > short["n_deep_dives"],
      f"{short['n_deep_dives']} vs {long_['n_deep_dives']}")
check("real duration overrides estimate",
      ng._coverage_targets(29299, duration_seconds=164 * 60)["minutes"] == 164)
check("system prompt formats with no leftovers",
      "{" not in ng._build_system_prompt(29299).split("Output JSON")[0])


print("\n[5] Manifest merge preserves a concurrent run's episodes")
import json, tempfile, os
tmpdir = Path(tempfile.mkdtemp())
path = tmpdir / "m.json"
m1 = mf.Manifest(path)
m1._data = {"version": 1, "shows": {"s": {"name": "S", "episodes": {"a": {"status": "completed"}},
                                          "latest_published": "2026-01-01"}}}
m1.save()
# Simulate a second process that loaded earlier and adds a different episode
m2 = mf.Manifest(path)
m2._data["shows"]["s"]["episodes"]["b"] = {"status": "completed"}
m2._data["shows"]["s"]["latest_published"] = "2026-02-01"
# Meanwhile process 1 records another episode and saves with its stale snapshot
m1._data["shows"]["s"]["episodes"]["c"] = {"status": "completed"}
m1.save()
m2.save()
final = json.loads(path.read_text(encoding="utf-8"))
eps = final["shows"]["s"]["episodes"]
check("episode from run A survives", "c" in eps, str(sorted(eps)))
check("episode from run B survives", "b" in eps, str(sorted(eps)))
check("original episode survives", "a" in eps, str(sorted(eps)))
check("watermark moves forward only",
      final["shows"]["s"]["latest_published"] == "2026-02-01",
      final["shows"]["s"]["latest_published"])


print("\n[6] Run lock")
lockpath = tmpdir / "pipeline.lock"
l1 = pipeline.RunLock(lockpath)
check("first acquire succeeds", l1.acquire())
l2 = pipeline.RunLock(lockpath)
check("second acquire refused", l2.acquire() is False)
l1.release()
check("lock removed on release", not lockpath.exists())
l3 = pipeline.RunLock(lockpath)
check("acquire works after release", l3.acquire())
l3.release()
# Stale lock from a dead PID must be reclaimable
lockpath.write_text(json.dumps({"pid": 999999, "started_at": 0}), encoding="utf-8")
check("stale lock reclaimed", pipeline.RunLock(lockpath).acquire())
# A BOM (PowerShell Set-Content writes one) must not make the lock invisible
lockpath.write_bytes(b"\xef\xbb\xbf" + json.dumps(
    {"pid": os.getpid(), "started_at": __import__("time").time()}).encode())
check("BOM-prefixed lock still honoured", pipeline.RunLock(lockpath).acquire() is False)
# An unreadable lock must fail SAFE (block), not fail open
lockpath.write_text("{garbage", encoding="utf-8")
check("corrupt lock blocks rather than fails open",
      pipeline.RunLock(lockpath).acquire() is False)
# ...but ages out eventually
os.utime(lockpath, (0, 0))
check("corrupt lock aged out is discarded", pipeline.RunLock(lockpath).acquire())
lockpath.unlink(missing_ok=True)


print("\n[7] Orphan audio sweep")
adir = tmpdir / "audio"
adir.mkdir()
fresh = adir / "fresh.mp3"; fresh.write_bytes(b"x" * 100)
old = adir / "old.m4a"; old.write_bytes(b"x" * 100)
part = adir / "half.mp3.part"; part.write_bytes(b"x" * 100)
os.utime(old, (0, 0))
os.utime(part, (0, 0))
n, _ = pipeline.sweep_orphan_audio(adir)
check("old audio swept", not old.exists())
check("stale .part swept", not part.exists())
check("recent audio kept", fresh.exists())
check("non-mp3 formats covered", n == 2, f"removed {n}")


print("\n[8] Whisper repetition-loop detection")
latch = "Quote, I am honored to return to NVIDIA and lead this company again."
check("sentence latch is rejected",
      ld.analyze("\n".join([latch] * 30))["verdict"] == ld.CORRUPT)
clean_body = [f"Line {i} of ordinary conversation about chips and models."
              for i in range(400)]
# A host really does say this several times in a long interview, scattered
# rather than back to back -- which is what separates filler from a latch.
filler = "I think that's a good question."
scattered = list(clean_body)
for pos in range(20, 320, 50):
    scattered.insert(pos, filler)
check("scattered filler is not a loop",
      ld.analyze("\n".join(scattered))["verdict"] == ld.CLEAN,
      ld.describe(ld.analyze("\n".join(scattered))))
check("ordinary transcript is clean",
      ld.analyze("\n".join(clean_body))["verdict"] == ld.CLEAN)
clean_body = "\n".join(clean_body)
# The real 2026-11-24 shape: ~46% of words one repeated sentence.
mixed = ld.analyze("\n".join([latch] * 97 + clean_body.splitlines()))
check("redundant words counted", mixed["redundant_words"] > 1000, str(mixed))
check("less looped attempt wins",
      ld.is_better({"loop_ratio": 0.01, "max_run": 2},
                   {"loop_ratio": 0.45, "max_run": 97}))
check("more words does not beat less looping",
      not ld.is_better({"loop_ratio": 0.45, "max_run": 97},
                       {"loop_ratio": 0.01, "max_run": 2}))


print("\n[9] Fair queueing across shows")


class _Ep:
    def __init__(self, published, title="t"):
        self.published, self.title = published, title


# The real starvation case: a daily show and two weeklies, budget of 2.
detected = {
    "limitless": [_Ep("2026-12-04"), _Ep("2026-12-03")],
    "pragmatic": [_Ep("2026-12-02")],
    "no-priors": [_Ep("2026-12-03")],
}
q = pipeline._fair_queue(detected, 2)
check("budget is not monopolised by one show", len(q) == 2, str(list(q)))
check("longest-waiting show gets a slot", "pragmatic" in q, str(list(q)))
check("daily show still gets one", "limitless" in q, str(list(q)))

# Within a show the oldest must go first, or the watermark steps over the rest.
one = pipeline._fair_queue({"limitless": [_Ep("2026-12-04"), _Ep("2026-12-03")]}, 1)
check("oldest episode processed first",
      one["limitless"][0].published == "2026-12-03",
      one["limitless"][0].published)

full = pipeline._fair_queue(detected, 9)
check("ample budget takes everything",
      sum(len(v) for v in full.values()) == 4, str(full))
check("no budget still sorts oldest first",
      list(pipeline._fair_queue(detected, None))[0] == "pragmatic")


print("\n[11] Episode removal survives the save-time merge")
import tempfile  # noqa: E402
with tempfile.TemporaryDirectory() as _td:
    _mp = Path(_td) / "m.json"
    _m = mf.Manifest(_mp)
    _m.add_show("s1", "Show One", "http://x/feed")
    _m.mark_episode("s1", "ep1", title="A", published="2026-01-01",
                    status="completed")
    _m.mark_episode("s1", "ep2", title="B", published="2026-01-02",
                    status="completed")
    _m.save()
    check("two episodes recorded",
          len(mf.Manifest(_mp).get_show("s1")["episodes"]) == 2)

    # save() re-reads disk and unions episodes, so a bare `del` is undone and
    # --retry-failed / --reset-looped silently do nothing. remove_episode
    # tombstones the removal so it survives the merge.
    _m2 = mf.Manifest(_mp)
    check("remove_episode reports the entry existed",
          _m2.remove_episode("s1", "ep1") is True)
    _m2.save()
    _after = mf.Manifest(_mp).get_show("s1")["episodes"]
    check("removed episode stays removed after merge",
          "ep1" not in _after, str(list(_after)))
    check("the other episode is untouched", "ep2" in _after, str(list(_after)))

    # A plain del must still be shown to be insufficient, so nobody reverts it.
    _m3 = mf.Manifest(_mp)
    del _m3._data["shows"]["s1"]["episodes"]["ep2"]
    _m3.save()
    check("bare del is resurrected by the merge (why tombstones exist)",
          "ep2" in mf.Manifest(_mp).get_show("s1")["episodes"])


print("\n[10] Production import path for lib modules")
# pipeline.py loads lib/*.py by FILE PATH via _load_module, which leaves the
# module with no parent package and never puts lib/ on sys.path. Importing
# through `from lib import ...` (as this selftest does) exercises a different
# mechanism entirely, so a lib-to-lib import can pass every check here and
# still crash the pipeline at Step 3. It did exactly that once.
_prod = pipeline._load_module("p2o_transcriber_probe",
                              Path(__file__).parent / "lib" / "transcriber.py")
check("transcriber loads the way the pipeline loads it",
      hasattr(_prod, "loop_detect") and hasattr(_prod, "_check_transcript_loops"))
check("its loop_detect is the real module",
      _prod.loop_detect.analyze("a b c")["verdict"] == ld.CLEAN)
_prod_ng = pipeline._load_module("p2o_note_generator_probe",
                                 Path(__file__).parent / "lib" / "note_generator.py")
check("note_generator loads the way the pipeline loads it",
      hasattr(_prod_ng, "generate_note"))
check("note frontmatter records the summary backend",
      "summary_backend: xai" in _prod_ng.generate_note(
          {"show_name": "S", "title": "T", "published": "2026-01-01"},
          "transcript",
          ai_summary={"tldr": "x", "key_ideas": [], "deep_dives": [],
                      "quotes": [], "backlinks": {}, "_backend": "xai"}))
check("a pre-generated summary is labelled, not blank",
      "summary_backend: pregenerated" in _prod_ng.generate_note(
          {"show_name": "S", "title": "T", "published": "2026-01-01"},
          "transcript",
          ai_summary={"tldr": "x", "key_ideas": [], "deep_dives": [],
                      "quotes": [], "backlinks": {}}))

print()
if failures:
    print(f"FAILED: {len(failures)} check(s): {failures}")
    sys.exit(1)
print("All self-checks passed.")
