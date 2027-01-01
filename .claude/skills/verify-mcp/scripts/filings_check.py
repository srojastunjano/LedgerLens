#!/usr/bin/env python3
"""Check list_filings and compare_filings on the real database, strictly read only.

    .venv/bin/python .claude/skills/verify-mcp/scripts/filings_check.py [--raw FOLDER] [--show]

1. Expected answers written before the tools existed (../fixtures/real-expected.json).
2. Every pair of consecutive reports: each reported change is looked up in the original HTML
   files, and each sentence that only one original has must be inside a reported change. The
   originals are read here with lxml, without the app's reader or its comparison.
3. Known edits made at random (fixed seed) to real reports must be found, and nothing else.
"""

import argparse
import asyncio
import json
import random
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import mcp_check as mc  # noqa: E402
from lxml import html  # noqa: E402

from ledgerlens.compare import compare, read  # noqa: E402
from ledgerlens.reader_role import connect_reader  # noqa: E402

EXPECTED = json.loads((Path(__file__).parents[1] / "fixtures/real-expected.json").read_text())
PLAIN = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "​": ""})
FOOTER = re.compile(r"(\d{4} )?(Annual Report|Proxy Statement|Form 10-[KQ])?[ |]*([A-Z]-)?\d{0,3}", re.I)


def squash(text: str) -> str:
    return re.sub(r"\s+", "", text.translate(PLAIN))


def leaves(data: bytes) -> tuple[list[tuple[str, bool]], str]:
    """(text, inside a table) of the innermost div and p elements that are shown, without page
    footers; and all the shown text, squashed, footers and text beside tables included."""
    tree = html.fromstring(data)
    for e in tree.xpath("//*[contains(translate(@style,' ',''),'display:none')]"):
        e.drop_tree()
    out = []
    for e in tree.iter("div", "p"):
        if e.find(".//div") is None and e.find(".//p") is None and e.find(".//table") is None:
            text = " ".join("".join(e.itertext()).split())
            if text and not FOOTER.fullmatch(text):
                out.append((text, any(True for _ in e.iterancestors("table"))))
    return out, squash("".join(tree.itertext()))


def sentences(parts: list[tuple[str, bool]]) -> list[str]:
    found = []
    for text, in_table in parts:
        if not in_table:
            found += [s for s in re.split(r"(?<=[.;:!?]) ", text) if len(s.split()) >= 8]
    return found


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--raw", help="folder with the originals (an empty one shows the check can fail)")
    p.add_argument("--show", action="store_true", help="print every sentence or change that failed")
    a = p.parse_args()
    raw = Path(a.raw).resolve() if a.raw else mc.ll.real_raw_dir()
    run = "realfilings" + datetime.now().strftime("%m%d%H%M%S")
    (mc.ll.EVIDENCE / run).mkdir(parents=True)
    before = mc.ll.snapshot(mc.ll.real_url(), mc.ll.real_raw_dir())
    lines: list[str] = []
    note = lines.append
    db = connect_reader()
    db.autocommit = True  # a transaction left open is ended by the server after 60 s of waiting

    def blocks_text(ids):
        rows = db.execute("SELECT text FROM blocks WHERE id = ANY(%s) ORDER BY id", (ids,))
        return [t for (t,) in rows]

    def original(document_id):
        (sha,) = db.execute("SELECT sha256 FROM documents WHERE id = %s", (document_id,)).fetchone()
        path, intact = mc.original_of(raw, sha)
        if not intact:
            raise RuntimeError("original missing or damaged")
        return leaves(path.read_bytes())

    async def go():
        async with mc.session(None, env=mc.server_env(None)) as c:
            async def call(tool, **args):
                r = await c.call_tool(tool, args)
                text = mc.text_of(r)
                assert not r.is_error, text[:200]
                assert len(text) <= mc.CAP
                return json.loads(text)

            async def every_change(**args):
                found, offset, first = [], 0, None
                while offset is not None:
                    out = await call("compare_filings", limit=100, offset=offset, **args)
                    first, offset = first or out, out.get("next_offset")
                    found += out["changes"]
                return first, found

            # 1. expected answers
            want = EXPECTED["list_filings"]
            out = await call("list_filings", **want["args"])
            got = [[f["accession_number"], f["form"], f["published_at"]] for f in out["filings"]]
            note(mc.verdict(got == want["filings"], "list_filings: exactly SEC's list of Lilly's "
                            "filings of December, newest first", f"{len(got)} filings"))
            want = EXPECTED["compare_filings"]
            ids = {str(pe): i for i, pe in db.execute(
                "SELECT d.id, d.period_end FROM documents d JOIN entity_identifiers i USING (entity_id) "
                "WHERE i.value = %s AND doc_type = %s", (want["args"]["company"], want["args"]["doc_type"]))}
            out, found = await every_change(
                company="JNJ", section="risk factors", document_id=ids[want["report_period_end"]])
            note(mc.verdict(out["previous_report"]["period_end"] == want["previous_period_end"],
                            "compare_filings: J&J's previous 10-K is found"))
            counts = {k: out["counts"][k] for k in want["counts"]}
            note(mc.verdict(counts == want["counts"], "compare_filings: expected counts", str(counts)))
            for phrase in want["added"]:
                hits = [c for c in found if c["change"] == "added" and squash(phrase) in squash(c["quoted_text"])]
                note(mc.verdict(len(hits) == 1, f"added: {phrase[:70]!r}"))
            for kind in ("reworded", "numbers_only"):
                for old, new in want[kind]:
                    hits = [c for c in found if c["change"] == kind
                            and squash(old) in squash(" ".join(blocks_text(c["previous_block_ids"])))
                            and squash(new) in squash(" ".join(blocks_text(c["block_ids"])))]
                    note(mc.verdict(len(hits) == 1, f"{kind}: {old[:45]!r} -> {new[:45]!r}"))

            # 2. every pair, against the originals
            pairs = db.execute(
                "SELECT i.value, d.doc_type, d.id FROM documents d JOIN entity_identifiers i "
                "ON i.entity_id = d.entity_id AND i.scheme = 'ticker' WHERE d.status = 'parsed' "
                "AND d.doc_type IN ('10-K', '10-Q', 'DEF 14A') ORDER BY 1, 2, d.published_at").fetchall()
            total = {"changes": 0, "wrong": 0, "sentences": 0, "missed": 0, "pairs": 0}
            slowest = 0.0
            for (t0, k0, _), (ticker, kind, new_id) in zip(pairs, pairs[1:]):
                if (t0, k0) != (ticker, kind):
                    continue
                start = time.monotonic()
                await call("compare_filings", company=ticker, document_id=new_id)
                slowest = max(slowest, time.monotonic() - start)
                out, found = await every_change(company=ticker, document_id=new_id)
                old_parts, old_all = original(out["previous_report"]["document_id"])
                new_parts, new_all = original(new_id)
                # "The other original has it" also when a page footer stands in the middle there.
                old_run, new_run = (squash("".join(t for t, _ in x)) for x in (old_parts, new_parts))
                wrong = []
                for ch in found:
                    for key, own, other, only in (("block_ids", new_all, (old_all, old_run), "added"),
                                                  ("previous_block_ids", old_all, (new_all, new_run), "removed")):
                        texts = blocks_text(ch.get(key, []))
                        if any(squash(t) not in own for t in texts):
                            wrong.append((f"{ch['change']}: not in its original", texts))
                        joined = squash(" ".join(texts))
                        if ch["change"] == only and len(" ".join(texts).split()) >= 8 and any(joined in o for o in other):
                            wrong.append((f"{only}, but the other original has it", texts))
                missed, checked = [], 0
                for parts, other, key in ((new_parts, (old_all, old_run), "block_ids"),
                                          (old_parts, (new_all, new_run), "previous_block_ids")):
                    covered = squash(" ".join(t for ch in found for t in blocks_text(ch.get(key, []))))
                    for s in sentences(parts):
                        if not any(squash(s) in o for o in other):
                            checked += 1
                            if squash(s) not in covered:
                                missed.append(s)
                total["pairs"] += 1
                total["changes"] += len(found)
                total["wrong"] += len(wrong)
                total["sentences"] += checked
                total["missed"] += len(missed)
                note(f"      {ticker} {kind} {out['previous_report']['period_end']} -> "
                     f"{out['report']['period_end']}: {len(found)} changes, {len(wrong)} wrong; "
                     f"{checked} new or gone sentences in the originals, {len(missed)} missed")
                if a.show:
                    lines.extend(f"        WRONG {w} {str(t)[:300]}" for w, t in wrong)
                    lines.extend(f"        MISSED {s[:300]}" for s in missed)
            note(mc.verdict(total["wrong"] == 0 and total["changes"] > 0,
                            "every reported change is true in the original files", str(total)))
            note(mc.verdict(total["missed"] == 0 and total["sentences"] > 0,
                            "every sentence only one original has is inside a reported change"))
            note(mc.verdict(slowest < 10, "the slowest comparison takes under 10 s", f"{slowest:.1f} s"))

    def known_edits():
        """Edit real reports in known ways and compare the copy with the report."""
        rng = random.Random(7)
        reports = db.execute("SELECT id FROM documents WHERE doc_type = '10-K' ORDER BY id").fetchall()
        spare = [t for (t,) in db.execute(
            "SELECT text FROM blocks b JOIN documents d ON d.id = b.document_id JOIN entity_identifiers i "
            "USING (entity_id) WHERE i.value = 'SPCX' AND d.doc_type = 'S-1' AND b.kind = 'paragraph' "
            "ORDER BY b.id") if 25 < len(t.split()) < 200 and t.endswith(".")]
        made = right = extra = 0
        for (i,) in reports:
            blocks = db.execute("SELECT id, kind, section, text FROM blocks WHERE document_id = %s "
                                "AND kind <> 'fact' ORDER BY seq", (i,)).fetchall()
            texts = [t for _, _, _, t in blocks]
            whole = squash("".join(texts))
            alone = {u.ids[0] for u in read(blocks).units if len(u.ids) == 1}  # no page break in it
            good = [n for n, (b, kind, _, t) in enumerate(blocks) if kind == "paragraph" and b in alone
                    and len(t.split()) > 25 and t.endswith(".") and t[0].isupper()
                    and whole.count(squash(t)) == 1]
            chosen = rng.sample(good, 40)
            want, copy = set(), {n: [b] for n, b in enumerate(blocks)}
            for n in chosen[:10]:
                want.add(("removed", blocks[n][0]))
                copy[n] = []
            for k, n in enumerate(chosen[10:20]):
                new_id = -1 - k
                want.add(("added", new_id))
                copy[n].append((new_id, "paragraph", blocks[n][2], rng.choice(spare)))
            for n in chosen[20:30]:
                words = blocks[n][3].split()
                for w in rng.sample(range(1, len(words) - 1), len(words) // 8):
                    words[w] = "zyx" + words[w]
                want.add(("reworded", blocks[n][0]))
                copy[n] = [(*blocks[n][:3], " ".join(words))]
            for n in chosen[30:35]:  # only moved: not a change
                copy[chosen[0]].append(blocks[n])
                copy[n].remove(blocks[n])
            edited = [b for n in sorted(copy) for b in copy[n]]
            changes, _ = compare(read(blocks), read(edited))
            got = {(ch.change, (ch.new or ch.old).ids[0]) for ch in changes}
            if a.show and got != want:
                text = {b[0]: b[3] for b in blocks + edited}
                lines.extend(f"        EDIT {k} {str([(c, text[n]) for c, n in d])[:900]}"
                             for k, d in (("not found", want - got), ("extra", got - want)))
            made, right, extra = made + len(want), right + len(want & got), extra + len(got - want)
        note(mc.verdict(made == right and not extra, "random known edits: all found, nothing else",
                        f"{right} of {made} found, {extra} extra, in {len(reports)} reports"))

    try:
        asyncio.run(go())
        known_edits()
    except Exception as e:
        why = []  # the exception and what caused it, for example the database error behind a refusal
        while e is not None and len(why) < 4:
            why.append(f"{type(e).__name__}: {mc.redact(str(e))[:200]}")
            e = e.__cause__ or e.__context__
        note(mc.verdict(False, "ran to the end", " <- ".join(why)))
    after = mc.ll.snapshot(mc.ll.real_url(), mc.ll.real_raw_dir())
    note(mc.verdict(before == after, "real data unchanged"))
    a.feature, a.step = "real-filings", "check"
    mc.finish({"run": run}, a, lines)


if __name__ == "__main__":
    main()
