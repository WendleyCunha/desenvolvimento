"""
hub/lila_ajustes.py — Lila Closet · AJUSTES do app da cliente, do link da bio e do Instagram.

Tudo liga/desliga e todo texto é editável (Lila › Ajustes › App da cliente & bio).
Guardado em lila_config/app_json (um JSON só) e mesclado com o PADRÃO abaixo — chave nova
que aparecer no código já nasce com o valor padrão, sem quebrar o que estava salvo.

Também aqui: status do pedido para a cliente, horário de funcionamento, robô (boas-vindas,
fora do horário, perguntas frequentes), cupons, link de acompanhamento e notificações push.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request

import acesso
import atelier
import atelier_regras as R
import banco

router = APIRouter()
DIAS_SEMANA = ["seg", "ter", "qua", "qui", "sex", "sab", "dom"]

PADRAO = {
    "bio": {"mostrar_desconto": True, "desconto_pct": 10, "mostrar_precos": True, "mostrar_whatsapp": True,
            "aceitar_foto": True, "pedir_instagram": True, "pedir_data_evento": True, "pedir_mensagem": True,
            "mostrar_banner_app": True, "mostrar_como_funciona": True,
            "como_funciona": "1. Escolha um modelo da grade ou mande a foto do vestido dos seus sonhos.\n2. Eu te chamo no WhatsApp para entender o evento e tirar as medidas.\n3. Combinamos tecido, valor e as datas das provas.\n4. Seu vestido fica pronto sob medida ✂️",
            "texto_confirmacao": "Vou te chamar no WhatsApp para combinar os detalhes."},
    "app": {"ativo": True, "acesso": "codigo", "mostrar_pedidos": True, "mostrar_valores": True, "mostrar_datas_prova": True,
            "mostrar_data_entrega": True, "chat": True, "fotos_no_chat": True, "mostrar_codigo": True},
    "status": [
        {"chave": "efetuado", "texto": "Pedido efetuado ✨", "ativo": True, "notificar": False},
        {"chave": "confeccao", "texto": "Em confecção 🪡", "ativo": True, "notificar": True},
        {"chave": "prova", "texto": "Pronto para a prova 👗", "ativo": True, "notificar": True},
        {"chave": "entrega", "texto": "Envio para entrega 🎁", "ativo": True, "notificar": True},
        {"chave": "entregue", "texto": "Entregue ✅", "ativo": True, "notificar": False},
    ],
    "acompanhamento": {"ativo": True, "mostrar_valores": False, "mostrar_datas": True},
    "cupons": {"ativo": True, "somar_com_bio": False, "lista": []},
    "horario": {"ativo": True, "mostrar_status": True, "responder_fora": True,
                "dias": {"seg": ["09:00", "18:00"], "ter": ["09:00", "18:00"], "qua": ["09:00", "18:00"], "qui": ["09:00", "18:00"],
                         "sex": ["09:00", "18:00"], "sab": ["09:00", "13:00"], "dom": None},
                "msg_fora": "Oi! 💛 Agora estou fora do horário de atendimento ({horario}). Já recebi sua mensagem e respondo assim que voltar."},
    "bot": {"boas_vindas_ativo": True, "boas_vindas": "Oi, {nome}! 💛 Que bom te ver por aqui. Pode mandar sua dúvida ou foto do modelo — eu respondo pessoalmente.",
            "faq_ativo": True,
            "faq": [{"palavras": "preço, valor, quanto custa, orçamento", "resposta": "Os valores dependem do modelo e do tecido. Na grade do app tem o “a partir de” de cada modelo — e pedindo pelo link você tem desconto 💛"},
                    {"palavras": "prazo, demora, quanto tempo", "resposta": "O prazo médio é de 20 a 30 dias, com 1 ou 2 provas. Me conta a data do seu evento que eu confirmo 😉"},
                    {"palavras": "endereço, onde fica, localização", "resposta": "Atendo em Embu das Artes – SP, com hora marcada. Te passo o endereço certinho quando agendarmos a prova."}]},
    "instagram": {"receber_dm": True, "resposta_auto_ativo": True},
    "notificacoes": {"push_cliente": True, "avisar_resposta": True, "avisar_etapa": True},
}

_cache: dict = {}          # por empresa: {eid: (quando, cfg)}
_trava = threading.Lock()


def _mesclar(base, novo):
    if isinstance(base, dict) and isinstance(novo, dict):
        return {k: _mesclar(base[k], novo[k]) if k in novo else copy.deepcopy(base[k]) for k in base}
    if isinstance(base, list) and isinstance(novo, list):
        return novo
    if novo is None and base is None:
        return None
    if isinstance(base, bool):
        return bool(novo)
    if isinstance(base, (int, float)) and not isinstance(base, bool):
        try:
            return type(base)(novo)
        except (TypeError, ValueError):
            return base
    if base is None:
        return novo
    return str(novo) if novo is not None else base


def cfg() -> dict:
    """Configuração atual (cache de 60 s; Ajustes salvando limpa na hora)."""
    eid = banco.empresa_atual()
    with _trava:
        if eid in _cache and time.time() - _cache[eid][0] < 60:
            return _cache[eid][1]
    bruto = (atelier.BASE.cfg or {}).get("app_json") or ""
    try:
        salvo = json.loads(bruto) if bruto else {}
    except ValueError:
        salvo = {}
    c = _mesclar(PADRAO, salvo)
    dias = (salvo.get("horario") or {}).get("dias")
    dias = dias if isinstance(dias, dict) else PADRAO["horario"]["dias"]
    c["horario"]["dias"] = {d: _faixa(dias.get(d)) if d in dias else PADRAO["horario"]["dias"][d] for d in DIAS_SEMANA}
    if not salvo.get("bio", {}).get("desconto_pct") and (atelier.BASE.cfg or {}).get("desconto_bio_pct"):
        try:
            c["bio"]["desconto_pct"] = int(float(atelier.BASE.cfg["desconto_bio_pct"]))
        except ValueError:
            pass
    with _trava:
        _cache[eid] = (time.time(), c)
    return c


def limpar_cache():
    with _trava:
        _cache.pop(banco.empresa_atual(), None)


def _faixa(v):
    if not v or not isinstance(v, (list, tuple)) or len(v) != 2:
        return None
    a, b = str(v[0])[:5], str(v[1])[:5]
    return [a, b] if re.fullmatch(r"\d{2}:\d{2}", a) and re.fullmatch(r"\d{2}:\d{2}", b) and a < b else None


def salvar(novo: dict) -> dict:
    c = _mesclar(PADRAO, novo or {})
    c["horario"]["dias"] = {d: _faixa(((novo.get("horario") or {}).get("dias") or {}).get(d)) for d in DIAS_SEMANA}
    c["bio"]["desconto_pct"] = max(0, min(90, int(c["bio"]["desconto_pct"] or 0)))
    if c["app"]["acesso"] not in ("codigo", "whatsapp"):
        c["app"]["acesso"] = "codigo"
    chaves = [s["chave"] for s in PADRAO["status"]]
    st = {str(s.get("chave")): s for s in (novo.get("status") or []) if isinstance(s, dict)}
    c["status"] = [{"chave": k, "texto": str(st.get(k, {}).get("texto") or d["texto"])[:60], "ativo": bool(st.get(k, d).get("ativo", True)),
                    "notificar": bool(st.get(k, d).get("notificar", False))} for k, d in zip(chaves, PADRAO["status"])]
    if not any(s["ativo"] for s in c["status"]):
        c["status"][0]["ativo"] = True
    cups = []
    for x in ((novo.get("cupons") or {}).get("lista") or [])[:50]:
        cod = re.sub(r"[^A-Z0-9]", "", str(x.get("codigo") or "").upper())[:20]
        if not cod or any(y["codigo"] == cod for y in cups):
            continue
        val = str(x.get("validade") or "")[:10]
        cups.append({"codigo": cod, "pct": max(1, min(90, int(float(x.get("pct") or 0) or 1))), "validade": val if re.fullmatch(r"\d{4}-\d{2}-\d{2}", val) else "",
                     "ativo": bool(x.get("ativo", True)), "max_usos": max(0, int(float(x.get("max_usos") or 0))), "usos": max(0, int(float(x.get("usos") or 0)))})
    c["cupons"]["lista"] = cups
    c["bot"]["faq"] = [{"palavras": str(f.get("palavras") or "")[:200], "resposta": str(f.get("resposta") or "")[:600]}
                       for f in ((novo.get("bot") or {}).get("faq") or [])[:30] if str(f.get("palavras") or "").strip() and str(f.get("resposta") or "").strip()]
    for k, n in (("como_funciona", 1200), ("texto_confirmacao", 300)):
        c["bio"][k] = c["bio"][k][:n]
    c["horario"]["msg_fora"] = c["horario"]["msg_fora"][:600]
    c["bot"]["boas_vindas"] = c["bot"]["boas_vindas"][:600]
    atelier.BASE.cfg_set("app_json", json.dumps(c, ensure_ascii=False))
    atelier.BASE.cfg_set("desconto_bio_pct", str(c["bio"]["desconto_pct"]))     # o que a vitrine e os pedidos antigos leem
    limpar_cache()
    return c


# ══════════════════════════════════════════════════════════════════════════════
# Regras usadas pelo app, pela bio e pelo robô
# ══════════════════════════════════════════════════════════════════════════════
def agora_local() -> datetime:
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Sao_Paulo"))


def texto_horario(c: dict | None = None) -> str:
    c = c or cfg()
    nomes = {"seg": "seg", "ter": "ter", "qua": "qua", "qui": "qui", "sex": "sex", "sab": "sáb", "dom": "dom"}
    grupos, ant = [], None
    for d in DIAS_SEMANA:
        f = c["horario"]["dias"].get(d)
        chave = tuple(f) if f else None
        if grupos and chave == ant:
            grupos[-1][1] = d
        else:
            grupos.append([d, d, chave])
        ant = chave
    partes = [f"{nomes[a]}{'' if a == b else '–' + nomes[b]} {f[0]}–{f[1]}" for a, b, f in grupos if f]
    return ", ".join(partes) or "sem horário definido"


def aberto_agora(c: dict | None = None, quando: datetime | None = None) -> bool:
    c = c or cfg()
    if not c["horario"]["ativo"]:
        return True
    q = quando or agora_local()
    f = c["horario"]["dias"].get(DIAS_SEMANA[q.weekday()])
    return bool(f) and f[0] <= q.strftime("%H:%M") < f[1]


def _sem_acento(t: str) -> str:
    return unicodedata.normalize("NFD", str(t or "").lower()).encode("ascii", "ignore").decode()


def resposta_faq(texto: str, c: dict | None = None) -> str | None:
    c = c or cfg()
    if not c["bot"]["faq_ativo"]:
        return None
    t = _sem_acento(texto)
    for f in c["bot"]["faq"]:
        if any(p and re.search(r"\b" + re.escape(p) + r"\b", t) for p in (_sem_acento(x).strip() for x in f["palavras"].split(","))):
            return f["resposta"]
    return None


def respostas_robo(p: dict, texto: str, canal: str) -> list[str]:
    """O que o robô responde a uma mensagem nova da cliente (app ou Instagram). No máx. 1 de cada por vez."""
    c, out = cfg(), []
    msgs = p.get("mensagens") or []
    nome = str(p.get("nome") or "").split(" ")[0]
    nome = "" if nome.startswith("Instagram") else nome
    ja_bv = any(m.get("auto") == "boas_vindas" and (m.get("canal") or "instagram") == canal for m in msgs)
    if canal == "app" and c["bot"]["boas_vindas_ativo"] and not ja_bv and c["bot"]["boas_vindas"].strip():
        out.append(("boas_vindas", c["bot"]["boas_vindas"].replace("{nome}", nome or "tudo bem").replace(", tudo bem!", "!")))
    if c["horario"]["ativo"] and c["horario"]["responder_fora"] and not aberto_agora(c):
        ult = max((m.get("em") or "" for m in msgs if m.get("auto") == "fora"), default="")
        if not ult or (datetime.now(timezone.utc) - datetime.fromisoformat(ult)).total_seconds() > 6 * 3600:
            out.append(("fora", c["horario"]["msg_fora"].replace("{horario}", texto_horario(c))))
    r = resposta_faq(texto, c)
    if r:
        out.append(("faq", r))
    return out


# ── status do pedido para a cliente ──
def status_cliente(e: dict, c: dict | None = None) -> dict:
    """Etapa interna (1–4 + datas) → os status ligados em Ajustes. Status desligado cai no anterior ligado."""
    c = c or cfg()
    et = R.i(e.get("etapa"), 1)
    hoje = agora_local().date().isoformat()
    if et >= 4:
        k = "entregue"
    elif et == 3:
        k = "entrega"
    elif et == 2:
        k = "prova"
    else:
        dc = str(e.get("data_confeccao") or "")
        k = "confeccao" if dc and dc <= hoje else "efetuado"
    ordem = [s["chave"] for s in c["status"]]
    ativos = [s for s in c["status"] if s["ativo"]]
    i = ordem.index(k)
    atual = next((s for s in reversed(c["status"][: i + 1]) if s["ativo"]), ativos[0])
    pos = [s["chave"] for s in ativos].index(atual["chave"])
    return {"chave": atual["chave"], "texto": atual["texto"], "passo": pos + 1, "total": len(ativos), "trilha": [s["texto"] for s in ativos]}


# ── cupons ──
def cupom(codigo: str, c: dict | None = None) -> dict | None:
    c = c or cfg()
    if not c["cupons"]["ativo"]:
        return None
    cod = re.sub(r"[^A-Z0-9]", "", str(codigo or "").upper())
    x = next((y for y in c["cupons"]["lista"] if y["codigo"] == cod and y["ativo"]), None)
    if not x:
        return None
    if x["validade"] and x["validade"] < agora_local().date().isoformat():
        return None
    if x["max_usos"] and x["usos"] >= x["max_usos"]:
        return None
    return x


def usar_cupom(cod: str):
    c = copy.deepcopy(cfg())
    for x in c["cupons"]["lista"]:
        if x["codigo"] == cod:
            x["usos"] += 1
    salvar(c)


def desconto_final(bio_pct: int, cup: dict | None, c: dict | None = None) -> int:
    c = c or cfg()
    if not cup:
        return bio_pct
    return min(90, bio_pct + cup["pct"]) if c["cupons"]["somar_com_bio"] else max(bio_pct, cup["pct"])


# ── link de acompanhamento (sem login) ──
def token_acomp(eid: str) -> str:
    return eid + "." + hmac.new((acesso.SEGREDO or "dev").encode(), ("lila-acomp|" + eid).encode(), hashlib.sha256).hexdigest()[:10]


def ler_acomp(tk: str) -> str | None:
    if not tk or "." not in tk:
        return None
    eid = tk.rsplit(".", 1)[0]
    return eid if hmac.compare_digest(token_acomp(eid), tk) else None


# ══════════════════════════════════════════════════════════════════════════════
# Rotas
# ══════════════════════════════════════════════════════════════════════════════
def _links(request: Request) -> dict:
    import lila_vitrine as V
    b = V.link_bio(request)
    return {"bio": b, "minha_area": b + "#area", "mensagens": b + "#msg", "privacidade": b + "privacidade",
            "webhook": b.replace("/lila/", "/api/lila-publico/instagram/webhook"), "acompanhamento_exemplo": b + "?a=…"}


@router.get("/api/atelier/app-config")
def ler(request: Request):
    atelier._ctx(request, None, "ver os ajustes")
    import lila_vitrine as V
    return {"cfg": cfg(), "links": _links(request), "horario_texto": texto_horario(), "aberto_agora": aberto_agora(),
            "instagram": {"verify_token": bool(V._env("IG_VERIFY_TOKEN")), "app_secret": bool(V._env("IG_APP_SECRET")), "access_token": bool(V._env("IG_ACCESS_TOKEN")),
                          "ultimo_evento": V._status.get("ultimo_evento"), "ultimo_erro": V._status.get("ultimo_erro"), "eventos": V._status.get("eventos", 0)}}


@router.put("/api/atelier/app-config")
async def gravar(request: Request):
    atelier._ctx(request, "configurar", "mudar os ajustes do app")
    try:
        d = await request.json()
    except Exception:
        raise HTTPException(400, "Envio inválido.")
    if isinstance(d, dict) and isinstance(d.get("patch"), dict):
        # só o que a tela mudou entra por cima do que está salvo AGORA — outra aba/aparelho aberto não desfaz nada
        atelier.BASE.garantir()
        limpar_cache()
        return {"ok": True, "cfg": salvar(_aplicar(copy.deepcopy(cfg()), d["patch"]))}
    return {"ok": True, "cfg": salvar(d)}


def _aplicar(base: dict, patch: dict) -> dict:
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _aplicar(base[k], v)
        else:
            base[k] = v
    return base


@router.get("/api/atelier/encomendas/{eid}/acompanhamento")
def link_acomp(eid: str, request: Request):
    atelier._ctx(request, "pedidos", "gerar o link de acompanhamento")
    e = atelier._enc(eid)
    if not cfg()["acompanhamento"]["ativo"]:
        raise HTTPException(409, "O link de acompanhamento está desligado em Ajustes.")
    import lila_vitrine as V
    link = V.link_bio(request) + "?a=" + token_acomp(eid)
    nome = str(e.get("cliente") or "").split(" ")[0]
    texto = f"Oi, {nome}! 💛 Acompanhe seu {e.get('peca') or 'pedido'} por aqui: {link}"
    return {"link": link, "texto": texto}


@router.get("/api/lila-publico/acompanhar/{tk}")
def acompanhar(tk: str):
    c = cfg()
    if not c["acompanhamento"]["ativo"]:
        raise HTTPException(404, "Acompanhamento indisponível.")
    eid = ler_acomp(tk)
    import lila_vitrine as V
    V._base_pronta()
    e = atelier.BASE.get("encomendas", eid) if eid else None
    if not e or R.i(e.get("cancelado")):
        raise HTTPException(404, "Pedido não encontrado.")
    out = {"cliente": str(e.get("cliente") or "").split(" ")[0], "peca": e.get("peca") or "Pedido", "status": status_cliente(e, c)}
    if c["acompanhamento"]["mostrar_datas"]:
        out.update(prova=e.get("data_prova") or "" if c["app"]["mostrar_datas_prova"] else "", entrega=e.get("data_entrega") or "" if c["app"]["mostrar_data_entrega"] else "")
    if c["acompanhamento"]["mostrar_valores"]:
        out.update(total=R.f(e.get("valor_total")), pago=R.f(e.get("valor_recebido")) + R.f(e.get("valor_abatido")), saldo=R.saldo_pendente(e))
    return out


@router.post("/api/lila-publico/cupom")
async def checar_cupom(request: Request):
    import lila_vitrine as V
    V._base_pronta()
    V._limitar(request, maximo=20, janela=600)
    cod = str((await request.json()).get("codigo") or "")
    x = cupom(cod)
    if not x:
        raise HTTPException(404, "Cupom inválido ou vencido.")
    bio = cfg()["bio"]["desconto_pct"] if cfg()["bio"]["mostrar_desconto"] else 0
    return {"ok": True, "codigo": x["codigo"], "pct": x["pct"], "desconto_total": desconto_final(bio, x)}
