"""
hub/secretaria_partes.py — Secretário › PARTES: designações automáticas (dez/2026)

O que faz
  • Selo FAZ PARTE por membro (quem entra no sorteio) + as partes que a pessoa NÃO faz.
  • Catálogo de partes editável: reunião do meio de semana (Vida e Ministério) e designações de apoio
    (indicador, microfone, som/vídeo, leitor), cada uma com: ativa, vagas, só irmãos, com ajudante e em qual reunião.
  • O sistema monta o MÊS INTEIRO sozinho (ao abrir a aba: mês atual se faltar; a partir do dia 15, o próximo),
    seguindo as regras:
      1. pares do mesmo gênero (titular e ajudante);
      2. partes "só irmãos" só para irmãos;
      3. rodízio justo: quem fez há mais tempo / menos vezes vem primeiro (contas separadas: reunião × apoio);
      4. folga: ninguém duas vezes no mesmo dia, nem em semanas seguidas (só relaxa se faltar gente);
      5. SEM REPETIR PARES: o ajudante preferido é alguém que nunca fez dupla com o titular (olha os últimos 6 meses).
  • O secretário confere e pode trocar qualquer pessoa; "gerar de novo" refaz o mês.

Banco (econômico): congregacoes/<cong>/partes/config  e  congregacoes/<cong>/partes/<AAAA-MM>, lidos sob demanda e
guardados em memória.
"""
from __future__ import annotations

import random
import threading
import time
from datetime import date, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request

import banco
import governanca
import secretaria as SEC
import secretaria_regras as R

router = APIRouter(prefix="/api/secretaria")

CATALOGO_PADRAO = [
    # reunião do meio de semana — Vida e Ministério (partes de estudante)
    {"id": "leitura", "nome": "Leitura da Bíblia", "grupo": "reuniao", "reuniao": "meio", "vagas": 1, "so_irmaos": True, "ajudante": False, "ativa": True},
    {"id": "conversas", "nome": "Iniciando conversas", "grupo": "reuniao", "reuniao": "meio", "vagas": 1, "so_irmaos": False, "ajudante": True, "ativa": True},
    {"id": "interesse", "nome": "Cultivando o interesse", "grupo": "reuniao", "reuniao": "meio", "vagas": 1, "so_irmaos": False, "ajudante": True, "ativa": True},
    {"id": "discipulos", "nome": "Fazendo discípulos", "grupo": "reuniao", "reuniao": "meio", "vagas": 1, "so_irmaos": False, "ajudante": True, "ativa": True},
    {"id": "crencas", "nome": "Explicando suas crenças", "grupo": "reuniao", "reuniao": "meio", "vagas": 1, "so_irmaos": False, "ajudante": True, "ativa": False},
    {"id": "discurso", "nome": "Discurso", "grupo": "reuniao", "reuniao": "meio", "vagas": 1, "so_irmaos": True, "ajudante": False, "ativa": False},
    # designações de apoio
    {"id": "indicador", "nome": "Indicador", "grupo": "apoio", "reuniao": "ambas", "vagas": 2, "so_irmaos": True, "ajudante": False, "ativa": True},
    {"id": "microfone", "nome": "Microfone volante", "grupo": "apoio", "reuniao": "ambas", "vagas": 2, "so_irmaos": True, "ajudante": False, "ativa": True},
    {"id": "som", "nome": "Som e vídeo", "grupo": "apoio", "reuniao": "ambas", "vagas": 1, "so_irmaos": True, "ajudante": False, "ativa": True},
    {"id": "leitor", "nome": "Leitor", "grupo": "apoio", "reuniao": "ambas", "vagas": 1, "so_irmaos": True, "ajudante": False, "ativa": True},
]
AJUDANTE = "ajudante"            # pseudo-parte: "não faz ajudante"
MESES_HISTORICO = 6               # pares e rodízio olham os últimos 6 meses
DIA_GERAR_PROXIMO = 15            # a partir deste dia, o próximo mês também é montado sozinho
DIA_PADRAO = {"meio": 2, "fim": 6}   # quarta e domingo, se o Secretário ainda não definiu em Ajustes

_trava = threading.RLock()
_cache: dict = {"config": None, "meses": {}}


# ══════════════════════════════════════════════════════════════════════════════
# armazenamento (memória + banco)
# ══════════════════════════════════════════════════════════════════════════════
def _col():
    return SEC._cong().collection("partes")


def config() -> dict:
    with _trava:
        if _cache["config"] is None:
            s = _col().document("config").get(timeout=banco.TIMEOUT)
            d = (s.to_dict() or {}) if s.exists else {}
            _cache["config"] = {"catalogo": d.get("catalogo") or [dict(x) for x in CATALOGO_PADRAO], "membros": d.get("membros") or {}}
        return _cache["config"]


def salvar_config(novo: dict):
    with _trava:
        c = {**config(), **novo}
        _col().document("config").set(c, timeout=banco.TIMEOUT)
        _cache["config"] = c


def mes_doc(ch: str) -> dict | None:
    with _trava:
        if ch not in _cache["meses"]:
            s = _col().document(ch).get(timeout=banco.TIMEOUT)
            _cache["meses"][ch] = (s.to_dict() or None) if s.exists else None
        return _cache["meses"][ch]


def salvar_mes(ch: str, d: dict):
    with _trava:
        _col().document(ch).set(d, timeout=banco.TIMEOUT)
        _cache["meses"][ch] = d


def esquecer():
    _cache["config"] = None
    _cache["meses"].clear()


# ══════════════════════════════════════════════════════════════════════════════
# regras (puras — testáveis sem banco)
# ══════════════════════════════════════════════════════════════════════════════
def somar_mes(ch: str, n: int) -> str:
    a, m = int(ch[:4]), int(ch[5:7]) - 1 + n
    return f"{a + m // 12:04d}-{m % 12 + 1:02d}"


def reunioes_do_mes(ch: str, dia_meio: int, dia_fim: int) -> list[dict]:
    """[{data:'AAAA-MM-DD', tipo:'meio'|'fim'}] em ordem, para cada dia da semana configurado."""
    a, m = int(ch[:4]), int(ch[5:7])
    d = date(a, m, 1)
    out = []
    while d.month == m:
        for tipo, dia in (("meio", dia_meio), ("fim", dia_fim)):
            if dia is not None and dia >= 0 and d.weekday() == dia:
                out.append({"data": d.isoformat(), "tipo": tipo})
        d += timedelta(days=1)
    return out


def masc(m: dict) -> bool:
    return R.normalizar(m.get("genero") or "").startswith("masc")


def fem(m: dict) -> bool:
    return R.normalizar(m.get("genero") or "").startswith("fem")


def pode_fazer(m: dict, parte: dict, prefs: dict) -> bool:
    if parte["id"] in (prefs.get("nao") or []):
        return False
    if parte.get("so_irmaos") and not masc(m):
        return False
    if parte.get("ajudante") and not (masc(m) or fem(m)):
        return False   # dupla exige gênero na ficha
    return True


def historico(docs: list[dict]) -> dict:
    """Assignments de meses anteriores → contagens por grupo, última data por pessoa e pares já feitos."""
    h = {"conta": {}, "ultima": {}, "pares": {}}
    for doc in docs:
        for r in (doc or {}).get("reunioes") or []:
            for it in r.get("itens") or []:
                for papel in ("titular", "ajudante"):
                    mid = it.get(papel)
                    if not mid:
                        continue
                    g = it.get("grupo", "reuniao")
                    h["conta"][(mid, g)] = h["conta"].get((mid, g), 0) + 1
                    if r["data"] > h["ultima"].get(mid, ""):
                        h["ultima"][mid] = r["data"]
                if it.get("titular") and it.get("ajudante"):
                    k = frozenset((it["titular"], it["ajudante"]))
                    h["pares"][k] = max(h["pares"].get(k, ""), r["data"])
    return h


def _semanas_seguidas(ultima: str, data: str) -> bool:
    if not ultima or ultima >= data:
        return False
    d = (date.fromisoformat(data) - date.fromisoformat(ultima)).days
    return d <= 7


def gerar(ch: str, membros: dict, cfg_partes: dict, dia_meio: int, dia_fim: int, anteriores: list[dict],
          semente: int | None = None) -> dict:
    """Monta o mês inteiro. membros: {mid: ficha}; só entra quem tem o selo FAZ PARTE."""
    rnd = random.Random(semente)
    prefs = cfg_partes.get("membros") or {}
    catalogo = [p for p in (cfg_partes.get("catalogo") or CATALOGO_PADRAO) if p.get("ativa")]
    elegiveis = {mid: m for mid, m in membros.items() if (prefs.get(mid) or {}).get("faz")}
    h = historico(anteriores)
    sorteio = {mid: rnd.random() for mid in elegiveis}     # desempate aleatório (muda a cada geração)
    avisos, reunioes = [], []

    def chave(mid, grupo):
        return (h["conta"].get((mid, grupo), 0), h["ultima"].get(mid, ""), sorteio[mid])

    def registrar(mid, grupo, data):
        h["conta"][(mid, grupo)] = h["conta"].get((mid, grupo), 0) + 1
        h["ultima"][mid] = max(h["ultima"].get(mid, ""), data)

    for reu in reunioes_do_mes(ch, dia_meio, dia_fim):
        data, usados, itens = reu["data"], set(), []
        partes = [p for p in catalogo if p.get("reuniao", "meio") in (reu["tipo"], "ambas")]
        ordem = {p["id"]: i for i, p in enumerate(partes)}
        partes = sorted(partes, key=lambda p: not p.get("so_irmaos"))   # as "só irmãos" primeiro (são as mais difíceis de cobrir)
        for parte in partes:
            for v in range(max(1, int(parte.get("vagas") or 1))):
                base = [mid for mid, m in elegiveis.items() if mid not in usados and pode_fazer(m, parte, prefs.get(mid) or {})]
                cands = [mid for mid in base if not _semanas_seguidas(h["ultima"].get(mid, ""), data)] or base
                item = {"id": f"{parte['id']}-{v + 1}", "parte_id": parte["id"], "parte": parte["nome"], "grupo": parte.get("grupo", "reuniao"),
                        "titular": "", "ajudante": "" if parte.get("ajudante") else None}
                if not cands:
                    avisos.append(f"{data}: ninguém disponível para {parte['nome']}.")
                    itens.append(item)
                    continue
                if parte.get("ajudante"):   # titular precisa ter um ajudante possível do mesmo gênero
                    def tem_par(t):
                        return any(a != t and a not in usados and (masc(elegiveis[a]) == masc(elegiveis[t]))
                                   and AJUDANTE not in ((prefs.get(a) or {}).get("nao") or []) for a in elegiveis)
                    cands = [c for c in cands if tem_par(c)] or cands
                tit = min(cands, key=lambda mid: chave(mid, item["grupo"]))
                item["titular"] = tit
                usados.add(tit)
                registrar(tit, item["grupo"], data)
                if parte.get("ajudante"):
                    base_a = [a for a in elegiveis if a not in usados and (masc(elegiveis[a]) == masc(elegiveis[tit]))
                              and (masc(elegiveis[a]) or fem(elegiveis[a])) and AJUDANTE not in ((prefs.get(a) or {}).get("nao") or [])]
                    cand_a = base_a
                    if cand_a:
                        # SEM REPETIR PARES vem antes de tudo: quem nunca fez dupla com o titular; depois a folga;
                        # depois o rodízio. Só repete dupla se não houver nenhuma outra pessoa possível.
                        aj = min(cand_a, key=lambda a: (h["pares"].get(frozenset((tit, a)), "") != "",
                                                        _semanas_seguidas(h["ultima"].get(a, ""), data),
                                                        h["pares"].get(frozenset((tit, a)), "")) + chave(a, item["grupo"]))
                        if frozenset((tit, aj)) in h["pares"]:
                            avisos.append(f"{data}: {parte['nome']} repete uma dupla (não havia outra opção).")
                        item["ajudante"] = aj
                        usados.add(aj)
                        registrar(aj, item["grupo"], data)
                        h["pares"][frozenset((tit, aj))] = data
                    else:
                        avisos.append(f"{data}: sem ajudante do mesmo gênero para {parte['nome']}.")
                itens.append(item)
        itens.sort(key=lambda it: (ordem.get(it["parte_id"], 99), it["id"]))   # na tela, na ordem do catálogo
        reunioes.append({"data": data, "tipo": reu["tipo"], "itens": itens})
    return {"mes": ch, "reunioes": reunioes, "avisos": avisos}


# ══════════════════════════════════════════════════════════════════════════════
# serviço
# ══════════════════════════════════════════════════════════════════════════════
def _membros_no_quadro() -> dict:
    SEC.BASE.atualizar()
    atual = SEC._mes_atual()
    return {mid: m for mid, m in (SEC.BASE.membros or {}).items() if R.no_quadro(m, atual)}


def _dias() -> tuple[int, int, list[str]]:
    c = SEC.BASE.config()
    meio, fim = c.get("dia_meio", -1), c.get("dia_fim", -1)
    avisos = []
    if meio is None or meio < 0:
        meio = DIA_PADRAO["meio"]; avisos.append("Dia da reunião do meio de semana não definido em Ajustes — usando quarta-feira.")
    if fim is None or fim < 0:
        fim = DIA_PADRAO["fim"]; avisos.append("Dia da reunião do fim de semana não definido em Ajustes — usando domingo.")
    return meio, fim, avisos


def montar_mes(ch: str, por: str) -> dict:
    meio, fim, av = _dias()
    anteriores = [mes_doc(somar_mes(ch, -i)) for i in range(1, MESES_HISTORICO + 1)]
    d = gerar(ch, _membros_no_quadro(), config(), meio, fim, [x for x in anteriores if x])
    d.update(avisos=av + d["avisos"], gerado_em=SEC._agora(), gerado_por=por, editado=False)
    salvar_mes(ch, d)
    return d


def _mes_civil() -> str:
    return datetime.now(R.FUSO).strftime("%Y-%m")


def _saida_mes(ch: str, d: dict | None) -> dict:
    import copy
    nomes = {mid: (m.get("nome_oficial") or mid) for mid, m in (SEC.BASE.membros or {}).items()}
    d = copy.deepcopy(d)
    if d:
        for r in d.get("reunioes") or []:
            for it in r.get("itens") or []:
                it["titular_nome"] = nomes.get(it.get("titular"), it.get("titular") or "")
                it["ajudante_nome"] = nomes.get(it.get("ajudante"), it.get("ajudante") or "") if it.get("ajudante") is not None else None
    return {"mes": ch, "dados": d}


# ══════════════════════════════════════════════════════════════════════════════
# rotas
# ══════════════════════════════════════════════════════════════════════════════
@router.get("/partes")
def ver_partes(request: Request, mes: str = ""):
    u, p = SEC._contexto(request)
    atual = _mes_civil()
    ch = mes if R.chave_valida(mes) else atual
    membros = _membros_no_quadro()
    cfg = config()
    d = mes_doc(ch)
    # MÊS INTEIRO, SOZINHO: o mês atual (se faltar) e, a partir do dia 15, o próximo
    automatico = ch == atual or (ch == somar_mes(atual, 1) and datetime.now(R.FUSO).day >= DIA_GERAR_PROXIMO)
    faz = sum(1 for mid in membros if (cfg["membros"].get(mid) or {}).get("faz"))
    if d is None and automatico and faz >= 2:
        d = montar_mes(ch, "automático")
    lista = sorted(({"id": mid, "nome": m.get("nome_oficial") or mid, "genero": m.get("genero") or "",
                     "faz": bool((cfg["membros"].get(mid) or {}).get("faz")), "nao": (cfg["membros"].get(mid) or {}).get("nao") or []}
                    for mid, m in membros.items()), key=lambda x: R.normalizar(x["nome"]))
    return SEC._json({"catalogo": cfg["catalogo"], "membros": lista, "atual": atual, "proximo": somar_mes(atual, 1),
                      "faz_parte": faz, **_saida_mes(ch, d)})


@router.put("/partes/config")
async def salvar_partes_config(request: Request):
    u, p = SEC._contexto(request)
    c = await request.json()
    cfg = config()
    novo = {}
    if isinstance(c.get("catalogo"), list):
        cat = []
        for x in c["catalogo"][:40]:
            nome = " ".join(str(x.get("nome") or "").split())[:60]
            if not nome:
                continue
            pid = R.normalizar(str(x.get("id") or nome)).replace(" ", "-")[:30] or f"p{len(cat)}"
            cat.append({"id": pid, "nome": nome, "grupo": "apoio" if x.get("grupo") == "apoio" else "reuniao",
                        "reuniao": x.get("reuniao") if x.get("reuniao") in ("meio", "fim", "ambas") else "meio",
                        "vagas": SEC._int(x.get("vagas") or 1, 1, 6), "so_irmaos": bool(x.get("so_irmaos")),
                        "ajudante": bool(x.get("ajudante")), "ativa": bool(x.get("ativa", True))})
        novo["catalogo"] = cat
    if isinstance(c.get("membros"), dict):   # {mid: {faz, nao}} — só quem mudou
        m = dict(cfg["membros"])
        validos = set(SEC.BASE.membros or {})
        for mid, v in list(c["membros"].items())[:600]:
            if mid not in validos or not isinstance(v, dict):
                continue
            antes = m.get(mid) or {}
            depois = {"faz": bool(v.get("faz", antes.get("faz"))), "nao": [str(x)[:30] for x in (v.get("nao", antes.get("nao")) or [])][:40]}
            governanca.aplicar_campos(p, "secretaria", {"faz_parte": antes.get("faz", False), "partes_nao": antes.get("nao") or []},
                                      {"faz_parte": depois["faz"], "partes_nao": depois["nao"]})
            m[mid] = depois
        novo["membros"] = m
    salvar_config(novo)
    return {"ok": True}


@router.post("/partes/{mes}/gerar")
def gerar_de_novo(mes: str, request: Request):
    u, p = SEC._contexto(request)
    if not R.chave_valida(mes):
        raise HTTPException(422, "Mês inválido.")
    if sum(1 for mid in _membros_no_quadro() if (config()["membros"].get(mid) or {}).get("faz")) < 2:
        raise HTTPException(422, "Marque pelo menos 2 pessoas com o selo FAZ PARTE.")
    d = montar_mes(mes, u.get("nome") or u.get("login") or "")
    return SEC._json(_saida_mes(mes, d))


@router.put("/partes/{mes}/designacao")
async def trocar(mes: str, request: Request):
    """Troca a pessoa de uma designação: {data, item_id, papel: titular|ajudante, membro_id ('' = vago)}."""
    u, p = SEC._contexto(request)
    c = await request.json()
    d = mes_doc(mes)
    if not d:
        raise HTTPException(404, "Mês sem designações.")
    papel = "ajudante" if c.get("papel") == "ajudante" else "titular"
    mid = str(c.get("membro_id") or "")
    if mid and mid not in (SEC.BASE.membros or {}):
        raise HTTPException(404, "Membro não encontrado.")
    for r in d.get("reunioes") or []:
        if r.get("data") != c.get("data"):
            continue
        for it in r.get("itens") or []:
            if it.get("id") == c.get("item_id"):
                governanca.aplicar_campos(p, "secretaria", {"designacoes": it.get(papel) or ""}, {"designacoes": mid})
                it[papel] = mid
                d.update(editado=True, editado_em=SEC._agora(), editado_por=u.get("nome") or u.get("login") or "")
                salvar_mes(mes, d)
                return SEC._json(_saida_mes(mes, d))
    raise HTTPException(404, "Designação não encontrada.")


def ligar(app):
    app.include_router(router)
