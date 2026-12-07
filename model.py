"""
model.py — data structures + the PGC chart of accounts.
"""
from dataclasses import dataclass, field
from datetime import date
from typing import Optional


@dataclass
class LineItem:
    description: str
    quantity: float = 1.0
    unit_price: float = 0.0
    amount: float = 0.0          # line total, net of VAT
    vat_rate: float = 0.0        # 14.0, 7.0, 5.0, 0.0 ...


@dataclass
class Invoice:
    """Everything we extract from one scanned document."""
    source_file: str
    supplier_name: str
    supplier_nif: Optional[str]
    doc_number: str
    doc_type: str                # "FT", "FR" (fatura/recibo), "RC" ...
    doc_date: Optional[date]
    currency: str = "AKZ"
    lines: list = field(default_factory=list)     # list[LineItem]
    total_net: float = 0.0
    total_vat: float = 0.0
    total_gross: float = 0.0
    retention: float = 0.0
    # The "Resumo IVA" block printed at the foot of certified invoices:
    # [{"rate": 14.0, "net": 8238.60, "vat": 1153.40, "gross": 9392.00}, ...]
    vat_summary: list = field(default_factory=list)
    paid: bool = False           # "PAGO" stamp / Fatura-Recibo
    notes: str = ""

    @property
    def is_multi_vat(self) -> bool:
        return len({l.vat_rate for l in self.lines}) > 1


@dataclass
class JournalRow:
    """One row destined for the treasury journal (columns A..T)."""
    txn_date: Optional[date] = None
    description: str = ""
    cash_in: float = 0.0
    cash_out: float = 0.0
    bank_cx: str = ""
    movement_type: str = ""
    entity_nif: str = ""
    invoice_number: str = ""
    invoice_date: Optional[date] = None
    cost_centre: str = ""
    partial: Optional[int] = None   # left blank: nothing splits any more
    supplier_vat_amount: float = 0.0
    supplier_retention_amount: float = 0.0
    journal: int = 0
    invoice_type: str = ""      # FT / FR / FG / GF ...
    account: str = ""
    supplier_vat_account: str = ""
    supplier_retention_account: str = ""
    bank_gl_account: str = ""
    # --- not part of A..T, used for the review reports ---
    keywords_used: str = ""      # which keyword picked the account, and why
    confidence: float = 1.0
    review_reason: str = ""
    # Set when the supplier is NOT registered in config.SUPPLIERS: the NIF read
    # and the name printed, so main.py can list the suppliers to register.
    unregistered_nif: str = ""
    unregistered_name: str = ""
    # why write_journal left this row out (duplicate, already paid by a bank)
    skip_reason: str = ""
    # Which scan this row came from: "example_invoices_3.pdf#p4". Written to
    # column V of the journal (U stays free for your own notes) so that a row
    # you cannot identify can always be traced back to the page it was read
    # from. Rows that come from the bank statement leave this blank.
    origin: str = ""
    # Set ONLY when the NIF in ENTID_NIF is not the one on the paper - we
    # filled it in because the scan could not read it, or replaced one we
    # could see was wrong. Becomes a comment on the H cell, because a NIF we
    # invented should never look the same as a NIF we read.
    nif_comment: str = ""
    # Same idea for FACT_NUM: set ONLY when we rewrote the series of the
    # reference because it was one character off one already seen.
    ref_comment: str = ""

    @property
    def needs_review(self) -> bool:
        return bool(self.review_reason)


def load_chart(path: str = "chart_of_accounts.txt") -> dict:
    """Load the PGC chart of accounts -> {code: description}."""
    chart = {}
    with open(path, encoding="utf-8", errors="replace") as f:
        next(f, None)                       # skip the CONTA5/CONTA5DESC header
        for line in f:
            parts = line.rstrip("\r\n").split("\t")
            if len(parts) >= 2 and parts[0].strip():
                chart[parts[0].strip()] = parts[1].strip()
    return chart


def validate_account(code: str, chart: dict) -> bool:
    """Never let an invented account code reach the journal."""
    return code in chart
