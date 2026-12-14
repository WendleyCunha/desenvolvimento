"""
hub/portal_terceiros.py — PORTAL DOS TERCEIROS (/terceiros/)
─────────────────────────────────────────────────────────────────────────────
Um portal só para TODO terceiro (transportadora, prestador, fornecedor/fábrica) responder DENTRO da
plataforma. Sem e-mail e sem ligação: o que ele responde fica medido (prazo, quem respondeu, quanto
demorou) e vira NOTA INTERNA no histórico do cliente (pedido do ERP → chamados do CX → ADM).

  ACESSO   criado no ADM › Terceiros › Portal: um login POR PESSOA (para saber quem respondeu),
           senha inicial = TERCEIROS_SENHA_INICIAL (padrão Parceiro@2026), troca obrigatória no 1º acesso.
           Cookie próprio (hub_terceiro) — não abre nada do hub.
  DEMANDAS o terceiro vê só as demandas DELE liberadas no portal (canal "portal" no ADM): dá CIENTE,
           RESPONDE (no posicionamento, parada por parada) e conversa com a empresa. Só a empresa conclui.
  TRANSPORTADORA (cadastro tipo "transportadora"; os veículos dizem de quem são):
           vê as cargas dos veículos dela e TROCA O CAMINHÃO de uma carga: a placa antiga deixa de ver as
           entregas e a placa nova assume as pendentes. Fica no histórico da carga e dos pedidos — quem
           executou cada entrega é quem recebe por ela (a placa fica gravada em cada baixa do app).

Firestore: adm_portal/usuarios  { usuarios: { login: {nome, terceiro_id, hash, versao, trocar, ativo, …} } }
"""
from __future__ import annotations

import os
import re
import threading
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

import acesso
import banco
import erp as E

router = APIRouter()
PASTA = Path(__file__).resolve().parent / "static" / "terceiros"
COOKIE = "hub_terceiro"
SENHA_INICIAL = os.environ.get("TERCEIROS_SENHA_INICIAL") or "Parceiro@2026"
DURACAO_DIAS = 14
COL, DOC = "adm_portal", "usuarios"
_falhas: dict = {}


def _ck() -> str:
    return COOKIE if banco.empresa_atual() == banco.PRINCIPAL else f"{COOKIE}_{banco.empresa_atual()}"


def agora() -> str:
    return E.agora()


def norm_login(t) -> str:
    return re.sub(r"[^a-z0-9._-]", "", str(t or "").strip().lower())[:40]


def link_portal() -> str:
    base = os.environ.get("HUB_URL_PUBLICA", "").rstrip("/")
    return f"{base}{banco.prefixo_publico()}/terceiros/"


# ══════════════════════════════════════════════════════════════════════════════
# USUÁRIOS DO PORTAL (um por pessoa do terceiro)
# ══════════════════════════════════════════════════════════════════════════════
class _Usuarios:
    def __init__(self):
        self.d: dict | None = None
        self.trava = threading.RLock()

    def dados(self) -> dict:
        with self.trava:
            if self.d is None:
                snap = banco.db().collection(COL).document(DOC).get(timeout=banco.TIMEOUT)
                d = (snap.to_dict() if snap.exists else None) or {}
                self.d = {"usuarios": d.get("usuarios") or {}}
            return self.d

    def salvar(self):
        with self.trava:
            banco.db().collection(COL).document(DOC).set(self.dados(), timeout=banco.TIMEOUT)


USR = banco.por_empresa(_Usuarios)


def _pub(login: str, u: dict) -> dict:
    return {"login": login, "nome": u.get("nome") or login, "ativo": u.get("ativo", True), "senha": "inicial" if u.get("trocar", True) else "trocada",
            "criado_em": u.get("criado_em") or "", "ultimo_acesso": u.get("ultimo_acesso") or ""}


def usuarios_do_terceiro(tid: str) -> list[dict]:
    us = USR.dados()["usuarios"]
    return sorted((_pub(k, v) for k, v in us.items() if v.get("terceiro_id") == tid), key=lambda x: (not x["ativo"], x["login"]))


def _terceiro(tid: str) -> dict:
    import adm
    t = E.ST.dados["parceiros"].get(tid or "")
    if not t or t.get("tipo") not in adm.TIPOS_TERCEIRO:
        raise HTTPException(404, "Terceiro não encontrado.")
    return t


def criar_usuario(tid: str, login: str, nome: str, por: dict) -> dict:
    _terceiro(tid)
    lg = norm_login(login)
    if len(lg) < 3:
        raise HTTPException(400, "Login com pelo menos 3 letras/números (pode usar . _ -), ex.: joao.kyodai")
    with USR.trava:
        us = USR.dados()["usuarios"]
        if lg in us:
            raise HTTPException(409, f"O login {lg} já existe.")
        us[lg] = {"nome": " ".join(str(nome or "").split())[:80] or lg, "terceiro_id": tid, "hash": "", "versao": 1, "trocar": True, "ativo": True,
                  "criado_em": agora(), "criado_por": por.get("login", "")}
        USR.salvar()
        return _pub(lg, us[lg])


def alterar_usuario(tid: str, login: str, c: dict, por: dict):
    with USR.trava:
        us = USR.dados()["usuarios"]
        u = us.get(norm_login(login))
        if not u or u.get("terceiro_id") != tid:
            raise HTTPException(404, "Acesso não encontrado.")
        if "nome" in c:
            u["nome"] = " ".join(str(c["nome"] or "").split())[:80] or login
        if "ativo" in c:
            u["ativo"] = bool(c["ativo"])
            u["versao"] = int(u.get("versao") or 1) + 1   # desativar derruba a sessão aberta
        if c.get("resetar"):
            u.update(hash="", trocar=True, versao=int(u.get("versao") or 1) + 1)
        u["alterado_em"], u["alterado_por"] = agora(), por.get("login", "")
        USR.salvar()


# ══════════════════════════════════════════════════════════════════════════════
# SESSÃO
# ══════════════════════════════════════════════════════════════════════════════
def _cookie(resp, login: str, versao: int, request: Request):
    resp.set_cookie(_ck(), acesso.gerar_token(f"ter:{login}", versao, DURACAO_DIAS), max_age=DURACAO_DIAS * 86400, httponly=True,
                    samesite="lax", secure=acesso._https(request), path="/")


def _token(request: Request) -> tuple[str, dict]:
    d = acesso.ler_token(request.cookies.get(_ck()))
    if not d or not str(d.get("u", "")).startswith("ter:"):
        raise HTTPException(401, "Entre com o seu login e senha.")
    return d["u"][4:], d


def _sessao(request: Request, trocar_ok: bool = False) -> dict:
    lg, tk = _token(request)
    E.ST.carregar()
    u = USR.dados()["usuarios"].get(lg)
    if not u or int(u.get("versao") or 0) != int(tk.get("v", -1)):
        raise HTTPException(401, "Sua sessão terminou. Entre de novo.")
    if not u.get("ativo", True):
        raise HTTPException(401, "Este acesso foi desativado.")
    t = E.ST.dados["parceiros"].get(u.get("terceiro_id") or "") or {}
    if not t or t.get("ativo", True) is False:
        raise HTTPException(401, "Este acesso foi desativado.")
    if u.get("trocar", True) and not trocar_ok:
        raise HTTPException(403, "Troque a senha inicial antes de continuar.")
    return {"login": f"terceiro:{lg}", "usuario": lg, "nome": u.get("nome") or lg, "terceiro_id": u["terceiro_id"],
            "terceiro_nome": t.get("nome") or "", "tipo": t.get("tipo") or ""}


@router.get("/terceiros", include_in_schema=False)
def _barra():
    return RedirectResponse(banco.prefixo_publico() + "/terceiros/", status_code=307)


@router.get("/terceiros/", include_in_schema=False)
def pagina():
    return FileResponse(PASTA / "index.html", media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@router.post("/api/terceiros/login")
async def login(request: Request):
    c = await request.json()
    lg, senha = norm_login(c.get("login")), str(c.get("senha") or "")
    if not banco.configurado():
        raise HTTPException(503, "Banco não configurado.")
    E.ST.carregar()
    f = _falhas.get(lg) or {"n": 0, "ate": 0}
    if f["ate"] > time.time():
        raise HTTPException(429, "Muitas tentativas erradas. Espere 5 minutos.")
    with USR.trava:
        u = USR.dados()["usuarios"].get(lg)
        t = E.ST.dados["parceiros"].get((u or {}).get("terceiro_id") or "") or {}
        ok = bool(u) and u.get("ativo", True) and t.get("ativo", True) is not False and (
            acesso.conferir_senha(senha, u["hash"]) if u.get("hash") else senha == SENHA_INICIAL)
        if not ok:
            f["n"] += 1
            if f["n"] >= 5:
                f.update(n=0, ate=time.time() + 300)
            _falhas[lg] = f
            raise HTTPException(401, "Login ou senha não conferem.")
        _falhas.pop(lg, None)
        u["ultimo_acesso"] = agora()
        USR.salvar()
    resp = JSONResponse({"ok": True, "trocar_senha": bool(u.get("trocar", True))})
    _cookie(resp, lg, int(u.get("versao") or 1), request)
    return resp


@router.post("/api/terceiros/senha")
async def trocar_senha(request: Request):
    lg, tk = _token(request)
    c = await request.json()
    nova, rep = str(c.get("nova") or ""), str(c.get("repetir") or "")
    if nova != rep:
        raise HTTPException(400, "As duas senhas não são iguais.")
    if len(nova) < 8 or nova != nova.strip():
        raise HTTPException(400, "A senha precisa ter pelo menos 8 caracteres, sem espaço no começo ou no fim.")
    if nova == SENHA_INICIAL:
        raise HTTPException(400, "Use uma senha diferente da inicial.")
    with USR.trava:
        u = USR.dados()["usuarios"].get(lg)
        if not u or int(u.get("versao") or 0) != int(tk.get("v", -1)):
            raise HTTPException(401, "Sua sessão terminou. Entre de novo.")
        u.update(hash=acesso.hash_senha(nova), versao=int(u.get("versao") or 1) + 1, trocar=False, senha_em=agora())
        USR.salvar()
    resp = JSONResponse({"ok": True})
    _cookie(resp, lg, u["versao"], request)
    return resp


@router.get("/api/terceiros/me")
def me(request: Request):
    try:
        s = _sessao(request)
    except HTTPException as ex:
        if ex.status_code == 403:
            return {"logado": True, "trocar_senha": True}
        return {"logado": False}
    return {"logado": True, "trocar_senha": False, "nome": s["nome"], "usuario": s["usuario"], "empresa": s["terceiro_nome"],
            "transportadora": s["tipo"] == "transportadora"}


@router.post("/api/terceiros/sair")
def sair():
    r = JSONResponse({"ok": True})
    r.delete_cookie(_ck(), path="/")
    return r


# ══════════════════════════════════════════════════════════════════════════════
# DEMANDAS DO TERCEIRO
# ══════════════════════════════════════════════════════════════════════════════
def _adm():
    import adm
    adm.ST.carregar()
    return adm


def _visivel(d: dict, s: dict) -> bool:
    return d.get("terceiro_id") == s["terceiro_id"] and d.get("canal") == "portal" and d.get("status") != "aberta"


def _item_pub(it: dict) -> dict:
    ped = E.ST.dados["pedidos"].get(it.get("pid") or "") or {}
    end = ped.get("endereco") or {}
    car = E.ST.dados["cargas"].get(it.get("carga_id") or "") or {}
    import wrouter as W
    return {"pid": it.get("pid"), "numero": it.get("numero") or ped.get("numero"), "cliente": it.get("cliente_nome") or ped.get("cliente_nome") or "",
            "bairro": end.get("bairro") or "", "cidade": end.get("cidade") or "", "carga": it.get("carga_numero") or car.get("numero"),
            "placa": (W.placa_da_carga(car) if car else "") or it.get("placa") or "", "situacao": W._desfecho_de(car, it["pid"]) if car and it.get("pid") else "",
            "respostas": it.get("respostas") or []}


def _dem_pub(did: str, d: dict, completo: bool = False) -> dict:
    adm = _adm()
    t = adm.tipo_de(d.get("tipo"))
    r = {"id": did, "codigo": f"DEM-{d.get('numero')}", "tipo": t.get("nome"), "titulo": d.get("titulo") or t.get("nome"), "status": d.get("status"),
         "status_rot": {"aguardando": "Aguardando sua resposta", "respondida": "Respondida", "concluida": "Concluída", "cancelada": "Cancelada"}.get(d.get("status"), d.get("status")),
         "resultado": d.get("resultado") or "", "prazo": d.get("prazo") or "", "prazo_hora": d.get("prazo_hora") or "", "situacao": adm.situacao_prazo(d),
         "cliente": d.get("cliente_nome") or "", "pedido": d.get("pedido_numero"), "escopo": d.get("escopo") or "", "n_itens": len(d.get("itens") or []),
         "itens_respondidos": sum(1 for i in d.get("itens") or [] if i.get("respostas")), "enviada_em": d.get("enviada_em") or "",
         "ciente_em": d.get("ciente_em") or "", "ciente_por": d.get("ciente_por") or "", "respondida_em": d.get("respondida_em") or "",
         "nao_lidas": sum(1 for m in d.get("portal_msgs") or [] if m.get("dir") == "out" and not m.get("lida_terceiro"))}
    if completo:
        r.update(descricao=d.get("descricao") or "", produto=d.get("produto") or "", itens=[_item_pub(i) for i in d.get("itens") or []],
                 conversa=[{k: m.get(k) for k in ("id", "dir", "em", "por", "texto", "pid", "empresa")} for m in d.get("portal_msgs") or []],
                 trocas=[{k: x.get(k) for k in ("em", "de_placa", "para_placa", "por", "motivo")} for x in d.get("trocas_veiculo") or []])
    return r


@router.get("/api/terceiros/demandas")
def demandas(request: Request):
    s = _sessao(request)
    adm = _adm()
    with adm.ST.trava:
        lim = adm._mais_dias(adm.hoje(), -45)
        lst = [_dem_pub(k, v) for k, v in adm.ST.demandas.items() if _visivel(v, s)
               and (v.get("status") in adm.ABERTAS or str(v.get("concluida_em") or v.get("cancelada_em") or v.get("atualizado_em") or "")[:10] >= lim)]
    lst.sort(key=lambda x: (x["status"] not in ("aguardando", "respondida"), x["prazo"] + (x["prazo_hora"] or "99"), x["codigo"]))
    abertas = [x for x in lst if x["status"] in ("aguardando", "respondida")]
    return {"demandas": lst, "kpi": {"abertas": len(abertas), "vencidas": sum(1 for x in abertas if x["situacao"] == "vencida"),
                                     "sem_ciente": sum(1 for x in abertas if not x["ciente_em"] and x["status"] == "aguardando")}}


def _minha(adm, did: str, s: dict) -> dict:
    d = adm.ST.demandas.get(did)
    if not d or not _visivel(d, s):
        raise HTTPException(404, "Solicitação não encontrada.")
    return d


@router.get("/api/terceiros/demandas/{did}")
def demanda(did: str, request: Request):
    s = _sessao(request)
    adm = _adm()
    with adm.ST.trava:
        d = adm._copia(_minha(adm, did, s))
        mud = False
        for m in d.get("portal_msgs") or []:
            if m.get("dir") == "out" and not m.get("lida_terceiro"):
                m["lida_terceiro"] = True
                mud = True
        if mud:
            adm.ST.salvar_demanda(did, d)
        return _dem_pub(did, d, True)


@router.post("/api/terceiros/demandas/{did}/ciente")
def ciente(did: str, request: Request):
    """'Estou ciente e vou executar.' O terceiro não recusa — quem fecha é a empresa."""
    s = _sessao(request)
    adm = _adm()
    with adm.ST.trava:
        d = adm._copia(_minha(adm, did, s))
        if d.get("status") not in ("aguardando", "respondida"):
            raise HTTPException(409, "Esta solicitação já foi encerrada.")
        if d.get("ciente_em"):
            return {"ok": True, "demanda": _dem_pub(did, d, True)}
        d.update(ciente_em=agora(), ciente_por=f"{s['nome']} ({s['terceiro_nome']})")
        adm._hist(d, s, f"CIENTE no portal — {s['nome']} ({s['terceiro_nome']})")
        adm.ST.salvar_demanda(did, d)
    adm._no_ticket(did, d, f"👍 {s['terceiro_nome']} ({s['nome']}) deu CIENTE na DEM-{d['numero']} pelo portal", s)
    return {"ok": True, "demanda": _dem_pub(did, adm.ST.demandas[did], True)}


@router.post("/api/terceiros/demandas/{did}/responder")
async def responder(did: str, request: Request):
    """Resposta do terceiro: uma mensagem geral e/ou uma resposta por parada (posicionamento de cada entrega).
    A 1ª resposta conta para o prazo (ranking). Cada resposta vai como nota interna para o pedido do cliente."""
    s = _sessao(request)
    c = await request.json()
    texto = str(c.get("texto") or "").strip()[:4000]
    adm = _adm()
    itens_txt: list[tuple[dict, str]] = []
    with adm.ST.trava:
        d = adm._copia(_minha(adm, did, s))
        if d.get("status") not in ("aguardando", "respondida"):
            raise HTTPException(409, "Esta solicitação já foi encerrada.")
        por_pid = {str(x.get("pid") or ""): str(x.get("texto") or "").strip()[:1000] for x in c.get("itens") or [] if str(x.get("texto") or "").strip()}
        em = agora()
        for it in d.get("itens") or []:
            tx_ = por_pid.get(it.get("pid") or "")
            if tx_:
                it.setdefault("respostas", []).append({"em": em, "por": s["nome"], "login": s["usuario"], "texto": tx_})
                itens_txt.append((it, tx_))
        if not texto and not itens_txt:
            raise HTTPException(400, "Escreva a resposta (geral ou de alguma entrega).")
        resumo = texto or " · ".join(f"#{it.get('numero')}: {t}" for it, t in itens_txt)
        adm.registrar_resposta(d, s, resumo, "portal", em)
        d["respostas"][-1]["por"] = f"{s['nome']} ({s['terceiro_nome']})"
        if texto:
            d.setdefault("portal_msgs", []).append({"id": adm._id(), "dir": "in", "em": em, "por": s["nome"], "login": s["usuario"],
                                                    "empresa": s["terceiro_nome"], "texto": texto})
        for it, t in itens_txt:
            d.setdefault("portal_msgs", []).append({"id": adm._id(), "dir": "in", "em": em, "por": s["nome"], "login": s["usuario"],
                                                    "empresa": s["terceiro_nome"], "texto": t, "pid": it.get("pid"),
                                                    "ref": f"Pedido #{it.get('numero')} · {it.get('cliente_nome') or ''}"})
        d["portal_msgs"] = d["portal_msgs"][-400:]
        adm.ST.salvar_demanda(did, d)
    quem = f"{s['terceiro_nome']} ({s['nome']})"
    if texto:
        adm._no_ticket(did, d, f"✅ {quem} respondeu a DEM-{d['numero']} pelo portal: {texto[:400]}", s)
    for it, t in itens_txt:   # parada por parada: cada uma vai só para o pedido dela
        adm.no_cliente(d, f"🚚 {quem} · DEM-{d['numero']} · posicionamento do pedido #{it.get('numero')}: {t[:400]}", s, pids=[it["pid"]])
    if itens_txt:
        _na_carga(d, s, itens_txt)
        if d.get("ticket_id"):
            adm._no_ticket(did, d, f"🚚 {quem} posicionou {len(itens_txt)} entrega(s) da DEM-{d['numero']}: "
                           + " · ".join(f"#{it.get('numero')}: {t[:80]}" for it, t in itens_txt)[:500], s, pids=[])
    return {"ok": True, "demanda": _dem_pub(did, adm.ST.demandas[did], True)}


def _na_carga(d: dict, s: dict, itens_txt: list):
    """O posicionamento aparece no histórico da carga (WROUTER › Ao vivo)."""
    import wrouter as W
    por_carga: dict[str, list] = {}
    for it, t in itens_txt:
        if it.get("carga_id"):
            por_carga.setdefault(it["carga_id"], []).append((it, t))
    if not por_carga:
        return
    try:
        with E.ST.trava:
            tx = E.Tx({"login": s["login"], "nome": s["nome"]})
            for cid, lst in por_carga.items():
                car = tx.get("cargas", cid)
                if not car:
                    continue
                for it, t in lst:
                    W._hist(car, {"nome": f"{s['terceiro_nome']} · {s['nome']}"}, f"Posicionamento (DEM-{d.get('numero')})",
                            f"pedido #{it.get('numero')} · {t}")
                car["atualizado_em"] = agora()
                tx.put("cargas", cid, car)
            tx.commit()
    except Exception as ex:  # noqa: BLE001
        print(f"[portal] não registrou na carga: {ex}")


# ══════════════════════════════════════════════════════════════════════════════
# TRANSPORTADORA: cargas dos veículos dela e TROCA DE CAMINHÃO
# ══════════════════════════════════════════════════════════════════════════════
def _transp(s: dict):
    if s["tipo"] != "transportadora":
        raise HTTPException(403, "Só transportadoras veem cargas.")


def veiculos_da(tid: str) -> list[dict]:
    import wrouter as W
    return sorted(({"id": k, "placa": W.norm_placa(v.get("placa")), "nome": v.get("nome") or ""} for k, v in E.ST.dados["parceiros"].items()
                   if v.get("tipo") == "veiculo" and v.get("transportadora_id") == tid and v.get("ativo", True)), key=lambda x: x["placa"])


def _carga_pub(cid: str, car: dict) -> dict:
    import wrouter as W
    r = W.rota(car)
    v = E.ST.dados["parceiros"].get(car.get("veiculo_id") or "") or {}
    paradas = []
    for pid in car.get("pedidos") or []:
        ped = E.ST.dados["pedidos"].get(pid) or {}
        end = ped.get("endereco") or {}
        ev = (r.get("pedidos") or {}).get(pid) or {}
        paradas.append({"pid": pid, "numero": ped.get("numero"), "cliente": ped.get("cliente_nome") or "", "bairro": end.get("bairro") or "",
                        "cidade": end.get("cidade") or "", "situacao": W._desfecho_de(car, pid), "em": ev.get("em") or "", "placa": ev.get("placa") or ""})
    fase = "chegou" if r.get("chegada") else ("rua" if r.get("saida") or car.get("status") == "em_rota" else "aguardando")
    return {"id": cid, "numero": car.get("numero"), "data": car.get("data"), "placa": W.placa_da_carga(car), "veiculo": v.get("nome") or "",
            "fase": fase, "paradas": paradas, "pode_trocar": fase != "chegou" and car.get("status") in ("montando", "em_rota"),
            "trocas": [{k: x.get(k) for k in ("em", "de_placa", "para_placa", "por", "motivo")} for x in car.get("trocas_veiculo") or []]}


def cargas_da_transportadora(tid: str) -> list[tuple[str, dict]]:
    import wrouter as W
    import adm
    ontem = adm._mais_dias(E.hoje(), -1)
    out = []
    for cid, car in E.ST.dados["cargas"].items():
        v = E.ST.dados["parceiros"].get(car.get("veiculo_id") or "") or {}
        if v.get("transportadora_id") != tid or not car.get("pedidos") or car.get("status") == "cancelada":
            continue
        if W.liberada_para_app(car) or W.na_rua(car) or str(car.get("data") or "") >= ontem:
            out.append((cid, car))
    return sorted(out, key=lambda x: (x[1].get("data") or "", x[1].get("numero") or 0), reverse=True)


@router.get("/api/terceiros/cargas")
def cargas(request: Request):
    s = _sessao(request)
    _transp(s)
    with E.ST.trava:
        return {"veiculos": veiculos_da(s["terceiro_id"]), "cargas": [_carga_pub(cid, car) for cid, car in cargas_da_transportadora(s["terceiro_id"])]}


@router.post("/api/terceiros/cargas/{cid}/veiculo")
async def trocar_veiculo(cid: str, request: Request):
    """A placa antiga deixa de ver as entregas; a placa nova assume as PENDENTES. As já feitas continuam com quem fez."""
    s = _sessao(request)
    _transp(s)
    c = await request.json()
    motivo = str(c.get("motivo") or "").strip()[:300]
    if not motivo:
        raise HTTPException(400, "Diga o motivo da troca (ex.: caminhão quebrou, troca de motorista).")
    import wrouter as W
    with E.ST.trava:
        car0 = E.ST.dados["cargas"].get(cid)
        v0 = E.ST.dados["parceiros"].get((car0 or {}).get("veiculo_id") or "") or {}
        if not car0 or v0.get("transportadora_id") != s["terceiro_id"]:
            raise HTTPException(404, "Carga não encontrada.")
        if W.rota(car0).get("chegada") or car0.get("status") not in ("montando", "em_rota"):
            raise HTTPException(409, "Esta carga já foi encerrada — não dá mais para trocar o caminhão.")
        vid = str(c.get("veiculo_id") or "")
        if vid:
            nv = E.ST.dados["parceiros"].get(vid) or {}
            if nv.get("tipo") != "veiculo" or nv.get("transportadora_id") != s["terceiro_id"] or not nv.get("ativo", True):
                raise HTTPException(400, "Escolha um caminhão da sua frota.")
        else:
            pla = W.norm_placa(c.get("placa"))
            if len(pla) < 5:
                raise HTTPException(400, "Informe a placa do caminhão novo.")
            exist = next((k for k, v in E.ST.dados["parceiros"].items() if v.get("tipo") == "veiculo" and W.norm_placa(v.get("placa")) == pla), None)
            if exist:
                ex = E.ST.dados["parceiros"][exist]
                if ex.get("transportadora_id") != s["terceiro_id"]:
                    raise HTTPException(409, f"A placa {pla} já está cadastrada por outra empresa. Fale com a operação.")
                vid = exist
            else:
                nome = " ".join(str(c.get("nome") or "").split())[:80]
                if not nome:
                    raise HTTPException(400, "Informe o nome do motorista do caminhão novo.")
                vid, _ = E.gravar_parceiro({"login": s["login"]}, None, {"tipo": "veiculo", "nome": nome, "placa": pla, "transportadora_id": s["terceiro_id"],
                                                                          "telefone": str(c.get("telefone") or "")[:30], "obs": f"Cadastrado pela {s['terceiro_nome']} no portal"}, True)
        if vid == car0.get("veiculo_id"):
            raise HTTPException(400, "Este já é o caminhão da carga.")
        nv = E.ST.dados["parceiros"][vid]
        tx = E.Tx({"login": s["login"], "nome": s["nome"]})
        car = tx.get("cargas", cid)
        feitas = [p for p in car.get("pedidos") or [] if W._desfecho_de(car, p)]
        pend = [p for p in car.get("pedidos") or [] if p not in feitas]
        de_pl, para_pl = W.placa_da_carga(car), W.norm_placa(nv.get("placa"))
        troca = {"em": agora(), "por": f"{s['nome']} ({s['terceiro_nome']})", "login": s["usuario"], "transportadora_id": s["terceiro_id"],
                 "de_veiculo_id": car.get("veiculo_id") or "", "de_placa": de_pl, "de_nome": v0.get("nome") or "",
                 "de_motorista_id": car.get("motorista_id") or "", "para_veiculo_id": vid, "para_placa": para_pl, "para_nome": nv.get("nome") or "",
                 "motivo": motivo, "assumidas": pend, "ja_feitas": feitas}
        car.setdefault("trocas_veiculo", []).append(troca)
        car["veiculo_id"] = vid
        if car.get("motorista_id"):
            car["motorista_id"] = ""   # cadastro único: quem dirige é o nome do veículo novo
        W._hist(car, {"nome": troca["por"]}, "Troca de caminhão (transportadora)",
                f"{de_pl} → {para_pl} · assume {len(pend)} entrega(s) pendente(s), {len(feitas)} já feita(s) ficam com {de_pl} · {motivo}")
        car["atualizado_em"] = agora()
        tx.put("cargas", cid, car)
        for pid in pend:
            ped = tx.get("pedidos", pid)
            if ped:
                ped.setdefault("historico", []).append({"em": agora(), "por": s["login"], "interno": True,
                                                        "evento": f"🚚 Entrega assumida pela placa {para_pl} ({nv.get('nome') or ''}) — antes {de_pl}. "
                                                                  f"Troca feita por {troca['por']} no portal: {motivo}"[:600]})
                tx.put("pedidos", pid, ped)
        tx.commit()
    _troca_nas_demandas(cid, troca, s)
    with E.ST.trava:
        return {"ok": True, "carga": _carga_pub(cid, E.ST.dados["cargas"][cid]), "veiculos": veiculos_da(s["terceiro_id"])}


def _troca_nas_demandas(cid: str, troca: dict, s: dict):
    """Posicionamentos abertos dessa carga também guardam a troca (o ADM vê de ponta a ponta)."""
    try:
        adm = _adm()
        with adm.ST.trava:
            for did, d0 in list(adm.ST.demandas.items()):
                if d0.get("status") not in adm.ABERTAS or not any(i.get("carga_id") == cid for i in d0.get("itens") or []):
                    continue
                d = adm._copia(d0)
                d.setdefault("trocas_veiculo", []).append({k: troca[k] for k in ("em", "por", "de_placa", "para_placa", "motivo")} | {"carga_id": cid})
                adm._hist(d, s, f"Troca de caminhão na carga: {troca['de_placa']} → {troca['para_placa']} ({troca['motivo']})")
                adm.ST.salvar_demanda(did, d)
    except Exception as ex:  # noqa: BLE001
        print(f"[portal] troca nas demandas: {ex}")
