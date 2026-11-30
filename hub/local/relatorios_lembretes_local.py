"""relatorios_lembretes.py — VERSÃO LOCAL: sem lembretes no celular (não há app público aqui).
Só o que o Secretário chama: o resumo (vazio) e as coleções, para a lixeira limpar o que vier da nuvem."""
import banco


def _col():
    return banco.db().collection("relatorios_lembretes")


def _col_env():
    return banco.db().collection("relatorios_lembretes_envios")


def _esquecer():
    pass


def aparelhos() -> int:
    return 0


def resumo() -> dict:
    return {"aparelhos": 0, "por_membro": {}, "ultima_rodada": {}}
