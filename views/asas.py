import io
from weakref import WeakValueDictionary
from types import SimpleNamespace
import sqlite3, re, discord, logging
from contextlib import contextmanager
from database.database import DATABASE
from database.configuracoes import obter_configuracoes
from utils.permissions import is_staff
from utils.ticket_support import (
    montar_overwrites_ticket,
    montar_mencoes_abertura,
    enviar_pix_automatico,
    eh_anexo_comprovante,
)

PATH = DATABASE
log = logging.getLogger(__name__)


@contextmanager
def db():
    c = sqlite3.connect(PATH)
    c.row_factory = sqlite3.Row
    try:
        with c:
            yield c
    finally:
        c.close()


def init():
    with db() as c:
        c.executescript("""
 CREATE TABLE IF NOT EXISTS mush_carrinho(g INTEGER,u INTEGER,asa INTEGER,q INTEGER NOT NULL,PRIMARY KEY(g,u,asa));
 CREATE TABLE IF NOT EXISTS mush_linhas(canal INTEGER,asa INTEGER,nome TEXT,preco INTEGER,q INTEGER,PRIMARY KEY(canal,asa));
 CREATE TABLE IF NOT EXISTS mush_fotos_pedido(canal INTEGER,asa INTEGER,url TEXT,dados BLOB,PRIMARY KEY(canal,asa));
 CREATE TABLE IF NOT EXISTS mush_servidores(g INTEGER PRIMARY KEY, url TEXT NOT NULL);
 CREATE TABLE IF NOT EXISTS mush_liberacoes(canal INTEGER PRIMARY KEY, comprovante INTEGER NOT NULL, envio INTEGER, moderador INTEGER);
 CREATE TABLE IF NOT EXISTS mush_fotos(asa INTEGER PRIMARY KEY, dados BLOB NOT NULL);
 CREATE TABLE IF NOT EXISTS mush_banner(g INTEGER PRIMARY KEY, ext TEXT, dados BLOB);
 CREATE TABLE IF NOT EXISTS loja(g INTEGER PRIMARY KEY,catalogo INTEGER DEFAULT 1,pedidos INTEGER DEFAULT 1,titulo TEXT DEFAULT '🪽 Asas Mush',texto TEXT DEFAULT 'Confira os preços e escolha sua asa no catálogo.',banner TEXT DEFAULT '',categoria INTEGER DEFAULT 0,cargos TEXT DEFAULT '');
 CREATE TABLE IF NOT EXISTS asas(id INTEGER PRIMARY KEY AUTOINCREMENT,g INTEGER,nome TEXT,preco INTEGER,foto TEXT,q INTEGER CHECK(q>=0),emoji TEXT,ativa INTEGER DEFAULT 1,rev INTEGER DEFAULT 0);
 CREATE TABLE IF NOT EXISTS reservas(canal INTEGER PRIMARY KEY,g INTEGER,cliente INTEGER,asa INTEGER,estado TEXT DEFAULT 'aberto');
 CREATE UNIQUE INDEX IF NOT EXISTS uma_reserva ON reservas(g,cliente) WHERE estado='aberto';
 CREATE TABLE IF NOT EXISTS paineis(g INTEGER,canal INTEGER,msg INTEGER PRIMARY KEY);
 """)
        colunas = {row[1] for row in c.execute("PRAGMA table_info(reservas)")}
        for coluna, tipo in (("nome_compra", "TEXT"), ("foto_compra", "TEXT"),
                             ("preco_compra", "INTEGER"), ("abertura_ok", "INTEGER DEFAULT 0 NOT NULL")):
            if coluna not in colunas:
                c.execute(f"ALTER TABLE reservas ADD COLUMN {coluna} {tipo}")
        if "tipo" not in {x[1] for x in c.execute("PRAGMA table_info(asas)")}:
            c.execute("ALTER TABLE asas ADD COLUMN tipo TEXT NOT NULL DEFAULT 'asa'")
        c.execute("CREATE INDEX IF NOT EXISTS produtos_mush ON asas(g,tipo,ativa)")


def loja(g):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO loja(g) VALUES(?)", (g,))
        return c.execute("SELECT * FROM loja WHERE g=?", (g,)).fetchone()


def item(g, k):
    with db() as c:
        return c.execute("SELECT * FROM asas WHERE g=? AND id=?", (g, k)).fetchone()


def reservar(g, u, ch, a, *, registrar=False):
    with db() as c:
        cur = c.execute(
            """UPDATE asas SET q=q-1,rev=rev+1 WHERE g=? AND id=? AND q>0 AND ativa AND preco=? AND nome=? AND foto=?
  AND EXISTS(SELECT 1 FROM loja WHERE g=? AND catalogo AND pedidos)
  AND NOT EXISTS(SELECT 1 FROM reservas WHERE g=? AND cliente=? AND estado='aberto')""",
            (g, a["id"], a["preco"], a["nome"], a["foto"], g, g, u),
        )
        if not cur.rowcount:
            return False
        c.execute(
            """INSERT INTO reservas(canal,g,cliente,asa,nome_compra,preco_compra,foto_compra)
               VALUES(?,?,?,?,?,?,?)""",
            (ch, g, u, a["id"], a["nome"], a["preco"], a["foto"]),
        )
        if registrar:
            # Ticket e reserva são gravados juntos, mesmo se o processo for reiniciado.
            c.execute("""INSERT INTO tickets(canal_id,user_id,categoria,robux,valor,vip,desconto,
                desconto_aplicado,status,criado_em,metodo_compra,robux_gamepass,vip_use_counted)
                VALUES(?,?,?,0,?,0,0,0,'Aguardando',datetime('now','localtime'),'Mush',0,0)""",
                (ch, u, "Itens do Mush" if a["tipo"] == "item" else "Asas Mush", a["preco"]/100))
        return True


def linhas_carrinho(g,u):
    with db() as c:
        c.execute("UPDATE mush_carrinho SET q=1 WHERE g=? AND u=? AND q>1",(g,u))
        return [dict(r) for r in c.execute("SELECT a.*, m.q AS quantidade FROM mush_carrinho m JOIN asas a ON a.id=m.asa AND a.g=m.g WHERE m.g=? AND m.u=? ORDER BY a.id", (g,u))]


def mudar_carrinho(g,u,k,delta):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        a=c.execute("SELECT * FROM asas WHERE g=? AND id=?",(g,k)).fetchone()
        r=c.execute("SELECT q FROM mush_carrinho WHERE g=? AND u=? AND asa=?",(g,u,k)).fetchone()
        q=1 if delta>0 else 0
        if q<=0:
            c.execute("DELETE FROM mush_carrinho WHERE g=? AND u=? AND asa=?",(g,u,k))
        else:
            if delta>0 and (not a or not a['ativa'] or q>a['q']):
                return False
            if not r and c.execute("SELECT count(*) FROM mush_carrinho WHERE g=? AND u=?",(g,u)).fetchone()[0]>=20:
                return False
            c.execute("INSERT INTO mush_carrinho VALUES(?,?,?,?) ON CONFLICT(g,u,asa) DO UPDATE SET q=excluded.q",(g,u,k,q))
        return True


def total_carrinho(rows):
    return sum(a['preco']*a['quantidade'] for a in rows)


def resumo_carrinho(rows):
    return "\n".join(f"{a['quantidade']}x {nome_produto(a)[:60]} — {preco(a)} un. — {preco({'preco':a['preco']*a['quantidade']})}" for a in rows)


def reservar_carrinho(g,u,ch,rows):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if not rows or c.execute("SELECT 1 FROM reservas WHERE g=? AND cliente=? AND estado='aberto'",(g,u)).fetchone():
            return False
        if not c.execute("SELECT 1 FROM loja WHERE g=? AND catalogo AND pedidos",(g,)).fetchone():
            return False
        for a in rows:
            atual=c.execute("SELECT * FROM asas WHERE g=? AND id=? AND ativa",(g,a['id'])).fetchone()
            q=a['quantidade']
            if not atual or q!=1 or atual['q']<q or versao_oferta(atual)!=versao_oferta(a):
                return False
        total=total_carrinho(rows)
        for a in rows:
            c.execute("UPDATE asas SET q=q-?,rev=rev+1 WHERE id=?",(a['quantidade'],a['id']))
            c.execute("INSERT INTO mush_linhas VALUES(?,?,?,?,?)",(ch,a['id'],a['nome'],a['preco'],a['quantidade']))
            imagem=c.execute("SELECT dados FROM mush_fotos WHERE asa=?",(a['id'],)).fetchone()
            c.execute("INSERT INTO mush_fotos_pedido VALUES(?,?,?,?)",(ch,a['id'],a['foto'] or '',imagem[0] if imagem else None))
        c.execute("INSERT INTO reservas(canal,g,cliente,asa,nome_compra,preco_compra,foto_compra) VALUES(?,?,?,?,?,?,?)",(ch,g,u,rows[0]['id'],'Carrinho Mush',total,''))
        c.execute("""INSERT INTO tickets(canal_id,user_id,categoria,robux,valor,vip,desconto,desconto_aplicado,status,criado_em,metodo_compra,robux_gamepass,vip_use_counted) VALUES(?,?,?,0,?,0,0,0,'Aguardando',datetime('now','localtime'),'Mush',0,0)""",(ch,u,'Carrinho Mush',total/100))
        c.execute("DELETE FROM mush_carrinho WHERE g=? AND u=?",(g,u))
        return True


def linhas_pedido(ch):
    with db() as c:
        return [dict(r) for r in c.execute("SELECT nome,preco,q AS quantidade FROM mush_linhas WHERE canal=? ORDER BY asa",(ch,))]


def encerrar(ch, cancelar, *, staff_id=None):
    with db() as c:
        if not c.execute(
            "UPDATE reservas SET estado=? WHERE canal=? AND estado='aberto'",
            ("cancelado" if cancelar else "entregue", ch),
        ).rowcount:
            return False
        if cancelar and c.execute("SELECT 1 FROM mush_linhas WHERE canal=?",(ch,)).fetchone():
            for r in c.execute("SELECT asa,q FROM mush_linhas WHERE canal=?",(ch,)).fetchall():
                c.execute("UPDATE asas SET q=q+?,rev=rev+1 WHERE id=?",(r['q'],r['asa']))
        elif cancelar:
            c.execute(
                "UPDATE asas SET q=q+1,rev=rev+1 WHERE id=(SELECT asa FROM reservas WHERE canal=?)",
                (ch,),
            )
        if staff_id is not None:
            # A reserva, o estoque e a fila de fechamento são uma só transação.
            agendado = c.execute(
                """UPDATE tickets SET fechado_por=?, status='Fechado',
                   fechar_em=CAST(strftime('%s','now') AS INTEGER)
                   WHERE canal_id=? AND metodo_compra='Mush'
                   AND user_id=(SELECT cliente FROM reservas WHERE canal=?)""",
                (staff_id, ch, ch),
            ).rowcount
            if agendado != 1:
                raise sqlite3.IntegrityError("Ticket Mush não localizado para a reserva")
        return True


def preco(a):
    return f"R$ {a['preco']//100},{a['preco']%100:02d}"


def estoque(a):
    return f"{a['q']} em estoque" if a["q"] else "Esgotado"


def card(a, text):
    return discord.Embed(
        title=a["nome"],
        description=f"**{preco(a)}** · 1 unidade\n{text}",
        color=0xBA85EB,
    ).set_image(url=a["foto"])


def foto(a, envio=False):
    if not a["foto"].startswith("attachment://"):
        return {} if envio else {"attachments": []}
    with db() as c:
        row = c.execute("SELECT dados FROM mush_fotos WHERE asa=?", (a["id"],)).fetchone()
    if not row:
        return {}
    f = discord.File(io.BytesIO(row[0]), filename=a["foto"].split("/")[-1])
    return {"file": f} if envio else {"attachments": [f]}


def aviso(i, t):
    if i.response.is_done():
        return i.followup.send(t, ephemeral=True)
    return i.response.send_message(t, ephemeral=True)


def botao(v, label, cb, style=2, disabled=False):
    b = discord.ui.Button(
        label=label, style=discord.ButtonStyle(style), disabled=disabled
    )
    b.callback = cb
    v.add_item(b)


import asyncio
import time

_icones = {}
_cargas = {}
_proxima = {}
_carregados = set()
_trava = asyncio.Lock()


from pathlib import Path
from functools import lru_cache
import unicodedata

# Compara só o desenho do cartaz, sem depender do nome ou preço cadastrado.
_REFERENCIAS = {'Asa_Estrela.png': '0505014743185450205652213b391747441b514e1b0606020907056761316e6140a0975b493f233e3520201b13000000251720d7cb5aebe294fff279f5e737b8a9664739400e05104a2a47d3c68cfcf9b4fff172fff168fdea7ce3c64a41204150225deac34fffe952fee85ffee34cfee122a273432d01622f0f42d7b36bfed318ffdc32fffc8afaf56aab6ea92b044d130223994f99efbb1bdbb72efbf663fffa539f579212002705000a2f094147223a3d154a7656438e733c340b4205000b',
'Asa_Urso.png': '111002100e01190a11b8465fbf4653340f120c0b010f0e01010002000000615468b8a4c1be94a636191f00000001000309000f060307ae9db6b5b1c8cbafbe86676e0302040b001019002d36273fc58cb3a9759dd07f96fbe4ec8d83921f003423003c4c256dc2648eb33e5ec68aa3f8eaf7ceabd22e054910001d7c44a7cd95b0902a48d5bdccd7c9d7be94c91706240e001b564070785f7c463952b8b3c386798c5c3f6e0b001808010e13002616003142232249291f1c003011002307000c',
'Asa_Trono.png': '0b0b0212100203000547445c74768f1310180e0d000d0c0200000400000232274cacb9e1bacdf2696d950a071400000203000a25183799a5cdacc1eaaec0e6aecaf22c27450200070d001c38315e8499d097a3cfa2b1d98d93ca2c184415002c2c09534a37769babd9889dce97a9d4b0bae4604e9c3a006a3c256aa9bcef99add3a4bbe3a1b5da9ba8cbabb7f64e207c2a1b488b89c47871b17771b67571b26b609f6c6bb438245a0800101a003421004054233a57253c2700491b0033070010',
'Asa_Globo_de_Neve.png': '120f05231d04110d0c150f21120d1f08040c131004110f050200090b06162e27411f1a371d173322183606010f020009080012241b321c172e100c240d0a202116381b0d280900141a0033211334302d444a485b454258463d58200d311d00372b004d300557948daebfb1ead6aed0c199993107563201591d00336204a1c5905be59e33ea8e22d67e3065069e2800440900124e0381804a55a86a20a65d1b833c455705870f001d05000b12002111002f3718253b1b2611003012002306000d',
'Asa_Boneco_de_Neve.png': '0c0c010f0e010000001211125f494d3d261b0d09010f0b01000000000001000001312a34745c5b5536250101030000000500060000020e051382586f8f6b5f5e45410b040e05000717032126121d5f4451d591a7e4887a81584e0f03171b012a5f344f662d41645568d2d0e9f4d8ce8461557c4d553b0f3e1c06253b005d615b74cbc4e5fedbcb876b66732a563d1e150000013800553626539083a79a766549213747036505020100000011001717002542270e3f260815002512001b000000',
'Asa_Lobo.png': '09080125221d49454b3633390605070000010a09020a0901000000191417977d97d4d0ec2b27300000000000030000020400070c0a0f8286bbc2bae9837895000000000003050009140126020008717397c8c6ecd2cce6928a9b82798d19042b2a014d190030625f8f8f8bc3ccc1ddd0c6e5886d9e2501482801454600817465955b556ca59cbf8373aa9867bc2501431500247209bb9475b8675b77695e78685091976cc2200b320800114a227272638789829b40334d311b4c4b376213091b',
'Asa_Helicoptero.png': '0d0c011c18090906080000005631376a42450708000c0c0000000138222b6638435c35378b522e652f3040272d150d13060009000000261f2c7496ad8b7980995a4f84674a190e1912002206030e908387abb5fb9882bee2473f83383108001c2201453f2c458e8631e2617ed0657e933d2f3c192b1b003b2a0740a447885b2e35a8494c88513f724f514c0f731e003d0e0019410375190035411f2a4e28321f03373b00770f011a06000a1200230e00266a490f6e4c0d0d0022120022050008',
'Asa_Alce.png': '1211021a17020606031a1e211e20234f59622122170f0e010000020000010e1012aaa4a36f6a6d343941040509000002040006000001161415d0baa927221f00000002000403000510001d06030c83746effe7d0544f4e03030708000e10011b240045402a48625552dac1b3eed6bd52454a14002a2c014c2800465f3b831d14215a4a487457495842493a006834015718012852008c280a3f4743532c2535553e5f5400901d01310b00133e016a2701472d1b152e1e13260b3f36015f0b0013'}
_PASTA = Path(__file__).with_name("asas_png")


def desenho(im):
    from PIL import Image
    if abs(im.width / im.height - 2/3) < 0.02:
        w, h = im.size
        area = (round(w*180/1024), round(h*300/1536),
                round(w*840/1024), round(h*940/1536))
        amostra = im.crop(area).convert("RGB").resize((8, 8)).tobytes()
        erro, nome = min((sum(abs(a-b) for a,b in zip(amostra, bytes.fromhex(ref))) / len(amostra), nome)
                         for nome,ref in _REFERENCIAS.items())
        if erro < 9 and (_PASTA / nome).is_file():
            with Image.open(_PASTA / nome) as png:
                return png.convert("RGBA")
    return im


def reduzir(dados, lado=128):
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(dados)) as im:
        if im.width * im.height > 20000000:
            raise ValueError("Imagem grande demais para a miniatura")
        img = desenho(ImageOps.exif_transpose(im).convert("RGBA"))
        alpha = img.getchannel("A")
        box = alpha.point(lambda x: 255 if x >= 40 else 0).getbbox() or alpha.getbbox()
        if not box:
            raise ValueError("Imagem transparente")
        img = img.crop(box)
        img = ImageOps.contain(img, (lado, lado), Image.Resampling.LANCZOS)
        base = Image.new("RGBA", (128, 128))
        base.alpha_composite(img, ((128-img.width)//2, (128-img.height)//2))
        out = io.BytesIO()
        base.save(out, "PNG")
        return out.getvalue()


def nome_icone(a):
    m = re.fullmatch(r"attachment://asa_([0-9]+)[.][a-z]+", a["foto"] or "")
    return "mushfoto_v3_" + m[1] if m else None


def nome_anterior(a):
    return (nome_icone(a) or "").replace("mushfoto_v3_", "mushfoto_")


async def preparar_icones(client, g):
    async with _trava:
        try:
            with db() as c:
                rows = c.execute("SELECT id,foto FROM asas WHERE g=? AND foto LIKE 'attachment://%'", (g,)).fetchall()
            if not rows:
                return
            if client.application_id not in _carregados:
                for em in await client.fetch_application_emojis():
                    if em.name.startswith("mushfoto_"):
                        _icones[em.name] = em
                _carregados.add(client.application_id)
            for a in rows:
                name = nome_icone(a)
                if not name or name in _icones or time.monotonic() < _proxima.get(name, 0):
                    continue
                try:
                    with db() as c:
                        row = c.execute("SELECT dados FROM mush_fotos JOIN asas ON asas.id=asa WHERE asa=? AND foto=?", (a["id"], a["foto"])).fetchone()
                    if not row:
                        continue
                    png = await asyncio.to_thread(reduzir, row[0])
                    _icones[name] = await client.create_application_emoji(name=name, image=png)
                    _proxima.pop(name, None)
                except Exception:
                    _proxima[name] = time.monotonic() + 300
                    log.exception("Falha na miniatura da asa %s", a["id"])
        except Exception:
            _proxima[g] = time.monotonic() + 120
            log.exception("Falha ao carregar miniaturas")


async def sincronizar(client, g):
    if _proxima.get(g, 0) > time.monotonic():
        return
    task = _cargas.get(g)
    if task is None or task.done():
        task = _cargas[g] = asyncio.create_task(preparar_icones(client, g))
    await asyncio.wait([task], timeout=6)


async def descartar(a):
    name = nome_icone(a)
    if not name:
        return
    async with _trava:
        for name in (name, name.replace("v3_", "v2_"), nome_anterior(a)):
            em = _icones.pop(name, None)
            if em:
                try:
                    await em.delete()
                except discord.HTTPException:
                    log.warning("Miniatura antiga mantida no Discord: %s", name)


async def abrir_lista(i, editar=False, tipo="asa"):
    await i.response.defer(ephemeral=True, thinking=True)
    if editar:
        await sincronizar(i.client, i.guild_id)
        await i.followup.send(**lista_admin(i.guild_id, tipo=tipo), ephemeral=True)
    else:
        await ampliado(i, i.guild_id, inicial=True, tipo=tipo)


class Painel(discord.ui.View):
    def __init__(self, on=True):
        super().__init__(timeout=None)
        self.abrir.disabled = self.itens.disabled = not on

    @discord.ui.button(label="Catálogo / Comprar", emoji="🛒", custom_id="mush:abrir")
    async def abrir(self, i, b):
        if not loja(i.guild_id)["catalogo"]:
            return await aviso(i, "Catálogo desativado.")
        await abrir_lista(i)


    @discord.ui.button(label="Itens do Mush", emoji="📦", custom_id="mush:itens")
    async def itens(self, i, b):
        await abrir_lista(i, tipo="item")

    @discord.ui.button(label="Carrinho", emoji="🛒", custom_id="mush:carrinho")
    async def carrinho(self,i,b):
        await i.response.defer(ephemeral=True,thinking=True)
        await mostrar_carrinho(i)


async def atualizar_botoes(bot):
    with db() as c:
        paineis = c.execute("SELECT * FROM paineis").fetchall()
    for painel in paineis:
        try:
            canal = bot.get_channel(painel["canal"]) or await bot.fetch_channel(painel["canal"])
            msg = await canal.fetch_message(painel["msg"])
            if msg.author.id != bot.user.id or canal.guild.id != painel["g"]:
                continue
            ids = {getattr(x, "custom_id", None) for row in msg.components for x in getattr(row, "children", [])}
            if "mush:abrir" in ids and "mush:carrinho" not in ids:
                await msg.edit(view=Painel(loja(painel["g"])["catalogo"]))
        except discord.NotFound as exc:
            if exc.code == 10008:
                with db() as c:
                    c.execute("DELETE FROM paineis WHERE g=? AND canal=? AND msg=?",
                              (painel["g"], painel["canal"], painel["msg"]))
                log.info("Painel Mush removido do índice por mensagem inexistente: %s", painel["msg"])
            else:
                log.warning("Painel Mush %s indisponível, código %s", painel["msg"], exc.code)
        except Exception:
            log.exception("Falha ao atualizar botões Mush em %s", painel["msg"])


def vitrine(g, editar=False):
    s = loja(g)
    e = discord.Embed(title=s["titulo"], description=s["texto"], color=0xBA85EB)
    with db() as c:
        row = c.execute("SELECT ext,dados FROM mush_banner WHERE g=?", (g,)).fetchone()
    extra = {"attachments": []} if editar else {}
    if row:
        nome = "banner_asas." + row["ext"]
        arquivo = discord.File(io.BytesIO(row["dados"]), filename=nome)
        extra = {"attachments": [arquivo]} if editar else {"file": arquivo}
        e.set_image(url="attachment://" + nome)
    elif s["banner"]:
        e.set_image(url=s["banner"])
    if not s["pedidos"]:
        e.set_footer(text="Pedidos pausados")
    return dict(embed=e, view=Painel(s["catalogo"]), **extra)


async def publicar(i):
    m = await i.channel.send(**vitrine(i.guild_id))
    with db() as c:
        c.execute("INSERT INTO paineis VALUES(?,?,?)", (i.guild_id, i.channel_id, m.id))
    from cogs.configbot import somente_admin
    if not somente_admin(i):
        return await i.followup.send("Painel de asas publicado.", ephemeral=True)
    menu = discord.ui.View(timeout=600)

    async def anexar(j):
        if not somente_admin(j):
            return await aviso(j, "Apenas administradores podem alterar o banner.")
        await j.response.send_modal(EnviarBanner())

    botao(menu, "Enviar imagem do painel", anexar, 1)
    await i.followup.send(
        f"[Painel publicado]({m.jump_url}). Envie uma imagem para os painéis de Asas Mush deste servidor.",
        view=menu, ephemeral=True,
    )


async def atualizar(i, mostrar=False):
    if not i.response.is_done():
        await i.response.defer(ephemeral=True, thinking=True)
    g = i.guild_id
    with db() as c:
        rows = c.execute("SELECT * FROM paineis WHERE g=?", (g,)).fetchall()
    erros = 0
    aplicados = []
    for r in rows:
        try:
            msg = await i.client.get_partial_messageable(r["canal"]).get_partial_message(
                r["msg"]
            ).edit(**vitrine(g, editar=True))
            if mostrar and not any(e.image.url for e in msg.embeds):
                erros += 1
            else:
                aplicados.append(msg.jump_url)
        except discord.NotFound:
            with db() as c:
                c.execute("DELETE FROM paineis WHERE msg=?", (r["msg"],))
        except discord.HTTPException:
            log.exception("Falha ao atualizar painel de asas %s", r["msg"])
            erros += 1
    if mostrar:
        previa = vitrine(g)
        previa.pop("view", None)
        texto = "Imagem salva. "
        if aplicados:
            texto += f"Atualizei {len(aplicados)} painel(is). [Ver painel]({aplicados[-1]})"
        elif not erros:
            texto += "Nenhum painel registrado. Use /painel e escolha Asas Mush."
        if erros:
            texto += f" Falha em {erros} painel(is). Confira as permissões Anexar arquivos e Inserir links."
        try:
            return await i.followup.send(texto, ephemeral=True, **previa)
        except discord.HTTPException:
            return await i.followup.send(texto + " Não consegui mostrar a prévia.", ephemeral=True)
    await i.followup.send(
        "Configuração salva."
        + (
            f" Não consegui atualizar {erros} painel(is). Confira as permissões."
            if erros
            else ""
        ),
        view=admin(g),
        ephemeral=True,
    )


def chave_nome(nome):
    return " ".join(unicodedata.normalize("NFC", nome).casefold().split())


def catalogo(g, editar=False, tipo="asa"):
    with db() as c:
        rows = c.execute("SELECT * FROM asas WHERE g=? AND tipo=? AND (ativa OR ?) ORDER BY id", (g, tipo, editar)).fetchall()
    if editar:
        return rows
    # A foto enviada mais recentemente tem o maior ID de interação.
    unicos = {}
    def ordem(a):
        m = re.search(r"asa_(\d+)", a["foto"] or "")
        return (int(m[1]) if m else 0, a["id"])
    for a in rows:
        chave = chave_nome(a["nome"])
        if chave not in unicos or ordem(a) > ordem(unicos[chave]):
            unicos[chave] = a
    return list(unicos.values())


@lru_cache(maxsize=100)
def miniatura_catalogo(chave, arquivo):
    with db() as c:
        row = c.execute("SELECT dados FROM mush_fotos JOIN asas ON asas.id=asa WHERE asa=? AND foto=?",
                        (chave, arquivo)).fetchone()
    if row:
        return reduzir(row[0])


def caixa(texto, timeout=300):
    view = discord.ui.LayoutView(timeout=timeout)
    corpo = discord.ui.Container(discord.ui.TextDisplay(texto), accent_color=0xBA85EB)
    view.add_item(corpo)
    return view, corpo


def mensagem_catalogo(texto):
    return caixa(texto)[0]


def nome_produto(a):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(a["nome"]))


# Os códigos identificam a ação e a oferta mesmo após reiniciar o bot.
# O listener de Tickets trata estes botões, sem depender de callbacks temporários.
def acao_mush(linha, i, label, acao, tipo, p, produto=None, estilo=2, desativado=False):
    chave = f"mush2:{acao}:{i.user.id}:{tipo}:{p}"
    if produto is not None:
        chave += f":{produto['id']}:{versao_oferta(produto)}"
    linha.add_item(discord.ui.Button(label=label, style=discord.ButtonStyle(estilo),
                                     custom_id=chave, disabled=desativado))


def versao_oferta(a):
    import hashlib
    dados = repr((a["nome"], a["preco"], a["foto"], a["tipo"]))
    return hashlib.sha256(dados.encode()).hexdigest()[:16]


_compras_em_andamento = set()


async def mostrar_carrinho(i,p=0):
    rows=linhas_carrinho(i.guild_id,i.user.id)
    paginas=max(1,(len(rows)+3)//4)
    p=max(0,min(p,paginas-1))
    total=total_carrinho(rows)
    view,corpo=caixa(f"## 🛒 Carrinho · {sum(a['quantidade'] for a in rows)} unidades\n**Total: {preco({'preco':total})}**\nPágina {p+1}/{paginas}")
    anexos=[]
    for a in rows[p*4:p*4+4]:
        texto=resumo_carrinho([a]) + (" · Estoque insuficiente" if not a['ativa'] or a['q']<a['quantidade'] else "")
        url=None
        if nome_icone(a):
            try:
                png=await asyncio.to_thread(miniatura_catalogo,a['id'],a['foto'])
                if png:
                    nome=f"carrinho_{a['id']}_{i.id}.png"
                    anexos.append(discord.File(io.BytesIO(png),filename=nome))
                    url="attachment://"+nome
            except Exception:
                log.exception("Miniatura indisponível no carrinho: %s",a['id'])
        elif (a['foto'] or '').startswith('https://'):
            url=a['foto']
        if url:
            corpo.add_item(discord.ui.Section(texto,accessory=discord.ui.Thumbnail(url,description=a['nome'])))
        else:
            corpo.add_item(discord.ui.TextDisplay(texto))
        nav=discord.ui.ActionRow()
        acao_mush(nav,i,"Remover","menos",a['tipo'],p,a,4)
        corpo.add_item(nav)
    nav=discord.ui.ActionRow()
    acao_mush(nav,i,"Asas","voltar","asa",0)
    acao_mush(nav,i,"Itens","voltar","item",0)
    acao_mush(nav,i,"Limpar","limpar","asa",0,estilo=4,desativado=not rows)
    acao_mush(nav,i,"Comprar","revisar","asa",0,estilo=3,desativado=not rows)
    corpo.add_item(nav)
    if paginas>1:
        nav=discord.ui.ActionRow()
        acao_mush(nav,i,"Anterior","carrinho","asa",max(0,p-1),desativado=p==0)
        acao_mush(nav,i,"Próxima","carrinho","asa",min(p+1,paginas-1),desativado=p+1==paginas)
        corpo.add_item(nav)
    await i.edit_original_response(view=view,attachments=anexos)


def assinatura_carrinho(rows):
    import hashlib
    return hashlib.sha256(repr([(a['id'],a['quantidade'],versao_oferta(a)) for a in rows]).encode()).hexdigest()[:16]


async def revisar_carrinho(i):
    rows=linhas_carrinho(i.guild_id,i.user.id)
    if not rows:
        return await mostrar_carrinho(i)
    view,corpo=caixa("## Confirmar pedido\n"+resumo_carrinho(rows)+"\n**Total PIX: "+preco({'preco':total_carrinho(rows)})+"**")
    nav=discord.ui.ActionRow()
    nav.add_item(discord.ui.Button(label="Confirmar compra",style=discord.ButtonStyle.green,custom_id=f"mush2:checkout:{i.user.id}:asa:0:0:{assinatura_carrinho(rows)}"))
    acao_mush(nav,i,"Voltar ao carrinho","carrinho","asa",0)
    corpo.add_item(nav)
    await i.edit_original_response(view=view,attachments=[])


async def tratar_catalogo(i, codigo):
    match = re.fullmatch(
        r"mush2:(ver|comprar|voltar|cancelar|pagina|carrinho|mais|menos|limpar|revisar|checkout):(\d+):(asa|item):(\d+)(?::(\d+):([a-f0-9]{16}))?",
        codigo,
    )
    if not match:
        return
    acao, usuario, tipo, pagina, produto, versao = match.groups()
    if not i.guild_id or int(usuario) != i.user.id:
        return await aviso(i, "Abra o catálogo no seu próprio perfil.")
    await i.response.defer()
    g, p = i.guild_id, int(pagina)
    chave = (g, i.user.id)
    if chave in _compras_em_andamento:
        return await aviso(i, "Seu pedido já está sendo processado.")
    try:
        if acao == "carrinho":
            return await mostrar_carrinho(i,p)
        if acao == "limpar":
            with db() as c:
                c.execute("DELETE FROM mush_carrinho WHERE g=? AND u=?",(g,i.user.id))
            return await mostrar_carrinho(i)
        if acao in ("mais","menos"):
            if not produto or not mudar_carrinho(g,i.user.id,int(produto),1 if acao=="mais" else -1):
                return await aviso(i,"Estoque insuficiente ou limite de 20 produtos diferentes.")
            return await mostrar_carrinho(i,p)
        if acao == "revisar":
            return await revisar_carrinho(i)
        if acao == "checkout":
            rows=linhas_carrinho(g,i.user.id)
            if not rows or assinatura_carrinho(rows)!=versao:
                await aviso(i,"O carrinho ou os preços mudaram. Confira novamente.")
                return await revisar_carrinho(i)
            _compras_em_andamento.add(chave)
            try:
                await comprar(i,rows[0],rows=rows)
            finally:
                _compras_em_andamento.discard(chave)
            return
        if acao == "cancelar":
            return await i.edit_original_response(attachments=[], view=mensagem_catalogo("Compra cancelada."))
        if acao in ("voltar", "pagina"):
            return await ampliado(i, g, p, inicial=True, tipo=tipo)
        if not produto:
            return await aviso(i, "Reabra o catálogo para atualizar o pedido.")
        k = int(produto)
        if acao not in ("ver", "comprar"):
            return await aviso(i, "Ação inválida.")
        _compras_em_andamento.add(chave)
        try:
            a = next((r for r in catalogo(g, tipo=tipo) if r["id"] == k), None)
            if not a or not a["q"] or versao_oferta(a) != versao:
                await ampliado(i, g, p, inicial=True, tipo=tipo)
                return await aviso(i, "O produto mudou ou está esgotado. Confira o catálogo atualizado.")
            if not mudar_carrinho(g,i.user.id,k,1):
                return await aviso(i,"Estoque insuficiente ou limite de 20 produtos diferentes.")
            await ampliado(i, g, p, inicial=True, tipo=tipo)
        finally:
            _compras_em_andamento.discard(chave)
    except Exception:
        log.exception("Erro no catálogo Mush, ação %s, servidor %s", acao, g)
        await aviso(i, "Não consegui concluir. Confira se um ticket já foi aberto antes de tentar novamente.")


async def ampliado(i, g, p=0, *, inicial=False, tipo="asa"):
    if not inicial:
        await i.response.defer()
    cfg = loja(g)
    rows = catalogo(g, tipo=tipo)
    if not rows or not cfg["catalogo"]:
        texto = "Catálogo fechado." if not cfg["catalogo"] else ("Nenhuma asa disponível." if tipo == "asa" else "Nenhum item disponível.")
        return await i.edit_original_response(attachments=[], view=mensagem_catalogo(texto))

    paginas = (len(rows) + 4) // 5
    p = max(0, min(p, paginas - 1))
    titulo = f"## {'Itens do Mush' if tipo == 'item' else 'Escolha sua asa'}\n-# Página {p+1}/{paginas}"
    if not cfg["pedidos"]:
        titulo += " · Pedidos pausados"
    view, corpo = caixa(titulo)
    anexos = []
    selecionados={a["id"] for a in linhas_carrinho(g,i.user.id)}
    for a in rows[p*5:p*5+5]:
        url = None
        if nome_icone(a):
            try:
                png = await asyncio.to_thread(miniatura_catalogo, a["id"], a["foto"])
                if png:
                    nome = f"icone_{a['id']}_{i.id}.png"
                    anexos.append(discord.File(io.BytesIO(png), filename=nome))
                    url = "attachment://" + nome
            except Exception:
                log.exception("Miniatura indisponível para a asa %s", a["id"])
        elif (a["foto"] or "").startswith("https://"):
            url = a["foto"]

        texto = f"### {nome_produto(a)}\n{preco(a)} · {estoque(a)}"
        if url:
            corpo.add_item(discord.ui.Section(
                texto, accessory=discord.ui.Thumbnail(url, description=a["nome"])
            ))
        else:
            corpo.add_item(discord.ui.TextDisplay(texto))

        botoes = discord.ui.ActionRow()
        acao_mush(botoes, i, "Selecionado" if a["id"] in selecionados else "Selecionar", "ver", tipo, p, a, 3 if a["id"] in selecionados else 1)
        corpo.add_item(botoes)
        corpo.add_item(discord.ui.Separator())

    if paginas > 1:
        nav = discord.ui.ActionRow()
        if p:
            acao_mush(nav, i, "Anterior", "pagina", tipo, p-1)
        if p+1 < paginas:
            acao_mush(nav, i, "Próxima", "pagina", tipo, p+1)
        corpo.add_item(nav)
    rows_cart=linhas_carrinho(g,i.user.id)
    nav=discord.ui.ActionRow()
    acao_mush(nav,i,f"Carrinho ({sum(a['quantidade'] for a in rows_cart)})","carrinho",tipo,0)
    acao_mush(nav,i,"Comprar","revisar",tipo,p,estilo=3,desativado=not rows_cart or not cfg["pedidos"])
    acao_mush(nav,i,"Itens" if tipo=="asa" else "Asas","voltar","item" if tipo=="asa" else "asa",0)
    corpo.add_item(discord.ui.TextDisplay("**Total do carrinho: " + preco({"preco":total_carrinho(rows_cart)}) + "**"))
    corpo.add_item(nav)
    await i.edit_original_response(attachments=anexos, view=view)


async def selecionar_asa(i, g, k, p, tipo="asa"):
    a = next((row for row in catalogo(g, tipo=tipo) if row["id"] == k), None)
    cfg = loja(g)
    if not a or not cfg["catalogo"]:
        return await aviso(i, "Item indisponível. Abra o catálogo novamente.")
    ok = bool(cfg["pedidos"] and a["q"])
    pergunta = "Adicionar ao carrinho?" if ok else "Compra indisponível"
    view, corpo = caixa(
        f"## {nome_produto(a)}\n**{preco(a)}** · 1 unidade\n{estoque(a)} · {pergunta}", 180
    )
    anexos = foto(a).get("attachments", [])
    if anexos or (a["foto"] or "").startswith("https://"):
        corpo.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(a["foto"])))

    botoes = discord.ui.ActionRow()
    acao_mush(botoes, i, "Adicionar ao carrinho", "comprar", tipo, p, a, 3, not ok)
    acao_mush(botoes, i, "Cancelar", "cancelar", tipo, p, estilo=4)
    acao_mush(botoes, i, "Voltar", "voltar", tipo, p)
    corpo.add_item(botoes)
    await i.edit_original_response(view=view, attachments=anexos)


def retirar_de_venda(g, a):
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        atual = c.execute("SELECT * FROM asas WHERE g=? AND id=? AND rev=? AND ativa",
                          (g, a["id"], a["rev"])).fetchone()
        if not atual:
            return False
        # Não deixar uma cópia antiga reaparecer no lugar do produto retirado.
        ids = [(x["id"],) for x in c.execute("SELECT id,nome FROM asas WHERE g=? AND tipo=? AND ativa",
               (g, a["tipo"])) if chave_nome(x["nome"]) == chave_nome(a["nome"])]
        c.executemany("UPDATE asas SET ativa=0, rev=rev+1 WHERE id=?", ids)
        return True


def lista_admin(g, p=0, tipo="asa", retirar=False):
    if retirar:
        rows = [a for t in ("asa","item") for a in catalogo(g, tipo=t)]
    else:
        rows = catalogo(g, True, tipo)
    ativos = {a["id"] for a in catalogo(g, tipo=tipo)} if not retirar else {a["id"] for a in rows}
    if not rows:
        return dict(
            content="Nenhum produto encontrado.", embed=None, view=None
        )
    limite = 25
    p = max(0, min(p, (len(rows) - 1) // limite))
    visiveis = rows[p * limite:(p+1) * limite]
    v = discord.ui.View(timeout=300)
    sel = discord.ui.Select(
        placeholder="Escolha seu item",
        options=[
            discord.SelectOption(
                label=(("Asa · " if a["tipo"]=="asa" else "Item · ") if retirar else "") + a["nome"],
                description=f"{preco(a)} · {estoque(a)}"
                + (" · Oculta" if not a["ativa"] else " · Duplicada" if a["id"] not in ativos else ""),
                value=str(a["id"]),
                emoji=(_icones.get(nome_icone(a))
                       or a["emoji"] or "🪽"),
            )
            for a in visiveis
        ],
    )

    async def escolher(i):
        a = item(g, int(sel.values[0]))
        if not a:
            return await aviso(i, "Item removido.")
        if retirar:
            v2 = discord.ui.View(timeout=120)
            async def confirmar(j):
                if not retirar_de_venda(g, a):
                    return await aviso(j, "Produto alterado. Abra a lista novamente.")
                await j.response.edit_message(content="Produto retirado de venda. O cadastro e o estoque foram mantidos.", view=None)
            async def cancelar(j):
                await j.response.edit_message(content="Nenhuma alteração feita.", view=None)
            botao(v2, "Retirar de venda", confirmar, 4)
            botao(v2, "Cancelar", cancelar)
            return await i.response.edit_message(content=f"Retirar **{nome_produto(a)}** de venda?", view=v2)
        return await detalhes(i, a)

    sel.callback = escolher
    v.add_item(sel)

    async def anterior(i):
        await i.response.edit_message(**lista_admin(g, p - 1, tipo, retirar))

    async def proxima(i):
        await i.response.edit_message(**lista_admin(g, p + 1, tipo, retirar))

    if p:
        botao(v, "Anterior", anterior)
    if len(rows) > (p + 1) * limite:
        botao(v, "Próxima", proxima)
    return dict(
        content=("Retirar de venda" if retirar else "Gerenciar itens" if tipo=="item" else "Gerenciar asas")
        + (f" · Página {p+1}/{(len(rows)+limite-1)//limite}" if len(rows)>limite else ""),
        embed=None,
        view=v,
    )


LINK_MUSH = "https://www.roblox.com/share?code=71004fc467a4124698c6428fbc6a2307&type=Server"


def link_mush(g):
    with db() as c:
        row = c.execute("SELECT url FROM mush_servidores WHERE g=?", (g,)).fetchone()
    return row[0] if row else LINK_MUSH


def validar_servidor(texto):
    from urllib.parse import urlsplit, parse_qs
    texto = texto.strip().strip("<>")
    if not re.fullmatch(r"[A-Za-z0-9:/?&=._%-]+", texto):
        return False
    try:
        url = urlsplit(texto)
        params = parse_qs(url.query, strict_parsing=True, keep_blank_values=True)
    except ValueError:
        return False
    if url.scheme != "https" or url.netloc.lower() not in ("www.roblox.com", "roblox.com"):
        return False
    if url.path.rstrip("/") == "/share":
        if params.get("type") != ["Server"]:
            return False
        codes = params.get("code", [])
    elif re.fullmatch(r"/(?:[a-z]{2}/)?games/[0-9]+(?:/[^?]*)?", url.path):
        codes = params.get("privateServerLinkCode", [])
    else:
        return False
    return len(codes) == 1 and bool(re.fullmatch(r"[A-Za-z0-9_-]+", codes[0]))


class ServidorMush(discord.ui.Modal, title="Servidor privado do Mush"):
    def __init__(self, g):
        super().__init__(timeout=300)
        self.g = g
        self.url = discord.ui.TextInput(label="Link do servidor privado do Roblox",
            style=discord.TextStyle.paragraph, default=link_mush(g), max_length=512)
        self.add_item(self.url)

    async def on_submit(self, i):
        from cogs.configbot import somente_admin
        if i.guild_id != self.g or not somente_admin(i):
            return await aviso(i, "Apenas administradores podem alterar o link.")
        url = self.url.value.strip().strip("<>")
        if not validar_servidor(url):
            return await aviso(i, "Envie um link HTTPS de servidor privado do Roblox. O link anterior foi mantido.")
        with db() as c:
            c.execute("INSERT OR REPLACE INTO mush_servidores(g,url) VALUES(?,?)", (self.g, url))
        await aviso(i, "Link atualizado para as próximas liberações de asas e itens.")


def registrar_comprovante(g, canal, cliente, mensagem):
    with db() as c:
        cur = c.execute("""
            INSERT INTO mush_liberacoes(canal,comprovante)
            SELECT r.canal, ? FROM reservas r JOIN tickets t ON t.canal_id=r.canal
            WHERE r.canal=? AND r.g=? AND r.cliente=? AND r.estado='aberto'
              AND t.user_id=r.cliente AND t.metodo_compra='Mush' AND t.fechar_em IS NULL
              AND lower(t.status)!='fechado'
            ON CONFLICT(canal) DO UPDATE SET comprovante=excluded.comprovante
            WHERE mush_liberacoes.envio IS NULL
        """, (mensagem, canal, g, cliente))
        return cur.rowcount == 1


_travas_entrega = {}


class LiberarMush(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Liberar recebimento", emoji="🎮", style=discord.ButtonStyle.primary,
                       custom_id="mush:liberar_recebimento")
    async def liberar(self, i, botao):
        await i.response.defer(ephemeral=True, thinking=True)
        if not await is_staff(i):
            return await aviso(i, "Apenas a moderação pode liberar o recebimento.")
        canal = i.channel_id
        if canal in _travas_entrega:
            return await aviso(i, "Já existe uma liberação em andamento.")
        _travas_entrega[canal] = True
        try:
            with db() as c:
                pedido = c.execute("""
                    SELECT r.cliente, l.envio FROM reservas r
                    JOIN tickets t ON t.canal_id=r.canal
                    JOIN mush_liberacoes l ON l.canal=r.canal
                    WHERE r.g=? AND r.canal=? AND r.estado='aberto'
                    AND t.user_id=r.cliente AND t.metodo_compra='Mush'
                    AND t.fechar_em IS NULL AND lower(t.status)!='fechado'
                """, (i.guild_id, canal)).fetchone()
            if not pedido:
                return await aviso(i, "Pedido fechado ou sem comprovante registrado.")
            cliente = pedido["cliente"]
            if pedido["envio"] is not None:
                return await aviso(i, "O link já foi enviado neste ticket.")
            url = link_mush(i.guild_id)
            if not validar_servidor(url):
                return await aviso(i, "Confira o link em /configbot → Asas Mush → Link do Mush.")
            onde = "em <#1566827819126751262>"
            texto = (
                f"🎮 <@{cliente}>, já pode entrar no servidor privado do Mush para receber sua compra!\n"
                f"**[Entrar no servidor do Mush]({url})**\n\n"
                f"Depois de receber seu pedido, se puder, tire um print da entrega e envie {onde}. "
                "A gente agradece! 💜"
            )
            try:
                enviada = await i.channel.send(texto, suppress_embeds=True,
                    allowed_mentions=discord.AllowedMentions(everyone=False, roles=False,
                        users=[discord.Object(id=cliente)], replied_user=False))
            except discord.HTTPException:
                return await aviso(i, "Não consegui enviar o link. Confira as permissões e tente novamente.")
            with db() as c:
                c.execute("UPDATE mush_liberacoes SET envio=?,moderador=? WHERE canal=?",
                          (enviada.id, i.user.id, canal))
            try:
                await i.message.edit(view=None)
            except discord.HTTPException:
                log.warning("Não consegui retirar o botão no ticket %s", canal)
            await aviso(i, "Cliente marcado e link enviado. Confirme a entrega depois que ele receber o produto.")
        finally:
            _travas_entrega.pop(canal, None)


class Equipe(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, i):
        await i.response.defer()
        if await is_staff(i):
            return True
        await aviso(i, "Apenas a equipe pode encerrar pedidos.")
        return False

    @discord.ui.button(
        label="Confirmar entrega",
        custom_id="mush:entrega",
        style=discord.ButtonStyle.green,
    )
    async def entregar(self, i, b):
        await finalizar(i, False)

    @discord.ui.button(
        label="Cancelar e devolver ao estoque",
        custom_id="mush:cancelar",
        style=discord.ButtonStyle.red,
    )
    async def cancelar(self, i, b):
        await finalizar(i, True)


class RepetirFechamentoMush(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Tentar fechar novamente", custom_id="mush:repetir_fechamento", style=discord.ButtonStyle.red)
    async def repetir(self, i, b):
        await i.response.defer(ephemeral=True, thinking=True)
        if not await is_staff(i):
            return await aviso(i, "Apenas a equipe pode fechar pedidos.")
        fila = i.client.get_cog("Tickets")
        if fila is None:
            return await aviso(i, "Sistema de tickets indisponível.")
        from database.tickets import buscar_ticket
        ticket = await buscar_ticket(i.channel_id)
        if not ticket or ticket[12] != "Mush" or ticket[15] is None:
            return await aviso(i, "Este pedido não possui fechamento pendente.")
        await fila.fechar_mush(i.channel_id)
        await aviso(i, "Fechamento solicitado novamente. O estoque não foi alterado.")


async def finalizar(i, cancelar):
    if not i.response.is_done():
        await i.response.defer()
    fila = i.client.get_cog("Tickets")
    if fila is None or not hasattr(fila, "fechar_mush"):
        return await aviso(i, "Fechamento indisponível. Confira se cogs/tickets.py foi atualizado e carregado.")
    try:
        mudou = await asyncio.to_thread(
            encerrar, i.channel_id, cancelar, staff_id=i.user.id
        )
    except sqlite3.Error:
        log.exception("Falha ao fechar pedido Mush %s", i.channel_id)
        return await aviso(i, "Não consegui registrar o fechamento. O estoque foi mantido. Tente novamente.")
    if not mudou:
        await fila.fechar_mush(i.channel_id)
        return await aviso(i, "Pedido já processado. O estoque não foi alterado novamente.")

    texto = "Pedido cancelado. Unidades devolvidas ao estoque." if cancelar else "Entrega confirmada."
    try:
        await i.edit_original_response(
            content=texto + " O canal será excluído assim que o histórico for salvo. Se ficar aberto, use Tentar fechar novamente.",
            view=RepetirFechamentoMush(),
        )
    except discord.HTTPException:
        # O processador pode ter excluído o canal antes da atualização visual.
        log.info("Fechamento já registrado para o canal %s", i.channel_id)
    finally:
        await fila.fechar_mush(i.channel_id)


_aberturas = WeakValueDictionary()
_INSTRUCAO = "Envie o comprovante neste ticket. A equipe confirmará a entrega."


def _pedido_aberto(g, canal):
    with db() as c:
        compra = c.execute("""
            SELECT r.cliente, a.id, COALESCE(r.nome_compra, a.nome) AS nome,
                   COALESCE(r.preco_compra, CAST(ROUND(t.valor * 100) AS INTEGER)) AS preco,
                   COALESCE(r.foto_compra, a.foto) AS foto, a.foto AS foto_atual,
                   r.abertura_ok, l.comprovante
              FROM reservas r JOIN tickets t ON t.canal_id=r.canal AND t.user_id=r.cliente
              JOIN asas a ON a.id=r.asa AND a.g=r.g
              LEFT JOIN mush_liberacoes l ON l.canal=r.canal
             WHERE r.g=? AND r.canal=? AND r.estado='aberto' AND t.metodo_compra='Mush'
               AND t.fechar_em IS NULL AND lower(t.status) NOT IN ('fechado','finalizado')
        """, (g, canal)).fetchone()
    return compra


def _config_mush(g, config):
    cfg = dict(config)
    cargos = loja(g)["cargos"]
    if cargos:
        cfg["ticket_role_ids"] = [int(x) for x in cargos.split()]
    return cfg


async def _mensagens_pedido(canal, cliente):
    painel, pix, comprovante = None, False, False
    async for msg in canal.history(limit=None, oldest_first=True):
        if msg.author.id == cliente and any(eh_anexo_comprovante(x) for x in msg.attachments):
            comprovante = True
        if msg.author.id != canal.guild.me.id:
            continue
        ids = {getattr(b, "custom_id", "") or "" for linha in msg.components
               for b in getattr(linha, "children", ())}
        if "mush:entrega" in ids or "mush:cancelar" in ids:
            painel = msg
        if (any(x.startswith("campany:copiar_pix:") for x in ids)
                or "PAGAMENTO VIA PIX" in msg.content
                or "chaves PIX ainda não foram configuradas" in msg.content):
            pix = True
        if painel and pix:
            break
    return painel, pix, comprovante


async def _publicar_produto(canal, a, config):
    cliente = canal.guild.get_member(a["cliente"]) or SimpleNamespace(mention=f"<@{a['cliente']}>")
    mencoes, permitidas = montar_mencoes_abertura(canal.guild, cliente, config)
    # A imagem é adicionada na mesma mensagem depois do envio dos controles.
    instrucao = "Comprovante recebido. Aguarde a conferência da equipe." if a["comprovante"] else _INSTRUCAO
    linhas=linhas_pedido(canal.id)
    if linhas:
        embed=discord.Embed(title="Pedido Mush",description=resumo_carrinho(linhas)+"\n\n**Total: "+preco(a)+"**\n"+instrucao,color=0xBA85EB)
        return await canal.send(mencoes,embed=embed,view=Equipe(),allowed_mentions=permitidas)
    embed = card(a, instrucao).set_image(url=None)
    try:
        return await canal.send(mencoes, embed=embed, view=Equipe(), allowed_mentions=permitidas)
    except discord.HTTPException as exc:
        if exc.status not in (400, 403):
            raise
        log.warning("Mush %s: cartão recusado (%s), enviando texto", canal.id, exc.code)
        texto = f"{mencoes}\n**{nome_produto(a)}**\n**{preco(a)}** · 1 unidade\n{instrucao}"
        return await canal.send(texto, view=Equipe(), allowed_mentions=permitidas)


async def _completar_imagem(msg, a):
    if msg.attachments or any(e.image.url for e in msg.embeds):
        return True
    if not a["foto"]:
        return False
    arquivo = a["foto"].startswith("attachment://")
    if arquivo and a["foto"] != a["foto_atual"]:
        return False
    extra = foto(a) if arquivo else {}
    if arquivo and not extra.get("attachments"):
        return False
    if msg.embeds:
        extra["embed"] = msg.embeds[0].copy().set_image(url=a["foto"])
    elif not arquivo:
        return False
    await msg.edit(**extra)
    return True


async def publicar_fotos_carrinho(canal):
    with db() as c:
        rows=c.execute("""SELECT l.asa,l.nome,l.preco,l.q,COALESCE(f.url,a.foto,'') AS url,
                   CASE WHEN f.asa IS NOT NULL THEN f.dados ELSE mf.dados END AS dados
                   FROM mush_linhas l LEFT JOIN mush_fotos_pedido f ON f.canal=l.canal AND f.asa=l.asa
                   LEFT JOIN asas a ON a.id=l.asa LEFT JOIN mush_fotos mf ON mf.asa=l.asa
                   WHERE l.canal=? ORDER BY l.asa""",(canal.id,)).fetchall()
    if not rows:
        return True
    enviados=set()
    async for msg in canal.history(limit=None):
        if msg.author.id==canal.guild.me.id:
            for e in msg.embeds:
                if e.footer.text:
                    enviados.add(e.footer.text)
    ok=True
    for r in rows:
        marca=f"Mush produto {r['asa']}"
        if marca in enviados:
            continue
        e=discord.Embed(title=r['nome'],description=f"{r['q']}x · {preco(r)} / unidade · Subtotal: {preco({'preco':r['preco']*r['q']})}",color=0xBA85EB)
        e.set_footer(text=marca)
        extra={}
        if r['url'].startswith('attachment://') and r['dados']:
            nome=r['url'].split('/')[-1]
            extra['file']=discord.File(io.BytesIO(r['dados']),filename=nome)
            e.set_image(url='attachment://'+nome)
        elif r['url'].startswith('https://'):
            e.set_image(url=r['url'])
        else:
            e.description += "\nImagem indisponível."
        try:
            await canal.send(embed=e,**extra)
        except discord.HTTPException:
            log.exception("Mush %s: falha ao enviar imagem do produto %s",canal.id,r['asa'])
            ok=False
    return ok


async def garantir_abertura(canal, *, novo=False, manual=False):
    trava = _aberturas.setdefault(canal.id, asyncio.Lock())
    async with trava:
        g = canal.guild.id
        a = _pedido_aberto(g, canal.id)
        if not a:
            return "Não encontrei um pedido Mush aberto com reserva neste canal."
        if a["abertura_ok"] and not manual:
            return "O ticket já foi preparado."
        if not novo:
            if canal.topic != f"Mush {a['cliente']}" or canal.permissions_for(canal.guild.default_role).view_channel:
                return "Confira o tópico original e a privacidade deste ticket antes de reparar."
            if not canal.permissions_for(canal.guild.me).read_message_history:
                return "O bot precisa de Ler histórico de mensagens para evitar envios repetidos."

        cfg = _config_mush(g, await obter_configuracoes())
        painel, pix, comprovante = (None, False, False) if novo else await _mensagens_pedido(canal, a["cliente"])
        if not _pedido_aberto(g, canal.id):
            return "O pedido já foi encerrado."
        ja_enviou = bool(a["comprovante"] or comprovante)
        if painel is None:
            if ja_enviou and not manual:
                return "Use /repararmush no ticket para recuperar os controles."
            painel = await _publicar_produto(canal, a, cfg)

        # A imagem não pode atrasar a cobrança. Não repetir o PIX depois de resposta do comprador.
        falhas = []
        if not pix and not ja_enviou:
            try:
                atual = _pedido_aberto(g, canal.id)
                if not atual:
                    return "O pedido já foi encerrado."
                if not atual["comprovante"]:
                    await enviar_pix_automatico(canal, cfg, a["preco"] / 100, "Mush")
            except Exception:
                log.exception("Mush %s: falha ao enviar PIX", canal.id)
                falhas.append("PIX")
        try:
            if linhas_pedido(canal.id):
                if not await publicar_fotos_carrinho(canal):
                    falhas.append("fotos")
            elif not await _completar_imagem(painel, a):
                falhas.append("foto")
        except Exception:
            log.exception("Mush %s: falha ao anexar foto do produto", canal.id)
            falhas.append("foto")
        if falhas:
            return "Pendente: " + " e ".join(falhas) + ". A equipe pode usar /repararmush no ticket."
        with db() as c:
            c.execute("UPDATE reservas SET abertura_ok=1 WHERE canal=? AND estado='aberto'", (canal.id,))
        return "Painel conferido. Nenhuma reserva adicional foi feita."


async def recuperar_aberturas(bot):
    with db() as c:
        pendentes = c.execute("""SELECT r.canal, r.g FROM reservas r JOIN tickets t
                              ON t.canal_id=r.canal AND t.user_id=r.cliente
                              WHERE r.estado='aberto' AND r.abertura_ok=0
                              AND t.metodo_compra='Mush' AND t.fechar_em IS NULL""").fetchall()
    for r in pendentes:
        try:
            canal = bot.get_channel(r["canal"]) or await bot.fetch_channel(r["canal"])
            if canal.guild.id == r["g"]:
                estado = await garantir_abertura(canal)
                log.info("Mush %s: %s", canal.id, estado)
        except Exception:
            log.exception("Mush %s: falha ao restaurar a abertura", r["canal"])


async def comprar(i, a, *, rows=None):
    if not i.response.is_done():
        await i.response.defer()
    g = i.guild_id

    async def fim(t):
        await i.edit_original_response(attachments=[], view=mensagem_catalogo(t))

    with db() as c:
        r = c.execute(
            "SELECT canal FROM reservas WHERE g=? AND cliente=? AND estado='aberto'",
            (g, i.user.id),
        ).fetchone()
    if r:
        ch = i.guild.get_channel(r[0])
        if isinstance(ch, discord.TextChannel):
            try:
                await garantir_abertura(ch)
            except Exception:
                log.exception("Mush %s: falha ao recuperar pedido aberto", r[0])
        return await fim(f"Você já tem um pedido aberto em <#{r[0]}>.")

    cfg = _config_mush(g, await obter_configuracoes())
    s = loja(g)
    cat = i.guild.get_channel(s["categoria"] or int(cfg.get("category_tickets_id") or 0))
    if not isinstance(cat, discord.CategoryChannel):
        return await fim("A equipe precisa configurar a categoria dos tickets.")
    if not s["catalogo"] or not s["pedidos"]:
        return await fim("Pedidos pausados.")
    prefixo = "itens" if a["tipo"] == "item" else "asas"
    ch = None
    try:
        perms = await montar_overwrites_ticket(i.guild, i.user, cfg)
        if i.guild.me in perms:
            perms[i.guild.me].embed_links = True
        ch = await i.guild.create_text_channel(
            name=f"{prefixo}-{i.user.id}", category=cat, overwrites=perms, topic=f"Mush {i.user.id}"
        )
        reservado = await asyncio.to_thread(reservar_carrinho, g, i.user.id, ch.id, rows) if rows is not None else await asyncio.to_thread(reservar, g, i.user.id, ch.id, a, registrar=True)
    except Exception:
        log.exception("Mush: falha ao criar canal ou registrar reserva")
        reservado = False
    if not reservado:
        if ch:
            try:
                await ch.delete(reason="Sem reserva de produto")
            except discord.HTTPException:
                log.exception("Falha ao remover canal sem reserva %s", ch.id)
        return await fim("Não foi possível abrir o ticket. Confira o estoque e os pedidos abertos.")

    # A reserva já existe. Uma falha de rede não deve apagar o pedido nem cobrar de novo.
    try:
        try:
            resultado = await garantir_abertura(ch, novo=True)
        except (discord.HTTPException, OSError, asyncio.TimeoutError):
            log.warning("Mush %s: verificando mensagens após falha no envio", ch.id, exc_info=True)
            await asyncio.sleep(1)
            resultado = await garantir_abertura(ch)
    except Exception:
        log.exception("Mush %s: falha no envio da abertura", ch.id)
        resultado = "Pendente: avise a equipe para usar /repararmush neste canal."
    detalhe = f"\n{resultado}" if not resultado.startswith("Painel conferido.") else ""
    await fim(f"Pedido reservado. Acesse {ch.mention}.{detalhe}")


async def ler_imagem(i, a):
    if not 0 < a.size <= min(8 * 1024**2, i.guild.filesize_limit):
        return await aviso(i, "Escolha uma imagem de até 8 MB dentro do limite do servidor.")
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        data = await a.read()
    except (discord.HTTPException, OSError):
        return await i.followup.send("Falha ao baixar a imagem. Tente novamente.", ephemeral=True)
    if data.startswith(bytes.fromhex("89504e470d0a1a0a")):
        ext = "png"
    elif data.startswith(bytes.fromhex("ffd8ff")):
        ext = "jpg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        ext = "gif"
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        ext = "webp"
    else:
        ext = None
    if not ext or len(data) != a.size or not a.width or not a.height:
        return await i.followup.send("Imagem inválida ou incompleta. Use PNG, JPG, GIF ou WebP.", ephemeral=True)
    return ext, data


FOTOS_ITENS = {'abraco': 'Abraço',
    'bola_de_neve': 'Bola de neve',
    'cartinha': 'Cartinha',
    'chave_de_gelo': 'Chave de gelo',
    'colecao_pack': 'Coleção pack',
    'cookie': 'Cookie',
    'cubo_de_gelo': 'Cubo de gelo',
    'ima': 'Ímã',
    'meia': 'Meia',
    'pirulito': 'Pirulito',
    'presente': 'Presente',
    'saco_do_papai_noel': 'Saco do Papai Noel',
    'sino': 'Sino',
    'varinha_de_estrela': 'Varinha de estrela',
    'xicara': 'Xícara'}
PASTA_ITENS = Path(__file__).with_name("itens_mush")


def nome_foto(texto):
    return "".join(c for c in unicodedata.normalize("NFD", chave_nome(texto))
                   if not unicodedata.combining(c))


async def galeria(i, produto=None):
    g = i.guild_id
    opcoes = [discord.SelectOption(label=nome, value=slug)
              for slug, nome in FOTOS_ITENS.items() if (PASTA_ITENS / (slug + ".png")).is_file()]
    if not opcoes:
        return await aviso(i, "Envie a pasta views/itens_mush junto com o código do bot.")
    v = discord.ui.View(timeout=300)
    sel = discord.ui.Select(placeholder="Escolha a imagem do item", options=opcoes)

    async def escolher(j):
        slug = sel.values[0]
        if slug not in FOTOS_ITENS:
            return await aviso(j, "Imagem indisponível.")
        if produto is not None:
            atual = item(g, produto["id"])
            if not atual or atual["tipo"] != "item":
                return await aviso(j, "Item removido.")
        else:
            candidatos = [a for a in catalogo(g, True, "item")
                          if nome_foto(a["nome"]) == nome_foto(FOTOS_ITENS[slug])]
            if len(candidatos) > 1:
                return await aviso(j, "Há cadastros semelhantes. Use Itens e estoque e escolha o cadastro correto.")
            atual = candidatos[0] if candidatos else None
        await j.response.send_modal(Form(g, atual, tipo="item", pronta=slug))

    sel.callback = escolher
    v.add_item(sel)
    await i.response.send_message("Escolha a foto. Confira os dados antes de salvar.", view=v, ephemeral=True)


class Form(discord.ui.Modal):
    def __init__(self, g, a=None, painel=False, link=False, origem=None, tipo="asa", pronta=None):
        self.pronta = pronta
        self.tipo = a["tipo"] if a else tipo
        super().__init__(
            title="Editar painel" if painel else ("Editar " if a else "Adicionar ") + self.tipo
        )
        self.origem = origem
        self.upload = not painel and not link
        self.a = a
        self.painel = painel
        if painel:
            s = loja(g)
            campos = [
                ("Título", s["titulo"], 100),
                ("Descrição", s["texto"], 1500),
                ("Link HTTPS do banner", s["banner"], 500),
                ("ID da categoria (0 usa a de Robux)", s["categoria"], 20),
                ("IDs dos cargos separados por espaço", s["cargos"], 65),
            ]
        else:
            campos = [
                ("Nome", a["nome"] if a else FOTOS_ITENS.get(pronta, ""), 80),
                ("Preço em reais, exemplo 19,90", preco(a)[3:] if a else "", 10),
                ("Link HTTPS da foto", a["foto"] if a and a["foto"].startswith("https://") else "", 500),
                ("Quantidade disponível para venda", a["q"] if a else "", 8),
                (
                    "Emoji alternativo (opcional)",
                    a["emoji"] if a else "",
                    80,
                ),
            ]
        for n, (label, value, size) in enumerate(campos):
            if self.pronta and n in (2,4):
                continue
            if self.upload and n == 2:
                self.imagem = discord.ui.FileUpload(min_values=0 if a else 1, max_values=1, required=not a)
                self.add_item(discord.ui.Label(
                    text="Foto do produto",
                    description="Deixe em branco para manter a foto atual." if a else "PNG, JPG, GIF ou WebP de até 8 MB.",
                    component=self.imagem))
                continue
            campo = discord.ui.TextInput(
                default=str(value or "") if value != 0 else "0",
                max_length=size,
                required=n < 2 or (not painel and n < 4),
                style=discord.TextStyle.paragraph if size > 500 else discord.TextStyle.short,
            )
            self.add_item(discord.ui.Label(text=label, component=campo))

    async def on_submit(self, i):
        g = i.guild_id
        campos = [x.component.value.strip() if isinstance(x.component, discord.ui.TextInput) else "" for x in self.children]
        if self.pronta:
            nome, val, num = campos
            url, extra = "", self.a["emoji"] if self.a else ""
        else:
            nome, val, url, num, extra = campos
        if (
            not nome
            or not val
            or (
                not self.upload and (url or not self.painel)
                and not re.fullmatch(r"https://[^/\s]+/\S+", url)
            )
        ):
            return await aviso(
                i, "Confira os campos e use um link HTTPS direto para a imagem."
            )
        if self.painel:
            cat = (
                int(num or 0)
                if (num or "0").isascii() and (num or "0").isdigit()
                else -1
            )
            ids = extra.replace(",", " ").split()
            if cat and not isinstance(
                i.guild.get_channel(cat), discord.CategoryChannel
            ):
                return await aviso(i, "Categoria inválida.")
            if len(ids) > 3 or any(
                not x.isascii()
                or not x.isdigit()
                or int(x) == g
                or not i.guild.get_role(int(x))
                for x in ids
            ):
                return await aviso(i, "Informe até três cargos válidos.")
            with db() as c:
                c.execute(
                    "UPDATE loja SET titulo=?,texto=?,banner=?,categoria=?,cargos=? WHERE g=?",
                    (nome, val, url, cat, " ".join(ids), g),
                )
                if url:
                    c.execute("DELETE FROM mush_banner WHERE g=?", (g,))
            return await atualizar(i)
        if not re.fullmatch(r"[0-9]+([.,][0-9]{1,2})?", val) or not re.fullmatch(
            "[0-9]+", num
        ):
            return await aviso(
                i, "Use preço como 19,90 e quantidade inteira a partir de zero."
            )
        reais, _, cent = val.replace(",", ".").partition(".")
        cents = int(reais) * 100 + int(cent.ljust(2, "0"))
        if not cents:
            return await aviso(i, "O preço precisa ser positivo.")
        if extra and not self.pronta:
            em = next(
                (
                    e
                    for e in i.guild.emojis
                    if extra in (str(e), e.name, ":" + e.name + ":") and e.available
                ),
                None,
            )
            if not em:
                return await aviso(
                    i, "Emoji não encontrado. Use :nome: ou deixe em branco."
                )
            extra = str(em)
        data = None
        if self.pronta:
            if self.pronta not in FOTOS_ITENS or self.tipo != "item":
                return await aviso(i, "Imagem indisponível.")
            await i.response.defer(ephemeral=True, thinking=True)
            try:
                data = await asyncio.to_thread((PASTA_ITENS / (self.pronta + ".png")).read_bytes)
            except OSError:
                return await aviso(i, "Não consegui abrir a imagem. Confira a pasta views/itens_mush.")
            url = f"attachment://asa_{i.id}.png"
        elif self.upload:
            if self.imagem.values:
                resultado = await ler_imagem(i, self.imagem.values[0])
                if not isinstance(resultado, tuple):
                    return
                ext, data = resultado
                url = f"attachment://asa_{i.id}.{ext}"
            elif self.a:
                url = self.a["foto"]
            else:
                return await aviso(i, "Selecione uma foto.")
        dados = (nome, cents, url, int(num), extra, g)
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            if not self.a or chave_nome(nome) != chave_nome(self.a["nome"]):
                if any(chave_nome(row[0]) == chave_nome(nome)
                       for row in c.execute("SELECT nome FROM asas WHERE g=? AND tipo=?", (g,self.tipo))):
                    c.rollback()
                    return await aviso(i, "Já existe um produto com esse nome neste catálogo. Edite o cadastro existente.")
            if self.a:
                ok = c.execute(
                    "UPDATE asas SET nome=?,preco=?,foto=?,q=?,emoji=?,rev=rev+1 WHERE g=? AND id=? AND rev=?",
                    dados + (self.a["id"], self.a["rev"]),
                ).rowcount
            else:
                cursor = c.execute(
                    "INSERT INTO asas(nome,preco,foto,q,emoji,g,tipo) VALUES(?,?,?,?,?,?,?)",
                    dados + (self.tipo,),
                )
                ok = cursor.rowcount
            if ok:
                key = self.a["id"] if self.a else cursor.lastrowid
                if data is not None:
                    c.execute("INSERT OR REPLACE INTO mush_fotos VALUES(?,?)", (key, data))
                elif not self.upload:
                    c.execute("DELETE FROM mush_fotos WHERE asa=?", (key,))
        if ok and self.a and not i.response.is_done():
            await i.response.defer(ephemeral=True, thinking=True)
        if ok and self.a and self.origem is not None:
            atual = item(g, key)
            if atual:
                try:
                    await self.origem.edit_original_response(content=None, embed=card(atual, estoque(atual)), **foto(atual))
                except discord.HTTPException:
                    log.warning("Reabra o painel para ver a atualização.")
        if ok and self.a and url != self.a["foto"]:
            asyncio.create_task(descartar(self.a))
        if ok and data is not None:
            await sincronizar(i.client, g)
        await aviso(
            i,
            (
                (f"Produto salvo com {num} unidade(s) disponíveis." + (" Continua fora de venda." if self.a and not self.a["ativa"] else ""))
                if ok
                else "O estoque ou cadastro mudou. Abra a edição novamente."
            ),
        )


async def detalhes(i, a):
    g = i.guild_id
    k = a["id"]
    v = discord.ui.View(timeout=240)

    async def editar(j):
        atual = item(g, k)
        if not atual:
            return await aviso(j, "Produto removido.")
        await j.response.send_modal(Form(g, atual, origem=j))

    async def toggle(j):
        atual = item(g,k)
        if not atual or atual["ativa"] != a["ativa"]:
            return await aviso(j, "Cadastro alterado. Reabra o produto.")
        if atual["ativa"]:
            if not retirar_de_venda(g, atual):
                return await aviso(j, "Atualize a lista e tente novamente.")
        else:
            with db() as c:
                c.execute("UPDATE asas SET ativa=1,rev=rev+1 WHERE id=? AND g=? AND ativa=0", (k,g))
        await detalhes(j, item(g, k))

    async def remover(j):
        w = discord.ui.View(timeout=60)

        async def excluir(h):
            with db() as c:
                ok = c.execute(
                    "DELETE FROM asas WHERE id=? AND NOT EXISTS(SELECT 1 FROM reservas WHERE asa=? AND estado='aberto') AND NOT EXISTS(SELECT 1 FROM mush_linhas l JOIN reservas r ON r.canal=l.canal WHERE l.asa=asas.id AND r.estado='aberto')",
                    (k, k),
                ).rowcount
                if ok:
                    c.execute("DELETE FROM mush_fotos WHERE asa=?", (k,))
            if ok:
                asyncio.create_task(descartar(a))
            await h.response.edit_message(attachments=[],
                content=(
                    "Produto removido." if ok else "Resolva as reservas antes de remover."
                ),
                view=None,
                embed=None,
            )

        botao(w, "Confirmar exclusão", excluir, 4)
        await j.response.edit_message(content="Excluir definitivamente este produto?", view=w)

    async def por_link(j):
        atual = item(g, k)
        if not atual:
            return await aviso(j, "Produto removido.")
        await j.response.send_modal(Form(g, atual, link=True, origem=j))

    if a["tipo"] == "item":
        async def trocar(j):
            await galeria(j, a)
        botao(v, "Trocar por foto pronta", trocar, 1)
    botao(v, "Editar foto / Estoque", editar, 1)
    botao(v, "Usar link de foto", por_link)
    botao(v, "Retirar de venda" if a["ativa"] else "Recolocar à venda", toggle)
    botao(v, "Excluir cadastro", remover, 4)
    await i.response.edit_message(content=None, embed=card(a, estoque(a)), view=v, **foto(a))


class EnviarBanner(discord.ui.Modal, title="Banner das Asas Mush"):
    def __init__(self):
        super().__init__(timeout=300)
        self.arquivo = discord.ui.FileUpload(min_values=1, max_values=1, required=True)
        self.add_item(discord.ui.Label(
            text="Escolha uma imagem do seu dispositivo",
            description="PNG, JPG, GIF ou WebP de até 8 MB.",
            component=self.arquivo,
        ))

    async def on_submit(self, i):
        from cogs.configbot import somente_admin
        if not somente_admin(i):
            return await aviso(i, "Apenas administradores podem alterar o banner.")
        if len(self.arquivo.values) != 1:
            return await aviso(i, "Escolha uma imagem.")
        a = self.arquivo.values[0]
        resultado = await ler_imagem(i, a)
        if not isinstance(resultado, tuple):
            return
        ext, data = resultado
        with db() as c:
            c.execute("INSERT OR REPLACE INTO mush_banner VALUES(?,?,?)", (i.guild_id, ext, data))
            c.execute("UPDATE loja SET banner='' WHERE g=?", (i.guild_id,))
        await atualizar(i, mostrar=True)


def admin(g):
    s = loja(g)
    v = discord.ui.View(timeout=300)

    async def novo(i):
        await i.response.send_modal(Form(g))

    async def painel(i):
        await i.response.send_modal(Form(g, painel=True))

    async def gerenciar(i):
        await abrir_lista(i, editar=True)

    async def enviar(i):
        await i.response.send_modal(EnviarBanner())

    async def remover_banner(i):
        from cogs.configbot import somente_admin
        if not somente_admin(i):
            return await aviso(i, "Acesso restrito.")
        with db() as c:
            c.execute("DELETE FROM mush_banner WHERE g=?", (g,))
            c.execute("UPDATE loja SET banner='' WHERE g=?", (g,))
        await atualizar(i)

    botao(v, "Enviar banner do PC", enviar, 1)
    botao(v, "Remover banner", remover_banner)
    async def novo_link(i):
        await i.response.send_modal(Form(g, link=True))

    async def novo_item(i):
        await i.response.send_modal(Form(g, tipo="item"))

    async def item_link(i):
        await i.response.send_modal(Form(g, tipo="item", link=True))

    async def itens(i):
        await abrir_lista(i, editar=True, tipo="item")

    async def retirar(i):
        await i.response.send_message(**lista_admin(g, retirar=True), ephemeral=True)

    async def renovar(i):
        await atualizar(i)

    botao(v, "Adicionar asa", novo, 3)
    botao(v, "Asa por link", novo_link)
    botao(v, "Asas e estoque", gerenciar, 1)
    botao(v, "Adicionar item", novo_item, 3)
    botao(v, "Fotos prontas do Mush", galeria, 1)
    botao(v, "Item por link", item_link)
    botao(v, "Itens e estoque", itens, 1)
    botao(v, "Retirar de venda", retirar, 4)
    botao(v, "Atualizar painel", renovar)
    async def configurar_link(i):
        from cogs.configbot import somente_admin
        if not somente_admin(i):
            return await aviso(i, "Acesso restrito.")
        await i.response.send_modal(ServidorMush(g))

    botao(v, "Editar painel e tickets", painel)
    botao(v, "Link do Mush", configurar_link, 1)
    for key, label in [
        ("catalogo", "Catálogo / Comprar"),
        ("pedidos", "Abrir tickets"),
    ]:

        async def mudar(i, k=key, on=1 - s[key]):
            with db() as c:
                c.execute(f"UPDATE loja SET {k}=? WHERE g=?", (on, g))
            await atualizar(i)

        botao(
            v,
            ("Desativar " if s[key] else "Ativar ") + label,
            mudar,
            4 if s[key] else 3,
        )
    return v



