# The 10-K original is missing or damaged

The EX-13 cannot be read without the 10-K of its filing. The user sees a `FAILED` line, nothing is stored or marked for the EX-13, and it is read on a later run once the 10-K is back.

## Sub-features

- `ex13-10k-absent` reports the EX-13 while the 10-K original is not on disk; it stays `downloaded` with no blocks and no quarantine row.
- `ex13-10k-damaged` does the same while the 10-K does not match its sha256.
- `ex13-later` reads it with a plain `process` after `download --repair`.
- `ex13-redo` keeps the data of a parsed EX-13 when `process --redo` finds the 10-K damaged, and reads it again afterwards.

## How to get to it (user POV)

- `python -m ledgerlens process` (and `--redo`), following the message: `download --repair`, then `process` again.
- Read `documents.status`, `blocks` and `quarantine`.

## Driving it with ll

Preconditions: `discover.md` done, every document `downloaded`, nothing processed yet. Define these in every shell call of this file:

```
MSG='the original of the 10-K it belongs to is not available; run `download` (or `download --repair`), then `process` again'
STATE="SELECT d.id, d.doc_type, d.status, d.last_error, count(DISTINCT b.id) AS blocks, min(b.id) AS first_block, count(f.id) AS figures, (SELECT count(*) FROM quarantine q WHERE q.document_id = d.id) AS quarantine FROM documents d LEFT JOIN blocks b ON b.document_id = d.id LEFT JOIN figures f ON f.block_id = b.id WHERE d.doc_type IN ('10-K','EX-13') GROUP BY d.id ORDER BY d.id"
K=$(ll sql --feature missing-10k --step pick "SELECT id FROM documents WHERE doc_type = '10-K'" | sed -n 2p)
P=$(ll sql --feature missing-10k --step path "SELECT storage_path FROM documents WHERE doc_type = '10-K'" | sed -n 2p)
E=$(ll sql --feature missing-10k --step pick-ex13 "SELECT id FROM documents WHERE doc_type = 'EX-13'" | sed -n 2p)
S=data/verify-scratch/$RUN
```

- **Absent.** `mkdir -p $S/away && mv $S/raw/$P $S/away/10k`, then `ll run --feature missing-10k --step process-absent --expect-exit 1 --expect "FAILED document $K: original file is missing" --expect "FAILED document $E: $MSG" --expect "0 quarantined" -- process`. Stdout counts N-2 documents. `ll sql --feature missing-10k --step after-absent "$STATE"`: both `downloaded`, `0` blocks, `0` figures, `0` quarantine.
- **Damaged.** Put the file back (`mv $S/away/10k $S/raw/$P && rmdir $S/away`), `ll tamper $K --feature missing-10k --step tamper`, then `ll run --feature missing-10k --step process-damaged --expect-exit 1 --expect "FAILED document $K: file does not match its stored sha256" --expect "FAILED document $E: $MSG" -- process`: `0 documents`. `$STATE` as `after-damaged`: the 10-K `failed` with its quarantine row, the EX-13 still `downloaded`, `0` blocks, `0` quarantine.
- **Read later, as the message says.** `ll run --feature missing-10k --step repair --expect-exit 0 --expect "restored 1" -- download --repair` (one request), then `ll run --feature missing-10k --step process-later --expect-exit 0 --expect "2 documents" --expect "0 quarantined" -- process`. `$STATE` as `after-later`: both `parsed`, the EX-13 with thousands of blocks and figures (4928 and 3525 in the reference run), `0` quarantine.
- **Redo, damaged.** `ll tamper $K --feature missing-10k --step tamper-for-redo`, then `ll run --feature missing-10k --step redo-damaged --expect-exit 1 --expect "FAILED document $K: redo failed, earlier data kept" --expect "FAILED document $E: $MSG" -- process --redo`. `$STATE` as `redo-after`: both `parsed`, and the EX-13 has the same `blocks`, `first_block` and `figures` as in `after-later` (its data was not touched).
- **Redo, restored.** `ll tamper $K --restore --feature missing-10k --step restore`, then `ll run --feature missing-10k --step redo-restored --expect-exit 0 --expect "0 quarantined" -- process --redo`: stdout counts N documents. `$STATE` as `redo-final`: same counts, a higher `first_block` for the EX-13 (it was replaced), no `last_error`. `ll sql --feature missing-10k --step final-status "SELECT status, count(*), (SELECT count(*) FROM quarantine) AS quarantine FROM documents GROUP BY 1"`: `parsed | N | 0`.

## Gotchas

- `process --redo` re-reads all N documents and replaces every block id: select figure ids only after this file is done.
- A skipped EX-13 gets no `last_error` and no quarantine row: the `FAILED` line on stderr and exit `1` are the only signs.
- A 10-K that is `failed` but intact on disk is still used to read the EX-13; only the file and its hash matter.
- The 10-K never downloaded cannot be produced with the CLI (`download` takes the 10-K before its EX-13): `tests/test_processor.py::test_ex13_without_its_10k_is_reported_and_left_for_later`, case `not downloaded`.
