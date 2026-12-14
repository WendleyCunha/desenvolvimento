"""
hub/adm.py — ADM · DEMANDAS A TERCEIROS (fora da empresa) + gerenciador de E-MAIL (Gmail).
─────────────────────────────────────────────────────────────────────────────
Módulo separado que OLHA para dentro da base (clientes e pedidos do ERP, chamados do CX,
cargas do WROUTER) para controlar tudo o que depende de alguém de FORA: laudo técnico,
montagem, envio de peça, visita técnica, peça com a fábrica parceira…

  DEMANDA  = cliente + produto/pedido + terceiro + tipo + PRAZO de resposta
     aberta ─ enviar (e-mail com PDF) ─► aguardando ─ resposta ─► respondida ─► concluída (SUCESSO / FALHOU)
     · quem respondeu dentro do prazo fica registrado (ranking por terceiro)
     · lembrete automático por e-mail antes de vencer e depois de vencido
     · "Agendar serviço": vira pedido tipo SERVIÇO no ERP → ponto no WROUTER (ícone 🔧, não é entrega)
       → o motorista registra SUCESSO/FALHOU → a demanda é atualizada sozinha
     · ligada ao chamado do CX (ícone 🏭 Terceiro na solicitação): cada passo vira registro no ticket

  E-MAIL   = Gmail pela API oficial (HTTPS). O Render grátis BLOQUEIA SMTP (portas 25/465/587),
             então não dá para usar e-mail+senha: conecta-se a conta Google uma vez (OAuth) e o
             hub envia, recebe, responde e baixa anexos. Resposta do terceiro cai na demanda certa
             (pela conversa do Gmail ou pela etiqueta [DEM-123] no assunto). E-mail novo pode GERAR
             uma demanda ou DAR BAIXA numa demanda aberta.

Firestore (projeto do FIRESTORE_CREDS, separado por empresa):
    adm_demandas/<id>     a demanda inteira (histórico, mensagens, lembretes)
    adm_config/geral      tipos de demanda, lembretes, assinatura, sequência
    adm_email/conta       app OAuth (client id/secret, se não vier do Render) + refresh token + e-mail conectado
Terceiros = cadastros do ERP (tipo "prestador" ou "fornecedor") — um cadastro só para a empresa toda.
"""
from __future__ import annotations

import base64
import copy
import email.utils
import hashlib
import hmac
import html as _html
import io
import json
import os
import re
import threading
import time
import uuid
from datetime import datetime, timedelta
from email.message import EmailMessage
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

import acesso
import banco
import erp as E

router = APIRouter(prefix="/api/adm")
MOD = "adm"

STATUS = {"aberta": "Aberta (não enviada)", "aguardando": "Aguardando o terceiro", "respondida": "Respondida",
          "concluida": "Concluída", "cancelada": "Cancelada"}
ABERTAS = ("aberta", "aguardando", "respondida")
RESULTADOS = {"sucesso": "SUCESSO", "falhou": "FALHOU"}
TIPOS_PADRAO = [
    {"id": "laudo", "nome": "Laudo técnico", "prazo_dias": 5, "servico": "laudo", "modelo": "laudo", "ativo": True,
     "texto": "Solicitamos LAUDO TÉCNICO do produto abaixo, adquirido pelo nosso cliente. Pedimos a análise e o parecer "
              "(procedente / improcedente) com a justificativa, dentro do prazo indicado."},
    {"id": "montagem", "nome": "Solicitação de montagem", "prazo_dias": 3, "servico": "montagem", "modelo": "servico", "ativo": True,
     "texto": "Solicitamos a MONTAGEM do produto abaixo no endereço do cliente. Por favor, confirme a data da visita dentro do prazo."},
    {"id": "peca", "nome": "Envio de peça faltante", "prazo_dias": 7, "servico": "peca", "modelo": "peca", "ativo": True,
     "texto": "Solicitamos o ENVIO DA PEÇA faltante/avariada descrita abaixo, para reposição ao nosso cliente. "
              "Por favor, confirme o envio e a previsão de chegada dentro do prazo."},
    {"id": "visita", "nome": "Visita técnica", "prazo_dias": 3, "servico": "visita", "modelo": "servico", "ativo": True,
     "texto": "Solicitamos VISITA TÉCNICA ao cliente abaixo para avaliação do produto. Por favor, confirme a data dentro do prazo."},
    {"id": "outro", "nome": "Outra demanda", "prazo_dias": 5, "servico": "outro", "modelo": "generico", "ativo": True,
     "texto": "Segue a nossa solicitação. Por favor, responda dentro do prazo indicado."},
]
# Tipo FIXO do sistema (não some quando os tipos são editados): o WROUTER pede posicionamento à transportadora.
TIPO_POSICIONAMENTO = {"id": "posicionamento", "nome": "Posicionamento de entrega", "prazo_dias": 0, "servico": "outro", "modelo": "generico",
                       "ativo": True, "sistema": True,
                       "texto": "Por favor, informe o POSICIONAMENTO da(s) entrega(s) abaixo (situação, previsão de chegada, problema na rota) dentro do prazo."}
TIPOS_TERCEIRO = ("prestador", "fornecedor", "transportadora")
CANAIS = ("email", "portal")
CONFIG_PADRAO = {"tipos": TIPOS_PADRAO, "lembrete_auto": True, "lembrete_dias_antes": 1, "lembrete_vencida_cada_dias": 1,
                 "assinatura": "", "seq": 0, "copia_para": ""}
SCOPE = "https://www.googleapis.com/auth/gmail.modify"
SISTEMA = {"login": "adm", "nome": "ADM"}


def agora() -> str:
    return E.agora()


def hoje() -> str:
    return E.hoje()


def _id() -> str:
    return uuid.uuid4().hex[:12]


def _copia(d):
    return copy.deepcopy(d)


def _data(v) -> str:
    v = str(v or "")[:10]
    return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) else ""


def _dias(de: str, ate: str) -> int:
    return (datetime.strptime(ate, "%Y-%m-%d") - datetime.strptime(de, "%Y-%m-%d")).days


def _mais_dias(base: str, n: int) -> str:
    return (datetime.strptime(base[:10], "%Y-%m-%d") + timedelta(days=int(n))).strftime("%Y-%m-%d")


def _email_ok(e: str) -> bool:
    return bool(re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", str(e or "").strip()))


# ══════════════════════════════════════════════════════════════════════════════
# ARMAZÉM (cache em memória por empresa — o hub é o único que escreve aqui)
# ══════════════════════════════════════════════════════════════════════════════
class _Store:
    def __init__(self):
        self.trava = threading.RLock()
        self.pronto = False
        self.demandas: dict[str, dict] = {}
        self.config: dict = _copia(CONFIG_PADRAO)
        self.conta: dict = {}
        self.vigia = False
        self.ultima_sinc = 0.0
        self.caixa_cache: dict = {}

    def carregar(self):
        with self.trava:
            if self.pronto:
                return
            db = banco.db()
            T = banco.TIMEOUT
            self.demandas = {d.id: d.to_dict() or {} for d in db.collection("adm_demandas").stream(timeout=T)}
            snap = db.collection("adm_config").document("geral").get(timeout=T)
            self.config = {**_copia(CONFIG_PADRAO), **((snap.to_dict() or {}) if snap.exists else {})}
            snap = db.collection("adm_email").document("conta").get(timeout=T)
            self.conta = (snap.to_dict() or {}) if snap.exists else {}
            self.pronto = True

    def salvar_demanda(self, did: str, d: dict):
        d["atualizado_em"] = agora()
        banco.db().collection("adm_demandas").document(did).set(d, timeout=banco.TIMEOUT)
        self.demandas[did] = d

    def salvar_config(self, cfg: dict):
        banco.db().collection("adm_config").document("geral").set(cfg, timeout=banco.TIMEOUT)
        self.config = cfg

    def salvar_conta(self, conta: dict):
        banco.db().collection("adm_email").document("conta").set(conta, timeout=banco.TIMEOUT)
        self.conta = conta


ST = banco.por_empresa(_Store)


def _ctx(request: Request, acao: str | None = None, texto: str = ""):
    u = acesso.exigir_usuario(request)
    esq = acesso.obter_esquema(MOD)
    if esq is None:
        raise HTTPException(404, "Módulo ADM não encontrado (falta modulos/adm.html).")
    p = acesso.permissoes(u, MOD, esq)
    if not p["acoes"].get("acessar"):
        raise HTTPException(403, "Sem acesso ao ADM.")
    if acao and not p["acoes"].get(acao):
        raise HTTPException(403, f"Sem permissão para {texto or acao}.")
    if not banco.configurado():
        raise HTTPException(503, "Banco não configurado: falta FIRESTORE_CREDS no Render.")
    E.ST.carregar()
    ST.carregar()
    _ligar_vigia()
    return u, p


def _quem(u: dict) -> dict:
    return {"login": u.get("login", ""), "nome": u.get("nome") or u.get("login", "")}


def tipos() -> list[dict]:
    ts = [t for t in ST.config.get("tipos") or TIPOS_PADRAO if t.get("id")]
    if not any(t["id"] == TIPO_POSICIONAMENTO["id"] for t in ts):
        ts = ts + [dict(TIPO_POSICIONAMENTO)]
    return ts


def tipo_de(tid: str) -> dict:
    return next((t for t in tipos() if t["id"] == tid), None) or {"id": tid or "outro", "nome": "Demanda", "prazo_dias": 5, "servico": "outro", "texto": ""}


def terceiros() -> list[dict]:
    out = []
    for k, v in E.ST.dados["parceiros"].items():
        if v.get("tipo") in TIPOS_TERCEIRO:
            out.append({"id": k, "tipo": v.get("tipo"), "nome": v.get("nome") or "", "email": v.get("email") or "", "telefone": v.get("telefone") or "",
                        "doc": v.get("doc") or "", "contato": v.get("contato") or "", "especialidade": v.get("especialidade") or "",
                        "obs": v.get("obs") or "", "ativo": v.get("ativo", True), "portal": _portal_qtd(k),
                        "veiculos": sum(1 for x in E.ST.dados["parceiros"].values() if x.get("tipo") == "veiculo" and x.get("transportadora_id") == k)
                        if v.get("tipo") == "transportadora" else None})
    return sorted(out, key=lambda x: (not x["ativo"], x["nome"].lower()))


def _portal_qtd(tid: str) -> int:
    try:
        import portal_terceiros as PT
        return sum(1 for x in PT.usuarios_do_terceiro(tid) if x["ativo"])
    except Exception:  # noqa: BLE001
        return 0


def _hist(d: dict, q: dict, evento: str):
    d.setdefault("hist", []).append({"em": agora(), "por": q.get("nome") or q.get("login", ""), "evento": evento[:500]})
    d["hist"] = d["hist"][-300:]


# ── prazo: quem responde no prazo, quem perde ────────────────────────────────
def situacao_prazo(d: dict, dia: str | None = None) -> str:
    """no_prazo · vencendo · vencida (só demandas esperando resposta) · respondida_no_prazo · respondida_atrasada · ''"""
    dia = dia or hoje()
    if d.get("respondida_em"):
        return "respondida_no_prazo" if d.get("no_prazo") else "respondida_atrasada"
    if d.get("status") not in ("aberta", "aguardando") or not d.get("prazo"):
        return ""
    falta = _dias(dia, d["prazo"])
    if falta < 0 or (falta == 0 and d.get("prazo_hora") and dia == hoje() and agora()[11:16] > d["prazo_hora"]):
        return "vencida"
    if falta <= int(ST.config.get("lembrete_dias_antes") or 1):
        return "vencendo"
    return "no_prazo"


def dentro_do_prazo(d: dict, em: str) -> bool:
    """Prazo é a data (e a hora, quando informada — posicionamento de entrega costuma ser para o mesmo dia)."""
    if not d.get("prazo"):
        return False
    if em[:10] != d["prazo"]:
        return em[:10] < d["prazo"]
    return not d.get("prazo_hora") or em[11:16] <= d["prazo_hora"]


def registrar_resposta(d: dict, q: dict, texto: str, via: str, em: str | None = None):
    """1ª resposta do terceiro: marca se foi dentro do prazo (vale para o ranking)."""
    em = em or agora()
    if not d.get("respondida_em"):
        d["respondida_em"] = em
        d["no_prazo"] = dentro_do_prazo(d, em)
    if d.get("status") in ("aberta", "aguardando"):
        d["status"] = "respondida"
    d.setdefault("respostas", []).append({"em": em, "via": via, "texto": str(texto or "")[:4000], "por": q.get("nome") or ""})
    _hist(d, q, f"Resposta do terceiro ({via})" + (" — dentro do prazo" if d.get("no_prazo") else " — FORA do prazo" if d.get("prazo") else ""))


def resumo(did: str, d: dict) -> dict:
    t = tipo_de(d.get("tipo"))
    sp = situacao_prazo(d)
    return {"id": did, "numero": d.get("numero"), "codigo": f"DEM-{d.get('numero')}", "tipo": d.get("tipo"), "tipo_nome": t.get("nome"),
            "titulo": d.get("titulo") or t.get("nome"), "status": d.get("status"), "status_rot": STATUS.get(d.get("status"), d.get("status")),
            "resultado": d.get("resultado") or "", "prazo": d.get("prazo") or "", "situacao": sp,
            "dias": _dias(hoje(), d["prazo"]) if d.get("prazo") else None,
            "terceiro_id": d.get("terceiro_id") or "", "terceiro_nome": d.get("terceiro_nome") or "", "terceiro_email": d.get("terceiro_email") or "",
            "cliente_nome": d.get("cliente_nome") or "", "cliente_codigo": d.get("cliente_codigo") or "", "pedido_numero": d.get("pedido_numero"),
            "produto": d.get("produto") or "", "ticket_id": d.get("ticket_id") or "", "criado_em": d.get("criado_em"), "criado_por": d.get("criado_por_nome") or "",
            "enviada_em": d.get("enviada_em") or "", "respondida_em": d.get("respondida_em") or "", "no_prazo": d.get("no_prazo"),
            "concluida_em": d.get("concluida_em") or "", "servico": _servico_resumo(d), "n_msgs": len(d.get("mensagens") or []),
            "canal": d.get("canal") or "email", "prazo_hora": d.get("prazo_hora") or "", "escopo": d.get("escopo") or "",
            "n_itens": len(d.get("itens") or []), "itens_respondidos": sum(1 for i in d.get("itens") or [] if i.get("respostas")),
            "ciente_em": d.get("ciente_em") or "", "ciente_por": d.get("ciente_por") or "",
            "portal_nao_lidas": sum(1 for m in d.get("portal_msgs") or [] if m.get("dir") == "in" and not m.get("lida")),
            "nao_lidas": sum(1 for m in d.get("mensagens") or [] if m.get("dir") == "in" and not m.get("lida")),
            "atualizado_em": d.get("atualizado_em") or ""}


def _servico_resumo(d: dict) -> dict | None:
    pid = d.get("servico_pedido_id")
    if not pid:
        return None
    ped = E.ST.dados["pedidos"].get(pid) or {}
    st = ped.get("status") or ""
    return {"pedido_id": pid, "numero": ped.get("numero") or d.get("servico_numero"), "status": st, "tipo": ped.get("servico_tipo"),
            "rotulo": E.rotulo_servico(ped) if ped else "Serviço", "data": (ped.get("agendamento") or {}).get("data") or "",
            "situacao": "Sucesso" if st == "entregue" else "Falhou · reagendar" if st == "reagendar" else
                        {"rascunho": "Rascunho", "confirmado": "A agendar", "agendado": "Agendado", "em_carga": "Em carga",
                         "em_rota": "Na rua", "cancelado": "Cancelado"}.get(st, st)}


def completo(did: str, d: dict) -> dict:
    r = resumo(did, d)
    cli = E.ST.dados["parceiros"].get(d.get("cliente_id") or "") or {}
    return {**r, "descricao": d.get("descricao") or "", "cliente_id": d.get("cliente_id") or "", "pedido_id": d.get("pedido_id") or "",
            "cliente_telefone": cli.get("telefone") or d.get("cliente_telefone") or "", "cliente_endereco": _end_txt(cli.get("endereco")),
            "hist": list(reversed(d.get("hist") or [])), "respostas": d.get("respostas") or [], "mensagens": d.get("mensagens") or [],
            "lembretes": d.get("lembretes") or [], "notas": d.get("notas") or [], "resultado_texto": d.get("resultado_texto") or "",
            "gmail_thread": d.get("gmail_thread") or "", "itens": d.get("itens") or [], "portal_msgs": d.get("portal_msgs") or [],
            "trocas_veiculo": d.get("trocas_veiculo") or []}


def _end_txt(e) -> str:
    import pedido_pdf
    return pedido_pdf.endereco_txt(e or {})


def indicadores() -> dict:
    ds = list(ST.demandas.values())
    ab = [d for d in ds if d.get("status") in ABERTAS]
    resp = [d for d in ds if d.get("respondida_em")]
    sit = [situacao_prazo(d) for d in ab]
    return {"abertas": len(ab), "aguardando": sum(1 for d in ab if d.get("status") == "aguardando"),
            "vencendo": sit.count("vencendo"), "vencidas": sit.count("vencida"), "respondidas": sum(1 for d in ab if d.get("status") == "respondida"),
            "concluidas_30d": sum(1 for d in ds if d.get("status") == "concluida" and str(d.get("concluida_em") or "") >= _mais_dias(hoje(), -30)),
            "no_prazo_pct": round(100 * sum(1 for d in resp if d.get("no_prazo")) / len(resp)) if resp else None,
            "sucesso": sum(1 for d in ds if d.get("resultado") == "sucesso"), "falhou": sum(1 for d in ds if d.get("resultado") == "falhou")}


def ranking() -> list[dict]:
    """Por terceiro: quantas recebeu, respondeu no prazo, perdeu o prazo, ainda vencidas, tempo médio de resposta."""
    rk: dict[str, dict] = {}
    for d in ST.demandas.values():
        if d.get("status") == "cancelada" or not d.get("terceiro_id") or not d.get("enviada_em"):
            continue
        r = rk.setdefault(d["terceiro_id"], {"terceiro_id": d["terceiro_id"], "nome": d.get("terceiro_nome") or "", "enviadas": 0, "no_prazo": 0,
                                             "atrasadas": 0, "vencidas_agora": 0, "horas": [], "sucesso": 0, "falhou": 0})
        r["enviadas"] += 1
        if d.get("respondida_em"):
            r["no_prazo" if d.get("no_prazo") else "atrasadas"] += 1
            try:
                h = (datetime.strptime(d["respondida_em"][:19], "%Y-%m-%dT%H:%M:%S") - datetime.strptime(d["enviada_em"][:19], "%Y-%m-%dT%H:%M:%S")).total_seconds() / 3600
                r["horas"].append(max(h, 0))
            except ValueError:
                pass
        elif situacao_prazo(d) == "vencida":
            r["vencidas_agora"] += 1
        if d.get("resultado") in ("sucesso", "falhou"):
            r[d["resultado"]] += 1
    out = []
    for r in rk.values():
        hs = r.pop("horas")
        r["media_horas"] = round(sum(hs) / len(hs), 1) if hs else None
        base = r["no_prazo"] + r["atrasadas"] + r["vencidas_agora"]
        r["pct_no_prazo"] = round(100 * r["no_prazo"] / base) if base else None
        out.append(r)
    return sorted(out, key=lambda x: (-(x["pct_no_prazo"] if x["pct_no_prazo"] is not None else -1), -x["enviadas"]))


# ══════════════════════════════════════════════════════════════════════════════
# ESTADO E LEITURA
# ══════════════════════════════════════════════════════════════════════════════
@router.get("/estado")
def estado(request: Request):
    u, p = _ctx(request)
    with ST.trava:
        dem = sorted((resumo(k, v) for k, v in ST.demandas.items()), key=lambda x: (x["status"] not in ABERTAS, x["prazo"] or "9999", -(x["numero"] or 0)))
        return {"eu": _quem(u), "perm": {"acoes": p["acoes"]}, "demandas": dem, "tipos": tipos(), "terceiros": terceiros(),
                "indicadores": indicadores(), "ranking": ranking(), "status": STATUS, "servicos": E.SERVICOS,
                "config": {k: v for k, v in ST.config.items() if k not in ("seq",)}, "email": email_status(request)}


@router.get("/demandas/{did}")
def ver_demanda(did: str, request: Request):
    _ctx(request)
    d = ST.demandas.get(did)
    if not d:
        raise HTTPException(404, "Demanda não encontrada.")
    return completo(did, d)


@router.get("/busca/clientes")
def busca_clientes(request: Request, q: str = ""):
    """Olha a base: clientes do ERP (nome, código, telefone, documento) com os pedidos e os chamados abertos."""
    _ctx(request)
    termo = re.sub(r"\s+", " ", str(q or "").strip().lower())
    if len(termo) < 2:
        return {"clientes": []}
    out = []
    for k, c in E.ST.dados["parceiros"].items():
        if c.get("tipo") != "cliente":
            continue
        alvo = " ".join(str(c.get(x) or "") for x in ("nome", "codigo", "telefone", "doc", "email")).lower()
        dig = re.sub(r"\D", "", termo)
        if termo not in alvo and not (len(dig) >= 3 and dig in re.sub(r"\D", "", alvo)):
            continue
        peds = sorted(((pid, p) for pid, p in E.ST.dados["pedidos"].items() if p.get("cliente_id") == k), key=lambda x: -(x[1].get("numero") or 0))[:15]
        out.append({"id": k, "nome": c.get("nome"), "codigo": c.get("codigo") or "", "telefone": c.get("telefone") or "", "endereco": _end_txt(c.get("endereco")),
                     "pedidos": [{"id": pid, "numero": p.get("numero"), "status": p.get("status"), "tipo": p.get("tipo"),
                                  "itens": [{"produto_id": i.get("produto_id"), "nome": (E.ST.dados["produtos"].get(i.get("produto_id")) or {}).get("nome", "Produto"),
                                             "qtd": i.get("qtd")} for i in p.get("itens") or []]} for pid, p in peds],
                     "chamados": _chamados_do_cliente(c.get("codigo") or "")})
        if len(out) >= 12:
            break
    return {"clientes": out}


def _chamados_do_cliente(codigo: str) -> list[dict]:
    if not codigo:
        return []
    try:
        import tickets as T
        T.BASE.atualizar()
        cid = T._id_doc(codigo)
        return [{"id": t["id"], "assunto": t.get("assunto") or t.get("motivo_filho") or "Solicitação", "motivo": " › ".join(x for x in (t.get("motivo_pai"), t.get("motivo_filho")) if x),
                 "status": t.get("status"), "pedido": t.get("erp_pedido_numero")}
                for t in T.BASE.tickets() if T.decompor(t["id"])[0] == cid and not T.eh_chat(t) and t.get("status") in T.ABERTOS]
    except Exception as ex:  # noqa: BLE001
        print(f"[adm] chamados do cliente: {ex}")
        return []


# ══════════════════════════════════════════════════════════════════════════════
# DEMANDAS — criar, editar, enviar, resposta, prazo, concluir
# ══════════════════════════════════════════════════════════════════════════════
def nova_demanda(q: dict, c: dict) -> tuple[str, dict]:
    """Cria a demanda (usada pelo ADM, pelo CX e pelo e-mail). Chamar com ST carregado."""
    t = tipo_de(str(c.get("tipo") or "outro"))
    terc = E.ST.dados["parceiros"].get(str(c.get("terceiro_id") or "")) if c.get("terceiro_id") else None
    if c.get("terceiro_id") and not terc:
        raise HTTPException(400, "Terceiro não encontrado no cadastro.")
    cli = E.ST.dados["parceiros"].get(str(c.get("cliente_id") or "")) if c.get("cliente_id") else None
    if not cli and c.get("cliente_codigo"):
        cod = str(c["cliente_codigo"]).strip().upper()
        k = next((k for k, v in E.ST.dados["parceiros"].items() if v.get("tipo") == "cliente" and str(v.get("codigo") or "").upper() == cod), None)
        cli = E.ST.dados["parceiros"].get(k) if k else None
        if k:
            c["cliente_id"] = k
    ped = E.ST.dados["pedidos"].get(str(c.get("pedido_id") or "")) if c.get("pedido_id") else None
    pdias = t.get("prazo_dias")
    prazo = _data(c.get("prazo")) or _mais_dias(hoje(), int(5 if pdias in (None, "") else pdias))
    hora = str(c.get("prazo_hora") or "").strip()[:5]
    hora = hora if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", hora) else ""
    with ST.trava:
        cfg = _copia(ST.config)
        cfg["seq"] = int(cfg.get("seq") or 0) + 1
        ST.salvar_config(cfg)
        d = {"numero": cfg["seq"], "tipo": t["id"], "titulo": str(c.get("titulo") or "").strip()[:160] or t.get("nome"),
             "descricao": str(c.get("descricao") or "").strip()[:6000] or t.get("texto") or "", "status": "aberta", "prazo": prazo,
             "terceiro_id": str(c.get("terceiro_id") or ""), "terceiro_nome": (terc or {}).get("nome", ""),
             "terceiro_email": str(c.get("terceiro_email") or (terc or {}).get("email") or "").strip(),
             "cliente_id": str(c.get("cliente_id") or ""), "cliente_nome": (cli or {}).get("nome") or str(c.get("cliente_nome") or ""),
             "cliente_codigo": (cli or {}).get("codigo") or str(c.get("cliente_codigo") or "").upper(),
             "cliente_telefone": (cli or {}).get("telefone") or str(c.get("cliente_telefone") or ""),
             "pedido_id": str(c.get("pedido_id") or "") if ped else "", "pedido_numero": (ped or {}).get("numero"),
             "produto": str(c.get("produto") or "").strip()[:300], "ticket_id": str(c.get("ticket_id") or ""),
             "origem": str(c.get("origem") or "adm"), "criado_em": agora(), "criado_por": q.get("login", ""), "criado_por_nome": q.get("nome", ""),
             "hist": [], "mensagens": [], "respostas": [], "lembretes": [], "notas": [],
             "canal": c.get("canal") if c.get("canal") in CANAIS else "email", "prazo_hora": hora,
             "escopo": str(c.get("escopo") or "")[:20], "itens": list(c.get("itens") or [])[:300], "portal_msgs": []}
        if not d["produto"] and ped:
            d["produto"] = ", ".join(f"{i.get('qtd')}× {(E.ST.dados['produtos'].get(i.get('produto_id')) or {}).get('nome', 'Produto')}" for i in ped.get("itens") or [])[:300]
        _hist(d, q, f"Demanda criada ({t.get('nome')}) · prazo {prazo[8:10]}/{prazo[5:7]}" + (f" · terceiro {d['terceiro_nome']}" if d["terceiro_nome"] else ""))
        did = _id()
        ST.salvar_demanda(did, d)
    txt = (f"🏭 Demanda externa DEM-{d['numero']} aberta: {d['titulo']}" + (f" — terceiro {d['terceiro_nome']}" if d["terceiro_nome"] else "")
           + f" · prazo de resposta {prazo[8:10]}/{prazo[5:7]}" + (f" às {hora}" if hora else ""))
    _no_ticket(did, d, txt, q)
    return did, d


def _pegar(did: str) -> dict:
    d = ST.demandas.get(did)
    if not d:
        raise HTTPException(404, "Demanda não encontrada.")
    return _copia(d)


@router.post("/demandas")
async def criar(request: Request):
    u, p = _ctx(request, "demandas", "abrir demandas")
    c = await request.json()
    q = _quem(u)
    did, d = nova_demanda(q, c)
    if c.get("enviar"):
        d = enviar_demanda(did, q, str(c.get("mensagem") or ""))
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


CAMPOS_EDIT = ("titulo", "descricao", "terceiro_id", "terceiro_email", "produto", "tipo", "prazo", "cliente_id", "pedido_id", "ticket_id")


@router.put("/demandas/{did}")
async def editar(did: str, request: Request):
    u, p = _ctx(request, "demandas", "alterar demandas")
    c = await request.json()
    q = _quem(u)
    with ST.trava:
        d = _pegar(did)
        mud = []
        for k in CAMPOS_EDIT:
            if k not in c:
                continue
            v = str(c[k] or "").strip()
            if k == "prazo":
                v = _data(v)
                if not v:
                    raise HTTPException(400, "Prazo inválido.")
            if v == str(d.get(k) or ""):
                continue
            d[k] = v
            mud.append(k)
            if k == "terceiro_id":
                terc = E.ST.dados["parceiros"].get(v) or {}
                d["terceiro_nome"] = terc.get("nome", "")
                if "terceiro_email" not in c:
                    d["terceiro_email"] = terc.get("email", "")
            if k == "cliente_id":
                cli = E.ST.dados["parceiros"].get(v) or {}
                d.update(cliente_nome=cli.get("nome", ""), cliente_codigo=cli.get("codigo", ""), cliente_telefone=cli.get("telefone", ""))
            if k == "pedido_id":
                d["pedido_numero"] = (E.ST.dados["pedidos"].get(v) or {}).get("numero")
        if mud:
            _hist(d, q, "Alterada: " + ", ".join(mud))
            ST.salvar_demanda(did, d)
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.get("/demandas/{did}/pdf")
def pdf(did: str, request: Request):
    _ctx(request)
    d = ST.demandas.get(did)
    if not d:
        raise HTTPException(404, "Demanda não encontrada.")
    return Response(pdf_demanda(d), media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="DEM-{d.get("numero")}.pdf"'})


def enviar_demanda(did: str, q: dict, mensagem: str = "", para: str = "", cc: str = "") -> dict:
    d = _pegar(did)
    para = (para or d.get("terceiro_email") or "").strip()
    if not _email_ok(para):
        raise HTTPException(400, "O terceiro não tem e-mail válido. Cadastre o e-mail dele em ADM › Terceiros (ou informe no envio).")
    t = tipo_de(d.get("tipo"))
    assunto = f"[DEM-{d['numero']}] {t.get('nome')} — {d.get('cliente_nome') or 'cliente'}" + (f" · {d['produto'][:60]}" if d.get("produto") else "")
    corpo = (mensagem.strip() or f"Olá{(' ' + d['terceiro_nome'].split()[0]) if d.get('terceiro_nome') else ''},\n\n{d.get('descricao') or t.get('texto') or ''}") \
        + f"\n\nPrazo para resposta: {d['prazo'][8:10]}/{d['prazo'][5:7]}/{d['prazo'][:4]}.\nSegue em anexo o documento DEM-{d['numero']}." \
        + "\nPor favor, responda a este e-mail mantendo o código [DEM-" + str(d["numero"]) + "] no assunto." \
        + (f"\n\n{ST.config.get('assinatura')}" if ST.config.get("assinatura") else "")
    cc = cc or ST.config.get("copia_para") or ""
    r = gmail_enviar(para, assunto, corpo, anexos=[(f"DEM-{d['numero']}.pdf", pdf_demanda(d), "application/pdf")], cc=cc,
                     thread_id=d.get("gmail_thread") or "")
    with ST.trava:
        d = _pegar(did)
        d["gmail_thread"] = r.get("threadId") or d.get("gmail_thread") or ""
        d.setdefault("mensagens", []).append({"id": r.get("id"), "dir": "out", "em": agora(), "de": email_conectado(), "para": para, "cc": cc,
                                              "assunto": assunto, "texto": corpo[:6000], "anexos": [{"nome": f"DEM-{d['numero']}.pdf"}], "por": q.get("nome")})
        if d.get("status") == "aberta":
            d["status"] = "aguardando"
        d["enviada_em"] = d.get("enviada_em") or agora()
        if para != d.get("terceiro_email"):
            d["terceiro_email"] = para
        _hist(d, q, f"Enviada por e-mail para {para}" + (f" (cópia {cc})" if cc else "") + " com o PDF")
        ST.salvar_demanda(did, d)
    _no_ticket(did, d, f"📧 DEM-{d['numero']} enviada para {d.get('terceiro_nome') or para} · aguardando resposta até {d['prazo'][8:10]}/{d['prazo'][5:7]}", q)
    return d


@router.post("/demandas/{did}/enviar")
async def enviar(did: str, request: Request):
    u, p = _ctx(request, "demandas", "enviar demandas")
    c = await request.json()
    enviar_demanda(did, _quem(u), str(c.get("mensagem") or ""), str(c.get("para") or ""), str(c.get("cc") or ""))
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.post("/demandas/{did}/marcar-enviada")
async def marcar_enviada(did: str, request: Request):
    """Enviou por fora (telefone, WhatsApp, e-mail pessoal): conta o prazo a partir de agora."""
    u, p = _ctx(request, "demandas", "registrar o envio")
    c = await request.json()
    q = _quem(u)
    with ST.trava:
        d = _pegar(did)
        if d.get("status") != "aberta":
            raise HTTPException(409, "Esta demanda já foi enviada.")
        d["status"] = "aguardando"
        d["enviada_em"] = agora()
        _hist(d, q, f"Enviada por fora ({str(c.get('via') or 'telefone')[:40]})" + (f": {str(c.get('texto'))[:300]}" if c.get("texto") else ""))
        ST.salvar_demanda(did, d)
    _no_ticket(did, d, f"📞 DEM-{d['numero']} acionada por {str(c.get('via') or 'telefone')[:40]} · aguardando até {d['prazo'][8:10]}/{d['prazo'][5:7]}", q)
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.post("/demandas/{did}/resposta")
async def resposta_manual(did: str, request: Request):
    """O terceiro respondeu por telefone/WhatsApp: registra a resposta (conta para o prazo)."""
    u, p = _ctx(request, "demandas", "registrar respostas")
    c = await request.json()
    texto = str(c.get("texto") or "").strip()
    if not texto:
        raise HTTPException(400, "Escreva o que o terceiro respondeu.")
    q = _quem(u)
    with ST.trava:
        d = _pegar(did)
        if d.get("status") in ("concluida", "cancelada"):
            raise HTTPException(409, "Demanda encerrada.")
        registrar_resposta(d, q, texto, str(c.get("via") or "telefone")[:40])
        ST.salvar_demanda(did, d)
    _no_ticket(did, d, f"✅ {d.get('terceiro_nome') or 'Terceiro'} respondeu a DEM-{d['numero']}: {texto[:400]}", q)
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.post("/demandas/{did}/nota")
async def nota(did: str, request: Request):
    u, p = _ctx(request, "demandas", "anotar")
    c = await request.json()
    texto = str(c.get("texto") or "").strip()
    if not texto:
        raise HTTPException(400, "Escreva a anotação.")
    q = _quem(u)
    with ST.trava:
        d = _pegar(did)
        d.setdefault("notas", []).append({"em": agora(), "por": q["nome"], "texto": texto[:2000]})
        _hist(d, q, "Anotação interna")
        ST.salvar_demanda(did, d)
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.post("/demandas/{did}/prazo")
async def prorrogar(did: str, request: Request):
    u, p = _ctx(request, "demandas", "mudar prazos")
    c = await request.json()
    novo = _data(c.get("prazo"))
    if not novo:
        raise HTTPException(400, "Data inválida.")
    q = _quem(u)
    with ST.trava:
        d = _pegar(did)
        ant = d.get("prazo") or ""
        d["prazo"] = novo
        d.setdefault("prorrogacoes", []).append({"de": ant, "para": novo, "motivo": str(c.get("motivo") or "")[:300], "em": agora(), "por": q["nome"]})
        _hist(d, q, f"Prazo {ant[8:10]}/{ant[5:7]} → {novo[8:10]}/{novo[5:7]}" + (f" ({c.get('motivo')})" if c.get("motivo") else ""))
        ST.salvar_demanda(did, d)
    _no_ticket(did, d, f"⏱ DEM-{d['numero']}: prazo do terceiro passou para {novo[8:10]}/{novo[5:7]}" + (f" ({str(c.get('motivo'))[:120]})" if c.get("motivo") else ""), q)
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


def concluir_demanda(did: str, q: dict, resultado: str, texto: str = "") -> dict:
    if resultado not in RESULTADOS:
        raise HTTPException(400, "Escolha SUCESSO ou FALHOU.")
    with ST.trava:
        d = _pegar(did)
        if d.get("status") in ("concluida", "cancelada"):
            raise HTTPException(409, "Demanda já encerrada.")
        d.update(status="concluida", resultado=resultado, resultado_texto=str(texto or "")[:2000], concluida_em=agora(), concluida_por=q.get("nome"))
        _hist(d, q, f"Concluída: {RESULTADOS[resultado]}" + (f" — {texto[:200]}" if texto else ""))
        ST.salvar_demanda(did, d)
    _no_ticket(did, d, f"{'🟢' if resultado == 'sucesso' else '🔴'} DEM-{d['numero']} concluída: {RESULTADOS[resultado]}" + (f" — {texto[:300]}" if texto else ""), q)
    return d


@router.post("/demandas/{did}/concluir")
async def concluir(did: str, request: Request):
    u, p = _ctx(request, "demandas", "concluir demandas")
    c = await request.json()
    concluir_demanda(did, _quem(u), str(c.get("resultado") or ""), str(c.get("texto") or ""))
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.post("/demandas/{did}/cancelar")
async def cancelar(did: str, request: Request):
    u, p = _ctx(request, "demandas", "cancelar demandas")
    c = await request.json()
    q = _quem(u)
    with ST.trava:
        d = _pegar(did)
        if d.get("status") in ("concluida", "cancelada"):
            raise HTTPException(409, "Demanda já encerrada.")
        d.update(status="cancelada", cancelada_em=agora(), motivo_cancelamento=str(c.get("motivo") or "")[:300])
        _hist(d, q, "Cancelada" + (f": {c.get('motivo')}" if c.get("motivo") else ""))
        ST.salvar_demanda(did, d)
    _no_ticket(did, d, f"✕ DEM-{d['numero']} cancelada" + (f": {str(c.get('motivo'))[:200]}" if c.get("motivo") else ""), q)
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.post("/demandas/{did}/reabrir")
async def reabrir(did: str, request: Request):
    u, p = _ctx(request, "demandas", "reabrir demandas")
    q = _quem(u)
    with ST.trava:
        d = _pegar(did)
        if d.get("status") not in ("concluida", "cancelada"):
            raise HTTPException(409, "A demanda já está aberta.")
        d["status"] = "respondida" if d.get("respondida_em") else "aguardando" if d.get("enviada_em") else "aberta"
        d["resultado"] = ""
        _hist(d, q, "Reaberta")
        ST.salvar_demanda(did, d)
    _no_ticket(did, d, f"↺ DEM-{d['numero']} reaberta", q)
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


# ── PORTAL DOS TERCEIROS: a demanda é respondida DENTRO da plataforma (sem e-mail, sem redundância) ──
def liberar_portal(did: str, q: dict) -> dict:
    """Publica a demanda no portal do terceiro (/terceiros). O prazo passa a contar agora."""
    import portal_terceiros as PT
    with ST.trava:
        d = _pegar(did)
        if d.get("status") in ("concluida", "cancelada"):
            raise HTTPException(409, "Demanda encerrada.")
        if not d.get("terceiro_id"):
            raise HTTPException(400, "Escolha o terceiro antes de liberar no portal.")
        if not any(x["ativo"] for x in PT.usuarios_do_terceiro(d["terceiro_id"])):
            raise HTTPException(400, f"{d.get('terceiro_nome') or 'Este terceiro'} ainda não tem acesso ao portal. Crie em ADM › Terceiros › Portal.")
        ja = d.get("canal") == "portal" and d.get("status") != "aberta"
        d["canal"] = "portal"
        if d.get("status") == "aberta":
            d["status"] = "aguardando"
        d["enviada_em"] = d.get("enviada_em") or agora()
        if not ja:
            _hist(d, q, f"Liberada no portal de {d.get('terceiro_nome') or 'terceiro'}")
        ST.salvar_demanda(did, d)
    if not ja:
        pz = d["prazo"]
        _no_ticket(did, d, f"🌐 DEM-{d['numero']} liberada no portal de {d.get('terceiro_nome')} · resposta até {pz[8:10]}/{pz[5:7]}"
                   + (f" às {d['prazo_hora']}" if d.get("prazo_hora") else ""), q)
    return d


@router.post("/demandas/{did}/portal")
async def portal_liberar(did: str, request: Request):
    u, p = _ctx(request, "demandas", "enviar demandas")
    liberar_portal(did, _quem(u))
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


def msg_portal(did: str, q: dict, texto: str, dir_: str, item_pid: str = "") -> dict:
    """Mensagem na conversa do portal. dir 'out' = a empresa escreveu · 'in' = o terceiro escreveu (conta como resposta)."""
    texto = str(texto or "").strip()[:4000]
    if not texto:
        raise HTTPException(400, "Escreva a mensagem.")
    with ST.trava:
        d = _pegar(did)
        if d.get("status") in ("concluida", "cancelada"):
            raise HTTPException(409, "Demanda encerrada.")
        m = {"id": _id(), "dir": dir_, "em": agora(), "por": q.get("nome") or q.get("login", ""), "login": q.get("login", ""), "texto": texto}
        if item_pid:
            m["pid"] = item_pid
        if dir_ == "in" and q.get("terceiro_nome"):
            m["empresa"] = q["terceiro_nome"]
        d.setdefault("portal_msgs", []).append(m)
        d["portal_msgs"] = d["portal_msgs"][-400:]
        if dir_ == "out":
            for x in d["portal_msgs"]:
                if x.get("dir") == "in":
                    x["lida"] = True
            _hist(d, q, "Mensagem ao terceiro pelo portal")
        ST.salvar_demanda(did, d)
    return d


@router.post("/demandas/{did}/portal-msg")
async def portal_mensagem(did: str, request: Request):
    u, p = _ctx(request, "demandas", "escrever ao terceiro")
    c = await request.json()
    q = _quem(u)
    d = msg_portal(did, q, c.get("texto"), "out")
    _no_ticket(did, d, f"💬 Para {d.get('terceiro_nome') or 'o terceiro'} (portal, DEM-{d['numero']}): {str(c.get('texto') or '')[:400]}", q)
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.get("/terceiros/{tid}/portal")
def portal_usuarios(tid: str, request: Request):
    _ctx(request)
    import portal_terceiros as PT
    return {"usuarios": PT.usuarios_do_terceiro(tid), "senha_inicial": PT.SENHA_INICIAL, "link": PT.link_portal()}


@router.post("/terceiros/{tid}/portal")
async def portal_novo_usuario(tid: str, request: Request):
    u, p = _ctx(request, "terceiros", "liberar acesso ao portal")
    c = await request.json()
    import portal_terceiros as PT
    usr = PT.criar_usuario(tid, str(c.get("login") or ""), str(c.get("nome") or ""), _quem(u))
    return {"ok": True, "usuario": usr, "senha_inicial": PT.SENHA_INICIAL, "usuarios": PT.usuarios_do_terceiro(tid)}


@router.put("/terceiros/{tid}/portal/{login}")
async def portal_editar_usuario(tid: str, login: str, request: Request):
    u, p = _ctx(request, "terceiros", "alterar acesso ao portal")
    c = await request.json()
    import portal_terceiros as PT
    PT.alterar_usuario(tid, login, c, _quem(u))
    return {"ok": True, "usuarios": PT.usuarios_do_terceiro(tid)}


# ── SERVIÇO: a demanda vira um ponto no WROUTER (pedido tipo serviço no ERP) ──
@router.post("/demandas/{did}/servico")
async def agendar_servico(did: str, request: Request):
    u, p = _ctx(request, "demandas", "agendar serviços")
    c = await request.json()
    q = _quem(u)
    d = _pegar(did)
    if d.get("servico_pedido_id") and (E.ST.dados["pedidos"].get(d["servico_pedido_id"]) or {}).get("status") not in ("cancelado", "entregue", None):
        raise HTTPException(409, "Esta demanda já tem um serviço em andamento no ERP.")
    if not d.get("cliente_id"):
        raise HTTPException(400, "Ligue a demanda a um cliente do ERP antes de agendar o serviço (o endereço vem do cadastro).")
    t = tipo_de(d.get("tipo"))
    stipo = str(c.get("servico_tipo") or t.get("servico") or "outro")
    data = _data(c.get("data"))
    corpo = {"tipo": "servico", "servico_tipo": stipo, "cliente_id": d["cliente_id"], "itens": c.get("itens") or [],
             "servico_desc": str(c.get("descricao") or d.get("titulo") or "").strip()[:500], "obs": f"DEM-{d['numero']} · {d.get('titulo') or ''}"[:300],
             "demanda_id": did, "demanda_numero": d["numero"], "confirmar": True}
    uerp = {"login": q["login"], "nome": q["nome"]}
    with E.ST.trava:
        tx = E.Tx(uerp)
        ped = E._novo_pedido(tx, uerp, {"campos": {}}, corpo)
        if data:
            if not ped.get("reservado") and ped.get("pendentes"):
                raise HTTPException(409, "Sem estoque para os itens do serviço. Agende pelo ERP quando houver saldo.")
            ped["agendamento"] = {"data": data, "janela": str(c.get("janela") or ""), "obs": str(c.get("obs_visita") or "")[:300]}
            ped["status"] = "agendado"
            E._hist(ped, uerp, f"Agendado para {data[8:10]}/{data[5:7]} (ADM · DEM-{d['numero']})")
            tx.put("pedidos", ped["id"], {k: v for k, v in ped.items() if k != "id"})
        tx.commit()
    with ST.trava:
        d = _pegar(did)
        d["servico_pedido_id"], d["servico_numero"] = ped["id"], ped.get("numero")
        _hist(d, q, f"Serviço {E.SERVICOS.get(stipo, 'Serviço')} criado no ERP: pedido #{ped.get('numero')}" + (f" para {data[8:10]}/{data[5:7]}" if data else " (a agendar)"))
        ST.salvar_demanda(did, d)
    _no_ticket(did, d, f"🔧 {E.SERVICOS.get(stipo, 'Serviço')} da DEM-{d['numero']} virou ponto no WROUTER: pedido #{ped.get('numero')}"
               + (f", visita em {data[8:10]}/{data[5:7]}" if data else " (a agendar no ERP)"), q)
    return {"ok": True, "pedido": {"id": ped["id"], "numero": ped.get("numero")}, "demanda": completo(did, ST.demandas[did])}


def servicos_mudaram(lista: list):
    """[ERP → ADM] Um pedido de serviço de uma demanda mudou de status (baixa no app do motorista, no ERP…)."""
    try:
        ST.carregar()
    except Exception as ex:  # noqa: BLE001
        print(f"[adm] servicos_mudaram: {ex}")
        return
    for pid, antes, ped in lista:
        did = ped.get("demanda_id")
        if not did or did not in ST.demandas or antes is None:   # pedido recém-criado pelo próprio ADM: já registrado lá
            continue
        st = ped.get("status")
        ult = (ped.get("tentativas") or [{}])[-1]
        rot = E.rotulo_servico(ped)
        if st == "entregue":
            txt = f"{rot} feito com SUCESSO" + (f" (acompanhado por {ult.get('recebedor')})" if ult.get("recebedor") else "")
        elif st == "reagendar" and antes in ("em_rota", "em_carga", "agendado"):
            txt = f"{rot} FALHOU" + (f": {ult.get('motivo')}" if ult.get("motivo") else "") + " — volta para reagendar"
        elif st == "em_rota":
            txt = f"{rot} saiu para o cliente (pedido #{ped.get('numero')})"
        elif st == "agendado" and antes != "agendado":
            ag = ped.get("agendamento") or {}
            txt = f"{rot} agendado" + (f" para {str(ag.get('data'))[8:10]}/{str(ag.get('data'))[5:7]}" if ag.get("data") else "")
        elif st == "cancelado":
            txt = f"{rot} cancelado no ERP"
        else:
            continue
        with ST.trava:
            d = _copia(ST.demandas[did])
            d.setdefault("servico_eventos", []).append({"em": agora(), "status": st, "texto": txt})
            _hist(d, SISTEMA, f"🔧 {txt}")
            try:
                ST.salvar_demanda(did, d)
            except Exception as ex:  # noqa: BLE001
                print(f"[adm] salvar evento do serviço: {ex}")
                continue
        _no_ticket(did, d, f"🔧 DEM-{d['numero']}: {txt}", SISTEMA)


# ══════════════════════════════════════════════════════════════════════════════
# TERCEIROS (cadastro do ERP, tipo prestador / fornecedor) e CONFIGURAÇÃO
# ══════════════════════════════════════════════════════════════════════════════
@router.post("/terceiros")
async def novo_terceiro(request: Request):
    return await _salvar_terceiro(request, None)


@router.put("/terceiros/{tid}")
async def editar_terceiro(tid: str, request: Request):
    return await _salvar_terceiro(request, tid)


async def _salvar_terceiro(request: Request, tid: str | None):
    u, p = _ctx(request, "terceiros", "cadastrar terceiros")
    c = await request.json()
    with E.ST.trava:
        atual = E.ST.dados["parceiros"].get(tid) if tid else None
        if tid and (not atual or atual.get("tipo") not in TIPOS_TERCEIRO):
            raise HTTPException(404, "Terceiro não encontrado.")
        dados = {k: c[k] for k in ("nome", "email", "telefone", "doc", "contato", "especialidade", "obs", "ativo", "endereco") if k in c}
        dados["tipo"] = (atual or {}).get("tipo") or (c.get("tipo") if c.get("tipo") in TIPOS_TERCEIRO else "prestador")
        if dados.get("email") and not _email_ok(dados["email"]):
            raise HTTPException(400, "E-mail inválido.")
        tid, d = E.gravar_parceiro(u, tid, dados, True)
    return {"ok": True, "terceiro": next(x for x in terceiros() if x["id"] == tid)}


@router.put("/config")
async def salvar_config(request: Request):
    u, p = _ctx(request, "configurar", "configurar o ADM")
    c = await request.json()
    with ST.trava:
        cfg = _copia(ST.config)
        if "tipos" in c:
            ts, ids = [], set()
            for t in c["tipos"] or []:
                nome = str(t.get("nome") or "").strip()[:80]
                if not nome:
                    continue
                tid = re.sub(r"[^a-z0-9]+", "_", str(t.get("id") or nome).lower()).strip("_")[:30] or _id()[:6]
                while tid in ids:
                    tid += "_"
                ids.add(tid)
                ts.append({"id": tid, "nome": nome, "prazo_dias": max(0, min(E._int(t.get("prazo_dias"), 5), 120)),
                           "servico": t.get("servico") if t.get("servico") in E.SERVICOS else "outro",
                           "modelo": t.get("modelo") if t.get("modelo") in ("laudo", "servico", "peca", "generico") else "generico",
                           "texto": str(t.get("texto") or "")[:3000], "ativo": t.get("ativo", True) is not False})
            if not ts:
                raise HTTPException(400, "Deixe ao menos um tipo de demanda.")
            cfg["tipos"] = ts
        for k in ("lembrete_auto",):
            if k in c:
                cfg[k] = bool(c[k])
        for k, lo, hi in (("lembrete_dias_antes", 0, 30), ("lembrete_vencida_cada_dias", 1, 30)):
            if k in c:
                cfg[k] = max(lo, min(E._int(c[k]), hi))
        if "assinatura" in c:
            cfg["assinatura"] = str(c.get("assinatura") or "")[:1500]
        if "copia_para" in c:
            cc = ", ".join(x.strip() for x in re.split(r"[,;]", str(c.get("copia_para") or "")) if x.strip())
            if cc and not all(_email_ok(x) for x in cc.split(", ")):
                raise HTTPException(400, "E-mail de cópia inválido.")
            cfg["copia_para"] = cc
        ST.salvar_config(cfg)
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
# PONTE COM O CX — cada passo da demanda vira registro no chamado do cliente
# ══════════════════════════════════════════════════════════════════════════════
def pids_da_demanda(d: dict) -> list[str]:
    out = [d["pedido_id"]] if d.get("pedido_id") else []
    for it in d.get("itens") or []:
        if it.get("pid") and it["pid"] not in out:
            out.append(it["pid"])
    return out


def no_cliente(d: dict, texto: str, q: dict, pids: list | None = None):
    """HISTÓRICO DO CLIENTE: todo passo da demanda vira NOTA INTERNA no pedido do ERP (ponto de contato ADM).
    Do pedido ela chega sozinha aos chamados abertos do CX — menos quando a demanda já é de um chamado
    (aí o _no_ticket grava nele, sem repetir). Nunca derruba quem chamou."""
    pids = [p for p in (pids_da_demanda(d) if pids is None else pids) if p in E.ST.dados["pedidos"]]
    if not pids:
        return

    def fazer():
        try:
            quem = {"login": f"adm:{q.get('login') or 'adm'}", "nome": q.get("nome") or "ADM"}
            with E.ST.trava:
                tx = E.Tx(quem)
                for pid in pids:
                    ped = tx.get("pedidos", pid)
                    if not ped:
                        continue
                    ped.setdefault("historico", []).append({"em": agora(), "por": quem["login"], "evento": f"[ADM] {texto}"[:600],
                                                            "interno": True, "adm": f"DEM-{d.get('numero')}", **({"sem_ticket": True} if d.get("ticket_id") else {})})
                    tx.put("pedidos", pid, ped)
                tx.commit()
        except Exception as ex:  # noqa: BLE001
            print(f"[adm] não registrou no histórico do pedido: {ex}")
    banco.thread(fazer)


def _no_ticket(did: str, d: dict, texto: str, q: dict, pids: list | None = None):
    no_cliente(d, texto, q, pids)
    tid = d.get("ticket_id")
    if not tid:
        return
    snap = {"id": did, "numero": d.get("numero"), "titulo": d.get("titulo"), "terceiro": d.get("terceiro_nome") or "",
            "status": d.get("status"), "status_rot": STATUS.get(d.get("status"), ""), "prazo": d.get("prazo") or "",
            "resultado": d.get("resultado") or "", "situacao": situacao_prazo(d), "atualizado_em": agora()}

    def fazer():
        try:
            import tickets as T
            me = {"nome": q.get("nome") or "ADM", "usuario": q.get("login") or "adm"}

            def fn(s):
                lst = [x for x in s.get("demandas_ext") or [] if x.get("id") != did]
                s["demandas_ext"] = lst + [snap]
                T._coment(s, me, texto, interno=True, tipo="pendencia")
            T._mutar_sol(tid, fn, me, interacao=False)
        except Exception as ex:  # noqa: BLE001
            print(f"[adm] não registrou no ticket {tid}: {ex}")
    banco.thread(fazer)


def demandas_do_ticket(tid: str) -> list[dict]:
    try:
        ST.carregar()
    except Exception:  # noqa: BLE001
        return []
    return [resumo(k, v) for k, v in ST.demandas.items() if v.get("ticket_id") == tid]


# ══════════════════════════════════════════════════════════════════════════════
# PDF DA DEMANDA (reportlab, grátis) — vai anexo no e-mail
# ══════════════════════════════════════════════════════════════════════════════
def pdf_demanda(d: dict) -> bytes:
    import pedido_pdf as P
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    t = tipo_de(d.get("tipo"))
    empresa = E.ST.config.get("empresa") or ""
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=1.6 * cm, rightMargin=1.6 * cm, topMargin=1.4 * cm, bottomMargin=1.4 * cm,
                            title=f"DEM-{d.get('numero')} {t.get('nome')}", author=empresa)
    s_rot = ParagraphStyle("r", fontName="Helvetica-Bold", fontSize=8, leading=10, textColor=P.CINZA)
    s_txt = ParagraphStyle("x", fontName="Helvetica", fontSize=10.5, leading=14.5, textColor=P.TINTA)
    s_sub = ParagraphStyle("s", fontName="Helvetica", fontSize=9, leading=12, textColor=P.CINZA)
    s_tit = ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=17, leading=21, textColor=P.TINTA)
    esc = P._esc
    el = []
    cab = Table([[Paragraph(f"<b>{esc(empresa)}</b>", ParagraphStyle("e", fontName="Helvetica-Bold", fontSize=13, textColor=P.DESTAQUE)),
                  Paragraph(f"<b>DEM-{esc(d.get('numero'))}</b>", ParagraphStyle("n", fontName="Helvetica", fontSize=13, alignment=2, textColor=P.TINTA))]],
                colWidths=[10 * cm, 7.8 * cm])
    cab.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, 0), 1.2, P.DESTAQUE), ("BOTTOMPADDING", (0, 0), (-1, -1), 8)]))
    el += [cab, Spacer(1, 10), Paragraph(esc(str(t.get("nome") or "Demanda").upper()), s_tit)]
    if d.get("titulo") and d["titulo"] != t.get("nome"):
        el += [Paragraph(esc(d["titulo"]), s_txt)]
    el += [Spacer(1, 8)]
    pr = d.get("prazo") or ""
    info = [[Paragraph("EMITIDA EM", s_rot), Paragraph("PRAZO PARA RESPOSTA", s_rot), Paragraph("DESTINATÁRIO", s_rot)],
            [Paragraph(P.data_br(d.get("criado_em")), s_txt), Paragraph(f"<b>{P.data_br(pr)}</b>" if pr else "—", s_txt),
             Paragraph(esc(d.get("terceiro_nome") or d.get("terceiro_email") or "—"), s_txt)]]
    ti = Table(info, colWidths=[5.9 * cm] * 3)
    ti.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F9FAFB")), ("BOX", (0, 0), (-1, -1), 0.6, P.LINHA),
                            ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    el += [ti, Spacer(1, 12)]
    cli = E.ST.dados["parceiros"].get(d.get("cliente_id") or "") or {}
    if d.get("cliente_nome") or cli:
        linhas = [f"<b>{esc(d.get('cliente_nome') or cli.get('nome'))}</b>" + (f" · código {esc(d.get('cliente_codigo'))}" if d.get("cliente_codigo") else "")]
        if cli.get("telefone") or d.get("cliente_telefone"):
            linhas.append(f"Telefone: {esc(cli.get('telefone') or d.get('cliente_telefone'))}")
        if cli.get("endereco"):
            linhas.append(f"Endereço: {esc(P.endereco_txt(cli.get('endereco')))}")
        el += [Paragraph("CLIENTE", s_rot), Spacer(1, 3)] + [Paragraph(x, s_txt) for x in linhas] + [Spacer(1, 10)]
    ped = E.ST.dados["pedidos"].get(d.get("pedido_id") or "") or {}
    if d.get("produto") or ped:
        el += [Paragraph("PRODUTO" + (f" · PEDIDO #{esc(ped.get('numero'))}" if ped else ""), s_rot), Spacer(1, 3)]
        if ped.get("itens"):
            dados = [["Produto", "Código", "Qtd"]] + [[Paragraph(esc((E.ST.dados["produtos"].get(i.get("produto_id")) or {}).get("nome", "Produto")), s_txt),
                                                      esc((E.ST.dados["produtos"].get(i.get("produto_id")) or {}).get("sku", "")), str(i.get("qtd") or 0)]
                                                     for i in ped["itens"]]
            tt = Table(dados, colWidths=[11.3 * cm, 4 * cm, 2.5 * cm], repeatRows=1)
            tt.setStyle(TableStyle([("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 9.5), ("TEXTCOLOR", (0, 0), (-1, 0), P.CINZA),
                                    ("LINEBELOW", (0, 0), (-1, 0), 0.8, P.TINTA), ("LINEBELOW", (0, 1), (-1, -1), 0.4, P.LINHA), ("ALIGN", (2, 0), (-1, -1), "RIGHT")]))
            el += [tt]
            if ped.get("criado_em"):
                el += [Paragraph(f"Compra em {P.data_br(ped.get('criado_em'))}" + (f" · NF {esc((ped.get('nf') or {}).get('numero'))}" if (ped.get("nf") or {}).get("numero") else ""), s_sub)]
        if d.get("produto"):
            el += [Paragraph(esc(d["produto"]), s_txt)]
        el += [Spacer(1, 10)]
    el += [Paragraph("SOLICITAÇÃO", s_rot), Spacer(1, 3)]
    for par in str(d.get("descricao") or t.get("texto") or "").split("\n"):
        el += [Paragraph(esc(par) or "&nbsp;", s_txt)]
    modelo = t.get("modelo") or "generico"
    campos = {"laudo": ["Data da análise", "Parecer: (  ) PROCEDENTE   (  ) IMPROCEDENTE", "Causa / justificativa técnica", "", "Providência recomendada",
                        "Responsável técnico / assinatura"],
              "servico": ["Data e horário confirmados", "Profissional / equipe", "Observações", "Assinatura"],
              "peca": ["Peça / código", "Data de envio", "Previsão de chegada", "Rastreio / transportadora", "Assinatura"],
              "generico": ["Resposta", "", "Data", "Assinatura"]}[modelo]
    el += [Spacer(1, 14), Paragraph("PARA PREENCHIMENTO DO RESPONSÁVEL (ou responda ao e-mail)", s_rot), Spacer(1, 4)]
    tc = Table([[Paragraph(esc(c), s_sub) if c else ""] for c in campos], colWidths=[17.8 * cm], rowHeights=[0.95 * cm] * len(campos))
    tc.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.8, P.LINHA), ("INNERGRID", (0, 0), (-1, -1), 0.4, P.LINHA), ("VALIGN", (0, 0), (-1, -1), "TOP")]))
    el += [tc, Spacer(1, 16),
           Paragraph(f"Responda mantendo o código <b>[DEM-{esc(d.get('numero'))}]</b> no assunto do e-mail. Prazo: <b>{P.data_br(pr)}</b>." if pr else "", s_sub),
           Paragraph(f"Emitido em {P.data_br(agora())} {agora()[11:16]} · {esc(empresa)}", s_sub)]
    doc.build(el)
    return buf.getvalue()


# ══════════════════════════════════════════════════════════════════════════════
# E-MAIL — Gmail API (HTTPS · grátis). Conectar conta Google uma vez; o hub guarda o refresh token.
# ══════════════════════════════════════════════════════════════════════════════
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
_tokens: dict = {}   # empresa → {"access": str, "ate": float}


def _app_oauth() -> tuple[str, str]:
    cid = os.environ.get("GOOGLE_CLIENT_ID", "").strip() or str((ST.conta.get("app") or {}).get("client_id") or "")
    sec = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip() or str((ST.conta.get("app") or {}).get("client_secret") or "")
    return cid, sec


def email_conectado() -> str:
    return str(ST.conta.get("email") or "")


def _redirect(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}/api/adm/email/oauth"


def email_status(request: Request | None = None) -> dict:
    cid, sec = _app_oauth()
    return {"conectado": bool(ST.conta.get("refresh") and ST.conta.get("email")), "email": email_conectado(),
            "app_configurado": bool(cid and sec), "app_origem": "render" if os.environ.get("GOOGLE_CLIENT_ID") else "painel" if cid else "",
            "client_id": cid[:24] + "…" if cid else "", "conectado_em": ST.conta.get("conectado_em") or "", "conectado_por": ST.conta.get("conectado_por") or "",
            "redirect": _redirect(request) if request else "", "ultima_sinc": ST.conta.get("ultima_sinc") or "", "erro": ST.conta.get("erro") or ""}


def _token() -> str:
    eid = banco.empresa_atual()
    tk = _tokens.get(eid)
    if tk and tk["ate"] > time.time() + 60:
        return tk["access"]
    ref = ST.conta.get("refresh")
    if not ref:
        raise HTTPException(409, "E-mail não conectado. Vá em ADM › E-mail e toque em Conectar conta Google.")
    cid, sec = _app_oauth()
    import httpx
    r = httpx.post(GOOGLE_TOKEN, data={"client_id": cid, "client_secret": sec, "refresh_token": ref, "grant_type": "refresh_token"}, timeout=20)
    if r.status_code != 200:
        msg = (r.json() if r.headers.get("content-type", "").startswith("application/json") else {}).get("error", r.text[:120])
        with ST.trava:
            conta = dict(ST.conta)
            conta["erro"] = f"Google recusou o acesso ({msg}). Conecte a conta de novo."
            try:
                ST.salvar_conta(conta)
            except Exception:  # noqa: BLE001
                pass
        raise HTTPException(502, f"O Google recusou o acesso ao e-mail ({msg}). Conecte a conta de novo em ADM › E-mail.")
    j = r.json()
    _tokens[eid] = {"access": j["access_token"], "ate": time.time() + int(j.get("expires_in") or 3000)}
    return j["access_token"]


def _gmail(metodo: str, caminho: str, **kw):
    import httpx
    r = httpx.request(metodo, GMAIL + caminho, headers={"Authorization": f"Bearer {_token()}"}, timeout=30, **kw)
    if r.status_code >= 400:
        raise HTTPException(502, f"Gmail respondeu {r.status_code}: {r.text[:200]}")
    return r.json() if r.content else {}


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def gmail_enviar(para: str, assunto: str, texto: str, anexos: list | None = None, cc: str = "", thread_id: str = "",
                 responder_id: str = "", referencias: str = "") -> dict:
    """Envia pelo Gmail conectado. anexos = [(nome, bytes, mime)]. Responder: thread_id + Message-ID original."""
    if not email_conectado():
        raise HTTPException(409, "E-mail não conectado. Vá em ADM › E-mail e toque em Conectar conta Google.")
    m = EmailMessage()
    m["To"] = para
    if cc:
        m["Cc"] = cc
    m["From"] = email_conectado()
    m["Subject"] = assunto
    if responder_id:
        m["In-Reply-To"] = responder_id
        m["References"] = (referencias + " " + responder_id).strip()
    m.set_content(texto)
    for nome, dados, mime in anexos or []:
        ma, mi = (mime or "application/octet-stream").split("/", 1)
        m.add_attachment(dados, maintype=ma, subtype=mi, filename=nome)
    corpo = {"raw": _b64u(m.as_bytes())}
    if thread_id:
        corpo["threadId"] = thread_id
    return _gmail("POST", "/messages/send", json=corpo)


def _cab(msg: dict, nome: str) -> str:
    return next((h.get("value", "") for h in (msg.get("payload") or {}).get("headers") or [] if h.get("name", "").lower() == nome.lower()), "")


def _partes(p: dict, out: dict):
    mime = p.get("mimeType", "")
    corpo = p.get("body") or {}
    if p.get("filename") and corpo.get("attachmentId"):
        out["anexos"].append({"id": corpo["attachmentId"], "nome": p["filename"], "mime": mime, "tamanho": corpo.get("size") or 0})
    elif mime == "text/plain" and corpo.get("data") and not out["texto"]:
        out["texto"] = _unb64u(corpo["data"]).decode("utf-8", "replace")
    elif mime == "text/html" and corpo.get("data") and not out["html"]:
        out["html"] = _unb64u(corpo["data"]).decode("utf-8", "replace")
    for sp in p.get("parts") or []:
        _partes(sp, out)


def _html_para_texto(h: str) -> str:
    h = re.sub(r"(?is)<(script|style).*?</\1>", "", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", h)
    return _html.unescape(re.sub(r"<[^>]+>", "", h)).strip()


def _sem_citacao(t: str) -> str:
    """Só o que a pessoa escreveu (corta o e-mail citado abaixo)."""
    linhas = []
    for ln in t.splitlines():
        if ln.startswith(">") or re.match(r"^\s*(Em .+escreveu:|On .+wrote:|-----Original Message-----|De: .+)$", ln):
            break
        linhas.append(ln)
    return "\n".join(linhas).strip() or t.strip()


def _resumo_msg(msg: dict) -> dict:
    de = _cab(msg, "From")
    nome, end = email.utils.parseaddr(de)
    try:
        dt = email.utils.parsedate_to_datetime(_cab(msg, "Date"))
        em = dt.astimezone(E.FUSO).strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:  # noqa: BLE001
        em = datetime.fromtimestamp(int(msg.get("internalDate") or 0) / 1000, E.FUSO).strftime("%Y-%m-%dT%H:%M:%S")
    assunto = _cab(msg, "Subject")
    dem = _demanda_do_email(msg.get("threadId") or "", assunto)
    return {"id": msg.get("id"), "thread": msg.get("threadId"), "de": de, "de_nome": nome or end, "de_email": end.lower(), "para": _cab(msg, "To"),
            "assunto": assunto, "em": em, "trecho": _html.unescape(msg.get("snippet") or ""), "lida": "UNREAD" not in (msg.get("labelIds") or []),
            "enviada": "SENT" in (msg.get("labelIds") or []), "demanda": dem}


def _demanda_do_email(thread: str, assunto: str) -> dict | None:
    m = re.search(r"\[?DEM-(\d+)\]?", assunto or "", re.I)
    for k, d in ST.demandas.items():
        if (thread and d.get("gmail_thread") == thread) or (m and str(d.get("numero")) == m.group(1)):
            return {"id": k, "numero": d.get("numero"), "status": d.get("status")}
    return None


def caixa(pasta: str = "entrada", q: str = "", pagina: str = "") -> dict:
    filtro = {"entrada": "in:inbox", "enviados": "in:sent", "demandas": "subject:DEM-", "nao_lidos": "in:inbox is:unread"}.get(pasta, "in:inbox")
    lst = _gmail("GET", "/messages", params={"q": f"{filtro} {q}".strip(), "maxResults": 25, **({"pageToken": pagina} if pagina else {})})
    out = []
    for it in lst.get("messages") or []:
        msg = _gmail("GET", f"/messages/{it['id']}", params=[("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "To"),
                                                               ("metadataHeaders", "Subject"), ("metadataHeaders", "Date")])
        out.append(_resumo_msg(msg))
    return {"mensagens": out, "proxima": lst.get("nextPageToken") or "", "total_estimado": lst.get("resultSizeEstimate") or 0}


def ler_msg(mid: str, marcar_lida: bool = True) -> dict:
    msg = _gmail("GET", f"/messages/{mid}", params={"format": "full"})
    partes = {"texto": "", "html": "", "anexos": []}
    _partes(msg.get("payload") or {}, partes)
    if marcar_lida and "UNREAD" in (msg.get("labelIds") or []):
        try:
            _gmail("POST", f"/messages/{mid}/modify", json={"removeLabelIds": ["UNREAD"]})
        except HTTPException:
            pass
    texto = partes["texto"] or _html_para_texto(partes["html"])
    return {**_resumo_msg(msg), "texto": texto, "resposta": _sem_citacao(texto), "anexos": partes["anexos"], "cc": _cab(msg, "Cc"),
            "message_id": _cab(msg, "Message-ID") or _cab(msg, "Message-Id"), "referencias": _cab(msg, "References")}


def sincronizar(forcar: bool = False) -> int:
    """Lê as respostas novas das conversas das demandas e registra na demanda (no prazo / fora do prazo)."""
    if not email_conectado() or not ST.conta.get("refresh"):
        return 0
    if not forcar and time.time() - ST.ultima_sinc < 120:
        return 0
    ST.ultima_sinc = time.time()
    novos = 0
    abertas = {k: d for k, d in ST.demandas.items() if d.get("gmail_thread") and d.get("status") not in ("cancelada",)}
    vistos_thread = set()
    for did, d0 in abertas.items():
        th = d0["gmail_thread"]
        if th in vistos_thread:
            continue
        vistos_thread.add(th)
        try:
            t = _gmail("GET", f"/threads/{th}", params={"format": "full"})
        except HTTPException as ex:
            print(f"[adm] thread {th}: {ex.detail}")
            continue
        ja = {m.get("id") for m in d0.get("mensagens") or []}
        for msg in t.get("messages") or []:
            if msg.get("id") in ja or "SENT" in (msg.get("labelIds") or []):
                continue
            partes = {"texto": "", "html": "", "anexos": []}
            _partes(msg.get("payload") or {}, partes)
            r = _resumo_msg(msg)
            texto = _sem_citacao(partes["texto"] or _html_para_texto(partes["html"]))
            with ST.trava:
                d = _copia(ST.demandas[did])
                d.setdefault("mensagens", []).append({"id": r["id"], "dir": "in", "em": r["em"], "de": r["de"], "assunto": r["assunto"],
                                                      "texto": texto[:6000], "anexos": [{"id": a["id"], "nome": a["nome"]} for a in partes["anexos"]], "lida": False})
                if d.get("status") not in ("concluida", "cancelada"):
                    registrar_resposta(d, {"nome": r["de_nome"]}, texto, "e-mail", r["em"])
                ST.salvar_demanda(did, d)
            novos += 1
            _no_ticket(did, d, f"📧 {d.get('terceiro_nome') or r['de_nome']} respondeu a DEM-{d['numero']} por e-mail: {texto[:400]}", SISTEMA)
    with ST.trava:
        conta = dict(ST.conta)
        conta["ultima_sinc"] = agora()
        conta.pop("erro", None)
        try:
            ST.salvar_conta(conta)
        except Exception:  # noqa: BLE001
            pass
    return novos


def lembretes() -> int:
    """Lembrete automático por e-mail: X dias antes de vencer e, vencida, a cada N dias (na mesma conversa)."""
    if not ST.config.get("lembrete_auto") or not email_conectado():
        return 0
    n = 0
    antes = int(ST.config.get("lembrete_dias_antes") or 1)
    cada = max(1, int(ST.config.get("lembrete_vencida_cada_dias") or 1))
    dia = hoje()
    for did, d0 in list(ST.demandas.items()):
        if d0.get("status") != "aguardando" or not d0.get("prazo") or not _email_ok(d0.get("terceiro_email")) or d0.get("canal") == "portal":
            continue
        falta = _dias(dia, d0["prazo"])
        ult = max((x.get("em", "")[:10] for x in d0.get("lembretes") or []), default="")
        if falta > antes or ult == dia:
            continue
        if falta < 0 and ult and _dias(ult, dia) < cada:
            continue
        if 0 <= falta and any(x.get("tipo") == "antes" for x in d0.get("lembretes") or []):
            continue
        tipo = "antes" if falta >= 0 else "vencida"
        assunto = f"[DEM-{d0['numero']}] Lembrete: " + ("prazo vence " + ("hoje" if falta == 0 else f"em {falta} dia(s)") if falta >= 0 else f"prazo VENCIDO há {-falta} dia(s)")
        texto = (f"Olá,\n\nEste é um lembrete da solicitação DEM-{d0['numero']} ({tipo_de(d0.get('tipo')).get('nome')}"
                 + (f" — cliente {d0.get('cliente_nome')}" if d0.get("cliente_nome") else "") + f").\nPrazo de resposta: {d0['prazo'][8:10]}/{d0['prazo'][5:7]}/{d0['prazo'][:4]}"
                 + (" — já está VENCIDO." if falta < 0 else ".") + "\n\nPor favor, responda a este e-mail."
                 + (f"\n\n{ST.config.get('assinatura')}" if ST.config.get("assinatura") else ""))
        try:
            r = gmail_enviar(d0["terceiro_email"], assunto, texto, thread_id=d0.get("gmail_thread") or "")
        except HTTPException as ex:
            print(f"[adm] lembrete DEM-{d0.get('numero')}: {ex.detail}")
            continue
        with ST.trava:
            d = _copia(ST.demandas[did])
            d.setdefault("lembretes", []).append({"em": agora(), "tipo": tipo, "para": d["terceiro_email"]})
            d.setdefault("mensagens", []).append({"id": r.get("id"), "dir": "out", "em": agora(), "de": email_conectado(), "para": d["terceiro_email"],
                                                  "assunto": assunto, "texto": texto, "auto": True})
            d["gmail_thread"] = d.get("gmail_thread") or r.get("threadId") or ""
            _hist(d, SISTEMA, f"Lembrete automático enviado ({'antes de vencer' if tipo == 'antes' else 'prazo vencido'})")
            ST.salvar_demanda(did, d)
        n += 1
    return n


# ── vigia: a cada 10 min (enquanto o Render está acordado) lê respostas e manda lembretes ──
def _ligar_vigia():
    if ST.vigia or os.environ.get("ADM_SEM_VIGIA"):
        return
    ST.vigia = True

    def laco():
        while True:
            time.sleep(600)
            try:
                if ST.pronto and email_conectado():
                    sincronizar(forcar=True)
                    lembretes()
            except Exception as ex:  # noqa: BLE001
                print(f"[adm] vigia: {ex}")
    banco.thread(laco)


# ── rotas do e-mail ──
@router.get("/email/status")
def rota_status(request: Request):
    _ctx(request)
    return email_status(request)


@router.put("/email/app")
async def rota_app(request: Request):
    """Client ID e Client Secret do Google Cloud (se não estiverem no Render como GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET)."""
    u, p = _ctx(request, "email", "configurar o e-mail")
    c = await request.json()
    cid, sec = str(c.get("client_id") or "").strip(), str(c.get("client_secret") or "").strip()
    if not cid.endswith(".apps.googleusercontent.com"):
        raise HTTPException(400, "O Client ID termina com .apps.googleusercontent.com — copie do Google Cloud › Credenciais.")
    if len(sec) < 10:
        raise HTTPException(400, "Cole o Client Secret (chave secreta do cliente).")
    with ST.trava:
        conta = dict(ST.conta)
        conta["app"] = {"client_id": cid, "client_secret": sec, "em": agora(), "por": u.get("login", "")}
        ST.salvar_conta(conta)
    return {"ok": True, "email": email_status(request)}


def _estado_oauth(u: dict) -> str:
    corpo = f"{banco.empresa_atual()}|{u.get('login', '')}|{int(time.time())}"
    return _b64u(corpo.encode()) + "." + acesso._assinar("adm-oauth:" + corpo)[:32]


def _ler_estado(st: str) -> dict | None:
    try:
        a, b = st.split(".", 1)
        corpo = _unb64u(a).decode()
        if not hmac.compare_digest(acesso._assinar("adm-oauth:" + corpo)[:32], b):
            return None
        eid, login, ts = corpo.split("|")
        if time.time() - int(ts) > 900:
            return None
        return {"empresa": eid, "login": login}
    except Exception:  # noqa: BLE001
        return None


@router.get("/email/conectar")
def rota_conectar(request: Request):
    u, p = _ctx(request, "email", "conectar o e-mail")
    cid, sec = _app_oauth()
    if not (cid and sec):
        raise HTTPException(409, "Falta o Client ID e o Client Secret do Google Cloud (ADM › E-mail › passo 1).")
    q = {"client_id": cid, "redirect_uri": _redirect(request), "response_type": "code", "scope": SCOPE, "access_type": "offline",
         "prompt": "consent", "include_granted_scopes": "true", "state": _estado_oauth(u)}
    return {"url": GOOGLE_AUTH + "?" + urlencode(q)}


_FIM = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>E-mail · ADM</title>
<body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#05060a;color:#eef0f5;font:15px Inter,system-ui,sans-serif">
<div style="text-align:center;max-width:420px;padding:24px"><div style="font-size:2.6rem">{ico}</div><h2 style="font-weight:600;margin:10px 0 6px">{tit}</h2>
<p style="color:#a3a9b8;line-height:1.6">{txt}</p><p><a href="/m/adm#email" style="color:#e8b33d">Voltar ao ADM</a></p></div>
<script>try{{if(window.opener){{window.opener.postMessage({{adm_email:{ok}}},"*");setTimeout(function(){{window.close()}},1800)}}}}catch(e){{}}</script>"""


@router.get("/email/oauth")
def rota_oauth(request: Request, code: str = "", state: str = "", error: str = ""):
    u, p = _ctx(request, "email", "conectar o e-mail")
    if error:
        return HTMLResponse(_FIM.format(ico="✋", tit="Conexão cancelada", txt=f"O Google respondeu: {_html.escape(error)}.", ok="false"))
    est = _ler_estado(state)
    if not est or est["login"] != u.get("login") or est["empresa"] != banco.empresa_atual():
        return HTMLResponse(_FIM.format(ico="⚠️", tit="Link expirado", txt="Volte ao ADM e toque em Conectar de novo.", ok="false"), status_code=400)
    cid, sec = _app_oauth()
    import httpx
    r = httpx.post(GOOGLE_TOKEN, data={"code": code, "client_id": cid, "client_secret": sec, "redirect_uri": _redirect(request),
                                       "grant_type": "authorization_code"}, timeout=20)
    if r.status_code != 200:
        return HTMLResponse(_FIM.format(ico="⚠️", tit="O Google não liberou", txt=_html.escape(r.text[:200]), ok="false"), status_code=400)
    j = r.json()
    if not j.get("refresh_token"):
        return HTMLResponse(_FIM.format(ico="⚠️", tit="Sem permissão permanente",
                                        txt="O Google não mandou o acesso permanente. Remova o app em myaccount.google.com › Segurança › Apps de terceiros e conecte de novo.",
                                        ok="false"), status_code=400)
    _tokens[banco.empresa_atual()] = {"access": j["access_token"], "ate": time.time() + int(j.get("expires_in") or 3000)}
    with ST.trava:
        conta = dict(ST.conta)
        conta.update(refresh=j["refresh_token"], conectado_em=agora(), conectado_por=u.get("nome") or u.get("login"))
        conta.pop("erro", None)
        ST.conta = conta
    try:
        perfil = _gmail("GET", "/profile")
    except HTTPException as ex:
        return HTMLResponse(_FIM.format(ico="⚠️", tit="Conectou, mas o Gmail não respondeu", txt=_html.escape(str(ex.detail)), ok="false"), status_code=502)
    with ST.trava:
        conta = dict(ST.conta)
        conta["email"] = perfil.get("emailAddress") or ""
        ST.salvar_conta(conta)
    return HTMLResponse(_FIM.format(ico="✅", tit="E-mail conectado", txt=f"{_html.escape(conta['email'])} agora envia e recebe pelo ADM.", ok="true"))


@router.post("/email/desconectar")
def rota_desconectar(request: Request):
    u, p = _ctx(request, "email", "desconectar o e-mail")
    with ST.trava:
        conta = {k: v for k, v in ST.conta.items() if k == "app"}
        ref = ST.conta.get("refresh")
        ST.salvar_conta(conta)
    _tokens.pop(banco.empresa_atual(), None)
    if ref:
        try:
            import httpx
            httpx.post("https://oauth2.googleapis.com/revoke", data={"token": ref}, timeout=10)
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "email": email_status(request)}


@router.get("/email/caixa")
def rota_caixa(request: Request, pasta: str = "entrada", q: str = "", pagina: str = ""):
    _ctx(request, "email", "usar o e-mail")
    return caixa(pasta, q[:200], pagina[:200])


@router.get("/email/msg/{mid}")
def rota_msg(mid: str, request: Request):
    _ctx(request, "email", "usar o e-mail")
    return ler_msg(mid)


@router.get("/email/msg/{mid}/anexo/{aid}")
def rota_anexo(mid: str, aid: str, request: Request, nome: str = "anexo", mime: str = "application/octet-stream"):
    _ctx(request)
    j = _gmail("GET", f"/messages/{mid}/attachments/{aid}")
    nome = re.sub(r'[\r\n"]', "", nome)[:120] or "anexo"
    return Response(_unb64u(j.get("data") or ""), media_type=mime if re.fullmatch(r"[\w.+-]+/[\w.+-]+", mime) else "application/octet-stream",
                    headers={"Content-Disposition": f'inline; filename="{nome}"'})


@router.post("/email/enviar")
async def rota_enviar(request: Request):
    """Escrever / responder. Se veio de uma demanda (ou responde uma conversa dela), fica registrado nela."""
    u, p = _ctx(request, "email", "enviar e-mails")
    c = await request.json()
    para = ", ".join(x.strip() for x in re.split(r"[,;]", str(c.get("para") or "")) if x.strip())
    cc = ", ".join(x.strip() for x in re.split(r"[,;]", str(c.get("cc") or "")) if x.strip())
    if not para or not all(_email_ok(x) for x in para.split(", ")) or (cc and not all(_email_ok(x) for x in cc.split(", "))):
        raise HTTPException(400, "Confira os e-mails de destino.")
    assunto, texto = str(c.get("assunto") or "").strip()[:300], str(c.get("texto") or "").strip()
    if not assunto or not texto:
        raise HTTPException(400, "Preencha assunto e mensagem.")
    did = str(c.get("demanda_id") or "")
    d = ST.demandas.get(did) if did else None
    anexos = []
    if d and c.get("anexar_pdf"):
        anexos.append((f"DEM-{d['numero']}.pdf", pdf_demanda(d), "application/pdf"))
        if f"DEM-{d['numero']}" not in assunto:
            assunto = f"[DEM-{d['numero']}] {assunto}"
    orig = ler_msg(str(c["responder"]), marcar_lida=False) if c.get("responder") else None
    if ST.config.get("assinatura") and not c.get("sem_assinatura"):
        texto += f"\n\n{ST.config['assinatura']}"
    r = gmail_enviar(para, assunto, texto, anexos=anexos, cc=cc, thread_id=(orig or {}).get("thread") or (d or {}).get("gmail_thread") or "",
                     responder_id=(orig or {}).get("message_id") or "", referencias=(orig or {}).get("referencias") or "")
    if not d and orig and orig.get("demanda"):
        did, d = orig["demanda"]["id"], ST.demandas.get(orig["demanda"]["id"])
    if d:
        q = _quem(u)
        with ST.trava:
            d = _pegar(did)
            d["gmail_thread"] = d.get("gmail_thread") or r.get("threadId") or ""
            d.setdefault("mensagens", []).append({"id": r.get("id"), "dir": "out", "em": agora(), "de": email_conectado(), "para": para, "cc": cc,
                                                  "assunto": assunto, "texto": texto[:6000], "por": q["nome"], "anexos": [{"nome": a[0]} for a in anexos]})
            if d.get("status") == "aberta":
                d["status"] = "aguardando"
                d["enviada_em"] = agora()
            _hist(d, q, f"E-mail enviado para {para}")
            ST.salvar_demanda(did, d)
    return {"ok": True, "id": r.get("id"), "thread": r.get("threadId")}


@router.post("/email/msg/{mid}/demanda")
async def rota_gerar_demanda(mid: str, request: Request):
    """E-mail novo → GERA uma demanda (o remetente vira o terceiro se estiver cadastrado; a conversa fica ligada)."""
    u, p = _ctx(request, "demandas", "abrir demandas")
    c = await request.json()
    m = ler_msg(mid, marcar_lida=False)
    terc = next((t for t in terceiros() if t["email"].lower() == m["de_email"]), None)
    corpo = {"tipo": c.get("tipo") or "outro", "titulo": c.get("titulo") or m["assunto"], "descricao": c.get("descricao") or m["resposta"][:6000],
             "terceiro_id": c.get("terceiro_id") or (terc or {}).get("id") or "", "terceiro_email": c.get("terceiro_email") or m["de_email"],
             "cliente_id": c.get("cliente_id") or "", "pedido_id": c.get("pedido_id") or "", "prazo": c.get("prazo") or "",
             "ticket_id": c.get("ticket_id") or "", "produto": c.get("produto") or "", "origem": "email"}
    q = _quem(u)
    did, d = nova_demanda(q, corpo)
    with ST.trava:
        d = _pegar(did)
        d["gmail_thread"] = m["thread"]
        d["status"] = "aguardando"
        d["enviada_em"] = m["em"]
        d.setdefault("mensagens", []).append({"id": m["id"], "dir": "in", "em": m["em"], "de": m["de"], "assunto": m["assunto"],
                                              "texto": m["resposta"][:6000], "anexos": [{"id": a["id"], "nome": a["nome"]} for a in m["anexos"]], "lida": True})
        _hist(d, q, f"Gerada a partir do e-mail de {m['de_email']}")
        ST.salvar_demanda(did, d)
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.post("/email/msg/{mid}/vincular")
async def rota_vincular(mid: str, request: Request):
    """E-mail → liga numa demanda aberta (conta como resposta) e, se pedido, já DÁ BAIXA (SUCESSO / FALHOU)."""
    u, p = _ctx(request, "demandas", "baixar demandas")
    c = await request.json()
    did = str(c.get("demanda_id") or "")
    if did not in ST.demandas:
        raise HTTPException(404, "Demanda não encontrada.")
    m = ler_msg(mid, marcar_lida=False)
    q = _quem(u)
    with ST.trava:
        d = _pegar(did)
        if not any(x.get("id") == m["id"] for x in d.get("mensagens") or []):
            d.setdefault("mensagens", []).append({"id": m["id"], "dir": "in", "em": m["em"], "de": m["de"], "assunto": m["assunto"],
                                                  "texto": m["resposta"][:6000], "anexos": [{"id": a["id"], "nome": a["nome"]} for a in m["anexos"]], "lida": True})
        d["gmail_thread"] = d.get("gmail_thread") or m["thread"]
        if d.get("status") not in ("concluida", "cancelada"):
            registrar_resposta(d, {"nome": m["de_nome"]}, m["resposta"], "e-mail", m["em"])
        _hist(d, q, f"E-mail de {m['de_email']} ligado à demanda")
        ST.salvar_demanda(did, d)
    _no_ticket(did, d, f"📧 Resposta de {m['de_nome']} ligada à DEM-{d['numero']}: {m['resposta'][:300]}", q)
    if c.get("baixar") in RESULTADOS:
        concluir_demanda(did, q, c["baixar"], str(c.get("texto") or m["resposta"][:500]))
    return {"ok": True, "demanda": completo(did, ST.demandas[did])}


@router.post("/email/sincronizar")
def rota_sinc(request: Request):
    _ctx(request, "email", "usar o e-mail")
    n = sincronizar(forcar=True)
    lb = lembretes()
    return {"ok": True, "respostas": n, "lembretes": lb, "email": email_status(request)}
