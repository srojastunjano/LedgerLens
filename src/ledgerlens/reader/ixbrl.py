"""Inline XBRL: contexts, units and numeric facts. Matches elements by namespace, not prefix,
so it works for any taxonomy (US-GAAP, IFRS, UK) and either inline XBRL version."""

import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from ledgerlens.models import Figure

XBRLI = "http://www.xbrl.org/2003/instance"
# Real values: decimals -9 to 5, scale -9 to 9, names under 150 characters. A database index
# cannot hold much more than 255 characters of a name, and a number's exponent far from zero
# overflows the type that holds it.
MAX_EXPONENT = 30
MAX_NAME = 255
MAX_UNIT = 100
MAX_NUMBER_TEXT = 100
XSI_NIL = "{http://www.w3.org/2001/XMLSchema-instance}nil"

_TIMESTAMP = re.compile(
    r"^(\d{4}-\d{2}-\d{2})(?:T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?$"
)
_PLAIN = re.compile(r"^(\d+(\.\d+)?|\.\d+)$")
_DOT_DECIMAL = re.compile(r"^(\d{1,3}([, \xa0]\d{3})+|\d+)(\.\d+)?$|^\.\d+$")
_COMMA_DECIMAL = re.compile(r"^(\d{1,3}([. \xa0]\d{3})+|\d+)(,\d+)?$|^,\d+$")
_DASH = re.compile(r"^[-‐-―−]+$")

_WORDS = {
    w: n
    for n, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen".split()
    )
} | {"no": 0, "none": 0}
_TENS = {
    w: 10 * n
    for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)
}


class FactError(ValueError):
    """A fact that cannot be turned into a figure. The message says why, in at most 200
    characters, because it ends up in the issues."""

    def __init__(self, message: str):
        super().__init__(message[:200])


def _show(text) -> str:
    """Text from the document for an error message: whitespace collapsed, cut short, quoted."""
    text = " ".join(str(text).split())
    return repr(text if len(text) <= 40 else text[:40] + "...")


def local(el) -> str | None:
    """Local tag name, or None for comments and the like."""
    tag = el.tag
    return tag.rpartition("}")[2] if isinstance(tag, str) else None


def ix_name(el) -> str | None:
    """Local name of an inline XBRL element, or None for anything else."""
    tag = el.tag
    if isinstance(tag, str) and tag[:1] == "{":
        ns, _, name = tag[1:].partition("}")
        if "inlineXBRL" in ns:
            return name
    return None


def _date(text: str, *, end: bool) -> date:
    """A plain date is inclusive. A timestamp at midnight starting a day ends the day before."""
    m = _TIMESTAMP.match(text.strip())
    if not m:
        raise FactError(f"bad date {_show(text)}")
    try:
        day = date.fromisoformat(m.group(1))
    except ValueError:
        raise FactError(f"bad date {_show(text)}") from None
    if m.group(2) is None:
        return day
    hhmmss = (m.group(2), m.group(3), m.group(4))
    if hhmmss == ("24", "00", "00"):
        return day if end else day + timedelta(days=1)
    if end and hhmmss == ("00", "00", "00"):
        return day - timedelta(days=1)
    return day


class Resources:
    """The contexts and units of one document, looked up by id. A filing's files share one set,
    which may all be in another file: `roots` are the files to look in."""

    def __init__(self, *roots):
        self._context_els = {}
        self._unit_els = {}
        for root in roots:
            for el in root.iter():
                if isinstance(el.tag, str) and el.tag.startswith("{" + XBRLI + "}"):
                    if local(el) == "context":
                        self._context_els[el.get("id")] = el
                    elif local(el) == "unit":
                        self._unit_els[el.get("id")] = el
        self._contexts = {}
        self._units = {}

    def context(self, ref):
        """(period_start, period_end, dimensions) for a context id."""
        if ref not in self._contexts:
            if ref not in self._context_els:
                raise FactError(f"unknown context {_show(ref)}")
            self._contexts[ref] = _parse_context(self._context_els[ref])
        return self._contexts[ref]

    def unit(self, ref) -> str:
        if ref not in self._units:
            if ref not in self._unit_els:
                raise FactError(f"unknown unit {_show(ref)}")
            self._units[ref] = _parse_unit(self._unit_els[ref])
        return self._units[ref]


def _member(d, dims: dict):
    axis = (d.get("dimension") or "").strip()
    member = (
        (d.text or "").strip() if local(d) == "explicitMember" else "".join(d.itertext()).strip()
    )
    if not axis:
        raise FactError(f"{local(d)} without a dimension")
    if len(axis) > MAX_NAME or len(member) > MAX_NAME:
        raise FactError(f"dimension or member name too long: {_show(axis)}")
    dims[axis] = member


def _parse_context(el):
    dims = {}
    period = {}
    for d in el.iter():
        name = local(d)
        if name in ("explicitMember", "typedMember"):
            _member(d, dims)
        elif name in ("instant", "startDate", "endDate"):
            period[name] = d.text or ""
    if "instant" in period:
        return None, _date(period["instant"], end=True), dims
    if "startDate" in period and "endDate" in period:
        start, end = _date(period["startDate"], end=False), _date(period["endDate"], end=True)
        if start > end:
            raise FactError(
                f"period ends before it starts: {_show(period['startDate'])} "
                f"{_show(period['endDate'])}"
            )
        return start, end, dims
    raise FactError("context has no instant or start and end dates")


def _measures(parent) -> str:
    # "iso4217:USD" -> "USD", "xbrli:shares" -> "shares", "jnj:Segment" -> "Segment"
    found = [
        (m.text or "").strip().rpartition(":")[2] for m in parent.iter() if local(m) == "measure"
    ]
    if not found:
        raise FactError("unit has no measure")
    name = "*".join(found)
    if len(name) > MAX_UNIT:
        raise FactError(f"unit name too long: {_show(name)}")
    return name


def _parse_unit(el) -> str:
    divide = next((c for c in el if local(c) == "divide"), None)
    if divide is None:
        return _measures(el)
    parts = {local(c): _measures(c) for c in divide if local(c)}
    try:
        return parts["unitNumerator"] + "/" + parts["unitDenominator"]
    except KeyError:
        raise FactError("unit divide lacks numerator or denominator") from None


def _words(text: str) -> int:
    t = text.strip().lower()
    if t in _WORDS:
        return _WORDS[t]
    if t in _TENS:
        return _TENS[t]
    ten, _, unit = t.partition("-")
    if ten in _TENS and unit in _WORDS and 0 < _WORDS[unit] < 10:
        return _TENS[ten] + _WORDS[unit]
    raise FactError(f"cannot read number words {_show(text)}")


def _number(text: str, fmt: str | None) -> Decimal:
    """The number in the displayed text, before scale and sign."""
    t = text.strip()
    if len(t) > MAX_NUMBER_TEXT:
        raise FactError(f"number too long: {_show(t)}")
    name = fmt.rpartition(":")[2].replace("-", "").lower() if fmt else None
    if name is None:
        if not _PLAIN.match(t):
            raise FactError(f"not a number: {_show(text)}")
        return Decimal(t)
    if name == "fixedzero":
        return Decimal(0)
    if name == "zerodash":
        if not _DASH.match(t):
            raise FactError(f"not a dash: {_show(text)}")
        return Decimal(0)
    if name == "numwordsen":
        return Decimal(_words(t))
    if name in ("numdotdecimal", "numspacedot"):
        if not _DOT_DECIMAL.match(t):
            raise FactError(f"not a number in format {_show(fmt)}: {_show(text)}")
        return Decimal(re.sub(r"[, \xa0]", "", t))
    if name in ("numcommadecimal", "numspacecomma"):
        if not _COMMA_DECIMAL.match(t):
            raise FactError(f"not a number in format {_show(fmt)}: {_show(text)}")
        return Decimal(re.sub(r"[. \xa0]", "", t).replace(",", "."))
    raise FactError(f"unsupported format {_show(fmt)}")


def _exponent(value: str | None, what: str) -> int:
    """A scale or decimals attribute: a whole number within a sane range."""
    text = (value or "").strip()
    if not re.fullmatch(r"[+-]?\d{1,6}", text) or abs(int(text)) > MAX_EXPONENT:
        raise FactError(
            f"{what} {_show(text)} is not a number from -{MAX_EXPONENT} to {MAX_EXPONENT}"
        )
    return int(text)


def figure(el, block_seq: int, resources: Resources) -> Figure | None:
    """The figure for an ix:nonFraction. None for a nil fact. FactError if not understood."""
    if (el.get(XSI_NIL) or "").lower() in ("true", "1"):
        return None
    concept, context, unit = el.get("name"), el.get("contextRef"), el.get("unitRef")
    if not concept:
        raise FactError("fact has no name")
    if len(concept) > MAX_NAME:
        raise FactError(f"concept name too long: {_show(concept)}")
    start, end, dims = resources.context(context)
    unit = resources.unit(unit)
    try:
        value = _number("".join(el.itertext()), el.get("format"))
        scale = _exponent(el.get("scale"), "scale") if el.get("scale") else 0
        decimals = el.get("decimals")
        decimals = None if decimals in (None, "INF") else _exponent(decimals, "decimals")
        value = value.scaleb(scale)
    except InvalidOperation as e:
        raise FactError(f"bad number: {e}") from None
    sign = el.get("sign")
    if sign == "-":
        value = -value
    elif sign:
        raise FactError(f"unknown sign {_show(sign)}")
    value = Decimal(format(value, "f")) if value else Decimal(0)
    return Figure(
        block_seq=block_seq,
        concept=concept,
        value=value,
        unit=unit,
        period_start=start,
        period_end=end,
        dimensions=dict(dims),
        decimals=decimals,
        method="xbrl",
    )
