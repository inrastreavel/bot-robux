import io
import sqlite3, re, discord, logging
from contextlib import contextmanager
from database.database import DATABASE
from database.configuracoes import obter_configuracoes
from database.tickets import criar_ticket, registrar_fechamento
from utils.permissions import is_staff
from utils.ticket_support import (
    montar_overwrites_ticket,
    montar_mencoes_abertura,
    enviar_pix_automatico,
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
 CREATE TABLE IF NOT EXISTS mush_fotos(asa INTEGER PRIMARY KEY, dados BLOB NOT NULL);
 CREATE TABLE IF NOT EXISTS mush_banner(g INTEGER PRIMARY KEY, ext TEXT, dados BLOB);
 CREATE TABLE IF NOT EXISTS loja(g INTEGER PRIMARY KEY,catalogo INTEGER DEFAULT 1,pedidos INTEGER DEFAULT 1,titulo TEXT DEFAULT '🪽 Asas Mush',texto TEXT DEFAULT 'Confira os preços e escolha sua asa no catálogo.',banner TEXT DEFAULT '',categoria INTEGER DEFAULT 0,cargos TEXT DEFAULT '');
 CREATE TABLE IF NOT EXISTS asas(id INTEGER PRIMARY KEY AUTOINCREMENT,g INTEGER,nome TEXT,preco INTEGER,foto TEXT,q INTEGER CHECK(q>=0),emoji TEXT,ativa INTEGER DEFAULT 1,rev INTEGER DEFAULT 0);
 CREATE TABLE IF NOT EXISTS reservas(canal INTEGER PRIMARY KEY,g INTEGER,cliente INTEGER,asa INTEGER,estado TEXT DEFAULT 'aberto');
 CREATE UNIQUE INDEX IF NOT EXISTS uma_reserva ON reservas(g,cliente) WHERE estado='aberto';
 CREATE TABLE IF NOT EXISTS paineis(g INTEGER,canal INTEGER,msg INTEGER PRIMARY KEY);
 """)


def loja(g):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO loja(g) VALUES(?)", (g,))
        return c.execute("SELECT * FROM loja WHERE g=?", (g,)).fetchone()


def item(g, k):
    with db() as c:
        return c.execute("SELECT * FROM asas WHERE g=? AND id=?", (g, k)).fetchone()


def reservar(g, u, ch, a):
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
            "INSERT INTO reservas(canal,g,cliente,asa) VALUES(?,?,?,?)",
            (ch, g, u, a["id"]),
        )
        return True


def encerrar(ch, cancelar):
    with db() as c:
        if not c.execute(
            "UPDATE reservas SET estado=? WHERE canal=? AND estado='aberto'",
            ("cancelado" if cancelar else "entregue", ch),
        ).rowcount:
            return False
        if cancelar:
            c.execute(
                "UPDATE asas SET q=q+1,rev=rev+1 WHERE id=(SELECT asa FROM reservas WHERE canal=?)",
                (ch,),
            )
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


def reduzir(dados):
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(dados)) as im:
        if im.width * im.height > 20000000:
            raise ValueError("Imagem grande demais para a miniatura")
        img = ImageOps.exif_transpose(im).convert("RGBA")
        box = img.getchannel("A").getbbox()
        if not box:
            raise ValueError("Imagem transparente")
        img = ImageOps.contain(img.crop(box), (128, 128), Image.Resampling.LANCZOS)
        base = Image.new("RGBA", (128, 128))
        base.alpha_composite(img, ((128-img.width)//2, (128-img.height)//2))
        out = io.BytesIO()
        base.save(out, "PNG")
        return out.getvalue()


def nome_icone(a):
    m = re.fullmatch(r"attachment://asa_([0-9]+)[.][a-z]+", a["foto"] or "")
    return "mushfoto_" + m[1] if m else None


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
        em = _icones.pop(name, None)
        if em:
            try:
                await em.delete()
            except discord.HTTPException:
                log.warning("Miniatura antiga mantida no Discord: %s", name)


async def abrir_lista(i, editar=False):
    await i.response.defer(ephemeral=True, thinking=True)
    await sincronizar(i.client, i.guild_id)
    await i.followup.send(**lista(i.guild_id, editar=editar), ephemeral=True)


class Painel(discord.ui.View):
    def __init__(self, on=True):
        super().__init__(timeout=None)
        self.abrir.disabled = not on

    @discord.ui.button(label="Catálogo / Comprar", emoji="🛒", custom_id="mush:abrir")
    async def abrir(self, i, b):
        if not loja(i.guild_id)["catalogo"]:
            return await aviso(i, "Catálogo desativado.")
        await abrir_lista(i)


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


def lista(g, p=0, editar=False):
    s = loja(g)
    if not editar and not s["catalogo"]:
        return dict(content="Catálogo fechado.", embed=None, view=None)
    with db() as c:
        rows = c.execute(
            "SELECT * FROM asas WHERE g=? AND (ativa OR ?) ORDER BY id", (g, editar)
        ).fetchall()
    if not rows:
        return dict(
            content="Nenhuma asa cadastrada ou disponível.", embed=None, view=None
        )
    p = min(p, (len(rows) - 1) // 25)
    v = discord.ui.View(timeout=300)
    sel = discord.ui.Select(
        placeholder="Escolha seu item",
        options=[
            discord.SelectOption(
                label=a["nome"],
                description=f"{preco(a)} · {estoque(a)}"
                + ("" if a["ativa"] else " · Oculta"),
                value=str(a["id"]),
                emoji=_icones.get(nome_icone(a)) or a["emoji"] or "🪽",
            )
            for a in rows[p * 25 : p * 25 + 25]
        ],
    )

    async def escolher(i):
        a = item(g, int(sel.values[0]))
        if not a:
            return await aviso(i, "Item removido.")
        if editar:
            return await detalhes(i, a)
        cfg = loja(g)
        if not cfg["catalogo"] or not a["ativa"]:
            return await aviso(i, "Item indisponível.")
        ok = bool(cfg["pedidos"] and a["q"])
        w = discord.ui.View(timeout=180)

        async def sim(j):
            await comprar(j, a)

        async def nao(j):
            await j.response.edit_message(
                content="Compra cancelada.", attachments=[], embed=None, view=None
            )

        async def voltar(j):
            await j.response.edit_message(attachments=[], **lista(g, p))

        botao(w, "Confirmar compra", sim, 3, not ok)
        botao(w, "Cancelar", nao, 4)
        botao(w, "Voltar", voltar)
        await i.response.edit_message(
            content=None,
            embed=card(
                a,
                estoque(a)
                + (" · Confirmar compra?" if ok else " · Compra indisponível"),
            ),
            view=w, **foto(a),
        )

    sel.callback = escolher
    v.add_item(sel)

    async def anterior(i):
        await i.response.edit_message(**lista(g, p - 1, editar))

    async def proxima(i):
        await i.response.edit_message(**lista(g, p + 1, editar))

    if p:
        botao(v, "Anterior", anterior)
    if len(rows) > (p + 1) * 25:
        botao(v, "Próxima", proxima)
    return dict(
        content=(
            "Gerenciar asas"
            if editar
            else (
                "Escolha sua asa"
                if s["pedidos"]
                else "Apenas consulta · Pedidos pausados"
            )
        )
        + f" · Página {p+1}/{(len(rows)+24)//25}",
        embed=None,
        view=v,
    )


class Equipe(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def interaction_check(self, i):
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


async def finalizar(i, cancelar):
    if not encerrar(i.channel_id, cancelar):
        return await aviso(i, "Pedido já encerrado.")
    await i.response.edit_message(
        content=(
            "Pedido cancelado. Unidade devolvida." if cancelar else "Entrega concluída."
        ),
        view=None,
    )
    await registrar_fechamento(i.channel_id, i.user.id)
    try:
        await i.channel.edit(name="fechado-" + i.channel.name[:90])
    except discord.HTTPException:
        pass


async def comprar(i, a):
    await i.response.defer()
    g = i.guild_id
    cfg = dict(await obter_configuracoes())
    s = loja(g)
    if s["cargos"]:
        cfg["ticket_role_ids"] = [int(x) for x in s["cargos"].split()]
    cat = i.guild.get_channel(
        s["categoria"] or int(cfg.get("category_tickets_id") or 0)
    )

    async def fim(t):
        await i.edit_original_response(content=t, attachments=[], embed=None, view=None)

    if not isinstance(cat, discord.CategoryChannel):
        return await fim("A equipe precisa configurar a categoria dos tickets.")
    with db() as c:
        r = c.execute(
            "SELECT canal FROM reservas WHERE g=? AND cliente=? AND estado='aberto'",
            (g, i.user.id),
        ).fetchone()
    if r:
        return await fim(f"Você já tem um pedido aberto em <#{r[0]}>.")
    if not s["catalogo"] or not s["pedidos"]:
        return await fim("Pedidos pausados.")
    ch = None
    try:
        perms = await montar_overwrites_ticket(i.guild, i.user, cfg)
        ch = await i.guild.create_text_channel(
            name=f"asas-{i.user.id}",
            category=cat,
            overwrites=perms,
            topic=f"Mush {i.user.id}",
        )
        if not reservar(g, i.user.id, ch.id, a):
            await ch.delete()
            return await fim(
                "Pedido indisponível ou já aberto. Consulte o catálogo novamente."
            )
        await criar_ticket(
            ch.id, i.user.id, "Asas Mush", 0, a["preco"] / 100, False, 0, False, "Mush"
        )
        mentions, allow = montar_mencoes_abertura(i.guild, i.user, cfg)
        await ch.send(
            mentions,
            embed=card(
                a, "Envie o comprovante neste ticket. A equipe confirmará a entrega."
            ),
            view=Equipe(), **foto(a, envio=True),
            allowed_mentions=allow,
        )
    except Exception:
        log.exception("Erro ao abrir pedido Mush")
        if ch:
            encerrar(ch.id, True)
            try:
                await ch.delete()
            except discord.HTTPException:
                pass
        return await fim(
            "Falha ao abrir o ticket. Nenhuma unidade foi descontada. Avise a equipe."
        )
    try:
        await enviar_pix_automatico(ch, cfg, a["preco"] / 100, "Mush")
    except Exception:
        log.exception("Falha no envio do PIX")
    await fim(f"Uma unidade reservada. Acesse {ch.mention}.")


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


class Form(discord.ui.Modal):
    def __init__(self, g, a=None, painel=False, link=False):
        super().__init__(
            title="Editar painel" if painel else "Editar asa" if a else "Adicionar asa"
        )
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
                ("Nome", a["nome"] if a else "", 80),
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
            if self.upload and n == 2:
                self.imagem = discord.ui.FileUpload(min_values=0 if a else 1, max_values=1, required=not a)
                self.add_item(discord.ui.Label(
                    text="Foto da asa",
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
        nome, val, url, num, extra = [x.component.value.strip() if isinstance(x.component, discord.ui.TextInput) else "" for x in self.children]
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
        if extra:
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
        if self.upload:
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
            if self.a:
                ok = c.execute(
                    "UPDATE asas SET nome=?,preco=?,foto=?,q=?,emoji=?,rev=rev+1 WHERE g=? AND id=? AND rev=?",
                    dados + (self.a["id"], self.a["rev"]),
                ).rowcount
            else:
                cursor = c.execute(
                    "INSERT INTO asas(nome,preco,foto,q,emoji,g) VALUES(?,?,?,?,?,?)",
                    dados,
                )
                ok = cursor.rowcount
            if ok:
                key = self.a["id"] if self.a else cursor.lastrowid
                if data is not None:
                    c.execute("INSERT OR REPLACE INTO mush_fotos VALUES(?,?)", (key, data))
                elif not self.upload:
                    c.execute("DELETE FROM mush_fotos WHERE asa=?", (key,))
        if ok and self.a and url != self.a["foto"]:
            asyncio.create_task(descartar(self.a))
        if ok and data is not None:
            await sincronizar(i.client, g)
        await aviso(
            i,
            (
                f"Asa salva com {num} unidade(s) disponíveis."
                if ok
                else "O estoque ou cadastro mudou. Abra a edição novamente."
            ),
        )


async def detalhes(i, a):
    g = i.guild_id
    k = a["id"]
    v = discord.ui.View(timeout=240)

    async def editar(j):
        await j.response.send_modal(Form(g, item(g, k)))

    async def toggle(j):
        with db() as c:
            c.execute("UPDATE asas SET ativa=1-ativa,rev=rev+1 WHERE id=?", (k,))
        await detalhes(j, item(g, k))

    async def remover(j):
        w = discord.ui.View(timeout=60)

        async def excluir(h):
            with db() as c:
                ok = c.execute(
                    "DELETE FROM asas WHERE id=? AND NOT EXISTS(SELECT 1 FROM reservas WHERE asa=? AND estado='aberto')",
                    (k, k),
                ).rowcount
                if ok:
                    c.execute("DELETE FROM mush_fotos WHERE asa=?", (k,))
            if ok:
                asyncio.create_task(descartar(a))
            await h.response.edit_message(attachments=[],
                content=(
                    "Asa removida." if ok else "Resolva as reservas antes de remover."
                ),
                view=None,
                embed=None,
            )

        botao(w, "Confirmar exclusão", excluir, 4)
        await j.response.edit_message(content="Remover esta asa?", view=w)

    async def por_link(j):
        await j.response.send_modal(Form(g, item(g, k), link=True))

    botao(v, "Editar foto / Estoque", editar, 1)
    botao(v, "Usar link de foto", por_link)
    botao(v, "Ocultar" if a["ativa"] else "Exibir", toggle)
    botao(v, "Remover", remover, 4)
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

    botao(v, "Adicionar asa", novo, 3)
    botao(v, "Adicionar por link", novo_link)
    botao(v, "Asas e estoque", gerenciar, 1)
    botao(v, "Editar painel e tickets", painel)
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



