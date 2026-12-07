from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

from database import database

try:
    FUSO_LOJA = ZoneInfo("America/Cuiaba")
except ZoneInfoNotFoundError:
    FUSO_LOJA = timezone(timedelta(hours=-4), "Cuiabá")


def agora_loja():
    return datetime.now(FUSO_LOJA)


def mes_anterior(hoje):
    return (hoje.replace(day=1) - timedelta(days=1)).strftime("%m/%Y")


async def compradores(mes=None):
    """Soma as vendas registradas por ID de usuário; sem mês, usa todo o histórico."""
    filtro = "WHERE substr(data, 4, 7) = ?" if mes is not None else ""
    parametros = (mes,) if mes is not None else ()
    async with aiosqlite.connect(database.DATABASE) as db:
        cursor = await db.execute(f"""
            SELECT user_id, SUM(robux) AS quantidade,
                   SUM(CAST(ROUND(valor * 100) AS INTEGER)) AS centavos,
                   COUNT(*) AS compras
            FROM vendas
            {filtro}
            GROUP BY user_id
            ORDER BY centavos DESC, quantidade DESC, user_id ASC
            LIMIT 10
        """, parametros)
        return await cursor.fetchall()


async def compradores_do_mes(mes):
    return await compradores(mes)


async def resumo_mes(mes):
    """Todas as vendas do mês, inclusive compradores fora do Top 10."""
    async with aiosqlite.connect(database.DATABASE) as db:
        cursor = await db.execute("""
            SELECT COUNT(*), COUNT(DISTINCT user_id), COALESCE(SUM(robux), 0),
                   COALESCE(SUM(CAST(ROUND(valor * 100) AS INTEGER)), 0)
            FROM vendas WHERE substr(data, 4, 7) = ?
        """, (mes,))
        return await cursor.fetchone()


async def paineis_salvos():
    async with aiosqlite.connect(database.DATABASE) as db:
        return await (await db.execute("SELECT canal_id, mensagem_id, periodo FROM paineis_ranking")).fetchall()


async def salvar_painel(canal_id, mensagem_id, periodo="geral"):
    async with aiosqlite.connect(database.DATABASE) as db:
        await db.execute("""
            INSERT INTO paineis_ranking(canal_id, mensagem_id, periodo) VALUES (?, ?, ?)
            ON CONFLICT(canal_id) DO UPDATE SET mensagem_id=excluded.mensagem_id, periodo=excluded.periodo
        """, (canal_id, mensagem_id, periodo))
        await db.commit()


async def esquecer_painel(canal_id, mensagem_id):
    async with aiosqlite.connect(database.DATABASE) as db:
        await db.execute("DELETE FROM paineis_ranking WHERE canal_id=? AND mensagem_id=?", (canal_id, mensagem_id))
        await db.commit()
