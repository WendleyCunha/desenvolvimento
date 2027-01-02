"""
hub/secretaria.py — API da SECRETARIA (Parque Aliança) no hub.
─────────────────────────────────────────────────────────────────────────────
Lê e grava AS MESMAS coleções do Streamlit (admin-parquealianca) e do
formulário público (relatoriosparquealianca) — os três continuam em sincronia:

    membros_v2/{nome}                       cadastro (id = nome, igual ao Streamlit)
    relatorios_parque_alianca/{id}          relatórios (formulário + baixas)
    congregacoes/parque_alianca/assistencia/{tipo}_{AAAA-AAAA}   S-88 mensal (Streamlit)

E acrescenta (só o hub usa; o Streamlit ignora):
    congregacoes/parque_alianca/assistencia_reunioes/{AAAA-MM-DD}_{meio|fim}
    congregacoes/parque_alianca/fechamentos/{AAAA-MM}     S-1 "fotografado" ao fechar o mês
    congregacoes/parque_alianca/config/secretaria         grupos, pastas, regras, IT

Campos novos que o hub grava nos relatórios (o Streamlit ignora, não quebra nada):
    mes_chave "AAAA-MM", membro_id, origem, atualizado_por/_em
Excluir = status_validacao "EXCLUIDO" (os dois sistemas já escondem esse valor).

COTA GRÁTIS DO FIRESTORE — leitura econômica:
  • tudo fica em memória; o que o hub grava atualiza a memória na hora;
  • a cada 60 s (só quando alguém abre a tela) busca apenas os relatórios NOVOS
    (data_envio/timestamp maior que o último visto);
  • a cada 10 min relê o mês atual e o anterior (pega edições feitas no Streamlit);
  • leitura completa: na 1ª abertura, a cada 6 h ou pelo botão "Recarregar tudo".
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from datetime import date, datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

import acesso
import governanca
import banco
import secretaria_pdf as PDF
import secretaria_regras as R

router = APIRouter(prefix="/api/secretaria")
MOD = "secretaria"
COL_MEMBROS = "membros_v2"
COL_REL = "relatorios_parque_alianca"
CONG = "parque_alianca"
TIPOS_REUNIAO = {"meio": "Reunião do Meio de Semana", "fim": "Reunião do Fim de Semana"}
CAMPOS_SENSIVEIS = ["data_nascimento", "data_batismo", "telefone_emergencia"]
CAMPOS_MEMBRO = ["nome_oficial", "categoria", "genero", "classe", "cargo", "status", "grupo", "data_nascimento",
                 "data_batismo", "telefone_emergencia", "surdo", "cego", "preso", "saiu_em", "saiu_motivo",
                 "inicio_chave", "mes_inicio", "observacao", "inativo_desde", "status_manual", "informado_publicador",
                 "transferencia", "carta_recebida", "carta_arquivos", "batismo_ok"]
GENEROS = ["", "Masculino", "Feminino"]
CLASSES = ["", "Outras ovelhas", "Ungido"]
CARGOS = ["Ancião", "Servo ministerial", "Pioneiro regular", "Pioneiro especial", "Missionário em campo"]

ITS_PADRAO = [
    {"titulo": "Secretário", "ref": "1:13"},
    {"titulo": "Mudança do irmão que serve como secretário", "ref": "1:26"},
    {"titulo": "Responsabilidades do secretário", "ref": "1:14"},
    {"titulo": "Análise das atividades dos pioneiros regulares", "ref": "14:5-7"},
    {"titulo": "Cartas de apresentação", "ref": "17:11"},
    {"titulo": "Correspondência e arquivo da congregação", "ref": "17:2, 6"},
    {"titulo": "Correspondências enviadas para o corpo de anciãos", "ref": "17:9"},
    {"titulo": "Preparativos para enfrentar desastres", "ref": "11:3.1; 11:11"},
    {"titulo": "Publicadores recém-batizados", "ref": "10:2.1"},
    {"titulo": "Recomendações para designação de anciãos e servos ministeriais", "ref": "5:7, 11"},
    {"titulo": "Registros de assistência às reuniões", "ref": "4:32.4; 16:12; 17:13"},
    {"titulo": "Registros de serviço de campo", "ref": "1:19.6; 3:15; 17:13-15"},
]
CONFIG_PADRAO = {"limite_aux": R.LIMITE_AUX_PADRAO, "corte_dia": R.CORTE_DIA_PADRAO, "grupos": [], "pastas": [],
                 "dia_meio": -1, "dia_fim": -1, "meta_regular": 600,
                 "its": ITS_PADRAO, "territorios_total": 0, "territorios_nao_trabalhados": 0, "visita_ultima": "",
                 "pedir_dados_publicador": True, "lembretes_ligado": True, "lembrete_hora": 9,
                 "campos_publicador": ["data_nascimento", "data_batismo", "telefone_emergencia", "genero", "grupo"],
                 # notificação "relatório recebido" no aparelho de quem enviou (link ou app) — editável em Ajustes
                 "aviso_recebido": {"ligado": True, "titulo": "Relatório recebido ✅",
                                    "texto": "Obrigado, {primeiro_nome}! Seu relatório de {mes} chegou ao secretário.",
                                    "segundos": 3}}


def aviso_recebido(nome: str, mes: str, protocolo: str) -> dict:
    """Mensagem da notificação de recebido, já com {nome}, {primeiro_nome}, {mes} e {protocolo} trocados."""
    a = {**CONFIG_PADRAO["aviso_recebido"], **(BASE.config().get("aviso_recebido") or {})}
    troca = {"nome": nome, "primeiro_nome": (nome.split() or [""])[0], "mes": mes, "protocolo": protocolo}
    fmt = lambda t: re.sub(r"\{(\w+)\}", lambda m: troca.get(m.group(1), m.group(0)), str(t or ""))   # noqa: E731
    return {"ligado": bool(a.get("ligado", True)), "titulo": fmt(a.get("titulo"))[:80] or "Relatório recebido",
            "texto": fmt(a.get("texto"))[:300], "segundos": max(0, min(60, int(a.get("segundos") or 0)))}


# ══════════════════════════════════════════════════════════════════════════════
# util
# ══════════════════════════════════════════════════════════════════════════════
def _db():
    return banco.db_teocracia()


def _cong():
    return _db().collection("congregacoes").document(CONG)


def _agora() -> str:
    return datetime.now(R.FUSO).strftime("%Y-%m-%dT%H:%M:%S")


def _json(v):
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float) and v != v:
        return None
    if isinstance(v, dict):
        return {str(k): _json(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_json(x) for x in v]
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _int(v, minimo=0, maximo=100000) -> int:
    try:
        n = int(round(float(v)))
    except (TypeError, ValueError):
        raise HTTPException(400, f"Número inválido: {v!r}") from None
    if not minimo <= n <= maximo:
        raise HTTPException(400, f"Valor fora do limite ({minimo}–{maximo}): {n}")
    return n


def _chave(v) -> str:
    if not R.chave_valida(v):
        raise HTTPException(400, "Mês inválido (use AAAA-MM).")
    return v


def _contexto(request: Request):
    u = acesso.exigir_usuario(request)
    esq = acesso.obter_esquema(MOD)
    if esq is None:
        raise HTTPException(404, "Módulo secretaria não encontrado (falta modulos/secretaria.html).")
    p = acesso.permissoes(u, MOD, esq)
    if not p["acoes"].get("acessar"):
        raise HTTPException(403, "Sem acesso à Secretaria.")
    if not banco.configurado():
        raise HTTPException(503, "Banco não configurado: falta FIRESTORE_CREDS no Render.")
    return u, p


def _exigir(p: dict, acao: str, texto: str):
    if not p["acoes"].get(acao):
        raise HTTPException(403, f"Sem permissão para {texto}.")


def _nivel(p: dict, campo: str) -> str:
    return p["campos"].get(campo, "editar")


# ══════════════════════════════════════════════════════════════════════════════
# MEMÓRIA (cache econômico)
# ══════════════════════════════════════════════════════════════════════════════
class _Base:
    INCREMENTAL, RECENTE, COMPLETA = 180, 3 * 3600, 12 * 3600   # dez/2026: menos leituras (cota grátis)

    def __init__(self) -> None:
        self.trava = threading.RLock()
        self.membros: dict[str, dict] | None = None
        self.rels: dict[str, dict] = {}
        self.t_completa = self.t_recente = self.t_incremental = 0.0
        self.ultimo_visto: datetime | None = None
        self.cfg: dict | None = None
        self.assist_mes: dict[str, dict] = {}      # doc_id → meses (Streamlit)
        self.t_assist: dict[str, float] = {}
        self.reunioes: dict[str, dict] | None = None
        self.fechamentos: dict[str, dict] | None = None
        self.leituras = 0
        self._linhas = None

    # ── relatórios ──
    def _marcar(self, d: dict):
        for campo in ("data_envio", "timestamp"):
            v = d.get(campo)
            if isinstance(v, datetime):
                v = v if v.tzinfo else v.replace(tzinfo=timezone.utc)
                if not self.ultimo_visto or v > self.ultimo_visto:
                    self.ultimo_visto = v

    def _guardar(self, docs):
        n = 0
        for doc in docs:
            d = doc.to_dict() or {}
            self.rels[doc.id] = {**d, "id": doc.id}
            self._marcar(d)
            n += 1
        self.leituras += n
        self._linhas = None
        return n

    def completa(self):
        with self.trava:
            self._ler_membros()
            self.rels = {}
            self.ultimo_visto = None
            self._guardar(_db().collection(COL_REL).stream(timeout=banco.TIMEOUT))
            self.t_completa = self.t_recente = self.t_incremental = time.time()
            self._linhas = None

    def _ler_membros(self):
        """Fichas ativas em self.membros; as renomeadas (guardadas, nunca apagadas) em self.renomeados."""
        todos = {d.id: (d.to_dict() or {}) for d in _db().collection(COL_MEMBROS).stream(timeout=banco.TIMEOUT)}
        self.leituras += len(todos)
        self.membros = {k: v for k, v in todos.items() if not v.get("renomeado_para") and not v.get("excluido_em")}
        self.renomeados = {k: v for k, v in todos.items() if v.get("renomeado_para")}
        self.excluidos = {k: v for k, v in todos.items() if v.get("excluido_em") and not v.get("renomeado_para")}

    def nome_ocupado(self, nome: str) -> str:
        """'' se o nome está livre; senão, por quê (ficha ativa ou ficha renomeada guardada)."""
        if nome in (self.membros or {}):
            return "Já existe um membro com esse nome."
        if nome in (getattr(self, "excluidos", None) or {}):
            return "Existe uma ficha excluída com esse nome (guardada no histórico). Use outro nome ou peça para restaurar."
        r = (getattr(self, "renomeados", None) or {}).get(nome)
        if r:
            return f"Esse nome é de uma ficha renomeada para \"{r.get('renomeado_para')}\" (guardada no histórico). Use outro nome."
        return ""

    def atualizar(self, forcar: bool = False):
        with self.trava:
            agora = time.time()
            if forcar or self.membros is None or agora - self.t_completa > self.COMPLETA:
                return self.completa()
            from google.cloud.firestore_v1.base_query import FieldFilter
            if agora - self.t_recente > self.RECENTE:
                atual = R.chave_por_data(datetime.now(R.FUSO), self.config().get("corte_dia", R.CORTE_DIA_PADRAO))
                rotulos = sorted(set(R.rotulos_possiveis(atual) + R.rotulos_possiveis(R.somar(atual, -1))))
                q = _db().collection(COL_REL).where(filter=FieldFilter("mes_referencia", "in", rotulos))
                docs = list(q.stream(timeout=banco.TIMEOUT))
                self._guardar(docs)
                vistos = {doc.id for doc in docs}
                # some do cache o que foi apagado direto no banco (só nesses meses)
                for rid, r in list(self.rels.items()):
                    if r.get("mes_referencia") in rotulos and rid not in vistos:
                        self.rels.pop(rid, None)
                self._ler_membros()
                self.t_recente = self.t_incremental = agora
                self._linhas = None
            elif agora - self.t_incremental > self.INCREMENTAL and self.ultimo_visto:
                for campo in ("data_envio", "timestamp"):
                    q = _db().collection(COL_REL).where(filter=FieldFilter(campo, ">", self.ultimo_visto))
                    self._guardar(q.stream(timeout=banco.TIMEOUT))
                self.t_incremental = agora

    def linhas(self) -> list[dict]:
        with self.trava:
            if self._linhas is None:
                apel = self.apelidos()
                assin = (tuple(sorted(self.membros or {})), tuple(sorted(apel.items())))
                if getattr(self, "_assin_nomes", None) != assin:   # mudou a lista de membros → reconhece os nomes de novo
                    self._assin_nomes, self._cache_nome = assin, {}
                    for antigo, r in (getattr(self, "renomeados", None) or {}).items():   # relatório com o nome antigo → a ficha nova
                        alvo, voltas = r.get("renomeado_para"), 0
                        while alvo and alvo not in (self.membros or {}) and voltas < 10:
                            alvo, voltas = ((self.renomeados.get(alvo) or {}).get("renomeado_para")), voltas + 1
                        if alvo in (self.membros or {}):
                            self._cache_nome[antigo] = alvo
                self._linhas = R.preparar(list(self.rels.values()), self.membros or {}, self.config().get("limite_aux", 15),
                                          cache_nome=self._cache_nome, apelidos=apel)
            return self._linhas

    def apelidos(self) -> dict[str, str]:
        """Nomes escritos de outro jeito que o secretário já vinculou: {nome normalizado: ficha}."""
        return {a: mid for mid, m in (self.membros or {}).items() for a in (m.get("nomes_enviados") or []) if a}

    def aprender_nome(self, enviado: str, mid: str):
        """Vinculou na triagem → o próximo relatório com esse nome já entra sozinho na ficha certa."""
        n = R.normalizar(enviado)
        if len(n.split()) < 2 or len(n) > 80 or n in {R.normalizar(x) for x in (self.membros or {})}:
            return   # só o primeiro nome, ou nome igual ao de uma ficha: não dá para saber de quem é
        for outro, m in list((self.membros or {}).items()):
            if outro != mid and n in (m.get("nomes_enviados") or []):
                self.gravar_membro(outro, {"nomes_enviados": [x for x in m["nomes_enviados"] if x != n]})
        atuais = list(self.membros[mid].get("nomes_enviados") or [])
        if n not in atuais:
            self.gravar_membro(mid, {"nomes_enviados": (atuais + [n])[-20:]})

    def gravar_rel(self, rid: str, dados: dict, merge=True):
        ref = _db().collection(COL_REL).document(rid)
        ref.set(dados, merge=merge, timeout=banco.TIMEOUT)
        with self.trava:
            atual = self.rels.get(rid, {}) if merge else {}
            self.rels[rid] = {**atual, **dados, "id": rid}
            self._linhas = None

    def gravar_membro(self, mid: str, dados: dict, merge=True):
        _db().collection(COL_MEMBROS).document(mid).set(dados, merge=merge, timeout=banco.TIMEOUT)
        with self.trava:
            atual = (self.membros or {}).get(mid, {}) if merge else {}
            self.membros[mid] = {**atual, **dados}
            self._linhas = None

    # ── config ──
    def config(self) -> dict:
        if self.cfg is None:
            snap = _cong().collection("config").document("secretaria").get(timeout=banco.TIMEOUT)
            self.leituras += 1
            self.cfg = {**CONFIG_PADRAO, **((snap.to_dict() or {}) if snap.exists else {})}
            self.cfg["grupos"] = grupos_unicos(self.cfg.get("grupos") or [])   # conserta código repetido já gravado
        return self.cfg

    def salvar_config(self, novo: dict):
        self.cfg = {**self.config(), **novo}
        _cong().collection("config").document("secretaria").set(self.cfg, timeout=banco.TIMEOUT)
        self._linhas = None

    # ── assistência ──
    def doc_assist(self, tipo: str, as_: int) -> str:
        slug = TIPOS_REUNIAO[tipo].lower().replace(" ", "_").replace("ã", "a").replace("é", "e")
        return f"{slug}_{as_ - 1}-{as_}"

    def meses_streamlit(self, tipo: str, as_: int) -> dict:
        did = self.doc_assist(tipo, as_)
        if did not in self.assist_mes or time.time() - self.t_assist.get(did, 0) > 300:
            snap = _cong().collection("assistencia").document(did).get(timeout=banco.TIMEOUT)
            self.leituras += 1
            self.assist_mes[did] = ((snap.to_dict() or {}).get("meses") or {}) if snap.exists else {}
            self.t_assist[did] = time.time()
        return self.assist_mes[did]

    def todas_reunioes(self) -> dict[str, dict]:
        if self.reunioes is None:
            self.reunioes = {d.id: (d.to_dict() or {}) for d in
                             _cong().collection("assistencia_reunioes").stream(timeout=banco.TIMEOUT)}
            self.leituras += len(self.reunioes)
        return self.reunioes

    def todos_fechamentos(self) -> dict[str, dict]:
        if self.fechamentos is None:
            self.fechamentos = {d.id: (d.to_dict() or {}) for d in
                                _cong().collection("fechamentos").stream(timeout=banco.TIMEOUT)}
            self.leituras += len(self.fechamentos)
        return self.fechamentos


BASE = banco.por_empresa(_Base)   # um cache por empresa


NOME_PRINCIPAL, NUMERO_PRINCIPAL = "Parque Aliança", "72249"


def identidade() -> dict:
    """Nome e número da congregação mostrados no app Relatórios e no Secretário.
    Ajustes › Congregação; se vazio: Parque Aliança · 72249 na principal, o nome da empresa nas outras."""
    cfg = BASE.config()
    nome, num = str(cfg.get("congregacao_nome") or "").strip(), str(cfg.get("congregacao_numero") or "").strip()
    if not nome:
        if banco.empresa_atual() == banco.PRINCIPAL:
            nome, num = NOME_PRINCIPAL, num or NUMERO_PRINCIPAL
        else:
            nome = str((acesso.EMPRESAS.obter(banco.empresa_atual()) or {}).get("nome") or banco.empresa_atual())
            nome = re.sub(r"^congrega[çc][ãa]o\s+", "", nome, flags=re.I).strip() or nome
    return {"nome": nome, "numero": num}


def _mes_atual() -> str:
    return R.chave_por_data(datetime.now(R.FUSO), BASE.config().get("corte_dia", R.CORTE_DIA_PADRAO))


# ══════════════════════════════════════════════════════════════════════════════
# ASSISTÊNCIA — junta reuniões (hub) + meses (Streamlit)
# ══════════════════════════════════════════════════════════════════════════════
def _assist_ano(as_: int) -> dict:
    reun = BASE.todas_reunioes()
    saida = {"meio": {}, "fim": {}, "fonte": {"meio": {}, "fim": {}}, "reunioes": {"meio": {}, "fim": {}}}
    for tipo in ("meio", "fim"):
        ms = BASE.meses_streamlit(tipo, as_)
        for ch in R.meses_do_as(as_):
            lista = sorted([{"id": rid, **r} for rid, r in reun.items()
                            if r.get("tipo") == tipo and str(r.get("data", ""))[:7] == ch], key=lambda x: x["data"])
            saida["reunioes"][tipo][ch] = lista
            nome_mes = R.MESES_TITULO[R.partes(ch)[1] - 1]
            if lista:
                saida[tipo][ch] = R.resumo_reunioes(lista)
                saida["fonte"][tipo][ch] = "reunioes"
            elif nome_mes in ms and (ms[nome_mes].get("qtd") or ms[nome_mes].get("total")):
                saida[tipo][ch] = R.resumo_mes(ms[nome_mes].get("qtd"), ms[nome_mes].get("total"))
                saida["fonte"][tipo][ch] = "mensal"
    saida["suspeitos"] = {t: R.suspeitos_assistencia(saida[t]) for t in ("meio", "fim")}
    saida["media_anual"] = {t: R.media_anual([saida[t].get(c, {}).get("media", 0) for c in R.meses_do_as(as_)])
                            for t in ("meio", "fim")}
    return saida


def _gravar_mes_streamlit(tipo: str, ch: str, qtd: int, total: int):
    """Mantém o S-88 do Streamlit igual ao do hub (só o mês mexido)."""
    as_ = R.ano_servico(ch)
    did = BASE.doc_assist(tipo, as_)
    nome_mes = R.MESES_TITULO[R.partes(ch)[1] - 1]
    ref = _cong().collection("assistencia").document(did)
    ref.set({"tipo_reuniao": TIPOS_REUNIAO[tipo], "ano_referencia": f"{as_ - 1}/{as_}",
             "meses": {nome_mes: {"qtd": qtd, "total": total}}, "atualizado_em": _agora()}, merge=True, timeout=banco.TIMEOUT)
    BASE.meses_streamlit(tipo, as_)[nome_mes] = {"qtd": qtd, "total": total}


def _media_fim(ch: str) -> float:
    return _assist_ano(R.ano_servico(ch))["fim"].get(ch, {}).get("media", 0)


# ══════════════════════════════════════════════════════════════════════════════
# SAÍDA PARA A TELA (respeitando campos ocultos)
# ══════════════════════════════════════════════════════════════════════════════
# Ficha completa = todos estes preenchidos (ganha o selo ✓ no cartão e na ficha)
OBRIGATORIOS = [("nome_oficial", "Nome completo"), ("categoria", "Categoria fixa"), ("grupo", "Grupo de campo"), ("genero", "Gênero"),
                ("classe", "Classe"), ("data_nascimento", "Data de nascimento"), ("data_batismo", "Data de batismo"),
                ("telefone_emergencia", "Telefone de emergência")]
_DATA = re.compile(r"^\s*\d{2}/\d{2}/(\d{4})\s*$")


def campos_faltando(m: dict) -> list[str]:
    """Rótulos dos campos obrigatórios que faltam na ficha (batismo aceita NB = não batizado)."""
    def ok(campo: str) -> bool:
        v = str(m.get(campo) or "").strip()
        if campo == "data_nascimento":
            d = _DATA.match(v)
            return bool(d) and 1900 <= int(d.group(1)) <= 2100
        if campo == "data_batismo":
            if R.normalizar(v) in ("nb", "n b", "nao batizado", "nao batizada"):
                return True
            d = _DATA.match(v)
            return bool(d) and 1900 <= int(d.group(1)) <= 2100
        if campo == "categoria":
            return v in (R.PUB, R.REG)
        if campo == "genero":
            return v in GENEROS[1:]
        if campo == "classe":
            return v in CLASSES[1:]
        if campo == "telefone_emergencia":
            return sum(ch.isdigit() for ch in v) >= 8
        return bool(v)
    return [rot for campo, rot in OBRIGATORIOS if not ok(campo)]


# ══════════════════════════════════════════════════════════════════════════════
# COMPLETAR A FICHA PELO APP RELATÓRIOS (depois do "obrigado")
# ══════════════════════════════════════════════════════════════════════════════
# O app é público: só PERGUNTA o que está vazio (nunca mostra o que já existe),
# só GRAVA em campo vazio e só quando o nome enviado aponta, sem dúvida, para UMA ficha.
CAMPOS_PUBLICADOR = [("data_nascimento", "Data de nascimento"), ("data_batismo", "Data de batismo"),
                     ("telefone_emergencia", "Telefone de emergência"), ("genero", "Gênero"), ("grupo", "Grupo de campo")]
_VALIDADE_PEDIDO = 2 * 3600


def membro_certo(nome: str) -> str | None:
    """Ficha que o nome enviado identifica SEM dúvida (senão None): nome igual, nome antigo de
    ficha renomeada, ou todas as palavras (2+) dentro de UMA única ficha com o mesmo primeiro nome."""
    membros = BASE.membros or {}
    n = R.normalizar(nome)
    if not n:
        return None
    iguais = [mid for mid, m in membros.items() if n in (R.normalizar(mid), R.normalizar(m.get("nome_oficial") or ""))]
    if len(iguais) == 1:
        return iguais[0]
    if iguais:
        return None
    for antigo, r in (getattr(BASE, "renomeados", None) or {}).items():
        if R.normalizar(antigo) == n:
            alvo = r.get("renomeado_para")
            return alvo if alvo in membros else None
    ap = BASE.apelidos().get(n)   # já vinculado pelo secretário na triagem
    if ap in membros:
        return ap
    tok = n.split()
    if len(tok) < 2:
        return None
    cands = set()
    for mid, m in membros.items():
        for nm in {mid, m.get("nome_oficial") or mid}:
            of = R.normalizar(nm).split()
            if of and of[0] == tok[0] and set(tok) <= set(of):
                cands.add(mid)
    return cands.pop() if len(cands) == 1 else None


def _faltando_publicador(m: dict) -> list[dict]:
    """Campos que a pessoa pode preencher: só os que estão VAZIOS na ficha."""
    cfg = BASE.config()
    grupos = cfg.get("grupos") or []
    marcados = cfg.get("campos_publicador")
    marcados = [k for k, _ in CAMPOS_PUBLICADOR] if marcados is None else marcados
    out = []
    for campo, rot in CAMPOS_PUBLICADOR:
        if campo not in marcados or str(m.get(campo) or "").strip():
            continue
        if campo == "grupo":
            if not grupos:
                continue
            out.append({"campo": campo, "rotulo": rot, "opcoes": [{"id": g["id"], "nome": g["nome"]} for g in grupos]})
        elif campo == "genero":
            out.append({"campo": campo, "rotulo": rot, "opcoes": [{"id": g, "nome": g} for g in GENEROS if g]})
        else:
            out.append({"campo": campo, "rotulo": rot})
    return out


def pedido_publicador(nome: str, rid: str) -> dict | None:
    """Depois do envio: o que pedir para completar a ficha + um passe assinado (2 h) para gravar."""
    if not BASE.config().get("pedir_dados_publicador", True):
        return None
    mid = membro_certo(nome)
    if not mid:
        return None
    campos = _faltando_publicador(BASE.membros[mid])
    if not campos:
        return None
    corpo = acesso._b64(json.dumps({"e": banco.empresa_atual(), "m": mid, "r": rid,
                                    "x": int(time.time() + _VALIDADE_PEDIDO)}).encode())
    return {"passe": corpo + "." + acesso._assinar(corpo), "campos": campos}


def _ler_passe(passe: str) -> str:
    import hmac as _hmac
    erro = HTTPException(403, "Este pedido expirou. Envie o relatório de novo para completar o cadastro.")
    if not passe or "." not in passe:
        raise erro
    corpo, assin = passe.rsplit(".", 1)
    if not _hmac.compare_digest(acesso._assinar(corpo), assin):
        raise erro
    try:
        d = json.loads(acesso._unb64(corpo))
    except Exception:  # noqa: BLE001
        raise erro
    if d.get("e") != banco.empresa_atual() or d.get("x", 0) < time.time() or d.get("m") not in (BASE.membros or {}):
        raise erro
    return d["m"]


def _valor_publicador(campo: str, v: str, opcoes: list[dict]) -> str:
    v = " ".join(str(v or "").split())
    if not v:
        return ""
    if campo in ("data_nascimento", "data_batismo"):
        if campo == "data_batismo" and R.normalizar(v) in ("nb", "n b", "nao batizado", "nao batizada"):
            return "NB"
        d = _DATA.match(v)
        if not d or not 1900 <= int(d.group(1)) <= datetime.now().year:
            raise HTTPException(422, "Data inválida. Use DD/MM/AAAA.")
        try:
            datetime.strptime(v, "%d/%m/%Y")
        except ValueError:
            raise HTTPException(422, "Data inválida. Use DD/MM/AAAA.")
        return v
    if campo == "telefone_emergencia":
        if sum(ch.isdigit() for ch in v) < 8:
            raise HTTPException(422, "Telefone de emergência: coloque nome e telefone com DDD.")
        return v[:200]
    ids = [o["id"] for o in opcoes]
    if v not in ids:
        raise HTTPException(422, "Escolha uma das opções.")
    return v


def completar_publicador(passe: str, dados: dict) -> dict:
    """Grava SÓ campos que ainda estão vazios e que o app pediu. Nunca sobrescreve."""
    BASE.atualizar()
    mid = _ler_passe(passe)
    m = BASE.membros[mid]
    pedidos = {c["campo"]: c for c in _faltando_publicador(m)}
    novo = {}
    for campo, info in pedidos.items():
        if campo in dados:
            v = _valor_publicador(campo, dados.get(campo), info.get("opcoes") or [])
            if v:
                novo[campo] = v
    if not novo:
        raise HTTPException(422, "Preencha pelo menos um dos campos.")
    hoje = datetime.now(R.FUSO).strftime("%Y-%m-%d")
    marca = {**(m.get("informado_publicador") or {}), **{c: hoje for c in novo}}
    BASE.gravar_membro(mid, {**novo, "informado_publicador": marca})
    return {"ok": True, "gravados": len(novo), "faltando": [c["rotulo"] for c in _faltando_publicador(BASE.membros[mid])]}


def _membro_saida(mid: str, m: dict, p: dict, part: set[str], atual: str) -> dict:
    out = {k: m.get(k) for k in CAMPOS_MEMBRO if k in m}
    falta = campos_faltando({**m, "nome_oficial": m.get("nome_oficial") or mid})
    out.update(completo=not falta, faltando=falta)
    for c in CAMPOS_SENSIVEIS:
        if _nivel(p, c) == "oculto":
            out.pop(c, None)
    for c, nv in (p.get("campos_nivel") or {}).items():   # governança: campo Oculto não sai do servidor
        if nv == "oculto" and c not in ("nome_oficial",):
            out.pop(c, None)
            if c == "carta_recebida":
                out.pop("carta_arquivos", None)   # os arquivos da carta seguem o campo da carta
    out.update(id=mid, nome_oficial=m.get("nome_oficial") or mid, regular=R.eh_regular(m), cargo=R.cargos(m),
               situacao=R.situacao_tela(m, part, atual), situacao_s1=R.situacao(m, part, atual),
               situacao_anterior=R.situacao(m, part, R.somar(atual, -1)),
               ultimo=R.ultimo_mes_com_participacao(part, atual), inicio=R.inicio_do_membro(m))
    if "data_batismo" in out:   # só quem pode ver a data de batismo recebe o aviso
        aniv = primeiro_aniversario_batismo(m.get("data_batismo"))
        if aniv:
            hoje = datetime.now(R.FUSO).date()
            out["aniv_batismo"] = {"data": aniv.isoformat(),
                                   "alerta": aniv <= hoje and (hoje - aniv).days <= JANELA_ANIV_BATISMO
                                   and m.get("batismo_ok") != aniv.isoformat() and R.situacao_tela(m, part, atual) != "fora"}
    return _json(out)


JANELA_ANIV_BATISMO = 180   # dias em que o cartão continua piscando depois de completar 1 ano de batismo (até clicar OK)


def _data_br(v) -> date | None:
    """Aceita DD/MM/AAAA, D/M/AA e AAAA-MM-DD. NB (não batizado) e texto livre → None."""
    t = str(v or "").strip()
    m = re.match(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})$", t)
    try:
        if m:
            d, mes, a = int(m.group(1)), int(m.group(2)), int(m.group(3))
            return date(a + 2000 if a < 50 else a + 1900 if a < 100 else a, mes, d)
        m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", t)
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return None


def primeiro_aniversario_batismo(v) -> date | None:
    d = _data_br(v)
    if not d:
        return None
    try:
        return d.replace(year=d.year + 1)
    except ValueError:   # 29/02
        return d.replace(year=d.year + 1, day=28)


def _linha_saida(ln: dict, p: dict) -> dict:
    out = dict(ln)
    if _nivel(p, "observacoes") == "oculto":
        out["observacoes"] = ""
    return out


@router.get("/base")
def base(request: Request, mes: str = "", recarregar: int = 0):
    u, p = _contexto(request)
    if recarregar:
        _exigir(p, "ajustes", "recarregar tudo do banco")
    BASE.atualizar(forcar=bool(recarregar))
    cfg = BASE.config()
    atual = _mes_atual()
    ch = mes if R.chave_valida(mes) else atual
    linhas = BASE.linhas()
    membros = BASE.membros or {}
    part = R.participacoes(linhas)
    meses = sorted({ln["chave"] for ln in linhas if ln["chave"]} | {atual, ch}, reverse=True)
    do_mes = [ln for ln in linhas if ln["chave"] == ch]
    fech = BASE.todos_fechamentos().get(ch)
    return _json({
        "perm": p, "usuario": acesso.publico(u), "local": bool(getattr(banco, "LOCAL", False)), "mes": ch, "mes_atual": atual, "mes_calendario": datetime.now(R.FUSO).strftime("%Y-%m"), "meses": meses,
        "config": {**{k: v for k, v in cfg.items() if k != "carta_assinaturas"}, "carta_assinaturas_ok": bool(cfg.get("carta_assinaturas"))},
        "identidade": identidade(),
        "campos_publicador": [{"campo": k, "rotulo": r} for k, r in CAMPOS_PUBLICADOR],
        "opcoes": {"generos": GENEROS, "classes": CLASSES, "cargos": CARGOS, "categorias": R.CATEGORIAS},
        "membros": [_membro_saida(mid, m, p, part.get(mid, set()), ch) for mid, m in membros.items()],
        "relatorios": [_linha_saida(ln, p) for ln in do_mes if ln["situacao"] == "IDENTIFICADO"],
        "triagem": [{**_linha_saida(ln, p), "sugestoes": [] if ln["membro_id"] else R.sugestoes(ln["nome_enviado"], list(membros))} for ln in linhas if ln["situacao"] in ("TRIAGEM", "SEM_MES")],
        "pendencias": R.pendencias(ch, linhas, membros, part),
        "s1": R.s1(ch, linhas, membros, _media_fim(ch), part),
        "fechamento": fech,
        "fechados": sorted(BASE.todos_fechamentos().keys()),
        "rotulos_errados": sum(1 for ln in linhas if ln["rotulo_errado"] and ln["situacao"] != "SEM_MES"),
        "duplicados": sum(1 for ln in do_mes if ln["duplicado"]),
        "sync": {"completa": BASE.t_completa, "recente": BASE.t_recente, "leituras": BASE.leituras,
                 "total_relatorios": len(BASE.rels)},
    })


@router.get("/membro/{mid}")
def historico_membro(mid: str, request: Request):
    _, p = _contexto(request)
    BASE.atualizar()
    membros = BASE.membros or {}
    if mid not in membros:
        raise HTTPException(404, "Membro não encontrado.")
    linhas = BASE.linhas()
    part = R.participacoes(linhas).get(mid, set())
    meus = sorted([_linha_saida(ln, p) for ln in linhas if ln["membro_id"] == mid], key=lambda x: x["chave"] or "", reverse=True)
    atual = _mes_atual()
    anos = sorted({R.ano_servico(ln["chave"]) for ln in meus if ln["chave"]} | {R.ano_servico(atual)}, reverse=True)
    ev = R.eventos(membros[mid], part, [R.somar(atual, -i) for i in range(36, -1, -1)])
    meta = BASE.config().get("meta_regular", 600)
    totais = [R.totais_ano(membros[mid], mid, a, linhas, meta, atual) for a in anos]
    return _json({"membro": _membro_saida(mid, membros[mid], p, part, atual), "relatorios": meus, "anos": anos,
                  "eventos": ev, "totais": totais})


# ══════════════════════════════════════════════════════════════════════════════
# RELATÓRIOS
# ══════════════════════════════════════════════════════════════════════════════
def _id_novo(mid: str, ch: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", R.normalizar(mid)).strip("-")[:60] or "membro"
    return f"hub_{slug}_{ch}_{int(time.time() * 1000) % 100000:05d}"


def _dados_rel(mid: str, ch: str, participou: bool, horas: int, estudos: int, obs: str, u: dict, origem: str) -> dict:
    return {"nome": (BASE.membros or {}).get(mid, {}).get("nome_oficial") or mid, "membro_id": mid,
            "mes_referencia": R.rotulo_banco(ch), "mes_chave": ch, "participou_ministerio": bool(participou),
            "horas": horas, "estudos_biblicos": estudos, "observacoes": obs, "timestamp": datetime.now(timezone.utc),
            "status_validacao": "IDENTIFICADO", "origem": origem, "atualizado_por": u["login"], "atualizado_em": _agora()}


def _ja_tem(mid: str, ch: str) -> dict | None:
    return next((ln for ln in BASE.linhas() if ln["membro_id"] == mid and ln["chave"] == ch and ln["principal"]
                 and ln["situacao"] == "IDENTIFICADO"), None)


@router.post("/relatorios")
async def lancar(request: Request):
    u, p = _contexto(request)
    _exigir(p, "lancar", "lançar relatórios")
    c = await request.json()
    BASE.atualizar()
    mid, ch = str(c.get("membro_id", "")), _chave(c.get("chave"))
    if mid not in (BASE.membros or {}):
        raise HTTPException(404, "Membro não encontrado.")
    existente = _ja_tem(mid, ch)
    if existente:
        raise HTTPException(409, f"Já existe relatório de {R.rotulo(ch)} para essa pessoa — edite o que está lá.")
    obs = str(c.get("observacoes") or "")[:1000] if _nivel(p, "observacoes") == "editar" else ""
    dados = _dados_rel(mid, ch, c.get("participou", True), _int(c.get("horas", 0), 0, 400),
                       _int(c.get("estudos", 0), 0, 200), obs, u, "hub")
    if c.get("categoria_mes") in R.CATEGORIAS:
        dados["categoria_mes"] = c["categoria_mes"]
    rid = _id_novo(mid, ch)
    BASE.gravar_rel(rid, dados, merge=False)
    return {"ok": True, "id": rid}


@router.post("/relatorios/baixa-lote")
async def baixa_lote(request: Request):
    """'Dar baixa' em vários de uma vez — sem horas; diz se participaram ou não."""
    u, p = _contexto(request)
    _exigir(p, "lancar", "lançar relatórios")
    c = await request.json()
    BASE.atualizar()
    ch = _chave(c.get("chave"))
    ids = [str(x) for x in (c.get("membros") or [])][:300]
    feitos, pulados = 0, []
    lote = _db().batch()
    novos = {}
    for mid in ids:
        if mid not in (BASE.membros or {}) or _ja_tem(mid, ch):
            pulados.append(mid)
            continue
        rid = _id_novo(mid, ch) + f"{feitos:03d}"
        dados = _dados_rel(mid, ch, bool(c.get("participou", True)), 0, 0, "", u, "baixa-hub")
        lote.set(_db().collection(COL_REL).document(rid), dados)
        novos[rid] = dados
        feitos += 1
    if feitos:
        lote.commit(timeout=banco.TIMEOUT)
        with BASE.trava:
            for rid, d in novos.items():
                BASE.rels[rid] = {**d, "id": rid}
            BASE._linhas = None
    return {"ok": True, "feitos": feitos, "pulados": pulados}


@router.put("/relatorios/{rid}")
async def editar_relatorio(rid: str, request: Request):
    u, p = _contexto(request)
    c = await request.json()
    BASE.atualizar()
    atual = BASE.rels.get(rid)
    if not atual:
        raise HTTPException(404, "Relatório não encontrado (pode ter sido excluído).")
    vincular = "membro_id" in c and c["membro_id"] != atual.get("membro_id")
    _exigir(p, "triagem" if vincular and set(c) <= {"membro_id", "chave", "aprender"} else "lancar", "alterar relatórios")
    novo: dict = {"atualizado_por": u["login"], "atualizado_em": _agora()}
    if "membro_id" in c:
        mid = str(c["membro_id"])
        if mid not in (BASE.membros or {}):
            raise HTTPException(404, "Membro não encontrado.")
        novo.update(membro_id=mid, nome=BASE.membros[mid].get("nome_oficial") or mid)
    ch = c.get("chave") or R.resolver_chave(atual)
    if ch:
        ch = _chave(ch)
        novo.update(mes_chave=ch, mes_referencia=R.rotulo_banco(ch))
    if "horas" in c:
        novo["horas"] = _int(c["horas"], 0, 400)
    if "estudos" in c:
        novo["estudos_biblicos"] = _int(c["estudos"], 0, 200)
    if "participou" in c:
        novo["participou_ministerio"] = bool(c["participou"])
    if "observacoes" in c:
        if _nivel(p, "observacoes") != "editar":
            raise HTTPException(403, "Sem permissão para alterar observações.")
        novo["observacoes"] = str(c["observacoes"] or "")[:1000]
    if "categoria_mes" in c:
        from google.cloud import firestore
        novo["categoria_mes"] = c["categoria_mes"] if c["categoria_mes"] in R.CATEGORIAS else firestore.DELETE_FIELD
    BASE.gravar_rel(rid, novo)
    if c.get("aprender") and vincular:
        try:   # aprender nunca atrapalha o vínculo, que já foi gravado
            BASE.aprender_nome(str(atual.get("nome") or ""), novo["membro_id"])
        except Exception:  # noqa: BLE001
            pass
    if "categoria_mes" in novo and novo["categoria_mes"] not in R.CATEGORIAS:
        with BASE.trava:
            BASE.rels[rid].pop("categoria_mes", None)
            BASE._linhas = None
    return {"ok": True}


@router.delete("/relatorios/{rid}")
def excluir_relatorio(rid: str, request: Request):
    u, p = _contexto(request)
    _exigir(p, "excluir", "excluir relatórios")
    if rid not in BASE.rels:
        return {"ok": True}
    BASE.gravar_rel(rid, {"status_validacao": "EXCLUIDO", "excluido_por": u["login"], "excluido_em": _agora()})
    return {"ok": True}


@router.post("/relatorios/corrigir-rotulos")
async def corrigir_rotulos(request: Request):
    """Lista (ou corrige) relatórios cujo mes_referencia está na convenção errada."""
    u, p = _contexto(request)
    c = await request.json()
    BASE.atualizar(forcar=bool(c.get("aplicar")))
    alvos = [ln for ln in BASE.linhas() if ln["rotulo_errado"] and ln["chave"]]
    lista = [{"id": ln["id"], "nome": ln["nome_enviado"], "de": ln["rotulo_banco"], "para": R.rotulo_banco(ln["chave"]),
              "mes": R.rotulo(ln["chave"]), "data": ln["data"]} for ln in alvos]
    if not c.get("aplicar"):
        return {"ok": True, "lista": lista}
    _exigir(p, "ajustes", "corrigir rótulos no banco")
    for i in range(0, len(alvos), 400):
        lote = _db().batch()
        for ln in alvos[i:i + 400]:
            lote.set(_db().collection(COL_REL).document(ln["id"]),
                     {"mes_referencia": R.rotulo_banco(ln["chave"]), "mes_chave": ln["chave"],
                      "rotulo_corrigido_de": ln["rotulo_banco"], "atualizado_por": u["login"]}, merge=True)
        lote.commit(timeout=banco.TIMEOUT)
    for ln in alvos:
        BASE.rels[ln["id"]].update(mes_referencia=R.rotulo_banco(ln["chave"]), mes_chave=ln["chave"])
    BASE._linhas = None
    return {"ok": True, "corrigidos": len(alvos), "lista": lista}


# ══════════════════════════════════════════════════════════════════════════════
# MEMBROS
# ══════════════════════════════════════════════════════════════════════════════
def _limpar_membro(c: dict, p: dict) -> dict:
    d = {}
    if "categoria" in c:
        d["categoria"] = c["categoria"] if c["categoria"] in (R.PUB, R.REG) else R.PUB
    for campo, opcoes in (("genero", GENEROS), ("classe", CLASSES)):
        if campo in c:
            d[campo] = c[campo] if c[campo] in opcoes else ""
    if "cargo" in c:
        d["cargo"] = [x for x in (c["cargo"] or []) if x in CARGOS]
    if "grupo" in c:
        d["grupo"] = str(c["grupo"] or "")[:200]
    if "saiu_motivo" in c:
        d["saiu_motivo"] = str(c["saiu_motivo"] or "")[:300]
    if "observacao" in c:
        d["observacao"] = str(c["observacao"] or "")[:1000]
    if "carta_recebida" in c:   # texto da carta de apresentação recebida de outra congregação
        d["carta_recebida"] = str(c["carta_recebida"] or "")[:20000]
    for campo in ("surdo", "cego", "preso"):
        if campo in c:
            d[campo] = bool(c[campo])
    for campo in ("saiu_em", "inicio_chave", "inativo_desde"):
        if campo in c:
            d[campo] = c[campo] if R.chave_valida(c[campo]) else ""
    for campo in CAMPOS_SENSIVEIS:
        if campo in c:
            if _nivel(p, campo) != "editar":
                raise HTTPException(403, "Sem permissão para alterar dados pessoais.")
            d[campo] = str(c[campo] or "")[:200 if campo == "telefone_emergencia" else 40]
    if d.get("categoria") == R.REG and "Pioneiro regular" not in d.get("cargo", ["Pioneiro regular"]):
        d.setdefault("cargo", []).append("Pioneiro regular")
    if "saiu_em" in d or "inativo_desde" in d:
        d["status"] = "Inativo" if (d.get("saiu_em") or d.get("inativo_desde")) else "Ativo"
    return d


@router.post("/membros")
async def novo_membro(request: Request):
    u, p = _contexto(request)
    _exigir(p, "membros", "cadastrar membros")
    c = await request.json()
    BASE.atualizar()
    nome = " ".join(str(c.get("nome_oficial", "")).split())
    if len(nome) < 3 or "/" in nome:
        raise HTTPException(400, "Informe o nome completo (sem barra '/').")
    if BASE.nome_ocupado(nome):
        raise HTTPException(409, BASE.nome_ocupado(nome))
    d = {"nome_oficial": nome, "categoria": R.PUB, "status": "Ativo", "cargo": [], "genero": "", "classe": "",
         "inicio_chave": _mes_atual(), "mes_inicio": R.rotulo_banco(_mes_atual()),
         "criado_por": u["login"], "criado_em": _agora(), **_limpar_membro(c, p)}
    if R.chave_valida(d.get("inicio_chave")):
        d["mes_inicio"] = R.rotulo_banco(d["inicio_chave"])
    BASE.gravar_membro(nome, d, merge=False)
    return {"ok": True, "id": nome}


@router.put("/membros/{mid}")
async def editar_membro(mid: str, request: Request):
    u, p = _contexto(request)
    _exigir(p, "membros", "editar membros")
    c = await request.json()
    BASE.atualizar()
    if mid not in (BASE.membros or {}):
        raise HTTPException(404, "Membro não encontrado.")
    d = _limpar_membro(c, p)
    novo_nome = " ".join(str(c.get("nome_oficial", mid)).split())
    antigo = BASE.membros[mid]   # mesmo tratamento dos dois lados: só conta o que mudou de verdade
    velho = _limpar_membro({k: antigo.get(k) for k in c if k in antigo or k in ("categoria",)}, {"campos": {}})
    governanca.aplicar_campos(p, MOD, {**velho, "nome_oficial": " ".join(str(antigo.get("nome_oficial") or mid).split())},
                              {**d, "nome_oficial": novo_nome})
    if R.chave_valida(d.get("inicio_chave")):
        d["mes_inicio"] = R.rotulo_banco(d["inicio_chave"])
    # só renomeia quando o nome mudou de verdade — espaço sobrando no nome antigo não conta
    # (o id é o nome e o Parque Aliança/Streamlit usa o mesmo; renomear à toa troca o id)
    if novo_nome and novo_nome != " ".join(mid.split()):
        return _renomear(mid, novo_nome, d, u)
    d.update(atualizado_por=u["login"], atualizado_em=_agora())
    BASE.gravar_membro(mid, d)
    return {"ok": True, "id": mid}


# ── CARTA DE APRESENTAÇÃO RECEBIDA: além do texto, ARQUIVOS (PDF, foto, DOCX, HTML…) — secretaria_arquivos.py ──
def _ids_da_pessoa(mid: str) -> set[str]:
    m = (BASE.membros or {}).get(mid) or {}
    return {mid, *[str(x) for x in (m.get("nomes_anteriores") or []) if x]}


@router.post("/membros/{mid}/carta-arquivo")
async def carta_arquivo_subir(mid: str, request: Request):
    u, p = _contexto(request)
    _exigir(p, "membros", "editar membros")
    c = await request.json()
    BASE.atualizar()
    if mid not in (BASE.membros or {}):
        raise HTTPException(404, "Membro não encontrado.")
    governanca.aplicar_campos(p, MOD, {"carta_recebida": ""}, {"carta_recebida": "arquivo"})
    import secretaria_arquivos as SA
    lista = list(BASE.membros[mid].get("carta_arquivos") or [])
    if len(lista) >= SA.MAX_POR_MEMBRO:
        raise HTTPException(400, f"No máximo {SA.MAX_POR_MEMBRO} arquivos na carta. Remova algum antes.")
    arq, texto = SA.salvar(c.get("dados"), c.get("nome"), mid, u["login"])
    lista.append(arq)
    BASE.gravar_membro(mid, {"carta_arquivos": lista, "atualizado_por": u["login"], "atualizado_em": _agora()})
    return {"ok": True, "arquivo": arq, "arquivos": lista, "texto": texto}


@router.get("/membros/{mid}/carta-arquivo/{aid}")
def carta_arquivo_abrir(mid: str, aid: str, request: Request, baixar: int = 0):
    u, p = _contexto(request)
    BASE.atualizar()
    if mid not in (BASE.membros or {}) or not any(a.get("id") == aid for a in BASE.membros[mid].get("carta_arquivos") or []):
        raise HTTPException(404, "Arquivo não encontrado.")
    if (p.get("campos_nivel") or {}).get("carta_recebida") == "oculto":
        raise HTTPException(403, "Sem permissão para ver a carta recebida.")
    import secretaria_arquivos as SA
    return SA.abrir(aid, _ids_da_pessoa(mid), bool(baixar))


@router.delete("/membros/{mid}/carta-arquivo/{aid}")
def carta_arquivo_remover(mid: str, aid: str, request: Request):
    u, p = _contexto(request)
    _exigir(p, "membros", "editar membros")
    BASE.atualizar()
    lista = list(((BASE.membros or {}).get(mid) or {}).get("carta_arquivos") or [])
    if not any(a.get("id") == aid for a in lista):
        raise HTTPException(404, "Arquivo não encontrado.")
    governanca.aplicar_campos(p, MOD, {"carta_recebida": "arquivo"}, {"carta_recebida": ""})   # tirar = apagar o valor
    import secretaria_arquivos as SA
    SA.apagar([aid])
    lista = [a for a in lista if a.get("id") != aid]
    BASE.gravar_membro(mid, {"carta_arquivos": lista, "atualizado_por": u["login"], "atualizado_em": _agora()})
    return {"ok": True, "arquivos": lista}


@router.post("/membros-grupo")
async def mover_grupo(request: Request):
    """Troca o grupo de campo de várias fichas de uma vez (marcar na lista → Mover para o grupo…).
    Só mexe no campo grupo — nada mais da ficha muda, e nada é apagado."""
    u, p = _contexto(request)
    _exigir(p, "membros", "editar membros")
    c = await request.json()
    BASE.atualizar()
    grupo = str(c.get("grupo") or "")
    if grupo and grupo not in {g["id"] for g in BASE.config().get("grupos", [])}:
        raise HTTPException(400, "Grupo não encontrado — recarregue a página.")
    ids = [str(x) for x in (c.get("ids") or []) if str(x) in (BASE.membros or {})][:500]
    if not ids:
        raise HTTPException(400, "Marque pelo menos uma pessoa.")
    for mid in ids:
        governanca.aplicar_campos(p, MOD, {"grupo": BASE.membros[mid].get("grupo") or ""}, {"grupo": grupo})
    for mid in ids:
        if (BASE.membros[mid].get("grupo") or "") != grupo:
            BASE.gravar_membro(mid, {"grupo": grupo, "atualizado_por": u["login"], "atualizado_em": _agora()})
    return {"ok": True, "qtd": len(ids)}


@router.delete("/membros/{mid}")
def excluir_membro(mid: str, request: Request):
    """Manda a ficha para a LIXEIRA. Nada é apagado: a ficha fica guardada (excluido_em) e os relatórios ficam.
    Ativo, inativo, sem relatório, saiu da congregação… nunca apagam dado nenhum — só a lixeira apaga de vez."""
    u, p = _contexto(request)
    _exigir(p, "membros", "excluir membros")
    BASE.atualizar()
    if mid not in (BASE.membros or {}):
        raise HTTPException(404, "Membro não encontrado.")
    d = {"excluido_em": _agora(), "excluido_por": u["login"], "status": "Excluído"}
    _db().collection(COL_MEMBROS).document(mid).set(d, merge=True, timeout=banco.TIMEOUT)
    with BASE.trava:
        m = BASE.membros.pop(mid, {})
        BASE.excluidos = {**(getattr(BASE, "excluidos", None) or {}), mid: {**m, **d}}
        BASE._linhas = None
    return {"ok": True, "id": mid}


# ── LIXEIRA: restaurar ou apagar DE VEZ (do banco de dados) ─────────────────
def _rels_de(mid: str) -> list[str]:
    return [rid for rid, r in BASE.rels.items() if r.get("membro_id") == mid]


@router.get("/lixeira")
def lixeira(request: Request):
    _, p = _contexto(request)
    _exigir(p, "membros", "ver a lixeira")
    BASE.atualizar()
    exc = getattr(BASE, "excluidos", None) or {}
    return {"itens": sorted(({"id": mid, "nome_oficial": m.get("nome_oficial") or mid, "excluido_em": m.get("excluido_em"),
                              "excluido_por": m.get("excluido_por"), "relatorios": len(_rels_de(mid))} for mid, m in exc.items()),
                            key=lambda x: x.get("excluido_em") or "", reverse=True)}


@router.post("/lixeira/{mid}/restaurar")
def restaurar_membro(mid: str, request: Request):
    u, p = _contexto(request)
    _exigir(p, "membros", "restaurar fichas")
    BASE.atualizar()
    exc = getattr(BASE, "excluidos", None) or {}
    if mid not in exc:
        raise HTTPException(404, "Ficha não está na lixeira.")
    if mid in (BASE.membros or {}):
        raise HTTPException(409, "Já existe uma ficha ativa com esse nome.")
    m = {k: v for k, v in exc[mid].items() if k not in ("excluido_em", "excluido_por")}
    m["status"] = "Inativo" if m.get("status") == "Excluído" else m.get("status", "")
    m.update(restaurado_em=_agora(), restaurado_por=u["login"])
    _db().collection(COL_MEMBROS).document(mid).set(m, timeout=banco.TIMEOUT)   # sem merge: tira as marcas de excluída
    with BASE.trava:
        exc.pop(mid, None)
        BASE.membros[mid] = m
        BASE._linhas = None
    return {"ok": True, "id": mid}


def _apagar_tudo_de(mid: str) -> dict:
    """APAGA DE VEZ do banco de dados tudo o que é desta pessoa — não fica cópia, não tem como recuperar:
    a ficha (com carta de transferência, carta recebida, contatos…), as fichas antigas de quando ela foi
    renomeada, TODOS os relatórios dela, os lembretes do celular e o registro dos lembretes enviados,
    e o nome dela nas pastas personalizadas do ZIP."""
    exc = getattr(BASE, "excluidos", None) or {}
    m = exc.get(mid) or {}
    ids = {mid, *[str(x) for x in (m.get("nomes_anteriores") or []) if x]}
    ren = getattr(BASE, "renomeados", None) or {}
    mudou = True
    while mudou:   # fichas guardadas de nomes antigos que apontam para ela (em cadeia)
        mudou = False
        for antigo, r in ren.items():
            if antigo not in ids and r.get("renomeado_para") in ids:
                ids.add(antigo)
                mudou = True
    rels = [rid for rid, r in BASE.rels.items() if r.get("membro_id") in ids or (r.get("nome") in ids and not r.get("membro_id"))]
    refs = [_db().collection(COL_MEMBROS).document(i) for i in ids] + [_db().collection(COL_REL).document(r) for r in rels]
    # lembretes (aparelhos com esta pessoa) e envios registrados
    import relatorios_lembretes as LB   # import tardio: o módulo de lembretes importa este
    aparelhos = 0
    try:
        for d in LB._col().stream(timeout=banco.TIMEOUT):
            dd = d.to_dict() or {}
            ms = dd.get("membros") or []
            if not any(x in ids for x in ms):
                continue
            resto = [x for x in ms if x not in ids]
            aparelhos += 1
            if resto:
                LB._col().document(d.id).set({"membros": resto, "desde": {k: v for k, v in (dd.get("desde") or {}).items() if k not in ids}},
                                             merge=True, timeout=banco.TIMEOUT)
            else:
                refs.append(LB._col().document(d.id))
        for d in LB._col_env().stream(timeout=banco.TIMEOUT):
            if (d.to_dict() or {}).get("membro") in ids:
                refs.append(LB._col_env().document(d.id))
        LB._esquecer()
    except Exception:   # sem lembretes configurados: segue
        pass
    arqs = [a.get("id") for i in ids for a in (((BASE.membros or {}).get(i) or exc.get(i) or ren.get(i) or {}).get("carta_arquivos") or [])]
    if arqs:   # os arquivos da carta recebida também saem do banco
        import secretaria_arquivos as SA
        SA.apagar(arqs)
    for i in range(0, len(refs), 400):   # o Firestore aceita até 500 operações por lote
        lote = _db().batch()
        for ref in refs[i:i + 400]:
            lote.delete(ref)
        lote.commit(timeout=banco.TIMEOUT)
    cfg = BASE.config()
    pastas = cfg.get("pastas") or []
    if any(set(pp.get("membros") or []) & ids for pp in pastas):
        BASE.salvar_config({"pastas": [{**pp, "membros": [x for x in (pp.get("membros") or []) if x not in ids]} for pp in pastas]})
    with BASE.trava:
        for i in ids:
            exc.pop(i, None)
            ren.pop(i, None)
            (BASE.membros or {}).pop(i, None)
        for r in rels:
            BASE.rels.pop(r, None)
        BASE._linhas = None
    return {"fichas": len(ids), "relatorios": len(rels), "aparelhos": aparelhos}


@router.delete("/lixeira/{mid}")
def apagar_de_vez(mid: str, request: Request, relatorios: int = 1):
    """Apaga a ficha DO BANCO DE DADOS, de vez, com tudo o que é dela (relatórios inclusive). Não volta."""
    u, p = _contexto(request)
    _exigir(p, "membros", "apagar fichas")
    BASE.atualizar()
    exc = getattr(BASE, "excluidos", None) or {}
    if mid not in exc:
        raise HTTPException(404, "Só dá para apagar de vez o que está na lixeira.")
    r = _apagar_tudo_de(mid)
    return {"ok": True, "id": mid, "relatorios_apagados": r["relatorios"], "apagado": r}


@router.delete("/lixeira")
def esvaziar_lixeira(request: Request):
    """ESVAZIAR A LIXEIRA: apaga de vez do banco todas as fichas que estão nela, com tudo o que é delas."""
    u, p = _contexto(request)
    _exigir(p, "membros", "esvaziar a lixeira")
    BASE.atualizar()
    tot = {"fichas": 0, "relatorios": 0, "aparelhos": 0, "pessoas": 0}
    for mid in list((getattr(BASE, "excluidos", None) or {}).keys()):
        if mid not in (getattr(BASE, "excluidos", None) or {}):
            continue   # já saiu junto com outra (nome antigo)
        r = _apagar_tudo_de(mid)
        tot["pessoas"] += 1
        for k in ("fichas", "relatorios", "aparelhos"):
            tot[k] += r[k]
    return {"ok": True, **tot}


STATUS_MANUAL = ("ativo", "sem_relatorio", "inativo", "saiu")


@router.post("/membros/{mid}/status")
async def status_membro(mid: str, request: Request):
    """Muda a situação à mão: ativo · sem_relatorio (tirar das pendências) · inativo · saiu (mudou de congregação)."""
    u, p = _contexto(request)
    _exigir(p, "membros", "mudar a situação de membros")
    c = await request.json()
    BASE.atualizar()
    m = (BASE.membros or {}).get(mid)
    if m is None:
        raise HTTPException(404, "Membro não encontrado.")
    tipo = c.get("status")
    if tipo not in STATUS_MANUAL:
        raise HTTPException(400, "Situação inválida.")
    ch = c.get("chave") if R.chave_valida(c.get("chave")) else _mes_atual()
    d: dict = {"atualizado_por": u["login"], "atualizado_em": _agora()}
    if tipo == "saiu":
        d.update(saiu_em=ch, saiu_motivo=str(c.get("motivo") or m.get("saiu_motivo") or "")[:300], status="Inativo")
    else:
        d.update(status_manual={"tipo": tipo, "desde": ch, "por": u["login"], "em": _agora()},
                 status="Inativo" if tipo == "inativo" else "Ativo")
        if tipo == "inativo":                  # vale também para o S-1/S-10 (se já estava inativo, mantém o mês antigo)
            part = R.participacoes(BASE.linhas()).get(mid, set())
            if R.situacao(m, part, ch) != "inativo":
                d["inativo_desde"] = ch
        elif R.saiu_em(m):
            d.update(saiu_em="", saiu_motivo="")   # voltou para a congregação
        if tipo == "ativo" and R.inativo_desde(m) and R.distancia(R.inativo_desde(m), ch) < 0:
            d["inativo_desde"] = ""            # marca de inativo para o futuro perde o sentido
    BASE.gravar_membro(mid, d)
    return {"ok": True, "id": mid, "status": tipo, "desde": ch}


# ══════════════════════════════════════════════════════════════════════════════
# TRANSFERÊNCIA (carta de mudança de publicador) · ANIVERSÁRIO DE BATISMO · CONTATOS DE EMERGÊNCIA
# ══════════════════════════════════════════════════════════════════════════════
MESES_EXTENSO = ["Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho", "Julho", "Agosto", "Setembro", "Outubro",
                 "Novembro", "Dezembro"]


def data_extenso(d: date) -> str:
    return f"{d.day:02d} de {MESES_EXTENSO[d.month - 1]} de {d.year}"


def _anos_do_membro(mid: str) -> list[int]:
    """Anos de serviço com algum relatório do membro (para o pacote de S-21). Sem relatório: o ano atual."""
    anos = sorted({R.ano_servico(ln["chave"]) for ln in BASE.linhas() if ln["membro_id"] == mid and ln["chave"]})
    return anos or [R.ano_servico(_mes_atual())]


@router.put("/membros/{mid}/transferencia")
async def salvar_transferencia(mid: str, request: Request):
    """Grava os dados da carta de transferência. concluir=true → status TRANSFERIDO (carta feita)."""
    u, p = _contexto(request)
    _exigir(p, "membros", "fazer a carta de transferência")
    c = await request.json()
    BASE.atualizar()
    m = (BASE.membros or {}).get(mid)
    if m is None:
        raise HTTPException(404, "Membro não encontrado.")
    antes = m.get("transferencia") or {}
    t = {"data": str(c.get("data") or "")[:60], "destino": str(c.get("destino") or "")[:1500],
         "referencia": str(c.get("referencia") or "")[:300], "conteudo": str(c.get("conteudo") or "")[:20000],
         "feita": bool(antes.get("feita")), "feita_em": antes.get("feita_em", ""), "feita_por": antes.get("feita_por", ""),
         "atualizado_em": _agora(), "atualizado_por": u["login"]}
    if "corpo_html" in c:   # editor com formatação (negrito, cor, tamanho, alinhamento)
        t["corpo_html"] = PDF.html_limpo_carta(c.get("corpo_html") or "")[:60000]
    elif antes.get("corpo_html"):
        t["corpo_html"] = antes["corpo_html"]
    f_in = c.get("fmt") if isinstance(c.get("fmt"), dict) else (antes.get("fmt") or {})
    t["fmt"] = _fmt_carta(f_in)
    if c.get("concluir") is True:
        t.update(feita=True, feita_em=_agora(), feita_por=u["login"])
    elif c.get("concluir") is False:
        t.update(feita=False, feita_em="", feita_por="")
    d = {"transferencia": t, "atualizado_por": u["login"], "atualizado_em": _agora()}
    if t["feita"] and not R.saiu_em(m):   # carta feita = saiu da congregação
        d.update(saiu_em=_mes_atual(), saiu_motivo=m.get("saiu_motivo") or "Transferido (carta de mudança)", status="Inativo")
    BASE.gravar_membro(mid, d)
    return {"ok": True, "id": mid, "transferencia": t}


def _fmt_carta(f: dict) -> dict:
    """Ajustes da página da carta, sempre dentro de limites seguros."""
    def num(k, lo, hi):
        try:
            return min(max(float(f.get(k, PDF.FMT_PADRAO[k])), lo), hi)
        except (TypeError, ValueError):
            return PDF.FMT_PADRAO[k]
    al = f.get("alinha_data") if f.get("alinha_data") in ("left", "center", "right") else PDF.FMT_PADRAO["alinha_data"]
    return {"fonte": num("fonte", 8, 16), "entrelinhas": num("entrelinhas", 1.0, 2.5), "esp_par": num("esp_par", 0, 30),
            "esp_cab": num("esp_cab", 0, 40), "alinha_data": al}


@router.get("/carta/assinaturas")
def carta_assinaturas(request: Request):
    """Imagem das assinaturas (para a prévia da carta na tela)."""
    _, p = _contexto(request)
    _exigir(p, "membros", "ver o modelo da carta")
    b64 = BASE.config().get("carta_assinaturas")
    if not b64:
        raise HTTPException(404, "Sem imagem de assinaturas.")
    bruto = base64.b64decode(b64)
    tipo = "image/png" if bruto[:4] == b"\x89PNG" else "image/jpeg"
    return Response(bruto, media_type=tipo, headers={"Cache-Control": "private, max-age=300"})


@router.get("/pdf/transferencia/{mid}")
def pdf_transferencia(mid: str, request: Request):
    """Carta de transferência + S-21 de todos os anos de serviço da pessoa, num PDF só."""
    _, p = _contexto(request)
    _exigir(p, "exportar", "baixar a carta e os cartões")
    BASE.atualizar()
    m = (BASE.membros or {}).get(mid)
    if m is None:
        raise HTTPException(404, "Membro não encontrado.")
    t = m.get("transferencia") or {}
    cfg = BASE.config()
    nome = m.get("nome_oficial") or mid
    assin = None
    if cfg.get("carta_assinaturas"):
        try:
            assin = base64.b64decode(cfg["carta_assinaturas"])
        except (ValueError, TypeError):
            assin = None
    carta = PDF.carta_transferencia(
        data=t.get("data") or data_extenso(datetime.now(R.FUSO).date()), destino=t.get("destino") or "A Congregação:",
        referencia=t.get("referencia") or f"Ref.: Mudança de Publicador {nome}", conteudo=t.get("conteudo") or "",
        cabecalho=cfg.get("carta_cabecalho") or None, assinaturas_png=assin,
        corpo_html=t.get("corpo_html") or None, fmt=t.get("fmt") or None)
    linhas = BASE.linhas()
    membro = _membro_para_pdf(m, p, mid)
    dados = PDF.pacote_transferencia(carta, membro, [(a, R.cartao(mid, a, linhas)) for a in _anos_do_membro(mid)])
    return _pdf(dados, f"Transferência {nome}")


@router.post("/membros/{mid}/batismo-ok")
async def batismo_ok(mid: str, request: Request):
    """OK no aviso de 1 ano de batismo: para de piscar (guarda qual aniversário foi visto)."""
    u, p = _contexto(request)
    _exigir(p, "membros", "marcar o aviso de batismo")
    BASE.atualizar()
    m = (BASE.membros or {}).get(mid)
    if m is None:
        raise HTTPException(404, "Membro não encontrado.")
    aniv = primeiro_aniversario_batismo(m.get("data_batismo"))
    if not aniv:
        raise HTTPException(400, "A ficha não tem data de batismo válida.")
    BASE.gravar_membro(mid, {"batismo_ok": aniv.isoformat(), "batismo_ok_em": _agora(), "batismo_ok_por": u["login"]})
    return {"ok": True, "id": mid, "batismo_ok": aniv.isoformat()}


@router.get("/contatos-emergencia")
def contatos_emergencia(request: Request, todos: int = 0):
    """Planilha (CSV para o Excel) com cada publicador e o telefone de emergência. Sem os que saíram (todos=1 inclui)."""
    _, p = _contexto(request)
    _exigir(p, "exportar", "baixar os contatos de emergência")
    if _nivel(p, "telefone_emergencia") == "oculto" or (p.get("campos_nivel") or {}).get("telefone_emergencia") == "oculto":
        raise HTTPException(403, "Sem permissão para ver o telefone de emergência.")
    BASE.atualizar()
    linhas = BASE.linhas()
    part = R.participacoes(linhas)
    atual = _mes_atual()
    grupos = {g["id"]: g["nome"] for g in BASE.config().get("grupos", [])}
    rot_sit = {"ativo": "Ativo", "inativo": "Inativo", "sem_relatorio": "Sem relatório", "fora": "Saiu"}
    saida = []
    for mid, m in (BASE.membros or {}).items():
        sit = R.situacao_tela(m, part.get(mid, set()), atual)
        if sit == "fora" and not todos:
            continue
        saida.append([m.get("nome_oficial") or mid, str(m.get("telefone_emergencia") or "").strip(),
                      grupos.get(m.get("grupo"), m.get("grupo") or ""), rot_sit.get(sit, sit)])
    saida.sort(key=lambda x: R.normalizar(x[0]))
    import csv
    import io as _io
    buf = _io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Publicador", "Telefone de emergência", "Grupo de campo", "Situação"])
    w.writerows(saida)
    dados = ("\ufeff" + buf.getvalue()).encode("utf-8")   # BOM: o Excel abre com acentos certos
    nome = f"Contatos de emergência {datetime.now(R.FUSO).strftime('%d-%m-%Y')}"
    return Response(dados, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": _disposicao(nome, "csv", "attachment"), "Cache-Control": "no-store"})


def _renomear(antigo: str, novo: str, mudancas: dict, u: dict):
    """O id do membro é o nome (padrão do Streamlit): renomear = copiar + religar relatórios.
    A ficha antiga NÃO é apagada — fica guardada com renomeado_para (fora das listas do Secretário)."""
    if len(novo) < 3 or "/" in novo:
        raise HTTPException(400, "Nome inválido.")
    if BASE.nome_ocupado(novo):
        raise HTTPException(409, BASE.nome_ocupado(novo))
    dados = {**BASE.membros[antigo], **mudancas, "nome_oficial": novo, "nome_anterior": antigo,
             "nomes_anteriores": [*(BASE.membros[antigo].get("nomes_anteriores") or []), antigo],
             "atualizado_por": u["login"], "atualizado_em": _agora()}
    # a ficha antiga NUNCA é apagada: fica guardada, apontando para o nome novo (o Parque Aliança/Streamlit
    # e qualquer outra coisa que use o nome antigo continuam achando a pessoa)
    guardada = {**BASE.membros[antigo], "renomeado_para": novo, "renomeado_em": _agora(), "renomeado_por": u["login"],
                "status": "Renomeado"}
    meus = [ln["id"] for ln in BASE.linhas() if ln["membro_id"] == antigo]
    lote = _db().batch()
    lote.set(_db().collection(COL_MEMBROS).document(novo), dados)
    for rid in meus:
        lote.set(_db().collection(COL_REL).document(rid), {"membro_id": novo, "nome": novo}, merge=True)
    lote.set(_db().collection(COL_MEMBROS).document(antigo), guardada)
    lote.commit(timeout=banco.TIMEOUT)
    with BASE.trava:
        BASE.membros.pop(antigo, None)
        BASE.renomeados = {**(getattr(BASE, "renomeados", None) or {}), antigo: guardada}
        BASE.membros[novo] = dados
        for rid in meus:
            BASE.rels[rid].update(membro_id=novo, nome=novo)
        BASE._linhas = None
    return {"ok": True, "id": novo}


# ══════════════════════════════════════════════════════════════════════════════
# ASSISTÊNCIA
# ══════════════════════════════════════════════════════════════════════════════
@router.get("/assistencia")
def assistencia(request: Request, ano: int = 0):
    _contexto(request)
    # assistência segue o CALENDÁRIO (o mês virou = já dá para lançar), não o corte do relatório
    as_ = ano or R.ano_servico(datetime.now(R.FUSO).strftime("%Y-%m"))
    return _json({"ano": as_, **_assist_ano(as_)})


@router.put("/assistencia/reuniao")
async def salvar_reuniao(request: Request):
    u, p = _contexto(request)
    _exigir(p, "assistencia", "lançar assistência")
    c = await request.json()
    tipo = c.get("tipo")
    if tipo not in TIPOS_REUNIAO:
        raise HTTPException(400, "Tipo de reunião inválido.")
    try:
        dia = date.fromisoformat(str(c.get("data")))
    except ValueError:
        raise HTTPException(400, "Data inválida.") from None
    rid = f"{dia.isoformat()}_{tipo}"
    reun = BASE.todas_reunioes()
    col = _cong().collection("assistencia_reunioes")
    if c.get("assistencia") in (None, ""):
        col.document(rid).delete(timeout=banco.TIMEOUT)
        reun.pop(rid, None)
    else:
        d = {"data": dia.isoformat(), "tipo": tipo, "assistencia": _int(c["assistencia"], 0, 5000),
             "obs": str(c.get("obs") or "")[:500], "atualizado_por": u["login"], "atualizado_em": _agora()}
        col.document(rid).set(d, timeout=banco.TIMEOUT)
        reun[rid] = d
    ch = R.chave(dia.year, dia.month)
    lista = [r for r in reun.values() if r.get("tipo") == tipo and str(r.get("data", ""))[:7] == ch]
    res = R.resumo_reunioes(lista)
    _gravar_mes_streamlit(tipo, ch, res["qtd"], res["total"])
    return {"ok": True, "mes": res}


@router.put("/assistencia/mes")
async def salvar_mes(request: Request):
    """Lançar o mês fechado direto (meses antigos, sem as reuniões uma a uma)."""
    u, p = _contexto(request)
    _exigir(p, "assistencia", "lançar assistência")
    c = await request.json()
    tipo, ch = c.get("tipo"), _chave(c.get("chave"))
    if tipo not in TIPOS_REUNIAO:
        raise HTTPException(400, "Tipo de reunião inválido.")
    if any(r.get("tipo") == tipo and str(r.get("data", ""))[:7] == ch for r in BASE.todas_reunioes().values()):
        raise HTTPException(409, "Esse mês já tem reuniões lançadas uma a uma — ajuste por lá.")
    _gravar_mes_streamlit(tipo, ch, _int(c.get("qtd", 0), 0, 31), _int(c.get("total", 0), 0, 100000))
    return {"ok": True}


# ══════════════════════════════════════════════════════════════════════════════
# FECHAMENTOS
# ══════════════════════════════════════════════════════════════════════════════
@router.post("/fechamentos/{ch}")
def fechar_mes(ch: str, request: Request):
    u, p = _contexto(request)
    _exigir(p, "fechar", "fechar o mês")
    ch = _chave(ch)
    BASE.atualizar()
    linhas = BASE.linhas()
    s = R.s1(ch, linhas, BASE.membros or {}, _media_fim(ch))
    cats = {ln["membro_id"]: ln["categoria"] for ln in R.validas(linhas) if ln["chave"] == ch}
    d = {"s1": s, "categorias": cats, "fechado_em": _agora(), "fechado_por": u["login"],
         "triagem_pendente": sum(1 for ln in linhas if ln["chave"] == ch and ln["situacao"] == "TRIAGEM")}
    _cong().collection("fechamentos").document(ch).set(d, timeout=banco.TIMEOUT)
    BASE.todos_fechamentos()[ch] = d
    return _json({"ok": True, "fechamento": d})


@router.delete("/fechamentos/{ch}")
def reabrir_mes(ch: str, request: Request):
    _, p = _contexto(request)
    _exigir(p, "fechar", "reabrir o mês")
    _cong().collection("fechamentos").document(_chave(ch)).delete(timeout=banco.TIMEOUT)
    BASE.todos_fechamentos().pop(ch, None)
    return {"ok": True}


@router.get("/anual")
def anual(request: Request, ano: int = 0):
    _contexto(request)
    BASE.atualizar()
    atual = _mes_atual()
    as_ = ano or R.ano_servico(R.somar(atual, -1))
    ate = min(R.meses_do_as(as_)[-1], atual)
    linhas, membros = BASE.linhas(), BASE.membros or {}
    s = R.s10(as_, linhas, membros, _assist_ano(as_), BASE.config(), ate=ate)
    meta = BASE.config().get("meta_regular", 600)
    regs = []
    for mid, m in membros.items():
        t = R.totais_ano(m, mid, as_, linhas, meta, atual)
        if t.get("regular") and (t["horas_regular"] or R.eh_regular(m)) and R.no_quadro(m, ate):
            regs.append({"membro_id": mid, "nome": m.get("nome_oficial") or mid, **t})
    s["regulares"] = sorted(regs, key=lambda x: R.normalizar(x["nome"]))
    s["meta_regular"] = meta
    return _json(s)


# ══════════════════════════════════════════════════════════════════════════════
# CONFIGURAÇÃO
# ══════════════════════════════════════════════════════════════════════════════
@router.get("/lembretes")
def lembretes_resumo(request: Request):
    _contexto(request)
    import relatorios_lembretes as L
    return L.resumo()


@router.get("/lembretes/membros")
def lembretes_membros(request: Request):
    """Para a lista de Membros e a ficha: quem tem lembrete ativado e como foi o último."""
    _contexto(request)
    import relatorios_lembretes as L
    return {"por_membro": L.resumo()["por_membro"], "uso": uso_app()}


def uso_app() -> dict:
    """Por membro: último envio pelo app instalado e pelo link (só o formulário novo, /relatorios/).
    Envios antes da marcação "via" (01/12/2026) não dizem se foi app → contam como link."""
    out: dict[str, dict] = {}
    for ln in BASE.linhas():
        mid = ln.get("membro_id")
        if not mid or ln.get("origem") != "app-relatorios":
            continue
        r = BASE.rels.get(ln.get("id")) or {}
        via = r.get("via") or "link"
        d = ln.get("data") or ""
        u = out.setdefault(mid, {})
        if d >= u.get(via, ""):
            u[via] = d
        if not r.get("via"):
            u["antigo"] = True
    return out


def _slug_grupo(t) -> str:
    return re.sub(r"[^a-z0-9-]", "", R.normalizar(t).replace(" ", "-"))[:40]


def grupos_unicos(grupos: list) -> list[dict]:
    """Cada grupo de campo tem um código (id) ÚNICO — é por ele que a ficha guarda o grupo e o filtro separa.
    Código repetido (ex.: renomeou "Rosas" para "Cohab" e depois criou outro "Rosas") misturava os dois grupos.
    Na repetição, fica com o código o grupo cujo nome bate com ele (as fichas já gravadas continuam nesse grupo);
    os outros ganham um código novo tirado do próprio nome (cohab, cohab-2…). Código existente nunca muda à toa."""
    itens = []
    for i, g in enumerate(grupos or []):
        nome = str(g.get("nome", ""))[:60]
        gid = re.sub(r"[^a-z0-9-]", "", str(g.get("id") or "").lower())[:40] or _slug_grupo(nome) or f"g{i + 1}"
        itens.append({"id": gid, "nome": nome, "dirigente": str(g.get("dirigente", ""))[:80], "_tinha": bool(str(g.get("id") or "").strip())})
    # prioridade para ficar com o código: já tinha esse código gravado > nome bate com o código > vem antes na lista
    prio = lambda i: (not itens[i]["_tinha"], _slug_grupo(itens[i]["nome"]) != itens[i]["id"], i)  # noqa: E731
    dono: dict[str, int] = {}
    for i, g in enumerate(itens):
        if g["id"] not in dono or prio(i) < prio(dono[g["id"]]):
            dono[g["id"]] = i
    usados = set(dono)
    for i, g in enumerate(itens):
        if dono[g["id"]] == i:
            continue
        base = _slug_grupo(g["nome"]) or "grupo"
        novo, n = base, 2
        while novo in usados:
            novo, n = f"{base[:36]}-{n}", n + 1
        usados.add(novo)
        g["id"] = novo
    return [{"id": g["id"], "nome": g["nome"], "dirigente": g["dirigente"]} for g in itens]


@router.put("/config")
async def salvar_config(request: Request):
    _, p = _contexto(request)
    c = await request.json()
    if c and set(c) <= {"carta_cabecalho", "carta_assinaturas"}:   # modelo da carta de transferência: quem cuida de membros
        _exigir(p, "membros", "alterar o modelo da carta")
    else:
        _exigir(p, "ajustes", "alterar os ajustes")
    novo = {}
    if "limite_aux" in c:
        novo["limite_aux"] = _int(c["limite_aux"], 1, 100)
    if "corte_dia" in c:
        novo["corte_dia"] = _int(c["corte_dia"], 1, 28)
    if "meta_regular" in c:
        novo["meta_regular"] = _int(c["meta_regular"], 1, 2000)
    if "grupos" in c:
        novo["grupos"] = grupos_unicos([g for g in (c["grupos"] or []) if isinstance(g, dict) and str(g.get("nome", "")).strip()][:40])
    if "pastas" in c:
        novo["pastas"] = [{"caminho": str(x.get("caminho", ""))[:150], "membros": [str(m) for m in (x.get("membros") or [])][:400]}
                          for x in (c["pastas"] or []) if str(x.get("caminho", "")).strip()][:60]
    if "its" in c:
        novo["its"] = [{"titulo": str(x.get("titulo", ""))[:150], "ref": str(x.get("ref", ""))[:60], "nota": str(x.get("nota", ""))[:2000]}
                       for x in (c["its"] or []) if str(x.get("titulo", "")).strip()][:120]
    for campo in ("dia_meio", "dia_fim"):   # 0 = segunda … 6 = domingo; -1 = não definido
        if campo in c:
            novo[campo] = _int(c[campo], -1, 6)
    for campo in ("territorios_total", "territorios_nao_trabalhados"):
        if campo in c:
            novo[campo] = _int(c[campo], 0, 10000)
    if "congregacao_nome" in c:
        novo["congregacao_nome"] = " ".join(str(c["congregacao_nome"] or "").split())[:80]
    if "congregacao_numero" in c:
        novo["congregacao_numero"] = re.sub(r"[^0-9A-Za-z-]", "", str(c["congregacao_numero"] or ""))[:20]
    if "visita_ultima" in c:
        novo["visita_ultima"] = str(c["visita_ultima"] or "")[:10]
    if "pedir_dados_publicador" in c:
        novo["pedir_dados_publicador"] = bool(c["pedir_dados_publicador"])
    if "lembretes_ligado" in c:
        novo["lembretes_ligado"] = bool(c["lembretes_ligado"])
    if "lembrete_hora" in c:
        novo["lembrete_hora"] = _int(c["lembrete_hora"], 6, 21)
    if isinstance(c.get("aviso_recebido"), dict):
        a = c["aviso_recebido"]
        novo["aviso_recebido"] = {"ligado": bool(a.get("ligado", True)),
                                  "titulo": " ".join(str(a.get("titulo") or "").split())[:80] or CONFIG_PADRAO["aviso_recebido"]["titulo"],
                                  "texto": str(a.get("texto") or "").strip()[:300] or CONFIG_PADRAO["aviso_recebido"]["texto"],
                                  "segundos": _int(a.get("segundos", 3), 0, 60)}
    if "carta_cabecalho" in c:
        novo["carta_cabecalho"] = [str(x)[:120] for x in (c["carta_cabecalho"] or []) if str(x).strip()][:5]
    if "carta_assinaturas" in c:   # imagem PNG/JPG das assinaturas (base64), fica só no banco — nunca no código
        b64 = str(c["carta_assinaturas"] or "")
        b64 = b64.split(",", 1)[1] if b64.startswith("data:") else b64
        if b64:
            try:
                bruto = base64.b64decode(b64, validate=False)
            except (ValueError, TypeError):
                raise HTTPException(400, "Imagem das assinaturas inválida.") from None
            if len(bruto) > 600 * 1024:
                raise HTTPException(413, "Imagem das assinaturas grande demais (máx. 600 KB).")
            if not (bruto[:8] == b"\x89PNG\r\n\x1a\n" or bruto[:3] == b"\xff\xd8\xff"):
                raise HTTPException(400, "Use uma imagem PNG ou JPG.")
        novo["carta_assinaturas"] = b64
    if "campos_publicador" in c:
        validos = [k for k, _ in CAMPOS_PUBLICADOR]
        novo["campos_publicador"] = [k for k in validos if k in (c["campos_publicador"] or [])]
    BASE.salvar_config(novo)
    return {"ok": True, "config": BASE.config()}


# ══════════════════════════════════════════════════════════════════════════════
# PDFs e ZIP
# ══════════════════════════════════════════════════════════════════════════════
def _disposicao(nome: str, ext: str, modo: str = "inline") -> str:
    """Nome do arquivo no cabeçalho: versão sem acento + versão UTF-8 (RFC 5987) — acento não quebra o download."""
    from urllib.parse import quote
    import unicodedata
    n = PDF.nome_arquivo(nome) + "." + ext
    ascii_ = unicodedata.normalize("NFKD", n).encode("ascii", "ignore").decode() or "arquivo." + ext
    return f"{modo}; filename=\"{ascii_}\"; filename*=UTF-8''{quote(n)}"


def _pdf(dados: bytes, nome: str) -> Response:
    return Response(dados, media_type="application/pdf",
                    headers={"Content-Disposition": _disposicao(nome, "pdf"), "Cache-Control": "no-store"})


def _membro_para_pdf(m: dict, p: dict, mid: str = "") -> dict:
    """Ficha para o S-21. O nome nunca sai em branco: ficha antiga sem nome_oficial usa o id (que é o nome)."""
    d = {k: v for k, v in m.items() if not (k in CAMPOS_SENSIVEIS and _nivel(p, k) == "oculto")}
    for c, nv in (p.get("campos_nivel") or {}).items():
        if nv == "oculto" and c in CAMPOS_SENSIVEIS:
            d.pop(c, None)
    d["nome_oficial"] = " ".join(str(m.get("nome_oficial") or mid or "").split())
    return d


@router.get("/pdf/s21/{mid}")
def pdf_s21(mid: str, request: Request, ano: int = 0):
    _, p = _contexto(request)
    _exigir(p, "exportar", "baixar cartões")
    BASE.atualizar()
    if mid not in (BASE.membros or {}):
        raise HTTPException(404, "Membro não encontrado.")
    as_ = ano or R.ano_servico(_mes_atual())
    m = BASE.membros[mid]
    return _pdf(PDF.s21_membro(_membro_para_pdf(m, p, mid), R.cartao(mid, as_, BASE.linhas()), as_), f"S-21 {m.get('nome_oficial') or mid} {as_}")


@router.get("/pdf/total/{cat}")
def pdf_total(cat: str, request: Request, ano: int = 0):
    _, p = _contexto(request)
    _exigir(p, "exportar", "baixar cartões")
    mapa = {"publicadores": (R.PUB, "PUBLICADORES"), "auxiliares": (R.AUX, "PIONEIROS AUXILIARES"),
            "regulares": (R.REG, "PIONEIROS REGULARES")}
    if cat not in mapa:
        raise HTTPException(404)
    BASE.atualizar()
    as_ = ano or R.ano_servico(_mes_atual())
    categoria, titulo = mapa[cat]
    return _pdf(PDF.s21_total(f"{titulo} {as_}", R.cartao_total(categoria, as_, BASE.linhas()), as_), f"{titulo} {as_}")


@router.get("/pdf/s88")
def pdf_s88(request: Request, ano: int = 0):
    _, p = _contexto(request)
    _exigir(p, "exportar", "baixar o S-88")
    as_ = ano or R.ano_servico(_mes_atual())
    a = _assist_ano(as_)
    return _pdf(PDF.s88(as_, a["meio"], a["fim"]), f"S-88 Assistência {as_}")


# ══════════════════════════════════════════════════════════════════════════════
# ANEXOS DA VISITA (Contas e documentos) — guardados no banco até a visita, apagados depois
# O Firestore aceita ~1 MB por documento: o arquivo é picado em partes de 700 mil caracteres.
# ══════════════════════════════════════════════════════════════════════════════
ANX_PARTE = 700_000
ANX_MAX_ARQ = 20 * 1024 * 1024
ANX_MAX_TOTAL = 60 * 1024 * 1024   # mesmo limite do ZIP


def _anx_col():
    return _cong().collection("anexos_visita")


def _anx_partes():
    return _cong().collection("anexos_visita_partes")


def _anx_lista() -> list[dict]:
    out = [{"id": d.id, **(d.to_dict() or {})} for d in _anx_col().stream(timeout=banco.TIMEOUT)]
    return sorted(out, key=lambda x: R.normalizar(x.get("caminho", "")))


def _anx_bytes(meta: dict) -> bytes:
    pedacos = []
    for i in range(int(meta.get("partes") or 0)):
        snap = _anx_partes().document(f"{meta['id']}_{i}").get(timeout=banco.TIMEOUT)
        if not snap.exists:
            raise HTTPException(500, f"Anexo incompleto no banco: {meta.get('caminho', '')}. Apague e envie de novo.")
        pedacos.append((snap.to_dict() or {}).get("b64", ""))
    return base64.b64decode("".join(pedacos))


def _anx_apagar(meta: dict):
    refs = [_anx_partes().document(f"{meta['id']}_{i}") for i in range(int(meta.get("partes") or 0))] + [_anx_col().document(meta["id"])]
    for i in range(0, len(refs), 400):
        lote = _db().batch()
        for r in refs[i:i + 400]:
            lote.delete(r)
        lote.commit(timeout=banco.TIMEOUT)


@router.get("/anexos-visita")
def anexos_listar(request: Request):
    _, p = _contexto(request)
    _exigir(p, "exportar", "ver os anexos da visita")
    lista = [{k: x.get(k) for k in ("id", "caminho", "tamanho", "tipo", "em", "por")} for x in _anx_lista()]
    return {"anexos": lista, "total": sum(int(x.get("tamanho") or 0) for x in lista)}


@router.post("/anexos-visita")
async def anexos_guardar(request: Request):
    u, p = _contexto(request)
    _exigir(p, "exportar", "guardar anexos da visita")
    c = await request.json()
    caminho = re.sub(r"[\\\r\n]+", "/", str(c.get("caminho") or "")).strip("/ ")[:200]
    if not caminho or ".." in caminho.split("/"):
        raise HTTPException(400, "Nome de arquivo inválido.")
    b64 = re.sub(r"\s+", "", str(c.get("base64") or ""))
    try:
        tam = len(base64.b64decode(b64, validate=True))
    except (ValueError, TypeError):
        raise HTTPException(400, "Arquivo inválido.") from None
    if not tam:
        raise HTTPException(400, "Arquivo vazio.")
    if tam > ANX_MAX_ARQ:
        raise HTTPException(413, f"Arquivo grande demais (máx. {ANX_MAX_ARQ // 1048576} MB).")
    atuais = _anx_lista()
    if sum(int(x.get("tamanho") or 0) for x in atuais) + tam > ANX_MAX_TOTAL:
        raise HTTPException(413, f"Os anexos guardados passariam de {ANX_MAX_TOTAL // 1048576} MB. Apague algum antes.")
    for x in atuais:                      # mesmo caminho = substitui o arquivo
        if x.get("caminho") == caminho:
            _anx_apagar(x)
    ref = _anx_col().document()
    partes = [b64[i:i + ANX_PARTE] for i in range(0, len(b64), ANX_PARTE)]
    for i in range(0, len(partes), 10):   # lotes pequenos: cada lote do Firestore tem limite de tamanho
        lote = _db().batch()
        for j, pd in enumerate(partes[i:i + 10], start=i):
            lote.set(_anx_partes().document(f"{ref.id}_{j}"), {"anexo": ref.id, "i": j, "b64": pd})
        lote.commit(timeout=banco.TIMEOUT)
    meta = {"caminho": caminho, "tamanho": tam, "tipo": str(c.get("tipo") or "")[:80], "partes": len(partes),
            "em": _agora(), "por": u.get("nome") or u.get("login") or ""}
    ref.set(meta, timeout=banco.TIMEOUT)    # por último: só aparece na lista depois de todas as partes gravadas
    return {"ok": True, "id": ref.id, **meta}


@router.get("/anexos-visita/{aid}")
def anexos_abrir(aid: str, request: Request):
    _, p = _contexto(request)
    _exigir(p, "exportar", "ver os anexos da visita")
    if not re.fullmatch(r"[A-Za-z0-9]{1,40}", aid):
        raise HTTPException(400, "Anexo inválido.")
    snap = _anx_col().document(aid).get(timeout=banco.TIMEOUT)
    if not snap.exists:
        raise HTTPException(404, "Anexo não encontrado.")
    meta = {"id": aid, **(snap.to_dict() or {})}
    import mimetypes
    tipo = meta.get("tipo") or mimetypes.guess_type(meta.get("caminho", ""))[0] or "application/octet-stream"
    return Response(_anx_bytes(meta), media_type=tipo, headers={"Cache-Control": "no-store"})


@router.delete("/anexos-visita/{aid}")
def anexos_apagar_um(aid: str, request: Request):
    _, p = _contexto(request)
    _exigir(p, "exportar", "apagar anexos da visita")
    if not re.fullmatch(r"[A-Za-z0-9]{1,40}", aid):
        raise HTTPException(400, "Anexo inválido.")
    snap = _anx_col().document(aid).get(timeout=banco.TIMEOUT)
    if snap.exists:
        _anx_apagar({"id": aid, **(snap.to_dict() or {})})
    return {"ok": True}


@router.delete("/anexos-visita")
def anexos_apagar_todos(request: Request):
    _, p = _contexto(request)
    _exigir(p, "exportar", "apagar anexos da visita")
    lista = _anx_lista()
    for x in lista:
        _anx_apagar(x)
    return {"ok": True, "apagados": len(lista)}


# ══════════════════════════════════════════════════════════════════════════════
# DADOS GERAIS — baixar tudo do Secretário num .json (a versão local do PC carrega esse arquivo)
# e APAGAR TUDO do Secretário na nuvem (sem volta). Só as coleções do Secretário desta empresa:
# ERP, CX, Lila, usuários e o resto do hub não são tocados.
# ══════════════════════════════════════════════════════════════════════════════
COLECOES_SECRETARIO = [COL_MEMBROS, COL_REL, "congregacoes", "anuncios", "relatorios_lembretes", "relatorios_lembretes_envios"]
FORMATO_DADOS = "secretario-dados"


def _ser(v):
    if isinstance(v, datetime):
        return {"__dt__": (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).isoformat()}
    if isinstance(v, date):
        return {"__d__": v.isoformat()}
    if isinstance(v, (bytes, bytearray)):
        return {"__b64__": base64.b64encode(bytes(v)).decode()}
    if isinstance(v, dict):
        return {str(k): _ser(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [_ser(x) for x in v]
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def _exp_colecao(col, caminho: str, saida: dict, subcolecoes: bool):
    docs = {}
    for snap in col.stream(timeout=banco.TIMEOUT):
        docs[snap.id] = _ser(snap.to_dict() or {})
    if docs:
        saida[caminho] = docs
    if subcolecoes:   # documentos só com subcoleções não aparecem no stream: list_documents pega todos
        for ref in col.list_documents():
            for sub in ref.collections():
                _exp_colecao(sub, f"{caminho}/{ref.id}/{sub.id}", saida, True)


def exportar_dados() -> dict:
    saida: dict = {}
    for nome in COLECOES_SECRETARIO:
        _exp_colecao(_db().collection(nome), nome, saida, nome == "congregacoes")
    return {"formato": FORMATO_DADOS, "versao": 1, "gerado_em": _agora(), "empresa": banco.empresa_atual(),
            "identidade": identidade(), "colecoes": saida}


def esquecer_memoria():
    """Joga fora o cache desta empresa (depois de apagar ou carregar dados)."""
    BASE._mapa.pop(banco.empresa_atual(), None)
    try:
        import relatorios_publico
        relatorios_publico.limpar_cache()
    except Exception:  # noqa: BLE001
        pass


@router.get("/dados/exportar")
def dados_exportar(request: Request):
    _, p = _contexto(request)
    _exigir(p, "ajustes", "baixar os dados gerais")
    d = exportar_dados()
    nome = f"secretario-dados-{datetime.now(R.FUSO).strftime('%Y-%m-%d-%H%M')}.json"
    return Response(json.dumps(d, ensure_ascii=False), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{nome}"', "Cache-Control": "no-store"})


@router.delete("/dados/tudo")
async def dados_apagar_tudo(request: Request):
    u, p = _contexto(request)
    _exigir(p, "ajustes", "apagar os dados")
    if not (u.get("admin") or acesso.eh_super(u)):
        raise HTTPException(403, "Só administrador pode apagar tudo.")
    c = await request.json()
    if str(c.get("confirmar") or "").strip().upper() != "APAGAR TUDO":
        raise HTTPException(400, "Digite APAGAR TUDO para confirmar.")
    cli, total = _db(), 0
    for nome in COLECOES_SECRETARIO:
        total += cli.recursive_delete(cli.collection(nome)) or 0
    esquecer_memoria()
    return {"ok": True, "apagados": total}


# ── [dez/2026] Banco próprio (wteocracia) de Passagens + Secretário + Relatórios: liga/desliga e limpeza ──
def _so_admin(request: Request):
    u, p = _contexto(request)
    _exigir(p, "ajustes", "mexer no banco")
    if not (u.get("admin") or acesso.eh_super(u)):
        raise HTTPException(403, "Só administrador mexe no banco.")
    return u


@router.get("/banco")
def banco_estado(request: Request):
    _so_admin(request)
    return banco.estado_teocracia()


@router.post("/banco/ligar")
async def banco_ligar(request: Request):
    u = _so_admin(request)
    c = await request.json()
    ligar = bool(c.get("ligar"))
    if ligar and not banco.teocracia_tem_chave():
        raise HTTPException(400, "Falta a chave do banco novo (FIRESTORE_CREDS_TEOCRACIA) no Render.")
    if not ligar and banco.flag_teocracia(forcar=True).get("antigo_apagado"):
        raise HTTPException(409, "O banco antigo já foi apagado — desligar deixaria o sistema sem dados.")
    banco.gravar_flag_teocracia(ligado=ligar, por=str(u.get("nome") or u.get("email") or ""))
    esquecer_memoria()
    if ligar:
        banco.iniciar_copia_teocracia()
    return banco.estado_teocracia()


@router.delete("/banco/{onde}")
async def banco_apagar(onde: str, request: Request):
    u = _so_admin(request)
    c = await request.json()
    if str(c.get("confirmar") or "").strip().upper() != "APAGAR TUDO":
        raise HTTPException(400, "Digite APAGAR TUDO para confirmar.")
    if onde not in ("antigo", "novo"):
        raise HTTPException(404, "Banco desconhecido.")
    total = banco.apagar_teocracia(onde, banco.empresa_atual())
    if onde == "antigo":
        banco.gravar_flag_teocracia(antigo_apagado=True, antigo_apagado_por=str(u.get("nome") or u.get("email") or ""))
    esquecer_memoria()
    return {"ok": True, "apagados": total, "estado": banco.estado_teocracia()}


@router.post("/visita/zip")
async def zip_visita(request: Request):
    u, p = _contexto(request)
    _exigir(p, "exportar", "gerar o ZIP da visita")
    c = await request.json()
    BASE.atualizar()
    de, ate = _chave(c.get("de")), _chave(c.get("ate"))
    if R.distancia(de, ate) < 0 or R.distancia(de, ate) > 24:
        raise HTTPException(400, "Período inválido (até 24 meses).")
    meses = [R.somar(de, i) for i in range(R.distancia(de, ate) + 1)]
    anos = sorted({R.ano_servico(x) for x in meses})
    linhas = BASE.linhas()
    membros = {mid: _membro_para_pdf(m, p, mid) for mid, m in (BASE.membros or {}).items()}
    part = R.participacoes(linhas)
    situacoes = {mid: R.situacao(m, part.get(mid, set()), ate) for mid, m in membros.items()}
    assist = {"meio": {}, "fim": {}}
    for as_ in anos:
        a = _assist_ano(as_)
        assist["meio"].update(a["meio"])
        assist["fim"].update(a["fim"])
    s1s = [R.s1(x, linhas, membros, assist["fim"].get(x, {}).get("media", 0), part) for x in meses]
    s10_ = R.s10(anos[-1], linhas, membros, assist, BASE.config(), ate=ate) if R.partes(ate)[1] == 8 else None
    anexos, tamanho = [], 0
    for a in (c.get("anexos") or [])[:200]:
        try:
            dados = base64.b64decode(str(a.get("base64", "")), validate=False)
        except (ValueError, TypeError):
            continue
        tamanho += len(dados)
        if tamanho > 60 * 1024 * 1024:
            raise HTTPException(413, "Anexos grandes demais (máx. 60 MB no total).")
        anexos.append((str(a.get("caminho") or a.get("nome") or "anexo"), dados))
    if c.get("usar_guardados", True):
        ja = {cam for cam, _ in anexos}
        for meta in _anx_lista():
            if meta.get("caminho") in ja:
                continue
            dados_anx = _anx_bytes(meta)
            tamanho += len(dados_anx)
            if tamanho > 60 * 1024 * 1024:
                raise HTTPException(413, "Anexos grandes demais (máx. 60 MB no total).")
            anexos.append((meta.get("caminho") or "anexo", dados_anx))
    cfg = BASE.config()
    grupos = {g["id"]: g["nome"] for g in cfg.get("grupos", [])}
    raiz = str(c.get("titulo") or f"VISITA {datetime.now(R.FUSO).strftime('%d %m %Y')}")
    from starlette.concurrency import run_in_threadpool   # fora do laço principal: o resto do sistema não trava
    dados = await run_in_threadpool(lambda: PDF.zip_visita(raiz=raiz, anos=anos, membros=membros, linhas=linhas, ate=ate,
                                                           situacoes=situacoes, assist=assist, s1s=s1s, s10_=s10_,
                                                           pastas=cfg.get("pastas", []), por_grupo=bool(c.get("por_grupo")),
                                                           grupos=grupos, anexos=anexos))
    if c.get("marcar_visita"):
        BASE.salvar_config({"visita_ultima": datetime.now(R.FUSO).date().isoformat()})
    return Response(dados, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{PDF.nome_arquivo(raiz)}.zip"', "Cache-Control": "no-store"})


# ══════════════════════════════════════════════════════════════════════════════
# IMPORTAR CARTÕES S-21 (ZIP ou PDFs do JW Hub) → cadastro dos membros
# ══════════════════════════════════════════════════════════════════════════════
CAMPOS_IMPORTAVEIS = ["data_nascimento", "data_batismo", "genero", "classe", "cargo", "categoria"]


def _decodificar(arquivos) -> list[tuple[str, bytes]]:
    saida, total = [], 0
    for a in (arquivos or [])[:400]:
        try:
            dados = base64.b64decode(str(a.get("base64", "")), validate=False)
        except (ValueError, TypeError):
            continue
        total += len(dados)
        if total > 90 * 1024 * 1024:
            raise HTTPException(413, "Arquivos grandes demais (máx. 90 MB por vez).")
        saida.append((str(a.get("nome") or "arquivo"), dados))
    return saida


@router.post("/importar-s21/ler")
async def importar_ler(request: Request):
    _, p = _contexto(request)
    _exigir(p, "membros", "importar cartões")
    c = await request.json()
    BASE.atualizar()
    membros = BASE.membros or {}
    nomes = list(membros.keys())
    linhas = BASE.linhas()
    ja = {(ln["membro_id"], ln["chave"]) for ln in R.validas(linhas)}
    itens = []
    for card in PDF.ler_arquivos(_decodificar(c.get("arquivos"))):
        if card["total"]:
            continue
        mid = card["nome"] if card["nome"] in membros else R.achar_membro(card["nome"], nomes)
        atual = membros.get(mid, {}) if mid else {}
        novo = {"data_nascimento": card["data_nascimento"], "data_batismo": card["data_batismo"], "genero": card["genero"],
                "classe": card["classe"], "cargo": sorted(set(card["cargo"]) | ({"Pioneiro regular"} if card["regular"] else set())),
                "categoria": R.REG if card["regular"] else None}
        difs = {}
        for k, v in novo.items():
            if v in (None, "", []):
                continue
            antes = R.cargos(atual) if k == "cargo" else atual.get(k, "")
            if k == "cargo":
                if not set(v) <= set(antes):
                    difs[k] = [antes, sorted(set(antes) | set(v))]
            elif k == "categoria":
                if not R.eh_regular(atual):
                    difs[k] = [atual.get("categoria", R.PUB), v]
            elif str(antes or "") != str(v):
                difs[k] = [antes, v]
        for k in CAMPOS_SENSIVEIS:
            if k in difs and _nivel(p, k) != "editar":
                difs.pop(k)
        faltando = [m for m in card["meses"] if not mid or (mid, m["chave"]) not in ja]
        part_card = [m["chave"] for m in card["meses"] if m["participou"]]
        sug_inativo = R.somar(max(part_card), 1) if part_card else (R.meses_do_as(card["ano"])[0] if card["ano"] else _mes_atual())
        itens.append({"arquivo": card["arquivo"], "pasta": card["pasta"], "nome": card["nome"], "membro_id": mid,
                      "confianca": "exato" if mid == card["nome"] else ("parecido" if mid else "novo"),
                      "dados": {k: v for k, v in novo.items() if v not in (None, "", [])}, "diferencas": difs,
                      "ano": card["ano"], "meses_faltando": faltando, "inativo_na_pasta": card["pasta"].lower().startswith("inativ"),
                      "sugestao_inativo_desde": sug_inativo})
    itens.sort(key=lambda x: ({"novo": 0, "parecido": 1, "exato": 2}[x["confianca"]], R.normalizar(x["nome"])))
    return _json({"itens": itens, "lidos": len(itens)})


@router.post("/importar-s21/aplicar")
async def importar_aplicar(request: Request):
    u, p = _contexto(request)
    _exigir(p, "membros", "importar cartões")
    c = await request.json()
    BASE.atualizar()
    completar = bool(c.get("completar_meses")) and p["acoes"].get("lancar")
    feitos = {"atualizados": 0, "criados": 0, "meses": 0, "inativos": 0}
    lote, ops = _db().batch(), 0
    novos_rel = {}
    for it in (c.get("itens") or [])[:400]:
        mid = str(it.get("membro_id") or "")
        dados = {k: v for k, v in (it.get("dados") or {}).items() if k in CAMPOS_IMPORTAVEIS}
        for k in CAMPOS_SENSIVEIS:
            if k in dados and _nivel(p, k) != "editar":
                dados.pop(k)
        if "cargo" in dados and mid in (BASE.membros or {}):
            dados["cargo"] = sorted(set(R.cargos(BASE.membros[mid])) | set(dados["cargo"] or []))
        limpos = _limpar_membro(dados, p) if dados else {}
        if limpos.get("categoria") != R.REG:
            limpos.pop("categoria", None)
        if it.get("criar"):
            nome = " ".join(str(it.get("nome", "")).split())
            if len(nome) < 3 or "/" in nome or nome in (BASE.membros or {}):
                continue
            mid = nome
            base = {"nome_oficial": nome, "categoria": R.PUB, "status": "Ativo", "cargo": [], "genero": "", "classe": "",
                    "criado_por": u["login"], "criado_em": _agora(), "origem": "importacao-s21"}
            BASE.gravar_membro(mid, {**base, **limpos}, merge=False)
            feitos["criados"] += 1
        elif mid in (BASE.membros or {}):
            if limpos:
                BASE.gravar_membro(mid, {**limpos, "atualizado_por": u["login"], "atualizado_em": _agora()})
                feitos["atualizados"] += 1
        else:
            continue
        if it.get("marcar_inativo") and R.chave_valida(it.get("inativo_desde")):
            BASE.gravar_membro(mid, {"inativo_desde": it["inativo_desde"], "status": "Inativo"})
            feitos["inativos"] += 1
        if completar:
            ja = {ln["chave"] for ln in R.validas(BASE.linhas()) if ln["membro_id"] == mid}
            for m in it.get("meses") or []:
                ch = m.get("chave")
                if not R.chave_valida(ch) or ch in ja:
                    continue
                rid = _id_novo(mid, ch) + f"i{feitos['meses']:04d}"
                d = _dados_rel(mid, ch, bool(m.get("participou")), _int(m.get("horas", 0), 0, 400),
                               _int(m.get("estudos", 0), 0, 200), str(m.get("observacoes") or "")[:300], u, "importacao-s21")
                if m.get("auxiliar"):
                    d["categoria_mes"] = R.AUX
                lote.set(_db().collection(COL_REL).document(rid), d)
                novos_rel[rid] = d
                ops += 1
                feitos["meses"] += 1
                if ops >= 400:
                    lote.commit(timeout=banco.TIMEOUT)
                    lote, ops = _db().batch(), 0
    if ops:
        lote.commit(timeout=banco.TIMEOUT)
    with BASE.trava:
        for rid, d in novos_rel.items():
            BASE.rels[rid] = {**d, "id": rid}
        BASE._linhas = None
    return {"ok": True, **feitos}
