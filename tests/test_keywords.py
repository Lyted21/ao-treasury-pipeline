"""
One line -> one account. Each case here once misclassified a real batch; the
order of KEYWORD_RULES is what fixes them, so a reordering breaks a test.
"""
import pytest

from classify import classify_line


def account(description, supplier_rule=None):
    return classify_line(description, supplier_rule)[0]


@pytest.mark.parametrize("line, expected", [
    # the steak is not the iron nail
    ("Prego no prato", "MEALS"),
    # keywords match at the START of a word: "cao" (dog) is not in "prestacao"
    ("Prestacao de servicos de limpeza", "752281"),
    # the chocolate is not the mollusc
    ("CHOCOLATE BON O BON", "GROCERIES"),
    # paper: office, but toilet paper is cleaning
    ("Papel fotocopia A4", "75217"),
    ("Papel higienico 12 rolos", "752281"),
    # a water pump is not a glass of water
    ("BOMBA DE AGUA SUBMERSIVEL", "MATERIAL"),    # -> 7131
    # hyphens are spaces: both spellings are the same keyword
    ("MAO-DE-OBRA", "75226"),
    ("MAO DE OBRA", "75226"),
    # engine oil is fuel and lubricants; cooking oil is food
    ("Oleo de motor 5W30", "75213"),
    ("Oleo alimentar 1L", "GROCERIES"),
    # the pump receipt's "Mangueira" (hose) must not send diesel to material
    ("GASOLEO - Bomba:4 Mangueira:1", "75213"),
    # buckets: construction tool, unless cleaning; a paint bucket is paint
    ("Balde de obra 12L", "75216"),
    ("Balde de lixo 50L", "752281"),
    ("TINTA DE AGUA BALDE 15L", "7131"),
    # an oil filter is a part, not fuel
    ("Filtro de oleo", "75214"),
    # the radiator cap is a part, the radiator repair is a service
    ("TAMPAO DO RADIADOR", "75214"),
    ("Reparacao do radiador", "75226"),
])
def test_line_account(line, expected):
    assert account(line) == expected


def test_force_account_beats_the_keywords():
    rule = {"name": "LINHAS AEREAS EXEMPLO, S.A.", "force_account": "75223"}
    # "taxa de servico" alone would look like a restaurant bill
    assert account("Taxa de servico", rule) == "75223"


def test_supplier_default_when_no_keyword():
    rule = {"name": "X", "default_account": "75216"}
    assert classify_line("Artigo ref. 00123", rule)[0] == "75216"
    assert classify_line("Artigo ref. 00123", None)[0] == "4811"
