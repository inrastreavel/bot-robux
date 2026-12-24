"""Dados persistentes da loja. Todas as tabelas usam o SQLite do backup normal."""
import time
from datetime import timedelta
import aiosqlite
from database import database
from database.ranking import FUSO_LOJA, agora_loja


async def preparar(db):
    await db.execute("""CREATE TABLE IF NOT EXISTS pix_plus (
        guild_id INTEGER NOT NULL, staff_id INTEGER NOT NULL, nome TEXT NOT NULL,
        chave TEXT NOT NULL, PRIMARY KEY(guild_id, staff_id))""")
    await db.execute("""CREATE TABLE IF NOT EXISTS pedidos_plus (
        canal_id INTEGER PRIMARY KEY, mensagem_id INTEGER, reservado REAL,
        nome TEXT, chave TEXT)""")
    await db.execute("""CREATE TRIGGER IF NOT EXISTS limpar_pedido_plus AFTER DELETE ON tickets
        BEGIN DELETE FROM pedidos_plus WHERE canal_id = OLD.canal_id; END""")
    await db.execute("""CREATE TABLE IF NOT EXISTS resgates_cupom (
        resgate_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
        discord_id INTEGER NOT NULL, instante REAL NOT NULL)""")
    await db.execute("""CREATE INDEX IF NOT EXISTS resgates_por_usuario
        ON resgates_cupom(guild_id,discord_id,instante)""")
    await db.execute("""CREATE TABLE IF NOT EXISTS membros_roblox (
        guild_id INTEGER NOT NULL, discord_id INTEGER NOT NULL, roblox_id INTEGER NOT NULL,
        nick TEXT NOT NULL, campany REAL, kage REAL, proxima REAL, estado TEXT NOT NULL,
        PRIMARY KEY(guild_id,discord_id), UNIQUE(guild_id,roblox_id))""")
    await db.execute("""CREATE INDEX IF NOT EXISTS membros_prazo ON membros_roblox(guild_id,proxima)""")


async def salvar_pix(guild, staff, nome, chave):
    async with aiosqlite.connect(database.DATABASE) as db:
        if chave:
            await db.execute("""INSERT INTO pix_plus VALUES(?,?,?,?)
                ON CONFLICT(guild_id,staff_id) DO UPDATE SET nome=excluded.nome,chave=excluded.chave""",
                (guild, staff, nome, chave))
        else:
            await db.execute("DELETE FROM pix_plus WHERE guild_id=? AND staff_id=?", (guild, staff))
        await db.commit()


async def obter_pix(guild, staff):
    async with aiosqlite.connect(database.DATABASE) as db:
        return await (await db.execute("SELECT nome,chave FROM pix_plus WHERE guild_id=? AND staff_id=?",
                                       (guild, staff))).fetchone()


async def reservar_plus(guild, canal, staff):
    """Um único vencedor. Repetições após falha mantêm o mesmo destinatário."""
    async with aiosqlite.connect(database.DATABASE) as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await (await db.execute("""SELECT t.staff_id,p.canal_id,p.mensagem_id,p.reservado,p.nome,p.chave
            FROM tickets t LEFT JOIN pedidos_plus p ON p.canal_id=t.canal_id
            WHERE t.canal_id=? AND t.metodo_compra='Plus' AND t.fechar_em IS NULL
            AND lower(t.status) IN ('aguardando','em atendimento')""", (canal,))).fetchone()
        if not row:
            return "indisponivel", None
        dono, pedido, enviado, reserva, nome, chave = row
        if enviado or (dono and dono != staff) or (reserva and reserva > time.time()-90):
            return "ocupado", None
        if pedido:
            if not chave:
                pix = await (await db.execute("SELECT nome,chave FROM pix_plus WHERE guild_id=? AND staff_id=?",
                                              (guild, staff))).fetchone()
                if not pix:
                    return "sem_pix", None
                nome, chave = pix
            await db.execute("UPDATE pedidos_plus SET reservado=?,nome=?,chave=? WHERE canal_id=?",
                             (time.time(),nome,chave,canal))
        await db.execute("UPDATE tickets SET staff_id=?,status='Em Atendimento' WHERE canal_id=?", (staff,canal))
        await db.commit()
        # Os pedidos antigos já receberam o PIX geral quando foram abertos.
        return ("enviar", (nome, chave)) if pedido else ("legado", None)


async def concluir_envio(canal, mensagem_id):
    async with aiosqlite.connect(database.DATABASE) as db:
        if mensagem_id:
            await db.execute("UPDATE pedidos_plus SET mensagem_id=?,nome=NULL,chave=NULL,reservado=NULL WHERE canal_id=?",
                             (mensagem_id, canal))
        else:
            await db.execute("UPDATE pedidos_plus SET reservado=NULL WHERE canal_id=?", (canal,))
        await db.commit()


async def registrar_resgate(guild, usuario, resgate_id, agora=None):
    """Reservado para confirmação de cupom. Um clique no painel não é resgate."""
    async with aiosqlite.connect(database.DATABASE) as db:
        cur = await db.execute("INSERT OR IGNORE INTO resgates_cupom VALUES(?,?,?,?)",
                               (resgate_id, guild, usuario, (agora or agora_loja()).timestamp()))
        await db.commit()
        return cur.rowcount == 1


async def contar_resgates(guild, usuario, agora=None):
    agora = (agora or agora_loja()).astimezone(FUSO_LOJA)
    dia = agora.replace(hour=0, minute=0, second=0, microsecond=0)
    semana = (dia - timedelta(days=dia.weekday())).timestamp()
    mes = dia.replace(day=1).timestamp()
    async with aiosqlite.connect(database.DATABASE) as db:
        return await (await db.execute("""SELECT count(CASE WHEN instante>=? THEN 1 END),
                count(CASE WHEN instante>=? THEN 1 END) FROM resgates_cupom
                WHERE guild_id=? AND discord_id=? AND instante BETWEEN ? AND ?""",
                (semana, mes, guild, usuario, min(semana,mes), agora.timestamp()))).fetchone()


async def vinculo(guild, usuario):
    async with aiosqlite.connect(database.DATABASE) as db:
        db.row_factory = aiosqlite.Row
        return await (await db.execute("SELECT * FROM membros_roblox WHERE guild_id=? AND discord_id=?",
                                       (guild, usuario))).fetchone()


async def salvar_vinculo(guild, usuario, roblox_id, nick, campany, kage, proxima, estado):
    async with aiosqlite.connect(database.DATABASE) as db:
        await db.execute("""INSERT INTO membros_roblox VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(guild_id,discord_id) DO UPDATE SET roblox_id=excluded.roblox_id,
            nick=excluded.nick, campany=excluded.campany, kage=excluded.kage,
            proxima=excluded.proxima, estado=excluded.estado""",
            (guild, usuario, roblox_id, nick, campany, kage, proxima, estado))
        await db.commit()


async def agendar(guild, usuario, instante, estado=None):
    async with aiosqlite.connect(database.DATABASE) as db:
        await db.execute("""UPDATE membros_roblox SET proxima=?,estado=coalesce(?,estado)
            WHERE guild_id=? AND discord_id=?""", (instante, estado, guild, usuario))
        await db.commit()


async def vencidos(guild, agora):
    async with aiosqlite.connect(database.DATABASE) as db:
        return [r[0] for r in await (await db.execute("""SELECT discord_id FROM membros_roblox
            WHERE guild_id=? AND proxima<=? ORDER BY proxima LIMIT 40""", (guild, agora))).fetchall()]


async def pix_enviado(canal):
    async with aiosqlite.connect(database.DATABASE) as db:
        row = await (await db.execute("SELECT mensagem_id FROM pedidos_plus WHERE canal_id=?", (canal,))).fetchone()
        return bool(row and row[0])
