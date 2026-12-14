"""
hub/erp.py — ERP · núcleo de Estoque, Pedidos, Logística e Retornos.
─────────────────────────────────────────────────────────────────────────────
Tudo gira em torno de um RAZÃO DE ESTOQUE: cada peça está sempre em um LOCAL,
e qualquer mudança de local vira um MOVIMENTO (kardex). Nada "some": a soma
de todos os locais de um produto fecha com tudo o que entrou.

  LOCAIS (saldo por produto)
    disponivel   pronto para vender
    reservado    separado para um pedido confirmado (ainda no depósito)
    transito     no caminhão (carga saiu)
    triagem      voltou (ausente não, esse volta p/ reservado) e aguarda inspeção
    assistencia  em recuperação interna
    at           na assistência técnica externa
    fornecedor   devolvido ao fornecedor (troca autorizada) aguardando reposição
    outlet       mercado / ponta de estoque (vendável com desconto)
    entregue     saiu definitivamente para o cliente      (acumulado)
    perdas       baixado como perda                       (acumulado)

  FLUXO DO PEDIDO
    rascunho → confirmado (reserva) → agendado → em_carga → em_rota
       → entregue
       → ausente   (volta ao depósito ainda reservado; reagendar = nova tentativa)
       → avaria    (o que chegou bom é entregue; o avariado vai p/ TRIAGEM e o
                    pedido fica com a reposição pendente para reenvio)
       → recusado  (tudo volta para TRIAGEM)
    cancelado em qualquer ponto antes da rota (libera a reserva).
    TROCA = pedido que leva itens novos e RECOLHE itens do cliente (→ triagem).

  TRIAGEM / RETORNOS — decide o destino de cada peça que voltou:
    estoque (novo) · mercado/outlet · assistência · AT · fornecedor · perdas
    e de assistência/AT/fornecedor ela pode voltar para estoque/outlet/perdas.

Firestore (projeto do FIRESTORE_CREDS), coleções próprias:
    erp_produtos  erp_parceiros  erp_saldos  erp_pedidos  erp_cargas
    erp_movimentos  erp_config/geral
Cota grátis: o hub é o único que escreve aqui, então mantém cache em memória;
ao acordar lê produtos/parceiros/saldos + pedidos/cargas dos últimos 120 dias
(e os abertos) + movimentos dos últimos 60 dias. Kardex antigo: sob demanda.
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, Response

import acesso
import banco

router = APIRouter(prefix="/api/erp")
log = logging.getLogger("erp")
MOD = "erp"

try:
    from zoneinfo import ZoneInfo
    FUSO = ZoneInfo("America/Sao_Paulo")
except Exception:  # noqa: BLE001
    FUSO = timezone(timedelta(hours=-3))

LOCAIS = ["disponivel", "reservado", "transito", "triagem", "assistencia", "at", "fornecedor", "outlet", "entregue", "perdas"]
EXTERNO = "externo"
DESTINOS = ["disponivel", "outlet", "assistencia", "at", "fornecedor", "perdas"]   # saídas da triagem
ORIGENS_DESTINO = ["triagem", "assistencia", "at", "fornecedor", "outlet"]
ABERTOS = ["rascunho", "confirmado", "agendado", "em_carga", "em_rota", "reagendar"]
CONFIG_PADRAO = {
    "empresa": "Minha Empresa",
    "rotulos": {"disponivel": "Estoque disponível", "reservado": "Reservado", "transito": "Em trânsito", "triagem": "Triagem",
                "assistencia": "Assistência (recuperação)", "at": "Assistência técnica (AT)", "fornecedor": "Fornecedor (troca autorizada)",
                "outlet": "Mercado / Outlet", "entregue": "Entregue", "perdas": "Perdas"},
    "janelas": ["Manhã", "Tarde", "Comercial"],
    "motivos_avaria": ["Transporte", "Embalagem", "Fabricação", "Manuseio", "Outro"],
    "motivos_ausencia": ["Cliente ausente", "Endereço não localizado", "Sem acesso", "Reagendado pelo cliente", "Outro"],
    "motivos_troca": ["Defeito", "Tamanho/modelo errado", "Arrependimento", "Avaria", "Outro"],
    "categorias": ["Geral"],
    "seq": {"pedido": 0, "carga": 0},
}


# ── SERVIÇO: pedido que vira ponto no WROUTER mas NÃO é entrega (montagem, laudo, visita, brinde, peça…).
#    Sem itens não mexe no estoque; com itens (ex.: kit de puxadores sem custo) dá baixa deles no SUCESSO.
#    Desfecho no app: SUCESSO (= "entregue" por dentro) ou FALHOU (= "ausente" por dentro: volta a reagendar).
SERVICOS = {"montagem": "Montagem", "laudo": "Laudo técnico", "visita": "Visita técnica", "brinde": "Entrega de brinde",
            "peca": "Envio de peça", "outro": "Serviço"}


def rotulo_servico(ped: dict) -> str:
    return SERVICOS.get(str(ped.get("servico_tipo") or ""), "Serviço") if ped.get("tipo") == "servico" else ""


def agora() -> str:
    return datetime.now(FUSO).strftime("%Y-%m-%dT%H:%M:%S")


def hoje() -> str:
    return datetime.now(FUSO).strftime("%Y-%m-%d")


def _id() -> str:
    return uuid.uuid4().hex[:12]


def _num(v, padrao=0.0) -> float:
    try:
        f = float(v)
        return f if f == f else padrao
    except (TypeError, ValueError):
        return padrao


def _int(v, padrao=0) -> int:
    return int(round(_num(v, padrao)))


# ══════════════════════════════════════════════════════════════════════════════
# ARMAZÉM EM MEMÓRIA + TRANSAÇÃO
# ══════════════════════════════════════════════════════════════════════════════
COLS = {"produtos": "erp_produtos", "parceiros": "erp_parceiros", "saldos": "erp_saldos",
        "pedidos": "erp_pedidos", "cargas": "erp_cargas", "movimentos": "erp_movimentos"}


class _Store:
    def __init__(self):
        self.trava = threading.RLock()
        self.pronto = False
        self.dados: dict[str, dict[str, dict]] = {k: {} for k in COLS}
        self.config: dict = {}
        self.carregado_em = 0.0

    def carregar(self):
        with self.trava:
            if self.pronto:
                return
            db = banco.db()
            T = banco.TIMEOUT
            for k in ("produtos", "parceiros", "saldos"):
                self.dados[k] = {d.id: d.to_dict() or {} for d in db.collection(COLS[k]).stream(timeout=T)}
            corte = (datetime.now(FUSO) - timedelta(days=120)).strftime("%Y-%m-%dT%H:%M:%S")
            ped = {d.id: d.to_dict() or {} for d in db.collection(COLS["pedidos"]).where("atualizado_em", ">=", corte).stream(timeout=T)}
            ped.update({d.id: d.to_dict() or {} for d in db.collection(COLS["pedidos"]).where("status", "in", ABERTOS).stream(timeout=T)})
            self.dados["pedidos"] = ped
            car = {d.id: d.to_dict() or {} for d in db.collection(COLS["cargas"]).where("atualizado_em", ">=", corte).stream(timeout=T)}
            car.update({d.id: d.to_dict() or {} for d in db.collection(COLS["cargas"]).where("status", "in", ["montando", "em_rota"]).stream(timeout=T)})
            self.dados["cargas"] = car
            corte_mov = (datetime.now(FUSO) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%S")
            self.dados["movimentos"] = {d.id: d.to_dict() or {} for d in db.collection(COLS["movimentos"]).where("em", ">=", corte_mov).stream(timeout=T)}
            snap = db.collection("erp_config").document("geral").get(timeout=T)
            cfg = snap.to_dict() if snap.exists else {}
            self.config = {**CONFIG_PADRAO, **(cfg or {})}
            self.config["rotulos"] = {**CONFIG_PADRAO["rotulos"], **(cfg or {}).get("rotulos", {})}
            self.config["seq"] = {**CONFIG_PADRAO["seq"], **(cfg or {}).get("seq", {})}
            self.pronto = True
            self.carregado_em = time.time()


ST = banco.por_empresa(_Store)   # um estado por empresa


class Tx:
    """Acumula mudanças, grava tudo num batch e só então aplica no cache.
    Se o Firestore falhar, o cache continua como estava (nada pela metade)."""

    def __init__(self, usuario: dict):
        self.u = usuario
        self.mud: dict[tuple[str, str], dict | None] = {}
        self.cfg: dict | None = None
        self.movs: list[dict] = []

    # leitura com sobreposição
    def get(self, col: str, i: str) -> dict | None:
        if (col, i) in self.mud:
            return self.mud[(col, i)]
        d = ST.dados[col].get(i)
        return None if d is None else _copia(d)

    def put(self, col: str, i: str, d: dict):
        self.mud[(col, i)] = d

    def config(self) -> dict:
        if self.cfg is None:
            self.cfg = _copia(ST.config)
        return self.cfg

    def saldo(self, pid: str) -> dict:
        s = self.get("saldos", pid) or {}
        for l in LOCAIS:
            s.setdefault(l, 0)
        return s

    def mover(self, pid: str, qtd, de: str, para: str, tipo: str, ref: str = "", obs: str = "", em: str | None = None, extra: dict | None = None):
        qtd = _int(qtd)
        if qtd <= 0:
            raise HTTPException(400, "Quantidade precisa ser maior que zero.")
        prod = self.get("produtos", pid)
        if not prod:
            raise HTTPException(400, "Produto não encontrado.")
        s = self.saldo(pid)
        if de != EXTERNO:
            if s.get(de, 0) < qtd:
                rot = ST.config.get("rotulos", {}).get(de, de)
                raise HTTPException(409, f"Saldo insuficiente de {prod.get('nome')} em {rot}: tem {s.get(de, 0)}, precisa {qtd}.")
            s[de] -= qtd
        if para != EXTERNO:
            s[para] = s.get(para, 0) + qtd
        self.put("saldos", pid, s)
        mov = {"id": _id(), "em": em or agora(), "por": self.u.get("login", ""), "tipo": tipo, "produto_id": pid,
               "qtd": qtd, "de": de, "para": para, "ref": ref, "obs": obs, "custo_unit": _num(prod.get("custo"))}
        if extra:
            mov.update(extra)
        self.movs.append(mov)
        return mov

    def commit(self):
        if not self.mud and not self.movs and self.cfg is None:
            return
        # o que aconteceu de novo em cada pedido (vai para os tickets abertos depois de gravar)
        eventos = []
        regua_mud = [(i, _copia(ST.dados["pedidos"].get(i)) if ST.dados["pedidos"].get(i) else None, d)
                     for (col, i), d in self.mud.items() if col == "pedidos" and d]   # régua do cliente (aviso por etapa)
        servicos_mud = [(i, (ST.dados["pedidos"].get(i) or {}).get("status"), _copia(d)) for (col, i), d in self.mud.items()   # [ADM] serviço de uma demanda
                        if col == "pedidos" and d and d.get("demanda_id") and (ST.dados["pedidos"].get(i) or {}).get("status") != d.get("status")]
        for (col, i), d in self.mud.items():
            if col == "pedidos" and d:
                antes = len((ST.dados["pedidos"].get(i) or {}).get("historico") or [])
                novos = [h.get("evento", "") for h in (d.get("historico") or [])[antes:] if h.get("evento") and not h.get("sem_ticket")]
                if novos:
                    eventos.append({"pid": i, "numero": d.get("numero"), "cliente_id": d.get("cliente_id"), "eventos": novos})
        db = banco.db()
        ops = []
        for (col, i), d in self.mud.items():
            ref = db.collection(COLS[col]).document(i)
            ops.append((ref, d))
        for m in self.movs:
            ops.append((db.collection(COLS["movimentos"]).document(m["id"]), m))
        if self.cfg is not None:
            ops.append((db.collection("erp_config").document("geral"), self.cfg))
        for k in range(0, len(ops), 450):
            lote = db.batch()
            for ref, d in ops[k:k + 450]:
                if d is None:
                    lote.delete(ref)
                else:
                    lote.set(ref, d)
            lote.commit(timeout=banco.TIMEOUT)
        for (col, i), d in self.mud.items():
            if d is None:
                ST.dados[col].pop(i, None)
            else:
                ST.dados[col][i] = d
        for m in self.movs:
            ST.dados["movimentos"][m["id"]] = m
        if self.cfg is not None:
            ST.config = self.cfg
        if eventos:
            _avisar_tickets(eventos, self.u)
        if servicos_mud:
            try:
                import adm
                banco.thread(adm.servicos_mudaram, servicos_mud)
            except Exception as ex:  # noqa: BLE001
                print(f"[erp] ADM: {ex}")
        if regua_mud:
            try:
                import regua
                banco.thread(regua.processar_pedidos, regua_mud)
            except Exception as ex:  # noqa: BLE001
                print(f"[erp] régua: {ex}")


def _avisar_tickets(eventos: list, u: dict):
    """Cada ação no ERP vira comentário nos tickets abertos do pedido (ou do cliente).
    Em segundo plano: o ERP nunca espera nem falha por causa disso."""
    try:
        import tickets
        banco.thread(tickets.eventos_do_erp, eventos, dict(u or {}))
    except Exception as ex:  # noqa: BLE001
        print(f"[erp] não avisou os tickets: {ex}")


# ── CÓDIGO DO CLIENTE: 6 caracteres, letras e números misturados, sem repetir ──
_ALFA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # sem O/0 e I/1 (não se confundem ao ditar)


def gerar_codigo_cliente(extra_usados: set | None = None) -> str:
    usados = {str(c.get("codigo") or "").strip().upper() for c in ST.dados["parceiros"].values() if c.get("codigo")} | (extra_usados or set())
    rnd = random.SystemRandom()
    while True:
        cod = "".join(rnd.choice(_ALFA) for _ in range(6))
        if any(ch.isdigit() for ch in cod) and any(ch.isalpha() for ch in cod) and cod not in usados:
            return cod


def garantir_codigo(tx: "Tx", cliente_id: str) -> str:
    """Devolve o código do cliente; se ele não tiver, cria um (6 caracteres) e grava no cadastro."""
    cli = tx.get("parceiros", cliente_id)
    if not cli:
        return ""
    if not str(cli.get("codigo") or "").strip():
        cli["codigo"] = gerar_codigo_cliente()
        cli["atualizado_em"] = agora()
        tx.put("parceiros", cliente_id, cli)
    return cli["codigo"]


# ── PALAVRA-CHAVE DO PEDIDO: nasce com o pedido; só os atendentes enxergam ──
# Serve para o cliente entrar no app (/cliente/) e, no futuro, para confirmar
# a entrega na casa dele. Palavra simples + 2 números, fácil de ditar.
_PALAVRAS = ("SOL", "LUA", "MAR", "RIO", "CEU", "FLOR", "MEL", "PAZ", "LUZ", "AZUL", "VERDE", "OURO", "PRATA", "CAFE", "BOLO",
             "UVA", "MANGA", "CAJU", "COCO", "LIMA", "PERA", "FIGO", "MILHO", "TRIGO", "PALMA", "PINHO", "CEDRO", "IPE", "ROSA",
             "LIRIO", "CRAVO", "ONDA", "AREIA", "PEDRA", "SERRA", "VALE", "PRAIA", "ILHA", "PONTE", "TORRE", "VELA", "BARCO",
             "TREM", "NUVEM", "CHUVA", "VENTO", "NEVE", "FOGO", "BRISA", "AURORA", "ESTRELA", "COMETA", "PLUMA", "SEDA", "LINHO",
             "ALGODAO", "SONO", "SONHO", "NINHO", "CASA", "JARDIM", "POMAR", "HORTA", "TUCANO", "ARARA", "PANDA", "LEAO", "TIGRE")


def gerar_palavra() -> str:
    rnd = random.SystemRandom()
    return f"{rnd.choice(_PALAVRAS)}{rnd.randint(10, 99)}"


def normalizar_palavra(t) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(t or "").upper())


def _copia(d):
    if isinstance(d, dict):
        return {k: _copia(v) for k, v in d.items()}
    if isinstance(d, list):
        return [_copia(v) for v in d]
    return d


# ══════════════════════════════════════════════════════════════════════════════
# PERMISSÕES
# ══════════════════════════════════════════════════════════════════════════════
def _ctx(request: Request, acao: str | None = None, texto: str = ""):
    u = acesso.exigir_usuario(request)
    esq = acesso.obter_esquema(MOD)
    if esq is None:
        raise HTTPException(404, "Módulo ERP não encontrado (falta modulos/erp.html).")
    p = acesso.permissoes(u, MOD, esq)
    if not p["acoes"].get("acessar"):
        raise HTTPException(403, "Sem acesso ao ERP.")
    if acao and not p["acoes"].get(acao):
        raise HTTPException(403, f"Sem permissão para {texto or acao}.")
    if not banco.configurado():
        raise HTTPException(503, "Banco não configurado: falta FIRESTORE_CREDS no Render.")
    ST.carregar()
    return u, p


def _filtrar(p: dict, col: str, d: dict) -> dict:
    """Esconde custos/preços/contatos conforme o nível do campo."""
    oculto = lambda c: p["campos"].get(c, "editar") == "oculto"
    d = dict(d)
    if col == "produtos":
        if oculto("custo"):
            d.pop("custo", None)
        if oculto("preco"):
            d.pop("preco", None)
    elif col == "parceiros":
        if oculto("contato"):
            for k in ("doc", "telefone", "email", "nascimento"):
                d.pop(k, None)
    elif col == "pedidos":
        d.pop("palavra_chave", None)   # só os atendentes veem (módulo Atendimento)
        if oculto("preco"):
            d.pop("valor_total", None)
            d["itens"] = [{k: v for k, v in i.items() if k != "preco"} for i in d.get("itens", [])]
        if oculto("contato"):
            d.pop("telefone", None)
    elif col == "movimentos":
        if oculto("custo"):
            d.pop("custo_unit", None)
    return d


def _pode_editar_campo(p: dict, c: str) -> bool:
    return p["campos"].get(c, "editar") == "editar"


# ══════════════════════════════════════════════════════════════════════════════
# ESTADO
# ══════════════════════════════════════════════════════════════════════════════
@router.get("/estado")
def estado(request: Request):
    u, p = _ctx(request)
    with ST.trava:
        out = {k: [_filtrar(p, k, {**v, "id": i}) for i, v in ST.dados[k].items()] for k in COLS}
        cfg = {k: v for k, v in ST.config.items() if k != "seq"}
    return {**out, "config": cfg, "perm": p, "locais": LOCAIS, "destinos": DESTINOS, "origens_destino": ORIGENS_DESTINO,
            "hoje": hoje(), "agora": agora(), "admin": bool(u.get("admin"))}


@router.get("/kardex/{pid}")
def kardex(pid: str, request: Request):
    _, p = _ctx(request)
    docs = banco.db().collection(COLS["movimentos"]).where("produto_id", "==", pid).stream(timeout=banco.TIMEOUT)
    movs = [_filtrar(p, "movimentos", {**(d.to_dict() or {}), "id": d.id}) for d in docs]
    movs.sort(key=lambda m: m.get("em", ""))
    return {"movimentos": movs}


# ══════════════════════════════════════════════════════════════════════════════
# CADASTROS
# ══════════════════════════════════════════════════════════════════════════════
CAMPOS_PRODUTO = ["sku", "nome", "categoria", "unidade", "custo", "preco", "fornecedor_id", "minimo", "volumes", "ean", "ativo", "obs", "cubagem", "peso"]   # cubagem m³ e peso kg por unidade (planejamento de cargas)
CAMPOS_PARCEIRO = ["tipo", "nome", "codigo", "doc", "telefone", "email", "nascimento", "endereco", "capacidade", "placa", "ativo", "obs", "max_pontos", "max_m3", "max_kg",
                   "especialidade", "contato", "transportadora_id"]   # codigo = código do cliente (liga com os Tickets) · transportadora_id = de quem é o veículo
TIPOS_PARCEIRO = ["cliente", "fornecedor", "motorista", "veiculo", "prestador", "transportadora"]   # prestador/fornecedor/transportadora = terceiros (ADM › Terceiros)


def _limpar_produto(c: dict, p: dict, atual: dict | None) -> dict:
    d = dict(atual or {"ativo": True, "unidade": "un", "categoria": "Geral", "minimo": 0, "volumes": 1})
    for k in CAMPOS_PRODUTO:
        if k not in c:
            continue
        if k in ("custo", "preco") and not _pode_editar_campo(p, k):
            continue
        v = c[k]
        if k in ("custo", "preco"):
            v = round(max(_num(v), 0), 2)
        elif k in ("minimo", "volumes"):
            v = max(_int(v), 0)
        elif k in ("cubagem", "peso"):
            v = round(max(_num(v), 0), 4)
        elif k == "ativo":
            v = bool(v)
        else:
            v = str(v or "").strip()
        d[k] = v
    if not d.get("nome"):
        raise HTTPException(400, "Informe o nome do produto.")
    d["sku"] = (d.get("sku") or "").upper()
    return d


@router.post("/produtos")
async def criar_produto(request: Request):
    u, p = _ctx(request, "produtos", "cadastrar produtos")
    c = await request.json()
    with ST.trava:
        d = _limpar_produto(c, p, None)
        if not d["sku"]:
            d["sku"] = f"P{len(ST.dados['produtos']) + 1:05d}"
        if any(x.get("sku") == d["sku"] for x in ST.dados["produtos"].values()):
            raise HTTPException(409, f"Já existe um produto com o código {d['sku']}.")
        pid = _id()
        d.update(criado_em=agora(), atualizado_em=agora())
        tx = Tx(u)
        tx.put("produtos", pid, d)
        tx.put("saldos", pid, {l: 0 for l in LOCAIS})
        tx.commit()
        return {"ok": True, "produto": _filtrar(p, "produtos", {**d, "id": pid}), "saldo": {**ST.dados["saldos"][pid], "id": pid}}


@router.put("/produtos/{pid}")
async def editar_produto(pid: str, request: Request):
    u, p = _ctx(request, "produtos", "editar produtos")
    c = await request.json()
    with ST.trava:
        atual = ST.dados["produtos"].get(pid)
        if not atual:
            raise HTTPException(404, "Produto não encontrado.")
        d = _limpar_produto(c, p, _copia(atual))
        if any(x.get("sku") == d["sku"] and i != pid for i, x in ST.dados["produtos"].items()):
            raise HTTPException(409, f"Já existe um produto com o código {d['sku']}.")
        d["atualizado_em"] = agora()
        tx = Tx(u)
        tx.put("produtos", pid, d)
        tx.commit()
        return {"ok": True, "produto": _filtrar(p, "produtos", {**d, "id": pid})}


@router.post("/parceiros")
async def criar_parceiro(request: Request):
    return await _salvar_parceiro(request, None)


@router.put("/parceiros/{pid}")
async def editar_parceiro(pid: str, request: Request):
    return await _salvar_parceiro(request, pid)


async def _salvar_parceiro(request: Request, pid: str | None):
    u, p = _ctx(request, "cadastros", "editar cadastros")
    c = await request.json()
    with ST.trava:
        pid, atual = gravar_parceiro(u, pid, c, _pode_editar_campo(p, "contato"))
        return {"ok": True, "parceiro": _filtrar(p, "parceiros", {**atual, "id": pid})}


def gravar_parceiro(u: dict, pid: str | None, c: dict, pode_contato: bool = True) -> tuple[str, dict]:
    """Cria/edita um cadastro (cliente, fornecedor, motorista, veículo). Chamar com ST.trava.
    Usado pelo ERP (Cadastros) e pelo WROUTER (Motoristas e app: motoristas e veículos)."""
    atual = _copia(ST.dados["parceiros"].get(pid)) if pid else {"ativo": True}
    if pid and atual is None:
        raise HTTPException(404, "Cadastro não encontrado.")
    for k in CAMPOS_PARCEIRO:
        if k not in c:
            continue
        if k in ("doc", "telefone", "email", "nascimento") and not pode_contato:
            continue
        v = c[k]
        if k == "nascimento":   # data de nascimento (AAAA-MM-DD) — usada na validação do link de atendimento
            v = str(v or "").strip()[:10]
            if v and not re.match(r"^(19|20)\d\d-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$", v):
                raise HTTPException(400, "Data de nascimento inválida.")
        elif k == "endereco":
            v = {kk: str((v or {}).get(kk) or "").strip() for kk in ("logradouro", "numero", "complemento", "bairro", "cidade", "uf", "cep", "referencia")}
        elif k in ("capacidade", "max_pontos"):
            v = max(_int(v), 0)
        elif k in ("max_m3", "max_kg"):
            v = round(max(_num(v), 0), 3)
        elif k == "ativo":
            v = bool(v)
        else:
            v = str(v or "").strip()
        atual[k] = v
    if atual.get("tipo") not in TIPOS_PARCEIRO:
        raise HTTPException(400, "Tipo de cadastro inválido.")
    if not atual.get("nome"):
        raise HTTPException(400, "Informe o nome.")
    if atual.get("tipo") == "cliente":
        atual["codigo"] = str(atual.get("codigo") or "").strip().upper()
        if not atual["codigo"]:
            atual["codigo"] = gerar_codigo_cliente()
        elif any(str(o.get("codigo") or "").strip().upper() == atual["codigo"] and k != pid and o.get("tipo") == "cliente"
                 for k, o in ST.dados["parceiros"].items()):
            raise HTTPException(409, f"O código {atual['codigo']} já é de outro cliente.")
    pid = pid or _id()
    atual.setdefault("criado_em", agora())
    atual["atualizado_em"] = agora()
    tx = Tx(u)
    tx.put("parceiros", pid, atual)
    tx.commit()
    return pid, atual


# ══════════════════════════════════════════════════════════════════════════════
# ESTOQUE — entrada, ajuste, transferência
# ══════════════════════════════════════════════════════════════════════════════
@router.post("/estoque/entrada")
async def entrada(request: Request):
    u, p = _ctx(request, "estoque", "lançar entradas")
    c = await request.json()
    itens = c.get("itens") or []
    if not itens:
        raise HTTPException(400, "Inclua ao menos um item.")
    doc = str(c.get("documento") or "").strip()
    forn = str(c.get("fornecedor_id") or "")
    with ST.trava:
        tx = Tx(u)
        for it in itens:
            pid = str(it.get("produto_id") or "")
            prod = tx.get("produtos", pid)
            if prod and "custo" in it and _pode_editar_campo(p, "custo") and _num(it.get("custo")) > 0:
                prod["custo"] = round(_num(it["custo"]), 2)   # última compra vira custo
                tx.put("produtos", pid, prod)
            tx.mover(pid, it.get("qtd"), EXTERNO, "disponivel", "entrada", ref=doc, obs=str(c.get("obs") or ""),
                     extra={"fornecedor_id": forn})
        liberados = liberar_aguardando(tx, u, f"entrada {doc}" if doc else "entrada no estoque")
        tx.commit()
        return {"ok": True, "liberados": liberados, **_parcial(p, tx)}


@router.post("/estoque/ajuste")
async def ajuste(request: Request):
    """Inventário: informa a contagem real de um local; o sistema lança a diferença."""
    u, p = _ctx(request, "ajuste", "ajustar estoque")
    c = await request.json()
    pid, local = str(c.get("produto_id") or ""), str(c.get("local") or "disponivel")
    if local not in LOCAIS or local in ("entregue", "reservado", "transito"):
        raise HTTPException(400, "Esse local não pode ser ajustado por inventário.")
    contado = _int(c.get("contado"))
    if contado < 0:
        raise HTTPException(400, "Contagem não pode ser negativa.")
    with ST.trava:
        tx = Tx(u)
        s = tx.saldo(pid)
        dif = contado - s.get(local, 0)
        motivo = str(c.get("motivo") or "Inventário")
        if dif > 0:
            tx.mover(pid, dif, EXTERNO, local, "ajuste", obs=motivo)
        elif dif < 0:
            tx.mover(pid, -dif, local, "perdas" if c.get("como_perda") else EXTERNO, "ajuste", obs=motivo)
        liberados = liberar_aguardando(tx, u, "ajuste de estoque") if dif > 0 and local == "disponivel" else []
        tx.commit()
        return {"ok": True, "diferenca": dif, "liberados": liberados, **_parcial(p, tx)}


@router.post("/estoque/transferir")
async def transferir(request: Request):
    """Destinação de retornos (triagem → estoque/outlet/assistência/AT/fornecedor/perdas)
    e volta de assistência/AT/fornecedor/outlet."""
    u, p = _ctx(request, "triagem", "destinar retornos")
    c = await request.json()
    de, para = str(c.get("de") or ""), str(c.get("para") or "")
    if de not in ORIGENS_DESTINO or para not in DESTINOS or de == para:
        raise HTTPException(400, "Origem ou destino inválido.")
    with ST.trava:
        tx = Tx(u)
        for it in (c.get("itens") or [{"produto_id": c.get("produto_id"), "qtd": c.get("qtd")}]):
            tx.mover(str(it.get("produto_id") or ""), it.get("qtd"), de, para, "destinacao", ref=str(c.get("ref") or ""),
                     obs=str(c.get("obs") or ""), extra={"condicao": str(c.get("condicao") or ""), "motivo": str(c.get("motivo") or "")})
        liberados = liberar_aguardando(tx, u, "peça voltou ao estoque") if para == "disponivel" else []
        tx.commit()
        return {"ok": True, "liberados": liberados, **_parcial(p, tx)}


def _parcial(p: dict, tx: Tx) -> dict:
    """Devolve só o que mudou (o navegador atualiza o próprio estado)."""
    out: dict[str, list] = {k: [] for k in COLS}
    for (col, i), d in tx.mud.items():
        if d is not None:
            out[col].append(_filtrar(p, col, {**d, "id": i}))
    out["movimentos"] = [_filtrar(p, "movimentos", m) for m in tx.movs]
    out["removidos"] = [{"col": col, "id": i} for (col, i), d in tx.mud.items() if d is None]
    return {"mudou": out}


# ══════════════════════════════════════════════════════════════════════════════
# PEDIDOS
# ══════════════════════════════════════════════════════════════════════════════
def _hist(ped: dict, u: dict, evento: str, em: str | None = None):
    ped.setdefault("historico", []).append({"em": em or agora(), "por": u.get("login", ""), "evento": evento})


def _itens_validos(tx: Tx, itens, com_preco=True) -> list[dict]:
    out = {}
    for it in itens or []:
        pid = str(it.get("produto_id") or "")
        q = _int(it.get("qtd"))
        if q <= 0:
            continue
        prod = tx.get("produtos", pid)
        if not prod:
            raise HTTPException(400, "Produto inválido no pedido.")
        if pid in out:
            out[pid]["qtd"] += q
        else:
            out[pid] = {"produto_id": pid, "qtd": q}
            if com_preco:
                # o preço do item é SEMPRE o do cadastro do produto (não se digita preço no pedido);
                # ajuste de valor só por frete/desconto, com a permissão de preços
                out[pid]["preco"] = round(_num(prod.get("preco")), 2)
    return list(out.values())


def _reservar(tx: Tx, ped: dict, em=None):
    falta = []
    for it in ped.get("pendentes", []):           # confere tudo antes de mexer em qualquer saldo
        tem = tx.saldo(it["produto_id"]).get("disponivel", 0)
        if tem < it["qtd"]:
            falta.append(f"{(tx.get('produtos', it['produto_id']) or {}).get('nome', '?')} (tem {tem}, precisa {it['qtd']})")
    if falta:
        raise HTTPException(409, "Estoque disponível insuficiente: " + "; ".join(falta) + ".")
    for it in ped.get("pendentes", []):
        tx.mover(it["produto_id"], it["qtd"], "disponivel", "reservado", "reserva", ref=f"PED {ped['numero']}", em=em)
    ped["reservado"] = True


def _reservar_ou_bloquear(tx: Tx, ped: dict, u: dict, em=None) -> bool:
    """Reserva se houver estoque; senão o pedido fica BLOQUEADO aguardando estoque
    (a próxima entrada no estoque libera sozinho). Devolve True se reservou."""
    try:
        _reservar(tx, ped, em)
        ped["sem_estoque"] = False
        return True
    except HTTPException as ex:
        if ex.status_code != 409:
            raise
        ped["reservado"] = False
        ped["sem_estoque"] = True
        _hist(ped, u, "Bloqueado — aguardando estoque (" + str(ex.detail).replace("Estoque disponível insuficiente: ", "falta ").rstrip(".") + ")", em)
        return False


def liberar_aguardando(tx: Tx, u: dict, origem: str = "", em=None) -> list:
    """ENTRADA NO ESTOQUE → LIBERAÇÃO AUTOMÁTICA: os pedidos bloqueados aguardando estoque,
    do mais antigo para o mais novo, são reservados (disponível → reservado) enquanto houver saldo."""
    fila = []
    for pid, d in ST.dados["pedidos"].items():
        ped = tx.get("pedidos", pid)
        if ped and ped.get("sem_estoque") and not ped.get("reservado") and ped.get("pendentes") \
                and ped.get("status") in ("confirmado", "reagendar", "agendado"):
            fila.append((ped.get("criado_em") or "", pid, ped))
    liberados = []
    for _, pid, ped in sorted(fila):
        try:
            _reservar(tx, ped, em)
        except HTTPException:
            continue
        ped["sem_estoque"] = False
        _hist(ped, u, "Liberado automaticamente — estoque reservado" + (f" ({origem})" if origem else ""), em)
        ped["atualizado_em"] = em or agora()
        tx.put("pedidos", pid, ped)
        liberados.append(ped.get("numero"))
    return liberados


def _liberar(tx: Tx, ped: dict, motivo="liberação"):
    if ped.get("reservado"):
        for it in ped.get("pendentes", []):
            tx.mover(it["produto_id"], it["qtd"], "reservado", "disponivel", "liberacao", ref=f"PED {ped['numero']}", obs=motivo)
    ped["reservado"] = False


def _num_seq(tx: Tx, chave: str) -> int:
    cfg = tx.config()
    cfg["seq"][chave] = int(cfg["seq"].get(chave, 0)) + 1
    return cfg["seq"][chave]


def _total(ped: dict) -> float:
    return round(sum(_num(i.get("preco")) * _int(i.get("qtd")) for i in ped.get("itens", [])) + _num(ped.get("frete")) - _num(ped.get("desconto")), 2)


def _dados_cliente(tx: Tx, ped: dict, c: dict):
    cli = tx.get("parceiros", str(c.get("cliente_id") or ped.get("cliente_id") or ""))
    if not cli or cli.get("tipo") != "cliente":
        raise HTTPException(400, "Selecione um cliente cadastrado.")
    ped["cliente_id"] = c.get("cliente_id") or ped.get("cliente_id")
    ped["cliente_nome"] = cli.get("nome", "")
    ped["telefone"] = cli.get("telefone", "")
    end = c.get("endereco") or ped.get("endereco") or cli.get("endereco") or {}
    ped["endereco"] = {k: str(end.get(k) or "").strip() for k in ("logradouro", "numero", "complemento", "bairro", "cidade", "uf", "cep", "referencia")}


@router.post("/pedidos")
async def criar_pedido(request: Request):
    u, p = _ctx(request, "pedidos", "criar pedidos")
    c = await request.json()
    with ST.trava:
        tx = Tx(u)
        ped = _novo_pedido(tx, u, p, c)
        tx.commit()
        return {"ok": True, **_parcial(p, tx)}


def _novo_pedido(tx: Tx, u: dict, p: dict, c: dict, em: str | None = None) -> dict:
    tipo = c.get("tipo") if c.get("tipo") in ("venda", "troca", "servico") else "venda"
    ped = {"tipo": tipo, "status": "rascunho", "reservado": False, "tentativas": [], "historico": [],
           "obs": str(c.get("obs") or ""), "criado_em": em or agora(), "criado_por": u.get("login", ""),
           "vendedor": str(c.get("vendedor") or ""), "origem_id": str(c.get("origem_id") or ""),
           "motivo_troca": str(c.get("motivo_troca") or ""), "frete": 0.0, "desconto": 0.0}
    _dados_cliente(tx, ped, c)
    ped["itens"] = _itens_validos(tx, c.get("itens"), com_preco=True)
    ped["recolher"] = _itens_validos(tx, c.get("recolher"), com_preco=False) if tipo == "troca" else []
    if _pode_editar_campo(p, "preco"):
        ped["frete"] = round(max(_num(c.get("frete")), 0), 2)
        ped["desconto"] = round(max(_num(c.get("desconto")), 0), 2)
    if tipo == "servico":
        ped["servico_tipo"] = str(c.get("servico_tipo") or "") if str(c.get("servico_tipo") or "") in SERVICOS else "outro"
        ped["servico_desc"] = str(c.get("servico_desc") or "").strip()[:500]
        for k in ("demanda_id", "demanda_numero"):
            if c.get(k):
                ped[k] = c[k] if k == "demanda_numero" else str(c[k])
    elif not ped["itens"] and not ped["recolher"]:
        raise HTTPException(400, "Inclua ao menos um item.")
    ped["pendentes"] = [{"produto_id": i["produto_id"], "qtd": i["qtd"]} for i in ped["itens"]]
    ped["valor_total"] = _total(ped)
    ped["numero"] = _num_seq(tx, "pedido")
    ped["palavra_chave"] = gerar_palavra()
    pid = _id()
    _hist(ped, u, "Pedido criado" + (" (troca)" if tipo == "troca" else f" (serviço: {rotulo_servico(ped)})" if tipo == "servico" else ""), em)
    if c.get("confirmar"):
        ped["status"] = "confirmado"
        if _reservar_ou_bloquear(tx, ped, u, em):
            _hist(ped, u, "Confirmado — estoque reservado", em)
    ped["atualizado_em"] = em or agora()
    tx.put("pedidos", pid, ped)
    ped["id"] = pid
    return ped


def pdf_do_pedido(ped: dict, ver_preco: bool = True, ver_contato: bool = True, palavra: str = "", por: str = "") -> bytes:
    import pedido_pdf
    return pedido_pdf.gerar(ped, ST.dados["produtos"], ST.dados["parceiros"].get(ped.get("cliente_id") or ""), ST.config.get("empresa") or "",
                            ver_preco=ver_preco, ver_contato=ver_contato, palavra=palavra, emitido_por=por, emitido_em=agora())


@router.get("/pedidos/{pid}/pdf")
def baixar_pdf_pedido(pid: str, request: Request):
    """PDF do pedido. A palavra-chave entra só para quem tem a permissão do Atendimento "Ver a palavra-chave"."""
    u, p = _ctx(request)
    with ST.trava:
        ped = ST.dados["pedidos"].get(pid)
        if not ped:
            raise HTTPException(404, "Pedido não encontrado.")
        try:
            import tickets
            ver = tickets.ver_palavra(u)
        except Exception:  # noqa: BLE001
            ver = False
        pdf = pdf_do_pedido(ped, ver_preco=p["campos"].get("preco", "editar") != "oculto", ver_contato=p["campos"].get("contato", "editar") != "oculto",
                            palavra=(ped.get("palavra_chave") or "") if ver and ped.get("status") not in ("cancelado", "recusado") else "",
                            por=u.get("nome") or u.get("login") or "")
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="pedido_{ped.get("numero")}.pdf"'})


@router.put("/pedidos/{pid}")
async def alterar_pedido(pid: str, request: Request):
    """Altera itens/cliente/endereço/obs. Antes da rota a reserva é refeita
    automaticamente (libera o que saiu, reserva o que entrou)."""
    u, p = _ctx(request, "alterar", "alterar pedidos")
    c = await request.json()
    with ST.trava:
        tx = Tx(u)
        ped = tx.get("pedidos", pid)
        if not ped:
            raise HTTPException(404, "Pedido não encontrado.")
        if ped["status"] in ("em_rota", "entregue", "cancelado", "recusado"):
            raise HTTPException(409, "Pedido em rota ou finalizado não pode ser alterado.")
        if ped.get("tentativas") and "itens" in c:
            raise HTTPException(409, "Este pedido já teve tentativa de entrega: altere só dados de entrega. Para itens, faça uma troca.")
        mudou = []
        if "cliente_id" in c or "endereco" in c:
            _dados_cliente(tx, ped, c)
            mudou.append("cliente/endereço")
        if "obs" in c:
            ped["obs"] = str(c.get("obs") or "")
            mudou.append("observação")
        if ped.get("tipo") == "servico":
            if c.get("servico_tipo") in SERVICOS and c["servico_tipo"] != ped.get("servico_tipo"):
                ped["servico_tipo"] = c["servico_tipo"]
                mudou.append("tipo de serviço")
            if "servico_desc" in c:
                ped["servico_desc"] = str(c.get("servico_desc") or "").strip()[:500]
                mudou.append("descrição do serviço")
        if "itens" in c or "recolher" in c:
            estava = ped.get("reservado")
            _liberar(tx, ped, "alteração do pedido")
            if "itens" in c:
                novos = _itens_validos(tx, c.get("itens"))
                antigos = {i["produto_id"]: i.get("preco") for i in ped["itens"]}   # item que já estava mantém o preço da venda
                for i in novos:
                    if antigos.get(i["produto_id"]) is not None:
                        i["preco"] = antigos[i["produto_id"]]
                ped["itens"] = novos
                ped["pendentes"] = [{"produto_id": i["produto_id"], "qtd": i["qtd"]} for i in novos]
            if "recolher" in c and ped["tipo"] == "troca":
                ped["recolher"] = _itens_validos(tx, c.get("recolher"), com_preco=False)
            if not ped["itens"] and not ped.get("recolher") and ped.get("tipo") != "servico":
                raise HTTPException(400, "O pedido ficaria sem itens. Cancele em vez disso.")
            if estava:
                _reservar(tx, ped)
            mudou.append("itens")
        if _pode_editar_campo(p, "preco"):
            for k in ("frete", "desconto"):
                if k in c:
                    ped[k] = round(max(_num(c[k]), 0), 2)
                    mudou.append(k)
        ped["valor_total"] = _total(ped)
        if mudou:
            _hist(ped, u, "Alterado: " + ", ".join(dict.fromkeys(mudou)))
        ped["atualizado_em"] = agora()
        tx.put("pedidos", pid, ped)
        # mantém a carga coerente
        if ped.get("carga_id"):
            car = tx.get("cargas", ped["carga_id"])
            if car:
                car["atualizado_em"] = agora()
                tx.put("cargas", ped["carga_id"], car)
        tx.commit()
        return {"ok": True, **_parcial(p, tx)}


@router.post("/pedidos/{pid}/chamar-cliente")
async def chamar_cliente_do_pedido(pid: str, request: Request):
    """Botão "Chamar cliente" no pedido (Pedidos e Agenda): mensagem no chat do cliente + aviso no celular
    (app e/ou link de atendimento). Nasce/volta na Caixa do Atendimento, na fila "Chamei"."""
    u, p = _ctx(request)
    if not (p["acoes"].get("pedidos") or p["acoes"].get("agendar")):
        raise HTTPException(403, "Sem permissão para chamar o cliente.")
    ped = ST.dados["pedidos"].get(pid)
    if not ped or not ped.get("cliente_id"):
        raise HTTPException(404, "Pedido não encontrado.")
    c = await request.json()
    import cliente_app
    return cliente_app.central_chama(ped["cliente_id"], c.get("texto"), u, dict(ped, id=pid))


@router.post("/pedidos/{pid}/acao")
async def acao_pedido(pid: str, request: Request):
    u, p = _ctx(request)
    c = await request.json()
    a = c.get("acao")
    req = {"confirmar": "pedidos", "cancelar": "cancelar", "agendar": "agendar", "desagendar": "agendar", "reservar": "pedidos"}
    if a not in req:
        raise HTTPException(400, "Ação inválida.")
    if not p["acoes"].get(req[a]):
        raise HTTPException(403, "Sem permissão para essa ação.")
    with ST.trava:
        tx = Tx(u)
        ped = tx.get("pedidos", pid)
        if not ped:
            raise HTTPException(404, "Pedido não encontrado.")
        st = ped["status"]
        if a == "confirmar":
            if st != "rascunho":
                raise HTTPException(409, "Só pedidos em rascunho podem ser confirmados.")
            ped["status"] = "confirmado"
            if _reservar_ou_bloquear(tx, ped, u):
                _hist(ped, u, "Confirmado — estoque reservado")
        elif a == "reservar":
            if ped.get("reservado") or st not in ("reagendar", "confirmado"):
                raise HTTPException(409, "Nada a reservar.")
            _reservar(tx, ped)
            ped["sem_estoque"] = False
            _hist(ped, u, "Reserva refeita")
        elif a == "cancelar":
            if st in ("em_rota", "entregue", "cancelado", "recusado"):
                raise HTTPException(409, "Esse pedido não pode mais ser cancelado.")
            _liberar(tx, ped, "cancelamento")
            if ped.get("carga_id"):
                _tirar_da_carga(tx, ped, pid)
            ped["status"] = "cancelado"
            ped["motivo_cancelamento"] = str(c.get("motivo") or "")
            _hist(ped, u, "Cancelado" + (f": {ped['motivo_cancelamento']}" if ped["motivo_cancelamento"] else ""))
        elif a == "agendar":
            if st not in ("confirmado", "agendado", "reagendar"):
                raise HTTPException(409, "Confirme o pedido antes de agendar.")
            if not ped.get("reservado") and ped.get("pendentes"):
                raise HTTPException(409, "Sem estoque reservado para a reposição. Use 'Reservar' quando houver saldo.")
            data = str(c.get("data") or "")
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", data):
                raise HTTPException(400, "Data inválida.")
            ped["agendamento"] = {"data": data, "janela": str(c.get("janela") or ""), "obs": str(c.get("obs") or "")}
            ped["status"] = "agendado"
            _hist(ped, u, f"Agendado para {data[8:10]}/{data[5:7]}" + (f" ({ped['agendamento']['janela']})" if ped["agendamento"]["janela"] else ""))
        elif a == "desagendar":
            if st != "agendado":
                raise HTTPException(409, "Pedido não está agendado.")
            ped["agendamento"] = None
            ped["status"] = "confirmado"
            _hist(ped, u, "Agendamento removido")
        ped["atualizado_em"] = agora()
        tx.put("pedidos", pid, ped)
        tx.commit()
        return {"ok": True, **_parcial(p, tx)}


# ══════════════════════════════════════════════════════════════════════════════
# CARGAS — montagem, saída (baixa automática), baixa de entrega
# ══════════════════════════════════════════════════════════════════════════════
def _tirar_da_carga(tx: Tx, ped: dict, pid: str):
    car = tx.get("cargas", ped["carga_id"])
    if car:
        if car["status"] != "montando":
            raise HTTPException(409, "A carga já saiu.")
        car["pedidos"] = [x for x in car["pedidos"] if x != pid]
        car["atualizado_em"] = agora()
        tx.put("cargas", ped["carga_id"], car)
    ped["carga_id"] = ""
    if ped["status"] == "em_carga":
        ped["status"] = "agendado"


@router.post("/cargas")
async def criar_carga(request: Request):
    u, p = _ctx(request, "cargas", "montar cargas")
    c = await request.json()
    with ST.trava:
        tx = Tx(u)
        car = _nova_carga(tx, u, c)
        tx.commit()
        return {"ok": True, **_parcial(p, tx), "carga_id": car["id"]}


def _nova_carga(tx: Tx, u: dict, c: dict, em: str | None = None) -> dict:
    data = str(c.get("data") or hoje())
    car = {"numero": _num_seq(tx, "carga"), "data": data, "veiculo_id": str(c.get("veiculo_id") or ""),
           "motorista_id": str(c.get("motorista_id") or ""), "ajudante": str(c.get("ajudante") or ""),
           "pedidos": [], "status": "montando", "baixas": {}, "obs": str(c.get("obs") or ""),
           "criado_em": em or agora(), "criado_por": u.get("login", ""), "atualizado_em": em or agora()}
    cid = _id()
    tx.put("cargas", cid, car)
    car["id"] = cid
    _definir_pedidos_carga(tx, u, cid, car, c.get("pedidos") or [], em)
    return car


def _definir_pedidos_carga(tx: Tx, u: dict, cid: str, car: dict, ids: list, em=None):
    if car["status"] != "montando":
        raise HTTPException(409, "A carga já saiu; não dá para mexer nos pedidos.")
    ids = list(dict.fromkeys(str(x) for x in ids))
    for pid in [x for x in car["pedidos"] if x not in ids]:       # saem
        ped = tx.get("pedidos", pid)
        if ped and ped.get("carga_id") == cid:
            ped["carga_id"] = ""
            ped["status"] = "agendado"
            _hist(ped, u, f"Retirado da carga {car['numero']}", em)
            ped["atualizado_em"] = em or agora()
            tx.put("pedidos", pid, ped)
    for pid in ids:                                                  # entram
        ped = tx.get("pedidos", pid)
        if not ped:
            raise HTTPException(400, "Pedido inexistente na carga.")
        if ped.get("carga_id") == cid:
            continue
        if ped.get("carga_id"):
            raise HTTPException(409, f"Pedido {ped['numero']} já está em outra carga.")
        _puxar_para_data(ped, u, car, em)
        ped["carga_id"] = cid
        ped["status"] = "em_carga"
        _hist(ped, u, f"Incluído na carga {car['numero']}", em)
        ped["atualizado_em"] = em or agora()
        tx.put("pedidos", pid, ped)
    car["pedidos"] = ids
    car["atualizado_em"] = em or agora()
    tx.put("cargas", cid, car)


def _puxar_para_data(ped: dict, u: dict, car: dict, em=None):
    """PUXAR: a carga pode levar pedido de outro dia (antecipa/remarca) ou ainda sem agenda
    (confirmado / reagendar com estoque reservado). A agenda do pedido passa a ser a data da carga
    e isso vai para o histórico (que chega ao Atendimento e ao app do cliente)."""
    st = ped.get("status")
    if st not in ("agendado", "confirmado", "reagendar"):
        raise HTTPException(409, f"Pedido {ped['numero']} não pode entrar em carga (está {st}).")
    if st != "agendado" and ped.get("pendentes") and not ped.get("reservado"):
        raise HTTPException(409, f"Pedido {ped['numero']} está sem estoque reservado — reserve antes de pôr na carga.")
    data = car.get("data") or hoje()
    ag = ped.get("agendamento") or {}
    antes = ag.get("data") or ""
    if antes == data:
        return
    ped["agendamento"] = {"data": data, "janela": str(ag.get("janela") or ""), "obs": str(ag.get("obs") or "")}
    dm = f"{data[8:10]}/{data[5:7]}"
    if not antes or st != "agendado":
        _hist(ped, u, f"Agendado para {dm} (montagem da carga {car['numero']})", em)
    else:
        verbo = "antecipada" if data < antes else "remarcada"
        _hist(ped, u, f"Entrega {verbo} de {antes[8:10]}/{antes[5:7]} para {dm} (carga {car['numero']})", em)
    ped["status"] = "agendado"


@router.put("/cargas/{cid}")
async def editar_carga(cid: str, request: Request):
    u, p = _ctx(request, "cargas", "montar cargas")
    c = await request.json()
    with ST.trava:
        tx = Tx(u)
        car = tx.get("cargas", cid)
        if not car:
            raise HTTPException(404, "Carga não encontrada.")
        data_antes = car.get("data")
        for k in ("veiculo_id", "motorista_id", "ajudante", "obs", "data"):
            if k in c:
                if car["status"] != "montando" and k == "data":
                    continue
                car[k] = str(c[k] or "")
        if car.get("data") != data_antes:
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", car.get("data") or ""):
                raise HTTPException(400, "Data inválida.")
            for pid in car.get("pedidos") or []:          # a agenda dos pedidos acompanha a carga
                ped = tx.get("pedidos", pid)
                if ped and ped.get("carga_id") == cid:
                    ped["status"] = "agendado"
                    _puxar_para_data(ped, u, car)
                    ped["status"] = "em_carga"
                    ped["atualizado_em"] = agora()
                    tx.put("pedidos", pid, ped)
        car["id"] = cid
        if "pedidos" in c and sorted(c["pedidos"] or []) != sorted(car.get("pedidos") or []):
            _travada_no_armazem(car)
        if "pedidos" in c:
            _definir_pedidos_carga(tx, u, cid, car, c["pedidos"])
        else:
            car["atualizado_em"] = agora()
            tx.put("cargas", cid, {k: v for k, v in car.items() if k != "id"})
        if "pedidos" in c:
            tx.put("cargas", cid, {k: v for k, v in tx.get("cargas", cid).items() if k != "id"})
        tx.commit()
        return {"ok": True, **_parcial(p, tx)}


@router.delete("/cargas/{cid}")
def excluir_carga(cid: str, request: Request):
    """Desfaz uma carga que ainda não saiu: os pedidos voltam para 'agendado'."""
    u, p = _ctx(request, "cargas", "montar cargas")
    with ST.trava:
        tx = Tx(u)
        car = tx.get("cargas", cid)
        if not car:
            raise HTTPException(404, "Carga não encontrada.")
        if car["status"] != "montando":
            raise HTTPException(409, "Só cargas que ainda não saíram podem ser desfeitas.")
        _travada_no_armazem(car)
        car["id"] = cid
        _definir_pedidos_carga(tx, u, cid, car, [])
        tx.put("cargas", cid, None)
        tx.commit()
        return {"ok": True, **_parcial(p, tx)}


def _travada_no_armazem(car: dict):
    """[WLOGISTICA] Depois que a montagem do palete começou, os pedidos da carga só mudam pelo ajuste do WLOGISTICA."""
    w = car.get("wlog") or {}
    if w.get("montagem") or w.get("doca"):
        raise HTTPException(409, "O armazém (WLOGISTICA) já está montando esta carga — retire ou agrupe pedidos pelo WLOGISTICA (Ajuste na carga).")


def exigir_wlog() -> bool:
    return (ST.config.get("wlog") or {}).get("exigir", True) is not False


def exigir_faturamento() -> bool:
    return bool((ST.config.get("plano") or {}).get("exigir_faturamento"))


def faturada(car: dict) -> bool:
    peds = car.get("pedidos") or []
    return bool(peds) and all((ST.dados["pedidos"].get(i) or {}).get("nf") for i in peds)


@router.post("/cargas/{cid}/faturar")
async def faturar_carga(cid: str, request: Request):
    """FATURAMENTO: registra a nota fiscal de cada pedido da carga (número digitado — a emissão
    da NF-e continua no sistema fiscal da empresa). Nota vazia = tira o faturamento do pedido."""
    u, p = _ctx(request, "faturar", "faturar cargas")
    c = await request.json()
    nfs = c.get("nfs") or {}
    with ST.trava:
        tx = Tx(u)
        car = tx.get("cargas", cid)
        if not car:
            raise HTTPException(404, "Carga não encontrada.")
        if car["status"] != "montando":
            raise HTTPException(409, "A carga já saiu.")
        n = 0
        for pid, num in nfs.items():
            if pid not in car["pedidos"]:
                continue
            ped = tx.get("pedidos", pid)
            num = re.sub(r"\s+", "", str(num or ""))[:20]
            atual = (ped.get("nf") or {}).get("numero", "")
            if num == atual:
                continue
            if num:
                ped["nf"] = {"numero": num, "serie": str((c.get("series") or {}).get(pid) or "")[:5], "em": agora(), "por": u.get("login", "")}
                _hist(ped, u, f"Faturado — NF {num}" + (f" (substitui a NF {atual})" if atual else ""))
            else:
                ped.pop("nf", None)
                _hist(ped, u, f"Faturamento removido (era NF {atual})")
            ped["atualizado_em"] = agora()
            tx.put("pedidos", pid, ped)
            n += 1
        car["atualizado_em"] = agora()
        tx.put("cargas", cid, car)
        tx.commit()
        return {"ok": True, "alterados": n, "faturada": faturada(ST.dados["cargas"][cid]), **_parcial(p, tx)}


# ══════════════════════════════════════════════════════════════════════════════
# NF-e DA CARGA: importar o PDF das notas completas → DANFE SIMPLIFICADO (etiqueta térmica)
# ══════════════════════════════════════════════════════════════════════════════
def _doc_cliente(ped: dict) -> str:
    import nf_simplificada as NFS
    return NFS.so_digitos((ST.dados["parceiros"].get(ped.get("cliente_id") or "") or {}).get("doc"))


def casar_nf(nf: dict, pids: list) -> tuple[str, str]:
    """Qual pedido da carga é desta NF: (pid, como casou). Ordem: mesma chave → mesmo nº de NF já digitado →
    'Pedido de venda' da nota + documento do cliente → documento do cliente (único) → nome do cliente (único)."""
    import nf_simplificada as NFS
    peds = [(pid, ST.dados["pedidos"].get(pid) or {}) for pid in pids]
    doc = NFS.so_digitos(nf.get("dest_doc"))
    for pid, p in peds:
        if (p.get("nf") or {}).get("chave") == nf.get("chave"):
            return pid, "mesma chave"
    for pid, p in peds:
        if NFS.so_digitos((p.get("nf") or {}).get("numero")).lstrip("0") == str(nf.get("numero") or "").lstrip("0") and nf.get("numero"):
            return pid, "nº da NF já informado"
    po = str(nf.get("pedido_origem") or "")
    if po:
        for pid, p in peds:
            if str(p.get("numero")) == po and (not doc or not _doc_cliente(p) or _doc_cliente(p) == doc):
                return pid, f"pedido {po} da nota"
    if doc:
        achados = [pid for pid, p in peds if _doc_cliente(p) == doc]
        if len(achados) == 1:
            return achados[0], "CPF/CNPJ do cliente"
    nome = _sem_acento(nf.get("dest_nome"))
    if nome:
        achados = [pid for pid, p in peds if _sem_acento(p.get("cliente_nome")) == nome]
        if len(achados) == 1:
            return achados[0], "nome do cliente"
    return "", ""


def _sem_acento(t) -> str:
    import unicodedata
    s = unicodedata.normalize("NFD", str(t or ""))
    return re.sub(r"[^A-Z0-9]", "", "".join(ch for ch in s if unicodedata.category(ch) != "Mn").upper())


NF_CAMPOS = ("chave", "numero", "serie", "modelo", "protocolo", "emissao", "valor", "tipo", "emit_nome", "emit_cnpj", "emit_ie", "emit_uf",
             "dest_nome", "dest_doc", "dest_ie", "dest_uf", "dest_end", "dest_bairro", "dest_cep", "dest_cidade", "dest_fone",
             "volumes", "especie", "peso_bruto", "pedido_origem", "itens")


@router.post("/cargas/{cid}/nf/ler")
async def ler_nfs_da_carga(cid: str, request: Request):
    """Lê o PDF com as NF-e completas (base64) e sugere o pedido da carga de cada nota. Não grava nada."""
    import base64
    import nf_simplificada as NFS
    _ctx(request, "faturar", "faturar cargas")
    c = await request.json()
    try:
        dados = base64.b64decode(str(c.get("pdf") or "").split(",")[-1], validate=False)
        notas = NFS.ler_pdf(dados)
    except Exception as ex:  # noqa: BLE001
        raise HTTPException(400, f"Não consegui ler este PDF ({type(ex).__name__}). Use o PDF do DANFE gerado pelo sistema fiscal.")
    if not notas:
        raise HTTPException(400, "Nenhuma NF-e encontrada no PDF (a chave de acesso não foi lida). O PDF precisa ser o DANFE com texto, não uma foto/scan.")
    with ST.trava:
        car = ST.dados["cargas"].get(cid)
        if not car:
            raise HTTPException(404, "Carga não encontrada.")
        out = []
        for nf in notas:
            pid, como = casar_nf(nf, car.get("pedidos") or [])
            out.append({"nf": nf, "pid": pid, "como": como})
        return {"notas": out, "pedidos": car.get("pedidos") or []}


@router.post("/cargas/{cid}/nf/aplicar")
async def aplicar_nfs_da_carga(cid: str, request: Request):
    """Grava a NF-e lida em cada pedido escolhido (conta como faturado)."""
    import nf_simplificada as NFS
    u, p = _ctx(request, "faturar", "faturar cargas")
    c = await request.json()
    with ST.trava:
        tx = Tx(u)
        car = tx.get("cargas", cid)
        if not car:
            raise HTTPException(404, "Carga não encontrada.")
        if car["status"] != "montando":
            raise HTTPException(409, "A carga já saiu.")
        usados, n = set(), 0
        for v in c.get("vinculos") or []:
            pid, nf = str(v.get("pid") or ""), v.get("nf") or {}
            if not pid or pid not in car["pedidos"]:
                continue
            if not NFS.chave_valida(nf.get("chave")) or nf["chave"] in usados:
                raise HTTPException(400, f"Chave de acesso inválida ou repetida na NF {nf.get('numero') or ''}.")
            usados.add(nf["chave"])
            ped = tx.get("pedidos", pid)
            atual = ped.get("nf") or {}
            if atual.get("chave") == nf["chave"]:
                continue
            reg = {k: nf.get(k) for k in NF_CAMPOS if nf.get(k) not in (None, "")}
            reg["itens"] = [{"codigo": str(i.get("codigo") or "")[:40], "desc": str(i.get("desc") or "")[:120], "un": str(i.get("un") or "")[:6],
                             "qtd": float(i.get("qtd") or 0)} for i in (nf.get("itens") or [])[:60]]
            reg.update(numero=str(int(NFS.so_digitos(nf.get("numero")) or 0)), em=agora(), por=u.get("login", ""), origem="pdf")
            ped["nf"] = reg
            _hist(ped, u, f"Faturado — NF {reg['numero']} série {reg.get('serie') or ''} (importada do PDF)"
                  + (f" (substitui a NF {atual.get('numero')})" if atual.get("numero") and atual.get("numero") != reg["numero"] else ""))
            ped["atualizado_em"] = agora()
            tx.put("pedidos", pid, ped)
            n += 1
        car["atualizado_em"] = agora()
        tx.put("cargas", cid, car)
        tx.commit()
        return {"ok": True, "alterados": n, "faturada": faturada(ST.dados["cargas"][cid]), **_parcial(p, tx)}


def etiqueta_extra(pid: str, ped: dict, car: dict | None = None) -> dict:
    """Bloco 'Entrega' da etiqueta com os dados do pedido do hub (endereço completo, itens, carga e parada). Sem palavra-chave."""
    end = ped.get("endereco") or {}
    prod = lambda i: (ST.dados["produtos"].get(i) or {}).get("nome") or "Produto"
    itens = ped.get("pendentes") or ped.get("itens") or []
    ex = {"pedido": ped.get("numero"),
          "endereco": ", ".join(x for x in (" ".join(y for y in (end.get("logradouro"), end.get("numero")) if y), end.get("complemento"), end.get("bairro")) if x),
          "cidade": " - ".join(x for x in (end.get("cidade"), end.get("uf")) if x), "cep": end.get("cep") or "", "telefone": ped.get("telefone") or "",
          "itens": [{"qtd": i.get("qtd"), "desc": prod(i.get("produto_id"))} for i in itens]}
    if car:
        ex["carga"] = car.get("numero")
        pids = car.get("pedidos") or []
        if pid in pids:
            ex["parada"] = pids.index(pid) + 1
    return {k: v for k, v in ex.items() if v not in (None, "", [])}


def etiquetas_da_carga(cid: str, so_pid: str = "", mostrar_valor: bool = True) -> tuple[bytes, int]:
    import nf_simplificada as NFS
    car = ST.dados["cargas"].get(cid)
    if not car:
        raise HTTPException(404, "Carga não encontrada.")
    notas = []
    for pid in car.get("pedidos") or []:
        if so_pid and pid != so_pid:
            continue
        ped = ST.dados["pedidos"].get(pid) or {}
        nf = ped.get("nf") or {}
        if NFS.chave_valida(nf.get("chave")):
            notas.append((nf, etiqueta_extra(pid, ped, car)))
    if not notas:
        raise HTTPException(404, "Nenhum pedido desta carga tem a NF-e importada (importe o PDF das notas em Faturar).")
    return NFS.etiquetas_pdf(notas, mostrar_valor=mostrar_valor, titulo=f"Etiquetas NF - carga {car.get('numero')}"), len(notas)


@router.get("/cargas/{cid}/etiquetas")
def etiquetas_carga(cid: str, request: Request, pid: str = ""):
    """PDF com uma etiqueta (DANFE Simplificado, 100 × 150 mm) por pedido faturado da carga, na ordem das paradas."""
    u, p = _ctx(request)
    with ST.trava:
        pdf, n = etiquetas_da_carga(cid, pid, mostrar_valor=p["campos"].get("preco", "editar") != "oculto")
        num = ST.dados["cargas"][cid].get("numero")
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="etiquetas_carga_{num}.pdf"'})


@router.get("/pedidos/{pid}/comprovante")
def comprovante_pedido(pid: str, request: Request):
    """PDF do comprovante de entrega (WROUTER): quem recebeu, palavra, assinatura, foto, GPS e código de integridade."""
    _ctx(request)
    import wrouter
    return wrouter.comprovante_pdf_resposta(pid)


@router.get("/pedidos/{pid}/etiqueta")
def etiqueta_pedido(pid: str, request: Request):
    import nf_simplificada as NFS
    u, p = _ctx(request)
    with ST.trava:
        ped = ST.dados["pedidos"].get(pid)
        if not ped:
            raise HTTPException(404, "Pedido não encontrado.")
        nf = ped.get("nf") or {}
        if not NFS.chave_valida(nf.get("chave")):
            raise HTTPException(404, "Este pedido ainda não tem a NF-e importada.")
        car = next((v for v in ST.dados["cargas"].values() if pid in (v.get("pedidos") or [])), None)
        pdf = NFS.etiquetas_pdf([(nf, etiqueta_extra(pid, ped, car))], mostrar_valor=p["campos"].get("preco", "editar") != "oculto")
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="nf_{nf.get("numero")}_etiqueta.pdf"'})


@router.post("/cargas/{cid}/sair")
async def sair_carga(cid: str, request: Request):
    u, p = _ctx(request, "cargas", "liberar cargas")
    with ST.trava:
        tx = Tx(u)
        car = tx.get("cargas", cid)
        if car and exigir_wlog():
            import wlogistica
            if not wlogistica.liberada(car):
                raise HTTPException(409, "A carga ainda não foi LIBERADA pelo armazém (WLOGISTICA): falta a montagem do palete e a conferência na doca.")
        if car and exigir_faturamento() and not faturada(car):
            raise HTTPException(409, "A carga ainda não foi FATURADA: informe a nota fiscal de todos os pedidos (botão Faturar).")
        _sair(tx, u, cid)
        tx.commit()
        return {"ok": True, **_parcial(p, tx)}


def _sair(tx: Tx, u: dict, cid: str, em=None):
    car = tx.get("cargas", cid)
    if not car:
        raise HTTPException(404, "Carga não encontrada.")
    if car["status"] != "montando":
        raise HTTPException(409, "Essa carga já saiu.")
    if not car["pedidos"]:
        raise HTTPException(400, "Carga vazia.")
    for pid in car["pedidos"]:
        ped = tx.get("pedidos", pid)
        for it in ped.get("pendentes", []):
            tx.mover(it["produto_id"], it["qtd"], "reservado", "transito", "saida_rota", ref=f"CARGA {car['numero']} · PED {ped['numero']}", em=em)
        ped["reservado"] = False
        ped["status"] = "em_rota"
        _hist(ped, u, f"Saiu para entrega (carga {car['numero']})", em)
        ped["atualizado_em"] = em or agora()
        tx.put("pedidos", pid, ped)
    car["status"] = "em_rota"
    car["saiu_em"] = em or agora()
    car["atualizado_em"] = em or agora()
    tx.put("cargas", cid, {k: v for k, v in car.items() if k != "id"})


@router.post("/cargas/{cid}/baixa")
async def baixa_entrega(cid: str, request: Request):
    u, p = _ctx(request, "baixa", "dar baixa de entregas")
    c = await request.json()
    with ST.trava:
        tx = Tx(u)
        _baixa(tx, u, cid, c)
        tx.commit()
        resposta = {"ok": True, **_parcial(p, tx)}
    # Avaria / recusa / ausência → ticket automático no módulo Tickets (se ligado em Ajustes).
    # Em segundo plano: a baixa nunca espera nem falha por causa disso.
    if c.get("resultado") in ("avaria", "recusado", "ausente") and (ST.dados["pedidos"].get(str(c.get("pedido_id") or "")) or {}).get("tipo") != "servico":
        try:
            import tickets
            banco.thread(tickets.auto_de_baixa, str(c.get("pedido_id") or ""), c.get("resultado"), str(c.get("motivo") or ""), u)
        except Exception as ex:  # noqa: BLE001
            print(f"[erp] não abriu ticket automático: {ex}")
    return resposta


def _baixa(tx: Tx, u: dict, cid: str, c: dict, em=None):
    car = tx.get("cargas", cid)
    if not car:
        raise HTTPException(404, "Carga não encontrada.")
    if car["status"] != "em_rota":
        raise HTTPException(409, "A carga precisa estar em rota para dar baixa.")
    pid = str(c.get("pedido_id") or "")
    if pid not in car["pedidos"]:
        raise HTTPException(400, "Pedido não pertence a essa carga.")
    if pid in car.get("baixas", {}):
        raise HTTPException(409, "Esse pedido já teve baixa nessa carga.")
    ped = tx.get("pedidos", pid)
    res = c.get("resultado")
    if res not in ("entregue", "ausente", "avaria", "recusado"):
        raise HTTPException(400, "Resultado inválido.")
    if ped.get("tipo") == "servico" and res != "entregue":
        res = "ausente"   # serviço: só SUCESSO (entregue) ou FALHOU (volta a reagendar; itens, se houver, voltam reservados)
    antes = _copia({k: ped.get(k) for k in CAMPOS_DESFAZER})   # [WROUTER] para poder desfazer a baixa
    movs0 = len(tx.movs)
    ref = f"CARGA {car['numero']} · PED {ped['numero']}"
    pend = {i["produto_id"]: i["qtd"] for i in ped.get("pendentes", [])}
    avariados = {}
    if res == "avaria":
        for it in c.get("avariados") or []:
            q = _int(it.get("qtd"))
            pr = str(it.get("produto_id") or "")
            if q > 0:
                if q > pend.get(pr, 0):
                    raise HTTPException(400, "Quantidade avariada maior que a enviada.")
                avariados[pr] = avariados.get(pr, 0) + q
        if not avariados:
            raise HTTPException(400, "Informe quais itens chegaram avariados.")
    motivo = str(c.get("motivo") or "")
    if res == "entregue" or res == "avaria":
        for pr, q in pend.items():
            bom = q - avariados.get(pr, 0)
            if bom > 0:
                tx.mover(pr, bom, "transito", "entregue", "entrega", ref=ref, em=em)
            if avariados.get(pr):
                tx.mover(pr, avariados[pr], "transito", "triagem", "retorno_avaria", ref=ref, obs=motivo, em=em,
                         extra={"motivo": motivo, "pedido_id": pid})
        for it in ped.get("recolher", []):                     # troca: o que foi recolhido do cliente
            tx.mover(it["produto_id"], it["qtd"], EXTERNO, "triagem", "recolha_troca", ref=ref, obs=ped.get("motivo_troca", ""), em=em,
                     extra={"motivo": ped.get("motivo_troca", ""), "pedido_id": pid})
        ped["recolher_feito"] = bool(ped.get("recolher"))
        if avariados:
            ped["pendentes"] = [{"produto_id": k, "qtd": v} for k, v in avariados.items()]
            ped["status"] = "reagendar"
            ped["pendencia"] = "reposicao"
            try:
                _reservar(tx, ped, em)
                ped["sem_estoque"] = False
            except HTTPException:
                ped["reservado"] = False
                ped["sem_estoque"] = True
        else:
            ped["pendentes"] = []
            ped["status"] = "entregue"
            ped["pendencia"] = ""
            ped["entregue_em"] = em or agora()
    elif res == "ausente":
        for pr, q in pend.items():
            tx.mover(pr, q, "transito", "reservado", "retorno_ausente", ref=ref, obs=motivo, em=em)
        ped["reservado"] = True
        ped["status"] = "reagendar"
        ped["pendencia"] = "ausente"
    elif res == "recusado":
        for pr, q in pend.items():
            tx.mover(pr, q, "transito", "triagem", "recusa", ref=ref, obs=motivo, em=em, extra={"motivo": motivo, "pedido_id": pid})
        ped["status"] = "recusado"
        ped["pendentes"] = []
        ped["pendencia"] = ""
    _esperar_no_cd(tx, car, pid, ped, res, pend, avariados, motivo)
    tent = {"n": len(ped.get("tentativas", [])) + 1, "data": car["data"], "carga_id": cid, "carga": car["numero"],
            "motorista_id": car.get("motorista_id") or car.get("veiculo_id", ""), "resultado": res, "motivo": motivo,
            "avariados": [{"produto_id": k, "qtd": v} for k, v in avariados.items()],
            "obs": str(c.get("obs") or ""), "recebedor": str(c.get("recebedor") or ""), "em": em or agora(), "por": u.get("login", "")}
    ped.setdefault("tentativas", []).append(tent)
    ped["carga_id"] = ""
    ped["agendamento"] = None if ped["status"] == "reagendar" else ped.get("agendamento")
    rot = {"entregue": "Entregue", "ausente": "Ausente", "avaria": "Entregue com avaria — reposição pendente", "recusado": "Recusado pelo cliente"}[res]
    if ped.get("tipo") == "servico":
        rot = f"{rotulo_servico(ped)}: SUCESSO" if res == "entregue" else f"{rotulo_servico(ped)}: FALHOU — reagendar"
    _hist(ped, u, f"Tentativa {tent['n']}: {rot}" + (f" ({motivo})" if motivo else ""), em)
    ped["atualizado_em"] = em or agora()
    tx.put("pedidos", pid, ped)
    car.setdefault("baixas", {})[pid] = res
    car.setdefault("baixas_det", {})[pid] = {"antes": antes, "movs": [m["id"] for m in tx.movs[movs0:]], "em": em or agora(), "por": u.get("login", "")}
    if len(car["baixas"]) == len(car["pedidos"]):
        car["status"] = "finalizada"
        car["fechada_em"] = em or agora()
    car["atualizado_em"] = em or agora()
    tx.put("cargas", cid, {k: v for k, v in car.items() if k != "id"})


CAMPOS_DESFAZER = ("pendentes", "status", "pendencia", "reservado", "sem_estoque", "agendamento", "recolher_feito", "entregue_em", "carga_id", "tentativas")


def desfazer_baixa(tx: Tx, u: dict, cid: str, pid: str, motivo: str, em=None) -> dict:
    """[WROUTER] Desfaz a baixa de um pedido da carga (o motorista errou ou a frota reabriu):
    estorna os movimentos de estoque daquela baixa, devolve o pedido para "em rota" e tira do
    retorno do armazém as peças que ainda não foram recebidas."""
    car = tx.get("cargas", cid)
    if not car:
        raise HTTPException(404, "Carga não encontrada.")
    det = (car.get("baixas_det") or {}).get(pid)
    if pid not in (car.get("baixas") or {}) or not det:
        raise HTTPException(409, "Este pedido não tem baixa para desfazer.")
    w = car.get("wlog") or {}
    its = [x for x in (w.get("retorno") or {}).get("itens") or [] if x.get("pid") == pid]
    if any(x.get("recebido") or x.get("nao_voltou") for x in its):
        raise HTTPException(409, "O armazém já recebeu peça deste pedido no retorno — corrija pelo ERP/WLOGISTICA.")
    ped = tx.get("pedidos", pid)
    for mid in reversed(det.get("movs") or []):
        m = ST.dados["movimentos"].get(mid) or next((x for x in tx.movs if x["id"] == mid), None)
        if m:
            tx.mover(m["produto_id"], m["qtd"], m["para"], m["de"], "estorno_baixa", ref=m.get("ref", ""), obs=motivo, em=em)
    ped.update(_copia(det["antes"]))
    _hist(ped, u, f"Baixa desfeita ({motivo})" if motivo else "Baixa desfeita", em)
    ped["atualizado_em"] = em or agora()
    tx.put("pedidos", pid, ped)
    car["baixas"].pop(pid, None)
    car["baixas_det"].pop(pid, None)
    if w.get("retorno"):
        w["retorno"]["itens"] = [x for x in w["retorno"]["itens"] if x.get("pid") != pid]
        w["retorno"]["fim"] = None
    if car.get("status") == "finalizada":
        car["status"] = "em_rota"
        car.pop("fechada_em", None)
    car["atualizado_em"] = em or agora()
    tx.put("cargas", cid, {k: v for k, v in car.items() if k != "id"})
    return ped


def _esperar_no_cd(tx: Tx, car: dict, pid: str, ped: dict, res: str, pend: dict, avariados: dict, motivo: str):
    """[WLOGISTICA] O que volta para o CD nesta baixa vira peça a RECEBER no Retorno do armazém."""
    try:
        import wlogistica as W
    except Exception:  # noqa: BLE001
        return
    if res in ("ausente", "recusado"):
        W.esperar_retorno(tx, car, pid, ped, [{"produto_id": k, "qtd": v} for k, v in pend.items()], res, motivo)
    elif res == "avaria":
        W.esperar_retorno(tx, car, pid, ped, [{"produto_id": k, "qtd": v} for k, v in avariados.items()], "avaria", motivo)
    if res in ("entregue", "avaria") and ped.get("recolher"):
        W.esperar_retorno(tx, car, pid, ped, ped["recolher"], "recolha", ped.get("motivo_troca") or "troca")


# ══════════════════════════════════════════════════════════════════════════════
# CONFIGURAÇÃO
# ══════════════════════════════════════════════════════════════════════════════
@router.put("/config")
async def salvar_config(request: Request):
    u, p = _ctx(request, "configurar", "configurar o ERP")
    c = await request.json()
    with ST.trava:
        tx = Tx(u)
        cfg = tx.config()
        if "empresa" in c:
            cfg["empresa"] = str(c["empresa"] or "").strip() or "Minha Empresa"
        if isinstance(c.get("rotulos"), dict):
            for k, v in c["rotulos"].items():
                if k in LOCAIS and str(v).strip():
                    cfg["rotulos"][k] = str(v).strip()[:40]
        for k in ("janelas", "motivos_avaria", "motivos_ausencia", "motivos_troca", "categorias"):
            if isinstance(c.get(k), list):
                cfg[k] = [str(x).strip()[:40] for x in c[k] if str(x).strip()][:30]
        tx.commit()
        return {"ok": True, "config": {k: v for k, v in ST.config.items() if k != "seq"}}


# ══════════════════════════════════════════════════════════════════════════════
# BACKUP E ZERAR — começar do zero (só administrador)
# ══════════════════════════════════════════════════════════════════════════════
def _ler_tudo_do_banco() -> dict:
    """Lê TODAS as coleções do ERP direto do banco (não só o que está na memória)."""
    db = banco.db()
    out = {k: {d.id: d.to_dict() or {} for d in db.collection(col).stream(timeout=120)} for k, col in COLS.items()}
    snap = db.collection("erp_config").document("geral").get(timeout=banco.TIMEOUT)
    out["config"] = snap.to_dict() if snap.exists else {}
    return out


@router.get("/backup")
def backup(request: Request):
    u, p = _ctx(request, "configurar", "baixar o backup")
    dados = _ler_tudo_do_banco()
    corpo = json.dumps({"gerado_em": datetime.now(FUSO).isoformat(timespec="seconds"), "por": u.get("login"), "dados": dados},
                       ensure_ascii=False, default=str)
    nome = "erp_backup_" + datetime.now(FUSO).strftime("%Y-%m-%d_%H%M") + ".json"
    return Response(corpo, media_type="application/json", headers={"Content-Disposition": f'attachment; filename="{nome}"'})


@router.post("/zerar")
async def zerar(request: Request):
    u, p = _ctx(request, "configurar", "zerar o ERP")
    if not u.get("admin"):
        raise HTTPException(403, "Só o administrador pode zerar o ERP.")
    c = await request.json()
    if str(c.get("confirmar") or "").strip().upper() != "ZERAR":
        raise HTTPException(400, "Digite ZERAR para confirmar.")
    manter_cfg = bool(c.get("manter_config", True))
    db = banco.db()
    apagados = {}
    with ST.trava:
        for k, col in COLS.items():
            refs = [d.reference for d in db.collection(col).stream(timeout=120)]
            for i in range(0, len(refs), 400):
                lote = db.batch()
                for r in refs[i:i + 400]:
                    lote.delete(r)
                lote.commit(timeout=120)
            apagados[k] = len(refs)
            ST.dados[k] = {}
        cfg_ref = db.collection("erp_config").document("geral")
        if manter_cfg:
            ST.config["seq"] = {k: 0 for k in CONFIG_PADRAO["seq"]}
            cfg_ref.set(ST.config, timeout=banco.TIMEOUT)
        else:
            cfg_ref.delete(timeout=banco.TIMEOUT)
            ST.config = json.loads(json.dumps(CONFIG_PADRAO))
        ST.carregado_em = time.time()
    log.warning("ERP zerado por %s: %s", u.get("login"), apagados)
    return {"ok": True, "apagados": apagados}


# ══════════════════════════════════════════════════════════════════════════════
# DADOS DE EXEMPLO — roda o motor de verdade (mesmas regras), datas no passado
# ══════════════════════════════════════════════════════════════════════════════
@router.post("/exemplo")
def exemplo(request: Request):
    u, p = _ctx(request, "configurar", "carregar exemplos")
    with ST.trava:
        if ST.dados["produtos"] or ST.dados["pedidos"]:
            raise HTTPException(409, "O ERP já tem dados. Exemplo só em base vazia.")
        rnd = random.Random(7)
        base = datetime.now(FUSO)
        quando = lambda d, h=8: (base - timedelta(days=d)).replace(hour=h, minute=rnd.randint(0, 59), second=0).strftime("%Y-%m-%dT%H:%M:%S")
        dia = lambda d: (base - timedelta(days=d)).strftime("%Y-%m-%d")

        tx = Tx(u)
        cfg = tx.config()
        cfg["empresa"] = "Empresa Exemplo"
        cfg["categorias"] = ["Colchões", "Bases", "Travesseiros", "Acessórios"]
        prods = [("COL-138-D33", "Colchão Casal D33 138x188", "Colchões", 620, 1290, 6), ("COL-158-MOL", "Colchão Queen Molas 158x198", "Colchões", 1180, 2490, 4),
                 ("COL-088-D28", "Colchão Solteiro D28 88x188", "Colchões", 310, 690, 8), ("BAS-138", "Base Box Casal 138x188", "Bases", 380, 790, 5),
                 ("BAS-158", "Base Box Queen 158x198", "Bases", 460, 990, 4), ("TRA-VIS", "Travesseiro Viscoelástico", "Travesseiros", 45, 129, 30),
                 ("TRA-FIB", "Travesseiro Fibra", "Travesseiros", 18, 49, 40), ("PRO-138", "Protetor Impermeável Casal", "Acessórios", 35, 99, 15)]
        pids = []
        forn_id = _id()
        tx.put("parceiros", forn_id, {"tipo": "fornecedor", "nome": "Fábrica Sono Bom Ltda", "doc": "12.345.678/0001-90", "telefone": "(11) 4000-1000",
                                       "email": "vendas@sonobom.exemplo", "ativo": True, "criado_em": quando(60), "atualizado_em": quando(60)})
        for sku, nome, cat, custo, preco, minimo in prods:
            pid = _id()
            tx.put("produtos", pid, {"sku": sku, "nome": nome, "categoria": cat, "unidade": "un", "custo": custo, "preco": preco,
                                     "fornecedor_id": forn_id, "minimo": minimo, "volumes": 2 if cat == "Bases" else 1, "ativo": True,
                                     "criado_em": quando(60), "atualizado_em": quando(60)})
            tx.put("saldos", pid, {l: 0 for l in LOCAIS})
            pids.append(pid)
        nomes = ["Ana Paula Ribeiro", "Bruno Carvalho", "Camila Fernandes", "Diego Martins", "Eduarda Lopes", "Felipe Araújo", "Gabriela Nunes",
                 "Henrique Barros", "Isabela Moura", "João Vitor Sales", "Larissa Castro", "Marcos Teixeira", "Natália Freitas", "Otávio Rezende",
                 "Patrícia Gomes", "Rafael Duarte", "Sabrina Pires", "Thiago Monteiro"]
        bairros = ["Centro", "Jardim América", "Vila Nova", "Parque das Flores", "Boa Vista", "Santa Cruz"]
        clis = []
        for i, n in enumerate(nomes):
            cid = _id()
            tx.put("parceiros", cid, {"tipo": "cliente", "nome": n, "telefone": f"(11) 9{rnd.randint(1000, 9999)}-{rnd.randint(1000, 9999)}",
                                      "doc": f"{rnd.randint(100, 999)}.{rnd.randint(100, 999)}.{rnd.randint(100, 999)}-{rnd.randint(10, 99)}",
                                      "endereco": {"logradouro": f"Rua {['das Acácias', 'Sete de Setembro', 'XV de Novembro', 'Bela Vista', 'dos Ipês'][i % 5]}",
                                                   "numero": str(rnd.randint(10, 999)), "complemento": "", "bairro": bairros[i % 6], "cidade": "São Paulo",
                                                   "uf": "SP", "cep": f"0{rnd.randint(1000, 9999)}-{rnd.randint(100, 999)}", "referencia": ""},
                                      "ativo": True, "criado_em": quando(50), "atualizado_em": quando(50)})
            clis.append(cid)
        mots, veis = [], []
        for n in ["Carlos Motorista", "Rogério Silva", "Wagner Souza"]:
            i = _id(); mots.append(i)
            tx.put("parceiros", i, {"tipo": "motorista", "nome": n, "telefone": "(11) 98888-0000", "ativo": True, "criado_em": quando(50), "atualizado_em": quando(50)})
        for placa, cap in [("ABC-1D23 · Baú 3/4", 24), ("XYZ-9F87 · VUC", 16)]:
            i = _id(); veis.append(i)
            tx.put("parceiros", i, {"tipo": "veiculo", "nome": placa, "placa": placa[:8], "capacidade": cap, "ativo": True, "criado_em": quando(50), "atualizado_em": quando(50)})
        for pid, (_, _, _, custo, _, minimo) in zip(pids, prods):
            tx.mover(pid, minimo * 5, EXTERNO, "disponivel", "entrada", ref="NF 10234", em=quando(40), extra={"fornecedor_id": forn_id})
        # pedidos ao longo de 5 semanas, em cargas reais
        resultados = ["entregue"] * 15 + ["ausente"] * 3 + ["avaria"] * 3 + ["recusado"]
        for semana in range(5, 0, -1):
            d0 = semana * 7
            peds = []
            # quem ficou ausente / com reposição na semana anterior volta na carga desta semana
            for pid, pd in list(ST.dados["pedidos"].items()) + [(k[1], v) for k, v in tx.mud.items() if k[0] == "pedidos" and v]:
                pd = tx.get("pedidos", pid)
                if pd and pd["status"] == "reagendar" and pd.get("reservado") and pid not in peds and len(peds) < 3:
                    pd["status"] = "agendado"
                    pd["agendamento"] = {"data": dia(d0), "janela": "Tarde", "obs": "Reagendado"}
                    _hist(pd, u, "Reagendado", quando(d0 + 1))
                    tx.put("pedidos", pid, pd)
                    peds.append(pid)
            for k in range(8 - len(peds) // 2):
                itens = [{"produto_id": pids[rnd.choice([0, 1, 2])], "qtd": 1}]
                if rnd.random() < .5:
                    itens.append({"produto_id": pids[3 if itens[0]["produto_id"] == pids[0] else 4], "qtd": 1})
                if rnd.random() < .6:
                    itens.append({"produto_id": pids[rnd.choice([5, 6])], "qtd": rnd.choice([1, 2])})
                ped = _novo_pedido(tx, u, p, {"cliente_id": rnd.choice(clis), "itens": itens, "confirmar": True}, em=quando(d0 + 3, 10))
                ped_db = tx.get("pedidos", ped["id"])
                ped_db["status"] = "agendado"
                ped_db["agendamento"] = {"data": dia(d0), "janela": rnd.choice(["Manhã", "Tarde"]), "obs": ""}
                _hist(ped_db, u, "Agendado", quando(d0 + 2))
                tx.put("pedidos", ped["id"], ped_db)
                peds.append(ped["id"])
            meio = (len(peds) + 1) // 2
            for lote_i, lote in enumerate([peds[:meio], peds[meio:]]):
                car = _nova_carga(tx, u, {"data": dia(d0), "veiculo_id": veis[lote_i], "motorista_id": mots[(semana + lote_i) % 3], "pedidos": lote}, em=quando(d0, 6))
                _sair(tx, u, car["id"], em=quando(d0, 7))
                for pid in lote:
                    res = rnd.choice(resultados)
                    c = {"pedido_id": pid, "resultado": res, "recebedor": "Cliente"}
                    if res == "avaria":
                        pend = tx.get("pedidos", pid)["pendentes"]
                        c["avariados"] = [{"produto_id": pend[0]["produto_id"], "qtd": 1}]
                        c["motivo"] = rnd.choice(["Transporte", "Embalagem", "Manuseio"])
                    if res == "ausente":
                        c["motivo"] = rnd.choice(["Cliente ausente", "Endereço não localizado"])
                    if res == "recusado":
                        c["motivo"] = "Desistência"
                    _baixa(tx, u, car["id"], c, em=quando(d0, rnd.randint(9, 17)))
        # alguns retornos já destinados
        tri = [(pid, s["triagem"]) for pid in pids for s in [tx.saldo(pid)] if s["triagem"] > 0]
        for j, (pid, q) in enumerate(tri[:2]):
            destino = ["assistencia", "disponivel", "fornecedor"][j % 3]
            tx.mover(pid, 1, "triagem", destino, "destinacao", obs="Inspeção", em=quando(3, 15), extra={"condicao": "avariado" if destino != "disponivel" else "novo"})
        # pedidos de hoje/amanhã para operar
        for k in range(5):
            ped = _novo_pedido(tx, u, p, {"cliente_id": clis[k], "itens": [{"produto_id": pids[k % 3], "qtd": 1}, {"produto_id": pids[5], "qtd": 2}], "confirmar": k < 4}, em=quando(1, 11))
            if k < 3:
                pd = tx.get("pedidos", ped["id"])
                pd["status"] = "agendado"
                pd["agendamento"] = {"data": (base + timedelta(days=1)).strftime("%Y-%m-%d"), "janela": "Manhã", "obs": ""}
                _hist(pd, u, "Agendado")
                tx.put("pedidos", ped["id"], pd)
        tx.commit()
        return {"ok": True}
