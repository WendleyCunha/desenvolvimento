"""
hub/secretaria_apostila.py — lê a APOSTILA DA REUNIÃO (PDF) com os nomes já preenchidos (jan/2027)

Entra o PDF; sai, por semana: período, leitura, cânticos, presidente, orações e cada parte com título, tempo e designados.
  • Os nomes estão nos CAMPOS do PDF (anotações), nunca no texto: por isso não se misturam com a apostila.
  • O título da parte é o texto em volta; o nome é ligado à parte pela posição na página (mesma linha, mesma coluna).
  • Só título, tempo e nomes saem daqui. O texto da apostila não é guardado nem publicado, e o arquivo é descartado.

Texto: PDFium (o leitor de PDF do Google/Chrome), pelo pypdfium2. Campos: pypdf (já usado nos cartões S-21).
"""
from __future__ import annotations

import io
import logging
import re
import threading
import unicodedata
from datetime import date, timedelta

import secretaria_regras as R

MAX_PAGINAS = 40
MESES = ["janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho", "agosto", "setembro", "outubro", "novembro", "dezembro"]
SECOES = [("tesouros", "tesourosda"), ("ministerio", "facaseumelhor"), ("vida", "nossa")]
_ACENTO = {"´": "\u0301", "`": "\u0300", "ˆ": "\u0302", "^": "\u0302", "˜": "\u0303", "~": "\u0303", "¸": "\u0327", "¨": "\u0308"}
_trava = threading.Lock()          # o PDFium não aceita duas leituras ao mesmo tempo


class ErroApostila(ValueError):
    pass


# ── campos (nomes) ────────────────────────────────────────────────────────────
def _texto_campo(a) -> str:
    from pypdf.generic import ContentStream, TextStringObject, ByteStringObject
    pai = a.get("/Parent")
    pai = pai.get_object() if pai is not None else None      # alguns PDFs perdem o formulário: o pai não existe mais
    v = a.get("/V") or (pai.get("/V") if pai else None)
    if v:
        return str(v)
    if a.get("/Subtype") == "/FreeText":
        return str(a.get("/Contents") or "")
    try:
        ap = a["/AP"]["/N"].get_object()
        out = []
        for ops, op in ContentStream(ap, a.pdf if hasattr(a, "pdf") else None).operations:
            if op in (b"Tj", b"'", b'"', b"TJ"):
                for o in (ops[0] if op == b"TJ" else ops):
                    if isinstance(o, TextStringObject):
                        out.append(str(o))
                    elif isinstance(o, ByteStringObject):
                        out.append(bytes(o).decode("cp1252", "replace"))
        return "".join(out)
    except Exception:  # noqa: BLE001
        return ""


def _campos(leitor) -> list[list[dict]]:
    """Por página: [{t, x0, x1, y}] — y é o meio do campo."""
    paginas = []
    for p in leitor.pages[:MAX_PAGINAS]:
        l = []
        for a in p.get("/Annots") or []:
            a = a.get_object()
            if a.get("/Subtype") not in ("/Widget", "/FreeText"):
                continue
            t = " ".join(unicodedata.normalize("NFC", _texto_campo(a)).split())
            if t and re.search(r"[^\W\d_]", t):
                x0, y0, x1, y1 = (float(v) for v in a["/Rect"])
                l.append({"t": t[:60], "x0": min(x0, x1), "x1": max(x0, x1), "y": (y0 + y1) / 2})
        paginas.append(l)
    return paginas


# ── texto ─────────────────────────────────────────────────────────────────────
def _linhas(pagina) -> list[dict]:
    """Linhas de texto [{x0, x1, y, t}] já separadas por coluna (espaço grande na mesma linha = outra linha)."""
    import ctypes

    import pypdfium2.raw as raw
    tp = pagina.get_textpage()
    try:
        total = tp.count_chars()
        x, y = ctypes.c_double(), ctypes.c_double()
        cs, acento = [], None
        for i in range(total):
            c = chr(raw.FPDFText_GetUnicode(tp, i) or 32)
            if c in "\r\n\t " or ord(c) < 32:
                continue
            if c in _ACENTO:
                acento = c
                continue
            l, b, r_, t = tp.get_charbox(i)
            raw.FPDFText_GetCharOrigin(tp, i, ctypes.byref(x), ctypes.byref(y))
            if c == "ı":
                c = "i"
            if acento:      # acento solto antes da letra; se a letra já veio acentuada, só descarta
                if len(unicodedata.normalize("NFD", c)) == 1:
                    j = unicodedata.normalize("NFC", c + _ACENTO[acento])
                    c = j if len(j) == 1 else c
                acento = None
            cs.append((round(y.value, 1), l, r_, max(t - b, 1), c))
    finally:
        tp.close()
    baldes: list[list] = []
    for ch in sorted(cs, key=lambda c: -c[0]):
        if baldes and abs(baldes[-1][0][0] - ch[0]) <= 1.6:
            baldes[-1].append(ch)
        else:
            baldes.append([ch])
    out = []
    for b in baldes:
        b.sort(key=lambda c: c[1])
        txt, x0, x1 = "", None, None
        for yy, l, r_, _, c in b:
            if x1 is not None and l - x1 > 8:
                out.append({"x0": x0, "x1": x1, "y": b[0][0], "t": txt.strip()})
                txt, x0, x1 = "", None, None
            if x1 is not None and l - x1 > 1.9:
                txt += " "
            txt += c
            x0 = l if x0 is None else x0
            x1 = r_ if x1 is None else max(x1, r_)
        out.append({"x0": x0, "x1": x1, "y": b[0][0], "t": txt.strip()})
    return [l for l in out if l["t"]]


def _cola(t: str) -> str:
    return re.sub(r"[^a-z0-9]", "", R.sem_acento(t).lower())


# ── período ───────────────────────────────────────────────────────────────────
_PERIODO = re.compile(r"(\d{1,2})\s*(?:de\s*([a-z]+)\s*)?[-–—a]\s*(\d{1,2})\s*de\s*([a-z]+)")


def _inicio_semana(t: str, ano: int, mes_capa: int) -> date | None:
    """'4-10 de janeiro' / '28 de dezembro-3 de janeiro' → a segunda-feira da semana."""
    m = _PERIODO.search(R.sem_acento(t).lower())
    if not m:
        return None
    def n(nome):
        nome = nome or ""
        return next((i + 1 for i, x in enumerate(MESES) if nome and x == nome), 0)
    fim = n(m[4])
    ini = n(m[2]) or fim
    if not ini:
        return None
    a = ano + (1 if ini < mes_capa and mes_capa - ini > 6 else 0) - (1 if ini > mes_capa and ini - mes_capa > 6 else 0)
    try:
        d = date(a, ini, int(m[1]))
    except ValueError:
        return None
    return d - timedelta(days=d.weekday())


# ── apostila inteira ──────────────────────────────────────────────────────────
def ler(dados: bytes, hoje: date | None = None) -> dict:
    """{titulo, semanas:[{inicio, periodo, leitura, canticos:[a, m, f], itens:[{id, secao, num, titulo, min, nomes:[..]}]}], sobras:[...]}"""
    import pypdfium2 as pdfium
    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    hoje = hoje or date.today()
    try:
        with _trava:
            campos = _campos(PdfReader(io.BytesIO(dados)))
            doc = pdfium.PdfDocument(dados)
            try:
                paginas = []
                for i in range(min(len(doc), MAX_PAGINAS)):
                    pg = doc[i]
                    cx = pg.get_mediabox()
                    paginas.append((_linhas(pg), (cx[0] + cx[2]) / 2))
                    pg.close()
            finally:
                doc.close()
    except Exception as e:  # noqa: BLE001
        raise ErroApostila("Não consegui abrir este PDF.") from e

    capa = " ".join(l["t"] for ls, _ in paginas[:2] for l in ls)
    m = re.search(r"([a-z]+)\s*[-–]\s*[a-z]+\s*de\s*(20\d\s?\d)", R.sem_acento(capa).lower())
    ano = int(m[2].replace(" ", "")) if m else hoje.year
    mes_capa = MESES.index(m[1]) + 1 if m and m[1] in MESES else hoje.month

    semanas, sobras, sem, secao = [], [], None, ""
    for (linhas, meio), cps in zip(paginas, campos + [[]] * len(paginas)):
        livres = list(cps)
        # cabeçalho: "4-10 DE JANEIRO | EZEQUIEL 11-12   <presidente>"
        topo = max((l["y"] for l in linhas if _PERIODO.search(R.sem_acento(l["t"]).lower())), default=None)
        cab = sorted((l for l in linhas if topo is not None and abs(l["y"] - topo) <= 2), key=lambda l: l["x0"])
        ini = _inicio_semana(" ".join(l["t"] for l in cab), ano, mes_capa) if cab and topo == max(l["y"] for l in linhas if not l["t"].isdigit()) else None
        if ini:
            resto = [l["t"] for l in cab if not l["t"].isdigit()]
            partes = [x.strip(" |") for x in re.split(r"\s*\|\s*", " | ".join(resto)) if x.strip(" |")]
            sem = {"inicio": ini.isoformat(), "periodo": partes[0] if partes else "", "leitura": partes[1] if len(partes) > 1 else "",
                   "canticos": ["", "", ""], "itens": []}
            semanas.append(sem)
            secao = ""
            pres = [c for c in livres if abs(c["y"] - topo) <= 10]
            livres = [c for c in livres if c not in pres]
            sem["itens"].append({"id": "presidente", "secao": "abertura", "num": 0, "titulo": "Presidente", "min": 0, "nomes": [c["t"] for c in pres][:1]})
            sem["itens"].append({"id": "oracao-inicial", "secao": "abertura", "num": 0, "titulo": "Oração inicial", "min": 0, "nomes": []})
        if not sem:
            sobras += [c["t"] for c in livres]
            continue
        alvos = []       # (item, coluna, y_de_cima, y_de_baixo)
        aberto = None
        for col in (0, 1):
            aberto = None
            for l in sorted((l for l in linhas if (l["x0"] >= meio - 12) == bool(col) and l not in cab), key=lambda l: -l["y"]):
                chave = _cola(l["t"])
                s = next((nome for nome, ini_ in SECOES if chave.startswith(ini_) and len(chave) < len(ini_) + 14 and l["t"].upper() == l["t"]), None)
                if s:
                    secao, aberto = s, None
                    continue
                if chave.startswith("oracaoinicial"):
                    alvos.append((next(i for i in sem["itens"] if i["id"] == "oracao-inicial"), None, l["y"], l["y"]))
                    continue
                mc = re.match(r"C.ntico\s*(\d[\d ]*)", l["t"])
                if mc:
                    n, com_oracao = mc[1].replace(" ", ""), "oracao" in chave
                    if com_oracao and not secao:
                        sem["canticos"][0] = n
                    elif com_oracao:
                        sem["canticos"][2] = n
                        it = {"id": "oracao-final", "secao": "final", "num": 99, "titulo": "Oração final", "min": 0, "nomes": []}
                        sem["itens"].append(it)
                        alvos.append((it, col, l["y"], l["y"]))
                    else:
                        sem["canticos"][1] = n
                    aberto = None
                    continue
                mp = re.match(r"(\d{1,2})\s*\.\s*(\D.*)", l["t"])
                if mp and secao and int(mp[1]) == 1 + max((i["num"] for i in sem["itens"] if i["num"] < 99), default=0):
                    aberto = {"id": f"parte-{int(mp[1])}", "secao": secao, "num": int(mp[1]), "titulo": mp[2], "min": 0, "nomes": [], "_y": l["y"]}
                    sem["itens"].append(aberto)
                elif aberto:
                    aberto["titulo"] += " " + l["t"]
                if aberto:
                    md = re.search(r"\(\s*(\d{1,3})\s*min", aberto["titulo"])
                    if md:
                        aberto["min"] = int(md[1])
                        aberto["titulo"] = re.sub(r"\s+", " ", aberto["titulo"][:md.start()]).strip(" :")
                        alvos.append((aberto, col, aberto.pop("_y"), l["y"]))
                        aberto = None
                    elif aberto["_y"] - l["y"] > 60:      # título sem tempo: não é parte
                        sem["itens"].remove(aberto)
                        aberto = None
        for c in sorted(livres, key=lambda c: c["x0"]):
            col = int(c["x0"] >= meio - 12)
            perto = []
            for it, cl, cima, baixo in alvos:
                # a oração inicial e a "Consideração" curta podem avançar sobre a outra coluna
                if cl is not None and cl != col and not (cl == 0 and abs(c["y"] - 3 - baixo) < 4 and not any(a[1] == col and a[3] - 8 < c["y"] < a[2] + 12 for a in alvos)):
                    continue
                dist = 0 if baixo - 1 <= c["y"] - 3 <= cima + 1 else min(abs(c["y"] - 3 - cima), abs(c["y"] - 3 - baixo))
                if dist <= 9:
                    perto.append((dist, it["num"], it))
            if perto:
                min(perto, key=lambda x: x[:2])[2]["nomes"].append(c["t"])
            else:
                sobras.append(f"{c['t']} ({sem['periodo']})")
    for s in semanas:
        ordem = {"abertura": 0, "tesouros": 1, "ministerio": 2, "vida": 3, "final": 4}
        s["itens"].sort(key=lambda i: (ordem[i["secao"]], i["num"]))
        for i in s["itens"]:
            i.pop("_y", None)
    if not semanas or not any(i["num"] for s in semanas for i in s["itens"]):
        raise ErroApostila("Este PDF não parece ser a apostila da reunião.")
    return {"semanas": semanas, "sobras": sobras}


# ── nome do PDF → ficha ───────────────────────────────────────────────────────
def norma(nome: str) -> str:
    return re.sub(r"[^a-z0-9 ]", " ", R.normalizar(nome)).strip()


def candidatos(nome: str, membros: dict) -> list[str]:
    """Fichas que o nome curto pode ser. 'Vilma P.' = primeiro nome + inicial; 'Jose C' serve para José Carlos."""
    tk = norma(nome).split()
    if not tk:
        return []
    exatos, parecidos = [], []
    for mid, m in membros.items():
        of = norma(m.get("nome_oficial") or mid).split()
        if not of:
            continue
        for lista, igual in ((exatos, lambda a, b: a == b), (parecidos, R._palavra_parecida)):
            if not igual(tk[0], of[0]):
                continue
            resto, ok = of[1:], True
            for t in tk[1:]:
                k = next((i for i, o in enumerate(resto) if (o[0] == t if len(t) == 1 else igual(t, o))), None)
                if k is None:
                    ok = False
                    break
                resto = resto[k + 1:]
            if ok:
                lista.append(mid)
                break
    return sorted(exatos or parecidos, key=R.normalizar)
