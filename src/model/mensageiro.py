"""Avisos pelo Telegram: o chat pareado de cada pessoa, o código de pareamento e a conversa com o mensageiro."""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from src.model.erros import DadoInvalido

# Sem 0/O, 1/I/L: o código é digitado no Telegram.
ALFABETO_CODIGO = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
TAMANHO_CODIGO = 8
VALIDADE_CODIGO = timedelta(minutes=15)
NOTA_MINIMA_PADRAO = 70
# Limite do Telegram para uma mensagem.
MAX_TEXTO = 4096
# Mensagens guardadas por pessoa: o resto é apagado ao gravar.
MAX_MENSAGENS_POR_PESSOA = 200
# chat_id do Telegram cabe em 52 bits; o banco guarda BIGINT.
MAX_CHAT_ID = 2**63 - 1


class EstadoAviso(str, Enum):
    ENVIADO = "enviado"
    SILENCIADO = "silenciado"


class Direcao(str, Enum):
    ENTRADA = "entrada"
    SAIDA = "saida"


@dataclass(frozen=True)
class Pareamento:
    pessoa_id: int
    chat_id: int
    pareado_em: datetime
    aviso_ativo: bool = True
    nota_minima: int = NOTA_MINIMA_PADRAO


@dataclass(frozen=True)
class Mensagem:
    id: int
    pessoa_id: int
    direcao: Direcao
    texto: str
    criada_em: datetime


def novo_codigo() -> str:
    return "".join(secrets.choice(ALFABETO_CODIGO) for _ in range(TAMANHO_CODIGO))


def normalizar_codigo(codigo: str) -> str | None:
    """O código como foi gerado (maiúsculo, sem espaço nas pontas), ou None se não tem o formato."""
    if not isinstance(codigo, str):
        return None
    codigo = codigo.strip().upper()
    if len(codigo) != TAMANHO_CODIGO or any(c not in ALFABETO_CODIGO for c in codigo):
        return None
    return codigo


def hash_do_codigo(codigo: str) -> str:
    return hashlib.sha256(codigo.encode()).hexdigest()


def validar_chat_id(chat_id) -> int:
    # bool é int em Python: True não é um chat.
    if isinstance(chat_id, bool) or not isinstance(chat_id, int) or not -MAX_CHAT_ID <= chat_id <= MAX_CHAT_ID:
        raise DadoInvalido("chat_id tem que ser um inteiro do Telegram")
    return chat_id


def validar_texto(texto) -> str:
    # Sem NUL: o Postgres recusa em text, e isso viraria 500.
    if not isinstance(texto, str) or not texto.strip() or len(texto) > MAX_TEXTO or "\x00" in texto:
        raise DadoInvalido(f"texto tem que ter de 1 a {MAX_TEXTO} caracteres")
    return texto
