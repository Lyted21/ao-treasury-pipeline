#!/usr/bin/env python3
"""
demo/make_samples.py - build the demo month from scratch.

Everything here is FICTIONAL: the company (CONSTRUTORA EXEMPLO), its
suppliers, NIFs, bank ("Banco Exemplo") and account numbers are invented and
match profiles/demo.py. Every page says "DOCUMENTO FICTICIO".

    python demo/make_samples.py

writes
    demo/3.Mar/invoices_bank01.pdf   14 scanned-looking pages (image only, like
                                     a real scanner batch): invoices, receipts,
                                     a pro-forma and a delivery note
    demo/3.Mar/statement_bank01.pdf   the month's statement for Bank01, with a
                                     text layer like the bank's own PDF
    demo/templates/journal.xlsx       an empty journal (columns A..T)
    demo/templates/upload.xlsx       an upload workbook: Extrato_Tesouraria
                                     (what the pipeline fills) + Upload (a
                                     simple double-entry view of each row)

Each page is built to show one rule of the pipeline at work; SCENARIOS below
says which. Needs pymupdf and Pillow. The output is committed, so running the
demo does not need this script - only changing the demo month does.

    python demo/make_samples.py --answers

also writes demo/model_answers.json from what is PRINTED on each page, in
the model's answer format, for when no API key is at hand. The real thing is
`python demo.py --record`, which has the model read the scans.
"""
import io
import os
import random
from datetime import date

import fitz                                   # pymupdf
import openpyxl
from openpyxl.styles import Font
from PIL import Image, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
MONTH_DIR = os.path.join(HERE, "3.Mar")
INVOICES_PDF = os.path.join(MONTH_DIR, "invoices_bank01.pdf")
STATEMENT_PDF = os.path.join(MONTH_DIR, "statement_bank01.pdf")
TEMPLATE_DIR = os.path.join(HERE, "templates")

BUYER = ("CONSTRUTORA EXEMPLO, LDA", "5999000003", "Rua do Exemplo, 100 - Luanda")
FICTION = "DOCUMENTO FICTICIO - GERADO PARA DEMONSTRACAO - SEM VALOR FISCAL"
A4 = (595, 842)
SCAN_DPI = 150


# ---------------------------------------------------------------------------
# The month. One dict per scanned page, in page order.
#   kind      "a4" (printed invoice) or "ticket" (thermal receipt)
#   lines     (description, quantity, unit price, IVA %)
#   paid_by   how the statement pays it (see STATEMENT below)
# ---------------------------------------------------------------------------
SCENARIOS = [
    dict(  # p1 - registered supplier, default account MATERIAL -> 7131; exact payment
        kind="a4", title="FACTURA", number="FT FSN2026/0412", day=2,
        supplier=("FERRAGENS SOL NASCENTE, LDA", "5999100017",
                  "Av. Deolinda Rodrigues, Km 9 - Luanda"),
        lines=[("Cimento Portland 42,5 saco 50kg", 40, 7800.00, 14),
               ("Tinta de agua branca 20L", 4, 38500.00, 14),
               ("Areia lavada (m3)", 3, 25000.00, 14)]),
    dict(  # p2 - "balde" and "broca": construction tools -> 75216
        kind="a4", title="FACTURA", number="FT CFK2026/0088", day=4,
        supplier=("CASA DAS FERRAMENTAS KILAMBA (SU), LDA", "5999200024",
                  "Centralidade do Kilamba, Bloco Q - Luanda"),
        lines=[("Balde de obra 12L", 6, 2500.00, 14),
               ("Broca SDS 10mm", 4, 4200.00, 14),
               ("Rolo de pintura 23cm", 5, 3100.00, 14),
               ("Martelo de unhas", 2, 6800.00, 14)]),
    dict(  # p3 - "Prego no prato" is a steak, not an iron nail; meal > 10,000 -> 75224
        kind="ticket", title="FACTURA-RECIBO", number="FR MA2026/2231", day=5,
        time="13:48",
        supplier=("RESTAURANTE MARGINAL AZUL, LDA", "5999300031",
                  "Av. 4 de Fevereiro, 22 - Luanda"),
        lines=[("Prego no prato", 3, 6500.00, 7),
               ("Cerveja Cuca 33cl", 3, 1000.00, 7),
               ("Agua 1,5L", 2, 800.00, 7)]),
    dict(  # p4 - NIF printed one digit off (…063 for …062): corrected, blue cell.
           # "Bomba:4 Mangueira:1" must not send diesel to material (mangueira = hose).
           # A cash withdrawal of the same value the next day must NOT pay it.
        kind="ticket", title="FACTURA-RECIBO", number="FR PEN2026/1187", day=8,
        time="07:12",
        supplier=("POSTO DE COMBUSTIVEL ESTRADA NOVA, LDA", "5999600063",
                  "Estrada de Catete, Km 12 - Luanda"),
        pay="Numerario",
        lines=[("GASOLEO - Bomba:4 Mangueira:1", 75, 400.00, 0)]),
    dict(  # p5 - pharmacy -> 7284, card payment (TPA-)
        kind="ticket", title="FACTURA-RECIBO", number="FR FBE2026/0954", day=9,
        time="17:05",
        supplier=("FARMACIA BEM ESTAR, LDA", "5999700079",
                  "Rua Rainha Ginga, 41 - Luanda"),
        lines=[("Paracetamol 500mg cx20", 3, 1250.00, 0),
               ("Ligadura elastica 10cm", 4, 900.00, 0),
               ("Pomada anti-inflamatoria 50g", 1, 3400.00, 0)]),
    dict(  # p6 - office supplies -> 75217 ...
        kind="a4", title="FACTURA", number="FT LV2026/0301", day=10,
        supplier=("PAPELARIA E INFORMATICA LETRA VIVA, LDA", "5999800086",
                  "Rua Major Kanhangulo, 15 - Luanda"),
        lines=[("Papel fotocopia A4 80g (resma)", 10, 4500.00, 14),
               ("Toner HP 85A preto", 2, 32000.00, 14),
               ("Caneta esferografica azul cx50", 1, 7500.00, 14)]),
    dict(  # p7 - ... and a laptop -> 11512 (equipment). Both paid by ONE transfer.
        kind="a4", title="FACTURA", number="FT LV2026/0307", day=11,
        supplier=("PAPELARIA E INFORMATICA LETRA VIVA, LDA", "5999800086",
                  "Rua Major Kanhangulo, 15 - Luanda"),
        lines=[("Computador portatil 15,6\" i5 16GB", 1, 520000.00, 14),
               ("Rato optico sem fio", 1, 9500.00, 14)]),
    dict(  # p8 - "internet movel": 'movel' alone is furniture (material). It was
           # asked as a DUVIDA DE CONTA, answered 75220, and is now a rule at the
           # top of KEYWORD_RULES that covers both words.
        kind="a4", title="FACTURA", number="FT RME2026/55102", day=12,
        supplier=("REDE MOVEL EXEMPLO, S.A.", "5999900093",
                  "Av. Comandante Valodia, 200 - Luanda"),
        lines=[("Pacote internet movel 30GB - Marco", 4, 9500.00, 14),
               ("Recarga de saldo", 2, 5000.00, 14)]),
    dict(  # p9 - airline: force_account 75223, whatever the lines say ("taxas")
        kind="a4", title="FACTURA-RECIBO", number="FR LAE2026/7719", day=13,
        supplier=("LINHAS AEREAS EXEMPLO, S.A.", "5998100010",
                  "Aeroporto 4 de Fevereiro - Luanda"),
        lines=[("Bilhete de passagem aerea Luanda-Lubango-Luanda", 1, 145000.00, 14),
               ("Taxas aeroportuarias", 1, 18500.00, 0)]),
    dict(  # p10 - workshop: 6.5% withheld at source, the bank paid the net
        kind="a4", title="FACTURA", number="FT ORV2026/0042", day=16, retention=6.5,
        supplier=("OFICINA AUTO RODA VIVA, LDA", "5998200027",
                  "Rua da Samba, 310 - Luanda"),
        lines=[("Mao de obra - revisao geral da viatura LD-00-00-XX", 1, 200000.00, 14),
               ("Diagnostico electronico", 1, 40000.00, 14)]),
    dict(  # p11 - supplier NOT registered: account from the keywords, orange cell.
           # Supply-and-install on construction is 7131 (rules.SETTLED_DOUBTS).
           # The bank paid 1,000 less (rounded): small-difference pass.
        kind="a4", title="FACTURA", number="FT SPN2026/0019", day=17,
        supplier=("SERRALHARIA PONTE NOVA, LDA", "5998765430",
                  "Bairro Palanca, Rua 7 - Luanda"),
        lines=[("Fornecimento e montagem de gradeamento metalico", 1, 400000.00, 14)]),
    dict(  # p12 - groceries -> 7282 (always, whatever the value)
        kind="ticket", title="FACTURA-RECIBO", number="FR CC2026/88410", day=20,
        time="18:31",
        supplier=("SUPERMERCADO CESTA CHEIA, S.A.", "5999500055",
                  "Av. Ho Chi Minh, 88 - Luanda"),
        lines=[("Leite UHT meio gordo 1L", 6, 650.00, 0),
               ("Acucar branco 1kg", 2, 900.00, 0),
               ("Bolacha Maria 200g", 4, 375.00, 14)]),
    dict(  # p13 - pro-forma: 4811, G..K blank, never pairs with a payment
        kind="a4", title="FACTURA PRO-FORMA", number="PP FSN2026/0031", day=23,
        supplier=("FERRAGENS SOL NASCENTE, LDA", "5999100017",
                  "Av. Deolinda Rodrigues, Km 9 - Luanda"),
        lines=[("Varao de aco 12mm (barra 12m)", 50, 6900.00, 14),
               ("Arame recozido (rolo 25kg)", 4, 21000.00, 14)]),
    dict(  # p14 - delivery note: not an invoice. Skipped by PAGE_CORRECTIONS
           # (profiles/demo.py), and listed as IGNORADA in review.csv.
        kind="a4", title="GUIA DE REMESSA", number="GR FSN2026/0233", day=3,
        supplier=("FERRAGENS SOL NASCENTE, LDA", "5999100017",
                  "Av. Deolinda Rodrigues, Km 9 - Luanda"),
        prices=False,
        lines=[("Cimento Portland 42,5 saco 50kg", 40, 0, 0),
               ("Tinta de agua branca 20L", 4, 0, 0),
               ("Areia lavada (m3)", 3, 0, 0)]),
]


def totals(sc: dict) -> dict:
    """net / IVA by rate / gross / retention / to pay, rounded like an invoice."""
    by_rate = {}
    for _d, q, u, rate in sc["lines"]:
        by_rate.setdefault(rate, 0.0)
        by_rate[rate] += round(q * u, 2)
    summary = [(r, round(n, 2), round(n * r / 100, 2)) for r, n in sorted(by_rate.items())]
    net = round(sum(n for _r, n, _v in summary), 2)
    vat = round(sum(v for _r, _n, v in summary), 2)
    gross = round(net + vat, 2)
    ret = round(net * sc.get("retention", 0) / 100, 2)
    return dict(summary=summary, net=net, vat=vat, gross=gross, retention=ret,
                to_pay=round(gross - ret, 2))


def kz(v: float) -> str:
    """1234567.8 -> '1.234.567,80' (as printed on Angolan invoices)"""
    s = f"{v:,.2f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def bank_amount(v: float, sign: bool = True) -> str:
    """-100000 -> '-100 000,00' (as printed on the bank statement)"""
    s = f"{abs(v):,.2f}".replace(",", " ").replace(".", ",")
    return (("-" if v < 0 else "+") if sign else "") + s


# ---------------------------------------------------------------------------
# drawing
# ---------------------------------------------------------------------------
def _text(page, x, y, s, size=9, font="helv", align="left"):
    if align != "left":
        w = fitz.get_text_length(s, fontname=font, fontsize=size)
        x = x - w if align == "right" else x - w / 2
    page.insert_text((x, y), s, fontname=font, fontsize=size, color=(0, 0, 0))


def draw_a4(sc: dict) -> fitz.Document:
    doc = fitz.open()
    p = doc.new_page(width=A4[0], height=A4[1])
    name, nif, addr = sc["supplier"]
    t = totals(sc)
    prices = sc.get("prices", True)
    d = date(2026, 3, sc["day"])

    _text(p, 40, 60, name, 13, "hebo")
    _text(p, 40, 76, addr, 9)
    _text(p, 40, 89, f"Contribuinte (NIF): {nif}", 9)
    _text(p, 40, 102, "Tel. +244 900 000 000   geral@exemplo.ao", 8)

    p.draw_rect(fitz.Rect(345, 40, 555, 112), color=(0, 0, 0), width=0.8)
    _text(p, 450, 60, sc["title"], 12, "hebo", "center")
    _text(p, 355, 80, f"N.o  {sc['number']}", 9)
    _text(p, 355, 94, f"Data:  {d:%d-%m-%Y}", 9)
    _text(p, 355, 107, "Original", 8)

    _text(p, 40, 140, "Exmo.(s) Sr.(s)", 8)
    _text(p, 40, 154, BUYER[0], 10, "hebo")
    _text(p, 40, 167, BUYER[2], 9)
    _text(p, 40, 180, f"NIF: {BUYER[1]}", 9)

    y = 215
    p.draw_line((40, y - 12), (555, y - 12), width=0.8)
    _text(p, 44, y, "Descricao", 9, "hebo")
    _text(p, 340, y, "Qtd.", 9, "hebo", "right")
    if prices:
        _text(p, 420, y, "Preco Unit.", 9, "hebo", "right")
        _text(p, 465, y, "IVA %", 9, "hebo", "right")
        _text(p, 551, y, "Total", 9, "hebo", "right")
    p.draw_line((40, y + 5), (555, y + 5), width=0.6)
    y += 22
    for desc, q, u, rate in sc["lines"]:
        _text(p, 44, y, desc, 9)
        _text(p, 340, y, f"{q:g}", 9, align="right")
        if prices:
            _text(p, 420, y, kz(u), 9, align="right")
            _text(p, 465, y, f"{rate:g}", 9, align="right")
            _text(p, 551, y, kz(q * u), 9, align="right")
        y += 17
    p.draw_line((40, y), (555, y), width=0.6)

    if prices:
        y += 25
        _text(p, 44, y, "Resumo IVA", 9, "hebo")
        _text(p, 150, y, "Incidencia", 8, "hebo", "right")
        _text(p, 215, y, "IVA", 8, "hebo", "right")
        y += 14
        for rate, net, vat in t["summary"]:
            _text(p, 44, y, f"Taxa {rate:g}%", 8)
            _text(p, 150, y, kz(net), 8, align="right")
            _text(p, 215, y, kz(vat), 8, align="right")
            y += 12

        ty = y - 26 - 12 * len(t["summary"])
        rows = [("Total Iliquido", t["net"]), ("Total IVA", t["vat"]),
                ("Total", t["gross"])]
        if t["retention"]:
            rows.append((f"Retencao na fonte ({sc['retention']:g}%)", -t["retention"]))
        for label, v in rows:
            _text(p, 455, ty, label, 9, align="right")
            _text(p, 551, ty, kz(v), 9, align="right")
            ty += 15
        ty += 4
        p.draw_rect(fitz.Rect(330, ty - 12, 555, ty + 6), color=(0, 0, 0), width=0.8)
        _text(p, 455, ty, "TOTAL A PAGAR (AKZ)", 10, "hebo", "right")
        _text(p, 551, ty, kz(t["to_pay"]), 10, "hebo", "right")
        y = max(y, ty) + 30
        if sc["title"].startswith("FACTURA-RECIBO"):
            _text(p, 44, y, "Pago por: Transferencia bancaria", 8)
            y += 12
        if "PRO-FORMA" in sc["title"]:
            _text(p, 44, y, "Este documento nao serve de factura. Validade: 15 dias.", 8)
            y += 12
    else:
        y += 25
        _text(p, 44, y, "Mercadoria entregue na obra. Recebido por: ______________", 9)
        y += 14

    _text(p, 44, 770, "Processado por programa certificado n.o 0000/AGT/2026 (exemplo)", 7)
    _text(p, 297, 805, FICTION, 7, "hebo", "center")
    return doc


def draw_ticket(sc: dict) -> fitz.Document:
    """A thermal receipt: narrow, monospaced."""
    name, nif, addr = sc["supplier"]
    t = totals(sc)
    d = date(2026, 3, sc["day"])
    w, size, lh = 230, 7.5, 10.5
    out = [name, addr, f"NIF: {nif}", "", sc["title"], sc["number"],
           f"Data: {d:%d-%m-%Y} {sc.get('time', '12:00')}", "",
           f"Cliente: {BUYER[0]}", f"NIF: {BUYER[1]}", "-" * 44]
    for desc, q, u, rate in sc["lines"]:
        out.append(desc[:44])
        left = f"  {q:g} x {kz(u)}  IVA {rate:g}%"
        right = kz(q * u)
        out.append(left + " " * max(1, 44 - len(left) - len(right)) + right)
    out.append("-" * 44)
    for label, v in (("Total s/ IVA", t["net"]), ("IVA", t["vat"]),
                     ("TOTAL AKZ", t["gross"])):
        out.append(label + " " * max(1, 44 - len(label) - len(kz(v))) + kz(v))
    out += ["", f"Pagamento: {sc.get('pay', 'Cartao Multicaixa')}",
            "Obrigado pela preferencia!", "",
            "*** DOCUMENTO FICTICIO ***", "*** DEMONSTRACAO ***"]
    h = 30 + lh * len(out) + 20
    doc = fitz.open()
    p = doc.new_page(width=w, height=h)
    y = 30
    for i, s in enumerate(out):
        bold = i in (0, 4) or s.startswith("TOTAL")
        centred = i <= 7 or s.startswith("***") or s.startswith("Obrigado")
        _text(p, w / 2 if centred else 8, y, s, size, "cobo" if bold else "cour",
              "center" if centred else "left")
        y += lh
    return doc


def scanned(doc: fitz.Document, seed: int, ticket: bool) -> bytes:
    """Render, then make it look like it went through an office scanner:
    grey paper, a little blur and noise, a slight tilt, JPEG."""
    rnd = random.Random(seed)
    pix = doc[0].get_pixmap(dpi=SCAN_DPI, colorspace=fitz.csGRAY)
    img = Image.frombytes("L", (pix.width, pix.height), pix.samples)
    if ticket:
        # thermal print fades: lighter ink on slightly grey paper
        img = img.point(lambda v: int(v * 0.62 + 85))
        bed = Image.new("L", (int(A4[0] / 72 * SCAN_DPI), int(A4[1] / 72 * SCAN_DPI)), 250)
        bed.paste(img, (rnd.randint(120, 380), rnd.randint(90, 260)))
        img = bed
    else:
        img = img.point(lambda v: int(v * 0.85 + 30))
    img = img.filter(ImageFilter.GaussianBlur(0.55))
    # seeded noise (Image.effect_noise is not): the same page, the same bytes
    noise = Image.frombytes("L", img.size, rnd.randbytes(img.size[0] * img.size[1]))
    img = Image.blend(img, noise, 0.05)
    img = img.rotate(rnd.uniform(-0.9, 0.9), resample=Image.BICUBIC, fillcolor=248)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=72, optimize=True)
    return buf.getvalue()


def _metadata(title: str) -> dict:
    """Fixed metadata (no timestamps): rebuilding gives the same bytes."""
    return {"title": title, "producer": "demo/make_samples.py", "creator": "",
            "author": "", "creationDate": "", "modDate": ""}


def build_invoices():
    out = fitz.open()
    for n, sc in enumerate(SCENARIOS, start=1):
        ticket = sc["kind"] == "ticket"
        src = draw_ticket(sc) if ticket else draw_a4(sc)
        jpg = scanned(src, seed=1000 + n, ticket=ticket)
        page = out.new_page(width=A4[0], height=A4[1])
        page.insert_image(page.rect, stream=jpg)
    out.set_metadata(_metadata("Facturas Bank01 - Marco 2026 (demo)"))
    out.save(INVOICES_PDF, garbage=4, deflate=True, no_new_id=True)
    print(f"{len(SCENARIOS)} paginas -> {os.path.relpath(INVOICES_PDF)}")


# ---------------------------------------------------------------------------
# statement
# ---------------------------------------------------------------------------
def statement_movements() -> list:
    """(day, description, amount). Invoice payments come from SCENARIOS, so a
    change to an invoice moves its payment with it."""
    t = [totals(sc) for sc in SCENARIOS]
    return [
        (2, "Transf. Recebida Imobiliaria Horizonte", 3_500_000.00),
        (3, "Pagamento Ferragens Sol Nascente", -t[0]["to_pay"]),         # p1 exact
        (3, "Comissao Transferencia", -1_000.00),                           # 7671
        (3, "IVA s/ Comissao", -140.00),                                    # 34513, 14%
        (5, "TPA- Restaurante Marginal Azul", -t[2]["to_pay"]),           # p3
        (6, "Pagamento Casa das Ferramentas", -t[1]["to_pay"]),           # p2
        (9, "CA-00012345 Balcao Central", -t[3]["to_pay"]),               # 4511, never p4
        (10, "TPA- Farmacia Bem Estar", -t[4]["to_pay"]),                 # p5
        (12, "Pagamento Papelaria Letra Viva", -(t[5]["to_pay"] + t[6]["to_pay"])),  # p6+p7
        (13, "Pagamento Rede Movel Exemplo", -t[7]["to_pay"]),            # p8
        (16, "Pagamento Linhas Aereas Exemplo", -t[8]["to_pay"]),         # p9
        (18, "Pagamento Oficina Roda Viva", -t[9]["to_pay"]),             # p10 net of 6.5%
        (20, "Pagamento Serralharia", -(t[10]["to_pay"] - 1_000.00)),     # p11, 1,000 short
        (20, "TPA- Supermercado Cesta Cheia", -t[11]["to_pay"]),          # p12
        (25, "MB-Transf Salario Marco F001", -185_000.00),                # 3612
        (25, "MB-Transf Salario Marco F002", -160_000.00),                # 3612
        (26, "Pagamento Fornecedor Diversos", -75_000.00),                # no invoice: 4811
        (27, "Transfer Conta a Conta", -300_000.00),                      # 4818
        (31, "Manutencao Conta", -2_500.00),                                # 7671
        (31, "IVA s/ Manutencao Conta", -350.00),                           # 34513
    ]


def build_statement():
    doc = fitz.open()
    p = doc.new_page(width=A4[0], height=A4[1])
    opening = 1_250_000.00
    _text(p, 40, 50, "BANCO EXEMPLO", 14, "hebo")
    _text(p, 40, 64, "Consulta de Movimentos", 10)
    _text(p, 330, 50, f"Cliente: {BUYER[0]}", 8)
    _text(p, 330, 62, f"NIF: {BUYER[1]}", 8)
    _text(p, 330, 74, "Conta 00000000010001", 8)
    _text(p, 330, 86, "Moeda AKZ   Periodo 2026/03/01 a 2026/03/31", 8)
    _text(p, 40, 100, f"Saldo inicial {bank_amount(opening)} AKZ", 8)

    y = 125
    cols = [(40, "Data"), (100, "N. Operacao"), (160, "N. Documento"),
            (222, "Descricao")]
    for x, h in cols:
        _text(p, x, y, h, 7.5, "hebo")
    _text(p, 470, y, "Montante", 7.5, "hebo", "right")
    _text(p, 560, y, "Saldo", 7.5, "hebo", "right")
    p.draw_line((40, y + 4), (560, y + 4), width=0.6)

    y += 18
    balance = opening
    for i, (day, desc, amt) in enumerate(statement_movements()):
        balance = round(balance + amt, 2)
        _text(p, 40, y, f"2026/03/{day:02d}", 7.5)
        _text(p, 100, y, f"{812600100 + 37 * i}", 7.5)
        _text(p, 160, y, f"{485300200 + 11 * i}", 7.5)
        _text(p, 222, y, desc, 7.5)
        _text(p, 470, y, f"{bank_amount(amt)} AKZ", 7.5, align="right")
        _text(p, 560, y, bank_amount(balance), 7.5, align="right")
        y += 16
    p.draw_line((40, y - 8), (560, y - 8), width=0.6)
    _text(p, 40, y + 6, f"Saldo final {bank_amount(balance)} AKZ", 8)
    # left margin: an indented line would be read as the tail of the last
    # description (statement.parse_bfa)
    _text(p, 40, 805, FICTION, 7, "hebo")
    doc.set_metadata(_metadata("Extracto Bank01 - Marco 2026 (demo)"))
    doc.save(STATEMENT_PDF, garbage=4, deflate=True, no_new_id=True)
    print(f"{len(statement_movements())} movimentos -> {os.path.relpath(STATEMENT_PDF)}")


# ---------------------------------------------------------------------------
# templates
# ---------------------------------------------------------------------------
COLUMNS = [
    "ID TESOU", "DATA", "DESCRICAO", "ENTRADA", "SAIDA", "BANCO_CX",
    "TIPO_MOVIMENTO", "ENTID_NIF", "FACT_NUM", "FACT_DATA", "CENTRO_CUSTO",
    "PARCIAL", "VALOR IVA FORN", "VALOR RET FORN ", "DIARIO", "FACT TIPO",
    "CONTA", "CONTA IVA FORN", "CONTA RET FORN", "CONTA BANCAX",
]
UPLOAD_ROWS = 300


def build_templates():
    bold = Font(bold=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(COLUMNS)
    for c in ws[1]:
        c.font = bold
    wb.save(os.path.join(TEMPLATE_DIR, "journal.xlsx"))

    # Extrato_Tesouraria: row 4 = headers, data from row 5 (write_upload.py)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Extrato_Tesouraria"
    ws["B1"] = "EXTRATO (demo)"
    ws["B1"].font = bold
    last = 4 + UPLOAD_ROWS
    ws["D3"] = f"=SUBTOTAL(9,D5:D{last})"
    ws["E3"] = f"=SUBTOTAL(9,E5:E{last})"
    ws["F3"] = "=D3-E3"
    ws["G3"] = "entradas - saidas: tem de dar o movimento do extracto"
    for c, h in enumerate(COLUMNS + ["Check NIF vs 32"], start=1):
        ws.cell(row=4, column=c, value=h).font = bold

    # Upload: each row of Extrato_Tesouraria as a debit and a credit. A
    # simple stand-in for an accounting system's import sheet.
    up = wb.create_sheet("Upload")
    head = ["DIARIO", "DATA", "DESCRICAO", "ENTID_NIF", "FACT_NUM",
            "CONTA DEBITO", "CONTA CREDITO", "VALOR"]
    for c, h in enumerate(head, start=1):
        up.cell(row=1, column=c, value=h).font = bold
    for i in range(UPLOAD_ROWS):
        s, r = 5 + i, 2 + i
        x = "Extrato_Tesouraria!"
        up.cell(row=r, column=1, value=f'=IF({x}B{s}="","",{x}O{s})')
        up.cell(row=r, column=2, value=f'=IF({x}B{s}="","",{x}B{s})').number_format = "DD/MM/YYYY"
        up.cell(row=r, column=3, value=f'=IF({x}B{s}="","",{x}C{s})')
        up.cell(row=r, column=4, value=f'=IF({x}H{s}="","",{x}H{s})')
        up.cell(row=r, column=5, value=f'=IF({x}I{s}="","",{x}I{s})')
        # money out: debit the account, credit the bank; money in: the reverse
        up.cell(row=r, column=6, value=f'=IF({x}B{s}="","",IF({x}E{s}>0,{x}Q{s},{x}T{s}))')
        up.cell(row=r, column=7, value=f'=IF({x}B{s}="","",IF({x}E{s}>0,{x}T{s},{x}Q{s}))')
        up.cell(row=r, column=8, value=f'=IF({x}B{s}="","",{x}D{s}+{x}E{s})').number_format = "#,##0.00"
    wb.save(os.path.join(TEMPLATE_DIR, "upload.xlsx"))
    print(f"modelos -> {os.path.relpath(TEMPLATE_DIR)}")


# ---------------------------------------------------------------------------
# answers without the model
# ---------------------------------------------------------------------------
DOC_TYPES = {"FACTURA": "FT", "FACTURA-RECIBO": "FR", "FACTURA PRO-FORMA": "PP",
             "GUIA DE REMESSA": "GR"}


def printed_answers():
    """What each page prints, as the model's tool call would carry it, put
    through the same parser (extract.invoice_from_answer)."""
    import json
    import sys
    sys.path.insert(0, os.path.dirname(HERE))
    os.environ["PIPELINE_PROFILE"] = "demo"
    import extract

    pages = {}
    for n, sc in enumerate(SCENARIOS, start=1):
        t = totals(sc)
        prices = sc.get("prices", True)
        title = sc["title"]
        answer = {
            "supplier_name": sc["supplier"][0],
            "supplier_nif": sc["supplier"][1],
            "doc_number": sc["number"],
            "doc_type": DOC_TYPES[title],
            "doc_date": f"2026-03-{sc['day']:02d}",
            "currency": "AKZ",
            "lines": [{"description": d, "quantity": q,
                       "unit_price": u if prices else None,
                       "amount": round(q * u, 2) if prices else None,
                       "vat_rate": rate if prices else None}
                      for d, q, u, rate in sc["lines"]],
            # A4 invoices print a Resumo IVA table; receipts do not
            "vat_summary": ([{"rate": r, "net": net, "vat": vat,
                              "gross": round(net + vat, 2)}
                             for r, net, vat in t["summary"]]
                            if prices and sc["kind"] == "a4" else []),
            "total_net": t["net"] if prices else None,
            "total_vat": t["vat"] if prices else None,
            "total_gross": t["gross"] if prices else None,
            "retention": t["retention"],
            "paid": title == "FACTURA-RECIBO",
            "notes": "" if prices else "guia de remessa: sem precos",
        }
        label = f"{os.path.basename(INVOICES_PDF)}#p{n}"
        pages[label] = extract._to_dict(extract.invoice_from_answer(answer, label))
    path = os.path.join(HERE, "model_answers.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"model": "nenhum - valores impressos (make_samples.py --answers)",
                   "recorded": date.today().isoformat(), "pages": pages},
                  f, ensure_ascii=False, indent=1)
    print(f"{len(pages)} respostas (sem modelo) -> {os.path.relpath(path)}")


if __name__ == "__main__":
    import sys
    os.makedirs(MONTH_DIR, exist_ok=True)
    os.makedirs(TEMPLATE_DIR, exist_ok=True)
    build_invoices()
    build_statement()
    build_templates()
    if "--answers" in sys.argv[1:]:
        printed_answers()
