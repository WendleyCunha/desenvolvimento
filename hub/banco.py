"""
hub/banco.py — conexão única com o Firestore (projeto da env var FIRESTORE_CREDS).

Criada SOB DEMANDA, nunca no import: no PQI, criar o cliente no import deixava
o gRPC pendurado para sempre. Toda chamada usa TIMEOUT para nunca travar a rota.
"""
from __future__ import annotations

import contextvars
import json
import os
import threading
from contextlib import contextmanager

TIMEOUT = 15  # segundos por operação no Firestore

_db = None
_trava = threading.Lock()


class SemBanco(RuntimeError):
    """FIRESTORE_CREDS não configurada no Render."""


def configurado() -> bool:
    return bool(os.environ.get("FIRESTORE_CREDS", "").strip())


def ler_credenciais(bruto: str) -> dict:
    """Aceita o JSON da service account mesmo colado "torto" no Render:
    com quebras de linha reais dentro da private_key, entre aspas extras,
    ou no formato TOML dos secrets do Streamlit ([firebase] chave = "...")."""
    t = bruto.strip()
    if len(t) > 1 and t[0] == t[-1] and t[0] in "'\"" and not t.startswith('{"'):
        t = t[1:-1].strip()
    info = None
    if t.startswith("{"):
        try:
            info = json.loads(t, strict=False)  # strict=False: tolera quebras de linha reais
        except json.JSONDecodeError as e:
            raise SemBanco(f"FIRESTORE_CREDS não é um JSON válido (linha {e.lineno}, coluna {e.colno}). "
                           "Cole o conteúdo do arquivo .json inteiro, de { até }.") from None
    else:
        try:
            import tomllib
            dados = tomllib.loads(t)
        except Exception:
            raise SemBanco("FIRESTORE_CREDS precisa ser o conteúdo do arquivo .json da service account "
                           "(começa com { e termina com }).") from None
        def _achar(d):
            if isinstance(d, dict):
                if "private_key" in d:
                    return d
                for v in d.values():
                    r = _achar(v)
                    if r:
                        return r
            elif isinstance(d, str) and "private_key" in d:
                # ex.: textkey = """{ ...json... }"""  (secrets do Parque Aliança)
                try:
                    return json.loads(d, strict=False)
                except json.JSONDecodeError:
                    return None
            return None
        info = _achar(dados)
        if info is None:
            raise SemBanco("FIRESTORE_CREDS: não achei a private_key no texto colado.")
    if not isinstance(info, dict):
        raise SemBanco("FIRESTORE_CREDS: formato inesperado.")
    if isinstance(info.get("private_key"), str):
        info["private_key"] = info["private_key"].replace("\\n", "\n")
    faltam = [k for k in ("project_id", "private_key", "client_email") if not info.get(k)]
    if faltam:
        raise SemBanco("FIRESTORE_CREDS: faltam os campos " + ", ".join(faltam) + ".")
    return info


def _cliente():
    global _db
    if _db is None:
        with _trava:
            if _db is None:
                bruto = os.environ.get("FIRESTORE_CREDS", "").strip()
                if not bruto:
                    raise SemBanco("FIRESTORE_CREDS não configurada no Render.")
                from google.cloud import firestore
                from google.oauth2 import service_account

                info = ler_credenciais(bruto)
                cred = service_account.Credentials.from_service_account_info(info)
                _db = firestore.Client(credentials=cred, project=info["project_id"])
                _vigiar()
    return _db


# ── COTA: o plano gratuito do Firestore tem limite diário de leituras. Estourou → o Google responde 429
# e cada chamada fica tentando de novo por até 5 min, prendendo o servidor inteiro. Aqui o hub percebe,
# para de chamar o banco e responde na hora com um aviso claro, até a cota voltar (meia-noite do Pacífico).
_cota = {"ate": 0.0}
MSG_COTA = ("Limite diário gratuito do banco de dados atingido. O sistema volta sozinho quando a cota "
            "renovar (por volta das 5h, horário de Brasília). Nenhum dado foi perdido.")


def eh_cota(exc: BaseException) -> bool:
    t = f"{type(exc).__name__}: {exc}"
    return "ResourceExhausted" in t or "Quota exceeded" in t or "429 Quota" in t


def marcar_sem_cota():
    import datetime as dt
    agora = dt.datetime.now(dt.timezone.utc)
    reset = agora.replace(hour=8, minute=5, second=0, microsecond=0)   # 00:05 no Pacífico (PST) = 05:05 em Brasília
    if reset <= agora:
        reset += dt.timedelta(days=1)
    _cota["ate"] = reset.timestamp()


def sem_cota() -> bool:
    import time
    return time.time() < _cota["ate"]


def liberar_cota():
    _cota["ate"] = 0.0


# ── VIGIA: se a conexão gRPC pendurar (acontece às vezes depois de reiniciar), recria sozinha ──
# Sem isso o banco "some" e TODA tela fica carregando até alguém reiniciar o Render.
_vigia = {"ligado": False, "falhas": 0, "recriado": 0, "ultimo": ""}


def _testar(cli) -> bool:
    import concurrent.futures as cf
    ex = cf.ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(lambda: cli.collection("config").document("_vigia").get(timeout=8, retry=None))
    try:
        fut.result(timeout=10)
        _vigia["ultimo"] = "ok"
        liberar_cota()
        return True
    except Exception as e:  # noqa: BLE001
        _vigia["ultimo"] = f"{type(e).__name__}: {str(e)[:160]}"
        if eh_cota(e):            # cota estourada: não adianta recriar a conexão
            marcar_sem_cota()
            return True
        return False
    finally:
        ex.shutdown(wait=False)


def _vigiar():
    if _vigia["ligado"]:
        return
    _vigia["ligado"] = True

    def laco():
        import time
        global _db
        time.sleep(3)
        while True:
            cli = _db
            if cli is not None and not _testar(cli):
                _vigia["falhas"] += 1
                if _vigia["falhas"] >= 2:          # 2 testes seguidos sem resposta → conexão nova
                    with _trava:
                        if _db is cli:
                            _db = None
                    _vigia["falhas"] = 0
                    _vigia["recriado"] += 1
                    try:
                        _cliente()
                    except Exception:  # noqa: BLE001
                        pass
            else:
                _vigia["falhas"] = 0
            time.sleep(600 if sem_cota() else 300 if _vigia["falhas"] == 0 else 20)

    threading.Thread(target=laco, name="vigia-firestore", daemon=True).start()


def estado_vigia() -> dict:
    return {**_vigia, "sem_cota_ate": _cota["ate"]}


# ══════════════════════════════════════════════════════════════════════════════
# EMPRESAS — o mesmo hub, vários "sistemas" separados (Configurações → Duplicar sistema)
# ──────────────────────────────────────────────────────────────────────────────
# A empresa da requisição fica num contextvar (o main.py põe a do usuário logado).
# PRINCIPAL = os dados de sempre, com os nomes de coleção de sempre (nada migra).
# Outra empresa = as MESMAS coleções com prefixo "e_<id>__" → começa vazia e nada
# dela se mistura com as outras. Usuários e o cadastro de empresas são globais.
# ══════════════════════════════════════════════════════════════════════════════
PRINCIPAL = "principal"
GLOBAIS = {"hub_usuarios", "hub_empresas"}
_EMPRESA: contextvars.ContextVar[str] = contextvars.ContextVar("empresa", default=PRINCIPAL)


def empresa_atual() -> str:
    return _EMPRESA.get()


def definir_empresa(eid: str | None):
    """Põe a empresa no contexto atual; devolve o token para desfazer (contextvars.reset)."""
    return _EMPRESA.set(eid or PRINCIPAL)


@contextmanager
def usar_empresa(eid: str | None):
    tk = _EMPRESA.set(eid or PRINCIPAL)
    try:
        yield
    finally:
        _EMPRESA.reset(tk)


def prefixo_publico(eid: str | None = None) -> str:
    """Começo dos links públicos (app do cliente, motorista, relatórios, entrega): "" na principal, "/<empresa>" nas outras."""
    eid = eid or empresa_atual()
    return "" if eid == PRINCIPAL else f"/{eid}"


def nome_colecao(nome: str, eid: str | None = None) -> str:
    eid = eid or empresa_atual()
    if eid == PRINCIPAL or nome in GLOBAIS:
        return nome
    return f"e_{eid}__{nome}"


class _Banco:
    """Cliente do Firestore que separa as coleções por empresa (o resto passa direto)."""
    __slots__ = ("_c",)

    def __init__(self, cliente):
        self._c = cliente

    def collection(self, nome: str, *resto):
        return self._c.collection(nome_colecao(nome), *resto)

    def __getattr__(self, n):
        return getattr(self._c, n)


def envolver(cliente):
    """Para outro cliente do Firestore (ex.: o banco próprio dos Tickets) também separar por empresa."""
    return _Banco(cliente)


def db():
    """Firestore da empresa da requisição."""
    return _Banco(_cliente())


# ══════════════════════════════════════════════════════════════════════════════
# BANCOS PRÓPRIOS POR SISTEMA — cada projeto do Firebase tem a sua cota grátis.
# A chave fica SÓ no Render (FIRESTORE_CREDS_<SISTEMA>), nunca no GitHub.
# A troca é por chave: <SISTEMA>_BANCO=novo. Sem ela, tudo segue no banco de sempre.
# ══════════════════════════════════════════════════════════════════════════════
_extras: dict = {}


def _cliente_extra(var: str):
    if var not in _extras:
        with _trava:
            if var not in _extras:
                bruto = os.environ.get(var, "").strip()
                if not bruto:
                    raise SemBanco(f"{var} não configurada no Render.")
                from google.cloud import firestore
                from google.oauth2 import service_account
                info = ler_credenciais(bruto)
                cred = service_account.Credentials.from_service_account_info(info)
                _extras[var] = firestore.Client(credentials=cred, project=info["project_id"])
    return _extras[var]


def projeto_extra(var: str) -> str:
    try:
        return ler_credenciais(os.environ.get(var, "").strip()).get("project_id", "")
    except Exception:  # noqa: BLE001
        return ""


def lila_tem_banco() -> bool:
    return bool(os.environ.get("FIRESTORE_CREDS_LILA", "").strip())


def lila_no_banco_novo() -> bool:
    return lila_tem_banco() and os.environ.get("LILA_BANCO", "").strip().lower() == "novo"


_lila = {"pronto": False, "gancho": None, "trava": threading.Lock()}


def db_lila():
    """Banco da Lila: o próprio (depois de copiado e ligado) ou o de sempre.
    Na PRIMEIRA vez que o banco próprio é usado (logo depois de ligar LILA_BANCO=novo), o gancho copia tudo
    do banco de sempre para o novo ANTES de qualquer leitura/gravação — assim nada escrito até a troca se perde.
    Se a cópia falhar, a Lila não usa o banco novo vazio: responde 503 e tenta de novo na próxima vez."""
    if not lila_no_banco_novo():
        return db()
    if not _lila["pronto"]:
        with _lila["trava"]:
            if not _lila["pronto"]:
                if _lila["gancho"]:
                    _lila["gancho"]()
                _lila["pronto"] = True
    return _Banco(_cliente_extra("FIRESTORE_CREDS_LILA"))


def db_lila_novo():
    """Só para a cópia: o banco novo da Lila, mesmo antes de ligar."""
    return _Banco(_cliente_extra("FIRESTORE_CREDS_LILA"))


# ══════════════════════════════════════════════════════════════════════════════
# NÚCLEO (tela inicial): login, usuários e empresas — o que o hub precisa para ABRIR.
# Com NUCLEO_BANCO=lila (usa a chave da Lila) ou NUCLEO_BANCO=novo (FIRESTORE_CREDS_NUCLEO), o núcleo sai do banco
# de sempre: se a cota dele acabar, ainda dá para entrar, ver o menu e usar a Lila. Na 1ª vez, copia
# hub_usuarios e hub_empresas do banco de sempre (mesmos ids) e marca _migracao/nucleo; se a cópia falhar, nada troca.
# ══════════════════════════════════════════════════════════════════════════════
COLECOES_NUCLEO = ("hub_usuarios", "hub_empresas")
_nucleo = {"pronto": False, "trava": threading.Lock(), "erro": ""}


def nucleo_modo() -> str:
    m = os.environ.get("NUCLEO_BANCO", "").strip().lower()
    if m == "lila" and lila_tem_banco():
        return "lila"
    if m == "novo" and os.environ.get("FIRESTORE_CREDS_NUCLEO", "").strip():
        return "novo"
    return ""


def nucleo_proprio() -> bool:
    return bool(nucleo_modo())


def _nucleo_cliente():
    return _cliente_extra("FIRESTORE_CREDS_LILA" if nucleo_modo() == "lila" else "FIRESTORE_CREDS_NUCLEO")


def _migrar_nucleo():
    novo, velho = _nucleo_cliente(), _cliente()
    marca = novo.collection("_migracao").document("nucleo")
    if marca.get(timeout=30).exists:
        return
    contas = {}
    for col in COLECOES_NUCLEO:
        n = 0
        for d in velho.collection(col).stream(timeout=120):
            novo.collection(col).document(d.id).set(d.to_dict() or {}, timeout=60)
            n += 1
        contas[col] = n
    for col, n in contas.items():
        if n and sum(1 for _ in novo.collection(col).stream(timeout=120)) < n:
            raise SemBanco(f"A cópia do núcleo não conferiu em {col}. Nada foi trocado.")
    import datetime as dt
    marca.set({"feito_em": dt.datetime.now(dt.timezone.utc).isoformat(), "colecoes": contas}, timeout=30)


def db_global():
    """Firestore sem prefixo — só para o que é do hub inteiro (usuários e empresas): o NÚCLEO."""
    if not nucleo_proprio():
        return _cliente()
    if not _nucleo["pronto"]:
        with _nucleo["trava"]:
            if not _nucleo["pronto"]:
                try:
                    _migrar_nucleo()
                except Exception as e:  # noqa: BLE001
                    _nucleo["erro"] = f"{type(e).__name__}: {str(e)[:200]}"
                    raise SemBanco("O núcleo do hub está mudando de banco e a cópia não terminou. Tente em alguns minutos.") from e
                _nucleo["pronto"] = True
                _nucleo["erro"] = ""
    return _nucleo_cliente()


def estado_nucleo() -> dict:
    return {"modo": nucleo_modo() or "banco de sempre", "pronto": _nucleo["pronto"], "erro": _nucleo["erro"]}


# ══════════════════════════════════════════════════════════════════════════════
# TEOCRACIA (Passagens + Secretário + app de Relatórios) num projeto Firebase só deles.
# Render: FIRESTORE_CREDS_TEOCRACIA = chave do projeto · TEOCRACIA_BANCO=novo liga.
# Na 1ª vez, copia do banco de sempre TODAS as coleções desses módulos (de todas as empresas, com subcoleções,
# mesmos ids) e marca _migracao/teocracia. Pode parar no meio (cota): na próxima vez continua — coleção que já
# conferiu é pulada. Enquanto a cópia não termina, esses módulos respondem 503 (não usam banco novo pela metade).
# O banco de sempre fica intacto (backup). Voltar = apagar TEOCRACIA_BANCO.
# ══════════════════════════════════════════════════════════════════════════════
COLECOES_TEOCRACIA = ("membros_v2", "relatorios_parque_alianca", "congregacoes", "anuncios",
                      "relatorios_lembretes", "relatorios_lembretes_envios",   # Secretário + app de Relatórios
                      "secretaria_arquivos", "secretaria_arquivos_partes",     # arquivos da ficha (carta recebida)
                      "eventos", "cadastro_geral")                              # Passagens
_teo = {"pronto": False, "trava": threading.Lock(), "erro": "", "falhou_em": 0.0, "copia": {}}


# [dez/2026] Liga/desliga pelo botão em Secretário › Ajustes (fica gravado no núcleo, hub_sistema/teocracia).
# Precisa da chave FIRESTORE_CREDS_TEOCRACIA no Render. Antes, valia TEOCRACIA_BANCO=novo — não é mais usado.
_teo_flag = {"v": None, "em": 0.0, "doc": {}}


def teocracia_tem_chave() -> bool:
    return bool(os.environ.get("FIRESTORE_CREDS_TEOCRACIA", "").strip())


def _ref_flag():
    return db_global().collection("hub_sistema").document("teocracia")


def flag_teocracia(forcar: bool = False) -> dict:
    """O que está gravado (ligado, quem, quando, antigo_apagado). Lido no máximo a cada 30 s."""
    import time
    if forcar or _teo_flag["v"] is None or time.time() - _teo_flag["em"] > 30:
        try:
            snap = _ref_flag().get(timeout=15)
            _teo_flag["doc"] = (snap.to_dict() or {}) if snap.exists else {}
            _teo_flag["v"] = bool(_teo_flag["doc"].get("ligado"))
        except Exception:  # noqa: BLE001
            if _teo_flag["v"] is None:
                _teo_flag["v"] = False
        _teo_flag["em"] = time.time()
    return {**_teo_flag["doc"], "ligado": bool(_teo_flag["v"])}


def gravar_flag_teocracia(**campos):
    import datetime as dt
    atual = flag_teocracia(forcar=True)
    novo = {**{k: v for k, v in atual.items()}, **campos, "atualizado_em": dt.datetime.now(dt.timezone.utc).isoformat()}
    _ref_flag().set(novo, timeout=30)
    import time
    _teo_flag.update(v=bool(novo.get("ligado")), em=time.time(), doc=novo)
    if not novo.get("ligado"):
        _teo.update(pronto=False, falhou_em=0.0)
    return novo


def teocracia_proprio() -> bool:
    return teocracia_tem_chave() and flag_teocracia()["ligado"]


def _base_colecao(nome: str) -> str:
    """'e_loja__membros_v2' → 'membros_v2' (coleções das outras empresas)."""
    return nome.split("__", 1)[1] if nome.startswith("e_") and "__" in nome else nome


def colecoes_teocracia(cli) -> list[str]:
    return sorted(c.id for c in cli.collections() if _base_colecao(c.id) in COLECOES_TEOCRACIA)


def _contar_col(col) -> int:
    r = col.count().get(timeout=120)
    return int(r[0][0].value)


def _copiar_arvore(velho_col, novo_col, conta: dict):
    """Copia os documentos de uma coleção e, recursivamente, as subcoleções. Lotes por tamanho (até ~4 MB / 200 docs)."""
    import json as _json
    lote, n, tam = novo_col._client.batch(), 0, 0
    for d in velho_col.stream(timeout=600):
        dados = d.to_dict() or {}
        t = len(_json.dumps(dados, default=str, ensure_ascii=False).encode("utf-8")) + 1024
        if n and (n >= 200 or tam + t > 4_000_000):
            lote.commit(timeout=180)
            lote, n, tam = novo_col._client.batch(), 0, 0
        lote.set(novo_col.document(d.id), dados)
        n += 1
        tam += t
        conta["docs"] = conta.get("docs", 0) + 1
    if n:
        lote.commit(timeout=180)
    for ref in velho_col.list_documents():          # documento só com subcoleção não aparece no stream
        for sub in ref.collections():
            _copiar_arvore(sub, novo_col.document(ref.id).collection(sub.id), conta)


def _migrar_teocracia():
    novo, velho = _cliente_extra("FIRESTORE_CREDS_TEOCRACIA"), _cliente()
    marca = novo.collection("_migracao").document("teocracia")
    if marca.get(timeout=30).exists:
        return
    import datetime as dt
    copia = _teo["copia"] = {}
    for nome in colecoes_teocracia(velho):
        info = copia[nome] = {}
        o = _contar_col(velho.collection(nome))
        info["origem"] = o
        if o and _contar_col(novo.collection(nome)) >= o and nome != "congregacoes":
            info["fase"] = "já estava completa"
            continue
        info["fase"] = "copiando"
        _copiar_arvore(velho.collection(nome), novo.collection(nome), info)
        info["novo"] = _contar_col(novo.collection(nome))
        if info["novo"] < o:
            raise SemBanco(f"A cópia não conferiu em {nome} ({info['novo']} de {o}). Nada foi trocado.")
        info["fase"] = "ok"
    marca.set({"feito_em": dt.datetime.now(dt.timezone.utc).isoformat(),
               "colecoes": {k: v.get("origem", 0) for k, v in copia.items()}}, timeout=30)


def db_teocracia():
    """Banco de Passagens, Secretário e Relatórios: o próprio (depois de copiado) ou o de sempre."""
    if not teocracia_proprio():
        return db()
    if not _teo["pronto"]:
        import time
        if not _teo["trava"].acquire(blocking=False):   # outra requisição está copiando: não prende esta
            raise SemBanco("Passagens e Secretário estão copiando os dados para o banco novo. Aguarde alguns minutos.")
        try:
            if not _teo["pronto"]:
                if _teo["falhou_em"] and time.time() - _teo["falhou_em"] < 120:
                    raise SemBanco("Passagens e Secretário estão mudando de banco. Tente de novo em 2 minutos.")
                _teo["copiando"] = True
                try:
                    _migrar_teocracia()
                except Exception as e:  # noqa: BLE001
                    _teo["falhou_em"] = time.time()
                    _teo["erro"] = ("cota do banco de sempre acabou no meio da cópia — continua depois das 5h"
                                    if eh_cota(e) else f"{type(e).__name__}: {str(e)[:200]}")
                    raise SemBanco("Passagens e Secretário estão mudando de banco e a cópia não terminou. "
                                   "Tente em alguns minutos.") from e
                finally:
                    _teo["copiando"] = False
                _teo.update(pronto=True, erro="", falhou_em=0.0)
        finally:
            _teo["trava"].release()
    return _Banco(_cliente_extra("FIRESTORE_CREDS_TEOCRACIA"))


def iniciar_copia_teocracia():
    """Liga a cópia em segundo plano (o botão Ligar não fica esperando)."""
    def _rodar():
        try:
            db_teocracia()
        except Exception:  # noqa: BLE001
            pass
    threading.Thread(target=_rodar, name="copia-teocracia", daemon=True).start()


def apagar_teocracia(onde: str, eid: str) -> int:
    """Apaga, de vez, as coleções de Passagens/Secretário/Relatórios DESTA empresa no banco 'antigo' ou 'novo'.
    Guardas: o antigo só com o novo ligado e copiado; o novo só com ele desligado (nunca o que está em uso)."""
    if onde == "antigo":
        if not (teocracia_proprio() and _teo["pronto"]):
            raise SemBanco("Só dá para apagar o banco antigo com o banco novo ligado e a cópia conferida.")
        cli = _cliente()
    elif onde == "novo":
        if teocracia_proprio():
            raise SemBanco("O banco novo está em uso. Desligue antes de apagar.")
        if not teocracia_tem_chave():
            raise SemBanco("Banco novo não configurado.")
        cli = _cliente_extra("FIRESTORE_CREDS_TEOCRACIA")
    else:
        raise SemBanco("Banco desconhecido.")
    total = 0
    for base in COLECOES_TEOCRACIA:
        total += cli.recursive_delete(cli.collection(nome_colecao(base, eid))) or 0
    if onde == "novo":   # na próxima vez que ligar, copia tudo de novo do antigo
        try:
            cli.collection("_migracao").document("teocracia").delete(timeout=30)
        except Exception:  # noqa: BLE001
            pass
        _teo.update(pronto=False, copia={})
    return total


def estado_teocracia() -> dict:
    f = flag_teocracia()
    return {"tem_chave": teocracia_tem_chave(), "ligado": teocracia_proprio(), "projeto": projeto_extra("FIRESTORE_CREDS_TEOCRACIA"),
            "pronto": _teo["pronto"], "copiando": bool(_teo.get("copiando")), "erro": _teo["erro"], "copia": _teo["copia"],
            "antigo_apagado": bool(f.get("antigo_apagado")), "por": f.get("por", ""), "em": f.get("atualizado_em", "")}


class _PorEmpresa:
    """Um objeto (cache, fila, estado) por empresa: `BASE = banco.por_empresa(_Base)`.
    Por fora parece o objeto de sempre; por dentro cada empresa tem o seu."""
    __slots__ = ("_fab", "_mapa", "_trava")

    def __init__(self, fabrica):
        object.__setattr__(self, "_fab", fabrica)
        object.__setattr__(self, "_mapa", {})
        object.__setattr__(self, "_trava", threading.Lock())

    def _alvo(self):
        e, m = empresa_atual(), self._mapa
        if e not in m:
            with self._trava:
                if e not in m:
                    m[e] = self._fab()
        return m[e]

    def __getattr__(self, n):
        return getattr(self._alvo(), n)

    def __setattr__(self, n, v):
        setattr(self._alvo(), n, v)

    def __delattr__(self, n):
        delattr(self._alvo(), n)

    def __getitem__(self, k):
        return self._alvo()[k]

    def __setitem__(self, k, v):
        self._alvo()[k] = v

    def __delitem__(self, k):
        del self._alvo()[k]

    def __contains__(self, k):
        return k in self._alvo()

    def __iter__(self):
        return iter(self._alvo())

    def __len__(self):
        return len(self._alvo())

    def __bool__(self):
        return bool(self._alvo())

    def __repr__(self):
        return f"<por empresa {empresa_atual()}: {self._alvo()!r}>"


def por_empresa(fabrica):
    return _PorEmpresa(fabrica)


def thread(alvo, *args, **kw):
    """threading.Thread que leva junto a empresa de quem pediu (o contextvar não passa sozinho)."""
    ctx = contextvars.copy_context()
    t = threading.Thread(target=lambda: ctx.run(alvo, *args, **kw), daemon=True)
    t.start()
    return t
