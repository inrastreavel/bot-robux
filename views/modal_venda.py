import math
import logging
import traceback
from utils.permissions import is_staff
from datetime import datetime

import discord

from config import FUTURO_CLIENTE_ROLE, RANK_ROLES

from database.database import (
    get_db,
    adicionar_cliente,
    registrar_venda,
    atualizar_cliente,
    adicionar_staff,
    atualizar_staff,
    atualizar_ticket_venda
)
from database.ranking import agora_loja
from database.vip import obter_usos

log = logging.getLogger(__name__)

class RegistrarVenda(discord.ui.Modal, title="💰 Registrar Venda"):
    robux = discord.ui.TextInput(
        label="Quantidade de Robux",
        placeholder="Ex: 800",
        required=True
    )

    valor = discord.ui.TextInput(
        label="Valor Pago (R$)",
        placeholder="Ex: 100",
        required=True
    )

    pagamento = discord.ui.TextInput(
        label="Forma de Pagamento",
        placeholder="PIX, Cartão, Mercado Pago...",
        required=True
    )

    observacao = discord.ui.TextInput(
        label="Observação",
        style=discord.TextStyle.paragraph,
        required=False
    )

    def __init__(self, robux: int = 0, valor: float = 0):
        super().__init__()

        if robux > 0:
            self.robux.default = str(robux)

        if valor > 0:
            self.valor.default = f"{valor:.2f}"

    async def on_submit(self, interaction: discord.Interaction):

        await interaction.response.defer(ephemeral=True)

        db = None

        try:

            if not await is_staff(interaction):
                return await interaction.followup.send("Apenas a equipe pode registrar vendas.", ephemeral=True)
            cliente_id = int(interaction.channel.topic)

            robux = int(self.robux.value)

            valor = float(
                self.valor.value.replace(",", ".")
            )

            data = agora_loja().strftime("%d/%m/%Y %H:%M")

            db = await get_db()

            if robux <= 0 or not math.isfinite(valor) or valor < 0:
                return await interaction.followup.send("Confira a quantidade de Robux e o valor pago.", ephemeral=True)
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute("SELECT metodo_compra, status FROM tickets WHERE canal_id = ?", (interaction.channel.id,))
            ticket = await cursor.fetchone()
            if ticket and ticket[1] == "finalizado":
                return await interaction.followup.send("Esta venda já foi registrada.", ephemeral=True)
            await adicionar_cliente(
                db,
                cliente_id,
                interaction.user.display_name
            )

            venda_id = await registrar_venda(
                db,
                cliente_id,
                interaction.user.id,
                valor,
                robux,
                self.pagamento.value,
                data,
                self.observacao.value,
                metodo_compra=ticket[0] if ticket else "Outro"
            )

            await atualizar_cliente(
                db,
                cliente_id,
                valor,
                robux,
                data
            )

            await adicionar_staff(
                db,
                interaction.user.id,
                interaction.user.display_name
            )

            await atualizar_staff(
                db,
                interaction.user.id,
                valor,
                robux
            )

            await atualizar_ticket_venda(
                db=db,
                canal_id=interaction.channel.id,
                staff_id=interaction.user.id,
                robux=robux,
                valor=valor
            )

            await db.commit()
            # A venda já foi confirmada no SQLite. Atualiza o ranking antes de
            # operações externas (cargos, mensagens do ticket etc.).
            ranking = interaction.client.get_cog("Ranking")
            if ranking is not None:
                try:
                    await ranking.atualizar_paineis()
                except Exception:
                    # Uma falha do painel não invalida uma venda já gravada.
                    # O ciclo periódico tentará atualizar novamente.
                    log.exception("Falha ao atualizar ranking após venda %s", venda_id)
            cliente = interaction.guild.get_member(cliente_id)
            usos_vip = await obter_usos(cliente_id)

            # Busca o total acumulado após registrar esta compra.
            cursor = await db.execute(
                "SELECT robux_comprados FROM clientes WHERE user_id = ?",
                (cliente_id,)
            )
            resultado_cliente = await cursor.fetchone()
            total_robux = int(resultado_cliente[0] or 0) if resultado_cliente else 0

            aviso_cargo = None
            try:
                if cliente is None:
                    cliente = await interaction.guild.fetch_member(cliente_id)
                # Remove o cargo de futuro cliente, quando configurado.
                cargo_futuro = interaction.guild.get_role(FUTURO_CLIENTE_ROLE)
                if cargo_futuro and cargo_futuro in cliente.roles:
                    await cliente.remove_roles(
                        cargo_futuro,
                        reason="Cliente realizou uma compra"
                    )

                # Descobre o maior cargo alcançado pelo total acumulado.
                cargo_rank_escolhido = None
                for minimo_robux, cargo_id in RANK_ROLES:
                    if total_robux >= minimo_robux:
                        cargo_rank_escolhido = interaction.guild.get_role(cargo_id)
                        if cargo_rank_escolhido is None:
                            raise LookupError("Cargo de rank não encontrado no servidor.")
                        break

                # Remove todos os cargos de progressão, exceto o correto.
                cargos_rank = [
                    interaction.guild.get_role(cargo_id)
                    for _, cargo_id in RANK_ROLES
                ]
                cargos_para_remover = [
                    cargo for cargo in cargos_rank
                    if cargo
                    and cargo in cliente.roles
                    and cargo != cargo_rank_escolhido
                ]

                if cargos_para_remover:
                    await cliente.remove_roles(
                        *cargos_para_remover,
                        reason=f"Atualização automática de rank: {total_robux} Robux"
                    )

                if (
                    cargo_rank_escolhido
                    and cargo_rank_escolhido not in cliente.roles
                ):
                    await cliente.add_roles(
                        cargo_rank_escolhido,
                        reason=f"Rank automático por {total_robux} Robux comprados"
                    )

            except (discord.HTTPException, LookupError):
                aviso_cargo = "Venda salva. Confira o membro, o cargo de rank e a permissão Gerenciar cargos do bot."

            embed = discord.Embed(
                title="✅ Venda Registrada",
                color=discord.Color.green(),
                timestamp=datetime.now()
            )

            embed.add_field(
                name="🆔 ID da Venda",
                value=f"#{venda_id}",
                inline=False
            )

            embed.add_field(
                name="👤 Cliente",
                value=cliente.mention if cliente else f"`{cliente_id}`",
                inline=False
            )

            embed.add_field(
                name="🪙 Robux",
                value=f"{robux:,}".replace(",", "."),
                inline=True
            )

            embed.add_field(
                name="💰 Valor",
                value=f"R$ {valor:.2f}".replace(".", ","),
                inline=True
            )

            embed.add_field(
                name="👑 VIP",
                value=f"{usos_vip}/2 utilizado(s)",
                inline=True
            )

            embed.add_field(
                name="💳 Pagamento",
                value=self.pagamento.value,
                inline=False
            )

            if self.observacao.value:

                embed.add_field(
                    name="📝 Observação",
                    value=self.observacao.value,
                    inline=False
                )

            if aviso_cargo:
                embed.add_field(name="Atualização de cargo", value=aviso_cargo, inline=False)

            embed.set_footer(
                text=f"Registrado por {interaction.user.display_name}"
            )

            await interaction.followup.send(
                embed=embed,
                ephemeral=True
            )

            embed_ticket = discord.Embed(
                title="✅ Venda Finalizada",
                description=(
                    "A venda foi registrada com sucesso.\n\n"
                    "Clique em **🔒 Fechar Ticket** para fechar em 60 segundos. A avaliação é opcional."
                ),
                color=discord.Color.green()
            )

            await interaction.channel.send(embed=embed_ticket)


        except Exception as e:

            traceback.print_exc()

            if interaction.response.is_done():

                await interaction.followup.send(
                    f"❌ Erro ao registrar venda:\n```{e}```",
                    ephemeral=True
                )

            else:

                await interaction.response.send_message(
                    f"❌ Erro ao registrar venda:\n```{e}```",
                    ephemeral=True
                )

        finally:

            if db:
                await db.close()
