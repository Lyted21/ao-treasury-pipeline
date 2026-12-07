#!/usr/bin/env python3
"""
anonymise.py — strip the PERSONAL data out of the output files before sharing.

    python anonymise.py output/                   everything in output/
    python anonymise.py output/reconciliation.csv  one file

Writes anonymised copies to output/anon/, which is the folder you share. The
originals are never touched.

WHAT THIS DOES NOT HIDE, DELIBERATELY
  Company names and company NIFs. They are printed on every invoice, they
  sit in AGT's systems, and anyone who wanted them could get them. Hiding
  them costs us the ability to write classification rules - "SUPERMERCADO X
  -> 7282" is unwriteable against "FORNECEDOR_07" - and buys no real protection.
  Line items, amounts, dates, accounts, keywords, review reasons, ORIGEM and
  invoice numbers stay for the same reason: every rule is written against
  them, and an anonymised file that drops them is safe and useless.

WHAT IT HIDES
  people's names      -> PESSOA_01, in BANK descriptions, where the salary
                         lines carry an employee's name next to their pay
  individual NIFs     -> NIF_PESSOA_01. An Angolan company NIF is ten digits;
                         an individual's is their BI (001234567LA041), and
                         that identifies a person, not a business
  bank accounts       -> CONTA_BANCARIA_1 (account numbers and IBANs). Not
                         secret exactly, but it is what enables payment
                         fraud, and no rule needs it
  balances            -> (saldo oculto). Set HIDE_BALANCES = False to keep
                         them; they are company data, but unlike a NIF they
                         are not lying in anybody's bin

The name map lives in output/_anon_map.json, OUTSIDE the shared folder, so
you can look up who PESSOA_01 is and nobody else can. Never send that file.
"""
import csv
import json
import os
import re
import shutil
import sys
import unicodedata

MAP_PATH = os.path.join("output", "_anon_map.json")
OUT_DIR = os.path.join("output", "anon")

HIDE_BALANCES = True

# EMPLOYEES, not suppliers. A sole trader who trades under their own name
# is a supplier, and their trading name is
# printed on every invoice they hand out. Hiding it protects nobody and costs
# us the ability to write rules. Staff are different: their name sits next to
# their pay, and that pairing is nobody else's business.
#
# Leave empty and salary lines are still masked by the personnel-row rule
# below. Fill it in when a payment to a member of staff is worded in a way
# that rule cannot spot - a plain transfer with no "salario" in it.
EMPLOYEES = []

# Words that legitimately appear in a bank description. ANY other word in a
# bank line is treated as a name and replaced. A whitelist, not a blacklist:
# over-redacting a street name is harmless, missing an employee is not.
VOCABULARY = {
    "iva", "ca", "transfer", "transferencia", "conta", "a", "de", "da", "do",
    "das", "dos", "e", "o", "os", "as", "em", "no", "na", "por", "para", "com",
    "despesas", "despesa", "transfencia", "caixa", "levantamento",
    "levantamentos", "comissao", "manutencao", "servico", "servicos",
    "especial", "salario", "salarios", "ordenado", "vencimento",
    "remuneracao", "remuneracoes", "subsidio", "subsidios", "subsidos",
    "pagamento", "pagamentos", "compras", "compra", "atrasados", "atrasado",
    "devolucao", "erro", "pgt", "stc", "npc", "atm", "balcao", "credito",
    "debito", "juros", "multa", "imposto", "taxa", "seguro", "seguros",
    "aluguer", "renda", "lda", "sa", "su", "limitada",
    "janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho",
    "agosto", "setembro", "outubro", "novembro", "dezembro",
    "jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out",
    "nov", "dez",
}

# An individual's NIF is their BI: 001234567LA041, 007654321LS042. A company's
# is ten plain digits. Only the first kind identifies a person.
# Our own companies' names are not people either.
import config  # noqa: E402
VOCABULARY |= {w for c in config.COMPANIES.values()
               for w in re.findall(r"[a-z0-9]+", c.get("OUR_NAME", "").lower())}
_INDIVIDUAL_NIF = re.compile(r"\b\d{6,9}[A-Z]{1,2}\d{3}\b")
# 14+ digits: the bank's own account number is 14. Thirteen is an EAN barcode,
# and those sit inside grocery line items ("INFUSAO PINGO DOCE C (5% 5601...)").
_BANK_ACCOUNT = re.compile(r"\b\d{14,}\b")
_IBAN = re.compile(r"\bAO\d{2}[\dA-Z]{10,}\b", re.I)
_WORD = re.compile(r"[A-Za-zÀ-ÿ]{2,}")
_BALANCE = re.compile(r"^(\s*saldo[^0-9\-+]*)([-+]?[\d ., ]+)$", re.I)

# Header labels are not data: ENTID_NIF must not become a pseudonym.
HEADERS = {
    "ID TESOU", "DATA", "DESCRICAO", "ENTRADA", "SAIDA", "BANCO_CX",
    "TIPO_MOVIMENTO", "ENTID_NIF", "FACT_NUM", "FACT_DATA", "CENTRO_CUSTO",
    "PARCIAL", "VALOR IVA FORN", "VALOR RET FORN", "DIARIO", "FACT TIPO",
    "CONTA", "CONTA IVA FORN", "CONTA RET FORN", "CONTA BANCAX", "ORIGEM",
    "TIPO", "LINHA_EXCEL", "VALOR", "FACTURA", "METODO", "PORQUE_REVER",
}


def _norm(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


# One alternation instead of a sub per name: this runs on every cell of a
# 3.000-row workbook, and separate passes made it take minutes.
# Longest first, so a full name wins over the surname alone.
_RE_EMPLOYEES = re.compile("|".join(re.escape(n) for n in
                                   sorted(EMPLOYEES, key=len, reverse=True)),
                           re.IGNORECASE) if EMPLOYEES else None


class NameMap:
    """Stable pseudonyms, kept on disk so two runs agree with each other."""

    def __init__(self, path=MAP_PATH):
        self.path = path
        self.d = {"person": {}, "person_nif": {}, "account": {}}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.d.update(json.load(f))
            except (json.JSONDecodeError, OSError):
                pass        # a broken map starts a new one, it never stops the run

    def _pseudo(self, kind, value, template):
        value = str(value).strip()
        if not value:
            return value
        table = self.d.setdefault(kind, {})
        if value not in table:
            table[value] = template.format(len(table) + 1)
        return table[value]

    def person(self, v):
        return self._pseudo("person", _norm(v).title(), "PESSOA_{:02d}")

    def person_nif(self, v):
        return self._pseudo("person_nif", v, "NIF_PESSOA_{:02d}")

    def account(self, v):
        return self._pseudo("account", v, "CONTA_BANCARIA_{}")

    def save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.d, f, ensure_ascii=False, indent=1)


def clean(text, names, mask_names=False, bank_line=False):
    """
    Identifiers go always; names only where asked, because an invoice line
    item is a product description, not a person.
    """
    if text is None or not isinstance(text, str):
        return text
    out = text

    if _RE_EMPLOYEES is not None and _RE_EMPLOYEES.search(out):
        out = _RE_EMPLOYEES.sub(lambda m: names.person(m.group(0)), out)
    # a listed employee's surname on its own still identifies them
    if bank_line and _RE_EMPLOYEE_TOKENS is not None:
        out = _RE_EMPLOYEE_TOKENS.sub(lambda m: names.person(m.group(0)), out)
    out = _IBAN.sub(lambda m: names.account(m.group(0)), out)
    out = _BANK_ACCOUNT.sub(lambda m: names.account(m.group(0)), out)
    out = _INDIVIDUAL_NIF.sub(lambda m: names.person_nif(m.group(0)), out)

    if mask_names:
        def swap(m):
            w = m.group(0)
            if _norm(w) in VOCABULARY or w.startswith(("NIF", "PESSOA",
                                                       "CONTA")):
                return w
            return names.person(w)
        out = _WORD.sub(swap, out)
    return out


# Where salaries are booked. A bank line hitting one of these is a payment to
# a person, and the description carries their name.
PERSONNEL_ACCOUNTS = {"3611", "3612", "3621", "3622", "3631"}
PERSONNEL_WORDS = ("salario", "ordenado", "vencimento", "remuneracao",
                   "subsid", "adiantamento", "ferias", "gratificacao")

# Every word of every listed employee, so a surname on its own is caught too.
# Particles are dropped - masking "de" or "da" would shred the statement.
_PARTICLES = {"de", "da", "do", "das", "dos", "e", "para", "com"}
EMPLOYEE_TOKENS = sorted(
    {w for n in EMPLOYEES for w in re.findall(r"[A-Za-zÀ-ÿ]+", n)
     if len(w) >= 4 and w.lower() not in _PARTICLES},
    key=len, reverse=True)
_RE_EMPLOYEE_TOKENS = re.compile(
    r"(?<![A-Za-zÀ-ÿ])(" + "|".join(re.escape(w) for w in EMPLOYEE_TOKENS) + r")",
    re.IGNORECASE) if EMPLOYEE_TOKENS else None


def is_bank_row(origin, invoice_no):
    """A row with no ORIGEM and no invoice number came from the statement."""
    return not str(origin or "").strip() and not str(invoice_no or "").strip()


def is_personnel_row(account, description):
    """
    Is this bank line a payment to a PERSON?

    Only these get the blunt whitelist treatment. Masking every unrecognised
    word in every bank line destroyed things worth keeping: the RESUMO block
    became 'PESSOA_02: PESSOA_032_maio', and the bank's own transaction codes
    went with it. The street names in CA- withdrawals are BFA branch
    addresses, not people - hiding them protected nobody and cost us the
    ability to write rules.
    """
    if str(account or "").strip() in PERSONNEL_ACCOUNTS:
        return True
    d = _norm(description)
    return any(w in d for w in PERSONNEL_WORDS)


def clean_csv(src, dst, names):
    with open(src, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f, delimiter=";"))
    if not rows:
        return 0
    header = rows[0]
    idx = {name: i for i, name in enumerate(header)}
    i_org, i_inv, i_desc = idx.get("ORIGEM"), idx.get("FACTURA"), idx.get("DESCRICAO")

    out = [header]
    for row in rows[1:]:
        if not row:
            continue
        def get(i):
            return row[i] if i is not None and i < len(row) else ""
        kind = (row[0] or "").strip().upper() if row else ""
        # RESUMO rows are the terminal report, not a statement line
        bank = kind != "RESUMO" and is_bank_row(get(i_org), get(i_inv))
        staff = bank and is_personnel_row(get(idx.get("CONTA")), get(i_desc))
        out.append([clean(cell, names, mask_names=(staff and i == i_desc),
                          bank_line=(bank and i == i_desc))
                    for i, cell in enumerate(row)])

    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    with open(dst, "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f, delimiter=";").writerows(out)
    return len(out) - 1


def clean_txt(src, dst, names):
    with open(src, encoding="utf-8") as f:
        lines = f.read().splitlines()
    out = []
    for line in lines:
        m = _BALANCE.match(line)
        if m and HIDE_BALANCES:
            out.append(f"{m.group(1)}(saldo oculto)")
            continue
        out.append(clean(line, names))
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    with open(dst, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    return len(out)


# Journal / Upload columns, 1-based: C DESCRICAO, I FACT_NUM, V ORIGEM
COL_DESC, COL_INVOICE, COL_ACCOUNT, COL_ORIGIN = 3, 9, 17, 22

# Only these sheets have that layout. "Upload" does NOT: it is formulas, and
# its column H pulls FACT TIPO, not a NIF.
LAYOUT_SHEETS = {"extrato_tesouraria", "sheet1", "folha1", "diario",
                 "read_invoices"}


def clean_xlsx(src, dst, names):
    import openpyxl
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    shutil.copy(src, dst)
    wb = openpyxl.load_workbook(dst)
    changed = 0
    for n, ws in enumerate(wb.worksheets):
        # the journal has one unnamed sheet; the Upload book names its own
        has_layout = (_norm(ws.title) in LAYOUT_SHEETS
                      or (len(wb.worksheets) == 1 and n == 0))
        for row in ws.iter_rows():
            bank = False
            if has_layout and len(row) >= COL_ORIGIN:
                bank = is_bank_row(row[COL_ORIGIN - 1].value,
                                   row[COL_INVOICE - 1].value)
            for cell in row:
                v = cell.value
                # A FORMULA IS NEVER PERSONAL DATA AND MUST NEVER BE REWRITTEN.
                # The Upload sheet is nothing but formulas reading
                # Extrato_Tesouraria; anonymise that sheet and Upload follows
                # on its own when Excel recalculates.
                if not isinstance(v, str) or v.startswith("="):
                    continue
                if v.strip().upper() in HEADERS:
                    continue
                bank_desc = (bank and has_layout
                                 and cell.column == COL_DESC)
                new = clean(v, names,
                            mask_names=(bank_desc and is_personnel_row(
                                row[COL_ACCOUNT - 1].value if len(row) >= COL_ACCOUNT
                                else "", v)),
                            bank_line=bank_desc)
                if new != v:
                    cell.value = new
                    changed += 1
    wb.save(dst)
    return changed


READERS = {".csv": clean_csv, ".txt": clean_txt,
           ".xlsx": clean_xlsx, ".xlsm": clean_xlsx}


def main():
    target = sys.argv[1] if len(sys.argv) > 1 else "output"
    if os.path.isdir(target):
        files = [os.path.join(target, n) for n in sorted(os.listdir(target))
                 if os.path.splitext(n)[1].lower() in READERS
                 and not n.startswith("_")]
    elif os.path.isfile(target):
        files = [target]
    else:
        sys.exit(f"Nao encontrei '{target}'")
    if not files:
        sys.exit(f"Nada para anonimizar em '{target}'")

    names = NameMap()
    os.makedirs(OUT_DIR, exist_ok=True)
    for path in files:
        ext = os.path.splitext(path)[1].lower()
        dst = os.path.join(OUT_DIR, os.path.basename(path))
        n = READERS[ext](path, dst, names)
        print(f"   {os.path.basename(path):<34} -> {dst}  ({n})")
    names.save()

    print(f"\nPartilha a pasta {OUT_DIR}/")
    print(f"NUNCA partilhes {MAP_PATH} - e o que desfaz tudo isto.")
    print(f"   {len(names.d['person'])} pessoas, "
          f"{len(names.d['person_nif'])} NIFs individuais, "
          f"{len(names.d['account'])} contas bancarias substituidas")
    print("   nomes e NIFs de empresas mantidos de proposito")


if __name__ == "__main__":
    main()
