"""
banco.py — VERSÃO LOCAL (no PC) do banco do Secretário.
─────────────────────────────────────────────────────────────────────────────
Imita a parte do Firestore que o Secretário usa (coleções, documentos, subcoleções,
set/merge, where, batch, recursive_delete), mas grava num arquivo SQLite:
    dados/secretario.db
Assim o mesmo secretaria.py do hub roda aqui sem mudar nada.

Também cria os módulos google.cloud.firestore (DELETE_FIELD) e
google.cloud.firestore_v1.base_query (FieldFilter) — o Google não precisa estar instalado.
"""
from __future__ import annotations

import contextvars
import copy
import json
import os
import sqlite3
import sys
import threading
import types
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

LOCAL = True
TIMEOUT = 15
PRINCIPAL = "principal"
GLOBAIS: set[str] = set()

PASTA_DADOS = Path(os.environ.get("SECRETARIO_DADOS") or (Path(__file__).resolve().parent.parent / "dados"))
ARQUIVO = PASTA_DADOS / "secretario.db"


# ══════════════════════════════════════════════════════════════════════════════
# imitações do pacote do Google
# ══════════════════════════════════════════════════════════════════════════════
class _Sentinela:
    def __init__(self, nome):
        self.nome = nome

    def __repr__(self):
        return self.nome


DELETE_FIELD = _Sentinela("DELETE_FIELD")
SERVER_TIMESTAMP = _Sentinela("SERVER_TIMESTAMP")


class FieldFilter:
    def __init__(self, field_path, op_string, value):
        self.field_path, self.op_string, self.value = field_path, op_string, value


def _instalar_shims():
    if "google.cloud.firestore" in sys.modules:
        return
    g = sys.modules.setdefault("google", types.ModuleType("google"))
    c = sys.modules.setdefault("google.cloud", types.ModuleType("google.cloud"))
    g.cloud = c
    fs = types.ModuleType("google.cloud.firestore")
    fs.DELETE_FIELD, fs.SERVER_TIMESTAMP = DELETE_FIELD, SERVER_TIMESTAMP
    v1 = types.ModuleType("google.cloud.firestore_v1")
    bq = types.ModuleType("google.cloud.firestore_v1.base_query")
    bq.FieldFilter = FieldFilter
    v1.base_query = bq
    c.firestore, c.firestore_v1 = fs, v1
    sys.modules.update({"google.cloud.firestore": fs, "google.cloud.firestore_v1": v1, "google.cloud.firestore_v1.base_query": bq})


_instalar_shims()


# ══════════════════════════════════════════════════════════════════════════════
# gravação (JSON com datas marcadas)
# ══════════════════════════════════════════════════════════════════════════════
def _cod(v):
    if v is SERVER_TIMESTAMP:
        v = datetime.now(timezone.utc)
    if isinstance(v, datetime):
        return {"__dt__": (v if v.tzinfo else v.replace(tzinfo=timezone.utc)).isoformat()}
    if isinstance(v, date):
        return {"__d__": v.isoformat()}
    if isinstance(v, dict):
        return {str(k): _cod(x) for k, x in v.items() if x is not DELETE_FIELD}
    if isinstance(v, (list, tuple, set)):
        return [_cod(x) for x in v]
    return v


def _dec(v):
    if isinstance(v, dict):
        if len(v) == 1 and "__dt__" in v:
            return datetime.fromisoformat(v["__dt__"])
        if len(v) == 1 and "__d__" in v:
            return date.fromisoformat(v["__d__"])
        return {k: _dec(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_dec(x) for x in v]
    return v


_trava = threading.RLock()
_con: sqlite3.Connection | None = None


def _c() -> sqlite3.Connection:
    global _con
    if _con is None:
        PASTA_DADOS.mkdir(parents=True, exist_ok=True)
        _con = sqlite3.connect(str(ARQUIVO), check_same_thread=False, isolation_level=None)
        _con.execute("PRAGMA journal_mode=WAL")
        _con.execute("CREATE TABLE IF NOT EXISTS docs (col TEXT NOT NULL, id TEXT NOT NULL, dados TEXT NOT NULL, PRIMARY KEY (col, id))")
    return _con


def _ler(col: str, did: str):
    with _trava:
        r = _c().execute("SELECT dados FROM docs WHERE col=? AND id=?", (col, did)).fetchone()
    return _dec(json.loads(r[0])) if r else None


def _gravar(col: str, did: str, dados: dict, con=None):
    (con or _c()).execute("INSERT OR REPLACE INTO docs (col, id, dados) VALUES (?, ?, ?)",
                          (col, did, json.dumps(_cod(dados), ensure_ascii=False)))


def _apagar(col: str, did: str, con=None):
    (con or _c()).execute("DELETE FROM docs WHERE col=? AND id=?", (col, did))


# ══════════════════════════════════════════════════════════════════════════════
# objetos no formato do Firestore
# ══════════════════════════════════════════════════════════════════════════════
class Snapshot:
    def __init__(self, ref, dados):
        self.reference, self._d = ref, dados

    @property
    def id(self):
        return self.reference.id

    @property
    def exists(self):
        return self._d is not None

    def to_dict(self):
        return copy.deepcopy(self._d) if self._d is not None else None

    def get(self, campo):
        return (self._d or {}).get(campo)


def _mesclar(atual: dict, novo: dict) -> dict:
    out = dict(atual or {})
    for k, v in novo.items():
        if v is DELETE_FIELD:
            out.pop(k, None)
        elif "." in k:   # "a.b": campo dentro de mapa
            pai, filho = k.split(".", 1)
            out[pai] = _mesclar(out.get(pai) if isinstance(out.get(pai), dict) else {}, {filho: v})
        else:
            out[k] = v
    return out


class DocRef:
    def __init__(self, col: str, did: str):
        self._col, self.id = col, did

    @property
    def path(self):
        return f"{self._col}/{self.id}"

    @property
    def parent(self):
        return ColRef(self._col)

    def get(self, timeout=None, **_):
        return Snapshot(self, _ler(self._col, self.id))

    def set(self, dados, merge=False, timeout=None, **_):
        with _trava:
            if merge:
                dados = _mesclar(_ler(self._col, self.id) or {}, dados)
            _gravar(self._col, self.id, dados)

    def update(self, dados, timeout=None, **_):
        with _trava:
            atual = _ler(self._col, self.id)
            if atual is None:
                raise KeyError(f"Documento não existe: {self.path}")
            _gravar(self._col, self.id, _mesclar(atual, dados))

    def delete(self, timeout=None, **_):
        with _trava:
            _apagar(self._col, self.id)

    def collection(self, nome: str):
        return ColRef(f"{self.path}/{nome}")

    def collections(self, **_):
        pref = self.path + "/"
        with _trava:
            cols = [r[0] for r in _c().execute("SELECT DISTINCT col FROM docs WHERE col LIKE ?", (pref + "%",))]
        nomes = sorted({c[len(pref):].split("/")[0] for c in cols})
        return [ColRef(pref + n) for n in nomes]


def _cmp(op, a, b):
    try:
        if op == "==":
            return a == b
        if op == "!=":
            return a != b
        if op == "in":
            return a in b
        if op == "not-in":
            return a not in b
        if op == "array_contains":
            return isinstance(a, list) and b in a
        if op == "array_contains_any":
            return isinstance(a, list) and any(x in a for x in b)
        if a is None:
            return False
        return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]
    except Exception:  # noqa: BLE001 — tipos diferentes não batem
        return False


class Query:
    def __init__(self, col: str, filtros=None, ordem=None, lim=None):
        self._col, self._f, self._o, self._lim = col, list(filtros or []), list(ordem or []), lim

    def where(self, campo=None, op=None, valor=None, filter=None):  # noqa: A002
        f = filter or FieldFilter(campo, op, valor)
        return Query(self._col, self._f + [f], self._o, self._lim)

    def order_by(self, campo, direction="ASCENDING"):
        return Query(self._col, self._f, self._o + [(campo, str(direction).upper().startswith("DESC"))], self._lim)

    def limit(self, n):
        return Query(self._col, self._f, self._o, n)

    def stream(self, timeout=None, **_):
        with _trava:
            linhas = _c().execute("SELECT id, dados FROM docs WHERE col=? ORDER BY id", (self._col,)).fetchall()
        out = []
        for did, txt in linhas:
            d = _dec(json.loads(txt))
            if all(_cmp(f.op_string, d.get(f.field_path), f.value) for f in self._f):
                out.append(Snapshot(DocRef(self._col, did), d))
        for campo, desc in reversed(self._o):
            out.sort(key=lambda s: (s._d.get(campo) is None, s._d.get(campo)), reverse=desc)
        return out[: self._lim] if self._lim else out

    def get(self, timeout=None, **_):
        return self.stream()


class ColRef(Query):
    def __init__(self, caminho: str):
        super().__init__(caminho)

    @property
    def id(self):
        return self._col.rsplit("/", 1)[-1]

    @property
    def path(self):
        return self._col

    def document(self, did: str | None = None):
        return DocRef(self._col, did or uuid.uuid4().hex[:20])

    def add(self, dados, **_):
        ref = self.document()
        ref.set(dados)
        return None, ref

    def list_documents(self, **_):
        pref = self._col + "/"
        with _trava:
            ids = {r[0] for r in _c().execute("SELECT id FROM docs WHERE col=?", (self._col,))}
            for (c,) in _c().execute("SELECT DISTINCT col FROM docs WHERE col LIKE ?", (pref + "%",)):
                ids.add(c[len(pref):].split("/")[0])   # documento "fantasma": só tem subcoleções
        return [DocRef(self._col, i) for i in sorted(ids)]


class Lote:
    def __init__(self):
        self._ops = []

    def set(self, ref, dados, merge=False):
        self._ops.append(("set", ref, dados, merge))

    def update(self, ref, dados):
        self._ops.append(("upd", ref, dados, True))

    def delete(self, ref):
        self._ops.append(("del", ref, None, False))

    def commit(self, timeout=None, **_):
        with _trava:
            con = _c()
            con.execute("BEGIN")
            try:
                for op, ref, d, merge in self._ops:
                    if op == "del":
                        _apagar(ref._col, ref.id, con)
                    else:
                        if merge:
                            atual = _ler(ref._col, ref.id)
                            if op == "upd" and atual is None:
                                raise KeyError(f"Documento não existe: {ref.path}")
                            d = _mesclar(atual or {}, d)
                        _gravar(ref._col, ref.id, d, con)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        self._ops = []


class Cliente:
    def collection(self, nome: str, *resto):
        caminho = "/".join([nome, *resto])
        return ColRef(caminho)

    def document(self, caminho: str):
        col, did = caminho.rsplit("/", 1)
        return DocRef(col, did)

    def batch(self):
        return Lote()

    def collections(self):
        with _trava:
            cols = [r[0] for r in _c().execute("SELECT DISTINCT col FROM docs")]
        return [ColRef(n) for n in sorted({c.split("/")[0] for c in cols})]

    def recursive_delete(self, ref, **_):
        with _trava:
            con = _c()
            if isinstance(ref, DocRef):
                n = con.execute("DELETE FROM docs WHERE (col=? AND id=?) OR col LIKE ?", (ref._col, ref.id, ref.path + "/%")).rowcount
            else:
                n = con.execute("DELETE FROM docs WHERE col=? OR col LIKE ?", (ref._col, ref._col + "/%")).rowcount
        return n

    # ── usados pela versão local (carregar / substituir tudo) ──
    def substituir_tudo(self, colecoes: dict[str, dict]) -> int:
        n = 0
        with _trava:
            con = _c()
            con.execute("BEGIN")
            try:
                con.execute("DELETE FROM docs")
                for col, docs in colecoes.items():
                    for did, dados in (docs or {}).items():
                        con.execute("INSERT OR REPLACE INTO docs (col, id, dados) VALUES (?, ?, ?)",
                                    (col, str(did), json.dumps(dados, ensure_ascii=False)))   # já vem no formato __dt__
                        n += 1
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
        return n

    def contar(self) -> int:
        with _trava:
            return _c().execute("SELECT COUNT(*) FROM docs").fetchone()[0]


_CLIENTE = Cliente()


# ══════════════════════════════════════════════════════════════════════════════
# a mesma "cara" do banco.py do hub (uma empresa só: a principal)
# ══════════════════════════════════════════════════════════════════════════════
_EMPRESA: contextvars.ContextVar[str] = contextvars.ContextVar("empresa", default=PRINCIPAL)


def configurado() -> bool:
    return True


def empresa_atual() -> str:
    return _EMPRESA.get()


def definir_empresa(eid=None):
    return _EMPRESA.set(eid or PRINCIPAL)


@contextmanager
def usar_empresa(eid=None):
    tk = _EMPRESA.set(eid or PRINCIPAL)
    try:
        yield
    finally:
        _EMPRESA.reset(tk)


def prefixo_publico(eid=None) -> str:
    return ""


def nome_colecao(nome: str, eid=None) -> str:
    return nome


def db():
    return _CLIENTE


def db_teocracia():
    return _CLIENTE


def db_global():
    return _CLIENTE


def envolver(cliente):
    return cliente


class _PorEmpresa:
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

    def __getitem__(self, k):
        return self._alvo()[k]

    def __setitem__(self, k, v):
        self._alvo()[k] = v

    def __contains__(self, k):
        return k in self._alvo()

    def __iter__(self):
        return iter(self._alvo())

    def __len__(self):
        return len(self._alvo())

    def __bool__(self):
        return bool(self._alvo())


def por_empresa(fabrica):
    return _PorEmpresa(fabrica)


def thread(alvo, *args, **kw):
    ctx = contextvars.copy_context()
    t = threading.Thread(target=lambda: ctx.run(alvo, *args, **kw), daemon=True)
    t.start()
    return t
