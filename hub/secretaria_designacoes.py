"""
hub/secretaria_designacoes.py — Secretário › PARTES: vínculos, pessoas sem ficha e CONFIRMAÇÃO das designações (jan/2027)

  • VÍNCULOS: o nome escrito na apostila → a pessoa. Vale para todas as partes com aquele nome e fica lembrado.
  • PESSOA SEM FICHA: faz parte, mas não está na lista de publicadores nem envia relatório. Fica só em Partes
    (partes/config › avulsos); não conta no quadro, na assistência nem nos relatórios.
  • CONFIRMAÇÃO: com o mês LIBERADO, cada um vê no app Relatórios › Designações só as partes dele e responde
    "Confirmo" ou "Não posso". Quem é a pessoa: o passe assinado que o aparelho ganha ao enviar o relatório, ou o
    LINK PESSOAL que o Secretário manda (serve para quem não envia relatório). O Secretário também marca à mão.
  • A resposta vale para aquela pessoa naquela parte: trocou a pessoa, a resposta antiga não vale para a nova.

Banco (econômico): congregacoes/<cong>/partes/respostas-<AAAA-MM> = {r: {chave: {r: sim|nao, em, por, visto, avisado}}}
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import date, datetime

from fastapi import APIRouter, HTTPException, Request

import acesso
import banco
import governanca
import secretaria as SEC
import secretaria_partes as P
import secretaria_regras as R

router = APIRouter()
S = "/api/secretaria/partes"
PUB = "/api/relatorios-publico/designacoes"
MESES_A_FRENTE = 3


def _hoje() -> date:
    return datetime.now(R.FUSO).date()


def _meses(antes: int = 0) -> list[str]:
    atual = _hoje().strftime("%Y-%m")
    return [P.somar_mes(atual, i) for i in range(-antes, MESES_A_FRENTE + 1)]


# ── respostas ─────────────────────────────────────────────────────────────────
def chave(data: str, it: dict, papel: str) -> str:
    """Identifica 'esta pessoa nesta parte neste dia'. No apoio usa a parte (não a vaga): mudar de vaga não perde a resposta."""
    qual = it["id"] if it.get("origem") == "apostila" else it.get("parte_id")
    return hashlib.sha256(f"{data}|{qual}|{papel}|{it.get(papel)}".encode()).hexdigest()[:20]


def respostas(ch: str) -> dict:
    return (P.mes_doc("respostas-" + ch) or {}).get("r") or {}


def _gravar(ch: str, novas: dict[str, dict]):
    with P._trava:
        r = dict(respostas(ch))
        for k, v in novas.items():
            r[k] = {a: b for a, b in {**(r.get(k) or {}), **v}.items() if b is not None}
        P.salvar_mes("respostas-" + ch, {"r": r})


def estado(x: dict | None) -> str:
    x = x or {}
    return x.get("r") or ("visto" if x.get("visto") else "")


def _designacoes(desde: date, so_liberadas: bool = False):
    """(mês, reunião, item, papel) de cada designação com pessoa ligada, de 'desde' em diante."""
    for ch in _meses():
        d = P.mes_doc(ch) or {}
        if so_liberadas and not d.get("liberado"):
            continue
        for r in d.get("reunioes") or []:
            if r["data"] < desde.isoformat():
                continue
            for it in r["itens"]:
                for papel in ("titular", "ajudante"):
                    if it.get(papel):
                        yield ch, r, it, papel


# ── passe: quem está olhando ──────────────────────────────────────────────────
def passe(mid: str) -> str:
    corpo = acesso._b64(json.dumps({"e": banco.empresa_atual(), "m": mid, "t": "desig"}).encode())
    return corpo + "." + acesso._assinar(corpo)


def ler_passe(p: str) -> str | None:
    import relatorios_lembretes as L
    m = L.ler_passe(p)                      # aparelho que já enviou relatório
    if m:
        return m
    try:
        corpo, assin = str(p).rsplit(".", 1)
        if not hmac.compare_digest(acesso._assinar(corpo), assin):
            return None
        d = json.loads(acesso._unb64(corpo))
    except Exception:  # noqa: BLE001
        return None
    if d.get("t") != "desig" or d.get("e") != banco.empresa_atual():
        return None
    return d.get("m") if d.get("m") in P._validas() else None


# ══════════════════════════════════════════════════════════════════════════════
# app Relatórios › Designações (público, só com passe)
# ══════════════════════════════════════════════════════════════════════════════
async def _corpo(request: Request) -> dict:
    if not banco.configurado():
        raise HTTPException(503, "Sistema em manutenção. Tente mais tarde.")
    try:
        d = await request.json()
    except Exception:
        raise HTTPException(400, "Envio inválido.")
    if not isinstance(d, dict):
        raise HTTPException(400, "Envio inválido.")
    if SEC.BASE.membros is None:
        SEC.BASE.atualizar()
    return d


@router.post(PUB)
async def minhas(request: Request):
    """{passes:[…]} → as próximas designações de cada pessoa deste aparelho. Abrir a lista marca como 'visto'."""
    d = await _corpo(request)
    donos: dict[str, int] = {}
    for i, p in enumerate((d.get("passes") or [])[:20] if isinstance(d.get("passes"), list) else []):
        m = ler_passe(p)
        if m and m not in donos:
            donos[m] = i
    todas = P._todas()
    nome = lambda m: (todas.get(m) or {}).get("nome_oficial") or m  # noqa: E731
    pessoas = {m: {"passe": i, "nome": nome(m), "itens": []} for m, i in donos.items()}
    vistos: dict[str, dict] = {}
    if pessoas:
        for ch, r, it, papel in _designacoes(_hoje(), so_liberadas=True):
            if it[papel] not in pessoas:
                continue
            k, outro = chave(r["data"], it, papel), "ajudante" if papel == "titular" else "titular"
            x = respostas(ch).get(k) or {}
            if not x.get("visto") and not x.get("r"):
                vistos.setdefault(ch, {})[k] = {"visto": SEC._agora()}
            pessoas[it[papel]]["itens"].append({
                "id": k, "data": r["data"], "parte": it["parte"], "min": it.get("min") or 0, "papel": papel, "apoio": it.get("grupo") == "apoio",
                "com": P._curto(nome(it[outro])) if it.get(outro) else P._curto(it.get(outro + "_txt")), "resposta": x.get("r") or ""})
        if d.get("abriu"):
            for ch, n in vistos.items():
                _gravar(ch, n)
    return {"pessoas": list(pessoas.values())}


@router.post(PUB + "/responder")
async def responder(request: Request):
    """{passe, id, resposta: sim|nao}"""
    d = await _corpo(request)
    m, resp = ler_passe(d.get("passe") or ""), d.get("resposta")
    if not m:
        raise HTTPException(403, "Este aparelho não está ligado ao seu nome. Peça o link ao secretário.")
    if resp not in ("sim", "nao"):
        raise HTTPException(422, "Resposta inválida.")
    for ch, r, it, papel in _designacoes(_hoje(), so_liberadas=True):
        if it[papel] == m and chave(r["data"], it, papel) == d.get("id"):
            _gravar(ch, {d["id"]: {"r": resp, "em": SEC._agora(), "por": "app"}})
            return {"ok": True, "resposta": resp}
    raise HTTPException(404, "Esta designação mudou. Atualize a lista.")


# ══════════════════════════════════════════════════════════════════════════════
# Secretário › Partes › Confirmações
# ══════════════════════════════════════════════════════════════════════════════
def _quem(u: dict) -> str:
    return u.get("nome") or u.get("login") or ""


@router.put(S + "/{mes}/liberar")
async def liberar(mes: str, request: Request):
    """Mostra (ou esconde) as designações do mês para cada um, no app."""
    u, _ = SEC._contexto(request)
    c = await request.json()
    with P._trava:
        d = P.mes_doc(mes) if R.chave_valida(mes) else None
        if not d:
            raise HTTPException(404, "Mês sem designações.")
        d = {**d, "liberado": bool(c.get("liberado")), "liberado_em": SEC._agora(), "liberado_por": _quem(u)}
        P.salvar_mes(mes, d)
    return SEC._json(P._saida_mes(mes, d))


@router.get(S + "/confirmacoes")
def confirmacoes(request: Request):
    import relatorios_lembretes as L
    SEC._contexto(request)
    todas, no_app = P._todas(), L.resumo().get("por_membro") or {}
    itens = []
    for ch, r, it, papel in _designacoes(_hoje()):
        m = it[papel]
        x = respostas(ch).get(chave(r["data"], it, papel)) or {}
        itens.append({"mes": ch, "data": r["data"], "item_id": it["id"], "papel": papel, "parte": it["parte"], "parte_id": it["parte_id"], "grupo": it["grupo"],
                      "pessoa": m, "nome": (todas.get(m) or {}).get("nome_oficial") or m, "avulso": bool((todas.get(m) or {}).get("avulso")),
                      "avisos": bool((no_app.get(m) or {}).get("aparelhos")), "estado": estado(x), "em": x.get("em") or x.get("visto") or "",
                      "por": x.get("por") or "", "avisado": x.get("avisado") or ""})
    sem = sum(1 for ch in _meses() for r in (P.mes_doc(ch) or {}).get("reunioes") or [] if r["data"] >= _hoje().isoformat()
              for it in r["itens"] for k in ("titular", "ajudante") if not it.get(k) and it.get(k + "_txt"))
    return SEC._json({"itens": itens, "sem_vinculo": sem, "meses": {ch: bool(P.mes_doc(ch).get("liberado")) for ch in _meses() if P.mes_doc(ch)}})


@router.put(S + "/confirmacoes")
async def marcar(request: Request):
    """Marcação à mão (a pessoa confirmou por outro meio): {data, item_id, papel, pessoa, estado: sim|nao|''}."""
    u, _ = SEC._contexto(request)
    c = await request.json()
    novo = c.get("estado")
    if novo not in ("sim", "nao", ""):
        raise HTTPException(422, "Resposta inválida.")
    for ch, r, it, papel in _designacoes(_hoje()):
        if (r["data"], it["id"], papel, it[papel]) == (c.get("data"), c.get("item_id"), c.get("papel"), c.get("pessoa")):
            _gravar(ch, {chave(r["data"], it, papel): {"r": novo or None, "em": SEC._agora() if novo else None, "por": _quem(u) if novo else None}})
            return {"ok": True}
    raise HTTPException(404, "Esta designação mudou. Atualize a tela.")


@router.post(S + "/confirmacoes/avisar")
def avisar(request: Request):
    """Notificação no celular de quem ainda não respondeu (uma por pessoa e aparelho), só dos meses liberados."""
    import promocoes
    import relatorios_lembretes as L
    SEC._contexto(request)
    faltam: dict[str, list] = {}
    for ch, r, it, papel in _designacoes(_hoje(), so_liberadas=True):
        k = chave(r["data"], it, papel)
        if not (respostas(ch).get(k) or {}).get("r"):
            faltam.setdefault(it[papel], []).append((r["data"], it["parte"], ch, k))
    if not faltam:
        return {"ok": True, "avisados": [], "sem_app": []}
    todas, url, chegou = P._todas(), banco.prefixo_publico() + "/relatorios/#designacoes", set()
    for doc in list(L._col().stream(timeout=banco.TIMEOUT)):
        d = doc.to_dict() or {}
        for m in [] if doc.id.startswith("_") else d.get("membros") or []:
            if m not in faltam:
                continue
            l = sorted(faltam[m])
            dt, n = date.fromisoformat(l[0][0]), len(l)
            r = promocoes.enviar_push(d.get("sub") or {}, {
                "titulo": "Você tem uma designação" if n == 1 else f"Você tem {n} designações",
                "texto": f"{((todas.get(m) or {}).get('nome_oficial') or m).split()[0]}, {'' if n == 1 else 'a próxima é '}{l[0][1]}, dia {dt:%d/%m}. Toque para confirmar.",
                "tag": "desig-" + hashlib.sha256(m.encode()).hexdigest()[:10], "url": url})
            if r == "ok":
                chegou.add(m)
            elif r == "expirou":
                L._col().document(doc.id).delete(timeout=banco.TIMEOUT)
                L._esquecer()
                break
    por_mes: dict[str, dict] = {}
    for m in chegou:
        for _, _, ch, k in faltam[m]:
            por_mes.setdefault(ch, {})[k] = {"avisado": SEC._agora()}
    for ch, n in por_mes.items():
        _gravar(ch, n)
    nome = lambda ids: sorted(((todas.get(m) or {}).get("nome_oficial") or m for m in ids), key=R.normalizar)  # noqa: E731
    return SEC._json({"ok": True, "avisados": nome(chegou), "sem_app": nome(set(faltam) - chegou)})


# ══════════════════════════════════════════════════════════════════════════════
# Secretário › Partes › Vincular
# ══════════════════════════════════════════════════════════════════════════════
def _com_nome_escrito():
    """(mês, reunião, item, papel, nome) das partes da apostila que guardam o nome como veio no PDF."""
    for ch in _meses(1):
        for r in (P.mes_doc(ch) or {}).get("reunioes") or []:
            for it in r["itens"]:
                for papel in ("titular", "ajudante"):
                    if it.get("origem") == "apostila" and it.get(papel + "_txt"):
                        yield ch, r, it, papel, it[papel + "_txt"]


@router.get(S + "/vinculos")
def vinculos(request: Request):
    import secretaria_apostila as AP
    SEC._contexto(request)
    return SEC._json(_lista_vinculos(AP))


def _lista_vinculos(AP) -> dict:
    gente, todas, nomes = P._membros_no_quadro(), P._todas(), {}
    for _, r, it, papel, n in _com_nome_escrito():
        x = nomes.setdefault(AP.norma(n), {"chave": AP.norma(n), "nome": n, "onde": [], "ids": set()})
        x["onde"].append({"data": r["data"], "parte": it["parte"]})
        x["ids"].add(it.get(papel) or "")
    out = []
    for k, x in nomes.items():
        ids = x.pop("ids")
        mid = ids.pop() if len(ids) == 1 else ""      # o mesmo nome em pessoas diferentes: volta para conferir
        out.append({**x, "membro_id": mid, "pessoa": (todas.get(mid) or {}).get("nome_oficial") or "" if mid else "",
                    "avulso": bool((todas.get(mid) or {}).get("avulso")), "candidatos": [] if mid else
                    [{"id": c, "nome": gente[c].get("nome_oficial") or c} for c in AP.candidatos(x["nome"], gente)[:4]]})
    return {"nomes": sorted(out, key=lambda x: R.normalizar(x["nome"]))}


def _nova_pessoa(nome, genero) -> str:
    nome = " ".join(str(nome or "").split())[:80]
    if len(nome) < 2:
        raise HTTPException(422, "Escreva o nome da pessoa.")
    if genero not in ("Masculino", "Feminino"):
        raise HTTPException(422, "Escolha irmão ou irmã.")
    n = R.normalizar(nome)
    if any(R.normalizar(m.get("nome_oficial") or i) == n for i, m in P._validas().items()):
        raise HTTPException(409, "Já existe uma pessoa com esse nome. Escolha na lista.")
    i = "av-" + secrets.token_hex(6)
    P.salvar_config({"avulsos": {**(P.config().get("avulsos") or {}), i: {"nome": nome, "genero": genero}}})
    return i


@router.put(S + "/vinculos")
async def vincular(request: Request):
    """{chave, membro_id ('' = desfazer)} ou {chave, novo: {nome, genero}} (pessoa sem ficha de publicador)."""
    import secretaria_apostila as AP
    _, p = SEC._contexto(request)
    c = await request.json()
    k = str(c.get("chave") or "")[:60]
    SEC.BASE.atualizar()
    with P._trava:
        alvos = [a for a in _com_nome_escrito() if AP.norma(a[4]) == k]
        if not k or not alvos:
            raise HTTPException(404, "Este nome não está mais nas partes. Atualize a tela.")
        mid = str(c.get("membro_id") or "")
        governanca.aplicar_campos(p, "secretaria", {"designacoes": alvos[0][2].get(alvos[0][3]) or ""}, {"designacoes": mid or ("novo" if c.get("novo") else "")})
        if isinstance(c.get("novo"), dict):
            mid = _nova_pessoa(c["novo"].get("nome"), c["novo"].get("genero"))
        elif mid and mid not in P._validas():
            raise HTTPException(404, "Pessoa não encontrada.")
        for _, _, it, papel, _ in alvos:
            it[papel] = mid
        for ch in {a[0] for a in alvos}:
            d = P.mes_doc(ch)
            d["avisos"] = [a for a in d.get("avisos") or [] if not a.startswith("No mesmo dia")] + P._choques(d, P._todas())
            P.salvar_mes(ch, d)
        lembrados = {a: b for a, b in (P.config().get("nomes_pdf") or {}).items() if a != k}
        P.salvar_config({"nomes_pdf": {**lembrados, **({k: mid} if mid else {})}})
    P._limpar_anuncios()
    return SEC._json({"ok": True, "partes": len(alvos), **_lista_vinculos(AP)})


# ══════════════════════════════════════════════════════════════════════════════
# Secretário › Partes › Quem faz parte: pessoa sem ficha e link pessoal
# ══════════════════════════════════════════════════════════════════════════════
@router.put(S + "/pessoa")
async def pessoa(request: Request):
    """{id?, nome, genero}: cria (já com o selo FAZ PARTE) ou corrige uma pessoa sem ficha de publicador."""
    _, p = SEC._contexto(request)
    c = await request.json()
    with P._trava:
        av, i = P.config().get("avulsos") or {}, str(c.get("id") or "")
        if not i:
            governanca.aplicar_campos(p, "secretaria", {"faz_parte": False}, {"faz_parte": True})
            i = _nova_pessoa(c.get("nome"), c.get("genero"))
            P.salvar_config({"membros": {**P.config()["membros"], i: {"faz": True, "nao": []}}})
        else:
            nome = " ".join(str(c.get("nome") or "").split())[:80]
            if i not in av or av[i].get("fora"):
                raise HTTPException(404, "Pessoa não encontrada.")
            if len(nome) < 2 or c.get("genero") not in ("Masculino", "Feminino"):
                raise HTTPException(422, "Preencha o nome e escolha irmão ou irmã.")
            P.salvar_config({"avulsos": {**av, i: {"nome": nome, "genero": c["genero"]}}})
    return {"ok": True, "id": i}


@router.delete(S + "/pessoa/{pid}")
def tirar_pessoa(pid: str, request: Request):
    """Sai das próximas designações; o nome continua no que já foi montado (e o link pessoal deixa de valer)."""
    _, p = SEC._contexto(request)
    with P._trava:
        cfg = P.config()
        av = cfg.get("avulsos") or {}
        if pid not in av:
            raise HTTPException(404, "Pessoa não encontrada.")
        governanca.aplicar_campos(p, "secretaria", {"faz_parte": bool((cfg["membros"].get(pid) or {}).get("faz"))}, {"faz_parte": False})
        P.salvar_config({"avulsos": {**av, pid: {**av[pid], "fora": True}}, "membros": {k: v for k, v in cfg["membros"].items() if k != pid},
                         "nomes_pdf": {k: v for k, v in (cfg.get("nomes_pdf") or {}).items() if v != pid}})
    return {"ok": True}


@router.post(S + "/pessoa/link")
async def link(request: Request):
    """Link pessoal: abre no app Relatórios só as designações desta pessoa. O passe vai depois do # (não fica em registro de acesso)."""
    SEC._contexto(request)
    mid = str((await request.json()).get("id") or "")
    if mid not in P._validas():
        raise HTTPException(404, "Pessoa não encontrada.")
    return {"caminho": banco.prefixo_publico() + "/relatorios/#d=" + passe(mid), "nome": P._todas()[mid].get("nome_oficial") or mid}
