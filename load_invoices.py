"""Rebuild invoice JournalRows from a journal xlsx the invoice pipeline made,
so matching can be re-run without paying to scan the PDFs again."""
import openpyxl
from model import JournalRow


def load(path: str, header_row: int = 1) -> list:
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    rows = []
    for r in range(header_row + 1, ws.max_row + 1):
        g = lambda c: ws.cell(row=r, column=c).value
        if not g(5) and not g(4):
            continue
        d = g(2); fd = g(10)
        rows.append(JournalRow(
            txn_date=d.date() if hasattr(d, "date") else d,
            description=str(g(3) or ""), cash_in=float(g(4) or 0),
            cash_out=round(float(g(5) or 0), 2), bank_cx=str(g(6) or ""),
            movement_type=str(g(7) or ""), entity_nif=str(g(8) or ""),
            invoice_number=str(g(9) or ""),
            invoice_date=fd.date() if hasattr(fd, "date") else fd,
            cost_centre=str(g(11) or ""), partial=g(12),
            supplier_vat_amount=float(g(13)) if g(13) else None,
            supplier_retention_amount=float(g(14)) if g(14) else None,
            journal=g(15), invoice_type=str(g(16) or ""), account=str(g(17) or ""),
            supplier_vat_account=str(g(18) or ""), supplier_retention_account=str(g(19) or ""),
            bank_gl_account=str(g(20) or ""),
            # V = ORIGEM (which scan this came from). Blank on journals made
            # before that column existed; re-run main.py to fill it in.
            origin=str(g(22) or ""),
        ))
    wb.close()
    return rows
