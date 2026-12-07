"""
statement.py — read a bank statement and turn every movement into a journal row.

THE STATEMENT DRIVES THE JOURNAL. The bank is the authority on what actually
happened: the date, the amount that really left, and which account it left
from. An invoice only says WHO and WHAT FOR, and that arrives later, in the
matching step.

So every movement becomes a row. Nothing can go missing, which is the whole
point: a scan that fails to read is a row you can still see and fix by hand.

Today it reads the BFA "Consulta de Movimentos" PDF and the BAI statement PDF.
Both have a real text layer, so nothing here guesses - the numbers come out
exactly as printed. When a bank sends Excel instead, add a reader next to
parse_bfa() and parse_bai() and leave the rest alone.
"""
import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

import config
from model import JournalRow, validate_account

# "2026/04/01   812508651   485145018   Transfer Conta a Conta   -100 000,00 AKZ   +257 886,36"
# The trailing "AKZ" is optional: on a long amount it wraps to the next line.
_MOV = re.compile(
    r"^\s*(\d{4})/(\d{2})/(\d{2})\s+(\d+)\s+(\d+)\s+"
    r"(.*?)\s+([-+][\d \.]+,\d{2})(?:\s*AKZ)?(?:\s+([+\-][\d \.]+,\d{2}))?"
)
# a wrapped line carries the rest of the description, and often the saldo too
_TAIL = re.compile(r"\s*[+\-]?[\d \.]*,?\d*\s*AKZ\s*$")
_ACCOUNT_RE = re.compile(r"Conta\s+(\d{10,})")

# BAI prints the account as "123456789 10 001" next to the IBAN.
_BAI_ACCOUNT = re.compile(r"\b(\d{9}) (\d{2}) (\d{3})\b")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_BAI_MONEY = re.compile(r"-?\d{1,3}(?: \d{3})*,\d{2}")


@dataclass(eq=False)       # identity, so it can be used as a dictionary key
class Movement:
    """One line of the bank statement, exactly as printed."""
    txn_date: date
    description: str
    montante: float          # negative = saiu, positive = entrou
    balance: Optional[float] = None
    operation_no: str = ""
    doc_no: str = ""
    line_no: int = 0           # which line of the statement, for the reports

    @property
    def cash_in(self) -> float:
        return round(self.montante, 2) if self.montante > 0 else 0.0

    @property
    def cash_out(self) -> float:
        return round(-self.montante, 2) if self.montante < 0 else 0.0


def _money(s: str) -> float:
    """'-100 000,00' -> -100000.00  (Angolan format: comma is the decimal)"""
    return float(s.replace(" ", "").replace(".", "").replace(",", ".").lstrip("+"))


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.lower()


def _layout_from_words(page, col_width: float = 4.5) -> str:
    """
    Rebuild the page as fixed-width text, the way 'pdftotext -layout' would.

    PyMuPDF's plain get_text() returns the blocks in reading order, which on
    this statement puts the footer first and loses the columns. The words DO
    carry coordinates, so we group them into lines by y and pad each word out
    to its own x. Same result, no extra dependency - pymupdf is already here
    for the invoices.
    """
    text_rows = {}
    for x0, y0, _x1, _y1, word, *_ in page.get_text("words"):
        text_rows.setdefault(round(y0 / 3), []).append((x0, word))

    out = []
    for y in sorted(text_rows):
        text = ""
        for x0, word in sorted(text_rows[y]):
            col = int(x0 / col_width)
            if col > len(text):
                text += " " * (col - len(text))
            elif text:
                text += " "
            text += word
        out.append(text)
    return "\n".join(out)


def pdf_text(path: str) -> str:
    """
    The statement as fixed-width text, columns intact.
    Uses pymupdf (already needed for the invoices). Falls back to the
    pdftotext binary if someone has it installed.
    """
    try:
        import fitz                      # pymupdf
    except ImportError:
        fitz = None
    if fitz is not None:
        doc = fitz.open(path)
        try:
            return "\n".join(_layout_from_words(p) for p in doc)
        finally:
            doc.close()
    try:
        return subprocess.run(["pdftotext", "-layout", path, "-"],
                              capture_output=True, text=True, check=True).stdout
    except (FileNotFoundError, subprocess.CalledProcessError):
        raise SystemExit(
            "\nNao consigo ler o PDF: falta o pymupdf.\n"
            "Corre:  pip install pymupdf\n"
            "(e o mesmo que o main.py ja usa para as facturas)\n")


def account_number(text: str) -> str:
    """The account the statement belongs to, as printed in its header."""
    m = _ACCOUNT_RE.search(text)
    if m:
        return m.group(1)
    m = _BAI_ACCOUNT.search(text)
    return "".join(m.groups()) if m else ""


def is_bai(text: str) -> bool:
    """The BAI statement is recognised by its two date columns.
    Spacing ignored: the BAI Directo layout (April 2026) comes out as 'Data  Valor'."""
    flat = " ".join(text.split())
    return "Data Mov." in flat and "Data Valor" in flat


def parse_bfa(path: str) -> list:
    """Every movement in a BFA 'Consulta de Movimentos' PDF."""
    text = pdf_text(path)
    movs, cur = [], None
    for n, line in enumerate(text.splitlines(), start=1):
        m = _MOV.match(line)
        if m:
            y, mo, d, oper, doc, desc, amt, balance = m.groups()
            cur = Movement(txn_date=date(int(y), int(mo), int(d)),
                           description=" ".join(desc.split()),
                           montante=_money(amt),
                           balance=_money(balance) if balance else None,
                           operation_no=oper, doc_no=doc, line_no=n)
            movs.append(cur)
            continue
        # continuation: the description wrapped onto the next line
        if cur and line.startswith(" " * 20):
            extra = _TAIL.sub("", line).strip()
            if extra and not re.fullmatch(r"[+\-\d \.,]+", extra):
                cur.description += " " + " ".join(extra.split())
    return movs


def _unglue(text: str, balance: float, prev_balance) -> Optional[tuple]:
    """
    'desc...0510000050702-60 000,00' -> ('desc...0510000050702', '-60 000,00').
    The description often ends in digits, so where the amount starts is
    ambiguous: a credit glued to '...91014' as '...9101421 657 894,73' can be
    cut in several places. The running balance settles it: previous saldo +
    amount must give this saldo.
    Without a previous saldo, only a debit (leading '-') is a safe cut.
    """
    cands = [(text[:i].strip(), text[i:]) for i in range(1, len(text))
             if _BAI_MONEY.fullmatch(text[i:]) and text[:i].strip()]
    if prev_balance is not None:
        ok = [c for c in cands if abs(prev_balance + _money(c[1]) - balance) <= 0.01]
        return ok[0] if len(ok) == 1 else None
    debits = [c for c in cands if c[1].startswith("-")]
    return debits[0] if debits else None


def parse_bai(path: str) -> list:
    """
    Every movement in a BAI statement PDF.

    Each row is: Data Mov. | Data Valor | Descritivo | amount | Saldo apos
    movimento. The amount is signed (debits start with '-'). The words-to-
    columns layout used for BFA breaks here, because a description that runs
    long ("FORNECEDOR EXEMPLO LD") lands inside the amount ("-92 944,30"). So
    this reads whole text spans: each cell of the table is one span and
    stays intact.
    """
    try:
        import fitz                      # pymupdf
    except ImportError:
        raise SystemExit(
            "\nNao consigo ler o PDF: falta o pymupdf.\n"
            "Corre:  pip install pymupdf\n")
    movs = []
    doc = fitz.open(path)
    try:
        n = 0
        for page in doc:
            spans = []
            for block in page.get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    for sp in line["spans"]:
                        if sp["text"].strip():
                            spans.append((sp["bbox"][1], sp["bbox"][0], sp["text"].strip()))
            spans.sort()
            # group the spans into table rows by y
            rows, last_y = [], None
            for y, x, t in spans:
                if last_y is None or y - last_y > 2:
                    rows.append([])
                rows[-1].append((x, t))
                last_y = y
            for row in rows:
                n += 1
                texts = [t for _x, t in sorted(row)]
                if len(texts) < 4 or not (_ISO_DATE.fullmatch(texts[0])
                                          and _ISO_DATE.fullmatch(texts[1])):
                    continue
                money = [t for t in texts[2:] if _BAI_MONEY.fullmatch(t)]
                if len(money) == 1 and len(texts) >= 4:
                    # A long description runs into the amount column and the
                    # two come out as ONE span: "ATM-... Loc 0510000050702-60 000,00"
                    # (August 2026: 15 rows, all ATM/TPA/pro-forma payments).
                    balance = money[0]
                    glued = texts[texts.index(balance, 2) - 1]
                    split = _unglue(glued, _money(balance),
                                    movs[-1].balance if movs else None)
                    if split:
                        head, amount = split
                        texts = texts[:texts.index(glued)] + [head, amount, balance]
                        money = [amount, balance]
                if len(money) < 2:
                    continue
                amount, balance = money[-2], money[-1]
                desc = " ".join(texts[2:texts.index(amount, 2)])
                y_, mo, d = texts[0].split("-")
                movs.append(Movement(
                    txn_date=date(int(y_), int(mo), int(d)),
                    description=" ".join(desc.split()),
                    montante=_money(amount), balance=_money(balance), line_no=n))
    finally:
        doc.close()
    return movs


def check_balances(movs: list) -> list:
    """
    The statement proves itself: every saldo must equal the one before it plus
    the movement. If this does not hold we have MISREAD or MISSED a line, and
    a half-read statement must never reach the journal.
    """
    problems = []
    with_balance = [m for m in movs if m.balance is not None]
    for a, b in zip(with_balance, with_balance[1:]):
        expected_amt = round(a.balance + b.montante, 2)
        if abs(expected_amt - b.balance) > 0.01:
            problems.append(
                f"linha {b.line_no} ({b.txn_date}): saldo {a.balance:,.2f} "
                f"{b.montante:+,.2f} dava {expected_amt:,.2f} mas o extracto diz "
                f"{b.balance:,.2f} - faltam movimentos ou a leitura falhou")
    return problems


def opening_balance(movs: list) -> Optional[float]:
    for m in movs:
        if m.balance is not None:
            return round(m.balance - m.montante, 2)
    return None


def classify_movement(mov: Movement) -> tuple:
    """
    An account straight from the bank's own wording, for the movements that
    never have an invoice: charges, internal transfers, cash withdrawals.
    Everything else waits for the matching step.
    -> (conta, motivo, palavras)
    """
    desc = _norm(mov.description)
    for words, account, cause in config.STATEMENT_RULES:
        for p in words:
            target = _norm(p)
            # A SHORT all-letter keyword has to match a whole word. "iva" is
            # three letters and the statement is full of people's names: a
            # salary paid to an employee called Ivan would otherwise book as
            # bank VAT in 34513, silently. Longer keywords keep matching as
            # prefixes, so "levantamento" still catches "levantamentos", and
            # "ca-" is unaffected because it is not all letters.
            end_pos = r"(?![a-z])" if len(target) <= 4 and target.isalpha() else ""
            if re.search(r"(?<![a-z])" + re.escape(target) + end_pos, desc):
                return account, cause, p
    return "", "", ""


def read_salary_net(path: str) -> tuple:
    """
    The month's net salary total from the salary sheet.
    -> (total, problema)    total is None when it cannot be trusted
    Only the total cell and its label are read: no names, no other rows.
    """
    import openpyxl
    try:
        wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    except PermissionError:
        return None, f"nao consigo abrir '{path}' - esta aberto no Excel?"
    except Exception as e:                      # corrupt file, not an xlsx...
        return None, f"nao consegui ler '{path}': {e}"
    try:
        hint = _norm(config.SALARY_SHEET_HINT).lower()
        ws = next((w for w in wb.worksheets if hint in _norm(w.title).lower()),
                  wb.worksheets[0])
        label = _norm(str(ws[config.SALARY_LABEL_CELL].value or "")).lower()
        total = ws[config.SALARY_NET_CELL].value
    finally:
        wb.close()
    if "liquido" not in label:
        return None, (f"{os.path.basename(path)}: {config.SALARY_LABEL_CELL} diz "
                      f"'{label}' e nao 'Salario Liquido' - a folha mudou de "
                      f"formato? nao usei {config.SALARY_NET_CELL}")
    if not isinstance(total, (int, float)) or total <= 0:
        return None, (f"{os.path.basename(path)}: {config.SALARY_NET_CELL} "
                      f"nao tem um total valido ({total!r})")
    return round(float(total), 2), ""


def find_salary_payments(movs: list, net_total: float) -> tuple:
    """
    Is there ONE set of salary-style transfers that adds up to the net total?
    -> (movimentos, nota)   movimentos is [] when there is no safe answer
    """
    pool = []
    for m in movs:
        if m.cash_out <= 0 or classify_movement(m)[0]:
            continue
        desc = _norm(m.description)
        if any(_norm(k) in desc for k in config.SALARY_PAYMENT_KEYWORDS):
            pool.append(m)
    if not pool:
        return [], "nao ha transferencias candidatas a salario neste extracto"
    if len(pool) > config.SALARY_MAX_CANDIDATES:
        return [], (f"{len(pool)} transferencias candidatas (limite "
                    f"{config.SALARY_MAX_CANDIDATES}) - nao procurei")

    pool.sort(key=lambda m: -m.cash_out)
    per = config.SALARY_ROUNDING_PER_PAYMENT
    suffix = [0.0] * (len(pool) + 1)
    for i in range(len(pool) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + pool[i].cash_out
    solutions = []

    def walk(i, chosen, total):
        if len(solutions) > 1:
            return                                  # two answers = ambiguous
        slack = per * max(len(chosen), 1)
        if chosen and abs(total - net_total) <= slack:
            solutions.append(list(chosen))
        if i == len(pool):
            return
        # prune: too much already, or not enough left to ever get there
        if total > net_total + per * len(pool):
            return
        if total + suffix[i] < net_total - per * len(pool):
            return
        chosen.append(pool[i])
        walk(i + 1, chosen, total + pool[i].cash_out)
        chosen.pop()
        walk(i + 1, chosen, total)

    walk(0, [], 0.0)
    if not solutions:
        return [], (f"nenhum conjunto de transferencias soma o liquido "
                    f"{net_total:,.2f} (tolerancia {per:g} por pagamento)")
    if len(solutions) > 1:
        return [], (f"mais de um conjunto de transferencias soma o liquido "
                    f"{net_total:,.2f} - ambiguo, nao classifiquei")
    chosen = sorted(solutions[0], key=lambda m: m.line_no)
    paid = round(sum(m.cash_out for m in chosen), 2)
    diff = round(paid - net_total, 2)
    note = (f"{len(chosen)} transferencias somam {paid:,.2f}; liquido da folha "
            f"{net_total:,.2f}" + (f" (diferenca {diff:+,.2f}, arredondamento)"
                                    if diff else ""))
    return chosen, note


# the direction words say nothing about WHICH transfer it is: BAI writes
# "Transferencia a debito" on one side and "a credito" on the other, which
# shared only half their words
_TRANSFER_SIDE_WORDS = {"debito", "credito"}


def _words(s: str) -> set:
    return set(re.findall(r"[a-z]{3,}", _norm(s))) - _TRANSFER_SIDE_WORDS


def find_internal_transfers(movs: list, other_movs: list) -> list:
    """
    Movements of THIS statement that are the other side of a movement on
    another statement of ours (config: INTERNAL_TRANSFER_*). Same amount with
    the opposite sign, dates close, similar description, neither side caught
    by a statement rule. Each movement pairs once, nearest date first.
    -> [(movimento deste extracto, movimento do outro extracto)]
    """
    def free(m):
        return not classify_movement(m)[0]

    pairs, used = [], set()
    for m in sorted((m for m in movs if free(m)), key=lambda m: m.line_no):
        mine = _words(m.description)
        best = None
        for o in other_movs:
            if o in used or not free(o):
                continue
            if round(m.montante + o.montante, 2) != 0:        # same amount, other sign
                continue
            days = abs((m.txn_date - o.txn_date).days)
            if days > config.INTERNAL_TRANSFER_MAX_DAYS:
                continue
            theirs = _words(o.description)
            shorter = min(len(mine), len(theirs))
            share = len(mine & theirs) / shorter if shorter else 0
            if share < config.INTERNAL_TRANSFER_MIN_SHARED:
                continue
            key = (days, -share)                  # nearest date, then closest wording
            if best is None or key < best[0]:
                best = (key, o)
        if best:
            used.add(best[1])
            pairs.append((m, best[1]))
    return pairs


def link_vat(movs: list) -> dict:
    """
    Each bank charge is followed by its own IVA line. Confirm it by the only
    arithmetic that can: IVA = 14% of the charge just before it.

    -> {indice do movimento IVA: (encargo, nota)}
    """
    rate = config.BANK_VAT_RATE / 100.0
    findings = {}
    for i, m in enumerate(movs):
        if m.cash_out <= 0 or _norm(m.description).strip() not in ("iva",) and \
                not _norm(m.description).startswith("iva "):
            continue
        # search backwards, same day, for the charge this IVA came from
        for j in range(i - 1, max(-1, i - 8), -1):
            previous = movs[j]
            if previous.txn_date != m.txn_date or previous.cash_out <= 0:
                continue
            if abs(round(previous.cash_out * rate, 2) - m.cash_out) <= 1.0:
                findings[i] = (previous,
                              f"IVA de {config.BANK_VAT_RATE:g}% sobre "
                              f"'{previous.description[:34]}' ({previous.cash_out:,.2f})")
                break
        else:
            findings[i] = (None,
                          f"nao encontrei o encargo de que este IVA veio "
                          f"({config.BANK_VAT_RATE:g}% de que valor?) - CONFIRMAR")
    return findings


def to_row(mov: Movement, bank: str, journal: int, chart: dict,
           vat_note: str = "") -> JournalRow:
    """One statement movement -> one journal row, before any invoice is known."""
    account, cause, word = classify_movement(mov)
    reasons = []
    if vat_note:
        reasons.append(vat_note)
    if account:
        kw = f"{word} -> {account} ({cause})"
        if not validate_account(account, chart):
            reasons.append(f"conta {account} nao existe no PGC - ver config.py")
    else:
        account = config.ACC_RECLASSIFY
        kw = f"(sem regra de extracto) -> {account}"
        reasons.append(f"movimento sem factura associada - fica em {account}")

    return JournalRow(
        txn_date=mov.txn_date,
        description=mov.description[:60],
        cash_in=mov.cash_in,
        cash_out=mov.cash_out,
        bank_cx=bank,
        movement_type="",
        entity_nif="",
        invoice_number="",
        invoice_date=None,
        cost_centre="",
        partial=None,
        supplier_vat_amount=None,
        supplier_retention_amount=None,
        journal=journal,
        invoice_type="",
        account=account,
        supplier_vat_account="",
        supplier_retention_account="",
        bank_gl_account=config.BANK_MAP.get(bank, ""),
        keywords_used=kw,
        confidence=0.9 if cause else 0.3,
        review_reason=" | ".join(reasons),
    )


def read(path: str, bank: Optional[str] = None) -> tuple:
    """
    -> (movimentos, banco_cx, problemas)
    banco_cx comes from the account number printed on the statement; the
    argument is only a fallback for a bank we have not mapped yet.
    """
    text = pdf_text(path)
    scan_problems = []
    if not text.strip():
        # a scan (photocopied statements): the vision model reads it, the balances prove it
        import statement_scan
        movs, number, scan_problems = statement_scan.read(path)
    else:
        movs = parse_bai(path) if is_bai(text) else parse_bfa(path)
        number = account_number(text)
    detected = config.ACCOUNT_NUMBERS.get(number)

    # row-to-row breaks are check_balances' job; keep the rest (opening
    # balance, carry-overs, unreadable dates)
    problems = check_balances(movs) + [p for p in scan_problems if " linha " not in p]
    if not movs:
        problems.append("nenhum movimento encontrado - o PDF tem texto?")
    if number and not detected:
        problems.append(
            f"conta '{number}' nao esta em config.ACCOUNT_NUMBERS - "
            f"usei --bank {bank}")
    return movs, (detected or bank), problems
