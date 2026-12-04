"""Despertar (DEV ↔ PQI) e painel do Sistema.   cd hub && python -m pytest tests/test_sistema.py -q"""
import datetime as dt
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sistema  # noqa: E402

B = sistema.BRT


def test_horario():
    c = {**sistema.PADRAO}
    seg = dt.datetime(2026, 12, 7, 9, 0, tzinfo=B)          # segunda 9h
    assert sistema.no_horario(c, seg)
    assert not sistema.no_horario(c, seg.replace(hour=7, minute=59))
    assert not sistema.no_horario(c, seg.replace(hour=18))
    assert not sistema.no_horario(c, dt.datetime(2026, 12, 6, 9, 0, tzinfo=B))   # domingo
    assert not sistema.no_horario({**c, "ligado": False}, seg)
    assert sistema.no_horario({**c, "inicio": "22:00", "fim": "06:00", "dias": list(range(7))}, seg.replace(hour=23))


def test_ping_publico_e_painel_fechado():
    import main
    cli = TestClient(main.app)
    r = cli.get("/ping")
    assert r.status_code == 200 and r.json()["s"] == "dev" and r.json()["cfg"]["intervalo"] == 13
    assert cli.get("/api/super/sistema").status_code in (401, 403)


def test_mascara():
    assert "{ JSON" in sistema._mascarar('{"a":1}')
    assert sistema._mascarar("novo") == "novo"
    assert "abc••••••" in sistema._mascarar("abcdefghijklmnop")
