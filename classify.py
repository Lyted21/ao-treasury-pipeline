"""
classify.py — decide the PGC account for each line, then build journal rows.

Order of reasoning (line items decide; supplier is only a hint):
  1. keyword rule on the line description   -> confidence 0.90
  2. supplier default account               -> confidence 0.65
  3. 75299 Despesas por reclassificar       -> flagged; never a silent guess

A multi-VAT invoice becomes SEVERAL rows: rows are grouped by (account, vat_rate).
"""
import re
import unicodedata
from collections import defaultdict

import config
from model import Invoice, JournalRow, validate_account


_KW_PATTERNS = {}


def _kw_match(keyword: str, desc: str) -> bool:
    """
    A keyword matches at the START OF A WORD, not anywhere inside one.

    Without this, "cao" matches "prestaCAO", "refeiCAO" and "deslocaCAO", and
    every one of those books as dog food.

    The test is "not preceded by a LETTER" rather than a plain word boundary,
    because invoice lines run digits straight into words: "20CAPS" must still
    match "caps", and "6X1LT" must not stop "leite" from matching elsewhere.
    Prefix keywords keep working: "impermeabiliz" catches "impermeabilizante",
    "medicament" catches "medicamentos".
    """
    pat = _KW_PATTERNS.get(keyword)
    if pat is None:
        pat = re.compile(r"(?<![a-z])" + re.escape(_norm(keyword)))
        _KW_PATTERNS[keyword] = pat
    return bool(pat.search(desc))


def _norm(s: str) -> str:
    """
    Lowercase + strip accents, so 'ÁGUA' matches 'agua'.

    Hyphens become spaces and runs of whitespace collapse, because suppliers
    write the same thing both ways on the same invoice: 'MAO-DE-OBRA' and
    'MAO DE OBRA', 'AR-CONDICIONADO' and 'AR CONDICIONADO'. Keywords are
    normalised through here too, so both spellings now match either way round
    and no keyword has to be listed twice.
    """
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().replace("-", " ").replace("–", " ").replace("—", " ")
    return " ".join(s.split())


def normalize_vat_inclusive(inv: Invoice) -> bool:
    """
    Receipts printing "IVA incluído" (restaurants, retail) show line prices WITH
    VAT already inside. Undetected, we'd add VAT twice.
    Decide by which total the lines actually add up to: net, or gross?
    """
    if not inv.lines or not inv.total_gross:
        return False
    line_sum = sum(l.amount for l in inv.lines)
    dist_net = abs(line_sum - inv.total_net) if inv.total_net else float("inf")
    dist_gross = abs(line_sum - inv.total_gross)
    if dist_gross < dist_net and dist_gross <= 1.0:
        for l in inv.lines:
            l.amount = round(l.amount / (1 + l.vat_rate / 100.0), 2)
            l.unit_price = round(l.unit_price / (1 + l.vat_rate / 100.0), 2)
        inv.notes = (inv.notes + " | IVA-incluido prices converted to net").strip(" |")
        return True
    return False


def find_supplier_rule(inv: Invoice):
    """NIF match first (reliable); name match as fallback for stamped scans."""
    if inv.supplier_nif and inv.supplier_nif in config.SUPPLIERS:
        return config.SUPPLIERS[inv.supplier_nif]
    # a NIF we almost read right still identifies the supplier
    _nif, supplier_rule, _pos = nif_nearly_equal(scanned_nif(inv))
    if supplier_rule is not None:
        return supplier_rule
    name = _norm(inv.supplier_name)
    # Word-START matching, exactly as for keywords. As a plain substring,
    # "TALHO" matches "... Comercio a Grosso e a RETALHO", which booked
    # an air conditioner against a butcher.
    if name:
        for key, rule in config.SUPPLIERS.items():
            if not key.isdigit() and _kw_match(key, name):
                return rule
            if _kw_match(rule["name"], name):
                return rule

    # Badly read NIF AND no usable name. One last chance: a trusted supplier a
    # few digits away whose usual purchases match what is on this invoice.
    # Two weak signals agreeing beat either one alone - and the supplier has
    # to be nif_trusted, so you have already said we hold the right number.
    # A legible name that matches nobody is evidence AGAINST: a cement
    # supplier's invoice was handed to a lighting shop 3 digits away (also
    # 7131) as soon as the lighting shop was registered.
    if name:
        return None
    suitable = []
    for _key, rule, _pos, _n in nif_candidates(scanned_nif(inv),
                                               config.NIF_MAX_DIGITS):
        if not rule.get("nif_trusted"):
            continue
        if not keywords_corroborate(inv, rule):
            continue
        if not any(r is rule for r in suitable):
            suitable.append(rule)
    # exactly one survivor, or we say nothing: two suppliers that both fit is
    # not an answer, it is a coin toss with someone's books.
    return suitable[0] if len(suitable) == 1 else None


def scanned_nif(inv: Invoice) -> str:
    """
    The NIF as read, minus the one case that is never a supplier: our own.
    We are the buyer on every invoice, so reading config.OUR_NIF as the
    supplier means the wrong box was read.
    """
    nif = (inv.supplier_nif or "").strip()
    if not nif or nif == config.OUR_NIF:
        return ""
    return nif


def nif_problem(inv: Invoice) -> str:
    """
    The supplier name matches a supplier we know, but the NIF read off the scan
    is not the one we have on file. A NIF is fixed, so ours is almost certainly
    the right one - but we only FLAG it. A snack bar's NIF came through
    with its fourth digit misread.
    """
    if not scanned_nif(inv):
        return ""
    name = _norm(inv.supplier_name)
    if not name:
        return ""
    for key, rule in config.SUPPLIERS.items():
        if not key.isdigit():
            continue
        if _kw_match(rule["name"], name) and key != scanned_nif(inv):
            return (f"NIF lido '{scanned_nif(inv)}' nao bate com o NIF "
                    f"'{key}' que temos para {rule['name']} - CONFIRMAR")
    return ""


def classify_line(description: str, supplier_rule) -> tuple:
    """-> (account_or_MATERIAL, confidence, reason, matched_keyword)"""
    desc = _norm(description)
    # force_account: the supplier decides, whatever the lines say. Needed when
    # the line items describe something real that is nevertheless the wrong
    # account: a contractor's "ALUGUER DE ANDAIMES" is rental wording for scaffolding
    # hired FOR the construction work, and an airline's "TAXA DE SERVICO" line
    # is part of a ticket, not a restaurant bill. Unlike default_account, which
    # only catches lines no keyword matched, this beats the keywords outright.
    if supplier_rule and supplier_rule.get("force_account"):
        return (supplier_rule["force_account"], 0.90,
                f"conta fixa do fornecedor {supplier_rule['name']}",
                f"(conta fixa: {supplier_rule['name']})")
    for keywords, account, reason in config.KEYWORD_RULES:
        for k in keywords:
            if _kw_match(k, desc):
                return account, 0.90, reason, k
    if supplier_rule and supplier_rule.get("default_account"):
        # "no keyword matched" read as if the account were a guess. It is the
        # supplier's own default, which is a decision, not a failure.
        return (supplier_rule["default_account"], 0.65,
                f"conta por omissao do fornecedor {supplier_rule['name']}",
                f"(sem palavra-chave: fornecedor {supplier_rule['name']})")
    return (config.ACC_RECLASSIFY, 0.30,
            "could not classify - needs manual account",
            "(sem palavra-chave e sem fornecedor conhecido)")


def _kw_spans(keyword: str, desc: str) -> list:
    """Where a keyword matches in a normalised description: [(start, end)]."""
    if not _kw_match(keyword, desc):
        return []
    return [m.span() for m in _KW_PATTERNS[keyword].finditer(desc)]


def competing_keywords(description: str, supplier_rule) -> list:
    """
    Later rules that ALSO match this line, on a DIFFERENT word, with a
    different account: [(keyword, account, reason)].

    First match wins, and the order of KEYWORD_RULES is load-bearing: the
    rules at the top exist to beat later ones ("tinta de agua" beats "agua",
    "prego no" beats "prego"). There the winning keyword covers the same words
    as the loser, so it is a decision already taken and is not reported.
    Two separate words pointing two ways ("Pacote internet movel": movel ->
    material, internet -> communication) is a question nobody has answered
    yet. Answering it with a rule at the top that covers both words
    ("internet movel") silences it for good.
    """
    if supplier_rule and supplier_rule.get("force_account"):
        return []                       # the supplier decides, not the words
    desc = _norm(description)
    won, out = None, []
    for keywords, account, reason in config.KEYWORD_RULES:
        if won is None:
            for k in keywords:
                spans = _kw_spans(k, desc)
                if spans:
                    won = (account, spans)
                    break
            continue
        if account == won[0] or any(account == a for _k, a, _r in out):
            continue
        for k in keywords:
            free = [(s, e) for s, e in _kw_spans(k, desc)
                    if not any(s < we and ws < e for ws, we in won[1])]
            if free:
                out.append((k, account, reason))
                break
    return out


def target_account(supplier_rule, amount: float) -> str:
    """The account this supplier normally lands in, placeholders resolved."""
    account = (supplier_rule or {}).get("force_account") or (supplier_rule or {}).get("default_account")
    if not account:
        return ""
    account, _nota = resolve_placeholder(account, amount)
    return account


def keywords_corroborate(inv: Invoice, supplier_rule) -> bool:
    """
    Do the line items look like what this supplier always sells?

    This is the second opinion that lets a badly-read NIF be overruled. A
    number three digits wrong is not evidence of anything on its own, but
    'GASOLINA' on an invoice from a company whose every purchase is fuel is.
    Only real keyword hits count - a line that matched nothing proves nothing.
    """
    amount = inv.total_gross or inv.total_net or 0.0
    target = target_account(supplier_rule, amount)
    if not target:
        return False
    for line_item in inv.lines:
        acct, conf, _reason, kw = classify_line(line_item.description, None)
        if not kw or conf < 0.9:
            continue
        acct, _nota = resolve_placeholder(acct, amount)
        if acct == target:
            return True
    return False


def nif_nearly_equal(scanned: str, max_difs: int = 1):
    """
    A NIF the scan got ALMOST right.

    Angolan NIFs share long prefixes - most of ours only start to differ
    around the seventh digit - so a single misread digit lands on a number
    that looks perfectly plausible and belongs to nobody. In one month that
    happened twice: an 8 read as a 6 and a 0 read as a 3, in two
    supermarkets' NIFs.

    Same length, exactly one digit different, and EXACTLY ONE candidate.
    Two candidates means two real suppliers are one digit apart, and guessing
    between them would be worse than leaving the row blank for you.

    -> (nif_conhecido, regra, posicao) ou (None, None, 0)
    """
    scanned = (scanned or "").strip()
    if not scanned.isdigit():
        return None, None, 0        # '001234567LA041' (a BI) and friends: not for this

    findings = nif_candidates(scanned, max_difs)
    # the same supplier registered under several keys is still one supplier
    unique = {id(r) for _k, r, _p, _n in findings}
    if len(findings) != 1 and len(unique) != 1:
        return None, None, 0
    key, rule, pos, _n = findings[0]
    return key, rule, pos


def nif_candidates(scanned: str, max_difs: int = 1) -> list:
    """
    Every registered NIF within max_difs digits.
    -> [(nif, regra, posicao_do_1o_digito, quantos_digitos)]

    At one digit this is almost always a single answer. At three it is not -
    our NIFs share long prefixes, so half a dozen suppliers can sit that
    close. That is why the caller has to narrow it down by other means
    instead of picking the nearest.
    """
    scanned = (scanned or "").strip()
    if not scanned.isdigit():
        return []
    out = []
    for key, rule in config.SUPPLIERS.items():
        if not key.isdigit() or key == scanned:
            continue
        if len(key) == len(scanned):
            diffs = [i for i, (a, b) in enumerate(zip(key, scanned)) if a != b]
            if 1 <= len(diffs) <= max_difs:
                out.append((key, rule, diffs[0] + 1, len(diffs)))
        elif abs(len(key) - len(scanned)) == 1:
            # A DROPPED digit, not a wrong one. A hardware store's NIF came off
            # the scan as nine digits - every one of them correct
            # and in order, just one missing. Counted as a single mistake.
            short_s, long_s = sorted((key, scanned), key=len)
            pos = _deletion_position(short_s, long_s)
            if pos is not None:
                out.append((key, rule, pos, 1))
    return sorted(out, key=lambda x: x[3])


def _deletion_position(short_s: str, long_s: str):
    """
    Is `curto` exactly `longo` with ONE digit removed?
    -> a posicao (1-based) do digito a mais, ou None.
    """
    if len(long_s) != len(short_s) + 1:
        return None
    i = 0
    for j, c in enumerate(long_s):
        if i < len(short_s) and short_s[i] == c:
            i += 1
        elif j - i:                 # we had already skipped one: that makes two errors
            return None
    return len(short_s) + 1 if i == len(short_s) else None


def nif_rescue_note(inv: Invoice) -> tuple:
    """
    -> (nif_a_escrever, nota) when a one-digit rescue applies, else ("", "").
    The corrected NIF is written: a number that belongs to nobody is worse
    than one that belongs to a supplier we know, and the note says exactly
    which digit moved so you can check it against the paper in one glance.
    """
    scanned = scanned_nif(inv)
    if scanned and scanned in config.SUPPLIERS:
        # An exact hit is normally the end of it. But if ANOTHER supplier sits
        # one digit away, a single misread digit lands silently on the wrong
        # company with no sign that anything happened. Say so.
        neighbour, rule_v, pos_v = nif_nearly_equal(scanned)
        # Only worth saying when picking the wrong one would CHANGE something.
        # Two fuel companies' entries are a digit apart and both book to 75213,
        # so flagging every fuel invoice would be pure noise.
        same_target = (rule_v is not None
                         and target_account(rule_v, 0.0)
                         == target_account(config.SUPPLIERS[scanned], 0.0))
        if neighbour and rule_v is not config.SUPPLIERS[scanned] \
                and not same_target:
            return "", (f"ATENCAO: o NIF '{scanned}' difere num digito "
                        f"(posicao {pos_v}) do de {rule_v['name']} "
                        f"('{neighbour}') - confirmar que e mesmo "
                        f"{config.SUPPLIERS[scanned]['name']}")
        return "", ""
    if not scanned:
        return "", ""
    nif, supplier_rule, pos = nif_nearly_equal(scanned)
    if not nif:
        return "", ""
    return nif, (f"NIF lido '{scanned}' nao existe nos fornecedores; difere "
                 f"num digito (posicao {pos}) do NIF '{nif}' de "
                 f"{supplier_rule['name']} - usei esse - CONFIRMAR")


def trusted_nif(inv: Invoice, rule) -> tuple:
    """
    Some suppliers' NIFs we hold are more reliable than the scan. For those,
    the stored NIF is written to the row and the scanned one is named in a note.
    -> (nif_to_write, note_or_empty)
    """
    scanned = scanned_nif(inv)
    if not rule:
        return scanned, ""
    stored = next((k for k, v in config.SUPPLIERS.items()
                   if k.isdigit() and v is rule), "")
    if not stored or stored == scanned:
        return scanned, ""
    # NIF unreadable but we HAVE this supplier: trust what we have on file.
    if not scanned:
        return stored, (f"NIF ilegivel na factura - usei o NIF '{stored}' "
                        f"que temos para {rule['name']}")
    if not (config.TRUST_ALL_STORED_NIFS or rule.get("nif_trusted")):
        # not trusted enough to overwrite, but still worth saying out loud.
        # This also catches suppliers matched by a trading name (a store's
        # name -> the chain that owns it), which a name-by-name scan would miss.
        return scanned, (f"NIF lido '{scanned}' nao bate com o NIF '{stored}' "
                         f"que temos para {rule['name']} - CONFIRMAR")
    return stored, (f"NIF lido '{scanned}' substituido pelo NIF '{stored}' "
                    f"que temos para {rule['name']} - CONFIRMAR")


def resolve_placeholder(account: str, group_net: float) -> tuple:
    """
    Expand a placeholder into a real PGC account.
    MEALS is decided on the INVOICE TOTAL, which is what gets passed in here.
    GROCERIES and PET have no threshold at all.
    -> (account, note_or_empty)
    """
    if account == "MATERIAL":
        note = ("material de obra -> 7131 MATERIAS DIVERSOS. "
                "You asked to be notified on these.")
        return config.MATERIAL_ACCOUNT, (note if config.MATERIAL_ALWAYS_REVIEW else "")

    if account == "GROCERIES":
        # supermarket food is ALWAYS 7282, whatever the value. A shop that is
        # mostly cleaning products lands on 752281 instead, because the
        # majority group decides the whole invoice, not this rule.
        return config.GROCERIES_ACCOUNT, ""

    if account == "PET":
        return config.PET_ACCOUNT, ""

    if account in ("MEALS", "FOOD"):        # FOOD kept as an old alias
        t = config.FOOD_THRESHOLD
        if group_net > t:
            acct, label = config.FOOD_ACCOUNT_HIGH, "despesas de representacao"
        else:
            acct, label = config.FOOD_ACCOUNT_LOW, "pessoal alimentacao"
        note = ""
        # near the line -> ask a human, the rule is a heuristic not a law
        if abs(group_net - t) <= t * config.FOOD_BORDERLINE:
            note = (f"refeicao de {group_net:,.2f} Kz esta perto do limite "
                    f"de {t:,.0f} Kz -> escolhi {acct} ({label}). CONFIRMAR.")
        return acct, note

    return account, ""


def doc_year_problem(inv: Invoice, known_refs=None) -> str:
    """
    'FR FR1026/4439' on an invoice dated 2026 is almost always an OCR digit
    swap. We FLAG it - we never rewrite the supplier's document reference.
    """
    if not config.CHECK_DOC_YEAR or not inv.doc_date or not inv.doc_number:
        return ""
    year = str(inv.doc_date.year)
    groups = re.findall(r"\d{4}", inv.doc_number)
    if not groups or year in inv.doc_number:
        return ""
    # a 4-digit group already seen in this supplier's own references is part of
    # their series, not a misread digit (a series like "FR2726S2784N").
    seen = "".join(known_refs or [])
    for g in groups:
        if g in seen:
            continue
        diffs = sum(1 for a, b in zip(g, year) if a != b)
        if diffs == 1:
            return (f"numero da factura tem '{g}' mas a factura e de {year} "
                    f"- provavel erro de leitura, CONFIRMAR no papel")
    return ""


def is_proforma(inv: Invoice) -> bool:
    """
    A factura pro-forma is a quotation, not an accounting document. It never
    reaches an expense account however clear its line items are.
    """
    num = _norm(inv.doc_number).replace(" ", "")
    typ = _norm(inv.doc_type).replace(" ", "")
    for p in config.PROFORMA_PREFIXES:
        p = _norm(p)
        if num.startswith(p) or typ == p:
            return True
    # ONLY the document's own type and number decide this. inv.notes is prose
    # the model writes, and a real invoice routinely names the quotation it
    # came from: page 17 of April was "Factura FT 2026/1" carrying
    # "Ref. ao Doc.: PP FPF_V.2026/1", and that reference alone pushed a water
    # pump into 4811. A mention anywhere else is a flag, never an account.
    haystack = " ".join(_norm(x) for x in (inv.doc_type, inv.doc_number))
    return any(_norm(w) in haystack for w in config.PROFORMA_WORDS)


def proforma_mentioned(inv: Invoice) -> str:
    """
    The document is NOT a pro forma, but says 'proforma' somewhere in the
    prose. Worth a line in the review, worth nothing in the ledger.
    """
    if is_proforma(inv):
        return ""
    notes = _norm(inv.notes)
    if any(_norm(w) in notes for w in config.PROFORMA_WORDS):
        return ("o documento menciona uma pro-forma (referencia ao orcamento?) "
                "mas foi lancado como factura normal - confirmar se e a factura")
    return ""


def invoice_type(inv: Invoice) -> str:
    """Column P: the document type as printed on the invoice (FT, FR, FG, GF...)."""
    if is_proforma(inv):
        return ""                      # column P stays blank for pro formas
    t = (inv.doc_type or "").strip().upper()
    if t in config.KNOWN_INVOICE_TYPES:
        return t
    for known in config.KNOWN_INVOICE_TYPES:               # e.g. "FR VD.2026/359"
        if _norm(inv.doc_number).startswith(_norm(known)):
            return known
    return ""


def unreadable_fields(inv: Invoice, rule) -> list:
    """
    Which of the fields we cannot invent came back unreadable.
    The supplier counts as readable if we got a NIF, or if the name matched a
    rule in config.SUPPLIERS (a NIF hidden under the PAGO stamp, but the name
    still identifies the supplier).
    """
    missing = []
    if not scanned_nif(inv) and not rule:
        missing.append("fornecedor (NIF/nome)")
    if not (inv.doc_number or "").strip():
        missing.append("numero da factura")
    if not inv.doc_date:
        missing.append("data da factura")
    return missing


def similar_known_series(inv: Invoice, known_refs):
    """
    'FR6826S20892N/B19653' vs a series already seen for this supplier that
    differs by ONE character is probably a misread digit on bad print.
    Returns (fixed_number, note). When exactly ONE known series is one
    character away, the number is rewritten with that series (31/10, the same
    treatment as a misread NIF) and the note says so. With several candidates
    it is only flagged, because a convenience-store chain runs a different
    series per store and we cannot tell which one this is.
    """
    if not config.FLAG_SIMILAR_DOC_SERIES or not known_refs:
        return "", ""
    mine = "".join((inv.doc_number or "").upper().split())
    if not mine:
        return "", ""

    def series(ref: str) -> str:
        # everything after the last "/" is this invoice's own sequential id
        # (TCA2026/003 vs TCA2026/005 are two different invoices, not a misread)
        return ref.rsplit("/", 1)[0] if "/" in ref else ref

    mine_series = series(mine)
    if any(series(ref) == mine_series for ref in known_refs):
        return "", ""                      # a series we already know: nothing to fix
    near = {}                              # known series one character away -> position
    for ref in sorted(known_refs):
        ref_series = series(ref)
        if len(ref_series) != len(mine_series):
            continue
        diffs = [i for i, (a, b) in enumerate(zip(ref_series, mine_series))
                 if a != b]
        if len(diffs) == 1:
            near.setdefault(ref_series, diffs[0])
    if not near:
        return "", ""
    if len(near) > 1:
        ref_series, i = next(iter(near.items()))
        return "", (f"serie '{mine_series}' difere em 1 caracter de "
                    f"'{ref_series}' ja vista deste fornecedor (posicao "
                    f"{i + 1}: '{mine_series[i]}' vs '{ref_series[i]}') "
                    f"- CONFIRMAR no papel")
    (ref_series, i), = near.items()
    # write the known series into the number as printed (spaces kept): the
    # position counts non-space characters, like the normalised copy above
    chars, seen = list(inv.doc_number), -1
    for k, ch in enumerate(chars):
        if not ch.isspace():
            seen += 1
            if seen == i:
                chars[k] = ref_series[i]
                break
    return "".join(chars), (
        f"serie '{mine_series}' lida na factura, trocada por '{ref_series}' "
        f"(ja vista deste fornecedor; posicao {i + 1}: '{mine_series[i]}' -> "
        f"'{ref_series[i]}') - CONFIRMAR no papel")


def minimal_row(inv: Invoice, bank: str, journal: int, missing: list,
                rule) -> JournalRow:
    """
    Supplier / number / date unreadable -> book ONLY what we are sure of:
    the value, and the fields that come from the run itself. No CONTA, so the
    row is a bank movement and stays invisible to the expense side until you
    complete it by hand (e.g. from the AGT list for that supplier).
    """
    gross = inv.total_gross or round((inv.total_net or 0) + (inv.total_vat or 0), 2)
    if not gross and inv.lines:
        gross = round(sum(l.amount * (1 + l.vat_rate / 100.0) for l in inv.lines), 2)

    name = (inv.supplier_name or "").strip()
    descs = "; ".join(l.description for l in inv.lines if l.description)
    # line items only; the supplier name is a last resort when nothing was read
    description = (descs or name or "(factura ilegivel)")[:60]

    # The identity columns stay blank, but the LINES may still be perfectly
    # readable - an INSS receipt with no supplier NIF is still an INSS
    # payment. Take the account from a keyword when one matches.
    # The account with the largest value wins, like any other invoice. It used to
    # be the LAST line's: one phone top-up at the bottom of a large
    # supermarket receipt sent all of it to 75220.
    account, kw_text = config.ACC_RECLASSIFY, "(factura ilegivel - sem classificacao)"
    tally = {}
    for line in inv.lines:
        acct, conf, reason, kw = classify_line(line.description, None)
        if conf >= config.REVIEW_THRESHOLD:
            acct, _note = resolve_placeholder(acct, inv.total_gross or 0.0)
            t = tally.setdefault(acct, {"net": 0.0, "pairs": []})
            t["net"] += line.amount
            if (kw, reason) not in t["pairs"]:
                t["pairs"].append((kw, reason))
    if tally:
        account = max(tally, key=lambda a: tally[a]["net"])
        kw_text = "; ".join(f"{k} -> {account} ({r.split(' - ')[0]})"
                            for k, r in tally[account]["pairs"])

    reason = ("FACTURA ILEGIVEL: " + ", ".join(missing) +
              f". Lancada em {account} sem NIF/numero/data. "
              "Completar a mao (lista AGT do fornecedor).")
    if not gross:
        reason += " | VALOR tambem ilegivel - confirmar no extracto bancario."

    return JournalRow(
        txn_date=inv.doc_date,                  # blank when the date is unreadable
        description=description,
        cash_in=0.0,
        cash_out=round(gross, 2),
        bank_cx=bank,
        movement_type=(rule or {}).get("movement_type", "COMPRA"),
        entity_nif="",          # H blank
        invoice_number="",           # I blank
        invoice_date=None,        # J blank
        cost_centre="",       # K blank
        partial=None,          # L blank
        supplier_vat_amount=None,   # M blank
        supplier_retention_amount=None,
        journal=journal,
        invoice_type="",          # P blank
        account=account,
        supplier_vat_account="",     # R blank
        supplier_retention_account="",
        bank_gl_account=config.BANK_MAP.get(bank, ""),
        keywords_used=kw_text,
        confidence=0.0,
        review_reason=reason,
        origin=inv.source_file,     # the only handle on an illegible scan
    )


def account_doubts(doubts, resolved, winner, restaurant, invoice_net) -> list:
    """
    The questions to ask about lines two rules claim (competing_keywords):
    only when giving the line to the OTHER account would change the account
    of the whole invoice. A doubt that cannot move the booking is not worth
    the accountant's time.
    """
    nets = {a: r["net"] for a, r in resolved.items()}
    asked = []
    for line, acct, kw, others in doubts:
        mine, _ = resolve_placeholder(acct, invoice_net)
        for k, other, _reason in others:
            if (kw, k) in config.SETTLED_DOUBTS:
                continue                # answered already
            if restaurant and other in ("GROCERIES", "FOOD"):
                other = "MEALS"
            theirs, _ = resolve_placeholder(other, invoice_net)
            if theirs == mine:
                continue
            moved = dict(nets)
            moved[mine] = moved.get(mine, 0.0) - line.amount
            moved[theirs] = moved.get(theirs, 0.0) + line.amount
            new_winner = max(moved.items(), key=lambda kv: kv[1])[0]
            if new_winner == winner:
                continue
            asked.append(
                f"DUVIDA DE CONTA: '{line.description[:45]}' - '{kw}' da {mine}, "
                f"mas '{k}' da {theirs}; com {theirs} a factura ia para "
                f"{new_winner} - QUAL E A CONTA CERTA?")
    return asked


def build_rows(inv: Invoice, chart: dict, bank: str, journal: int,
               known_refs=None) -> list:
    """
    Turn one Invoice into ONE JournalRow.

    Lines are classified individually, their values are added up per account,
    and the account holding the largest share absorbs the WHOLE invoice.
    Nothing is split - not by VAT rate, not by account. A row carries the
    full net, the full IVA (every rate summed) and the full retention.

    If the winning account holds less than config.MAJORITY_THRESHOLD % of the
    value, the row is still booked there but flagged with the real percentage.
    """
    normalize_vat_inclusive(inv)
    rule = find_supplier_rule(inv)

    # --- unreadable supplier / number / date -> minimal row, nothing invented
    missing = unreadable_fields(inv, rule)
    if missing and config.MINIMAL_ROW_ON_UNREADABLE:
        return [minimal_row(inv, bank, journal, missing, rule)]

    # --- pass 1: classify each line, accumulate value per (placeholder) account
    tally = defaultdict(lambda: {"net": 0.0, "descs": [], "conf": 1.0,
                                 "reasons": set(), "kw": []})
    restaurant = bool((rule or {}).get("restaurante"))

    # A talho invoice carrying drinks is a meal; meat on its own is shopping.
    if not restaurant and (rule or {}).get("meal_if_drinks"):
        restaurant = any(
            _kw_match(d, _norm(l.description))
            for l in inv.lines for d in config.DRINK_KEYWORDS)

    doubts = []         # (line, its account, keyword, [(keyword, account, reason)])
    for line in inv.lines:
        acct, conf, reason, kw = classify_line(line.description, rule)
        # At a restaurant there are no groceries: a "batata" line is part of a
        # dish, not a shopping bag. Every food line becomes a MEAL and the
        # INVOICE TOTAL alone decides 75224 vs 7282.
        if restaurant and acct in ("GROCERIES", "FOOD"):
            acct = "MEALS"
            reason = ("refeicao (fornecedor e restaurante)"
                      if (rule or {}).get("restaurante")
                      else "refeicao (ha bebidas na factura)")
        others = competing_keywords(line.description, rule)
        if others:
            doubts.append((line, acct, kw, others))
        t = tally[acct]
        t["net"] += line.amount
        t["descs"].append(line.description)
        t["conf"] = min(t["conf"], conf)
        # how the account was chosen is reported in PALAVRAS_CHAVE, not as a flag
        if kw and (kw, reason) not in t["kw"]:
            t["kw"].append((kw, reason))

    if not tally:       # nothing readable: still make a row, fully flagged
        acct = (rule or {}).get("default_account") or config.ACC_RECLASSIFY
        t = tally[acct]
        t["net"] = inv.total_net
        t["descs"] = ["(no line items read)"]
        t["conf"] = 0.2
        t["reasons"] = {"no line items readable from scan"}
        t["kw"] = [("(nada legivel)", "sem linhas")]

    # --- pass 2: resolve placeholders, then merge (two placeholders can land
    #             on the same real account)
    resolved = defaultdict(lambda: {"net": 0.0, "descs": [], "conf": 1.0,
                                    "reasons": set(), "kw": []})
    invoice_net = sum(t["net"] for t in tally.values())
    for acct, t in tally.items():
        # FOOD is judged on the invoice total, not on its own slice. Lines read
        # with no values fall back to the printed total: a large meal with
        # zero-value lines was judged as worth 0 -> 7282.
        acct, note = resolve_placeholder(
            acct, invoice_net or t["net"] or inv.total_net or inv.total_gross)
        r = resolved[acct]
        r["net"] += t["net"]
        r["descs"].extend(t["descs"])
        r["conf"] = min(r["conf"], t["conf"])
        r["reasons"] |= t["reasons"]
        for pair in t["kw"]:
            if pair not in r["kw"]:
                r["kw"].append(pair)
        if note:
            r["reasons"].add(note)

    # --- pass 3: the largest account absorbs the whole invoice ---
    winner, win = max(resolved.items(), key=lambda kv: kv[1]["net"])
    total_net = invoice_net or inv.total_net
    share = (win["net"] / total_net * 100.0) if total_net else 100.0

    reasons = set(win["reasons"])
    if not is_proforma(inv):
        asked = account_doubts(doubts, resolved, winner, restaurant,
                               invoice_net or inv.total_net or inv.total_gross)
        if asked:
            reasons |= set(asked)
            win["conf"] = min(win["conf"], 0.60)

    # A pro forma is a quotation, not an accounting document: whatever the
    # lines say, it goes to ACC_RECLASSIFY and column P stays blank.
    proforma = is_proforma(inv)
    def _kw_text(acct, pairs):
        """'cola, mastique -> 7131 (material de obra)' - grouped by reason."""
        by_reason = {}
        for k, r in pairs:
            short = r.split(" - ")[0].split(" (")[0].strip()
            by_reason.setdefault(short, []).append(k)
        return "; ".join(f"{', '.join(ks)} -> {acct} ({r})"
                         for r, ks in by_reason.items())

    keywords_used = _kw_text(winner, win["kw"])
    if rule is None:
        nif_txt = scanned_nif(inv) or "sem NIF"
        keywords_used = f"{keywords_used} || FORNECEDOR NAO REGISTADO ({nif_txt})"

    if proforma:
        # the line-level reasoning is moot: nothing about the lines can move it
        reasons = set()
        winner = config.ACC_RECLASSIFY
        keywords_used = "(pro-forma: conta decidida pelo tipo de documento)"
        reasons.add(f"factura PRO-FORMA - nao e documento contabilistico, "
                    f"fica em {config.ACC_RECLASSIFY}")

    losers = {} if proforma else {a: d for a, d in resolved.items() if a != winner}
    if losers:
        absorbed = "; ".join(
            _kw_text(a, d["kw"]) + f" [{d['net'] / total_net * 100:.0f}%]"
            for a, d in sorted(losers.items(), key=lambda kv: -kv[1]["net"])
            if total_net)
        if absorbed:
            keywords_used = f"{keywords_used} || absorvido: {absorbed}"
        if share < config.MAJORITY_THRESHOLD:
            reasons.add(f"ATENCAO: {winner} so representa {share:.0f}% da "
                        f"factura (limite {config.MAJORITY_THRESHOLD:.0f}%) "
                        f"- CONFIRMAR a conta")

    # A company can refuse an account outright (an IT company: no 7131). The keywords
    # still say what they found; the row waits in the replacement account.
    remap = None if proforma else config.ACCOUNT_REMAP.get(winner)
    # ...unless a keyword the client already settled won it (cable ties and
    # "mangas" are 7131, decided)
    keep = getattr(config, "REMAP_KEEP_WORDS", ()) or ()
    if remap and any(k in keep for k, _r in win["kw"]):
        remap = None
    if remap:
        new_acct, why = remap
        keywords_used = f"{keywords_used} || {winner} -> {new_acct} ({why})"
        reasons.add(f"seria {winner}, mas {why} - DECIDIR a conta")
        winner = new_acct

    # The row carries the WHOLE invoice. The printed totals are the authority:
    # line sums drift by cents after an IVA-incluido conversion, and the paper
    # is what the supplier will be paid.
    net_value = round(total_net, 2)
    if inv.total_net:
        if abs(total_net - inv.total_net) <= 1.0:
            net_value = round(inv.total_net, 2)
        else:
            reasons.add(f"linhas somam {total_net:,.2f} mas a factura diz "
                        f"{inv.total_net:,.2f} - usei o total da factura")
            net_value = round(inv.total_net, 2)
    vat_value = round(inv.total_vat if inv.total_vat
                      else sum(l.amount * l.vat_rate / 100.0 for l in inv.lines), 2)
    ret_value = round(inv.retention or 0.0, 2)

    # SAIDA is what actually leaves the account, so the PRINTED TOTAL wins.
    # Recomputing net + IVA ignores discounts: a supplier's 5% discount
    # made 115.579,48 + 15.372,07 = 130.951,55 when the invoice said
    # 125.172,57. The printed total already has the discount inside it.
    # Retention is NOT subtracted: the printed total already includes it. It
    # is still reported in VALOR RET FORN / CONTA RET FORN.
    cash_out = round(net_value + vat_value, 2)
    if inv.total_gross:
        printed = round(inv.total_gross, 2)
        # A retention the client paid is already taken out of the printed total
        if abs(printed - cash_out) > 1.0 and abs(printed - (cash_out - ret_value)) > 1.0:
            reasons.add(f"liquido calculado {cash_out:,.2f} != total impresso "
                        f"{inv.total_gross:,.2f} (desconto?) - usei o impresso")
        cash_out = printed

    vat_acct = config.ACC_VAT_OTHER
    if config.VAT_FOLLOWS_ACCOUNT and winner in config.STOCK_ACCOUNTS:
        vat_acct = config.ACC_VAT_STOCK
    if vat_value == 0:
        vat_acct = ""

    kind = invoice_type(inv)
    if not validate_account(winner, chart):
        reasons.add(f"account {winner} is NOT in the PGC chart - check config.py")
    if winner == config.ACC_RECLASSIFY and not proforma and not remap:
        reasons.add(f"sem conta: ficou em {config.ACC_RECLASSIFY}, "
                    f"precisa de conta manual")
    if not kind and not proforma:
        reasons.add(f"could not read FACT TIPO from '{inv.doc_number}'")
    year_problem = doc_year_problem(inv, known_refs)
    if year_problem:
        reasons.add(year_problem)
    fixed_number, series_note = similar_known_series(inv, known_refs)
    if series_note:
        reasons.add(series_note)
    invoice_number = fixed_number or inv.doc_number
    if (rule or {}).get("aviso"):
        reasons.add(rule["aviso"])
    nif_to_write, nif_note = trusted_nif(inv, rule)
    rescued, rescue_note = nif_rescue_note(inv)
    if rescued:                       # the rescue is more explicit than the generic note
        nif_to_write, nif_note = rescued, rescue_note
    elif rescue_note:                  # neighbour warning: does not change the NIF as written
        reasons.add(rescue_note)
    if not nif_note:
        nif_note = nif_problem(inv)
    if nif_note:
        reasons.add(nif_note)
    # The one test that catches every case, now and later: is the NIF we are
    # about to write the NIF that was on the paper? If not, WE put it there.
    nif_comment = ""
    if not proforma and (nif_to_write or "") != scanned_nif(inv):
        nif_comment = nif_note or (
            f"NIF '{nif_to_write}' atribuido por nos a partir da base de "
            f"fornecedores - nao foi lido na factura - CONFIRMAR")
    mention = proforma_mentioned(inv)
    if mention:
        reasons.add(mention)
    if config.BLOCK_ZERO_VALUE_ROWS and cash_out == 0 and (inv.total_gross or 0) != 0:
        reasons.add(
            f"VALOR ZERO: nao consegui ler os valores das linhas, mas a "
            f"factura vale {inv.total_gross:,.2f}. NAO LANCADA - reprocessar.")

    return [JournalRow(
        txn_date=inv.doc_date,
        description="; ".join(win["descs"])[:60],
        cash_in=0.0,
        cash_out=cash_out,
        bank_cx=bank,
        # A pro forma is a quotation, so there is no supplier to book against
        # and no document to report: G to K stay blank, exactly as for an
        # illegible scan. Only the money and the date are real.
        movement_type="" if proforma else (rule or {}).get("movement_type", "COMPRA"),
        entity_nif="" if proforma else (nif_to_write or ""),
        invoice_number="" if proforma else invoice_number,
        invoice_date=None if proforma else inv.doc_date,
        cost_centre="" if proforma else config.DEFAULT_COST_CENTRE,
        partial=None,          # L always blank
        supplier_vat_amount=vat_value,
        supplier_retention_amount=ret_value,
        journal=journal,
        invoice_type=kind,
        account=winner,
        supplier_vat_account=vat_acct,
        supplier_retention_account=config.ACC_SUPPLIER_RETENTION if ret_value else "",
        bank_gl_account=config.BANK_MAP.get(bank, ""),
        keywords_used=keywords_used,
        confidence=win["conf"],
        review_reason=" | ".join(sorted(reasons)),
        origin=inv.source_file,
        nif_comment=nif_comment,
        ref_comment=series_note if fixed_number and not proforma else "",
        unregistered_nif="" if (rule is not None or proforma) else (scanned_nif(inv) or ""),
        unregistered_name="" if (rule is not None or proforma) else (inv.supplier_name or ""),
    )]
