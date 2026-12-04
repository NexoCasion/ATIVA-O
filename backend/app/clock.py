"""Relógio central do sistema.

Toda regra que depende de "hoje" ou "agora" (agenda, cascata, puxar, devolver)
lê daqui, para que os testes possam fixar a data.
"""
from __future__ import annotations

from datetime import date, datetime


def now() -> datetime:
    return datetime.now()


def today() -> date:
    return now().date()
