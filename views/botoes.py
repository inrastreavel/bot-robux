import asyncio
import discord
from decimal import Decimal


from utils.permissions import is_staff

from views.modal_venda import RegistrarVenda
from views.avaliacao import AvaliacaoView

from database.vip import obter_usos
from database.configuracoes import obter_configuracoes
from database.tickets import aplicar_desconto_vip_ticket_atomic
from utils.calculos_robux import calcular_desconto_vip, formatar_reais
from utils.ticket_support import enviar_pix_automatico
from database.tickets import (
    assumir_ticket,
    buscar_ticket,
    fechar_ticket,
    registrar_fechamento,
    atualizar_valores_ticket,
    atualizar_status_ticket,
)


async def _buscar_cliente(guild: discord.Guild, cliente_id: int):
    cliente = guild.get_member(cliente_id)
    if cliente is not None:
        return cliente
    try:
        return await guild.fetch_member(cliente_id)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


async def _finalizar_ticket_com_avaliacao(
    interaction: discord.Interaction,
    view: discord.ui.View,
):
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    ticket = await buscar_ticket(interaction.channel.id)
    if ticket is None:
        return await interaction.followup.send(
            "❌ Não foi possível localizar este ticket no banco de dados.",
            ephemeral=True,
        )

    if "suporte" not in str(ticket[4] or "").casefold() and str(ticket[10]).casefold() not in ("finalizado", "fechado"):
        return await interaction.followup.send("Confirme a venda antes de fechar, ou use Não Cliente para cancelar.", ephemeral=True)

    if not await registrar_fechamento(interaction.channel.id, interaction.user.id):
        return await interaction.followup.send(
            "ℹ️ Este ticket já está programado para fechar.", ephemeral=True
        )

    # O prazo fica salvo no banco e independe de avaliação ou reinício do bot.
    ticket = await buscar_ticket(interaction.channel.id)
    prazo = int(ticket[15])
    cliente_id = int(ticket[1])
    eh_suporte = "suporte" in str(ticket[4] or "").casefold()
    titulo = "⭐ Avaliação do Suporte" if eh_suporte else "⭐ Avaliação do Atendimento"
    embed = discord.Embed(
        title=titulo,
        description=(
            "Seu atendimento foi finalizado.\n\n"
            "Você pode avaliar nossa equipe, se desejar. A avaliação é opcional.\n\n"
            f"🔒 Encerramento agendado para <t:{prazo}:T>. "
            "O canal será excluído após o histórico ser salvo, mesmo sem avaliação."
        ),
        color=discord.Color.gold(),
    )
    embed.set_footer(text="Campany • Sua opinião é muito importante ❤️")

    # Não muta a instância persistente compartilhada com outros tickets.
    embed_ticket = interaction.message.embeds[0].copy() if interaction.message and interaction.message.embeds else None
    if embed_ticket is not None:
        linhas = (embed_ticket.description or "").splitlines()
        for indice, linha in enumerate(linhas):
            if linha.startswith("📌 **Status:**"):
                linhas[indice] = "📌 **Status:** 🔴 Fechado"
                break
        else:
            linhas.append("📌 **Status:** 🔴 Fechado")
        embed_ticket.description = "\n".join(linhas)
        embed_ticket.color = discord.Color.dark_grey()

    try:
        view_fechada = discord.ui.View.from_message(interaction.message, timeout=None) if interaction.message else discord.ui.View(timeout=None)
        for item in view_fechada.children:
            item.disabled = True
        if interaction.message:
            await interaction.message.edit(embed=embed_ticket, view=view_fechada)
    except (discord.HTTPException, ValueError, TypeError):
        # A falha de edição do painel não cancela o fechamento programado.
        pass

    try:
        await interaction.channel.send(
            content=f"<@{cliente_id}>",
            embed=embed,
            view=AvaliacaoView(),
            allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
        )
    except discord.HTTPException:
        pass

    # Mantém as permissões do fluxo original, sem comprometer o agendamento.
    try:
        cliente = await _buscar_cliente(interaction.guild, cliente_id)
        if cliente is not None:
            await interaction.channel.set_permissions(
                cliente, view_channel=True, send_messages=True,
                attach_files=True, read_message_history=True, add_reactions=True,
            )
        overwrite = interaction.channel.overwrites_for(interaction.user)
        overwrite.send_messages = False
        await interaction.channel.set_permissions(interaction.user, overwrite=overwrite)
    except discord.HTTPException:
        pass

    await interaction.followup.send(
        "✅ Ticket programado para fechar automaticamente em 1 minuto. "
        "A avaliação não é obrigatória.", ephemeral=True,
    )


async def _alterar_status_suporte(
    interaction: discord.Interaction,
    view: discord.ui.View,
    status: str,
    texto_status: str,
    cor: discord.Colour,
    button: discord.ui.Button | None = None,
):
    if not await is_staff(interaction):
        return await interaction.response.send_message(
            "❌ Apenas a equipe de suporte pode alterar o status deste ticket.",
            ephemeral=True,
        )

    ticket = await buscar_ticket(interaction.channel.id)
    if ticket is None:
        return await interaction.response.send_message(
            "❌ Ticket não encontrado.",
            ephemeral=True,
        )

    if status == "Em Atendimento":
        await assumir_ticket(interaction.channel.id, interaction.user.id)
    else:
        await atualizar_status_ticket(
            interaction.channel.id,
            status,
            staff_id=interaction.user.id,
        )

    ticket_atualizado = await buscar_ticket(interaction.channel.id)
    atendente_id = (ticket_atualizado[2] if ticket_atualizado else None) or interaction.user.id
    atendente = interaction.guild.get_member(atendente_id)
    mencao_atendente = atendente.mention if atendente else f"<@{atendente_id}>"

    embed = interaction.message.embeds[0].copy() if interaction.message.embeds else discord.Embed(
        title="🎫 Ticket de Suporte"
    )
    linhas = (embed.description or "").splitlines()
    status_atualizado = False
    atendente_atualizado = False

    for indice, linha in enumerate(linhas):
        if linha.startswith("📌 **Status:**"):
            linhas[indice] = f"📌 **Status:** {texto_status}"
            status_atualizado = True
        elif linha.startswith("👮 **Atendente:**"):
            linhas[indice] = f"👮 **Atendente:** {mencao_atendente}"
            atendente_atualizado = True

    if not status_atualizado:
        linhas.append(f"📌 **Status:** {texto_status}")
    if not atendente_atualizado:
        linhas.append(f"👮 **Atendente:** {mencao_atendente}")

    embed.description = "\n".join(linhas)
    embed.color = cor
    if button is not None:
        button.disabled = True
        button.label = "✅ Atendimento assumido"

    await interaction.response.edit_message(embed=embed, view=view)
    await interaction.followup.send(
        f"✅ Status atualizado: **{status}**.",
        ephemeral=True,
    )


class TicketButtons(discord.ui.View):

    def __init__(self, vip_aplicado: bool = False):
        super().__init__(timeout=None)
        if vip_aplicado:
            for item in self.children:
                if getattr(item, "custom_id", None) == "usar_vip":
                    item.disabled = True
                    item.label = "👑 VIP Já Aplicado"

    @discord.ui.button(
        label="👮 Assumir Atendimento",
        style=discord.ButtonStyle.blurple,
        custom_id="assumir_ticket"
    )
    async def assumir(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not await is_staff(interaction):
            return await interaction.response.send_message(
                "❌ Apenas a Staff pode assumir tickets.",
                ephemeral=True
            )

        await interaction.response.defer(ephemeral=True, thinking=True)
        canal = interaction.channel
        ticket = await buscar_ticket(canal.id)
        if not ticket or ticket[15] or str(ticket[10]).lower() in ("fechado", "finalizado"):
            return await interaction.followup.send("Ticket indisponível.", ephemeral=True)

        aviso = "✅ Atendimento assumido."
        if ticket[12] == "Plus":
            from database.campany import reservar_plus, concluir_envio
            estado, pix = await reservar_plus(interaction.guild_id, canal.id, interaction.user.id)
            if estado == "sem_pix":
                return await interaction.followup.send(
                    "Seu PIX Plus não está cadastrado. Peça a um administrador para usar "
                    "**/configbot → Chave PIX Plus** com seu ID. O ticket continua disponível.", ephemeral=True)
            if estado == "legado":
                aviso += " Este pedido é anterior à atualização. Confira o PIX original antes de orientar o cliente."
            elif estado != "enviar":
                return await interaction.followup.send("Este pedido já foi assumido ou está indisponível.", ephemeral=True)
            else:
                try:
                    msg = await enviar_pix_automatico(canal, {}, ticket[6], "Plus", pix_plus=pix)
                except (discord.HTTPException, OSError, TimeoutError):
                    await concluir_envio(canal.id, None)
                    return await interaction.followup.send(
                        "Falha ao enviar o PIX. O pedido está reservado para você. Confira o canal e clique novamente em Assumir.", ephemeral=True)
                await concluir_envio(canal.id, msg.id)
                aviso += " Seu PIX Plus foi enviado no ticket."
        else:
            await assumir_ticket(canal.id, interaction.user.id)

        if interaction.message.embeds:
            embed = interaction.message.embeds[0].copy()
            linhas = (embed.description or "").splitlines()
            for i, linha in enumerate(linhas):
                if linha.startswith("📌 **Status:**"):
                    linhas[i] = "📌 **Status:** 🟡 Em Atendimento"
                elif linha.startswith("👮 **Atendente:**"):
                    linhas[i] = f"👮 **Atendente:** {interaction.user.mention}"
            embed.description = "\n".join(linhas)
            # Nunca desative o botão de uma view persistente compartilhada.
            view = TicketButtons(vip_aplicado=bool(ticket[9] or ticket[14]))
            view.assumir.disabled = True
            if ticket[12] == "Gamepass":
                from views.tutorial_gamepass import TutorialGamepassTicketButton
                view.add_item(TutorialGamepassTicketButton())
            try:
                await interaction.message.edit(embed=embed, view=view)
            except discord.HTTPException:
                aviso += " Não consegui atualizar o painel."
        await interaction.followup.send(aviso, ephemeral=True)

    @discord.ui.button(
        label="👑 Usar VIP",
        style=discord.ButtonStyle.secondary,
        custom_id="usar_vip"
    )
    async def usar_vip(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not await is_staff(interaction):
            return await interaction.response.send_message(
                "❌ Apenas a Staff pode usar este botão.",
                ephemeral=True
            )

        ticket = await buscar_ticket(interaction.channel.id)

        if ticket is None:
            return await interaction.response.send_message(
                "❌ Ticket não encontrado.",
                ephemeral=True
            )

        cliente = interaction.guild.get_member(ticket[1])
        if cliente is None:
            try:
                cliente = await interaction.guild.fetch_member(ticket[1])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                cliente = None

        if cliente is None:
            return await interaction.response.send_message(
                "❌ Cliente não encontrado.",
                ephemeral=True
            )

        config = await obter_configuracoes()
        vip_role_id = int(config.get("vip_role_id", 0) or 0)
        cargo_vip = interaction.guild.get_role(vip_role_id) if vip_role_id else None

        if cargo_vip not in cliente.roles:
            return await interaction.response.send_message(
                "❌ Este cliente não possui VIP.",
                ephemeral=True
            )

        metodo = ticket[12] if len(ticket) > 12 and ticket[12] else "Outro"
        if metodo != "Grupo":
            return await interaction.response.send_message(
                "❌ O desconto VIP é válido somente para compras por Grupo.",
                ephemeral=True
            )

        # O desconto e o uso mensal ficam vinculados ao ticket. Se a calculadora
        # já contabilizou o uso, ou se a Staff já aplicou antes, não há nova cobrança.
        if (len(ticket) > 9 and bool(ticket[9])) or (len(ticket) > 14 and bool(ticket[14])):
            button.disabled = True
            button.label = "👑 VIP Já Aplicado"
            await interaction.response.edit_message(view=self)
            return await interaction.followup.send(
                "✅ O desconto VIP deste ticket já foi aplicado e contabilizado. Um novo uso só poderá ocorrer em outro ticket, respeitando o limite mensal.",
                ephemeral=True,
            )

        config = await obter_configuracoes()
        limite = int(config.get("vip_uses_per_month", 2))
        desconto_dec, total_dec = calcular_desconto_vip(Decimal(str(ticket[6])), config)
        novo_valor = float(total_dec)
        resultado = await aplicar_desconto_vip_ticket_atomic(
            canal_id=interaction.channel.id,
            novo_valor=novo_valor,
            desconto=float(desconto_dec),
            limite=limite,
        )

        if resultado == "limit_reached":
            usos = await obter_usos(cliente.id)
            return await interaction.response.send_message(
                f"❌ Este cliente já utilizou os {limite} descontos disponíveis neste mês ({usos}/{limite}).",
                ephemeral=True,
            )
        if resultado == "already_used":
            button.disabled = True
            button.label = "👑 VIP Já Aplicado"
            await interaction.response.edit_message(view=self)
            return await interaction.followup.send("✅ O uso VIP deste ticket já havia sido contabilizado.", ephemeral=True)
        if resultado != "applied":
            return await interaction.response.send_message("❌ Não foi possível atualizar este ticket. Atualize a página e tente novamente.", ephemeral=True)

        button.disabled = True
        button.label = "👑 VIP Utilizado"
        embed = interaction.message.embeds[0] if interaction.message.embeds else None
        if embed is not None:
            for index, field in enumerate(embed.fields):
                if field.name in {"💰 Valor do pedido", "Valor do pedido", "💰 Total"}:
                    embed.set_field_at(index, name=field.name, value=formatar_reais(novo_valor), inline=field.inline)
                    break
            embed.add_field(name="👑 Desconto VIP aplicado pela Staff", value=f"-{formatar_reais(float(desconto_dec))}", inline=True)
        await interaction.response.edit_message(embed=embed, view=self)
        # O PIX original foi enviado na abertura do ticket; reenvia as instruções
        # com o novo total para que o cliente não pague o valor sem desconto.
        await enviar_pix_automatico(
            interaction.channel,
            config,
            novo_valor,
            metodo,
            atualizacao=True,
        )
        await interaction.followup.send(
            f"✅ Desconto VIP aplicado e contabilizado neste ticket.\nValor atualizado: **{formatar_reais(novo_valor)}**. As instruções PIX atualizadas foram enviadas no canal.",
            ephemeral=True,
        )

    @discord.ui.button(
        label="✅ Cliente",
        style=discord.ButtonStyle.green,
        custom_id="cliente_ticket"
    )
    async def cliente(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not await is_staff(interaction):
            return await interaction.response.send_message(
                "❌ Apenas a Staff pode usar este botão.",
                ephemeral=True
            )

        ticket = await buscar_ticket(interaction.channel.id)

        if ticket is None:
            return await interaction.response.send_message(
                "❌ Ticket não encontrado.",
                ephemeral=True
            )

        await interaction.response.send_modal(
            RegistrarVenda(
                robux=ticket[5],
                valor=ticket[6]
            )
        )

    @discord.ui.button(
        label="❌ Não Cliente",
        style=discord.ButtonStyle.red,
        custom_id="nao_cliente_ticket"
    )
    async def nao_cliente(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        if not await is_staff(interaction):
            return await interaction.response.send_message(
                "❌ Apenas a Staff.",
                ephemeral=True
            )

        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await registrar_fechamento(interaction.channel.id, interaction.user.id, atraso=3):
            return await interaction.followup.send("Ticket já agendado ou não encontrado.", ephemeral=True)
        await interaction.followup.send("Ticket cancelado. O canal será excluído após salvar o transcript.", ephemeral=True)

    @discord.ui.button(
        label="🔒 Fechar Ticket",
        style=discord.ButtonStyle.gray,
        custom_id="fechar_ticket"
    )
    async def fechar(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if not await is_staff(interaction):
            return await interaction.response.send_message(
                "❌ Apenas a Staff pode fechar tickets.",
                ephemeral=True,
            )
        ticket = await buscar_ticket(interaction.channel.id)
        if ticket and str(ticket[10]).casefold() not in ("finalizado", "fechado"):
            return await interaction.response.send_modal(RegistrarVenda(robux=ticket[5], valor=ticket[6], fechar_apos=True))
        await _finalizar_ticket_com_avaliacao(interaction, self)


class SupportTicketButtons(discord.ui.View):
    """Controles específicos para tickets da categoria Suporte Técnico."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Assumir Atendimento",
        emoji="👮",
        style=discord.ButtonStyle.primary,
        custom_id="support_assumir_ticket",
        row=0,
    )
    async def assumir(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await _alterar_status_suporte(
            interaction,
            self,
            status="Em Atendimento",
            texto_status="🟡 Em Atendimento",
            cor=discord.Color.blurple(),
            button=button,
        )

    @discord.ui.button(
        label="Aguardar Cliente",
        emoji="⏳",
        style=discord.ButtonStyle.secondary,
        custom_id="support_aguardar_cliente",
        row=0,
    )
    async def aguardar_cliente(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await _alterar_status_suporte(
            interaction,
            self,
            status="Aguardando Cliente",
            texto_status="🟠 Aguardando cliente",
            cor=discord.Color.orange(),
        )

    @discord.ui.button(
        label="Em Análise",
        emoji="🔎",
        style=discord.ButtonStyle.primary,
        custom_id="support_em_analise",
        row=0,
    )
    async def em_analise(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await _alterar_status_suporte(
            interaction,
            self,
            status="Em Análise",
            texto_status="🔵 Em análise",
            cor=discord.Color.blue(),
        )

    @discord.ui.button(
        label="Marcar como Resolvido",
        emoji="✅",
        style=discord.ButtonStyle.success,
        custom_id="support_resolvido",
        row=1,
    )
    async def resolvido(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        await _alterar_status_suporte(
            interaction,
            self,
            status="Resolvido",
            texto_status="🟢 Resolvido",
            cor=discord.Color.green(),
        )

    @discord.ui.button(
        label="Fechar Ticket",
        emoji="🔒",
        style=discord.ButtonStyle.danger,
        custom_id="support_fechar_ticket",
        row=1,
    )
    async def fechar(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if not await is_staff(interaction):
            return await interaction.response.send_message(
                "❌ Apenas a equipe de suporte pode fechar tickets.",
                ephemeral=True,
            )
        await _finalizar_ticket_com_avaliacao(interaction, self)
