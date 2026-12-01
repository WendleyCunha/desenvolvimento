"""Selo APP no card do membro: ⤓ instalou (envio pelo app) · ✈ envia pelo link."""
import secretaria


class _Base:
    def __init__(self, linhas, rels):
        self._l, self.rels = linhas, rels

    def linhas(self):
        return self._l


def test_uso_app(monkeypatch):
    linhas = [
        {"id": "a1", "membro_id": "Ana", "origem": "app-relatorios", "data": "2026-12-02T10:00:00"},
        {"id": "a2", "membro_id": "Ana", "origem": "app-relatorios", "data": "2026-11-02T10:00:00"},
        {"id": "b1", "membro_id": "Bia", "origem": "app-relatorios", "data": "2026-11-05T10:00:00"},
        {"id": "c1", "membro_id": "Caio", "origem": "formulario", "data": "2026-11-05T10:00:00"},   # Streamlit antigo: fora
        {"id": "d1", "membro_id": None, "origem": "app-relatorios", "data": "2026-11-05T10:00:00"},  # sem ficha: fora
    ]
    rels = {"a1": {"via": "app"}, "a2": {"via": "link"}, "b1": {}, "c1": {}, "d1": {"via": "app"}}
    monkeypatch.setattr(secretaria, "BASE", _Base(linhas, rels))
    u = secretaria.uso_app()
    assert u["Ana"] == {"app": "2026-12-02T10:00:00", "link": "2026-11-02T10:00:00"}
    assert u["Bia"] == {"link": "2026-11-05T10:00:00", "antigo": True}   # antes da marcação → link
    assert "Caio" not in u and None not in u
