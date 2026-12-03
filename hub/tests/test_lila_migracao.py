"""Cópia da Lila para o banco próprio: copia tudo, mesmos ids, pula o que já está completo, não apaga nada."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _Doc:
    def __init__(self, i, d): self.id, self._d = i, d
    def to_dict(self): return dict(self._d)


class _Cont:
    def __init__(self, n): self.value = n


class _Col:
    def __init__(self, store, nome): self.s, self.n = store, nome
    def stream(self, timeout=None): return [_Doc(i, d) for i, d in list(self.s.get(self.n, {}).items())]
    def count(self): return self
    def get(self, timeout=None): return [[_Cont(len(self.s.get(self.n, {})))]]
    def document(self, i): return (self.n, i)


class _Lote:
    def __init__(self, store): self.s, self.ops = store, []
    def set(self, ref, d): self.ops.append((ref, d))
    def commit(self, timeout=None):
        for (c, i), d in self.ops: self.s.setdefault(c, {})[i] = d
        self.ops = []


class _Cli:
    def __init__(self, store): self.s = store
    def collection(self, n): return _Col(self.s, n)
    def batch(self): return _Lote(self.s)


def test_copia_tudo_sem_apagar(monkeypatch):
    import banco
    import lila_migracao as M
    orig = {"lila_encomendas": {f"e{i}": {"v": i} for i in range(950)}, "lila_config": {"a": {"valor": "1"}},
            "lila_fotos": {"f1": {"b64": "x" * 10}}}
    novo = {"lila_config": {"a": {"valor": "1"}}}
    monkeypatch.setattr(banco, "db", lambda: _Cli(orig))
    monkeypatch.setattr(banco, "db_lila_novo", lambda: _Cli(novo))
    M.ESTADO.update(rodando=True, colecoes={}, erro="")
    M._rodar(False)
    assert M.ESTADO["erro"] == ""
    assert novo["lila_encomendas"] == orig["lila_encomendas"]          # tudo, mesmos ids
    assert novo["lila_fotos"] == orig["lila_fotos"]
    assert M.ESTADO["colecoes"]["lila_config"]["fase"] == "já estava completa"
    assert M.ESTADO["colecoes"]["lila_encomendas"]["fase"] == "ok"
    assert len(orig["lila_encomendas"]) == 950                          # origem intacta


def test_copia_na_troca_uma_vez(monkeypatch):
    import banco
    import lila_migracao as M
    orig = {"lila_encomendas": {"e1": {"v": 1}}, "lila_prospects": {"p1": {"nome": "Ana"}}}
    novo = {}

    class _Doc:
        def __init__(self, st, c, i): self.st, self.c, self.i = st, c, i
        def get(self, timeout=None):
            class R: pass
            r = R(); r.exists = self.i in self.st.get(self.c, {}); return r
        def set(self, d, timeout=None): self.st.setdefault(self.c, {})[self.i] = d

    class _Col2(_Col):
        def document(self, i): return _Doc(self.s, self.n, i) if self.n == "_migracao" else (self.n, i)

    class _Cli2(_Cli):
        def collection(self, n): return _Col2(self.s, n)
    monkeypatch.setattr(banco, "db", lambda: _Cli2(orig))
    monkeypatch.setattr(banco, "db_lila_novo", lambda: _Cli2(novo))
    M.migrar_na_troca()
    assert novo["lila_encomendas"] == orig["lila_encomendas"] and "lila" in novo["_migracao"], "copiou tudo e marcou"
    orig["lila_encomendas"]["e2"] = {"v": 2}
    M.migrar_na_troca()
    assert "e2" not in novo["lila_encomendas"], "depois de marcado, não copia de novo (o banco novo é o que vale)"
