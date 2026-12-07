"""
Shared setup: the tests always run on the fictional demo profile, from the
repository root, and never reach the network.
"""
import os
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["PIPELINE_PROFILE"] = "demo"
os.environ.pop("ANTHROPIC_API_KEY", None)
sys.path.insert(0, ROOT)

import pytest  # noqa: E402

from model import Invoice, LineItem, load_chart  # noqa: E402


@pytest.fixture(scope="session")
def chart():
    return load_chart(os.path.join(ROOT, "chart_of_accounts.txt"))


def invoice(lines, supplier=("FERRAGENS SOL NASCENTE, LDA", "5999100017"),
            number="FT X2026/1", doc_type="FT", day=2, vat_rate=14.0,
            retention=0.0, page="t.pdf#p1"):
    """An Invoice as extract.py would return it. lines: [(description, net)]."""
    items = [LineItem(description=d, quantity=1, unit_price=a, amount=a,
                      vat_rate=vat_rate) for d, a in lines]
    net = round(sum(a for _d, a in lines), 2)
    vat = round(net * vat_rate / 100, 2)
    return Invoice(source_file=page, supplier_name=supplier[0],
                   supplier_nif=supplier[1], doc_number=number, doc_type=doc_type,
                   doc_date=date(2026, 3, day), lines=items, total_net=net,
                   total_vat=vat, total_gross=round(net + vat, 2),
                   retention=retention)
