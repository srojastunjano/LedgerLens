"""SEC Form 4 and 4/A ownership XML to insider trades.

Pure: bytes in, ParsedDocument out. Every transaction or holding row becomes one table block,
shared by one InsiderTrade per reporting owner. Footnotes and remarks become paragraph blocks.
A value the filing leaves blank is None, never 0.
"""

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from lxml import etree

from ledgerlens.models import Block, InsiderTrade, ParsedDocument

TOP_LEVEL = {
    "schemaVersion", "documentType", "periodOfReport", "dateOfOriginalSubmission",
    "notSubjectToSection16", "issuer", "reportingOwner", "aff10b5One", "nonDerivativeTable",
    "derivativeTable", "footnotes", "remarks", "ownerSignature",
}  # fmt: skip
TABLES = {
    "nonDerivativeTable": ("Table I: non-derivative securities", False),
    "derivativeTable": ("Table II: derivative securities", True),
}
ROWS = {
    "nonDerivativeTransaction",
    "nonDerivativeHolding",
    "derivativeTransaction",
    "derivativeHolding",
}
# (label, path below the row), in the order they are written into the block.
FIELDS = [
    ("Security", "securityTitle"),
    ("Conversion or exercise price", "conversionOrExercisePrice"),
    ("Transaction date", "transactionDate"),
    ("Deemed execution date", "deemedExecutionDate"),
    ("Transaction coding", "transactionCoding"),
    ("Transaction form type", "transactionCoding/transactionFormType"),
    ("Transaction code", "transactionCoding/transactionCode"),
    ("Equity swap involved", "transactionCoding/equitySwapInvolved"),
    ("Timeliness", "transactionTimeliness"),
    ("Shares", "transactionAmounts/transactionShares"),
    ("Price per share", "transactionAmounts/transactionPricePerShare"),
    ("Acquired or disposed", "transactionAmounts/transactionAcquiredDisposedCode"),
    ("Exercisable from", "exerciseDate"),
    ("Expires", "expirationDate"),
    ("Underlying security", "underlyingSecurity/underlyingSecurityTitle"),
    ("Underlying shares", "underlyingSecurity/underlyingSecurityShares"),
    ("Shares owned after", "postTransactionAmounts/sharesOwnedFollowingTransaction"),
    ("Ownership", "ownershipNature/directOrIndirectOwnership"),
    ("Nature of ownership", "ownershipNature/natureOfOwnership"),
]  # fmt: skip
# Every element a row may hold: the fields, their parents, and value and footnoteId below them.
KNOWN = {p for _, path in FIELDS for p in (path, path.rpartition("/")[0]) if p} | {
    p + "/" + leaf for _, path in FIELDS for p in (path,) for leaf in ("value", "footnoteId")
}

CODES = set("ACDEFGHIJKLMOPSUVWXZ")  # the SEC transaction codes
_CIK = re.compile(r"^\d{1,10}$")
_DATE = re.compile(r"^(\d{4}-\d{2}-\d{2})(Z|[+-]\d{2}:\d{2})?$")
_FLAGS = {"1": True, "true": True, "0": False, "false": False}


def _text(el) -> str | None:
    """The trimmed text of an element, None if it is missing or blank."""
    text = " ".join("".join(el.itertext()).split()) if el is not None else ""
    return text or None


class _Form4:
    def __init__(self, root):
        self.root = root
        self.blocks = []
        self.trades = []
        self.issues = []
        self.footnotes = {}
        self.footnote_els = {}
        self.owners = []
        self.paths = {}

    # --- anchors, as in the HTML reader: a positional path

    def anchor(self, el) -> str:
        """The absolute XPath of an element. The numbers of all children of a parent are found in
        one pass, so many siblings do not make this quadratic."""
        if el not in self.paths:
            chain = [el]
            while chain[-1].getparent() is not None and chain[-1].getparent() not in self.paths:
                chain.append(chain[-1].getparent())
            if chain[-1].getparent() is None:
                self.paths[chain.pop()] = "/*[1]"
            for node in reversed(chain):
                parent = node.getparent()
                n = 0
                for child in parent:
                    if isinstance(child.tag, str):
                        n += 1
                        self.paths[child] = f"{self.paths[parent]}/*[{n}]"
        return self.paths[el]

    def issue(self, el, message):
        self.issues.append(f"{self.anchor(el)[:100]}: {message[:200]}")

    def add(self, kind, text, el, section, table_data=None) -> int:
        seq = len(self.blocks)
        self.blocks.append(
            Block(
                seq=seq,
                kind=kind,
                section=section,
                anchor=self.anchor(el),
                text=text,
                table_data=table_data,
            )
        )
        return seq

    # --- values

    def decimal(self, el, text) -> Decimal | None:
        if text is None:
            return None
        try:
            value = Decimal(text)
        except InvalidOperation:
            value = None
        if value is None or not value.is_finite():
            self.issue(el, f"not a number: {text!r}")
            return None
        return value

    def date(self, el, text) -> date | None:
        if text is None:
            return None
        m = _DATE.match(text)
        if m:
            try:
                return date.fromisoformat(m.group(1))
            except ValueError:
                pass
        self.issue(el, f"not a date: {text!r}")
        return None

    def choice(self, el, text, allowed, what) -> str | None:
        if text is not None and text not in allowed:
            self.issue(el, f"unknown {what}: {text!r}")
            return None
        return text

    def cik(self, el, text) -> str | None:
        if text is not None and _CIK.match(text):
            return text.zfill(10)
        self.issue(el, f"not a CIK: {text!r}")
        return None

    # --- the document

    def read(self) -> ParsedDocument:
        root = self.root
        for el in root:
            if isinstance(el.tag, str) and el.tag not in TOP_LEVEL:
                self.issue(el, f"unknown element {el.tag!r}")
        issuer = root.find("issuer")
        self.issuer_cik = _text(issuer.find("issuerCik")) if issuer is not None else None
        self.issuer_name = _text(issuer.find("issuerName")) if issuer is not None else None
        if not self.issuer_cik or not _CIK.match(self.issuer_cik) or not self.issuer_name:
            raise ValueError("ownership document without a valid issuer CIK and name")
        self.issuer_cik = self.issuer_cik.zfill(10)
        self.original = None
        sent = root.find("dateOfOriginalSubmission")
        if sent is not None:
            self.original = self.date(sent, _text(sent))
        self.plan = None
        box = root.find("aff10b5One")
        if _text(box) is not None:
            self.plan = _FLAGS.get(_text(box).lower())
            if self.plan is None:
                self.issue(box, f"aff10b5One is {_text(box)!r}")
        for fn in root.findall("footnotes/footnote"):
            id_ = fn.get("id")
            if not id_ or id_ in self.footnotes:
                self.issue(fn, f"footnote id {id_!r} missing or repeated")
            elif _text(fn) is None:
                self.issue(fn, f"footnote {id_} is empty")
            else:
                self.footnotes[id_] = _text(fn)
                self.footnote_els[id_] = fn
        for el in root.findall("reportingOwner"):
            self.read_owner(el)
        if not self.owners:
            self.issue(root, "no usable reporting owner")

        for table, (section, derivative) in TABLES.items():
            for t in root.findall(table):
                for row in t:
                    if not isinstance(row.tag, str):
                        continue
                    if row.tag in ROWS and row.tag.startswith("derivative") == derivative:
                        self.read_row(row, section, derivative)
                    else:
                        self.issue(row, f"unexpected element {row.tag!r} in {table}")
        for id_, text in self.footnotes.items():
            self.add("paragraph", f"{id_}: {text}", self.footnote_els[id_], "Footnotes")
        remarks = root.find("remarks")
        if _text(remarks):
            self.add("paragraph", _text(remarks), remarks, "Remarks")
        return ParsedDocument(
            blocks=self.blocks, figures=[], issues=self.issues, trades=self.trades
        )

    def read_owner(self, el):
        id_ = el.find("reportingOwnerId")
        cik = self.cik(el, _text(id_.find("rptOwnerCik")) if id_ is not None else None)
        name = _text(id_.find("rptOwnerName")) if id_ is not None else None
        if cik is None or name is None:
            return self.issue(
                el, "reporting owner without a CIK or name; its rows are not recorded"
            )
        rel = el.find("reportingOwnerRelationship")
        parts = []
        if rel is not None:
            flags = {}
            for tag in ("isDirector", "isOfficer", "isTenPercentOwner", "isOther"):
                text = (_text(rel.find(tag)) or "0").lower()
                if text not in _FLAGS:
                    self.issue(rel, f"{tag} is {text!r}")
                flags[tag] = _FLAGS.get(text, False)
            title, other = _text(rel.find("officerTitle")), _text(rel.find("otherText"))
            if flags["isDirector"]:
                parts.append("Director")
            if flags["isOfficer"]:
                parts.append(f"Officer ({title})" if title else "Officer")
            if flags["isTenPercentOwner"]:
                parts.append("10% Owner")
            if flags["isOther"]:
                parts.append(f"Other ({other})" if other else "Other")
        self.owners.append((cik, name, "; ".join(parts) or None))

    @staticmethod
    def field_text(el) -> str | None:
        """What a field says: its value element, or for codes and flags its own text."""
        if el is None:
            return None
        value = el.find("value")
        return _text(value) if value is not None else (el.text or "").strip() or None

    def read_row(self, row, section, derivative):
        holding = row.tag.endswith("Holding")
        for el in row.iterdescendants():
            if not isinstance(el.tag, str):
                continue
            below, node = [], el
            while node is not row:
                below.append(node.tag)
                node = node.getparent()
            if "/".join(reversed(below)) not in KNOWN:
                self.issue(el, f"unknown element {el.tag!r}")
        values, cells = {}, []
        for label, path in FIELDS:
            found = row.findall(path)
            if len(found) > 1:
                self.issue(row, f"{path} appears {len(found)} times")
            el = found[0] if found else None
            ids = [f.get("id") for f in el.findall("footnoteId")] if el is not None else []
            text = self.field_text(el)
            values[path] = (el, text)
            if text or ids:
                refs = f"[{', '.join(ids)}]" if ids else None
                cells.append([label, " ".join(filter(None, [text, refs]))])

        data = self.header_rows() + cells
        for id_ in dict.fromkeys(f.get("id") for f in row.iter("footnoteId")):
            if id_ in self.footnotes:
                data.append([f"Footnote {id_}", self.footnotes[id_]])
            else:
                self.issue(row, f"footnote {id_!r} is not defined")
        text = "\n".join(" | ".join(cell) for cell in data)
        seq = self.add("table", text, row, section, table_data={"rows": data})

        def get(path):
            return values[path][1]

        def num(path):
            return self.decimal(*values[path])

        def when(path):
            return self.date(*values[path])

        def pick(path, allowed, what):
            return self.choice(values[path][0], get(path), allowed, what)

        fields = dict(
            security=get("securityTitle"),
            is_derivative=derivative,
            is_holding=holding,
            trade_date=when("transactionDate"),
            code=pick("transactionCoding/transactionCode", CODES, "transaction code"),
            acquired_disposed=pick(
                "transactionAmounts/transactionAcquiredDisposedCode", {"A", "D"}, "A/D code"
            ),
            shares=num("transactionAmounts/transactionShares"),
            price=num("transactionAmounts/transactionPricePerShare"),
            shares_after=num("postTransactionAmounts/sharesOwnedFollowingTransaction"),
            ownership=pick("ownershipNature/directOrIndirectOwnership", {"D", "I"}, "ownership"),
            ownership_nature=get("ownershipNature/natureOfOwnership"),
        )
        if derivative:
            fields |= dict(
                exercise_price=num("conversionOrExercisePrice"),
                expiration_date=when("expirationDate"),
                underlying_security=get("underlyingSecurity/underlyingSecurityTitle"),
                underlying_shares=num("underlyingSecurity/underlyingSecurityShares"),
            )
        for cik, name, relationship in self.owners:
            self.trades.append(
                InsiderTrade(
                    block_seq=seq,
                    issuer_cik=self.issuer_cik,
                    issuer_name=self.issuer_name,
                    insider_name=name,
                    insider_cik=cik,
                    relationship=relationship,
                    plan_10b5_1=self.plan,
                    original_submitted=self.original,
                    **fields,
                )
            )

    def header_rows(self) -> list[list[str]]:
        """What every row says about its filing, so the row reads on its own."""
        root = self.root
        rows = [["Form", _text(root.find("documentType")) or ""]]
        for label, tag in (
            ("Amends filing submitted", "dateOfOriginalSubmission"),
            ("Period of report", "periodOfReport"),
        ):
            if _text(root.find(tag)):
                rows.append([label, _text(root.find(tag))])
        if self.plan is not None:
            rows.append(["Rule 10b5-1 plan box", "Yes" if self.plan else "No"])
        rows.append(["Issuer", f"{self.issuer_name} (CIK {self.issuer_cik})"])
        rows += [
            ["Reporting owner", f"{n} (CIK {c})" + (f", {r}" if r else "")]
            for c, n, r in self.owners
        ]
        return rows


def read_form4(content: bytes) -> ParsedDocument:
    """One block and one InsiderTrade per reporting owner for every transaction or holding row."""
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
        root = etree.fromstring(content, parser)
    except etree.XMLSyntaxError as e:
        raise ValueError(f"not well-formed XML: {e}") from None
    if root.tag != "ownershipDocument":
        raise ValueError(f"not an ownership document: {root.tag!r}")
    return _Form4(root).read()
