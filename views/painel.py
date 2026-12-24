import discord

from database.configuracoes import obter_configuracoes

from database.tickets import criar_ticket

from views.botoes import TicketButtons, SupportTicketButtons
from views.calculadora_metodos import MetodoCompraView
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

    def __init__(self, korblox_enabled: bool = True):
        super().__init__(timeout=None)

        # Quando Korblox estiver desativado, remove o botão dos novos painéis.
        if not korblox_enabled:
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
        await interaction.response.send_message(
            "Escolha uma modalidade para calcular o valor dos Robux. Se os pedidos dessa modalidade estiverem ativados, você também poderá confirmar a compra:",
            view=MetodoCompraView(),
            ephemeral=True,
        )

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

    @discord.ui.button(label="Resgatar cupom", emoji="🎟️", style=discord.ButtonStyle.secondary,
                       custom_id="campany:cupom", row=1, disabled=True)
    async def cupom(self, interaction, button):
        await interaction.response.send_message("O resgate de cupons ainda não está disponível.", ephemeral=True)
