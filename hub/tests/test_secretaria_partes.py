"""Partes: sorteio do mês com as regras — mesmo gênero, só irmãos, rodízio justo, folga e sem repetir pares."""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import secretaria_partes as P  # noqa: E402

IRMAOS = {f"h{i}": {"nome_oficial": f"Irmão {i}", "genero": "Masculino"} for i in range(10)}
IRMAS = {f"m{i}": {"nome_oficial": f"Irmã {i}", "genero": "Feminino"} for i in range(10)}
SEM = {"x0": {"nome_oficial": "Sem gênero", "genero": ""}}
MEMBROS = {**IRMAOS, **IRMAS, **SEM}
CFG = {"catalogo": [dict(x) for x in P.CATALOGO_PADRAO], "membros": {mid: {"faz": True, "nao": []} for mid in MEMBROS}}


def _todos(d):
    for r in d["reunioes"]:
        for it in r["itens"]:
            yield r, it


def test_reunioes_do_mes():
    r = P.reunioes_do_mes("2026-12", 2, 6)   # quartas e domingos de dez/2026
    assert [x["data"] for x in r if x["tipo"] == "meio"] == ["2026-12-02", "2026-12-09", "2026-12-16", "2026-12-23", "2026-12-30"]
    assert len([x for x in r if x["tipo"] == "fim"]) == 4


def test_regras_do_mes():
    d = P.gerar("2026-12", MEMBROS, CFG, 2, 6, [], semente=1)
    for r, it in _todos(d):
        t = MEMBROS.get(it["titular"])
        parte = next(p for p in P.CATALOGO_PADRAO if p["id"] == it["parte_id"])
        assert t, f"vaga sem titular: {it}"
        if parte["so_irmaos"]:
            assert P.masc(t), "parte só para irmãos"
        if parte["ajudante"]:
            a = MEMBROS[it["ajudante"]]
            assert P.masc(a) == P.masc(t) and (P.masc(a) or P.fem(a)), "dupla do mesmo gênero"
        assert it["titular"] != "x0" or not parte["ajudante"], "sem gênero não entra em dupla"
    for r in d["reunioes"]:   # ninguém duas vezes no mesmo dia
        pessoas = [x for it in r["itens"] for x in (it["titular"], it.get("ajudante")) if x]
        assert len(pessoas) == len(set(pessoas))


def test_sem_repetir_pares_e_rodizio():
    d1 = P.gerar("2026-12", MEMBROS, CFG, 2, 6, [], semente=2)
    pares = [frozenset((it["titular"], it["ajudante"])) for _, it in _todos(d1) if it.get("ajudante")]
    assert len(pares) == len(set(pares)), "nenhum par repetido no mês"
    d2 = P.gerar("2027-01", MEMBROS, CFG, 2, 6, [d1], semente=3)
    pares2 = [frozenset((it["titular"], it["ajudante"])) for _, it in _todos(d2) if it.get("ajudante")]
    assert not (set(pares) & set(pares2)), "não repete par do mês anterior"
    irmas = Counter(x for _, it in _todos(d1) if it["grupo"] == "reuniao" for x in (it["titular"], it.get("ajudante")) if x in IRMAS)
    assert max(irmas.values()) - min(irmas.values()) <= 1, f"rodízio justo entre as irmãs: {irmas}"


def test_folga_semanas_seguidas():
    poucos = {k: MEMBROS[k] for k in list(IRMAOS)[:8]}
    cfg = {"catalogo": [dict(x, ativa=x["id"] == "leitura") for x in P.CATALOGO_PADRAO], "membros": {k: {"faz": True} for k in poucos}}
    d = P.gerar("2026-12", poucos, cfg, 2, -1, [], semente=4)
    datas = {}
    for r, it in _todos(d):
        datas.setdefault(it["titular"], []).append(r["data"])
    for ds in datas.values():
        for a, b in zip(ds, ds[1:]):
            assert not P._semanas_seguidas(a, b), "folga entre semanas"


def test_so_quem_tem_selo_e_nao_faz():
    cfg = {"catalogo": CFG["catalogo"], "membros": {**{k: {"faz": True} for k in MEMBROS}, "h1": {"faz": False}, "h2": {"faz": True, "nao": ["leitura"]}}}
    d = P.gerar("2026-12", MEMBROS, cfg, 2, 6, [], semente=5)
    for _, it in _todos(d):
        assert "h1" not in (it["titular"], it.get("ajudante")), "sem o selo FAZ PARTE não entra"
        if it["parte_id"] == "leitura":
            assert it["titular"] != "h2", "respeita 'não faz'"
