"""
hub/lila_cliente.py — Lila Closet · ÁREA DA CLIENTE (fase 2) + CONVERSAS do atelier.

Tudo da Lila, separado do resto do hub (cookie, rotas e coleções próprias):

  Cliente (no app /lila/, aba "Minha área"):
    • entra com WhatsApp + CÓDIGO de 6 letras (o atelier manda pelo WhatsApp; quem
      pede pelo link da bio já recebe o código e entra sozinha na hora);
    • vê os pedidos dela (etapa, provas, entrega, valor, pago, saldo) e conversa
      com o atelier (texto e foto).
  Atelier (Lila › Instagram › Conversas): uma caixa só com Instagram Direct, app e
    pedidos da bio; responde pelo app ou pelo Instagram.

Contato = um documento de lila_prospects (é a "ficha" da conversa). Mensagens:
  {de: cliente|lila, canal: app|instagram, texto, fotos_ids, em, auto?}
Sessão: cookie "lila_cli" (HMAC com HUB_SEGREDO e etiqueta própria — não vale
como login do hub nem do app do cliente KingStar).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import random
import re
import threading
import time
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

import acesso
import atelier
import atelier_regras as R
import banco
import lila_ajustes as AJ
import lila_vitrine as V

router = APIRouter()
COOKIE, ETIQUETA, DIAS = "lila_cli", "lila-cliente-v1|", 60
LETRAS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _agora() -> str:
    return datetime.now(timezone.utc).isoformat()


def digitos(t) -> str:
    d = re.sub(r"\D", "", str(t or ""))
    return d[2:] if d.startswith("55") and len(d) > 11 else d


# ── sessão ──
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _assinar(corpo: str) -> str:
    return hmac.new((acesso.SEGREDO or "dev").encode(), (ETIQUETA + corpo).encode(), hashlib.sha256).hexdigest()


def gerar_token(pid: str, codigo: str) -> str:
    corpo = _b64(json.dumps({"p": pid, "k": codigo, "e": int(time.time() + DIAS * 86400)}).encode())
    return corpo + "." + _assinar(corpo)


def ler_token(tk: str | None) -> dict | None:
    if not tk or "." not in tk:
        return None
    corpo, ass = tk.rsplit(".", 1)
    if not hmac.compare_digest(_assinar(corpo), ass):
        return None
    try:
        d = json.loads(base64.urlsafe_b64decode(corpo + "=" * (-len(corpo) % 4)))
    except Exception:
        return None
    return d if d.get("e", 0) > time.time() else None


def _https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "") == "https"


def abrir_sessao(resp, request: Request, pid: str, codigo: str):
    resp.set_cookie(COOKIE, gerar_token(pid, codigo), httponly=True, samesite="lax", secure=_https(request),
                    max_age=DIAS * 86400, path="/")


def _contato(request: Request) -> dict:
    if not AJ.cfg()["app"]["ativo"]:
        raise HTTPException(403, "A área da cliente está desligada no momento. Fale com o atelier pelo WhatsApp.")
    d = ler_token(request.cookies.get(COOKIE))
    if not d:
        raise HTTPException(401, "Entre com seu WhatsApp e o código.")
    V._base_pronta()
    p = atelier.BASE.get("prospects", str(d["p"]))
    if not p or str(p.get("codigo") or "") != d.get("k"):     # código trocado pelo atelier → sessão cai
        raise HTTPException(401, "Seu acesso mudou. Entre de novo com o código novo.")
    return p


# ── código da cliente ──
def novo_codigo() -> str:
    usados = {str(p.get("codigo") or "") for p in atelier.BASE.lista("prospects")}
    while True:
        c = "".join(random.SystemRandom().choice(LETRAS) for _ in range(6))
        if c not in usados:
            return c


def garantir_codigo(pid: str) -> str:
    p = atelier.BASE.get("prospects", pid) or {}
    if p.get("codigo"):
        return p["codigo"]
    c = novo_codigo()
    atelier.BASE.upd("prospects", pid, {"codigo": c})
    return c


# ── pedidos da cliente (só o que é dela; nada de custo ou anotação interna) ──
ETAPA_CLIENTE = {1: "Em confecção 🪡", 2: "Pronto para a prova 👗", 3: "Ajustes finais · quase pronto 🎁", 4: "Entregue ✅"}


def pedidos_do_contato(p: dict) -> list[dict]:
    c = AJ.cfg()
    ids = set(map(str, p.get("pedidos") or [])) | ({str(p["pedido_id"])} if p.get("pedido_id") else set())
    tel = digitos(p.get("telefone"))
    nomes = set()
    if len(tel) >= 10:
        nomes = {str(c.get("nome") or "").strip().lower() for c in atelier.BASE.lista("clientes") if digitos(c.get("telefone")) == tel}
    if p.get("cliente_id"):
        cli = atelier.BASE.get("clientes", str(p["cliente_id"]))
        if cli:
            nomes.add(str(cli.get("nome") or "").strip().lower())
    out = []
    for e in atelier.BASE.lista("encomendas"):
        if R.i(e.get("cancelado")):
            continue
        if str(e["id"]) in ids or (nomes and str(e.get("cliente") or "").strip().lower() in nomes):
            st = AJ.status_cliente(e, c)
            x = {"id": e["id"], "peca": e.get("peca") or "Peça", "etapa": st["passo"], "etapas": st["total"], "etapa_txt": st["texto"],
                 "trilha": st["trilha"], "entregue": st["chave"] == "entregue"}
            if c["app"]["mostrar_datas_prova"]:
                x.update(prova=e.get("data_prova") or "", prova2=e.get("data_prova2") or "")
            if c["app"]["mostrar_data_entrega"]:
                x["entrega"] = e.get("data_entrega") or ""
            if c["app"]["mostrar_valores"]:
                x.update(total=R.f(e.get("valor_total")), pago=R.f(e.get("valor_recebido")) + R.f(e.get("valor_abatido")), saldo=R.saldo_pendente(e))
            if c["acompanhamento"]["ativo"]:
                x["acompanhar"] = AJ.token_acomp(e["id"])
            out.append(x)
    out.sort(key=lambda x: (x["entregue"], str(x.get("entrega") or "9")))
    return out


def _msgs_publicas(p: dict) -> list[dict]:
    """O que a cliente vê: o que ela mandou e o que o atelier mandou pelo app (Instagram fica no Instagram)."""
    out = []
    for m in p.get("mensagens") or []:
        canal = m.get("canal") or "instagram"
        if canal != "app" and not (m.get("de") == "cliente" and canal == "bio"):
            continue
        out.append({"de": m.get("de"), "texto": m.get("texto") or "", "em": m.get("em"),
                    "fotos": [f"/api/lila-cliente/foto/{f}" for f in (m.get("fotos_ids") or [])]})
    return out


# ══════════════════════════════════════════════════════════════════════════════
# CLIENTE
# ══════════════════════════════════════════════════════════════════════════════
_tent: dict[str, list[float]] = {}
_trava = threading.Lock()


def _limitar(request: Request, maximo=8, janela=900):
    ip = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip() or (request.client.host if request.client else "?")
    agora = time.time()
    with _trava:
        l = [t for t in _tent.get(ip, []) if agora - t < janela]
        if len(l) >= maximo:
            raise HTTPException(429, "Muitas tentativas. Aguarde alguns minutos.")
        l.append(agora)
        _tent[ip] = l
        if len(_tent) > 5000:
            _tent.clear()


@router.post("/api/lila-cliente/entrar")
async def entrar(request: Request):
    V._base_pronta()
    c = await request.json()
    tel, cod = digitos(c.get("whatsapp")), re.sub(r"[^A-Z0-9]", "", str(c.get("codigo") or "").upper())
    so_zap = AJ.cfg()["app"]["acesso"] == "whatsapp"
    if not AJ.cfg()["app"]["ativo"]:
        raise HTTPException(403, "A área da cliente está desligada no momento.")
    if len(tel) < 10 or (len(cod) != 6 and not so_zap):
        raise HTTPException(422, "Informe o WhatsApp com DDD e o código de 6 letras.")
    _limitar(request)
    cands = [x for x in atelier.BASE.lista("prospects") if digitos(x.get("telefone")) == tel and x.get("codigo")]
    p = next((x for x in cands if str(x.get("codigo") or "") == cod), None)
    if not p and so_zap and cands:
        p = sorted(cands, key=lambda x: str(x.get("atualizado_em") or ""))[-1]
        cod = p["codigo"]
    if not p:
        raise HTTPException(401, "WhatsApp ou código não conferem. Peça o código ao atelier.")
    resp = JSONResponse({"ok": True, "nome": p.get("nome")})
    abrir_sessao(resp, request, p["id"], cod)
    return resp


def saudacao(c: dict | None = None) -> list[tuple[str, str]]:
    """O que a cliente recebe no instante em que abre a conversa (sem precisar escrever nada)."""
    c = c or AJ.cfg()
    out = []
    if c["bot"]["boas_vindas_ativo"] and c["bot"]["boas_vindas"].strip():
        out.append(("boas_vindas", c["bot"]["boas_vindas"].replace("{nome}", "tudo bem").replace(", tudo bem!", "!")))
    if c["horario"]["ativo"] and not AJ.aberto_agora(c):
        out.append(("fora", c["horario"]["msg_fora"].replace("{horario}", AJ.texto_horario(c))))
    if not out:   # robô desligado: ainda assim a cliente sabe que pode escrever e quando costuma ter resposta
        h = AJ.texto_horario(c) if c["horario"]["ativo"] else ""
        out.append(("boas_vindas", "Oi! 💛 Escreva sua mensagem aqui que a Lila responde" + (f" — atendimento {h}." if h else " assim que puder.")))
    return out


@router.post("/api/lila-cliente/iniciar")
def iniciar(request: Request):
    """Conversa direta, sem celular nem código: abriu a aba Mensagens → já entra e recebe a saudação
    (ou o aviso de fora do horário). Quem já tem sessão só continua."""
    c = AJ.cfg()
    if not c["app"]["ativo"] or not c["app"]["chat"]:
        raise HTTPException(403, "As mensagens pelo app estão desligadas. Fale com o atelier pelo WhatsApp.")
    V._base_pronta()
    d = ler_token(request.cookies.get(COOKIE))
    if d:
        p = atelier.BASE.get("prospects", str(d["p"]))
        if p and str(p.get("codigo") or "") == d.get("k"):
            return {"ok": True, "novo": False}
    _limitar(request, maximo=6, janela=3600)
    agora = _agora()
    msgs = [{"de": "lila", "canal": "app", "texto": t, "em": agora, "auto": tipo} for tipo, t in saudacao(c)]
    cod = novo_codigo()
    pid = atelier.BASE.add("prospects", {"nome": "Visitante do app", "telefone": "", "instagram": "", "origem": "app", "visitante": True,
                                         "etapa": "novo", "lido": True, "codigo": cod, "mensagens": msgs, "criado_em": atelier.agora(),
                                         "_criado_em": atelier._now_iso(), "atualizado_em": agora, "ultima_msg_em": agora})
    resp = JSONResponse({"ok": True, "novo": True})
    abrir_sessao(resp, request, pid, cod)
    return resp


@router.post("/api/lila-cliente/sair")
def sair():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE, path="/")
    return resp


@router.get("/api/lila-cliente/eu")
def eu(request: Request):
    p = _contato(request)
    msgs = _msgs_publicas(p)
    visto = str(p.get("cli_visto_em") or "")
    c = AJ.cfg()
    return {"opcoes": {"chat": c["app"]["chat"], "fotos": c["app"]["fotos_no_chat"], "mostrar_pedidos": c["app"]["mostrar_pedidos"],
                       "push": c["notificacoes"]["push_cliente"], "horario": {"mostrar": c["horario"]["ativo"] and c["horario"]["mostrar_status"],
                                                                              "aberto": AJ.aberto_agora(c), "texto": AJ.texto_horario(c)}},
            "visitante": p.get("nome") == "Visitante do app" and not p.get("telefone"),   # conversa sem login: pedidos pedem o código
            "nome": p.get("nome"), "primeiro_nome": "" if p.get("nome") == "Visitante do app" else str(p.get("nome") or "").split(" ")[0], "codigo": p.get("codigo") if c["app"]["mostrar_codigo"] else "",
            "telefone": p.get("telefone"), "pedido_bio": {"modelo": p.get("modelo_titulo") or "", "desconto_pct": p.get("desconto_pct") or 0,
                                                          "etapa": p.get("etapa") or "novo", "foto": f"/api/lila-cliente/foto/{p['foto_id']}" if p.get("foto_id") else ""},
            "pedidos": pedidos_do_contato(p) if c["app"]["mostrar_pedidos"] else [], "mensagens": msgs,
            "nao_lidas": sum(1 for m in msgs if m["de"] == "lila" and str(m.get("em") or "") > visto)}


@router.post("/api/lila-cliente/visto")
def visto(request: Request):
    p = _contato(request)
    atelier.BASE.upd("prospects", p["id"], {"cli_visto_em": _agora()})
    return {"ok": True}


@router.post("/api/lila-cliente/mensagem")
async def mensagem_cliente(request: Request):
    p = _contato(request)
    AC = AJ.cfg()
    if not AC["app"]["chat"]:
        raise HTTPException(403, "As mensagens pelo app estão desligadas. Fale com o atelier pelo WhatsApp.")
    c = await request.json()
    if c.get("foto") and not AC["app"]["fotos_no_chat"]:
        raise HTTPException(403, "Envio de fotos pelo app está desligado.")
    texto = str(c.get("texto") or "").strip()[:2000]
    req = re.sub(r"[^A-Za-z0-9_-]", "", str(c.get("req") or ""))[:40]
    if not texto and not c.get("foto"):
        raise HTTPException(422, "Escreva a mensagem.")
    if req and any(m.get("req") == req for m in p.get("mensagens") or []):
        return {"ok": True, "repetida": True}                         # reenvio do celular: não duplica
    fotos = []
    if c.get("foto"):
        mime, dados = V._ler_data_uri(str(c["foto"]))
        fotos.append(V.salvar_foto("prospect", mime, dados))
    m = {"de": "cliente", "canal": "app", "texto": texto, "fotos_ids": fotos, "em": _agora(), "req": req}
    lista = list(p.get("mensagens") or []) + [m]
    for tipo, txt in AJ.respostas_robo({**p, "mensagens": lista}, texto, "app"):     # boas-vindas / fora do horário / perguntas frequentes
        lista.append({"de": "lila", "canal": "app", "texto": txt, "em": _agora(), "auto": tipo})
    mud = {"mensagens": lista[-200:], "lido": False, "arquivada": False, "ultima_msg_em": m["em"], "atualizado_em": m["em"], "visitante": False}
    if not p.get("foto_id") and fotos:
        mud["foto_id"] = fotos[0]
    atelier.BASE.upd("prospects", p["id"], mud)
    return {"ok": True}


@router.get("/api/lila-cliente/foto/{fid}")
def foto_cliente(fid: str, request: Request):
    p = _contato(request)
    dela = {p.get("foto_id")} | {f for m in p.get("mensagens") or [] for f in (m.get("fotos_ids") or [])}
    if fid not in dela:
        raise HTTPException(404, "Foto não encontrada.")
    return V._resposta_foto(V._foto(fid), publico=False)


# ══════════════════════════════════════════════════════════════════════════════
# ATELIER (com login — aba Instagram/Prospects)
# ══════════════════════════════════════════════════════════════════════════════
def _ctx(request: Request, texto="conversar com clientes"):
    return atelier._ctx(request, "pedidos", texto)


@router.post("/api/atelier/prospects/{pid}/mensagem")
async def mensagem_atelier(pid: str, request: Request):
    _ctx(request)
    p = atelier.BASE.get("prospects", pid)
    if not p:
        raise HTTPException(404, "Contato não encontrado.")
    c = await request.json()
    canal = "instagram" if c.get("canal") == "instagram" else "app"
    texto = str(c.get("texto") or "").strip()[:1000]
    if not texto and not c.get("foto"):
        raise HTTPException(422, "Escreva a mensagem.")
    fotos = []
    if canal == "instagram":
        if not p.get("ig_id"):
            raise HTTPException(409, "Este contato não veio do Instagram Direct.")
        if not V._env("IG_ACCESS_TOKEN"):
            raise HTTPException(503, "Instagram ainda não ligado (falta IG_ACCESS_TOKEN no Render). Responda pelo app ou WhatsApp.")
        try:
            V.enviar_dm(str(p["ig_id"]), texto)
        except Exception as e:
            raise HTTPException(502, f"O Instagram recusou: {str(e)[:160]}. Só dá para responder até 24 h após a última mensagem dela.")
    else:
        if not p.get("codigo"):
            garantir_codigo(pid)
        if c.get("foto"):
            mime, dados = V._ler_data_uri(str(c["foto"]))
            fotos.append(V.salvar_foto("prospect", mime, dados))
    m = {"de": "lila", "canal": canal, "texto": texto, "fotos_ids": fotos, "em": _agora()}
    p = atelier.BASE.get("prospects", pid) or p
    atelier.BASE.upd("prospects", pid, {"mensagens": (list(p.get("mensagens") or []) + [m])[-200:], "lido": True, "atualizado_em": m["em"],
                                         "etapa": "conversa" if p.get("etapa") in (None, "", "novo") else p.get("etapa")})
    avisados = 0
    if canal == "app" and AJ.cfg()["notificacoes"]["avisar_resposta"]:
        avisados = avisar(pid, "Lila Closet respondeu 💬", texto or "📷 Nova foto", "/lila/#msg", "msg")
    return {"ok": True, "avisados": avisados}


def _convite(request: Request, pid: str) -> dict:
    cod = garantir_codigo(pid)
    p = atelier.BASE.get("prospects", pid) or {}
    link = V.link_bio(request)
    nome = str(p.get("nome") or "").split(" ")[0]
    texto = (f"Oi{', ' + nome if nome and not nome.startswith('Instagram') else ''}! 💛 Aqui é da Lila Closet. Acompanhe seu pedido e fale comigo pelo nosso app:\n"
             f"{link}\nToque em *Minha área* e entre com este WhatsApp e o código *{cod}*.")
    zap = digitos(p.get("telefone"))
    return {"codigo": cod, "link": link, "texto": texto, "whatsapp": f"https://wa.me/55{zap}?text=" + _url(texto) if len(zap) >= 10 else ""}


def _url(t: str) -> str:
    from urllib.parse import quote
    return quote(t)


@router.post("/api/atelier/prospects/{pid}/convite")
def convite(pid: str, request: Request):
    _ctx(request, "convidar para o app")
    if not atelier.BASE.get("prospects", pid):
        raise HTTPException(404, "Contato não encontrado.")
    return _convite(request, pid)


@router.post("/api/atelier/prospects/{pid}/novo-codigo")
def trocar_codigo(pid: str, request: Request):
    _ctx(request, "trocar o código")
    if not atelier.BASE.get("prospects", pid):
        raise HTTPException(404, "Contato não encontrado.")
    atelier.BASE.upd("prospects", pid, {"codigo": novo_codigo()})      # a sessão antiga cai
    return _convite(request, pid)


@router.post("/api/atelier/prospects-convidar-cliente")
async def convidar_cliente(request: Request):
    """Cliente antiga (sem conversa ainda): cria o contato dela já como 'ganho' e devolve o convite."""
    _ctx(request, "convidar para o app")
    c = await request.json()
    cli = atelier.BASE.get("clientes", str(c.get("cliente_id") or ""))
    if not cli:
        raise HTTPException(404, "Cliente não encontrada.")
    tel = digitos(cli.get("telefone"))
    p = next((x for x in atelier.BASE.lista("prospects") if x.get("cliente_id") == cli["id"] or (len(tel) >= 10 and digitos(x.get("telefone")) == tel)), None)
    if p:
        pid = p["id"]
        if not p.get("cliente_id"):
            atelier.BASE.upd("prospects", pid, {"cliente_id": cli["id"]})
    else:
        pid = atelier.BASE.add("prospects", {"nome": cli.get("nome") or "Cliente", "telefone": cli.get("telefone") or "", "cliente_id": cli["id"],
                                             "origem": "app", "etapa": "ganho", "lido": True, "mensagens": [], "obs": "",
                                             "criado_em": atelier.agora(), "_criado_em": atelier._now_iso(), "atualizado_em": _agora()})
    return {"pid": pid, **_convite(request, pid)}


# ══════════════════════════════════════════════════════════════════════════════
# NOTIFICAÇÕES (Web Push grátis — as mesmas chaves VAPID do hub)
# ══════════════════════════════════════════════════════════════════════════════
@router.get("/api/lila-publico/push-chave")
def push_chave():
    if not banco.configurado() or not AJ.cfg()["notificacoes"]["push_cliente"]:
        return {"ligado": False}
    import promocoes
    return {"ligado": True, "publica": promocoes.vapid()["publica"]}


@router.post("/api/lila-cliente/push")
async def push_inscrever(request: Request):
    p = _contato(request)
    d = await request.json()
    sub = d.get("sub")
    if not isinstance(sub, dict) or not str(sub.get("endpoint", "")).startswith("https://") or len(json.dumps(sub)) > 2000:
        raise HTTPException(422, "Inscrição inválida.")
    subs = [x for x in (p.get("push_subs") or []) if x.get("endpoint") != sub["endpoint"]][-4:]
    subs.append({"endpoint": sub["endpoint"], "keys": sub.get("keys") or {}})
    atelier.BASE.upd("prospects", p["id"], {"push_subs": subs})
    return {"ok": True}


def avisar(pid: str, titulo: str, texto: str, url: str = "/lila/", tag: str = "") -> int:
    """Manda a notificação para os celulares da cliente. Nunca derruba quem chamou."""
    try:
        if not AJ.cfg()["notificacoes"]["push_cliente"]:
            return 0
        p = atelier.BASE.get("prospects", pid) or {}
        subs, ok, vivos = p.get("push_subs") or [], 0, []
        if not subs:
            return 0
        import promocoes
        for sub in subs:
            r = promocoes.enviar_push(sub, {"titulo": titulo, "texto": texto[:180], "url": url, "tag": tag or "lila"}, urgente=True)
            ok += r == "ok"
            if r != "expirou":
                vivos.append(sub)
        if len(vivos) != len(subs):
            atelier.BASE.upd("prospects", pid, {"push_subs": vivos})
        return ok
    except Exception:
        return 0


def ao_mudar_etapa(eid: str, antes: dict, depois: dict):
    """Gancho do atelier: o pedido mudou de etapa → avisa a cliente se o status novo estiver marcado para notificar."""
    try:
        c = AJ.cfg()
        if not c["notificacoes"]["avisar_etapa"] or not c["app"]["ativo"]:
            return
        s0, s1 = AJ.status_cliente(antes, c), AJ.status_cliente(depois, c)
        if s0["chave"] == s1["chave"]:
            return
        conf = next((x for x in c["status"] if x["chave"] == s1["chave"]), {})
        if not conf.get("notificar"):
            return
        alvo = str(depois.get("cliente") or "").strip().lower()
        for p in atelier.BASE.lista("prospects"):
            if not p.get("push_subs"):
                continue
            if eid in map(str, (p.get("pedidos") or [])) or str(p.get("pedido_id") or "") == eid or any(x["id"] == eid for x in pedidos_do_contato(p)):
                avisar(p["id"], f"{depois.get('peca') or 'Seu pedido'}: {s1['texto']}", "Toque para ver os detalhes do seu pedido.", "/lila/#area", "etapa-" + eid)
    except Exception:
        pass


atelier.GANCHOS_ETAPA.append(ao_mudar_etapa)
