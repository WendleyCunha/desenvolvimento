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

APOSTILA (jan/2027): o PDF da reunião com os nomes preenchidos (secretaria_apostila.py) vale para as PARTES DA REUNIÃO do meio
de semana; nessas datas o sorteio monta só as designações de apoio, sem escolher quem já tem parte no dia. "Gerar de novo" mantém a
apostila. Publicada, a programação aparece nos Anúncios do app Relatórios, sempre igual ao que está aqui (trocou a pessoa, muda lá).

Banco (econômico): congregacoes/<cong>/partes/config  e  congregacoes/<cong>/partes/<AAAA-MM>, lidos sob demanda e
guardados em memória.
"""
from __future__ import annotations

import random
import re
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
_cache = banco.por_empresa(lambda: {"config": None, "meses": {}})   # cada empresa com a sua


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
            _cache["config"] = {"catalogo": d.get("catalogo") or [dict(x) for x in CATALOGO_PADRAO], "membros": d.get("membros") or {},
                                "nomes_pdf": d.get("nomes_pdf") or {}, "programa": d.get("programa") or {},
                                "avulsos": d.get("avulsos") or {}}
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
          semente: int | None = None, fixos: dict | None = None) -> dict:
    """Monta o mês inteiro. membros: {mid: ficha}; só entra quem tem o selo FAZ PARTE.
    fixos: {data: reunião da apostila} — nessas datas as partes da reunião já vêm prontas; o sorteio faz só o apoio."""
    fixos = fixos or {}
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

    datas = reunioes_do_mes(ch, dia_meio, dia_fim)
    datas += [{"data": d, "tipo": "meio"} for d in fixos if d not in {x["data"] for x in datas}]
    for reu in sorted(datas, key=lambda x: x["data"]):
        data, usados, itens = reu["data"], set(), []
        fixo = fixos.get(data)
        partes = [p for p in catalogo if p.get("reuniao", "meio") in (reu["tipo"], "ambas") and not (fixo and p.get("grupo") != "apoio")]
        for it in (fixo or {}).get("itens") or []:
            for mid in {it.get("titular"), it.get("ajudante")} - {None, ""}:
                usados.add(mid)
                registrar(mid, "reuniao", data)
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
        r = {"data": data, "tipo": reu["tipo"], "itens": itens}
        if fixo:
            r.update(itens=list(fixo["itens"]) + itens, programa=fixo["programa"])
        reunioes.append(r)
    return {"mes": ch, "reunioes": reunioes, "avisos": avisos}


# ══════════════════════════════════════════════════════════════════════════════
# serviço
# ══════════════════════════════════════════════════════════════════════════════
def _avulsos(todos: bool = False) -> dict:
    """Quem faz parte mas não está na lista de publicadores (não envia relatório). Só existe aqui em Partes.
    Quem saiu (fora) continua com nome nas designações antigas."""
    return {i: {"nome_oficial": x.get("nome") or i, "genero": x.get("genero") or "", "avulso": True}
            for i, x in (config().get("avulsos") or {}).items() if todos or not x.get("fora")}


def _membros_no_quadro() -> dict:
    SEC.BASE.atualizar()
    atual = SEC._mes_atual()
    return {**{mid: m for mid, m in (SEC.BASE.membros or {}).items() if R.no_quadro(m, atual)}, **_avulsos()}


def _todas() -> dict:
    if SEC.BASE.membros is None:
        SEC.BASE.atualizar()
    return {**(SEC.BASE.membros or {}), **_avulsos(True)}


def _validas() -> dict:
    """Quem pode receber designação agora (ficha qualquer ou pessoa sem ficha ativa)."""
    return {**(SEC.BASE.membros or {}), **_avulsos()}


def _dias() -> tuple[int, int, list[str]]:
    c = SEC.BASE.config()
    meio, fim = c.get("dia_meio", -1), c.get("dia_fim", -1)
    avisos = []
    if meio is None or meio < 0:
        meio = DIA_PADRAO["meio"]; avisos.append("Dia da reunião do meio de semana não definido em Ajustes — usando quarta-feira.")
    if fim is None or fim < 0:
        fim = DIA_PADRAO["fim"]; avisos.append("Dia da reunião do fim de semana não definido em Ajustes — usando domingo.")
    return meio, fim, avisos


def _da_apostila(doc: dict | None) -> dict:
    """{data: {itens, programa}} do que veio da apostila neste mês."""
    return {r["data"]: {"itens": [it for it in r["itens"] if it.get("origem") == "apostila"], "programa": r["programa"]}
            for r in (doc or {}).get("reunioes") or [] if r.get("programa")}


def montar_mes(ch: str, por: str) -> dict:
    meio, fim, av = _dias()
    anteriores = [mes_doc(somar_mes(ch, -i)) for i in range(1, MESES_HISTORICO + 1)]
    d = gerar(ch, _membros_no_quadro(), config(), meio, fim, [x for x in anteriores if x],
              fixos=_da_apostila(mes_doc(ch)))
    d.update(avisos=av + d["avisos"], gerado_em=SEC._agora(), gerado_por=por, editado=False)
    salvar_mes(ch, d)
    return d


def _mes_civil() -> str:
    return datetime.now(R.FUSO).strftime("%Y-%m")


def _saida_mes(ch: str, d: dict | None) -> dict:
    import copy
    import secretaria_designacoes as D
    nomes = {mid: (m.get("nome_oficial") or mid) for mid, m in _todas().items()}
    d = copy.deepcopy(d)
    if d:
        resp = D.respostas(ch)
        for r in d.get("reunioes") or []:
            for it in r.get("itens") or []:
                it["titular_nome"] = nomes.get(it.get("titular"), it.get("titular") or it.get("titular_txt") or "")
                it["ajudante_nome"] = nomes.get(it.get("ajudante"), it.get("ajudante") or it.get("ajudante_txt") or "") if it.get("ajudante") is not None else None
                for k in ("titular", "ajudante"):
                    if it.get(k):
                        it[k + "_resp"] = D.estado(resp.get(D.chave(r["data"], it, k)))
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
                     "faz": bool((cfg["membros"].get(mid) or {}).get("faz")), "nao": (cfg["membros"].get(mid) or {}).get("nao") or [],
                     "avulso": bool(m.get("avulso"))}
                    for mid, m in membros.items()), key=lambda x: R.normalizar(x["nome"]))
    return SEC._json({"catalogo": cfg["catalogo"], "membros": lista, "atual": atual, "proximo": somar_mes(atual, 1),
                      "faz_parte": faz, "programa": {"publicado": bool((cfg.get("programa") or {}).get("publicado")), "tem": bool(_semanas_publicaveis())},
                      **_saida_mes(ch, d)})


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
        validos = set(_validas())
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
    if mid and mid not in _validas():
        raise HTTPException(404, "Membro não encontrado.")
    for r in d.get("reunioes") or []:
        if r.get("data") != c.get("data"):
            continue
        for it in r.get("itens") or []:
            if it.get("id") == c.get("item_id"):
                governanca.aplicar_campos(p, "secretaria", {"designacoes": it.get(papel) or ""}, {"designacoes": mid})
                it[papel] = mid
                if it.get("origem") == "apostila":
                    it[papel + "_txt"] = ""        # o nome do PDF não vale mais: sai o da ficha escolhida
                    _limpar_anuncios()
                d.update(editado=True, editado_em=SEC._agora(), editado_por=u.get("nome") or u.get("login") or "")
                salvar_mes(mes, d)
                return SEC._json(_saida_mes(mes, d))
    raise HTTPException(404, "Designação não encontrada.")


# ══════════════════════════════════════════════════════════════════════════════
# APOSTILA (PDF) → partes da reunião + programação nos Anúncios
# ══════════════════════════════════════════════════════════════════════════════
MAX_PDF = 20 * 1024 * 1024


def _limpar_anuncios():
    import relatorios_publico
    relatorios_publico.limpar_cache()


def _parte_id(titulo: str) -> str:
    """Parte da apostila → parte do catálogo (para o rodízio contar junto); as outras ficam como 'apostila'."""
    n = R.normalizar(titulo)
    return next((p["id"] for p in config()["catalogo"] if p.get("grupo") != "apoio" and R.normalizar(p["nome"]) == n), "apostila")


def _curto(nome: str) -> str:
    """Nome para o app público: primeiro nome e inicial do último (Miriam Souza Oliveira → Miriam O.)."""
    p = [x for x in str(nome or "").split() if R.normalizar(x) not in R._LIGA]
    return " ".join(p[:1] + [p[-1][0].upper() + "."] if len(p) > 1 else p)


def _ligar_nome(nome: str, chave: str, membros: dict, lembrados: dict) -> dict:
    import secretaria_apostila as AP
    cands = AP.candidatos(nome, membros)
    if lembrados.get(chave) in membros:
        return {"membro_id": lembrados[chave], "confianca": "lembrado", "candidatos": cands}
    if len(cands) == 1:
        return {"membro_id": cands[0], "confianca": "unico", "candidatos": cands}
    return {"membro_id": "", "confianca": "escolher" if cands else "nenhum", "candidatos": cands[:12]}


@router.post("/partes/apostila/ler")
async def apostila_ler(request: Request):
    """Lê o PDF e devolve as semanas e os nomes a conferir. Não grava nada; o arquivo é descartado."""
    import base64

    from starlette.concurrency import run_in_threadpool

    import secretaria_apostila as AP
    SEC._contexto(request)
    c = await request.json()
    try:
        dados = base64.b64decode(str(c.get("base64") or ""), validate=True)
    except ValueError:
        raise HTTPException(400, "Arquivo inválido.")
    if len(dados) > MAX_PDF:
        raise HTTPException(413, "Arquivo grande demais (máx. 20 MB).")
    if not dados.startswith(b"%PDF"):
        raise HTTPException(422, "Escolha o PDF da apostila.")
    try:
        r = await run_in_threadpool(AP.ler, dados, datetime.now(R.FUSO).date())
    except AP.ErroApostila as e:
        raise HTTPException(422, str(e))
    membros, lembrados, nomes = _membros_no_quadro(), config().get("nomes_pdf") or {}, {}
    meio, _, _ = _dias()
    for s in r["semanas"]:
        s["data"] = (date.fromisoformat(s["inicio"]) + timedelta(days=meio)).isoformat()
        for it in s["itens"]:
            for n in it["nomes"]:
                k = AP.norma(n)
                x = nomes.setdefault(k, {"chave": k, "nome": n, "onde": []})
                x["onde"].append(f"{it['titulo']} · {s['periodo'].lower()}")
    lista = [{**x, **_ligar_nome(x["nome"], k, membros, lembrados)} for k, x in nomes.items()]
    lista.sort(key=lambda x: ({"nenhum": 0, "escolher": 0}.get(x["confianca"], 1), R.normalizar(x["nome"])))
    ja = [s["data"] for s in r["semanas"] if s["data"] in _da_apostila(mes_doc(s["data"][:7]))]
    return SEC._json({"semanas": r["semanas"], "nomes": lista, "sobras": r["sobras"], "ja": ja,
                      "avulsos": [{"id": i, "nome": x["nome_oficial"]} for i, x in _avulsos().items()],
                      "vazios": [f"{s['periodo'].lower()}: {it['titulo']}" for s in r["semanas"] for it in s["itens"] if not it["nomes"]]})


@router.post("/partes/apostila/aplicar")
async def apostila_aplicar(request: Request):
    """{semanas (como vieram de /ler), nomes: {chave: membro_id ou ''}, publicar}"""
    import secretaria_apostila as AP
    u, p = SEC._contexto(request)
    c = await request.json()
    publicar = bool(c.get("publicar"))
    if publicar:
        SEC._exigir(p, "anuncios", "publicar anúncios")
    SEC.BASE.atualizar()
    membros = _validas()
    escolha = {str(k)[:60]: str(v) for k, v in (c.get("nomes") or {}).items() if v in membros} if isinstance(c.get("nomes"), dict) else {}
    tx = lambda v, n: " ".join(str(v or "").split())[:n]  # noqa: E731
    por_mes: dict[str, dict] = {}
    for s in (c.get("semanas") or [])[:20]:
        try:
            ini = date.fromisoformat(str(s.get("inicio")))
        except ValueError:
            raise HTTPException(422, "Semana inválida.")
        data = (ini + timedelta(days=_dias()[0])).isoformat()
        itens = []
        for it in (s.get("itens") or [])[:30]:
            nomes = [tx(n, 60) for n in (it.get("nomes") or [])[:2]]
            ids = [escolha.get(AP.norma(n), "") for n in nomes] + [""]
            titulo = tx(it.get("titulo"), 160)
            itens.append({"id": "ap-" + re.sub(r"[^a-z0-9-]", "", str(it.get("id")))[:30], "parte_id": _parte_id(titulo), "parte": titulo, "grupo": "reuniao",
                          "origem": "apostila", "secao": it.get("secao") if it.get("secao") in SECOES_AP else "vida",
                          "num": SEC._int(it.get("num") or 0, 0, 99), "min": SEC._int(it.get("min") or 0, 0, 180),
                          "titular": ids[0], "titular_txt": (nomes or [""])[0],
                          "ajudante": ids[1] if len(nomes) > 1 else None, "ajudante_txt": nomes[1] if len(nomes) > 1 else ""})
        if itens:
            por_mes.setdefault(data[:7], {})[data] = {"itens": itens, "programa": {
                "inicio": ini.isoformat(), "periodo": tx(s.get("periodo"), 60), "leitura": tx(s.get("leitura"), 60),
                "canticos": [tx(x, 5) for x in (list(s.get("canticos") or []) + ["", "", ""])[:3]]}}
    if not por_mes:
        raise HTTPException(422, "Nenhuma semana para importar.")
    quem, meio_fim = u.get("nome") or u.get("login") or "", _dias()
    for ch, novos in sorted(por_mes.items()):
        d = mes_doc(ch)
        if d:      # mês já montado: troca só as partes da reunião dessas datas; apoio e fim de semana ficam como estão
            d = {**d, "reunioes": [dict(r) for r in d.get("reunioes") or []]}
            for data, n in novos.items():
                r = next((r for r in d["reunioes"] if r["data"] == data), None)
                if r is None:
                    r = {"data": data, "tipo": "meio", "itens": []}
                    d["reunioes"].append(r)
                r.update(itens=n["itens"] + [it for it in r["itens"] if it.get("grupo") == "apoio"], programa=n["programa"])
            d["reunioes"].sort(key=lambda r: r["data"])
        else:
            ant = [x for x in (mes_doc(somar_mes(ch, -i)) for i in range(1, MESES_HISTORICO + 1)) if x]
            d = gerar(ch, _membros_no_quadro(), config(), meio_fim[0], meio_fim[1], ant, fixos=novos)
            d.update(avisos=meio_fim[2] + d["avisos"], gerado_em=SEC._agora(), gerado_por=quem, editado=False)
        d["avisos"] = [a for a in d.get("avisos") or [] if not a.startswith("No mesmo dia")] + _choques(d, membros)
        d.update(apostila_em=SEC._agora(), apostila_por=quem)
        salvar_mes(ch, d)
    cfg = config()
    novo = {"nomes_pdf": dict(list({**(cfg.get("nomes_pdf") or {}), **{k: v for k, v in escolha.items() if k}}.items())[-600:])}
    if publicar:
        novo["programa"] = {"publicado": True, "em": SEC._agora()}
    salvar_config(novo)
    _limpar_anuncios()
    return {"ok": True, "meses": sorted(por_mes), "semanas": sum(len(x) for x in por_mes.values()), "publicado": bool((config().get("programa") or {}).get("publicado"))}


@router.put("/partes/apostila/publicar")
async def apostila_publicar(request: Request):
    """Liga ou desliga a programação nos Anúncios (não apaga nada)."""
    _, p = SEC._contexto(request)
    SEC._exigir(p, "anuncios", "publicar anúncios")
    liga = bool((await request.json()).get("publicado"))
    salvar_config({"programa": {"publicado": liga, "em": SEC._agora()}})
    _limpar_anuncios()
    return {"ok": True, "publicado": liga}


SECOES_AP = ("abertura", "tesouros", "ministerio", "vida", "final")


def _choques(d: dict, membros: dict) -> list[str]:
    """Quem tem parte na reunião e apoio no mesmo dia."""
    out = []
    for r in d.get("reunioes") or []:
        if not r.get("programa"):
            continue
        com_parte = {it.get(k) for it in r["itens"] if it.get("origem") == "apostila" for k in ("titular", "ajudante")} - {None, ""}
        for it in r["itens"]:
            if it.get("grupo") == "apoio" and it.get("titular") in com_parte:
                out.append(f"No mesmo dia ({r['data'][8:]}/{r['data'][5:7]}): {(membros.get(it['titular']) or {}).get('nome_oficial') or it['titular']} tem parte na reunião e {it['parte']}.")
    return out


def _semanas_publicaveis(hoje: date | None = None) -> list[dict]:
    """Semanas da apostila que ainda não passaram, prontas para o app público (só nomes curtos, sem id de ninguém)."""
    hoje = hoje or datetime.now(R.FUSO).date()
    membros = _todas()
    nome = lambda it, k: _curto(it.get(k + "_txt")) or (_curto((membros.get(it[k]) or {}).get("nome_oficial") or it[k]) if it.get(k) else "")  # noqa: E731
    out = []
    for i in range(-1, 3):
        for r in (mes_doc(somar_mes(hoje.strftime("%Y-%m"), i)) or {}).get("reunioes") or []:
            pg = r.get("programa")
            if not pg or date.fromisoformat(pg["inicio"]) + timedelta(days=6) < hoje:
                continue
            out.append({**pg, "data": r["data"], "itens": [
                {"secao": it["secao"], "num": it["num"], "titulo": it["parte"], "min": it["min"], "nomes": [n for n in (nome(it, "titular"), nome(it, "ajudante")) if n]}
                for it in r["itens"] if it.get("origem") == "apostila"]})
    return sorted(out, key=lambda s: s["inicio"])


def programa_publico() -> dict | None:
    """O 'anúncio' da programação (None se não está publicada ou se já passou tudo)."""
    pg = config().get("programa") or {}
    if not pg.get("publicado"):
        return None
    if SEC.BASE.membros is None:
        SEC.BASE.atualizar()
    semanas = _semanas_publicaveis()
    return {"id": "programa", "tipo": "programa", "titulo": "Programação da reunião", "data": pg.get("em") or "", "semanas": semanas} if semanas else None


def ligar(app):
    import secretaria_designacoes
    app.include_router(secretaria_designacoes.router)
    app.include_router(router)
