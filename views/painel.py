import discord

from database.configuracoes import obter_configuracoes

from database.tickets import criar_ticket

from views.botoes import TicketButtons, SupportTicketButtons
import hashlib
import logging
import re
import time
from decimal import Decimal

import aiosqlite

from database import database, campany
from database.vip import obter_usos
from utils.calculos_robux import (
    calcular_grupo, calcular_desconto_vip, calcular_plus, calcular_gamepass,
    calcular_quantidade_gamepass, formatar_reais, formatar_robux,
)
from views.calculadora_metodos import criar_embed_resultado
from views.confirmar_pedido import ConfirmarPedido, _pedidos_em_abertura
from views import verificar_roblox as roblox
from views.tutorial_gamepass import TutorialGamepassView
from views.verificar_roblox import VerificarRobloxModal
from utils.ticket_support import enviar_pix_automatico, montar_mencoes_abertura, montar_overwrites_ticket


def criar_embed_ticket(
    usuario: discord.Member,
    categoria: str
):

    embed = discord.Embed(
        title="🎫 Ticket de Atendimento",
        description=(
            f"👤 **Cliente:** {usuario.mention}\n"
            f"📂 **Categoria:** {categoria}\n"
            f"📌 **Status:** 🟢 Aguardando atendimento\n"
            f"👮 **Atendente:** Nenhum"
        ),
        color=discord.Color.green()
    )

    if usuario.display_avatar:
        embed.set_thumbnail(
            url=usuario.display_avatar.url
        )

    embed.set_footer(
        text="Campany • Sistema de Tickets"
    )

    return embed


class AbrirTicket(discord.ui.View):

    def __init__(self, korblox_enabled: bool | None = None):
        super().__init__(timeout=None)

        # Quando Korblox estiver desativado, remove o botão dos novos painéis.
        # main.py registra a view sem argumentos para os cliques após reiniciar.
        # O comando /painel sempre passa um bool e nunca publica o botão de admin.
        if korblox_enabled is None:
            self.add_item(ConfirmarCupons())
        elif not korblox_enabled:
            for item in tuple(self.children):
                if getattr(item, "custom_id", None) == "comprar_korblox":
                    self.remove_item(item)
                    break

    async def criar_ticket(
        self,
        interaction: discord.Interaction,
        categoria_nome: str,
        metodo_compra: str = "Outro",
    ):

        config = await obter_configuracoes()
        categoria_id = int(config.get("category_tickets_id", 0) or 0)
        categoria = interaction.guild.get_channel(categoria_id)

        if categoria is None:
            return await interaction.response.send_message(
                "❌ Categoria de tickets não encontrada.",
                ephemeral=True
            )

        for canal in categoria.text_channels:

            if canal.topic == str(interaction.user.id):

                return await interaction.response.send_message(
                    f"❌ Você já possui um ticket aberto: {canal.mention}",
                    ephemeral=True
                )

        if not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message("❌ Não foi possível identificar seu membro no servidor.", ephemeral=True)

        overwrites = await montar_overwrites_ticket(interaction.guild, interaction.user, config)

        canal = await interaction.guild.create_text_channel(
            name=f"ticket-{interaction.user.name}",
            category=categoria,
            overwrites=overwrites,
            topic=str(interaction.user.id)
        )

        await criar_ticket(
            canal_id=canal.id,
            user_id=interaction.user.id,
            categoria=categoria_nome,
            robux=0,
            valor=0,
            vip=False,
            desconto=0,
            desconto_aplicado=False,
            metodo_compra=metodo_compra,
            robux_gamepass=0,
            vip_use_counted=False,
        )

        mencoes, allowed_mentions = montar_mencoes_abertura(interaction.guild, interaction.user, config)
        # Tickets de suporte recebem controles próprios de atendimento.
        # Os tickets de compra/Korblox/tutorial mantêm o fluxo comercial atual.
        ticket_view = (
            SupportTicketButtons()
            if "suporte" in categoria_nome.casefold()
            else TicketButtons()
        )

        await canal.send(
            content=mencoes,
            embed=criar_embed_ticket(interaction.user, categoria_nome),
            view=ticket_view,
            allowed_mentions=allowed_mentions,
        )
        await enviar_pix_automatico(canal, config, 0, metodo_compra)

        await interaction.response.send_message(
            f"✅ Ticket criado com sucesso: {canal.mention}",
            ephemeral=True
        )

    # ==========================
    # CALCULADORA
    # ==========================
    @discord.ui.button(
        label="Comprar/Calcular Robux",
        emoji="🧮",
        style=discord.ButtonStyle.gray,
        custom_id="calcular_robux"
    )
    async def calcular(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        await interaction.response.send_modal(QuantidadeGrupo())

    # ==========================
    # COMPRAR KORBLOX
    # ==========================
    @discord.ui.button(
        label="Comprar Korblox",
        emoji="👑",
        style=discord.ButtonStyle.blurple,
        custom_id="comprar_korblox"
    )
    async def comprar_korblox(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        # Bloqueia também painéis antigos que ainda tenham o botão visível.
        config = await obter_configuracoes()
        if not config.get("enabled_methods", {}).get("Korblox", True):
            return await interaction.response.send_message(
                "❌ A abertura de pedidos de Korblox está temporariamente desativada.",
                ephemeral=True,
            )

        await self.criar_ticket(
            interaction,
            "👑 Comprar Korblox",
            metodo_compra="Korblox",
        )

    # ==========================
    # TUTORIAL GAMEPASS
    # ==========================
    @discord.ui.button(
        label="Tutorial Gamepass",
        emoji="📚",
        style=discord.ButtonStyle.secondary,
        custom_id="tutorial_gamepass"
    )
    async def tutorial_gamepass(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        await interaction.response.send_message(
            "Escolha o tutorial do seu dispositivo:",
            view=TutorialGamepassView(),
            ephemeral=True,
        )

    # ==========================
    # SUPORTE
    # ==========================
    @discord.ui.button(
        label="Suporte Técnico",
        emoji="🛠️",
        style=discord.ButtonStyle.red,
        custom_id="suporte_tecnico",
        row=1
    )
    async def suporte(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        await self.criar_ticket(
            interaction,
            "🛠️ Suporte Técnico"
        )

    # ==========================
    # VERIFICAR DIAS NO ROBLOX
    # ==========================
    @discord.ui.button(
        label="Verificar dias no Roblox",
        emoji="📅",
        style=discord.ButtonStyle.primary,
        custom_id="verificar_dias_roblox",
        row=1
    )
    async def verificar_dias_roblox(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        await interaction.response.send_modal(VerificarRobloxModal())


log = logging.getLogger(__name__)
VALOR_CUPOM = Decimal("4.00")
em_abertura = _pedidos_em_abertura


def tem_vip(membro, config):
    cargo = int(config.get("vip_role_id") or 0)
    return any(r.id == cargo for r in getattr(membro, "roles", ()))


def preco(qtd, config, vip=False, cupons=0):
    if not 1 <= qtd <= 1_000_000 or not 0 <= cupons <= qtd // 1000 or (vip and cupons):
        raise ValueError("Confira a quantidade. VIP e cupom são opções separadas.")
    base = calcular_grupo(qtd, config)
    if vip:
        # Na tabela atual, cada milheiro VIP custa R$ 25. Preserva o percentual
        # configurado nas sobras e em futuras alterações de preço ou desconto.
        if calcular_grupo(1000, config) == 27 and Decimal(str(config["vip_discount_percent"])) == 7:
            blocos, resto = divmod(qtd, 1000)
            total = blocos * Decimal("25.00") + calcular_desconto_vip(calcular_grupo(resto, config), config)[1]
            desconto = base - total
        else:
            desconto, total = calcular_desconto_vip(base, config)
    else:
        desconto = cupons * VALOR_CUPOM
        total = base - desconto
    if total <= 0:
        raise ValueError("Valor inválido. Avise a administração.")
    return base, desconto, total


def loja_aberta(config):
    return config.get("enabled_methods", {}).get("Grupo", True)


def resumo_preco(qtd, valores, vip=False, cupons=0):
    base, desconto, total = valores
    embed = discord.Embed(title="🧮 Resultado da calculadora", color=discord.Color.blurple())
    embed.add_field(name="Modalidade", value="Grupo")
    embed.add_field(name="Robux que deseja receber", value=formatar_robux(qtd))
    if vip or cupons:
        embed.add_field(name="Preço normal", value=formatar_reais(base))
        nome = "👑 VIP" if vip else f"🎟️ Cupons ({cupons})"
        embed.add_field(name=nome, value=f"− {formatar_reais(desconto)}")
    embed.add_field(name="💰 Valor do pedido", value=f"**{formatar_reais(total)}**", inline=False)
    return embed


class Privada(discord.ui.View):
    def __init__(self, uid):
        super().__init__(timeout=300)
        self.uid = uid

    async def interaction_check(self, i):
        if i.user.id == self.uid:
            return True
        await i.response.send_message("Este cálculo pertence a outro cliente.", ephemeral=True)
        return False


class QuantidadeGrupo(discord.ui.Modal, title="Comprar/Calcular Robux"):
    quantidade = discord.ui.TextInput(label="Quantos Robux você deseja receber?",
                                      placeholder="Ex.: 1000 ou 1.000", max_length=9)

    async def on_submit(self, i):
        texto = self.quantidade.value.strip()
        if not re.fullmatch(r"[0-9]+|[0-9]{1,3}(?:[.][0-9]{3})+", texto):
            return await i.response.send_message("Digite um número inteiro, como 1000.", ephemeral=True)
        qtd = int(texto.replace(".", ""))
        if not 1 <= qtd <= 1_000_000:
            return await i.response.send_message("Escolha de 1 a 1.000.000 Robux.", ephemeral=True)
        await i.response.defer(ephemeral=True, thinking=True)
        await escolher_modalidade(i, qtd)


async def escolher_modalidade(i, qtd):
    embed = discord.Embed(
        title="🛒 Escolha como deseja comprar",
        description=f"Você deseja receber **{formatar_robux(qtd)} Robux**. Selecione uma modalidade para calcular o valor.",
        color=discord.Color.blurple(),
    )
    await i.edit_original_response(content=None, embed=embed, view=EscolherModalidade(i.user.id, qtd))


class EscolherModalidade(Privada):
    def __init__(self, uid, qtd):
        super().__init__(uid)
        self.qtd = qtd

    @discord.ui.button(label="Comprar por Grupo", emoji="👥", style=discord.ButtonStyle.success)
    async def grupo(self, i, button):
        await i.response.defer()
        await oferecer(i, self.qtd)

    @discord.ui.button(label="Comprar via Plus", emoji="⭐", style=discord.ButtonStyle.primary)
    async def plus(self, i, button):
        await self.calcular(i, "Plus")

    @discord.ui.button(label="Comprar via Gamepass", emoji="🎮", style=discord.ButtonStyle.primary)
    async def gamepass(self, i, button):
        await self.calcular(i, "Gamepass")

    async def calcular(self, i, metodo):
        await i.response.defer()
        cfg = await obter_configuracoes()
        robux_gamepass = 0
        if metodo == "Plus":
            total = calcular_plus(self.qtd, cfg)
        else:
            total = calcular_gamepass(self.qtd, cfg)
            robux_gamepass = calcular_quantidade_gamepass(self.qtd, cfg)
        embed = criar_embed_resultado(
            metodo, self.qtd, float(total), robux_gamepass=robux_gamepass, config=cfg,
        )
        view = RevisarOutraModalidade(
            robux=self.qtd, valor=total, vip=False, desconto_aplicado=False,
            metodo=metodo, robux_gamepass=robux_gamepass, uid=self.uid,
        )
        if not cfg.get("enabled_methods", {}).get(metodo, True):
            view.confirmar.disabled = True
        await i.edit_original_response(content=None, embed=embed, view=view)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.danger)
    async def cancelar(self, i, button):
        await i.response.edit_message(content="Pedido cancelado.", embed=None, view=None)


class RevisarOutraModalidade(ConfirmarPedido):
    def __init__(self, *, uid, **kwargs):
        super().__init__(**kwargs)
        self.uid = uid

    async def interaction_check(self, i):
        if i.user.id == self.uid:
            return True
        await i.response.send_message("Este cálculo pertence a outro cliente.", ephemeral=True)
        return False

    @discord.ui.button(label="Voltar")
    async def voltar(self, i, button):
        if self._finalizado or (i.guild_id, i.user.id) in em_abertura:
            return await i.response.send_message("Pedido já processado.", ephemeral=True)
        self._finalizado = True
        await i.response.defer()
        await escolher_modalidade(i, self.robux)


async def oferecer(i, qtd):
    config = await obter_configuracoes()
    vip = tem_vip(i.user, config)
    limite = int(config.get("vip_uses_per_month", 2))
    usos = await obter_usos(i.user.id) if vip else 0
    try:
        valores = preco(qtd, config)
    except ValueError as e:
        return await i.edit_original_response(content=str(e), embed=None, view=None)
    embed = resumo_preco(qtd, valores)
    valor_vip = None
    if vip:
        try:
            valor_vip = preco(qtd, config, vip=True)[2]
        except ValueError:
            pass
    if vip and valor_vip is not None:
        embed.add_field(name="👑 Benefício VIP", value=f"{usos}/{limite} usos neste mês • com VIP: **{formatar_reais(valor_vip)}**", inline=False)
    maximo = qtd // 1000
    texto = (f"R$ 4,00 por cupom • até **{maximo}** neste pedido." if maximo else
             "Disponível a partir de 1.000 Robux.")
    embed.add_field(name="🎟️ Cupons", value=texto, inline=False)
    embed.set_footer(text="Escolha uma opção para ver o total. VIP e cupom não se somam." if loja_aberta(config)
                     else "Pedidos por Grupo fechados. Você pode simular os descontos.")
    view = Opcoes(i.user.id, qtd, vip and valor_vip is not None, usos >= limite)
    await i.edit_original_response(content=None, embed=embed, view=view)


class Opcoes(Privada):
    def __init__(self, uid, qtd, vip, esgotado):
        super().__init__(uid)
        self.qtd = qtd
        if not vip:
            self.remove_item(self.vip)
            self.normal.label = "Pagar valor normal"
        elif esgotado:
            self.vip.disabled = True
            self.vip.label = "Limite VIP atingido"
        self.cupom.disabled = qtd < 1000

    @discord.ui.button(label="SIM, USAR DESCONTO VIP", emoji="👑", style=discord.ButtonStyle.success)
    async def vip(self, i, button):
        await simular(i, self.qtd, vip=True)

    @discord.ui.button(label="NÃO, PAGAR VALOR NORMAL", style=discord.ButtonStyle.secondary)
    async def normal(self, i, button):
        await simular(i, self.qtd)

    @discord.ui.button(label="Usar cupom", emoji="🎟️", style=discord.ButtonStyle.primary)
    async def cupom(self, i, button):
        await i.response.send_modal(QuantidadeCupons(self.qtd))

    @discord.ui.button(label="Voltar")
    async def voltar(self, i, button):
        await i.response.defer()
        await escolher_modalidade(i, self.qtd)


class QuantidadeCupons(discord.ui.Modal, title="Usar cupom"):
    numero = discord.ui.TextInput(label="Quantos cupons deseja usar?", max_length=4)

    def __init__(self, qtd):
        super().__init__()
        self.qtd = qtd
        self.numero.placeholder = f"De 1 a {qtd // 1000} • R$ 4,00 por cupom"

    async def on_submit(self, i):
        n = self.numero.value.strip()
        if not n.isdecimal() or not 1 <= int(n) <= self.qtd // 1000:
            return await i.response.send_message("Escolha até um cupom por mil Robux completos.", ephemeral=True)
        await simular(i, self.qtd, cupons=int(n))


async def simular(i, qtd, vip=False, cupons=0):
    await i.response.defer()
    cfg = await obter_configuracoes()
    if vip and (not tem_vip(i.user, cfg) or await obter_usos(i.user.id) >= int(cfg["vip_uses_per_month"])):
        return await oferecer(i, qtd)
    try:
        valores = preco(qtd, cfg, vip, cupons)
    except ValueError as e:
        return await i.followup.send(str(e), ephemeral=True)
    embed = resumo_preco(qtd, valores, vip, cupons)
    if cupons:
        embed.add_field(name="Conferência manual", value="A equipe vai conferir os códigos no ticket. O desconto só será confirmado em **Usou cupom**.", inline=False)
    if vip:
        embed.set_footer(text="O uso VIP só será contado na abertura do ticket.")
    view = Revisar(i.user.id, qtd, vip, cupons, valores)
    if not loja_aberta(cfg):
        view.verificar.disabled = True
        embed.set_footer(text="A loja está fechada para pedidos por Grupo. Esta é uma simulação.")
    await i.edit_original_response(content=None, embed=embed, view=view)


class Revisar(Privada):
    def __init__(self, uid, qtd, vip, cupons, valores):
        super().__init__(uid)
        self.qtd, self.vip, self.cupons, self.valores = qtd, vip, cupons, valores
        self.concluido = False

    @discord.ui.button(label="Confirmar pedido", emoji="✅", style=discord.ButtonStyle.success)
    async def verificar(self, i, button):
        await i.response.send_modal(Nick(self))

    @discord.ui.button(label="Voltar")
    async def voltar(self, i, button):
        await i.response.defer()
        await oferecer(i, self.qtd)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.danger)
    async def cancelar(self, i, button):
        if self.concluido or (i.guild_id, i.user.id) in em_abertura:
            return await i.response.send_message("Pedido já processado.", ephemeral=True)
        self.concluido = True
        await i.response.edit_message(content="Pedido cancelado. Nenhum desconto foi usado.", embed=None, view=None)


async def validar_comunidades(uid, nome):
    rid, nick = await roblox.buscar_id_roblox(nome)
    if not rid:
        raise ValueError("Usuário não encontrado. Use o nome da conta, sem @.")
    anterior = await campany.vinculo(roblox.SERVIDOR, uid)
    if anterior and anterior["roblox_id"] != rid:
        anterior = None
    dados = await roblox.consultar(rid)
    agora = time.time()
    datas = roblox.entradas(dados, anterior, agora)
    linhas, faltam = [], []
    elegivel = False
    for gid, ts in datas.items():
        nome_grupo = roblox.COMUNIDADES[gid]
        if ts is None:
            faltam.append(gid)
            linhas.append(f"{nome_grupo} • ainda não entrou")
        else:
            dias = max(0, int((agora - ts) // 86400))
            elegivel |= dias >= 15
            linhas.append(f"{nome_grupo} • {dias} dia(s)")
    if not elegivel:
        linhas.append("É preciso ter pelo menos 15 dias "
                      "em uma das comunidades. Entre nas duas pelos links abaixo e aguarde o prazo.")
        linhas.extend(f"[Entrar em {nome}]({roblox.LINKS[gid]})" for gid, nome in roblox.COMUNIDADES.items())
    elif faltam:
        linhas.append("Você já pode comprar. Entre também na outra comunidade: " + ", ".join(
            f"[{roblox.COMUNIDADES[g]}]({roblox.LINKS[g]})" for g in faltam) + ".")
    return rid, nick, "\n".join(linhas), elegivel, bool(faltam)


class Nick(discord.ui.Modal, title="Verificar comunidades"):
    nome = discord.ui.TextInput(label="Seu usuário do Roblox", placeholder="Nome da conta, sem @",
                               min_length=3, max_length=21)

    def __init__(self, pedido):
        super().__init__()
        self.pedido = pedido

    async def on_submit(self, i):
        await i.response.defer()
        p = self.pedido
        if i.user.id != p.uid or p.concluido:
            return await i.followup.send("Pedido indisponível.", ephemeral=True)
        try:
            info = await validar_comunidades(p.uid, self.nome.value.strip().lstrip("@"))
        except ValueError as e:
            return await i.followup.send(str(e), ephemeral=True)
        except Exception:
            log.exception("Consulta de comunidades indisponível")
            return await i.followup.send("Não consegui verificar as comunidades. Tente novamente.", ephemeral=True)
        rid, nick, situacao, ok, _ = info
        if not ok:
            embed = discord.Embed(title="Você ainda não pode comprar por Grupo",
                description=f"**{discord.utils.escape_markdown(nick)}**\n{situacao}", color=discord.Color.orange())
            embed.set_footer(text="Nenhum ticket foi aberto. Nenhum desconto foi consumido.")
            p.verificar.label = "Verificar novamente"
            return await i.edit_original_response(content=None, embed=embed, view=p)
        await abrir_pedido(i, p, info)


async def criar_pedido_cupom(guild, canal, uid, rid, qtd, total, n):
    """Registra uma intenção. Sem resgate e sem PIX até a validação manual."""
    if not 1 <= n <= qtd // 1000 or total <= 0:
        raise ValueError("Quantidade inválida.")
    async with aiosqlite.connect(database.DATABASE, timeout=10) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("""CREATE TABLE IF NOT EXISTS pedidos_cupom (
            canal INTEGER PRIMARY KEY, guild INTEGER NOT NULL, usuario INTEGER NOT NULL,
            roblox INTEGER NOT NULL, quantidade INTEGER NOT NULL, confirmado_por INTEGER,
            confirmado_em INTEGER)""")
        await db.execute("""CREATE TABLE IF NOT EXISTS codigos_cupom (
            guild INTEGER NOT NULL, codigo TEXT NOT NULL, canal INTEGER NOT NULL,
            resgate INTEGER NOT NULL, PRIMARY KEY(guild,codigo))""")
        await db.execute("""INSERT INTO tickets(canal_id,user_id,categoria,robux,valor,vip,
            desconto,desconto_aplicado,status,criado_em,metodo_compra,robux_gamepass,vip_use_counted)
            VALUES(?,?,'🛒 Compra de Robux',?,?,0,0,0,'Aguardando',datetime('now','localtime'),'Grupo',0,0)""",
            (canal, uid, qtd, float(total + n * VALOR_CUPOM)))
        await db.execute("""INSERT INTO pedidos_cupom(canal,guild,usuario,roblox,quantidade)
                            VALUES(?,?,?,?,?)""", (canal, guild, uid, rid, n))
        await db.commit()


async def confirmar_codigos(guild, canal, admin, texto):
    # O admin verifica a origem no mapa antes da confirmação. Nunca gravar os códigos em claro.
    codigos = [s.strip().upper() for s in re.split(r"[,;\s]+", texto.strip()) if s]
    if not codigos or len(set(codigos)) != len(codigos):
        raise ValueError("Confira os códigos. Não repita o mesmo cupom.")
    async with aiosqlite.connect(database.DATABASE, timeout=10) as db:
        await db.execute("BEGIN IMMEDIATE")
        pedido = await (await db.execute("""SELECT p.usuario,p.quantidade,t.valor,t.robux
            FROM pedidos_cupom p JOIN tickets t ON t.canal_id=p.canal AND t.user_id=p.usuario
            WHERE p.canal=? AND p.guild=? AND p.confirmado_por IS NULL AND t.fechar_em IS NULL
            AND t.status='Aguardando' AND t.metodo_compra='Grupo' AND t.desconto_aplicado=0
            AND NOT EXISTS(SELECT 1 FROM vendas WHERE ticket_id=p.canal)""", (canal, guild))).fetchone()
        if not pedido:
            raise ValueError("Pedido já confirmado ou indisponível. Nenhum novo uso foi registrado.")
        uid, n, base, qtd = pedido
        if n != len(codigos) or n > qtd // 1000:
            raise ValueError(f"Este pedido requer exatamente {n} código(s) diferente(s).")
        agora = int(time.time())
        for codigo in codigos:
            chave = hashlib.sha256(codigo.encode()).hexdigest()
            resgate = await db.execute("""INSERT INTO resgates_cupom(guild_id,discord_id,instante)
                                          VALUES(?,?,?)""", (guild, uid, agora))
            inserido = await db.execute("""INSERT OR IGNORE INTO codigos_cupom VALUES(?,?,?,?)""",
                                        (guild, chave, canal, resgate.lastrowid))
            if not inserido.rowcount:
                raise ValueError("Um dos códigos já foi utilizado. Nenhum novo uso foi registrado.")
        desconto = n * VALOR_CUPOM
        total = Decimal(str(base)) - desconto
        if total <= 0:
            raise ValueError("Valor do pedido inválido.")
        await db.execute("UPDATE pedidos_cupom SET confirmado_por=?,confirmado_em=? WHERE canal=?",
                         (admin, agora, canal))
        await db.execute("""UPDATE tickets SET valor=?, desconto=?, staff_id=?, status='Em Atendimento'
                            WHERE canal_id=?""", (float(total), float(desconto), admin, canal))
        await db.commit()
        return n, total


def administrador(i):
    from cogs.configbot import somente_admin
    return somente_admin(i)


class ConfirmarCupons(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Usou cupom", emoji="🎟️", style=discord.ButtonStyle.success,
                         custom_id="campany:pedido:validar_cupons", row=2)

    async def callback(self, i):
        if not administrador(i):
            return await i.response.send_message("Somente administradores podem confirmar cupons.", ephemeral=True)
        await i.response.send_modal(Codigos(i.message))


class Codigos(discord.ui.Modal, title="Usou cupom • confirmação do admin"):
    codigos = discord.ui.TextInput(label="Códigos já conferidos no mapa",
        placeholder="Um por linha. Enviar confirma o uso definitivo.", style=discord.TextStyle.paragraph,
        max_length=4000)

    def __init__(self, mensagem):
        super().__init__()
        self.mensagem = mensagem

    async def on_submit(self, i):
        if not administrador(i) or i.channel_id != self.mensagem.channel.id:
            return await i.response.send_message("Confirmação não autorizada.", ephemeral=True)
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            n, total = await confirmar_codigos(i.guild_id, i.channel_id, i.user.id, self.codigos.value)
        except ValueError as e:
            return await i.edit_original_response(content=str(e))
        except Exception:
            log.exception("Falha ao confirmar cupons no canal %s", i.channel_id)
            return await i.edit_original_response(content="Falha na confirmação. Confira o pedido antes de repetir.")
        controles = TicketButtons()
        controles.remove_item(controles.usar_vip)
        controles.remove_item(controles.assumir)
        embed = self.mensagem.embeds[0].copy()
        embed.description = f"🎟️ **{n} cupom(ns) confirmado(s)** por {i.user.mention}."
        embed.title = "🎫 Pedido de Robux • cupom confirmado"
        try:
            try:
                await self.mensagem.edit(embed=embed, view=controles)
            except discord.HTTPException:
                await i.channel.send(embed=embed, view=controles)
            await enviar_pix_automatico(i.channel, await obter_configuracoes(), float(total), "Grupo")
        except Exception:
            log.exception("Falha após confirmar cupons no canal %s", i.channel_id)
            return await i.edit_original_response(content=f"Uso salvo. Confira o ticket e envie o PIX manualmente por {formatar_reais(total)} se necessário.")
        await i.edit_original_response(content=f"Confirmados {n} cupom(ns). Total de {formatar_reais(total)}.")


def controles_pendentes():
    view = discord.ui.View(timeout=None)
    view.add_item(ConfirmarCupons())
    view.add_item(TicketButtons().nao_cliente)
    return view


async def abrir_pedido(i, p, info):
    chave = (i.guild_id, i.user.id)
    if i.user.id != p.uid or p.concluido or chave in em_abertura or not info[3]:
        return await i.followup.send("Este pedido está indisponível.", ephemeral=True)
    em_abertura.add(chave)
    canal = None
    salvo = False
    try:
        cfg = await obter_configuracoes()
        if not loja_aberta(cfg):
            return await i.followup.send("Pedidos por Grupo fechados. Nenhum uso foi gasto.", ephemeral=True)
        if p.valores != preco(p.qtd, cfg, p.vip, p.cupons):
            return await i.followup.send("A tabela mudou. Refaça o cálculo para conferir o preço.", ephemeral=True)
        limite = int(cfg["vip_uses_per_month"])
        if p.vip and (not tem_vip(i.user, cfg) or await obter_usos(p.uid) >= limite):
            return await i.followup.send("VIP indisponível. Refaça o cálculo sem VIP.", ephemeral=True)
        categoria = i.guild.get_channel(int(cfg.get("category_tickets_id") or 0))
        if not isinstance(categoria, discord.CategoryChannel):
            return await i.followup.send("Categoria de tickets indisponível. Avise a equipe.", ephemeral=True)
        for existente in categoria.text_channels:
            if existente.topic == str(p.uid):
                return await i.followup.send(f"Você já tem um ticket aberto em {existente.mention}.", ephemeral=True)
        rid, nick, situacao, _, faltam = info
        permissoes = await montar_overwrites_ticket(i.guild, i.user, cfg)
        canal = await i.guild.create_text_channel(name=f"pedido-{i.user.name}"[:90], category=categoria,
                                                   overwrites=permissoes, topic=str(p.uid))
        base, desconto, total = p.valores
        if p.cupons:
            await criar_pedido_cupom(i.guild_id, canal.id, p.uid, rid, p.qtd, total, p.cupons)
            salvo = True
        else:
            salvo = await criar_ticket(canal_id=canal.id, user_id=p.uid, categoria="🛒 Compra de Robux",
                robux=p.qtd, valor=float(total), vip=tem_vip(i.user, cfg), desconto=float(desconto),
                desconto_aplicado=p.vip, metodo_compra="Grupo", limite_vip=limite)
        if not salvo:
            await canal.delete(reason="Limite VIP atingido")
            return await i.followup.send("Limite de usos VIP atingido. Refaça o cálculo.", ephemeral=True)
        p.concluido = True
        embed = resumo_preco(p.qtd, p.valores, p.vip, p.cupons)
        embed.title = "🎫 Pedido de Robux por Grupo"
        embed.description = "📌 **Status:** 🟢 Aguardando atendimento\n👮 **Atendente:** Nenhum"
        embed.add_field(name="Cliente", value=i.user.mention)
        embed.add_field(name="Roblox", value=f"[{discord.utils.escape_markdown(nick)}](https://www.roblox.com/users/{rid}/profile)")
        embed.add_field(name="Comunidades", value=situacao, inline=False)
        if p.cupons:
            embed.title += " • aguardando validação"
            embed.description = ("O valor com desconto depende da conferência dos códigos pelo administrador. "
                                 "Aguarde a confirmação em **Usou cupom** antes de pagar.")
            controles = controles_pendentes()
        else:
            controles = TicketButtons(vip_aplicado=p.vip)
        mencoes, allowed = montar_mencoes_abertura(i.guild, i.user, cfg)
        await canal.send(content=mencoes, embed=embed, view=controles, allowed_mentions=allowed)
        if not p.cupons:
            await enviar_pix_automatico(canal, cfg, float(total), "Grupo")
        aviso = f"✅ Pedido aberto em {canal.mention}."
        if faltam:
            aviso += "\n" + situacao
        await i.edit_original_response(content=aviso, embed=None, view=None)
    except Exception:
        log.exception("Erro ao abrir pedido de Grupo")
        if canal and not salvo:
            try:
                await canal.delete(reason="Pedido não registrado")
            except discord.HTTPException:
                log.exception("Falha ao remover canal sem pedido")
        erro = (f"Pedido registrado em {canal.mention}. Peça ajuda à equipe para conferir as instruções."
                if salvo else "Não consegui abrir o pedido. Tente novamente.")
        await i.followup.send(erro, ephemeral=True)
    finally:
        em_abertura.discard(chave)
