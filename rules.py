"""
rules.py - the engine's rules: accounts, tolerances, behaviour switches,
and the keyword and statement rules that classify invoices and bank
movements. Shared by every company the pipeline keeps the books for.

What belongs to ONE office or company (suppliers, NIFs, bank accounts,
one-off page corrections) lives in profiles/, not here. config.py puts
the two together; every module reads `config.X`.

All account codes are checked against chart_of_accounts.txt (Angolan PGC).
"""
import re

# ---------------------------------------------------------------------------
# FIXED ACCOUNTS (confirmed against the PGC chart)
# ---------------------------------------------------------------------------
ACC_VAT_STOCK   = "34511"   # IVA SUPORTADO EXISTENCIAS (materials)
ACC_VAT_INVESTMENTS = "34512"   # IVA SUPORTADO MEIOS FIXOS E INVESTIMENTOS
ACC_VAT_OTHER        = "34513"   # IVA SUPORTADO OUTROS BENS E SERVICOS
ACC_SUPPLIERS    = "32121"   # Fornecedores correntes - nacionais
ACC_SUPPLIER_RETENTION  = "34921"   # RET 6.50% PAGAR — retention withheld from supplier
# Anything we cannot place goes here - a readable invoice whose account we do
# not know, and an invoice we could not read at all. You reclassify it later.
ACC_RECLASSIFY   = "4811"    # MOV BANCARIOS EM RECONCILIACAO
ACC_RECLASS_EXPENSE    = "75299"   # DESPESAS POR RECLASSIFICAR (kept, not used)

# ---------------------------------------------------------------------------
# INVOICE <-> STATEMENT MATCHING
# ---------------------------------------------------------------------------
# Acceptable gap between the invoice and what the bank paid. Below this it is
# rounding/misreading; above it the row is flagged for you to check.
VALUE_TOLERANCE = 2500.0       # AKZ
# When more than one movement falls inside the tolerance, the closest one is
# only accepted if it is AT LEAST this many times closer than the next one.
# 0.14 against 371.86 passes; 1,200 against 1,300 does not.
DECISIVE_TOLERANCE = 10.0
# Acceptable gap between a movement and the SUM of several unused invoices.
# Only used to warn (match.suggest_sums), never to pair on its own.
SUM_TOLERANCE = 200.0         # AKZ
# One invoice paid by two movements on DIFFERENT days (match pass 4c): at most
# this many days apart. A real split payment came on two consecutive days;
# without the limit a 7,000 card payment plus a 5,000 phone top-up a week
# later "paid" a 12,000 fuel receipt.
SPLIT_PAYMENT_MAX_DAYS = 3

# An invoice can be paid before the date printed on it (document issued
# later) or long after it.
DAYS_BEFORE  = 60
DAYS_AFTER = 365

RETENTION_RATE = 6.5            # % — used only to sanity-check what we read

# Imposto Predial Urbano: rent is paid 15% short,
# the tenant withholds the IPU and pays it to the State by RUPE. A RENT invoice
# with no IVA paid at exactly 85% pairs, and the 15% goes in the retention
# columns against this account (100,000.00 -> 85,000.00 + 15,000.00).
IPU_RATE = 15.0
ACC_IPU = "34941"               # IP 15% PAGAR
IPU_WORDS = ("renda", "arrendamento", "aluguer")

# What an invoice withholds is owed to the State (PAGAR); the RUPE /
# "Pagamentos ao Estado" that pays it goes to the matching PAGO account
# (34921 on the invoice, 34922 on the payment; IPU the same way).
TAX_PAID_ACCOUNT = {
    ACC_SUPPLIER_RETENTION: "34922",   # RET 6.50% PAGO
    ACC_IPU: "34942",                  # IP 15% PAGO
}

# ---------------------------------------------------------------------------
# BEHAVIOUR SWITCHES
# ---------------------------------------------------------------------------
# ONE INVOICE = ONE ROW. Lines are still classified one by one, but the
# account holding the largest share of the value absorbs the whole invoice.
# Nothing splits: not by VAT rate, not by account.
#
# If the winning account holds less than this % of the invoice, the row is
# still booked there but flagged so you can check it.
# How many digits of a NIF may be wrong and still be rescued.
# 1 digit is enough on its own. Beyond that, confirmation is required: the
# supplier must be nif_trusted AND the invoice lines must match what it
# always sells. Two weak clues agreeing are worth more than one strong one.
NIF_MAX_DIGITS = 3

MAJORITY_THRESHOLD = 50.0

# False -> every row uses ACC_IVA_OUTROS (34513), whatever the account is.
# True  -> materials use ACC_IVA_EXISTENCIAS (34511), the rest 34513.
VAT_FOLLOWS_ACCOUNT = False

# Flag (never silently rewrite) an invoice number whose year looks like an
# OCR digit swap:  "FR FR1026/4439" on a 2026 invoice.
CHECK_DOC_YEAR = True

# Never book a row worth 0 when the invoice itself is not worth 0.
BLOCK_ZERO_VALUE_ROWS = True

# When the supplier, the document number or the date cannot be read, book a
# MINIMAL ROW: only the fields we are sure of (the ones that come from the run
# itself) plus the value. No CONTA, no NIF, no FACT_NUM. The row is a bank
# movement only, invisible to the expense side, and flagged. You complete it
# by hand later - e.g. from the AGT list of invoices issued to the supplier.
MINIMAL_ROW_ON_UNREADABLE = True

# Flag (never rewrite) a document number that is one character away from a
# series already seen for the same supplier. Convenience-store chains use a
# different series per store, so an automatic correction would do more harm
# than good.
FLAG_SIMILAR_DOC_SERIES = True

# Project/construction materials -> MATERIAS DIVERSOS (class 7 = custos)
MATERIAL_ACCOUNT = "7131"
MATERIAL_ALWAYS_REVIEW = False  # no notice when an invoice lands on 7131

# Only consulted when IVA_FOLLOWS_ACCOUNT is True (currently off).
STOCK_ACCOUNTS = {"7111", "7121", "7131", "7141", "7151"}

# ---------------------------------------------------------------------------
# FOOD & DRINK — decided by VALUE, not by supplier.
#   Above the threshold  -> 75224 DESPESAS DE REPRESENTACAO
#       (a big bill means an owner was entertaining, on the company NIF)
#   At or below          -> 7282  PESSOAL ALIMENTACAO  (staff food)
#
# NOTE: the threshold is applied to the INVOICE TOTAL. Food only ever decides
# the account when it is the majority of the bill (see MAJORITY_THRESHOLD),
# so a 196 Kz bottle of water inside a construction invoice is absorbed into
# the material account and never reaches this rule.
# ---------------------------------------------------------------------------
MEDICAL_ACCOUNT   = "7284"      # PESSOAL ASSISTENCIA MEDICA (farmacia, medicamentos)

# MEALS = a cooked meal: restaurant, takeaway, delivery, butcher.
#   above the threshold -> 75224 despesas de representacao
#   at or below         -> 7282  pessoal alimentacao
FOOD_ACCOUNT_HIGH = "75224"     # despesas de representacao
FOOD_ACCOUNT_LOW  = "7282"      # pessoal alimentacao
FOOD_THRESHOLD    = 10000.0     # AKZ
FOOD_BORDERLINE   = 0.20        # flag for review if within +/-20% of the threshold

# GROCERIES = food bought at a supermarket or market. ALWAYS 7282, whatever
# the value. A big shop that is mostly cleaning products still goes to
# 752281 instead, because the majority group decides the whole invoice.
GROCERIES_ACCOUNT = "7282"      # pessoal alimentacao

# Pet feed is not food for the staff.
PET_ACCOUNT = "752191"          # OUTROS FORNECIMENTOS

# A talho sells meat for the kitchen AND meat eaten on the spot. The giveaway
# is the DRINKS: meat with beer/refrigerantes on the same invoice is a meal
# (75224 by value), meat on its own is shopping (7282). Only suppliers marked
# "meal_if_drinks" are judged this way - a supermarket shop stays groceries
# however much water is in it.
DRINK_KEYWORDS = [
    "cerveja", "coca cola", "coca-cola", "fanta", "sprite", "sumo",
    "refrigerante", "agua", "vinho", "whisky", "cuca", "nocal", "fino",
    "galao", "cafe", "cha ", "red bull", "tonica", "soda",
]

# ---------------------------------------------------------------------------
# BANK STATEMENT
# ---------------------------------------------------------------------------
ACC_BANK_SERVICES = "7671"     # SERVICOS BANCARIOS
ACC_TRANSFER_CC    = "4818"     # TRANSFERENCIA CONTA CONTA
ACC_CASH          = "4511"     # CAIXA
ACC_SALARIES       = "3612"     # PESSOAL - REMUNERACOES EMPREGADOS

# Rules applied to the STATEMENT DESCRIPTION (not to invoice lines).
# First match wins; the rest stays in 4811 waiting for the invoice.
STATEMENT_RULES = [
    # The IVA on bank charges always comes on its own line, right after the
    # charge. It goes to 34513 and NOT to 7671 - so this rule has to sit above
    # the charges rule.
    (["iva"], ACC_VAT_OTHER, "IVA de encargos bancarios"),

    (["transfer conta a conta", "transferencia conta a conta"],
     ACC_TRANSFER_CC, "transferencia entre contas proprias"),

    # "CA-12345678<morada do balcao>" = levantamento ao balcao (BFA)
    # "ATM-MCX<cartao mascarado> Loc <terminal>" = levantamento em ATM (BAI)
    # "Despesas caixa Obra" = BAI's wording, without the "de" (a month of
    # them was missed, and one was being matched to a supplier invoice).
    (["ca-", "despesas de caixa", "despesas caixa", "levantamento", "atm-"],
     ACC_CASH, "levantamento de caixa"),

    # Salaries: never have an invoice, so they never leave 4811 on their own.
    # "salario" also catches "salarios" (the keyword is a prefix), and the
    # bank writes the employee name before or after - either way, the search
    # runs anywhere in the description.
    (["salario", "salário", "ordenado", "vencimento", "remuneracao"],
     ACC_SALARIES, "salario de empregado"),

    (["comissao", "comissão", "manutencao conta", "despesas transfencia",
      "despesas transferencia", "servico especial"],
     ACC_BANK_SERVICES, "encargos bancarios"),
]

# --- salary sheet --------------------------------------------------------
# The sheet (salarios/*.xlsx) holds the month's NET salary in one cell. The
# payments to the employees leave the bank as separate transfers, so no single
# movement equals that total: if ONE set of transfers adds up to it, they are
# the salaries (3612). Nothing is forced - no set, or more than one, stays in
# 4811 with a note.
SALARY_SHEET_HINT = "calculos"     # the sheet whose name contains this (else the first)
SALARY_NET_CELL   = "AF55"         # total of the net salaries
SALARY_LABEL_CELL = "AF54"         # must say "Salario Liquido": guards against a moved layout
SALARY_PAYMENT_KEYWORDS = ["mb-transf"]   # only these transfers can be salaries
# The sheet has cents, the bank paid whole kwanzas: allow this much per payment.
SALARY_ROUNDING_PER_PAYMENT = 1.0   # AKZ
SALARY_MAX_CANDIDATES = 24          # more than this and the search is refused

# --- transfers between our own accounts (decided 03/11) ----------------------
# "Transfer Compras" -500,000 on Bank01 and "Transfer Compras" +500,000 on
# Bank02 the same day are ONE movement of money. It is booked ONCE, on the
# PAYING statement, against the receiving bank's account (BANK_MAP: 43112);
# the arrival on the receiving statement is left out of its upload, or it would
# be booked twice. Needs the other statement: reconcile.py --other-account PDF.
# Both sides must have no statement rule, the same amount to the cent, dates at
# most this far apart, and a similar description (at least this share of the
# words of the shorter one in common). Above 0.5 on purpose: "Transfer Compras"
# and "Transfer Despesas" share only "transfer" and must NOT pair.
INTERNAL_TRANSFER_MAX_DAYS = 2
INTERNAL_TRANSFER_MIN_SHARED = 0.6

# Bank IVA should be 14% of the charge immediately before it. If it matches,
# we say which charge it came from; if not, it is flagged.
BANK_VAT_RATE = 14.0

# Impostos e servicos externos
ACC_INSS_PAID   = "34912"       # I.N.S.S 11% PAGO
ACC_EXTERNAL_WORK  = "75233"       # TRABALHOS EXECUTADOS NO EXTER


# Most Facturas/Recibo are paid at the counter.
DEFAULT_BANK_CX = "CAIXA"

# ---------------------------------------------------------------------------
# JOURNALS (column O = DIARIO)
#   Choose per run:   python main.py --journal 20
# ---------------------------------------------------------------------------
JOURNAL_MAP = {
    10: "Caixa / faturas pagas em cash",
    20: "Bancos / tesouraria",
    30: "Socios / facturas pagas por terceiros",
}
DEFAULT_JOURNAL = 20
# The journal follows the account unless --journal says otherwise (09/11):
# cash in 10, partners in 30, every bank in DEFAULT_JOURNAL. Before this,
# cash and partner uploads had gone to 20 by default.
BANK_JOURNAL = {"CAIXA": 10, "SOCIOS": 30}

# FACT TIPO (column P) is read from the invoice itself: FR, FT, FG, GF...
KNOWN_INVOICE_TYPES = ["FT", "FR", "FG", "GF", "RC", "NC", "ND"]

# A PRO FORMA is not an accounting document: whatever its lines say, it books
# to ACC_RECLASSIFY and column P (FACT TIPO) stays BLANK. "PP" is therefore
# deliberately NOT in KNOWN_FACT_TIPOS above.
# Country prefixes printed in front of a NIF: stripped on the way in, so
# "AO5999100017" is stored as "5999100017".
NIF_PREFIXES = ["AO"]

# True -> every supplier's stored NIF overrides whatever the scan says.
# False -> only the suppliers marked "nif_trusted": True in SUPPLIERS below.
# True since 04/11: "correct the NIF always if you match the name" (a chain
# store's receipt had its NIF read with a digit missing). The cell still turns
# blue with a comment.
TRUST_ALL_STORED_NIFS = True

PROFORMA_PREFIXES = ["PP"]
PROFORMA_WORDS = ["pro forma", "pro-forma", "proforma", "proforma"]


# ---------------------------------------------------------------------------
# LINE-ITEM KEYWORD RULES (first match wins).
# This is where the tool learns. Every guess you correct -> add the keyword here.
# ---------------------------------------------------------------------------
KEYWORD_RULES = [
    # --- specific rules first: first match wins ---

    # DISAMBIGUATION. These must stay AT THE TOP: each exists because a word
    # further down was stealing them.
    # "prego" is an iron nail BUT also a steak sandwich. A restaurant's "Prego no
    # prato" ended up in 7131 (construction material).
    (["prego no", "prego no prato"],
     "MEALS", "refeicao (prego = bife, nao e o prego de ferro)"),
    # "internet movel" is mobile internet: "movel" alone is furniture (material).
    # Decided 04/12 from a DUVIDA DE CONTA.
    (["internet movel"], "75220", "comunicacao (internet movel - nao e mobiliario)"),
    # "tinta de agua" is water-based paint: the "balde" in it must not send a
    # paint bucket to cleaning material (it was booked to 752281).
    (["tinta de agua"],
     "7131", "material de obra (tinta de agua - o balde e da tinta, nao de limpeza)"),
    # Prefix collisions found against an accountant's own classification:
    # "split" (air-con) caught fibre "Splitters 1:2 FO" -> 11513: 4811 for now.
    # MUST stay above "mangas": "splitters ... com mangas de fusao" is one line.
    (["splitter"],
     "4811", "splitters de fibra - conta ainda por decidir (nao e o 'split' de ar condicionado)"),
    # "manga" (the fruit, 7282) caught "TB. Mangas" (sleeves) and "manga
    # plastica" (plastic sleeving): the accountant says 7131.
    (["mangas", "manga plastica"],
     "7131", "mangas (de fusao/plastico) - material, nao e a fruta"),
    # "brasa" (grilled food) caught cable ties "BRASAJEIRA"/"BRASADEIRA"
    # on a tool shop's invoice: the accountant says 7131.
    (["brasadeira", "brasajeira", "abracadeira", "bracadeira"],
     "7131", "abracadeiras - material, nao e 'na brasa'"),
    # A maintenance SERVICE, not the machine: "SG. Manutencao de Ar
    # Condicionados" went to 11513 via "ar condicionado". Accountant: 75226.
    (["manutencao de ar condicionado", "manutencao do ar condicionado",
      "manutencao ar condicionado", "manutencao de aparelhos de ar condicionado"],
     "75226", "manutencao de ar condicionado - servico de conservacao e reparacao"),
    # Buckets are tools (08/11, user: "keep buckets as 75216"). Mop buckets
    # (with a wringer, "espremedor") and rubbish bins stay cleaning; they come
    # first. Both must stay above the cleaning rule, which lists "balde".
    (["balde de lixo", "balde do lixo", "balde limpeza", "balde de limpeza",
      "balde com esprem", "balde c esprem"],
     "752281", "material de limpeza (balde de limpeza/lixo)"),
    (["balde", "baldes"],
     "75216", "ferramentas e utensilios (balde de obra)"),
    # "bacia" is a plastic basin (cleaning) BUT also a toilet bowl (site
    # material). The sanitary forms come first.
    (["bacia de retrete", "bacia wc", "bacia sanit", "bacia suspensa",
      "bacia de sanita", "bacia de loica", "bacia de louca"],
     "7131", "material de obra (bacia sanitaria, nao e bacia de limpeza)"),
    # "choco" (the mollusc, 75224) was catching "CHOCOLATE" at the start of the word.
    # "bon o bon" is always a biscuit. "choco" (the mollusc) was catching it at the start.
    (["bon o bon", "chocolate", "bolacha", "chocolat"],
     "GROCERIES", "bolacha/chocolate de supermercado, nao e refeicao"),
    # "papel" alone goes to office supplies; toilet paper does not.
    (["papel higienico", "papel hig", "papel toalha", "papel de cozinha"],
     "752281", "papel higienico/cozinha -> limpeza e higiene"),
    # "rolo" (paint roller, 75216) was catching electrical wire sold by the
    # roll, two invoices of about a million kwanzas each (06/11).
    (["rolo de fio", "rolos de fio"],
     "MATERIAL", "material de obra (rolo de fio e cabo electrico, nao e rolo de pintura)"),
    # "massa" (site material) was catching pasta and tomato paste
    # (06/11).
    (["massa cotovelo", "massa esparguete", "massa tomate", "massa tomato",
      "massa de tomate"],
     "GROCERIES", "comida de supermercado (massa alimentar, nao e massa de obra)"),
    # "cola" (glue) was catching Coca-Cola (06/11).
    (["coca cola"], "MEALS", "refeicao (coca-cola, nao e cola de obra)"),
    # "pastilha" (brake pads, 75214) was catching throat lozenges
    # (06/11).
    (["mebocaina"], "7284", "farmacia/medicamentos (pastilhas para a garganta)"),
    # "upgrade" (75233) was catching a meal size upgrade at a fast-food counter
    # (06/11).
    (["refeicao"], "MEALS", "refeicao - conta decidida pelo valor (ver FOOD_THRESHOLD)"),


    # JUROS: where interest belongs is still undecided, so it is parked in
    # 4811 on purpose. This rule MUST stay above the INSS one, otherwise
    # "Juros INSS" would book as a social-security contribution.
    (["juros", "juros de mora", "multa"],
     "4811", "juros/multa - conta ainda por decidir, fica para classificar"),

    # Wardrobes: account still undecided (09/11), parked in 4811 like JUROS.
    # MUST stay above the material block: "Guarda-roupa com portas espelhadas"
    # would otherwise go to 7131 via "porta".
    # A fitted "roupeiro" (assembled on site) stays in 75226 via "montagem".
    (["guarda roupa", "guarda fato"],
     "4811", "guarda-roupa (mobiliario) - conta ainda por decidir, fica para classificar"),

    (["inss", "contribuicoes inss", "seguranca social"],
     "34912", "contribuicoes INSS"),

    # IRT paid at the bank with the AGT note as paper -> 34312 (PAGO); the
    # payroll books the liability in 34311 (PAGAR), not this pipeline (26/11).
    # The note can print "Impostos sobre Rendimento do Trabalho do Grupo A"
    # which missed "imposto sobre o rendimento".
    (["irt", "i.r.t", "imposto sobre o rendimento", "por conta de outrem",
      "rendimento do trabalho", "rendimentos do trabalho"],
     "34312", "I.R.T. pago"),

    (["fornecimento", "vedacao", "gradeamento", "portao", "muro", "telhado",
      "cobertura", "canalizacao"],
     "MATERIAL", "fornecimento/execucao em obra -> material"),

    (["contabilidade", "servico contabilidade", "honorarios contabilidade",
      "orcamento", "referente ao orcamento", "subempreitada", "empreitada",
      "obra n", "obra no", "auto de medicao",
      # an UPDATE is external work; a licence/renewal is 752396
      "actualizacao", "atualizacao", "upgrade",
      "seguranca privada", "vigilancia", "porteiro"],
     "75233", "trabalhos executados no exterior"),

    (["cruzeta", "espacador"], "7111", "cruzetas/espacadores -> materias-primas"),

    (["ar condicionado", "ar-condicionado", "split", "climatizacao", "btu"],
     "11513", "equipamento electrico (investimento)"),

    # Vehicle tracking subscription: "MONITORAMENTO MENSAL:
    # VIATURAS LIGEIRAS" went to 11512 because "monitor" (a screen) matches the
    # start of "monitoramento". Accountant, 12/11: 75226. MUST stay above the
    # computer equipment rule.
    (["monitoramento", "monitorizacao"],
     "75226", "monitorizacao de viaturas (GPS) - servico de conservacao e reparacao"),

    (["computador", "portatil", "laptop", "desktop", "monitor", "impressora",
      "teclado", "rato optico", "disco externo"],
     "11512", "equipamento informatico (investimento)"),

    (["iphone", "ipad", "airpods", "smartphone", "tablet", "auscultadores",
      "headphone", "telefone movel", "camara fotografica", "televisao",
      "bluetooth", "altifalante", "coluna de som"],
     "11514", "equipamento electronico (investimento)"),

    (["limpeza", "higiene", "detergente", "inseticida", "lixivia",
      "desinfetante", "sabao", "pa lixo", "saco lixo", "vassoura", "balde plast", "balde de", "esfregona", "rodo", "saco do lixo",
      "esfregona", "rodo", "balde", "esponja", "escova", "papel higienico",
      "guardanapo", "toalha de papel", "desodorizante", "sabonete",
      "shampoo", "champo", "pasta de dentes", "creme de barbear",
      "espanador", "lava chao", "pa de poeira", "pano felpo",
      # as a cash receipt printed it: "BACIA; VASSORRA" (sic)
      "bacia", "vassorra"],
     "752281", "material de limpeza, higiene e conforto"),

    # Radiator coolant is a vehicle consumable bought over the counter, not a
    # repair: it must come before "radiador" below ("AGUA DO RADIADOR" was
    # booked to 75226; the accountant says 75214).
    # the radiator cap is a part, not the radiator repair service (04/12)
    (["tampao do radiador", "tampao de radiador", "tampao radiador",
      "tampa do radiador", "tampa de radiador", "tampa radiador"],
     "75214", "material de conservacao e reparacao (viaturas - tampao do radiador)"),
    (["agua do radiador", "agua de radiador", "agua radiador",
      "liquido do radiador", "liquido de radiador", "liquido radiador"],
     "75214", "material de conservacao e reparacao (viaturas - agua do radiador)"),

    (["reparacao", "reparar", "radiador", "soldar", "solda", "conserto",
      "montagem", "mao de obra", "manutencao", "revisao", "assistencia tecnica",
      # service done on the vehicle (the tyre itself stays in 75214)
      "montagem de pneu", "alinhamento", "equilibragem", "calibragem",
      "mudanca de oleo", "troca de oleo", "despiste"],
     "75226", "servico de conservacao e reparacao"),

    # PARTS. Engine oil and the lubricant LEFT here for 75213 on 26/10: they are
    # vehicle consumables, not parts. "filtro de oleo" stays, because a filter is
    # a part - and since "filtro" comes first in this list, it catches it before
    # the oil is even tested.
    (["filtro", "filtro de combustivel", "filtro de oleo", "filtro de ar",
      "pastilha", "travao", "correia", "vela de ignicao",
      "pneu", "bateria", "amortecedor", "macaco"],
     "75214", "material de conservacao e reparacao (viaturas)"),

    # FUEL, early. A pump receipt prints the pump and hose numbers ("GASOLEO -
    # Bomba:4 Mangueira:1") and "mangueira" in the construction rule below was
    # booking diesel to 7131 (05/11). Below the parts rule
    # so "filtro de combustivel" stays a part; the full fuels rule stays further
    # down for the lubricants.
    (["gasoleo", "combustivel", "gasolina"],
     "75213", "combustiveis (antes da mangueira/bomba da obra)"),

    # Construction hand tools go here, not to 7131 - decided 26/10, "til
    # further notice". PALUSTRA sat on the fence: it is a mason's trowel like
    # the TALOCHA, so it belongs with it.
    # Office: desk IT, printing consumables and stationery. The ink cartridges
    # used to come from 11513 via an IT shop's default account - they are consumables,
    # not equipment.
    (["router", "modem", "switch de rede", "access point", "cabo de rede",
      "tinteiro", "toner", "cartucho", "tinta de impress",
      # HP ink as some shops print it, with no word for ink: "TH 938 4S6X8PE
      # PRETO", "TH 652 F6V24AE", "TH 654" (accountant: ink and paper -> 75217)
      "th 9", "th 6",
      "papel fotocopia", "pa fotocopia", "office paper",
      "envelope", "resma", "agrafador", "placa de identificacao",
      "acucareiro", "jogo de copos", "copo de vidro",
      "cinzeiro", "cinzero",
      "micas"],          # plastic sleeves, "MICAS DURA TRANSPARENTE A4"
     "75217", "material de escritorio"),

    # Comunicacoes: cartoes e carregamentos.
    (["sim card", "cartao sim", "cartoes sim", "e-bundle", "bundle",
      "recarga", "unitel", "africell", "movicel"],
     "75220", "comunicacao"),

    # Deslocacoes: bilhetes de transporte.
    (["transporte colectivo", "transporte coletivo", "bilhete de passagem",
      "passageiros", "passagem aerea", "bilhete de autocarro"],
     "75223", "deslocacoes e estadas"),

    # Viatura: electronica instalada no carro.
    (["radio android", "camara de retaguarda", "camera de retaguarda",
      "gps", "auto radio", "sensor de estacionamento"],
     "75214", "material de conservacao e reparacao (viaturas)"),

    # Servico feito na viatura.
    (["pelicula", "anti-vandalismo", "insulfilm", "polimento"],
     "75226", "servico de conservacao e reparacao"),

    # Washing is a cleaning SERVICE, not a repair (03/11): "LAVAGEM
    # PROFISSIONAL" at a car wash. The
    # cleaning MATERIAL rule above (752281) still wins for products.
    (["lavagem"], "752282", "servico de limpeza, higiene e conforto"),
    # Pest control is a service too (26/11). Not
    # "desinfe..." alone: "desinfetante" is cleaning material (752281).
    (["desinfestac", "desratiza", "desrratiza", "fumigac",
      "caixa rateira", "caixas rateiras"],
     "752282", "servico de desinfestacao (limpeza, higiene e conforto)"),

    (["ferramenta", "broca", "disco", "lixa", "pincel", "rolo",
      "trincha", "espatula", "talocha", "colher de pedreiro",
      "palustra", "desempenadeira", "prumo", "esquadro", "nivel de bolha",
      "martelo", "alicate", "chave de fendas", "serrote",
      "bit jogo", "jogo de bits", "ponta de aparafusar", "bolsa de ferramenta",
      # "Colher de Construcao" is the trowel; "colher" alone
      # would be a spoon, so only the full form.
      "colher de constru", "amolador",
      # angle grinder: only a supplier's 7131 default used to catch it
      "rebarbadora",
      # Wheelbarrows are construction tools (3/11). "CARRO DE MAO ... AZUL/
      # LARANJA" matched the fruit "laranja" (groceries) and a wheelbarrow
      # line counted as food: this must stay above the groceries rule.
      "carro de mao"],
     "75216", "ferramentas e utensilios de desgaste rapido"),

    (["cola", "veda", "mastique", "silicone", "cimento", "gesso", "tinta",
      "esmalte", "mosaico", "mos rev", "azulejo", "ceramic", "pavimento",
      "torneira", "sanita", "tubo", "fio", "cabo", "interruptor", "fluxo",
      "pistola", "parafuso", "prego", "areia", "brita", "verniz", "primario",
      "plafon", "luminaria", "lampada", "lamp led", "candeeiro", "armadura led",
      "holofote", "projector led", "vellmax",
      "disjuntor", "instalacao electrica", "instalacoes electricas",
      "quadro electrico", "tomada", "contactor", "fusivel",
      "vidro", "vidro temperado", "resguardo", "espelho",
      "tampao", "ppr", "joelho", "uniao", "valvula", "curva", "redutor",
      "abracadeira", "mangueira",
      # review notes 31/10-1/11: doors, ceilings, shower fittings, heaters
      # and hobs bought for a job. "esquentador de agua" must stay above the
      # meal rule, like the pumps below, because of "agua".
      "fechadura", "teto falso", "tecto falso", "bicha flex", "pladur",
      "sanefa", "cortina", "curtina", "esquentador", "placa encastre",
      # doors and their hardware (09/11): "PORTAS LISA",
      # "DOBRADICA" fell to 4811. "porta" does not catch "portatil" (IT rule
      # above), "porteiro", "portes" or "portugues"; "aro" is left out on purpose:
      # "Aros PERSOL" are eyeglass frames (an optician's receipt).
      "porta", "dobradica",
      # roof tiles ("TELHA PORTUGUESA"; "telhado" is caught above)
      "telha",
      # Water pumps. These MUST stay above the meal rule: "BOMBA DE AGUA
      # SUBMERSIVEL" matched the drinks keyword "agua" and booked a pump worth
      # over half a million kwanzas as a restaurant meal.
      "bomba de agua", "bomba submersivel", "electrobomba", "bomba de pressao",
      "deposito de agua", "reservatorio de agua", "autoclismo",
      # LED lighting. "armadura led" and "projector led" were
      # already there; the forms these invoices use were missing.
      "fita led", "painel led", "perfil led", "driver led", "calha led",
      "reactancia", "transformador led",
      # irrigation and garden (KIT REGA COMPLETO, JARDIM 5/8")
      # "rega" does not catch "entrega": the search is at the start of the word
      "rega", "kit rega", "jardim", "aspersor", "regador",
      # wall/floor coverings. "ceramic", "mosaico" and "azulejo" were already there.
      "porcelanato", "rodape", "soleira",
      # "LAMP. LUMILUX" did not match "lampada"
      "lamp.", "lampad", "fluorescente", "luminex", "lumilux",
      "perfil de superficie", "difusor", "fixador para perfil",
      "roldana", "corda polietileno", "corda de", "meada",
      # appliances installed on site (a client's kitchen).
      # Air conditioning stays in 11513 through its own keyword.
      "vitroceramica", "placa vitroceramica", "placa de inducao", "fogao",
      "maquina de lavar",      # a 10 kg washing machine for a kitchen job (26/11)
      "forno encastr", "exaustor", "esquentador", "termoacumulador",
      "diluente", "thinner", "tinner", "catalisador", "endurecedor",
      "esm.", "poliur", "acril", "neucetop", "neucebel", "dioplaste",
      "barbomat", "isolante",
      # lines that only the supplier's default caught,
      # so a misread NIF would have dropped them to 4811. "ciment" also catches
      # the misread "ciment normal"; "projetor" is the Brazilian spelling.
      # "contraplacado": plywood is site material, 7131 (decided 03/11).
      "ciment", "malhasol", "malhassol", "projetor led", "caparol",
      "contraplacado",
      # drain cover; floodlight - "ELOFOTE" is how a scan read HOLOFOTE
      "ralo", "holofote", "elofote",
      # made-to-order furniture for a client
      "mdf", "lacado", "copa em", "movel", "mobiliario", "armario",
      "roupeiro", "balcao", "bancada",
      # equipamento usado na obra (ver nota: pode ser aluguer/licenca)
      "servidor",
      "restauro", "reabilita", "argamassa", "reboco", "estuque", "massa",
      "betao", "tijolo", "bloco", "impermeabiliz"],
     "MATERIAL", "material de obra"),

    (["colete", "t-shirt", "tshirt", "capacete", "botas", "bota de",
      "luva", "mascara", "oculos de proteccao", "arnes", "reflector",
      "fardamento", "uniforme", "equipamento de proteccao",
      # work overalls (08/11); compound
      # only: "fato" alone is also a suit, and "facto" a fact
      "fato de trabalho", "fatos de trabalho", "fato macaco",
      # "Camisola Elite Personalizada" (26/11)
      "camisola"],
     "75215", "material de proteccao, seguranca e conforto"),

    (["papel", "toner", "tinteiro", "caneta", "agrafo", "dossier", "escritorio"],
     "75217", "material de escritorio"),

    # Rent of a house/office ("Renda Mensal ..."), accountant 12/11.
    # "renda" does not catch "rendimento" (keywords match from the word start).
    (["renda"], "75221", "rendas"),

    (["aluguer", "aluguel", "rent a car", "rent-a-car", "locacao",
      "aluguer de viatura", "sala privada", "workhub", "escritorio virtual"],
     "75222", "alugueres"),


    (["farmacia", "medicament", "comprimid", "xarope", "pomada",
      "penso", "ligadura", "seringa", "analgesic", "antibiotic", "paracetamol",
      "ibuprofen", "metamizol", "amoxicilina", "soro fisiologico", "strepsils",
      # analises clinicas
      "ferritina", "transferrina", "hemograma", "analise", "exame",
      "glicemia", "colesterol", "serologia", "urina",
      # consultas
      "clinica", "consulta", "medico", "checkup", "check-up", "urgencia",
      # analyses requested by name
      "plasmodium", "malaria", "widal", "helicobacter", "pesquisa de",
      "reaccao de", "fezes", "cultura de"],
     "7284", "farmacia/medicamentos -> pessoal assistencia medica"),

    # RACAO ANIMAL comes BEFORE the food rules: pet feed is full of words like
    # "frango" and "carne" and would otherwise book as a staff meal.
    (["cao", "caes", "cao adulto", "gato", "gatos", "dog", "cat", "pet",
      "racao", "racoes", "petisco canino", "veterinari"],
     "PET", "racao/produtos para animais"),

    # MEALS - a cooked meal: restaurant, takeaway, delivery, talho.
    # Decided by value: over FOOD_THRESHOLD -> 75224, at or under -> 7282.
    (["almoco", "jantar", "refeicao", "prato", "menu", "tripas",
      "omelete", "galao", "agua", "cafe", "cerveja", "vinho",
      "refrigerante", "sumo", "sobremesa", "salada", "hamburguer",
      "taxa de servico", "taxa de entrega",
      # bebidas e pratos de restaurante angolano
      "fino", "cuca", "nocal", "marmita", "cozido", "pax",
      # pratos preparados (entregas, restaurantes)
      "grelhad", "choco", "brasa", "bifana", "sugestao", "funge", "calulu",
      "muamba", "feijoada", "camarao", "polvo", "bacalhau", "sopa", "pizza",
      "sandes", "empada"],
     "MEALS", "refeicao - conta decidida pelo valor (ver FOOD_THRESHOLD)"),

    # GROCERIES - comida de supermercado/mercado. ALWAYS 7282, any value.
    (["leite", "iogurte", "queijo", "manteiga", "ovos", "acucar", "sal",
      "farinha", "oleo alimentar", "oleo soja", "oleo de soja", "oleo tempero",
      "oil soya", "azeite", "fiambre", "cloves", "cravinho", "macarrao", "esparguete", "pao",
      "arroz", "batata", "cebola", "tomate", "fruta", "legume", "perecive",
      "garoupa", "garroupa", "peixe", "frango", "carne",
      "bolacha", "cereais",
      # coffee capsules - NOT medicines (CAPS ROMA 6 NEOPRESS)
      "nespresso", "neopress", "caps roma", "capsula de cafe",
      "feijao", "margarina", "sprite", "melancia", "melancia lisa",
      "tangerina", "lasagna", "lasanha", "delverde", "pao ralado",
      "peito de frango", "chourico", "coracao de frango", "carne moida",
      "moelas",
      # butcher cuts - raw meat is a purchase, not a meal
      "entrecosto", "entremeada", "porco", "costela", "bife", "costeleta",
      "picanha", "borrego", "churrasco", "pojadouro", "vazia", "maminha",
      "alcatra", "lombo", "fraldinha", "cupim",
      # hortalicas e fruta
      "alface", "gengibre", "cenoura", "couve", "pepino", "pimento", "alho",
      "abacate", "morango", "novilho", "rabo", "vitela",
      "banana", "laranja", "repolho", "beterraba", "abobora", "maca",
      # farinhas e legumes locais (mini-mercados)
      "fuba", "funge de", "kiabo", "quiabo", "jindungo", "gimboa",
      "farinha de milho", "farinha de mandioca", "massa esparguete",
      "manga", "melao", "ananas", "uva", "pera",
      # more market produce
      "pitaya", "oleo de palma", "presunto"],
     "GROCERIES", "comida de supermercado -> sempre 7282"),

    (["licenca", "licenc", "software", "subscricao", "renovacao anual",
      "alvara", "alvara de construcao"],
     "752396", "licencas diversas"),

    (["electricidade", "energia", "ende"], "75212", "electricidade"),

    # Fuels AND lubricants. NEVER put "oleo" alone here: on a supermarket
    # invoice "OLEO" is cooking oil and it would end up in fuels. The compound
    # forms are safe, and some fuel stations print in English ("MOTOR OIL SP").
    (["combustivel", "gasolina", "gasoleo", "oleo motor", "oleo de motor",
      "motor oil", "lubrificante", "massa lubrificante",
      # engine oil by its viscosity grade: "LYNX 5W30 FULLY SYNTHETIC"
      "5w30", "5w40", "10w30", "10w40", "15w40", "20w50"],
     "75213", "combustiveis e lubrificantes"),
    (["internet", "telefone", "telemovel", "unitel", "movicel"], "75220", "comunicacao"),
    (["seguro", "premio simples", "premio", "responsabilidade civil",
      "apolice", "cobertura de seguro"],
     "752223", "seguros outros"),
    (["honorario", "avenca", "consultoria"], "75234", "honorarios e avencas"),
]

# Doubts already answered (classify.competing_keywords): two words of one
# line point to different accounts, and the client has said which one books
# it. (keyword that wins, keyword that loses). A doubt that is NOT here is
# asked in PORQUE_REVER ("DUVIDA DE CONTA ... QUAL E A CONTA CERTA?") until
# it is answered - here, or by a rule at the top of KEYWORD_RULES that covers
# both words.
SETTLED_DOUBTS = {
    # pump receipts print "Bomba:4 Mangueira:1": the hose is the pump's (05/11)
    ("gasoleo", "mangueira"), ("gasolina", "mangueira"), ("combustivel", "mangueira"),
    # a paint bucket is paint, not a tool or cleaning (08/11)
    ("tinta de agua", "balde"),
    # supply-and-install is a service, but on construction it is always 7131 (04/12)
    ("fornecimento", "montagem"), ("fornecimento", "mao de obra"),
}

REVIEW_THRESHOLD = 0.80

# Sales receipts, for a company that files its OWN sales documents with
# the purchases (see OWN_DOC_SERIES in profiles/).
ACC_SALES_RECEIPTS = "3731"     # PROVEITOS A FACTURAR - VENDAS
