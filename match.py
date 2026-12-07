"""
match.py — pair each bank movement with the invoice that paid for it.

THE VALUE DECIDES. On a month of real data the amounts were unique: 43 of 65
invoices matched a single movement exactly and NOTHING was ambiguous. So the
amount is the key, and the bank's description is only used to break a tie -
and when it is used, the row says so, because a description match is a weaker
thing than an exact amount.

RETENCAO. Sometimes the company withholds the 6,5% at payment and sometimes it
forgets, leaving the supplier to settle it. We tell the two apart by what the
bank actually paid: if the invoice is bigger than the payment by 6,5% of the
value before IVA, that gap is retention. Any other gap is not understood, so
the row goes to 4811 to be looked at.

ONE PAYMENT, SEVERAL INVOICES. Split into one row per invoice with PARCIAL=1.
They are different facturas with different FACT_NUMs and have to be reported
separately, whatever the bank did in one transfer.
"""
import re
import unicodedata
from dataclasses import dataclass, field
from itertools import combinations

import config
from model import JournalRow

TOL = 0.01            # kwanzas: amounts are exact, this is float noise
RETENTION_TOL = 0.02        # 2% slack on the 6,5% retention test
DAYS_BEFORE = config.DAYS_BEFORE
DAYS_AFTER = config.DAYS_AFTER
MAX_SUBSET_SUMS = 400000    # ceiling of the subset-sum DP


def _norm(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.upper()


def _tokens(s) -> list:
    """Words worth looking for in a bank description."""
    return [t for t in re.split(r"[^A-Z0-9]+", _norm(s)) if len(t) >= 5]


@dataclass
class Match:
    movement: object
    invoices: list = field(default_factory=list)
    method: str = ""
    notes: list = field(default_factory=list)
    retention: float = 0.0
    # id(invoice) -> (amount paid, retention): set when the pairing was fixed
    # by hand, so the rows add up to the movement however it was split
    amounts: dict = field(default_factory=dict)
    # (date, amount) of an inflow that gave part of this payment back
    # (pay_with "refund"): booked to the invoice's account so the two net out
    refund: tuple = None
    # pay_with "rest": the part of the movement that pays a document we have
    # no paper for -> its own row in 4811 (dict with amount and note)
    rest: dict = None

    @property
    def confidence_score(self) -> float:
        return {"indicado pelo cliente": 1.0, "pagamento parcial": 1.0,
                "numero na descricao": 0.98, "valor": 0.95, "valor+data": 0.90,
                "valor+descricao": 0.80, "retencao": 0.85, "ipu": 0.85, "soma": 0.75,
                "numero+soma": 0.90, "soma de 2 movimentos": 0.75,
                "soma de 2 movimentos (dias diferentes)": 0.65,
                "tolerancia": 0.60,
                "valor (data fora)": 0.60,
                "tolerancia (data fora)": 0.50}.get(self.method, 0.3)


def _in_window(inv_date, mov_date) -> bool:
    if not inv_date or not mov_date:
        return True
    days = (mov_date - inv_date).days
    return -DAYS_BEFORE <= days <= DAYS_AFTER


def _names_supplier(mov, inv) -> bool:
    """Does the bank description name this supplier?"""
    desc = _norm(mov.description)
    if inv.entity_nif and str(inv.entity_nif) in desc:
        return True
    return any(t in desc for t in _tokens(inv.description)[:6])


def _short_ref(invoice_number) -> str:
    """'FT-FA 2026A/105' -> '105' : o numero sequencial da factura."""
    ref = str(invoice_number or "").strip()
    if not ref:
        return ""
    tail = ref.rsplit("/", 1)[-1]
    tail = re.sub(r"\D", "", tail)
    return tail.lstrip("0") if len(tail) >= 3 else ""


def named_in_description(mov, invoices) -> list:
    """
    The bank often writes the invoice numbers into the transfer description:
        "Fornecedor 105, 112, 116, 157, 174,"
    Those are the strongest evidence there is - stronger than any arithmetic.
    """
    numbers = set(re.findall(r"\d{3,}", _norm(mov.description)))
    numbers = {n.lstrip("0") for n in numbers}
    if not numbers:
        return []
    return [f for f in invoices
            if _short_ref(f.invoice_number) and _short_ref(f.invoice_number) in numbers]


def _subset_sum(invoices, target_cents, required=(), slack_cents=0):
    """
    Subset sum, exact unless 'folga_cents' allows a few cents of slack. One supplier was paid TEN invoices in one transfer, so a bounded
    search over pairs and triples was never going to find it.
    'obrigatorias' are invoices the description already named - they must be
    in the answer, which both speeds this up and keeps it honest.
    """
    base = list(required)
    rest = [f for f in invoices if f not in base]
    shortfall = target_cents - sum(int(round((f.cash_out or 0) * 100)) for f in base)
    if abs(shortfall) <= slack_cents:
        return base
    if shortfall < 0:
        return None

    # reachable sums -> the invoices that get there
    reachable = {0: []}
    for f in rest:
        v = int(round((f.cash_out or 0) * 100))
        if v <= 0 or v > shortfall + slack_cents:
            continue
        new_sums = {}
        for subset_total, chosen in reachable.items():
            new_sum = subset_total + v
            if new_sum <= shortfall + slack_cents and new_sum not in reachable and new_sum not in new_sums:
                new_sums[new_sum] = chosen + [f]
        reachable.update(new_sums)
        if shortfall in reachable:
            return base + reachable[shortfall]
        if len(reachable) > MAX_SUBSET_SUMS:
            break
    if shortfall in reachable:
        return base + reachable[shortfall]
    near = [k for k in reachable if k and abs(k - shortfall) <= slack_cents]
    if near:
        return base + reachable[min(near, key=lambda k: abs(k - shortfall))]
    return None


def _net(inv) -> float:
    """The value before IVA - what the 6,5% is calculated on."""
    return round((inv.cash_out or 0) - (inv.supplier_vat_amount or 0), 2)


def retention_explains(inv, paid_amount: float) -> tuple:
    """
    The invoice is bigger than what the bank paid. Is the gap the 6,5%?
    -> (e_retencao, valor_em_falta)
    """
    shortfall = round((inv.cash_out or 0) - paid_amount, 2)
    if shortfall <= 0:
        return False, 0.0
    expected_amt = round(_net(inv) * config.RETENTION_RATE / 100.0, 2)
    if expected_amt and abs(shortfall - expected_amt) <= max(expected_amt * RETENTION_TOL, 1.0):
        return True, shortfall
    return False, shortfall


def ipu_explains(inv, paid_amount: float) -> tuple:
    """
    A rent paid 15% short: the tenant withheld the Imposto Predial Urbano
    (config.IPU_RATE). Only a rent (config.IPU_WORDS) with no IVA, short by
    15% of its total to the kwanza. -> (e_ipu, valor_retido)
    """
    shortfall = round((inv.cash_out or 0) - paid_amount, 2)
    if shortfall <= 0 or (inv.supplier_vat_amount or 0):
        return False, 0.0
    if not any(w in _norm(inv.description).lower() for w in config.IPU_WORDS):
        return False, 0.0
    expected = round((inv.cash_out or 0) * config.IPU_RATE / 100.0, 2)
    return abs(shortfall - expected) <= 1.0, shortfall


def _fixed_amounts(mov, invs, partial: bool, paid: dict = None):
    """
    How a movement fixed by hand splits over its invoices -> {id(inv): (paid, ret)}
    or None when the invoices cannot be made to add up to it.
    Partial: each invoice takes its pay_with "paid", else the whole movement
    when it is alone, else its full value; together they must make the movement.
    """
    if partial:
        paid = paid or {}
        out = {}
        for i in invs:
            p = paid.get(id(i))
            if p is None:
                p = mov.cash_out if len(invs) == 1 else (i.cash_out or 0)
            out[id(i)] = (round(float(p), 2), 0.0)
        if abs(sum(v for v, _r in out.values()) - mov.cash_out) > TOL:
            return None
        return out
    total = round(sum(i.cash_out or 0 for i in invs), 2)
    if abs(total - mov.cash_out) <= TOL:
        return {id(i): (round(i.cash_out or 0, 2), 0.0) for i in invs}
    rets = {id(i): round(_net(i) * config.RETENTION_RATE / 100.0, 2) for i in invs}
    if abs(total - sum(rets.values()) - mov.cash_out) <= 1.0:
        return {id(i): (round((i.cash_out or 0) - rets[id(i)], 2), rets[id(i)])
                for i in invs}
    return None


def match_invoices(invoices: list, movements: list, month: str = None) -> tuple:
    """
    -> (matches, facturas_por_usar, movimentos_por_usar)
    Passes run strict first. An invoice and a movement are each used once.
    'month' is the folder name used in PAGE_CORRECTIONS keys ("4.Abr").
    """
    import statement
    cash_outs = [m for m in movements if m.cash_out > 0]
    # Invoices checked on paper as not paid from this statement: no pass sees
    # them, and they come back at the end as invoices without a movement.
    held = [i for i in invoices if config.page_fix(i.origin, month).get("no_match")]
    free_invoices = [i for i in invoices if i not in held]
    free_movements = list(cash_outs)
    matches = []
    # Movements the bank's own wording already books (cash withdrawals,
    # charges, salaries, own-account transfers) never pay a supplier invoice.
    # They stay in free_movements, so they still reach the journal, but no
    # pass may pair them: a "Despesas caixa Obra" withdrawal once took a
    # cement invoice that another bank account had paid.
    banked = {id(m) for m in cash_outs if statement.classify_movement(m)[0]}

    def payable(m):
        return id(m) not in banked

    def consume(mov, invs, method, notes=None, ret=0.0):
        matches.append(Match(mov, list(invs), method, list(notes or []), ret))
        free_movements.remove(mov)
        for i in invs:
            if i in free_invoices:      # one invoice can be pinned to two movements
                free_invoices.remove(i)

    # --- -1. pairings the client fixed by hand (PAGE_CORRECTIONS pay_with) -
    # Before every other pass, and regardless of how the bank's wording books
    # the movement: the client looked at the statement.
    # pay_with is one movement, or a list of them: one invoice paid in parts
    # on different days (the second half of an invoice, in two equal payments)
    fixed = {}
    for inv in free_invoices:
        pws = config.page_fix(inv.origin, month).get("pay_with")
        for pw in (pws if isinstance(pws, list) else [pws] if pws else []):
            fixed.setdefault((str(pw["date"]), round(float(pw["amount"]), 2)), []).append(
                (inv, pw))
    for (when, amount), group in fixed.items():
        invs = [inv for inv, _ in group]
        partial = any(pw.get("partial") for _, pw in group)
        paid = {id(inv): pw["paid"] for inv, pw in group if pw.get("paid") is not None}
        mov = next((m for m in free_movements
                    if str(m.txn_date) == when and abs(m.cash_out - amount) <= TOL), None)
        refund = next((pw["refund"] for _, pw in group if pw.get("refund")), None)
        if refund and mov:
            # Paid too much and part came back (10,000,000.00 out, 9,900,000.00
            # back, invoice 100,000.00): the outflow minus the
            # inflow has to be the invoice, and the inflow must be on the statement.
            back = round(float(refund["amount"]), 2)
            inflow = next((m for m in movements if m.cash_in > 0
                           and str(m.txn_date) == str(refund["date"])
                           and abs(m.cash_in - back) <= TOL), None)
            net = round(mov.cash_out - back, 2)
            if (len(invs) == 1 and inflow is not None
                    and abs(net - (invs[0].cash_out or 0)) <= TOL):
                consume(mov, invs, "indicado pelo cliente",
                        [f"pago com {mov.cash_out:,.2f} a {mov.txn_date} menos a devolucao "
                         f"de {back:,.2f} a {inflow.txn_date} = {net:,.2f}, o valor da "
                         f"factura; a devolucao vai na mesma conta"])
                matches[-1].amounts = {id(invs[0]): (round(mov.cash_out, 2), 0.0)}
                matches[-1].refund = (inflow.txn_date, back)
                continue
            mov = None          # does not close: warn below and leave it unpaired
        # "rest": the movement also paid a document with no paper (4 invoices
        # + one more that is only on the AGT list). The
        # invoices must close with the movement minus the rest, to the cent.
        rest = next((pw["rest"] for _, pw in group if pw.get("rest")), None)
        if rest and mov:
            rest_amt = round(float(rest["amount"]), 2)
            total = round(sum(i.cash_out or 0 for i in invs), 2)
            if not partial and abs(total + rest_amt - mov.cash_out) <= TOL:
                consume(mov, invs, "indicado pelo cliente",
                        [f"casamento indicado pelo cliente: {len(invs)} factura(s) "
                         f"({total:,.2f}) + {rest_amt:,.2f} sem papel neste movimento"])
                matches[-1].amounts = {id(i): (round(i.cash_out or 0, 2), 0.0) for i in invs}
                matches[-1].rest = dict(rest, amount=rest_amt)
                continue
            mov = None          # does not close: warn below and leave it unpaired
        amounts = _fixed_amounts(mov, invs, partial, paid) if mov else None
        if mov is None or amounts is None:
            why = ("nao ha movimento de saida com essa data e valor" if mov is None else
                   "as facturas nao fecham com o movimento (nem com a retencao)")
            print(f"  AVISO pay_with {when} {amount:,.2f} "
                  f"({', '.join(i.origin for i in invs)}): {why} - ficam por casar")
            for inv in invs:
                if inv in free_invoices:
                    free_invoices.remove(inv)
                if inv not in held:
                    held.append(inv)
            continue
        if partial:
            notes = []
            for inv in invs:
                got = amounts[id(inv)][0]
                missing = round((inv.cash_out or 0) - got, 2)
                if missing > TOL:
                    notes.append(
                        f"pagamento parcial: o banco pagou {got:,.2f} da factura "
                        f"{inv.invoice_number or inv.origin} de {inv.cash_out or 0:,.2f}, "
                        f"faltam {missing:,.2f} nesta factura - fica na lista de facturas "
                        f"por pagar; corrigir o IVA no Access")
            method = "pagamento parcial"
        else:
            rets = sum(r for _, r in amounts.values())
            notes = [f"casamento indicado pelo cliente: {len(invs)} factura(s) neste "
                     f"movimento" + (f", retencao de {rets:,.2f}" if rets else "")]
            method = "indicado pelo cliente"
        consume(mov, invs, method, notes)
        matches[-1].amounts = amounts

    # --- 0. the bank wrote the invoice numbers in the description --------
    for mov in [m for m in free_movements if payable(m)]:
        named = named_in_description(mov, free_invoices)
        if not named:
            continue
        target = int(round(mov.cash_out * 100))
        named_total = sum(int(round((f.cash_out or 0) * 100)) for f in named)
        if named_total == target:
            consume(mov, named, "numero na descricao",
                    [f"o banco escreveu os numeros destas {len(named)} facturas "
                     f"na descricao"])
            continue
        # the written numbers do not reach the total: there are more invoices in the
        # same payment. Look for the rest among the same supplier's invoices.
        nifs = {f.entity_nif for f in named if f.entity_nif}
        pool = [f for f in free_invoices
                if (not nifs or f.entity_nif in nifs) and _in_window(f.txn_date, mov.txn_date)]
        found = _subset_sum(pool, target, named)
        diff_note = ""
        if not found:
            # The named numbers are the anchor. If the rest closes within a
            # misread cent or two (and a typo in the number: "3373" for 373),
            # that is still this payment.
            found = _subset_sum(pool, target, named,
                                      int(config.SUM_TOLERANCE * 100))
            if found:
                diff = round(mov.cash_out - sum(f.cash_out or 0 for f in found), 2)
                diff_note = (f" | diferenca de {diff:+,.2f} entre o banco e as "
                            f"facturas")
        if found:
            extra = len(found) - len(named)
            consume(mov, found, "numero+soma",
                    [f"a descricao do banco nomeia {len(named)} facturas mas o "
                     f"valor so fecha com {len(found)} (mais {extra}) - CONFIRMAR"
                     + diff_note])

    # --- 1. exact amount --------------------------------------------------
    for inv in list(free_invoices):
        if inv not in free_invoices:
            continue
        cand = [m for m in free_movements
                if payable(m)
                and abs(m.cash_out - (inv.cash_out or 0)) <= TOL and _in_window(inv.txn_date, m.txn_date)]
        if len(cand) == 1:
            consume(cand[0], [inv], "valor")
        elif len(cand) > 1:
            # the amount does not reach: use the description, and say it was used
            named_set = [m for m in cand if _names_supplier(m, inv)]
            if len(named_set) == 1:
                consume(named_set[0], [inv], "valor+descricao",
                        [f"{len(cand)} movimentos com este valor - escolhi pelo "
                         f"nome do fornecedor na descricao do banco, CONFIRMAR"])
            else:
                cand.sort(key=lambda m: abs((m.txn_date - inv.txn_date).days)
                          if inv.txn_date and m.txn_date else 999)
                consume(cand[0], [inv], "valor+data",
                        [f"{len(cand)} movimentos com este valor - escolhi o mais "
                         f"proximo na data, CONFIRMAR"])

    # --- 1b. two movements on the SAME DAY add up to the invoice ----------
    # "Pagamento Fornecedor Cimento" 700.000 + "Fornecedor Pagamento Baldes" 20.000
    # settled a single 720.000 invoice. Only when there is exactly ONE such pair:
    # on a day with several identical transfers (10 x MB-Transf) any pair would
    # fit, and picking one would be a guess. Charges, cash and own-account
    # transfers are never part of a supplier payment, so they are left out.
    def pairs_for(inv, same_day):
        amount = int(round((inv.cash_out or 0) * 100))
        if amount <= 0:
            return []
        pool = [m for m in free_movements
                if payable(m) and _in_window(inv.txn_date, m.txn_date)]
        return [(a, b) for a, b in combinations(pool, 2)
                if (a.txn_date == b.txn_date) == same_day
                and abs(int(round(a.cash_out * 100)) + int(round(b.cash_out * 100))
                        - amount) <= int(TOL * 100)]

    def consume_pair(inv, a, b, method, note):
        a, b = sorted((a, b), key=lambda m: m.line_no)
        combined = statement.Movement(
            txn_date=a.txn_date,
            description=f"{a.description} + {b.description}",
            montante=-round(a.cash_out + b.cash_out, 2),
            line_no=a.line_no)
        matches.append(Match(combined, [inv], method, [
            f"a factura ({inv.cash_out:,.2f}) fecha com 2 movimentos {note}: "
            f"{a.cash_out:,.2f} '{a.description[:30]}' ({a.txn_date}) + "
            f"{b.cash_out:,.2f} '{b.description[:30]}' ({b.txn_date}) - CONFIRMAR"]))
        free_movements.remove(a)
        free_movements.remove(b)
        free_invoices.remove(inv)

    for inv in list(free_invoices):
        pairs = pairs_for(inv, same_day=True)
        if len(pairs) > 1:
            named = [p for p in pairs if all(_names_supplier(m, inv) for m in p)]
            pairs = named if len(named) == 1 else []
        if len(pairs) == 1:
            consume_pair(inv, *pairs[0], "soma de 2 movimentos", "do mesmo dia")

    # --- 2. retention: the invoice is bigger than what the bank paid ------
    for inv in list(free_invoices):
        for mov in [m for m in free_movements if payable(m)]:
            if not _in_window(inv.txn_date, mov.txn_date):
                continue
            e_ret, shortfall = retention_explains(inv, mov.cash_out)
            if e_ret:
                consume(mov, [inv], "retencao",
                        [f"retencao de {shortfall:,.2f} ({config.RETENTION_RATE:g}% de "
                         f"{_net(inv):,.2f}) retida no pagamento"], shortfall)
                break

    # --- 2b. rent paid 15% short: IPU withheld (config.IPU_RATE) ----------
    # Two rents of the same value can be open at once (May 2026: Jardins /4
    # and /5, both 529,411.76): a movement that writes the invoice number
    # goes first, then the closest date.
    def names_number(mov, inv):
        num = re.sub(r"[^A-Z0-9/]", "", _norm(inv.invoice_number))
        num = re.sub(r"^(FR|FT|RC)(?=FR|FT|RC)", "", num)   # "FR FR3426P13108N/2"
        return len(num) >= 6 and num in re.sub(r"[^A-Z0-9/]", "", _norm(mov.description))

    def ipu_candidates(inv):
        return [m for m in free_movements if payable(m)
                and _in_window(inv.txn_date, m.txn_date) and ipu_explains(inv, m.cash_out)[0]]

    for named_only in (True, False):
        for inv in sorted(free_invoices, key=lambda i: str(i.txn_date or "")):
            cands = ipu_candidates(inv)
            if named_only:
                cands = [m for m in cands if names_number(m, inv)]
            if not cands:
                continue
            if inv.txn_date:
                cands.sort(key=lambda m: abs((m.txn_date - inv.txn_date).days))
            mov = cands[0]
            _, shortfall = ipu_explains(inv, mov.cash_out)
            consume(mov, [inv], "ipu",
                    [f"renda paga a {100 - config.IPU_RATE:g}%: {shortfall:,.2f} de IPU "
                     f"({config.IPU_RATE:g}% de {inv.cash_out:,.2f}) retido no pagamento "
                     f"-> {config.ACC_IPU}"], shortfall)

    # --- 3. one payment, several invoices (exact sum, per supplier) --
    for mov in [m for m in free_movements if payable(m)]:
        target = int(round(mov.cash_out * 100))
        candidates =[f for f in free_invoices
                      if _in_window(f.txn_date, mov.txn_date) and 0 < (f.cash_out or 0) <= mov.cash_out]
        by_nif = {}
        for f in candidates:
            by_nif.setdefault(f.entity_nif or "", []).append(f)
        found = None
        # first within each supplier, which is the normal case
        for nif, group in sorted(by_nif.items(), key=lambda kv: -len(kv[1])):
            if len(group) < 2:
                continue
            found = _subset_sum(group, target)
            if found:
                break
        if found:
            consume(mov, found, "soma",
                    [f"um pagamento de {mov.cash_out:,.2f} fecha exactamente com "
                     f"{len(found)} facturas do mesmo fornecedor"])

    # --- 4. small difference (up to VALUE_TOLERANCE) ---------------------
    # Cash, charges and own-account transfers are left out, as in 4b: a near
    # value is not enough to call a "Despesas caixa Obra" withdrawal the
    # payment of an invoice a few hundred kwanzas away (that invoice was paid
    # by a pro-forma payment + a small "acerto" the next day).
    for inv in list(free_invoices):
        cand = sorted([m for m in free_movements
                       if _in_window(inv.txn_date, m.txn_date)
                       and not statement.classify_movement(m)[0]
                       and abs(m.cash_out - (inv.cash_out or 0)) <= config.VALUE_TOLERANCE],
                      key=lambda m: abs(m.cash_out - (inv.cash_out or 0)))
        if not cand:
            continue
        best = abs(cand[0].cash_out - (inv.cash_out or 0))
        if len(cand) > 1:
            # More than one movement inside the tolerance used to mean "refuse
            # and leave it for the human". But SIVAL GESSO at 29.628,14 had a
            # movement 0,14 away and a cash withdrawal 371,86 away, and that
            # is not a tie - refusing it cost an obvious match. Take the
            # closest ONLY when it is decisively closest.
            second = abs(cand[1].cash_out - (inv.cash_out or 0))
            if best * config.DECISIVE_TOLERANCE > second:
                continue
        diff = round(cand[0].cash_out - (inv.cash_out or 0), 2)
        note = (f"diferenca de {diff:+,.2f} entre a factura e o banco "
                f"(abaixo do limite de {config.VALUE_TOLERANCE:,.0f}) - CONFIRMAR")
        if len(cand) > 1:
            note += (f" | havia {len(cand)} movimentos dentro do limite; este "
                     f"estava {abs(cand[1].cash_out - (inv.cash_out or 0)) - best:,.2f} "
                     f"mais perto que o seguinte")
        consume(cand[0], [inv], "tolerancia", [note])

    # --- 4c. two movements on DIFFERENT days add up to the invoice --------
    # An invoice = "Pagamento pro forma" on one day + "Valor acerto pro
    # forma" (the small remainder) on the next. The
    # client's rule (05/11): allowed only on the exact value, after every
    # single-movement pass, when exactly one pair fits this invoice and that
    # pair fits no other invoice still open.
    # Card-terminal (TPA-) payments are one purchase each, never half of one.
    def split_pairs(inv):
        return [(a, b) for a, b in pairs_for(inv, same_day=False)
                if a.txn_date and b.txn_date
                and abs((a.txn_date - b.txn_date).days) <= config.SPLIT_PAYMENT_MAX_DAYS
                and not any(_norm(m.description).startswith("TPA") for m in (a, b))]

    for inv in list(free_invoices):
        pairs = split_pairs(inv)
        if len(pairs) != 1:
            continue
        pair = set(map(id, pairs[0]))
        if any(pair == set(map(id, p)) for other in free_invoices if other is not inv
               for p in split_pairs(other)):
            continue
        consume_pair(inv, *pairs[0], "soma de 2 movimentos (dias diferentes)",
                     "de dias diferentes")

    # --- 5/6. the same, WITHOUT looking at the date -----------------------
    # The date is what a scan gets wrong most often; the amount is not. An exact
    # value (or one inside VALUE_TOLERANCE) that only fails on the date window
    # is far more likely a misread date than a coincidence, so match it and say
    # so on the row.
    def ignoring_date(limit, method):
        import statement
        for inv in list(free_invoices):
            amount = inv.cash_out or 0
            # A cash withdrawal, a bank charge or an own-account transfer is
            # never a supplier payment: the bank's wording already explains it.
            # (24 identical 60.000 withdrawals sit within the tolerance of a
            # 58.248,62 invoice.)
            cand = sorted([m for m in free_movements
                           if abs(m.cash_out - amount) <= limit
                           and not statement.classify_movement(m)[0]],
                          key=lambda m: abs(m.cash_out - amount))
            if not cand:
                continue
            best = abs(cand[0].cash_out - amount)
            if len(cand) > 1:
                second = abs(cand[1].cash_out - amount)
                if best <= TOL and second - best <= TOL:
                    # identical exact amounts: only then does the date break the tie
                    cand = [m for m in cand if abs(m.cash_out - amount) - best <= TOL]
                    cand.sort(key=lambda m: abs((m.txn_date - inv.txn_date).days)
                              if inv.txn_date and m.txn_date else 999)
                elif best * config.DECISIVE_TOLERANCE > second:
                    continue
            mov = cand[0]
            note = (f"a data da factura ({inv.txn_date}) esta fora da janela do "
                    f"pagamento ({mov.txn_date}) - casei so pelo valor, data mal "
                    f"lida? CONFIRMAR a FACT_DATA")
            if best > TOL:
                note += (f" | diferenca de {round(mov.cash_out - amount, 2):+,.2f} "
                         f"entre a factura e o banco")
            consume(mov, [inv], method, [note])

    ignoring_date(TOL, "valor (data fora)")
    ignoring_date(config.VALUE_TOLERANCE, "tolerancia (data fora)")

    return matches, free_invoices + held, free_movements


def apply_refunds(matches: list, rows: list) -> int:
    """
    The inflow rows that gave back part of a pay_with payment ("refund") take
    the invoice's account, NIF and number, so outflow and return net to the
    invoice on one account. -> how many rows were changed
    """
    done = 0
    for mt in matches:
        if not mt.refund:
            continue
        when, back = mt.refund
        inv = mt.invoices[0]
        for r in rows:
            if (r.txn_date == when and r.cash_out == 0
                    and abs((r.cash_in or 0) - back) <= TOL):
                r.account = inv.account
                r.entity_nif = inv.entity_nif
                r.invoice_number = inv.invoice_number
                r.invoice_date = inv.invoice_date
                r.movement_type = inv.movement_type
                r.origin = inv.origin
                r.keywords_used = f"[devolucao] {inv.keywords_used}"
                r.review_reason = (f"devolucao do pagamento de {inv.origin} "
                                   f"({mt.movement.cash_out:,.2f} a {mt.movement.txn_date}); "
                                   f"na mesma conta {inv.account}, o liquido e a factura")
                done += 1
                break
    return done


TAX_PAYMENT_WORDS = re.compile(r"\bRUPE\b|PAGAMENTOS? AO ESTADO")
TAX_PAYMENT_TOL = 1.0       # the RUPE rounds to the kwanza: 79,412 pays 79,411.76
TAX_PAYMENT_MAX_PARTS = 3   # one RUPE can pay a few withholdings (May: 2 x 2,433.16)


def _withheld_rows(ws, label: str, refs=None) -> list:
    """[(amount, PAGAR account, note, NIF)] from N (VALOR RET FORN) and S on
    the A..T rows of ws; with 'refs', only rows whose FACT_NUM is in it."""
    out = []
    for r in ws.iter_rows(values_only=True):
        if len(r) < 19 or not hasattr(r[1], "year"):
            continue
        if refs is not None and _norm(str(r[8] or "")) not in refs:
            continue
        acct = str(r[18] or "").strip()
        if acct in config.TAX_PAID_ACCOUNT and r[13]:
            try:
                amt = round(float(r[13]), 2)
            except (TypeError, ValueError):
                continue
            out.append((amt, acct, f"{label} {r[1]:%Y-%m-%d} {r[8] or str(r[2] or '')[:25]}".strip(),
                        str(r[7] or "").strip()))
    return out


def withheld_in_upload(path: str, label: str = "") -> list:
    """Withholdings booked in an upload sheet: [(amount, PAGAR account, note, NIF)]
    for the PAGAR accounts in config.TAX_PAID_ACCOUNT.
    An upload on the new template (27/11) leaves N/S blank: then they come from
    the read_invoices.xlsx next to it, for the invoices the upload pays."""
    import os
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb["Extrato_Tesouraria"] if "Extrato_Tesouraria" in wb.sheetnames else wb.worksheets[0]
    out = _withheld_rows(ws, label)
    refs = {_norm(str(r[8])) for r in ws.iter_rows(values_only=True)
            if len(r) > 8 and hasattr(r[1], "year") and r[8]}
    wb.close()
    journal = os.path.join(os.path.dirname(os.path.abspath(path)), "read_invoices.xlsx")
    if not out and refs and os.path.exists(journal):
        wb = openpyxl.load_workbook(journal, read_only=True, data_only=True)
        out = _withheld_rows(wb.worksheets[0], label, refs)
        wb.close()
    return out


def tax_payments(rows: list, withheld: list) -> list:
    """
    "Pagamento RUPE" / "Pagamentos ao Estado" left in 4811 whose amount is a
    withholding we booked (one, or the sum of up to TAX_PAYMENT_MAX_PARTS of
    the same kind AND the same supplier - June 2026: 11,744 "fitted" 1,993.88 +
    9,750.00 of two suppliers and was a tax debt): it is the State being paid
    what the invoice held back.
    It goes to the PAID account (34921 -> 34922, 34941 -> 34942; client
    12/11). Each withholding is used once. Exact single amounts go first.
    'withheld': [(amount, PAGAR account, note, NIF)] - this run's rows plus the
    uploads given with --withheld.
    -> [(row, paid account, [withholdings])]
    """
    from itertools import combinations
    pool = list(withheld)
    out = []
    cands = [r for r in rows if (r.cash_out or 0) > 0 and r.account == config.ACC_RECLASSIFY
             and TAX_PAYMENT_WORDS.search(_norm(r.description))]
    for parts in range(1, TAX_PAYMENT_MAX_PARTS + 1):
        for r in cands:
            if any(r is o[0] for o in out):
                continue
            found = None
            for acct in sorted({w[1] for w in pool}):
                same = [w for w in pool if w[1] == acct]
                for combo in combinations(same, parts):
                    if parts > 1 and (not combo[0][3] or len({w[3] for w in combo}) > 1):
                        continue
                    if abs(sum(w[0] for w in combo) - r.cash_out) <= TAX_PAYMENT_TOL:
                        found = (acct, list(combo))
                        break
                if found:
                    break
            if found:
                for w in found[1]:
                    pool.remove(w)
                out.append((r, config.TAX_PAID_ACCOUNT[found[0]], found[1]))
    return out


def _receipt_explains(doc, amount: float) -> str:
    """
    Does our sales document explain this inflow? Customers often pay net of
    what they withhold: the 6.5% on the value before IVA, and the State
    (cativo) half or all of the IVA. E.g. 1,000,000.00 + 140,000.00 IVA paid
    as 1,140,000.00 - 65,000.00 (6.5%) - 70,000.00 (50% IVA) = 1,005,000.00.
    -> "" exact, a note when something was withheld, None when it does not fit.
    """
    total = round(doc.cash_out or 0, 2)
    vat = round(doc.supplier_vat_amount or 0, 2)
    ret = round((total - vat) * config.RETENTION_RATE / 100.0, 2)
    options = [("", total),
               (f"o cliente reteve {ret:,.2f} ({config.RETENTION_RATE:g}%)", total - ret)]
    printed = round(getattr(doc, "supplier_retention_amount", 0) or 0, 2)
    if printed:
        # the customer's payment advice prints what it withheld ("Aviso de
        # Pagamento": total - IRF = what reached the bank)
        options.append((f"o cliente reteve {printed:,.2f} (impresso no documento)", total - printed))
    if vat:
        for share, label in ((0.5, "50% do IVA"), (1.0, "o IVA")):
            cativo = round(vat * share, 2)
            options += [(f"o cliente reteve {label} ({cativo:,.2f}, cativo)", total - cativo),
                        (f"o cliente reteve {ret:,.2f} ({config.RETENTION_RATE:g}%) e "
                         f"{label} ({cativo:,.2f}, cativo)", total - ret - cativo)]
    for label, value in options:
        if abs(value - amount) <= 1.0:
            return label
    return None


def sales_receipts(rows: list, docs: list) -> list:
    """
    Inflows confirmed by our OWN sales documents (config.OWN_DOC_SERIES), and
    only inflows no statement rule booked (still in 4811). The row goes to
    config.ACC_SALES_RECEIPTS; the document itself is never booked and its
    NIF/number stay off the row (client, 12/11: "they only exist to confirm
    the bank transaction"). Exact values first. Every document that explains
    the same inflow confirms it (the receipt and the customer's advice).
    -> [(row, [docs], note)] ; the docs nobody used are what is left in 'docs'
    """
    out = []
    inflows = [r for r in rows if (r.cash_in or 0) > 0 and not r.cash_out
               and r.account == config.ACC_RECLASSIFY]
    for exact_only in (True, False):
        for r in inflows:
            if any(r is o[0] for o in out):
                continue
            fits = [(d, _receipt_explains(d, r.cash_in)) for d in docs
                    if _in_window(d.txn_date, r.txn_date)]
            fits = [(d, n) for d, n in fits if n is not None and (n == "" or not exact_only)]
            if not fits:
                continue
            note = fits[0][1]
            used = [d for d, n in fits if n == note]
            # two inflows of the same value in this statement: one document each
            if sum(1 for o in inflows if abs(o.cash_in - r.cash_in) <= TOL) > 1:
                used = used[:1]
            for d in used:
                docs.remove(d)
            out.append((r, used, note))
    return out


MAX_SUM_INVOICES = 5     # how many invoices, at most, in a suggested sum


def suggest_sums(invoices: list, movements: list) -> dict:
    """
    A movement with no invoice, while invoices are still left over: does some
    group of the leftovers add up to it, give or take SUM_TOLERANCE? One
    transfer often settles several invoices, and a misread cent or two keeps
    them from closing exactly.

    Only SUGGESTS - nothing is paired here. Movements the bank's own wording
    already explains (charges, cash, transfers) are not looked at.
    -> {movimento: [(facturas, diferenca), ...]}  closest first, at most 3
    """
    import statement
    pool = [f for f in invoices if (f.cash_out or 0) > 0]
    if len(pool) < 2:
        return {}
    out = {}
    for mov in movements:
        if mov.cash_out <= 0 or statement.classify_movement(mov)[0]:
            continue
        fit = [f for f in pool if f.cash_out <= mov.cash_out + config.SUM_TOLERANCE]
        findings = []
        for n in range(2, min(len(fit), MAX_SUM_INVOICES) + 1):
            for group in combinations(fit, n):
                diff = round(mov.cash_out - sum(f.cash_out for f in group), 2)
                if abs(diff) <= config.SUM_TOLERANCE:
                    findings.append((list(group), diff))
        if findings:
            findings.sort(key=lambda a: abs(a[1]))
            out[mov] = findings[:3]
    return out


def sum_text(group: list, diff: float) -> str:
    """One suggested group, as a line for the report."""
    parts = " + ".join(f"{f.invoice_number or '(sem numero)'} {f.cash_out:,.2f} "
                        f"[{f.origin}]" for f in group)
    return (f"{len(group)} facturas por usar somam {sum(f.cash_out for f in group):,.2f} "
            f"(diferenca {diff:+,.2f}): {parts}")


def journal_rows(matches: list, unused_movements: list, bank: str, journal: int,
           chart: dict = None, vat_notes: dict = None,
           suggestions: dict = None) -> list:
    """
    Journal rows. The bank decides the money and the timing, the invoice
    decides who and which account.
    """
    out = []
    for mt in matches:
        mov = mt.movement
        several = len(mt.invoices) > 1
        for inv in mt.invoices:
            notes = list(mt.notes)
            if inv.review_reason:
                notes.append(inv.review_reason)

            cash_out = round(inv.cash_out or 0, 2) if several else round(mov.cash_out, 2)
            ret = round(mt.retention, 2) if mt.method in ("retencao", "ipu") else \
                round(inv.supplier_retention_amount or 0, 2)
            ret_account = config.ACC_IPU if mt.method == "ipu" else config.ACC_SUPPLIER_RETENTION
            account = inv.account

            if id(inv) in mt.amounts:
                # fixed by hand: the split is already settled, keep the account
                cash_out, fixed_ret = mt.amounts[id(inv)]
                # a partial payment holds back only what the bank shows: the
                # retention printed on the invoice is not in this movement
                # (a customer once paid exactly half of each gross total)
                ret = fixed_ret if mt.method == "pagamento parcial" else (fixed_ret or ret)
            elif mt.method in ("retencao", "ipu"):
                cash_out = round(mov.cash_out, 2)      # what actually left the bank
            elif not several and ipu_explains(inv, mov.cash_out)[0]:
                # paired by another pass (number in the description) but 15% short
                cash_out = round(mov.cash_out, 2)
                ret = ipu_explains(inv, mov.cash_out)[1]
                ret_account = config.ACC_IPU
                notes.append(f"renda paga a {100 - config.IPU_RATE:g}%: {ret:,.2f} de IPU "
                             f"retido no pagamento -> {config.ACC_IPU}")
            else:
                _, shortfall = retention_explains(inv, mov.cash_out if not several else cash_out)
                if shortfall and not several:
                    if abs(shortfall) <= config.VALUE_TOLERANCE:
                        # small difference: flag it, do not reclassify
                        notes.append(
                            f"factura {inv.cash_out:,.2f} vs banco {mov.cash_out:,.2f} "
                            f"({shortfall:+,.2f}) - abaixo do limite de "
                            f"{config.VALUE_TOLERANCE:,.0f}, mantive a conta")
                    else:
                        account = config.ACC_RECLASSIFY
                        notes.append(
                            f"faltam {shortfall:,.2f} entre a factura ({inv.cash_out:,.2f}) e "
                            f"o banco ({mov.cash_out:,.2f}) e nao e a retencao de "
                            f"{config.RETENTION_RATE:g}% - fica em "
                            f"{config.ACC_RECLASSIFY} para veres")

            out.append(JournalRow(
                txn_date=mov.txn_date,                          # payment date
                description=inv.description[:60],           # the invoice items
                cash_in=0.0,
                cash_out=cash_out,
                bank_cx=bank,
                movement_type=inv.movement_type,
                entity_nif=inv.entity_nif,
                invoice_number=inv.invoice_number,
                invoice_date=inv.invoice_date,
                cost_centre=inv.cost_centre,
                partial=1 if several or mt.method == "pagamento parcial" else None,
                supplier_vat_amount=inv.supplier_vat_amount,
                supplier_retention_amount=ret or None,
                journal=journal,
                invoice_type=inv.invoice_type,
                account=account,
                supplier_vat_account=inv.supplier_vat_account,
                supplier_retention_account=ret_account if ret else "",
                bank_gl_account=config.BANK_MAP.get(bank, ""),
                keywords_used=f"[{mt.method}] {inv.keywords_used}",
                confidence=min(mt.confidence_score, inv.confidence or 1.0),
                review_reason=" | ".join(n for n in notes if n),
                origin=inv.origin,      # keep the trail back to the scan
                nif_comment=inv.nif_comment,  # ... and the warning on the NIF cell
                ref_comment=inv.ref_comment,  # ... and on the invoice number cell
            ))
        if mt.rest:
            # the part paid without paper: 4811, no account guessed, G-K blank
            import statement
            r = statement.to_row(mov, bank, journal, chart or {}, "")
            r.cash_out = mt.rest["amount"]
            r.account = config.ACC_RECLASSIFY
            r.keywords_used = "[indicado pelo cliente] parte sem papel"
            r.review_reason = (f"parte do movimento de {mov.cash_out:,.2f} sem factura "
                               f"em papel - fica em {config.ACC_RECLASSIFY}"
                               + (f" | {mt.rest['note']}" if mt.rest.get("note") else ""))
            out.append(r)

    # movements with no invoice: a row all the same, so nothing goes missing
    import statement
    for mov in unused_movements:
        r = statement.to_row(mov, bank, journal, chart or {},
                             (vat_notes or {}).get(mov, ""))
        # Charges, cash and transfers never have an invoice and the bank's own
        # wording already gave them an account: nothing to look at.
        if r.account == config.ACC_RECLASSIFY:
            r.review_reason = (r.review_reason + " | " if r.review_reason else "") + \
                "sem factura que corresponda a este valor"
        for group, diff in (suggestions or {}).get(mov, []):
            r.review_reason += " | possivel soma: " + sum_text(group, diff)
        out.append(r)

    out.sort(key=lambda r: (r.txn_date, r.description))
    return out
