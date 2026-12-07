"""
write_upload.py — fill the Access upload workbook (upload_map/new_upload_sheet.xlsx).

What matters about that workbook: the "Upload" sheet is ENTIRELY formulas
reading "Extrato_Tesouraria". So we never write the double-entry legs - we write
the A..T row and the workbook expands it.

Columns the Upload formulas actually read:
    A ID TESOU   B DATA     C DESCRICAO  D ENTRADA  E SAIDA
    H ENTID_NIF  I FACT_NUM J FACT_DATA  K CENTRO_CUSTO  L PARCIAL
    M VALOR IVA FORN   N VALOR RET FORN  O DIARIO  P FACT TIPO
    Q CONTA      T CONTA BANCAX
F (BANCO_CX), G (TIPO_MOVIMENTO), R and S are NOT read by the formulas.

New template (27/11): a row whose CONTA is the NUMBER 32121 books the whole
movement against 32121 (CONTA 6) instead of CONTA 1. Only accounts in class
3 or 4 are booked directly from the statement; every other account (the
invoice's 7x, the 1x of equipment) goes to 32121 here and stays in the
journal, with a comment on Q. The template has no account for the IVA and
retention legs (CHECK = IVA - retention), so M, N, R and S are left blank on
every row: IVA and retention are booked with the invoice. U ("Check NIF vs
32") flags a 32121 row with no NIF.
"""
import os
import shutil

import openpyxl
from openpyxl.comments import Comment
from openpyxl.styles import PatternFill

import config

SHEET = "Extrato_Tesouraria"
# Same warning as in the journal: a NIF we filled in is marked. Access reads
# cells, not comments, so this does not affect the import.
BLUE = PatternFill("solid", start_color="DDEBF7", end_color="DDEBF7")
NIF_COL = 8
INVOICE_NUMBER_COL = 9    # I FACT_NUM
FIRST_ROW = 5          # row 4 holds the headers
DATE_COL, DESC_COL = 2, 3
ACCOUNT_COL = 17       # Q CONTA
CHECK_NIF_COL = 21     # U "Check NIF vs 32" (template formula)
# VALOR IVA FORN, VALOR RET FORN, CONTA IVA FORN, CONTA RET FORN: no leg in
# the new template, always blank (27/11)
BLANK_COLS = (13, 14, 18, 19)
TEMPLATE = "upload_map/new_upload_sheet.xlsx"
DIRECT_CLASSES = ("3", "4")     # booked directly from the statement (27/11)


def upload_account(account):
    """-> (account for column Q, original account if it was replaced).
    A number, because the template tests Q=32121 and "32121" (text) is not equal
    to 32121 in Excel."""
    a = str(account or "").strip()
    if not a:
        return None, None
    if not a.startswith(DIRECT_CLASSES):
        return int(config.ACC_SUPPLIERS), a
    return (int(a) if a.isdigit() else a), None


def _clear_sample_rows(ws):
    """The template comes with rows of another file in Extrato_Tesouraria
    (2,167 rows, Jul-Oct 2026, other banks): out, or we append after them."""
    for row in ws.iter_rows(min_row=FIRST_ROW, max_row=ws.max_row, max_col=CHECK_NIF_COL):
        for cell in row:
            if cell.value is not None:
                cell.value = None
            if cell.comment:
                cell.comment = None


def _finish_row(ws, excel_row):
    """Rules of the new template on a row already written: account to 32121
    when it is not class 3/4, IVA/retention blank, the NIF check formula."""
    q = ws.cell(row=excel_row, column=ACCOUNT_COL)
    acct, original = upload_account(q.value)
    q.value = acct
    if original:
        q.comment = Comment(f"Conta da factura: {original} (no diario). "
                            f"No extracto vai a {config.ACC_SUPPLIERS}.", config.COMMENT_AUTHOR)
    for c in BLANK_COLS:
        ws.cell(row=excel_row, column=c).value = None
    ws.cell(row=excel_row, column=CHECK_NIF_COL).value = (
        f'=+IF(AND(Q{excel_row}=32121, H{excel_row}=""), "Falta NIF", "Ok")')


def _row_values(r):
    """A..T, in the order the sheet expects."""
    return [
        None,                      # A  ID TESOU - o Access atribui
        r.txn_date, r.description, r.cash_in, r.cash_out, r.bank_cx,
        r.movement_type, r.entity_nif, r.invoice_number, r.invoice_date,
        r.cost_centre, r.partial, r.supplier_vat_amount, r.supplier_retention_amount,
        r.journal, r.invoice_type, r.account, r.supplier_vat_account, r.supplier_retention_account,
        r.bank_gl_account,
    ]


def first_free_row(ws) -> int:
    """First row with no DATA and no DESCRICAO - where this month starts."""
    r = FIRST_ROW
    while ws.cell(row=r, column=DATE_COL).value is not None or \
            ws.cell(row=r, column=DESC_COL).value is not None:
        r += 1
    return r


def validate(rows, chart) -> list:
    """
    Checks worth making BEFORE anything reaches Access.

    Note on the workbook's own CHECK column: it is
        (SAIDA-IVA+RET) + IVA + ENTRADA + RET - ENTRADA - RET - SAIDA - RET
    which cancels to zero for ANY input. It can never fail, so it proves
    nothing. These checks are the real ones.
    """
    problems = []
    for i, r in enumerate(rows, start=1):
        who = f"linha {i} ({r.txn_date} {r.description[:30]})"
        if r.cash_in and r.cash_out:
            problems.append(f"{who}: tem ENTRADA e SAIDA ao mesmo tempo")
        if not r.cash_in and not r.cash_out:
            problems.append(f"{who}: nao tem valor nenhum")
        if r.txn_date is None:
            problems.append(f"{who}: sem DATA - o Access recusa")
        if r.account and chart and r.account not in chart:
            problems.append(f"{who}: conta {r.account} nao existe no PGC")
        if r.bank_gl_account and chart and r.bank_gl_account not in chart:
            problems.append(f"{who}: conta bancaria {r.bank_gl_account} nao existe")
        vat = r.supplier_vat_amount or 0
        if vat and r.cash_out and vat > r.cash_out:
            problems.append(f"{who}: IVA {vat:,.2f} maior que a SAIDA {r.cash_out:,.2f}")
        if r.journal not in config.JOURNAL_MAP:
            problems.append(f"{who}: diario {r.journal} desconhecido")
    return problems


def write(rows, template: str, out_xlsx: str, chart=None, append=True) -> dict:
    """
    Copy the workbook and append the rows to Extrato_Tesouraria.
    The original template is never touched; the Upload formulas are preserved
    because we never load with data_only (that would replace them with values).
    """
    d = os.path.dirname(out_xlsx)
    if d:
        os.makedirs(d, exist_ok=True)
    shutil.copy(template, out_xlsx)

    wb = openpyxl.load_workbook(out_xlsx)       # keep_vba not needed for .xlsx
    if SHEET not in wb.sheetnames:
        raise SystemExit(f"'{template}' nao tem a folha '{SHEET}'")
    ws = wb[SHEET]
    _clear_sample_rows(ws)

    start = first_free_row(ws) if append else FIRST_ROW
    for i, r in enumerate(rows):
        excel_row = start + i
        for c, value in enumerate(_row_values(r), start=1):
            cell = ws.cell(row=excel_row, column=c, value=value)
            if c in (2, 10) and value:
                cell.number_format = "DD/MM/YYYY"
            if c in (4, 5, 13, 14):
                cell.number_format = "#,##0.00"
        if getattr(r, "nif_comment", ""):
            target_cell = ws.cell(row=excel_row, column=NIF_COL)
            target_cell.fill = BLUE
            target_cell.comment = Comment(r.nif_comment, config.COMMENT_AUTHOR)
        if getattr(r, "ref_comment", ""):
            target_cell = ws.cell(row=excel_row, column=INVOICE_NUMBER_COL)
            target_cell.fill = BLUE
            target_cell.comment = Comment(r.ref_comment, config.COMMENT_AUTHOR)
        _finish_row(ws, excel_row)

    wb.save(out_xlsx)
    return {"sheet": SHEET, "first_row": start,
            "last_row": start + len(rows) - 1 if rows else start - 1,
            "written": len(rows), "problems": validate(rows, chart or {})}


def _copy_rows(src, head_row: int, template: str, out_xlsx: str, what: str) -> dict:
    """Copy the A..T rows of 'src' (headers in head_row) into a fresh copy of
    the template, with the blue NIF/FACT_NUM cells and their comments, then
    apply the template's rules (_finish_row). Nothing is reclassified.
    'src' is already in memory, so out_xlsx may be the file it came from."""
    head = [c.value for c in src[head_row]][:20]
    d = os.path.dirname(out_xlsx)
    if d:
        os.makedirs(d, exist_ok=True)
    shutil.copy(template, out_xlsx)
    wb = openpyxl.load_workbook(out_xlsx)
    ws = wb[SHEET]
    want = [ws.cell(row=4, column=c).value for c in range(1, 21)]
    if [str(h or "").strip() for h in head] != [str(h or "").strip() for h in want]:
        raise SystemExit(f"'{what}': colunas diferentes da folha de upload")
    _clear_sample_rows(ws)
    start = first_free_row(ws)
    n, problems = 0, []
    for row in src.iter_rows(min_row=head_row + 1, max_col=20):
        if all(c.value in (None, "") for c in row[1:5]):
            continue
        excel_row = start + n
        for c, cell in enumerate(row, start=1):
            out = ws.cell(row=excel_row, column=c, value=None if c == 1 else cell.value)
            if c in (2, 10) and cell.value:
                out.number_format = "DD/MM/YYYY"
            if c in (4, 5, 13, 14):
                out.number_format = "#,##0.00"
            if c in (NIF_COL, INVOICE_NUMBER_COL) and cell.comment:
                out.fill = BLUE
                out.comment = Comment(cell.comment.text, config.COMMENT_AUTHOR)
        _finish_row(ws, excel_row)
        if not (row[3].value or row[4].value):
            problems.append(f"linha {excel_row}: sem valor ({row[2].value})")
        if row[1].value is None:
            problems.append(f"linha {excel_row}: sem DATA - o Access recusa ({row[2].value})")
        n += 1
    wb.save(out_xlsx)
    return {"sheet": SHEET, "first_row": start, "last_row": start + n - 1,
            "written": n, "problems": problems}


def from_journal(journal_xlsx: str, template: str, out_xlsx: str) -> dict:
    """
    Upload sheet for a batch with no statement (CAIXA, SOCIOS), built from the
    journal main.py already wrote (read_invoices.xlsx, Sheet1). Its columns
    A..T are the upload's A..T, so the booked rows are copied as they are (08/11).
    """
    src = openpyxl.load_workbook(journal_xlsx)["Sheet1"]
    return _copy_rows(src, 1, template, out_xlsx, journal_xlsx)


def from_upload(upload_xlsx: str, template: str, out_xlsx: str) -> dict:
    """
    An upload already made, moved to another template (27/11: the Mar-Sep
    uploads to new_upload_sheet.xlsx). The rows are the approved ones, hand
    edits included; nothing is matched again.
    """
    src = openpyxl.load_workbook(upload_xlsx)[SHEET]
    return _copy_rows(src, 4, template, out_xlsx, upload_xlsx)


if __name__ == "__main__":
    # python write_upload.py output/8.Ago/CAIXA/read_invoices.xlsx [...]
    #   -> upload_filled.xlsx next to each journal
    # python write_upload.py --de-upload output/*/*/upload_filled.xlsx
    #   -> each upload rebuilt in place on the current template
    import sys
    args = sys.argv[1:]
    redo = "--de-upload" in args
    for path in [a for a in args if a != "--de-upload"]:
        out = path if redo else os.path.join(os.path.dirname(path), "upload_filled.xlsx")
        try:
            info = (from_upload if redo else from_journal)(path, TEMPLATE, out)
        except PermissionError:
            print(f"   BLOQUEADO (aberto no Excel?): {out}")
            continue
        print(f"{info['written']:>4} linhas -> {out}")
        for p in info["problems"]:
            print(f"     {p}")
