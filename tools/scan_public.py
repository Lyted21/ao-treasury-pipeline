#!/usr/bin/env python3
"""
tools/scan_public.py - refuse to publish anything that names the real books.

    python tools/scan_public.py            every file git would publish
    python tools/scan_public.py --staged   only what is staged (pre-commit hook)
    python tools/scan_public.py --terms    print how many terms each source gave

What it checks, in every publishable file (plain text, and the text inside
.xlsx / .docx / .pdf):

  FORBIDDEN FILE  a private profile, the API key, the private denylist
  SECRET          API keys and private keys
  REAL DATA       the denylist: supplier names and aliases, NIFs, bank account
                  numbers, company names and amounts, all read AT RUN TIME
                  from the git-ignored private profiles (profiles/*.py other
                  than demo.py), plus the git-ignored .denylist file and your
                  global git e-mail. The list itself is never committed.
  warning         things worth a look that are not proof of a leak: a page
                  reference ("bank02.pdf#p10"), an amount of a million or more,
                  a file whose text cannot be read (images)

Exit status 1 on any FORBIDDEN FILE, SECRET or REAL DATA finding. With no
private profile (a fresh clone, CI) only the first two checks can run.

.denylist, one entry per line (# comments allowed):
    some name          extra term (a person, a place, a username...)
    !some word         never report this term (a common word that happens
                       to be a supplier alias, e.g. a supplier called SCORE)
"""
import argparse
import ast
import importlib.util
import io
import re
import subprocess
import sys
import unicodedata
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = ROOT / "profiles"
DENYLIST_FILE = ROOT / ".denylist"
PUBLIC_PROFILES = {"demo.py"}

FORBIDDEN = [
    (re.compile(r"(^|/)api_key\.txt$"), "API key file"),
    (re.compile(r"(^|/)\.denylist$"), "private denylist"),
    (re.compile(r"^profiles/(?!demo\.py$)[^/]+$"), "private profile"),
    (re.compile(r"(^|/)(output|invoices|extrato|salarios)/"), "client data folder"),
    (re.compile(r"(^|/)extraction_cache\.json$"), "extraction cache (only demo/ may hold one)"),
]

SECRETS = [
    (re.compile(r"sk-ant-[a-z0-9]{2,}-[A-Za-z0-9_\-]{20,}"), "Anthropic API key"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS access key"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private key"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}"), "GitHub token"),
]

WARNINGS = [
    (re.compile(r"[\w.\-]+\.pdf#p\d+", re.I), "page reference"),
    (re.compile(r"(?<![\d.,])\d{1,3}(?:,\d{3}){2,}(?:\.\d{2})?(?![\d,])"), "amount >= 1,000,000"),
    (re.compile(r"(?<![\d.,])\d{1,3}(?:\.\d{3}){2,},\d{2}(?![\d.])"), "amount >= 1.000.000,00"),
]

# Company-form words: a supplier's name minus these must still say something.
LEGAL_WORDS = {
    "LDA", "LIMITADA", "SA", "SU", "S", "A", "E", "DE", "DA", "DO", "DOS", "DAS",
    "CIA", "SOC", "COM", "IND", "LTD",
}
# Trade words: a name fragment made only of these and LEGAL_WORDS is no clue.
GENERIC_WORDS = {
    "COMERCIO", "GERAL", "SERVICOS", "SERVICO", "PRESTACAO", "PREST", "CONSULTORIA",
    "ANGOLA", "ANGOLANA", "INDUSTRIA", "DISTRIBUICAO", "DISTRIBUIDORA", "HOTELARIA",
    "RESTAURACAO", "IMPORTACAO", "EXPORTACAO", "IMPORT", "COMERC", "FABR", "MATERIAL",
    "MATERIAIS", "CONSTRUCAO", "RESTAURANTE", "TRANSPORTES", "ENGENHARIA",
    "FERRAMENTAS", "SEGUROS", "ELECTRICO", "LIVRARIA", "PAPELARIA", "MARKETING",
    "GESTAO", "HOTELEIRA", "HOTELEIROS", "INFORMATICA", "COMPANY", "SERVICES", "GROUP",
    "INVEST", "LUANDA", "EMPREEND", "TUR", "GROSSO", "RETALHO", "INTERNACIONAL",
    "CIVIL", "TECNOLOGIA", "LINHAS", "AEREAS", "COMERCIALIZACAO", "MEDICAMENTOS",
}
TEXT_SUFFIXES = {".py", ".md", ".txt", ".csv", ".json", ".yml", ".yaml", ".toml",
                 ".cfg", ".ini", ".html", ".css", ".js", ".sh", ".bat", ".ps1", ""}


# --------------------------------------------------------------------------- text
def norm(text: str) -> str:
    """Upper case, no accents, every run of non-alphanumerics -> one space."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " " + re.sub(r"[^A-Z0-9]+", " ", text.upper()).strip() + " "


def file_lines(name: str, data: bytes):
    """(line number, text) of a file; None when its text cannot be read."""
    suffix = Path(name).suffix.lower()
    if suffix in {".xlsx", ".xlsm", ".docx", ".pptx"}:
        out = []
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            for member in z.namelist():
                if member.endswith((".xml", ".rels")):
                    xml = z.read(member).decode("utf-8", "replace")
                    out.append(re.sub(r"<[^>]+>", " ", xml))
        return list(enumerate("\n".join(out).splitlines(), 1))
    if suffix == ".pdf":
        try:
            import fitz
        except ImportError:
            return None
        doc = fitz.open(stream=data, filetype="pdf")
        out = []
        for i, page in enumerate(doc, 1):
            out += [(i, line) for line in page.get_text().splitlines()]
        return out
    if suffix in TEXT_SUFFIXES or b"\0" not in data[:4096]:
        return list(enumerate(data.decode("utf-8", "replace").splitlines(), 1))
    return None


# --------------------------------------------------------------------------- files
def git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True,
                          check=True).stdout


def publishable(staged: bool):
    """(path, bytes) of every file git would publish."""
    if staged:
        names = git("diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z").split("\0")
        for name in filter(None, names):
            data = subprocess.run(["git", "show", f":{name}"], cwd=ROOT,
                                  capture_output=True, check=True).stdout
            yield name, data
        return
    names = git("ls-files", "--cached", "--others", "--exclude-standard", "-z").split("\0")
    for name in filter(None, names):
        path = ROOT / name
        if path.is_file():
            yield name, path.read_bytes()


# --------------------------------------------------------------------------- denylist
def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"_private_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(ROOT))
    spec.loader.exec_module(module)
    return module


def _name_terms(name: str):
    """A supplier/company name -> the phrases that identify it."""
    out = {norm(name).strip()}
    for part in re.split(r"\s+-\s*|,|\(|\)", name):
        words = [w for w in norm(part).split() if w not in LEGAL_WORDS]
        if words and len(" ".join(words)) >= 4 and not set(words) <= GENERIC_WORDS:
            out.add(" ".join(words))
    return out


def _amount_forms(value: float):
    whole, cents = f"{value:.2f}".split(".")
    grouped = f"{int(whole):,}"
    forms = {f"{whole}.{cents}", f"{grouped}.{cents}", f"{grouped.replace(',', '.')},{cents}"}
    if cents == "00":
        forms |= {grouped}
    return forms


def build_denylist():
    """(phrases, digit strings, amounts, exceptions, source counts)."""
    phrases, digits, amounts, keep = set(), set(), set(), set()
    counts = {}
    private = [p for p in sorted(PROFILE_DIR.glob("*.py")) if p.name not in PUBLIC_PROFILES]
    for path in private:
        n0 = len(phrases) + len(digits) + len(amounts)
        module = _load(path)
        source = path.read_text(encoding="utf-8")
        for key, rule in getattr(module, "SUPPLIERS", {}).items():
            if re.fullmatch(r"\d{9}[A-Z]{2}\d{3}|\d{9,}", key):
                digits.add(key)
            else:
                phrases.add(norm(key).strip())
            phrases |= _name_terms(rule.get("name", ""))
        for company, settings in getattr(module, "COMPANIES", {}).items():
            phrases.add(norm(company).strip())
            if settings.get("OUR_NAME"):
                phrases |= _name_terms(settings["OUR_NAME"])
            if settings.get("OUR_NIF"):
                digits.add(settings["OUR_NIF"])
            digits |= set(settings.get("ACCOUNT_NUMBERS", {}))
        # every NIF, BI, account number and amount written anywhere in the file
        digits |= set(re.findall(r"(?<![\d.])(\d{9}[A-Z]{2}\d{3}|\d{9,})(?![\d.])", source))
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Constant) and isinstance(node.value, float) \
                    and node.value >= 10000 and (node.value % 1 or node.value >= 100000):
                amounts |= _amount_forms(node.value)
        counts[path.name] = len(phrases) + len(digits) + len(amounts) - n0
    if DENYLIST_FILE.is_file():
        n0 = len(phrases)
        for line in DENYLIST_FILE.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line.startswith("!"):
                keep.add(norm(line[1:]).strip())
            elif line:
                phrases.add(norm(line).strip())
        counts[".denylist"] = len(phrases) - n0
    try:
        email = git("config", "--global", "user.email").strip()
    except subprocess.CalledProcessError:
        email = ""
    if email and not email.endswith("@users.noreply.github.com"):
        phrases |= {norm(email).strip(), norm(email.split("@")[0]).strip()}
        counts["git e-mail"] = 2
    # The rules' own keywords are public by design ("unitel", "workhub"...),
    # even when a supplier happens to be called the same.
    try:
        import rules
        for words, *_ in list(rules.KEYWORD_RULES) + list(rules.STATEMENT_RULES):
            keep |= {norm(w).strip() for w in words}
    except ImportError:
        pass
    phrases = {p for p in phrases if p and p not in keep and len(p) >= 3}
    return phrases, digits, amounts, keep, counts


# --------------------------------------------------------------------------- scan
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--staged", action="store_true")
    ap.add_argument("--terms", action="store_true")
    args = ap.parse_args()

    phrases, digits, amounts, keep, counts = build_denylist()
    if args.terms:
        for source, n in counts.items():
            print(f"  {source}: {n} termos")
        print(f"  total: {len(phrases)} nomes, {len(digits)} numeros, "
              f"{len(amounts)} valores, {len(keep)} excepcoes")
        return 0

    re_phrase = re.compile(r"(?<= )(" + "|".join(re.escape(p) for p in
                                               sorted(phrases, key=len, reverse=True)) + r")(?= )") \
        if phrases else None
    re_digits = re.compile(r"(?<![\d])(" + "|".join(re.escape(d) for d in
                                                  sorted(digits, key=len, reverse=True))
                           + r")(?![\d])") if digits else None
    re_amount = re.compile(r"(?<![\d.,])(" + "|".join(re.escape(a) for a in
                                                     sorted(amounts, key=len, reverse=True))
                           + r")(?![\d])") if amounts else None

    # the demo's own scans are fictional: a page reference to one of them
    # ("invoices_bank01.pdf#p4") is not a real page
    root = Path(git("rev-parse", "--show-toplevel").strip())
    demo_pdfs = {p.name.lower() for p in (root / "demo").rglob("*.pdf")}

    errors, warnings, files = [], [], 0
    for name, data in publishable(args.staged):
        files += 1
        for pattern, why in FORBIDDEN:
            if pattern.search(name) and not name.startswith("demo/"):
                errors.append(f"{name}: FICHEIRO PROIBIDO ({why})")
        lines = file_lines(name, data)
        if lines is None:
            warnings.append(f"{name}: texto ilegivel (imagem?) - verificar a olho")
            continue
        for no, line in lines:
            where = f"{name}:{no}"
            for pattern, why in SECRETS:
                if pattern.search(line):
                    errors.append(f"{where}: SEGREDO ({why})")
            if re_phrase:
                for m in re_phrase.finditer(norm(line)):
                    errors.append(f"{where}: DADO REAL '{m.group(1)}'")
            squashed = re.sub(r"(?<=\d) (?=\d)", "", line)
            if re_digits:
                for m in re_digits.finditer(squashed):
                    errors.append(f"{where}: DADO REAL (numero) '{m.group(1)}'")
            if re_amount:
                for m in re_amount.finditer(line):
                    errors.append(f"{where}: DADO REAL (valor) '{m.group(1)}'")
            for pattern, why in WARNINGS:
                for m in pattern.finditer(line):
                    if m.group(0).lower().split("#")[0] in demo_pdfs:
                        continue
                    warnings.append(f"{where}: aviso, {why} '{m.group(0)}'")

    for w in warnings:
        print(w)
    for e in errors:
        print(e)
    private = sum(n for k, n in counts.items() if k != "git e-mail")
    print(f"\n{files} ficheiros, {len(errors)} problemas, {len(warnings)} avisos"
          + ("" if private else "  (sem perfil privado: so ficheiros e segredos)"))
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
