"""
NIFs share long prefixes, so one misread digit lands on a plausible number
that belongs to nobody. One digit is fixed; anything ambiguous is refused.
"""
import config
from classify import build_rows, nif_candidates, nif_nearly_equal
from conftest import invoice

FUEL_NIF = "5999600062"


def test_one_digit_off_is_corrected_and_marked(chart):
    inv = invoice([("GASOLEO", 30000.0)], vat_rate=0,
                  supplier=("POSTO DE COMBUSTIVEL ESTRADA NOVA, LDA", "5999600063"))
    r = build_rows(inv, chart, "Bank01", 20)[0]
    assert r.entity_nif == FUEL_NIF
    assert r.nif_comment                         # blue cell: WE wrote this NIF
    assert "difere num digito" in r.review_reason


def test_missing_digit_counts_as_one_error():
    found = nif_candidates("599960062")           # 9 digits, one dropped
    assert [(k, n) for k, _r, _p, n in found] == [(FUEL_NIF, 1)]


def test_two_candidates_are_refused(monkeypatch):
    # a second supplier one digit away from the same misread
    monkeypatch.setitem(config.SUPPLIERS, "5999600068",
                        {"name": "OUTRO POSTO, LDA", "default_account": "75213"})
    assert nif_nearly_equal("5999600060") == (None, None, 0)


def test_unique_candidate_is_taken():
    key, rule, pos = nif_nearly_equal("5999600063")
    assert (key, pos) == (FUEL_NIF, 10)
    assert rule["name"].startswith("POSTO DE COMBUSTIVEL")


def test_individual_bi_is_never_corrected():
    # a person's BI is not a company NIF: no digit games with it
    assert nif_nearly_equal("001234567LA041") == (None, None, 0)
