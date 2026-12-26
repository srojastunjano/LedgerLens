# LedgerLens

A self-updating, source-traceable collection of financial documents about companies and funds, for AI agents to read.

## Language

**Watchlist**:
The companies, funds and document types chosen to be followed.

**Backfill**:
Loading a company's or fund's past documents when it is added to the watchlist.

**Company**:
An operating business whose own filings and reports are followed.

**Fund**:
Umbrella term for pooled investment vehicles. Always state the kind when it matters: hedge fund, mutual fund, ETF, index fund, OEIC, unit trust, investment trust.

**Holding**:
A position a fund reports owning. Holding a company does not put it on the watchlist.

**Document**:
A published filing or report about a company or fund.

**Block**:
The smallest locatable piece of a document: a paragraph, table, heading or tagged fact.

**Source trace**:
The path from a stored figure or passage back to its document and the block it came from.
_Avoid_: Citation, reference

**Figure**:
A numeric value reported in a document.

**Insider trade**:
A transaction or holding that a director, officer or large shareholder reports about a company's shares in a Form 4. One per reporting owner and reported row, so a row with several owners appears once per owner. A later 4/A can restate a row; the original stays stored, and only a row the 4/A restates unambiguously is left out of the current view.

**Passage**:
A piece of document text that can be searched by meaning.

**Evidence**:
Sourced information that helps the user decide on a position. It never states the position itself.
_Avoid_: Recommendation, signal
