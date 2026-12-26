"""Plain data passed between pipeline stages. No database code."""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

BlockKind = Literal["heading", "paragraph", "table", "fact"]
FigureMethod = Literal["xbrl", "structured", "rule", "llm"]


@dataclass(frozen=True, kw_only=True)
class DocumentRef:
    entity_id: int
    source: str
    source_doc_id: str
    filing_ref: str
    doc_type: str
    title: str | None = None
    url: str
    published_at: datetime
    period_end: date | None = None


@dataclass(frozen=True, kw_only=True)
class Block:
    seq: int
    kind: BlockKind
    section: str | None = None
    page: int | None = None
    anchor: str
    text: str
    table_data: Any | None = None
    parent_seq: int | None = None  # a fact block's table or paragraph block


@dataclass(frozen=True, kw_only=True)
class Figure:
    block_seq: int  # Block.seq within the same document; block ids exist only after storing
    concept: str
    label: str | None = None
    value: Decimal
    unit: str
    period_start: date | None = None  # None means an instant
    period_end: date
    dimensions: dict[str, str] = field(default_factory=dict)
    decimals: int | None = None
    method: FigureMethod


@dataclass(frozen=True, kw_only=True)
class InsiderTrade:
    """One transaction or holding row of an ownership filing, for one reporting owner. A filing
    with several owners gives one record per owner for the same row: count each row once."""

    block_seq: int
    issuer_cik: str  # 10 digits, zero-padded
    issuer_name: str
    insider_name: str
    insider_cik: str
    relationship: str | None  # e.g. "Director; Officer (Chief Financial Officer)"
    security: str | None
    is_derivative: bool
    is_holding: bool  # the row reports a position, not a transaction
    trade_date: date | None
    code: str | None  # SEC transaction code
    acquired_disposed: str | None  # 'A' or 'D'
    shares: Decimal | None
    price: Decimal | None
    shares_after: Decimal | None
    ownership: str | None  # 'D' direct, 'I' indirect
    ownership_nature: str | None
    exercise_price: Decimal | None = None
    expiration_date: date | None = None
    underlying_security: str | None = None
    underlying_shares: Decimal | None = None
    # The filing's Rule 10b5-1 box: set for the whole FILING, not per row, so it says that a
    # transaction in the filing was made under a plan. None when the filing has no such box.
    plan_10b5_1: bool | None = None
    # A 4/A only: the date of the original filing it amends, for the whole filing. None otherwise.
    original_submitted: date | None = None


@dataclass(frozen=True)
class ParsedDocument:
    blocks: list[Block]
    figures: list[Figure]
    issues: list[str]  # things the reader did not understand, each with its anchor
    trades: list[InsiderTrade] = field(default_factory=list)
