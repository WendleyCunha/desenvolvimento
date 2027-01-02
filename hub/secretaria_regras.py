"""
hub/secretaria_regras.py — REGRAS DA SECRETARIA (Parque Aliança), sem banco.
─────────────────────────────────────────────────────────────────────────────
Funções puras: recebem dicionários, devolvem números. Nada aqui fala com o
Firestore — por isso dá para testar tudo isolado (tests/test_secretaria_regras.py).

MÊS — a chave interna é sempre "AAAA-MM" do calendário (ex.: "2026-09").
  • Ano de serviço (AS) = setembro a agosto, com o número do ANO DO AGOSTO:
      2026-09 … 2027-08  →  AS 2027   (igual ao JW Hub e ao cartão S-21)
  • Rótulo gravado no banco ("mes_referencia"), mantido por compatibilidade
    com o Streamlit (admin-parquealianca): "MÊS <ano de serviço>"
      2026-09 → "SETEMBRO 2027"   ·   2027-01 → "JANEIRO 2027"
  • O formulário público (relatoriosparquealianca) ainda grava o ANO CIVIL
    em set–dez ("SETEMBRO 2026" para 2026-09). `resolver_chave` desfaz essa
    ambiguidade olhando a DATA DE ENVIO — ninguém manda relatório de um mês
    que ainda não começou, nem 1 ano depois.
  • Corte: relatório enviado do dia 1 ao dia 20 conta para o mês ANTERIOR;
    do dia 21 em diante, para o mês ATUAL.

CATEGORIA DO MÊS (regra do secretário):
  1. relatório com "categoria_mes" gravada → vale ela (ajuste manual);
  2. membro é pioneiro regular → PIONEIRO REGULAR;
  3. horas ≥ limite (padrão 15) → PIONEIRO AUXILIAR;
  4. senão → PUBLICADOR.

ATIVO / INATIVO (definição do S-1/S-10):
  • ativo no mês M  = participou em pelo menos 1 dos 6 meses até M (M-5…M);
  • ficou inativo em M = participou em M-6 e em nenhum de M-5…M;
  • reativado em M  = participou em M, estava inativo em M-1.
  • INATIVO MANUAL: o secretário pode marcar "inativo desde" o mês X (campo
    inativo_desde do membro). A partir de X, a participação ANTERIOR a X deixa
    de contar — a pessoa fica inativa até voltar a participar (aí é reativada).

SITUAÇÃO MARCADA À MÃO (status_manual = {"tipo", "desde"}) — o que o secretário vê:
  • "sem_relatorio": tirado da lista de pendências; fica na aba Sem relatório.
  • "inativo": também grava inativo_desde (vale para o S-1/S-10); some das pendências.
  • "ativo": ativado de novo — volta para as pendências, aguardando relatório.
  Se a pessoa entregar um relatório (com participação) a partir do mês marcado,
  a marca deixa de valer e volta a regra normal. "Saiu" usa saiu_em (aba Saíram).
  A contagem oficial de ativos do S-1/S-10 continua pela regra dos 6 meses.

PIONEIRO REGULAR: meta anual de horas (padrão 600) — totais_ano() diz se atingiu.
"""
from __future__ import annotations

import unicodedata
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher

PUB, AUX, REG = "PUBLICADOR", "PIONEIRO AUXILIAR", "PIONEIRO REGULAR"
CATEGORIAS = [PUB, AUX, REG]

MESES = ["JANEIRO", "FEVEREIRO", "MARÇO", "ABRIL", "MAIO", "JUNHO",
         "JULHO", "AGOSTO", "SETEMBRO", "OUTUBRO", "NOVEMBRO", "DEZEMBRO"]
MESES_TITULO = ["Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
                "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro"]
ORDEM_AS = [9, 10, 11, 12, 1, 2, 3, 4, 5, 6, 7, 8]
JANELA_ATIVO = 6
LIMITE_AUX_PADRAO = 15
CORTE_DIA_PADRAO = 20
FUSO = timezone(timedelta(hours=-3))  # Brasília


# ══════════════════════════════════════════════════════════════════════════════
# TEXTO E NOMES
# ══════════════════════════════════════════════════════════════════════════════
def sem_acento(t) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", str(t or ""))
                   if unicodedata.category(c) != "Mn")


def normalizar(t) -> str:
    return " ".join(sem_acento(t).lower().split())


_LIGA = {"de", "da", "do", "das", "dos", "e"}


def _troca(a: str, b: str) -> int:
    """Quantos erros de digitação separam duas palavras (letra a mais, a menos, trocada ou invertida: mirima × miriam = 1)."""
    if abs(len(a) - len(b)) > 2:
        return 9
    ant2, ant = [], list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        at = [i]
        for j, y in enumerate(b, 1):
            v = min(ant[j] + 1, at[j - 1] + 1, ant[j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                v = min(v, ant2[j - 2] + 1)
            at.append(v)
        ant2, ant = ant, at
    return ant[-1]


def _palavra_parecida(a: str, b: str) -> bool:
    if a == b:
        return True
    menor = min(len(a), len(b))
    if menor < 4 or (a[:-1] == b[:-1] and {a[-1], b[-1]} == {"a", "o"}):   # Paulo × Paula são pessoas diferentes
        return False
    return _troca(a, b) <= (2 if menor >= 8 else 1)


def _nota_digitacao(entrada: list[str], oficial: list[str]) -> float:
    """Parte das palavras enviadas que existe na ficha, tolerando erro de digitação. 0 se o primeiro nome não bate."""
    if not entrada or not oficial or not _palavra_parecida(entrada[0], oficial[0]):
        return 0.0
    livres, n = oficial[1:], 1
    for t in entrada[1:]:
        x = next((o for o in livres if o == t), None) or next((o for o in livres if _palavra_parecida(t, o)), None)
        if x:
            livres.remove(x)
            n += 1
    return n / len(entrada)


def _palavras(t) -> list[str]:
    return [p for p in _norm_memo(str(t or "")).split() if p not in _LIGA]


def achar_por_digitacao(nome_recebido, nomes) -> str | None:
    """Nome + sobrenome com erro de digitação: só vale quando UMA única ficha serve (na dúvida fica na triagem)."""
    ent = _palavras(nome_recebido)
    if len(ent) < 2:
        return None
    achados = [o for o in nomes if _nota_digitacao(ent, _palavras(o)) == 1.0]
    return achados[0] if len(achados) == 1 else None


def sugestoes(nome_recebido, nomes, limite: int = 3) -> list[str]:
    """Fichas mais parecidas com o nome enviado, da melhor para a pior (para a triagem oferecer com um toque)."""
    ent, n = _palavras(nome_recebido), normalizar(nome_recebido)
    if not ent:
        return []
    notas = []
    for o in nomes:
        of = _palavras(o)
        bate = sum(1 for t in ent if any(_palavra_parecida(t, x) for x in of)) / len(ent)
        nota = max(_nota_digitacao(ent, of) + 0.2, bate, SequenceMatcher(None, n, _norm_memo(o)).ratio())
        if nota >= 0.6 or (nota >= 0.5 and _palavra_parecida(ent[0], of[0] if of else "")):
            notas.append((-nota, o))
    return [o for _, o in sorted(notas)[:limite]]


def achar_membro(nome_recebido, nomes) -> str | None:
    """Mesmo algoritmo do Streamlit (utilitarios.normalizar_nome_no_banco),
    para os dois sistemas reconhecerem as mesmas pessoas."""
    entrada = normalizar(nome_recebido)
    if len(entrada) < 2:
        return None
    tokens = set(entrada.split())
    melhor, maior = None, 0.0
    for oficial in nomes:
        of = _norm_memo(oficial)
        tok_of = of.split()
        if entrada == of:
            return oficial
        if len(tokens) == 1:
            p1 = tok_of[0] if tok_of else ""
            p2 = tok_of[1] if len(tok_of) > 1 else ""
            if entrada in (p1, p2):
                return oficial
        if tokens and tokens.issubset(set(tok_of)):
            s = len(tokens) / max(len(tok_of), 1) + 0.5
            if s > maior:
                maior, melhor = s, oficial
            continue
        primeiro = tok_of[0] if tok_of else ""
        for t in tokens:
            if t == primeiro and len(t) >= 3 and 0.88 > maior:
                maior, melhor = 0.88, oficial
        sm = SequenceMatcher(None, entrada, of)
        # nota abaixo de 0,82 nunca é escolhida no fim: pula o cálculo caro quando nem o teto chega lá
        if sm.real_quick_ratio() < max(0.82, maior) or sm.quick_ratio() < max(0.82, maior):
            continue
        s = sm.ratio()
        if s > maior:
            maior, melhor = s, oficial
    # [jan/2027] nome e sobrenome com erro de digitação ("Mirima Oliveira" → Miriam … Oliveira). Entra quando o método
    # antigo não achou ninguém, ou achou só pelo primeiro nome (0,88).
    if maior < 0.82 or maior == 0.88:
        certo = achar_por_digitacao(nome_recebido, nomes)
        if certo:
            return certo
    return melhor if maior >= 0.82 else None


_NORM: dict[str, str] = {}


def _norm_memo(t: str) -> str:
    n = _NORM.get(t)
    if n is None:
        if len(_NORM) > 20000:
            _NORM.clear()
        n = _NORM[t] = normalizar(t)
    return n


# ══════════════════════════════════════════════════════════════════════════════
# MESES
# ══════════════════════════════════════════════════════════════════════════════
def chave(ano: int, mes: int) -> str:
    return f"{int(ano):04d}-{int(mes):02d}"


def partes(ch: str) -> tuple[int, int]:
    a, m = str(ch).split("-")
    return int(a), int(m)


def chave_valida(ch) -> bool:
    try:
        a, m = partes(ch)
        return 2000 <= a <= 2100 and 1 <= m <= 12 and len(str(ch)) == 7
    except Exception:  # noqa: BLE001
        return False


def somar(ch: str, n: int) -> str:
    a, m = partes(ch)
    i = a * 12 + (m - 1) + n
    return chave(i // 12, i % 12 + 1)


def distancia(de: str, ate: str) -> int:
    """Quantos meses de `de` até `ate` (positivo se `ate` é depois)."""
    a1, m1 = partes(de)
    a2, m2 = partes(ate)
    return (a2 * 12 + m2) - (a1 * 12 + m1)


def ano_servico(ch: str) -> int:
    a, m = partes(ch)
    return a + 1 if m >= 9 else a


def meses_do_as(as_: int) -> list[str]:
    return [chave(as_ - 1 if m >= 9 else as_, m) for m in ORDEM_AS]


def rotulo_banco(ch: str) -> str:
    """Rótulo gravado em mes_referencia (convenção do admin: ano de serviço)."""
    _, m = partes(ch)
    return f"{MESES[m - 1]} {ano_servico(ch)}"


def rotulo_civil(ch: str) -> str:
    a, m = partes(ch)
    return f"{MESES[m - 1]} {a}"


def rotulo(ch: str) -> str:
    """Para pessoas: 'Setembro 2026'."""
    a, m = partes(ch)
    return f"{MESES_TITULO[m - 1]} {a}"


def rotulos_possiveis(ch: str) -> list[str]:
    """Todos os textos de mes_referencia que podem significar este mês."""
    return sorted({rotulo_banco(ch), rotulo_civil(ch)})


def chave_por_data(d, corte: int = CORTE_DIA_PADRAO) -> str:
    """Mês a que se refere um relatório enviado na data d (dia 1–corte → mês anterior)."""
    if isinstance(d, datetime):
        d = (d.astimezone(FUSO) if d.tzinfo else d).date()
    if d.day > corte:
        return chave(d.year, d.month)
    return somar(chave(d.year, d.month), -1)


def _data(v) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return (v.astimezone(FUSO) if v.tzinfo else v).date()
    if isinstance(v, date):
        return v
    try:
        t = str(v).replace("Z", "+00:00")
        dt = datetime.fromisoformat(t)
        return (dt.astimezone(FUSO) if dt.tzinfo else dt).date()
    except ValueError:
        return None


def _mes_do_texto(t: str) -> tuple[int | None, int | None]:
    p = sem_acento(t).upper().split()
    if len(p) != 2:
        return None, None
    nomes = [sem_acento(x) for x in MESES]
    if p[0] not in nomes:
        return None, None
    try:
        return nomes.index(p[0]) + 1, int(p[1])
    except ValueError:
        return None, None


def data_do_relatorio(rel: dict) -> date | None:
    for campo in ("data_envio", "timestamp", "data_processamento", "_criado_em"):
        d = _data(rel.get(campo))
        if d:
            return d
    return None


def resolver_chave(rel: dict) -> str | None:
    """Mês (AAAA-MM) a que o relatório se refere — tolera as duas convenções."""
    ch = rel.get("mes_chave")
    if chave_valida(ch):
        return ch
    mes, ano = _mes_do_texto(rel.get("mes_referencia", ""))
    if not mes:
        return None
    if mes <= 8:
        return chave(ano, mes)
    pelo_admin, pelo_civil = chave(ano - 1, mes), chave(ano, mes)
    enviado = data_do_relatorio(rel)
    if enviado:
        mes_envio = chave(enviado.year, enviado.month)
        validos = [(distancia(c, mes_envio), c) for c in (pelo_admin, pelo_civil)
                   if 0 <= distancia(c, mes_envio) <= 3]
        if validos:
            return min(validos)[1]
    return pelo_admin


# ══════════════════════════════════════════════════════════════════════════════
# MEMBROS
# ══════════════════════════════════════════════════════════════════════════════
def cargos(m: dict) -> list[str]:
    c = m.get("cargo") or []
    if isinstance(c, str):
        return [c] if c else []
    return [x for x in c if x]


def eh_regular(m: dict) -> bool:
    return m.get("categoria") == REG or "Pioneiro regular" in cargos(m)


def inicio_do_membro(m: dict) -> str | None:
    ch = m.get("inicio_chave")
    if chave_valida(ch):
        return ch
    mes, ano = _mes_do_texto(m.get("mes_inicio", ""))
    if not mes:
        return None
    return chave(ano - 1 if mes >= 9 else ano, mes)  # mes_inicio usa a convenção do admin


def saiu_em(m: dict) -> str | None:
    ch = m.get("saiu_em")
    return ch if chave_valida(ch) else None


def no_quadro(m: dict, ch: str) -> bool:
    """O membro pertence à congregação no mês ch?"""
    s = saiu_em(m)
    if s and distancia(s, ch) >= 0:
        return False
    i = inicio_do_membro(m)
    return not (i and distancia(ch, i) > 0)


# ══════════════════════════════════════════════════════════════════════════════
# RELATÓRIOS
# ══════════════════════════════════════════════════════════════════════════════
def _num(v) -> int:
    try:
        f = float(v)
        return 0 if f != f else max(int(round(f)), 0)
    except (TypeError, ValueError):
        return 0


def participou(rel: dict) -> bool:
    """Registro antigo sem o campo (baixa manual) = entregou e participou."""
    if _num(rel.get("horas")) > 0 or _num(rel.get("estudos_biblicos")) > 0:
        return True
    if "participou_ministerio" in rel:
        return bool(rel.get("participou_ministerio"))
    return True


def classificar(membro: dict, rel: dict, limite: int = LIMITE_AUX_PADRAO) -> str:
    manual = rel.get("categoria_mes")
    if manual in CATEGORIAS:
        return manual
    if eh_regular(membro):
        return REG
    if _num(rel.get("horas")) >= limite:
        return AUX
    return PUB


def preparar(relatorios: list[dict], membros: dict[str, dict], limite: int = LIMITE_AUX_PADRAO,
             cache_nome: dict | None = None, apelidos: dict | None = None) -> list[dict]:
    """Uma linha por relatório, já com mês, membro, categoria e duplicidade resolvidos.
    cache_nome: nome enviado → membro, guardado ENTRE chamadas (achar o nome é a parte cara;
    quem chama zera quando a lista de membros muda).
    apelidos: {nome enviado (normalizado): membro} que o secretário já vinculou na triagem."""
    nomes = list(membros.keys())
    cache_nome = {} if cache_nome is None else cache_nome
    linhas = []
    for r in relatorios:
        if r.get("status_validacao") == "EXCLUIDO":
            continue
        ch = resolver_chave(r)
        mid = r.get("membro_id") if r.get("membro_id") in membros else None
        if not mid:
            nome = str(r.get("nome", ""))
            if nome not in cache_nome:
                mid = (apelidos or {}).get(normalizar(nome))
                cache_nome[nome] = mid if mid in membros else achar_membro(nome, nomes)
            mid = cache_nome[nome]
        situacao = "SEM_MES" if not ch else ("IDENTIFICADO" if mid else "TRIAGEM")
        cat = classificar(membros[mid], r, limite) if mid else None
        d = data_do_relatorio(r)
        linhas.append({
            "id": r.get("id"), "chave": ch, "membro_id": mid, "nome_enviado": r.get("nome", ""),
            "situacao": situacao, "categoria": cat, "categoria_manual": r.get("categoria_mes") in CATEGORIAS,
            "participou": participou(r), "horas": _num(r.get("horas")), "estudos": _num(r.get("estudos_biblicos")),
            "observacoes": str(r.get("observacoes") or "").strip() if str(r.get("observacoes") or "").lower() not in ("nan", "none") else "",
            "data": d.isoformat() if d else "", "origem": r.get("origem") or ("formulario" if r.get("data_envio") else "baixa"),
            "rotulo_banco": r.get("mes_referencia", ""), "rotulo_errado": bool(ch) and r.get("mes_referencia", "") != rotulo_banco(ch),
            "principal": True, "duplicado": False,
        })
    # duplicidade: mesmo membro, mesmo mês → vale o mais recente
    grupos: dict[tuple, list[dict]] = {}
    for ln in linhas:
        if ln["situacao"] == "IDENTIFICADO":
            grupos.setdefault((ln["membro_id"], ln["chave"]), []).append(ln)
    for g in grupos.values():
        if len(g) > 1:
            g.sort(key=lambda x: (x["data"], str(x["id"])), reverse=True)
            for i, ln in enumerate(g):
                ln["duplicado"] = True
                ln["principal"] = i == 0
    return linhas


def validas(linhas: list[dict]) -> list[dict]:
    return [ln for ln in linhas if ln["situacao"] == "IDENTIFICADO" and ln["principal"]]


def participacoes(linhas: list[dict]) -> dict[str, set[str]]:
    p: dict[str, set[str]] = {}
    for ln in validas(linhas):
        if ln["participou"]:
            p.setdefault(ln["membro_id"], set()).add(ln["chave"])
    return p


# ══════════════════════════════════════════════════════════════════════════════
# ATIVIDADE
# ══════════════════════════════════════════════════════════════════════════════
def ativo_em(part: set[str], ch: str) -> bool:
    return any(somar(ch, -i) in part for i in range(JANELA_ATIVO))


def inativo_desde(m: dict) -> str | None:
    ch = m.get("inativo_desde")
    return ch if chave_valida(ch) else None


def ativo(membro: dict, part: set[str], ch: str) -> bool:
    """Janela de 6 meses — ignorando o que veio antes do 'inativo desde' manual."""
    marco = inativo_desde(membro)
    if marco and distancia(marco, ch) >= 0:
        return any(somar(ch, -i) in part and distancia(marco, somar(ch, -i)) >= 0 for i in range(JANELA_ATIVO))
    return ativo_em(part, ch)


def situacao(membro: dict, part: set[str], ch: str) -> str:
    """ativo · inativo · sem_relatorio · fora (ainda não chegou / já saiu)."""
    if not no_quadro(membro, ch):
        return "fora"
    if ativo(membro, part, ch):
        return "ativo"
    if any(distancia(c, ch) > 0 for c in part):
        return "inativo"
    return "sem_relatorio"


def marca_manual(membro: dict, part: set[str], ch: str) -> str | None:
    """Tipo da situação marcada à mão que ainda vale em ch (None = segue a regra normal)."""
    sm = membro.get("status_manual") or {}
    tipo, desde = sm.get("tipo"), sm.get("desde")
    if tipo not in ("ativo", "inativo", "sem_relatorio") or not chave_valida(desde) or distancia(desde, ch) < 0:
        return None
    if any(distancia(desde, c) >= 0 and distancia(c, ch) >= 0 for c in part):
        return None   # entregou com participação depois da marca → vale a regra normal
    return tipo


def situacao_tela(membro: dict, part: set[str], ch: str) -> str:
    """Situação para as abas de Membros: a regra do S-1 + o que o secretário marcou à mão."""
    if not no_quadro(membro, ch):
        return "fora"
    return marca_manual(membro, part, ch) or situacao(membro, part, ch)


def eventos(membro: dict, part: set[str], meses: list[str]) -> list[dict]:
    """Viradas de situação dentro dos meses pedidos."""
    saida = []
    for ch in meses:
        if not no_quadro(membro, ch):
            continue
        antes = ativo(membro, part, somar(ch, -1))
        agora = ativo(membro, part, ch)
        teve_antes = any(distancia(c, ch) > 0 for c in part)
        if antes and not agora:
            saida.append({"chave": ch, "tipo": "inativou"})
        elif ch in part and not antes and teve_antes:
            saida.append({"chave": ch, "tipo": "reativou"})
    return saida


def ultimo_mes_com_participacao(part: set[str], ate: str) -> str | None:
    anteriores = [c for c in part if distancia(c, ate) >= 0]
    return max(anteriores) if anteriores else None


# ══════════════════════════════════════════════════════════════════════════════
# ASSISTÊNCIA
# ══════════════════════════════════════════════════════════════════════════════
def resumo_mes(qtd, total) -> dict:
    q, t = _num(qtd), _num(total)
    return {"qtd": q, "total": t, "media": round(t / q, 2) if q else 0}


def resumo_reunioes(reunioes: list[dict]) -> dict:
    vals = [_num(r.get("assistencia")) for r in reunioes if r.get("assistencia") not in (None, "")]
    return resumo_mes(len(vals), sum(vals))


def media_anual(medias_mensais: list[float]) -> float:
    """S-88/S-10: média das médias mensais (só meses com reunião)."""
    v = [m for m in medias_mensais if m]
    return round(sum(v) / len(v), 2) if v else 0


def suspeitos_assistencia(meses: dict[str, dict]) -> list[str]:
    """Meses com média muito abaixo das outras (provável erro de digitação)."""
    medias = [m["media"] for m in meses.values() if m.get("media")]
    if len(medias) < 3:
        return []
    ordenadas = sorted(medias)
    mediana = ordenadas[len(ordenadas) // 2]
    return [ch for ch, m in meses.items() if m.get("media") and m["media"] < mediana * 0.5]


# ══════════════════════════════════════════════════════════════════════════════
# S-1 (mensal) · PENDÊNCIAS · S-10 (anual)
# ══════════════════════════════════════════════════════════════════════════════
def s1(ch: str, linhas: list[dict], membros: dict[str, dict], media_fim_semana=0, part=None) -> dict:
    part = part if part is not None else participacoes(linhas)
    ativos = sum(1 for mid, m in membros.items() if situacao(m, part.get(mid, set()), ch) == "ativo")
    blocos = {c: {"relatorios": 0, "horas": 0, "estudos": 0} for c in CATEGORIAS}
    for ln in validas(linhas):
        if ln["chave"] != ch or not ln["participou"]:
            continue
        b = blocos[ln["categoria"]]
        b["relatorios"] += 1
        b["estudos"] += ln["estudos"]
        if ln["categoria"] != PUB:
            b["horas"] += ln["horas"]
    return {"chave": ch, "rotulo": rotulo(ch), "ativos": ativos, "media_fim_semana": media_fim_semana,
            "publicadores": blocos[PUB], "auxiliares": blocos[AUX], "regulares": blocos[REG]}


def pendencias(ch: str, linhas: list[dict], membros: dict[str, dict], part=None) -> dict:
    """Quem ainda não entregou no mês: ativos/novos (cobrar), inativos e tirados da lista (sem relatório)."""
    part = part if part is not None else participacoes(linhas)
    entregaram = {ln["membro_id"] for ln in validas(linhas) if ln["chave"] == ch}
    # pioneiro auxiliar varia mês a mês: quem ainda não entregou conta como auxiliar se foi
    # auxiliar no mês anterior (auxiliar contínuo) ou está marcado assim no cadastro
    aux_antes = {ln["membro_id"] for ln in validas(linhas) if ln["chave"] == somar(ch, -1) and ln["categoria"] == AUX}
    grupos: dict[str, list] = {"cobrar": [], "inativos": [], "sem_relatorio": []}
    for mid, m in membros.items():
        if mid in entregaram or not no_quadro(m, ch):
            continue
        p = part.get(mid, set())
        mk = marca_manual(m, p, ch)
        st = mk or ("inativo" if situacao(m, p, somar(ch, -1)) == "inativo" else "cobrar")
        item = {"membro_id": mid, "nome": m.get("nome_oficial") or mid, "grupo": m.get("grupo", ""),
                "regular": eh_regular(m), "ultimo": ultimo_mes_com_participacao(p, somar(ch, -1))}
        item["cat"] = ("R" if item["regular"] else
                       "A" if mid in aux_antes or m.get("categoria") == AUX or "Pioneiro auxiliar" in cargos(m) else "P")
        grupos[{"inativo": "inativos", "sem_relatorio": "sem_relatorio"}.get(st, "cobrar")].append(item)
    chave_ord = lambda x: normalizar(x["nome"])  # noqa: E731
    return {k: sorted(v, key=chave_ord) for k, v in grupos.items()}


def s10(as_: int, linhas: list[dict], membros: dict[str, dict], assist: dict, cfg: dict | None = None,
        ate: str | None = None) -> dict:
    """assist = {"meio": {chave: resumo}, "fim": {chave: resumo}}"""
    cfg = cfg or {}
    meses = meses_do_as(as_)
    if ate:
        meses = [c for c in meses if distancia(c, ate) >= 0]
    part = participacoes(linhas)
    ultimo = meses[-1] if meses else None
    novos_inativos, reativados = [], []
    for mid, m in membros.items():
        for ev in eventos(m, part.get(mid, set()), meses):
            item = {"membro_id": mid, "nome": m.get("nome_oficial") or mid, "chave": ev["chave"]}
            (novos_inativos if ev["tipo"] == "inativou" else reativados).append(item)
    ativos_ids = [mid for mid, m in membros.items() if ultimo and situacao(m, part.get(mid, set()), ultimo) == "ativo"]
    cont = lambda campo: sum(1 for mid in ativos_ids if membros[mid].get(campo))  # noqa: E731
    med = lambda tipo: media_anual([(assist.get(tipo) or {}).get(c, {}).get("media", 0) for c in meses])  # noqa: E731
    por_nome = lambda x: (x["chave"], normalizar(x["nome"]))  # noqa: E731
    return {
        "ano_servico": as_, "ate": ultimo, "media_fim_semana": med("fim"), "media_meio_semana": med("meio"),
        "ativos": len(ativos_ids), "novos_inativos": sorted(novos_inativos, key=por_nome),
        "reativados": sorted(reativados, key=por_nome),
        "surdos": cont("surdo"), "cegos": cont("cego"), "presos": cont("preso"),
        "territorios_total": _num(cfg.get("territorios_total")),
        "territorios_nao_trabalhados": _num(cfg.get("territorios_nao_trabalhados")),
    }


def cartao(membro_id: str, as_: int, linhas: list[dict]) -> list[dict]:
    """As 12 linhas (set→ago) do cartão S-21 de um membro."""
    por_mes = {ln["chave"]: ln for ln in validas(linhas) if ln["membro_id"] == membro_id}
    saida = []
    for ch in meses_do_as(as_):
        ln = por_mes.get(ch)
        if not ln:
            saida.append({"chave": ch, "entregou": False})
            continue
        saida.append({"chave": ch, "entregou": True, "participou": ln["participou"], "estudos": ln["estudos"],
                      "auxiliar": ln["categoria"] == AUX,
                      "horas": ln["horas"] if ln["categoria"] != PUB else 0,
                      "observacoes": ln["observacoes"], "categoria": ln["categoria"]})
    return saida


def cartao_total(categoria: str, as_: int, linhas: list[dict]) -> list[dict]:
    """Cartão de totais (padrão JW Hub): estudos, horas e nº de relatórios na observação."""
    saida = []
    for ch in meses_do_as(as_):
        lns = [ln for ln in validas(linhas) if ln["chave"] == ch and ln["categoria"] == categoria and ln["participou"]]
        if not lns:
            saida.append({"chave": ch, "entregou": False})
            continue
        saida.append({"chave": ch, "entregou": True, "participou": True,
                      "estudos": sum(ln["estudos"] for ln in lns),
                      "horas": sum(ln["horas"] for ln in lns) if categoria != PUB else 0,
                      "auxiliar": False, "observacoes": str(len(lns)), "relatorios": len(lns)})
    return saida


def totais_ano(membro: dict, membro_id: str, as_: int, linhas: list[dict], meta: int = 600, ate: str | None = None) -> dict:
    """Somas do ano de serviço (estudos e horas) e a meta do pioneiro regular.
    `ate` = último mês já fechado/em curso, para dizer quanto falta no ano corrente."""
    cart = cartao(membro_id, as_, linhas)
    horas = sum(ln.get("horas", 0) for ln in cart if ln.get("entregou"))
    horas_todas = sum(ln.get("horas_brutas", ln.get("horas", 0)) for ln in cart if ln.get("entregou"))
    estudos = sum(ln.get("estudos", 0) for ln in cart if ln.get("entregou"))
    meses_reg = [ln["chave"] for ln in cart if ln.get("entregou") and ln.get("categoria") == REG]
    saida = {"ano_servico": as_, "horas": horas, "estudos": estudos, "horas_todas": horas_todas,
             "entregues": sum(1 for ln in cart if ln.get("entregou")),
             "participou": sum(1 for ln in cart if ln.get("entregou") and ln.get("participou")),
             "regular": bool(meses_reg) or eh_regular(membro)}
    if saida["regular"]:
        meses = meses_do_as(as_)
        restantes = [c for c in meses if ate and distancia(ate, c) > 0]
        horas_reg = sum(ln.get("horas", 0) for ln in cart if ln.get("entregou") and ln.get("categoria") == REG)
        falta = max(meta - horas_reg, 0)
        saida.update(meta=meta, horas_regular=horas_reg, falta=falta, meses_restantes=len(restantes),
                     encerrado=not restantes, atingiu=horas_reg >= meta,
                     ritmo_necessario=round(falta / len(restantes), 1) if restantes and falta else 0,
                     media_mes=round(horas_reg / len(meses_reg), 1) if meses_reg else 0)
    return saida
