"""
write_journal.py — append classified rows to the treasury journal xlsx.

Guarantees:
  * The original file is never modified. We copy, then append.
  * DUPLICATES ARE BLOCKED. Any invoice whose FACT_NUM already exists in the
    journal is skipped. (The first journal it ran on already held one of the
    invoices, so without this the tool would have booked it a second time.)
  * Rows needing attention get a yellow CONTA cell; the DATA stays clean so
    Access imports it unchanged.
  * A supplier missing from config.SUPPLIERS gets an orange NIF cell with a
    comment - the account is used, the supplier still has to be registered.
"""
import csv
import os
import re
import shutil

import openpyxl

import config
from openpyxl.comments import Comment
from openpyxl.styles import Font, PatternFill

COLUMNS = [
    "ID TESOU", "DATA", "DESCRICAO", "ENTRADA", "SAIDA", "BANCO_CX",
    "TIPO_MOVIMENTO", "ENTID_NIF", "FACT_NUM", "FACT_DATA", "CENTRO_CUSTO",
    "PARCIAL", "VALOR IVA FORN", "VALOR RET FORN ", "DIARIO", "FACT TIPO",
    "CONTA", "CONTA IVA FORN", "CONTA RET FORN", "CONTA BANCAX",
]

YELLOW = PatternFill("solid", start_color="FFF2CC", end_color="FFF2CC")
# A NIF that WE assigned must never look the same as one that was read. Blue,
# not yellow: yellow already means "the account needs review", and this is
# something else - the account can be spot on and the NIF our invention.
BLUE = PatternFill("solid", start_color="DDEBF7", end_color="DDEBF7")
# The supplier is not in config.SUPPLIERS. The account may well be right (the
# line keywords found it); the cell only says "register this supplier".
ORANGE = PatternFill("solid", start_color="FCE4D6", end_color="FCE4D6")
NIF_COL = 8         # H ENTID_NIF
ACCOUNT_COL = 17      # Q
INVOICE_NUMBER_COL = 9    # I
# Where the row was read from, e.g. "example_invoices_3.pdf#p4". Deliberately
# V and not U: U is where you write your own notes by hand, and nothing here
# should ever overwrite those. Access only reads A..T, so V is invisible to it.
ORIGIN_COL = 22     # V


def _norm_ref(v) -> str:
    """Normalise an invoice reference for comparison: 'FT FA12026/114' -> 'FTFA12026/114'."""
    return "".join(str(v or "").upper().split())


DATE_COL = 2         # B
DESCRIPTION_COL = 3    # C
CASH_OUT_COL = 5        # E


def _fallback_key(txn_date, description, cash_out) -> str:
    """
    Duplicate key for a row that has NO invoice reference (illegible scan).
    Date + description + value; if the date is unreadable too, description +
    value alone. Weaker than a FACT_NUM, but it still catches the same scan
    being processed twice.
    """
    d = txn_date.strftime("%Y-%m-%d") if hasattr(txn_date, "strftime") else str(txn_date or "")
    desc = " ".join(str(description or "").upper().split())
    try:
        val = f"{float(cash_out or 0):.2f}"
    except (TypeError, ValueError):
        val = str(cash_out or "")
    return f"{d}|{desc}|{val}"


def existing_fallback_keys(path: str) -> set:
    """Fallback keys of the rows already in the journal that carry no FACT_NUM."""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    keys = set()
    for r in range(2, ws.max_row + 1):
        ref = ws.cell(row=r, column=INVOICE_NUMBER_COL).value
        if ref and str(ref).strip():
            continue
        desc = ws.cell(row=r, column=DESCRIPTION_COL).value
        cash_out = ws.cell(row=r, column=CASH_OUT_COL).value
        if desc or cash_out:
            keys.add(_fallback_key(ws.cell(row=r, column=DATE_COL).value, desc, cash_out))
    wb.close()
    return keys


def known_refs_by_supplier(path: str) -> dict:
    """{supplier NIF: {references already booked}} - feeds the 1-character check."""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    out = {}
    for r in range(2, ws.max_row + 1):
        nif = ws.cell(row=r, column=8).value          # H = ENTID_NIF
        ref = ws.cell(row=r, column=INVOICE_NUMBER_COL).value
        if nif and ref:
            out.setdefault(str(nif).strip(), set()).add(_norm_ref(ref))
    wb.close()
    return out


def refs_in_upload(path: str) -> dict:
    """
    {FACT_NUM: BANCO_CX} of the invoices a RECONCILED upload sheet books.
    Only invoices matched to a movement reach that sheet, so these are the
    ones a bank statement already paid: booking them again from caixa would
    book them twice. An invoice that was in the bank batch but never matched
    a movement is not there, and stays bookable here.
    """
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb["Extrato_Tesouraria"] if "Extrato_Tesouraria" in wb.sheetnames else wb.active
    out = {}
    for row in ws.iter_rows(values_only=True):
        if len(row) < INVOICE_NUMBER_COL:
            continue
        ref = _norm_ref(row[INVOICE_NUMBER_COL - 1])
        if ref and ref not in ("N/A", "NA", "-", "FACT_NUM"):
            out[ref] = str(row[5] or "?")          # F = BANCO_CX
    wb.close()
    return out


def existing_refs(path: str) -> set:
    """Every FACT_NUM already booked in the journal."""
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb.active
    refs = set()
    for r in range(2, ws.max_row + 1):
        v = ws.cell(row=r, column=INVOICE_NUMBER_COL).value
        if v and str(v).strip().upper() not in ("N/A", "NA", "-"):
            refs.add(_norm_ref(v))
    wb.close()
    return refs


def _row_values(r):
    return [
        None,                       # ID TESOU — left for Access to assign
        r.txn_date, r.description, r.cash_in, r.cash_out, r.bank_cx,
        r.movement_type, r.entity_nif, r.invoice_number, r.invoice_date, r.cost_centre,
        r.partial, r.supplier_vat_amount, r.supplier_retention_amount, r.journal, r.invoice_type,
        r.account, r.supplier_vat_account, r.supplier_retention_account, r.bank_gl_account,
    ]


def add_sheet(wb, title: str, header: list, values: list):
    """
    An extra sheet AFTER the journal. The journal stays the first (active)
    sheet: load_invoices, the duplicate checks and the column-X notes all read
    wb.active.
    """
    if title in wb.sheetnames:
        del wb[title]
    ws = wb.create_sheet(title)
    ws.append(header)
    for v in values:
        ws.append(v)
    for c in ws[1]:
        c.font = Font(bold=True)
    for row in ws.iter_rows(min_row=2):
        for c in row:
            if isinstance(c.value, float):
                c.number_format = "#,##0.00"
            elif hasattr(c.value, "strftime"):
                c.number_format = "DD/MM/YYYY"
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for col in ws.columns:
        width = max(len(str(c.value or "")) for c in col)
        ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 8), 60)


def split_page_groups(items, ref_of, origin_of, total_of) -> list:
    """
    Groups of items read from consecutive pages of the same file with the same
    document number but different totals: one invoice split over pages.
    -> [[item, ...] sorted by page, ...]; the last item carries the total.
    """
    groups = {}
    for it in items:
        ref = _norm_ref(ref_of(it))
        m = re.match(r"(.*)#p(\d+)$", origin_of(it) or "")
        if ref and m:
            groups.setdefault((ref, m.group(1)), []).append((int(m.group(2)), it))
    out = []
    for group in groups.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda t: t[0])
        pages = [p for p, _it in group]
        if any(b - a != 1 for a, b in zip(pages, pages[1:])):
            continue                    # not adjacent: a real duplicate, or not ours
        if len({round(total_of(it), 2) for _p, it in group}) == 1:
            continue                    # same total: the ordinary duplicate check handles it
        out.append([it for _p, it in group])
    return out


def _earlier_pages(rows) -> set:
    """
    One invoice over two pages: the model reads each page as an invoice, with
    the same number but a different total, and the first page's total is
    usually a running subtotal: one invoice read 584,270.11 on its first page
    and 591,930.91 on the second (the bank paid 591,930.91); another 580,000
    and 1,000,000 (paid 1,000,000).
    Same file, consecutive pages, same number, different totals -> the LAST
    page carries the total. The earlier pages are left out and the kept row
    is flagged. -> {id(row) of the earlier pages}
    """
    earlier = set()
    # Pages already skipped (PAGE_CORRECTIONS) stay out: a skipped rescan of the
    # same pages would make the real pair non-adjacent (pages 17-18 vs the
    # rescan's 52-53).
    live = [r for r in rows if not r.skip_reason]
    for group in split_page_groups(live, lambda r: r.invoice_number,
                                   lambda r: r.origin, lambda r: r.cash_out):
        first, last = group[0], group[-1]
        last_p = last.origin.rsplit("#", 1)[1]
        for r in group[:-1]:
            earlier.add(id(r))
            r.skip_reason = (f"IGNORADA: pagina anterior da mesma factura - "
                             f"o total ({last.cash_out:,.2f}) esta em #{last_p}")
        last.review_reason = "; ".join(filter(None, [
            last.review_reason,
            f"factura em {len(group)} paginas: usei o total da ultima (#{last_p}) e "
            f"as linhas de todas; #{first.origin.rsplit('#', 1)[1]} dizia "
            f"{first.cash_out:,.2f} - CONFIRMAR"]))
    return earlier


def write(rows, template: str, out_xlsx: str, out_review: str, allow_duplicates=False,
          paid_by_bank=None, extra_sheets=None):
    """
    Returns (written, flagged, skipped, blocked). skipped holds duplicates of
    the journal AND invoices in paid_by_bank ({FACT_NUM: BANCO_CX}, from
    refs_in_upload); each skipped row carries its reason in skip_reason.
    The journal gets a "Revisao" sheet (same rows as review.csv) plus any
    extra_sheets: [(title, header, rows)].
    """
    paid_by_bank = paid_by_bank or {}
    for p in (out_xlsx, out_review):
        d = os.path.dirname(p)
        if d:
            os.makedirs(d, exist_ok=True)
    shutil.copy(template, out_xlsx)
    already = set() if allow_duplicates else existing_refs(out_xlsx)
    already_blank = set() if allow_duplicates else existing_fallback_keys(out_xlsx)

    to_write, skipped, blocked = [], [], []
    earlier = set() if allow_duplicates else _earlier_pages(rows)
    for r in rows:
        ref = _norm_ref(r.invoice_number)
        key = _fallback_key(r.txn_date, r.description, r.cash_out)
        # a number taken from the AGT list replaced the one read; the bank's
        # upload may carry either, so both are looked up (an invoice paid by
        # a bank came back into cash under the list's spelling)
        refs = [x for x in (ref, _norm_ref(getattr(r, "number_read", ""))) if x]
        bank_ref = next((x for x in refs if x in paid_by_bank
                         and paid_by_bank[x] != r.bank_cx), None)
        if id(r) in earlier or r.skip_reason:
            skipped.append(r)          # skip_reason set by _earlier_pages or main.py
        elif "VALOR ZERO" in (r.review_reason or ""):
            blocked.append(r)          # never book a row worth nothing
        elif bank_ref:
            r.skip_reason = (f"IGNORADA: ja paga pelo banco {paid_by_bank[bank_ref]} "
                             f"(emparelhada no extracto) - nao se lanca em {r.bank_cx}")
            skipped.append(r)
        elif any(x in already for x in refs):
            r.skip_reason = "IGNORADA: esta factura ja existe no diario (duplicado)"
            skipped.append(r)
        elif not ref and key in already_blank:
            r.skip_reason = "IGNORADA: esta factura ja existe no diario (duplicado)"
            skipped.append(r)          # illegible scan already booked
        else:
            to_write.append(r)
            if ref:
                already.add(ref)
            else:
                already_blank.add(key)

    wb = openpyxl.load_workbook(out_xlsx)
    ws = wb.active

    start = ws.max_row + 1
    while start > 2 and all(ws.cell(row=start - 1, column=c).value in (None, "")
                            for c in range(1, len(COLUMNS) + 1)):
        start -= 1

    if not ws.cell(row=1, column=ORIGIN_COL).value:
        ws.cell(row=1, column=ORIGIN_COL, value="ORIGEM")

    flagged = 0
    for i, r in enumerate(to_write):
        excel_row = start + i
        for c, value in enumerate(_row_values(r), start=1):
            cell = ws.cell(row=excel_row, column=c, value=value)
            if c in (2, 10) and value:
                cell.number_format = "DD/MM/YYYY"
            if c in (4, 5, 13, 14):
                cell.number_format = "#,##0.00"
        if r.origin:
            ws.cell(row=excel_row, column=ORIGIN_COL, value=r.origin)
        if r.nif_comment:
            target_cell = ws.cell(row=excel_row, column=NIF_COL)
            target_cell.fill = BLUE
            target_cell.comment = Comment(r.nif_comment, config.COMMENT_AUTHOR)
        if r.ref_comment:
            target_cell = ws.cell(row=excel_row, column=INVOICE_NUMBER_COL)
            target_cell.fill = BLUE
            target_cell.comment = Comment(r.ref_comment, config.COMMENT_AUTHOR)
        if r.unregistered_nif or r.unregistered_name:
            target_cell = ws.cell(row=excel_row, column=NIF_COL)
            how = (f"sem conta, ficou em {config.ACC_RECLASSIFY}"
                   if r.account == config.ACC_RECLASSIFY
                   else f"conta {r.account} encontrada pelas palavras-chave")
            note = (f"Fornecedor nao registado: {r.unregistered_name or '(sem nome)'} "
                    f"({how}). Registar em config.SUPPLIERS.")
            if r.nif_comment:       # a NIF we filled stays blue: that matters more
                target_cell.comment = Comment(f"{r.nif_comment}\n{note}", config.COMMENT_AUTHOR)
            else:
                target_cell.fill = ORANGE
                target_cell.comment = Comment(note, config.COMMENT_AUTHOR)
        if r.needs_review:
            ws.cell(row=excel_row, column=ACCOUNT_COL).fill = YELLOW
            flagged += 1

    # The review list: in review.csv AND as a sheet of the journal, so it can
    # be read next to the rows it talks about. Same rows, same order.
    review = []      # (linha, row, confianca, porque)
    for i, r in enumerate(to_write):
        if r.needs_review:
            review.append((start + i, r, f"{r.confidence:.0%}", r.review_reason))
    for r in skipped:
        review.append(("-", r, "-", r.skip_reason))
    for r in blocked:
        review.append(("NAO LANCADA", r, f"{r.confidence:.0%}", r.review_reason))
    review_header = ["LINHA_EXCEL", "ORIGEM", "FORNECEDOR_NIF", "FACTURA",
                     "VALOR", "CONTA_SUGERIDA", "CONFIANCA", "PALAVRAS_CHAVE",
                     "PORQUE_REVER"]

    sheets = [("Revisao", review_header,
               [[line, r.origin, r.entity_nif, r.invoice_number, r.cash_out,
                 r.account, conf, r.keywords_used, why]
                for line, r, conf, why in review])]
    sheets += list(extra_sheets or [])
    for title, header, values in sheets:
        add_sheet(wb, title, header, values)

    wb.save(out_xlsx)

    with open(out_review, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(review_header)
        for line, r, conf, why in review:
            w.writerow([line, r.origin, r.entity_nif, r.invoice_number,
                        f"{r.cash_out:,.2f}", r.account, conf, r.keywords_used, why])

    return len(to_write), flagged, skipped, blocked
