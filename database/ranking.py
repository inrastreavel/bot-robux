from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from collections import defaultdict
import re
import aiosqlite
from database import database

try:
    FUSO_LOJA = ZoneInfo('America/Cuiaba')
except ZoneInfoNotFoundError:
    FUSO_LOJA = timezone(timedelta(hours=-4), 'Cuiabá')

FORMATO = '%d/%m/%Y %H:%M'

def agora_loja():
    return datetime.now(FUSO_LOJA)


def mes_anterior(hoje):
    return (hoje.replace(day=1) - timedelta(days=1)).strftime('%m/%Y')


def ler_avaliacao(titulo, campos):
    """Somente o embed original de compra. Nunca resolve IDs por apelido."""
    if titulo != '⭐ Nova Avaliação':
        return None
    cliente = campos.get('👤 Cliente', '').strip()
    cliente = cliente.replace("\\<", "<").replace("\\>", ">").strip("` ")
    link = re.fullmatch(r"\[.*\]\(https://discord\.com/users/(\d{15,20})\)", cliente, re.DOTALL)
    if link:
        cliente = link.group(1)
    id_match = re.fullmatch(r'(?:<@!?(\d{15,20})>|`(\d{15,20})`|(\d{15,20}))', cliente)
    quantidade = campos.get('🪙 Robux', '').strip()
    valor = campos.get('💰 Valor', '').strip()
    if not id_match or not re.fullmatch(r'\d+(?:\.\d{3})*', quantidade) or not re.fullmatch(r'R\$\s*\d+(?:\.\d{3})*,\d{2}', valor):
        return None
    usuario = int(next(v for v in id_match.groups() if v))
    robux = int(quantidade.replace('.', ''))
    centavos = int(valor.replace('R$', '').strip().replace('.', '').replace(',', ''))
    if robux <= 0 or centavos <= 0:
        return None
    return usuario, robux, centavos


async def _preparar(db):
    await db.execute('''CREATE TABLE IF NOT EXISTS ranking_avaliacoes_recuperadas (
        mensagem_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL,
        robux INTEGER NOT NULL, centavos INTEGER NOT NULL, data TEXT NOT NULL
    )''')


def _data(data):
    try:
        return datetime.strptime(data, FORMATO)
    except (TypeError, ValueError):
        return None


def reconciliar(vendas, avaliacoes):
    """Uma venda registrada pode corresponder a no máximo uma avaliação.
    Usa ID do cliente, Robux, centavos e proximidade de datas; não altera vendas.
    Retorna apenas avaliações sem correspondência. Datas legadas podem estar em UTC.
    """
    disponiveis = defaultdict(list)
    for uid, robux, cents, data in vendas:
        dt = _data(data)
        if dt is not None:
            disponiveis[(uid, robux, cents)].append(dt)
    extras = []
    for mid, uid, robux, cents, data in sorted(avaliacoes, key=lambda r: (_data(r[4]) or datetime.min, r[0])):
        dt = _data(data)
        if dt is None:
            continue
        candidatos = disponiveis[(uid, robux, cents)]
        validos = [(abs((dt - d).total_seconds()), i) for i, d in enumerate(candidatos)
                   if -timedelta(hours=6) <= dt - d <= timedelta(hours=48)]
        if validos:
            candidatos.pop(min(validos)[1])
        else:
            extras.append((mid, uid, robux, cents, data))
    return extras


async def _historico(candidatos=(), salvar=False):
    async with aiosqlite.connect(database.DATABASE, timeout=20) as db:
        await _preparar(db)
        await db.commit()
        if salvar:
            await db.execute('BEGIN IMMEDIATE')
            await db.executemany('INSERT OR IGNORE INTO ranking_avaliacoes_recuperadas VALUES (?, ?, ?, ?, ?)', candidatos)
        else:
            await db.execute('BEGIN')
        vendas = await (await db.execute('''SELECT user_id, robux, CAST(ROUND(valor * 100) AS INTEGER), data
            FROM vendas WHERE user_id IS NOT NULL AND robux IS NOT NULL AND valor IS NOT NULL''')).fetchall()
        salvas = await (await db.execute('SELECT mensagem_id, user_id, robux, centavos, data FROM ranking_avaliacoes_recuperadas')).fetchall()
        if salvar:
            await db.commit()
        existentes = {r[0]: r for r in salvas}
        if not salvar:
            for r in candidatos:
                existentes.setdefault(r[0], r)
        extras = reconciliar(vendas, list(existentes.values()))
        return vendas, extras


async def importar_avaliacoes(candidatos, aplicar=False):
    _, extras = await _historico(candidatos, salvar=aplicar)
    ids = {r[0] for r in candidatos}
    recuperadas = [r for r in extras if r[0] in ids]
    return len(recuperadas), sum(r[2] for r in recuperadas), sum(r[3] for r in recuperadas)


async def _totais(mes=None):
    vendas, extras = await _historico()
    totais = defaultdict(lambda: [0, 0, 0])
    for uid, robux, cents, data in vendas + [r[1:] for r in extras]:
        if mes is not None and (not data or data[3:10] != mes):
            continue
        t = totais[uid]
        t[0] += robux
        t[1] += cents
        t[2] += 1
    return totais


async def compradores(mes=None):
    totais = await _totais(mes)
    return sorted(((uid, *t) for uid, t in totais.items()), key=lambda r: (-r[2], -r[1], r[0]))[:10]


async def compradores_do_mes(mes):
    return await compradores(mes)


async def resumo_mes(mes):
    totais = await _totais(mes)
    return sum(t[2] for t in totais.values()), len(totais), sum(t[0] for t in totais.values()), sum(t[1] for t in totais.values())


async def paineis_salvos():
    async with aiosqlite.connect(database.DATABASE) as db:
        return await (await db.execute('SELECT canal_id, mensagem_id, periodo FROM paineis_ranking')).fetchall()


async def salvar_painel(canal_id, mensagem_id, periodo='geral'):
    async with aiosqlite.connect(database.DATABASE) as db:
        await db.execute('''INSERT INTO paineis_ranking(canal_id, mensagem_id, periodo) VALUES (?, ?, ?)
            ON CONFLICT(canal_id) DO UPDATE SET mensagem_id=excluded.mensagem_id, periodo=excluded.periodo''', (canal_id, mensagem_id, periodo))
        await db.commit()


async def esquecer_painel(canal_id, mensagem_id):
    async with aiosqlite.connect(database.DATABASE) as db:
        await db.execute('DELETE FROM paineis_ranking WHERE canal_id=? AND mensagem_id=?', (canal_id, mensagem_id))
        await db.commit()
