import asyncio
import logging
import re
import sqlite3

import discord
from discord import app_commands
from discord.ext import commands, tasks

from database.ranking import (
    agora_loja, compradores, esquecer_painel, mes_anterior,
    paineis_salvos, salvar_painel, resumo_mes,
)
from utils.permissions import is_staff

log = logging.getLogger(__name__)


def formatar_reais(centavos):
    reais, fracao = divmod(centavos, 100)
    return f"{reais:,}".replace(",", ".") + f",{fracao:02d}"


async def montar_ranking(mes=None, automatico=False):
    resultados = await compradores(mes)
    periodo = mes if mes is not None else "Geral"
    embed = discord.Embed(title=f"🏆 Top compradores • {periodo}", color=discord.Color.gold(), timestamp=agora_loja())
    if resultados:
        linhas = []
        for posicao, (usuario, robux, centavos, compras) in enumerate(resultados, 1):
            dinheiro = formatar_reais(centavos)
            quantidade = f"{robux:,}".replace(",", ".")
            linhas.append(f"**{posicao}.** <@{usuario}>\n{quantidade} Robux • R$ {dinheiro} • {compras} compra(s)")
        embed.description = "\n\n".join(linhas)
    else:
        embed.description = "Nenhuma compra registrada neste mês." if mes else "Nenhuma compra registrada."
    periodo_texto = "Vendas do mês" if mes else "Histórico completo"
    rodape = f"Top 10 por valor gasto • {periodo_texto}"
    if automatico:
        rodape += " • Atualização a cada minuto"
    embed.set_footer(text=rodape)
    return embed


class Ranking(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()

    async def cog_load(self):
        self.atualizar.start()

    def cog_unload(self):
        self.atualizar.cancel()

    async def publicar(self, interaction, periodo="geral"):
        if interaction.guild is None or not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            return await interaction.response.send_message("Use este comando em um canal de texto do servidor.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        canal = interaction.channel
        async with self.lock:
            try:
                paineis = {canal_id: mensagem_id for canal_id, mensagem_id, _ in await paineis_salvos()}
                mes = agora_loja().strftime("%m/%Y") if periodo == "mensal" else None
                embed = await montar_ranking(mes, automatico=True)
                if canal.id in paineis:
                    try:
                        await canal.get_partial_message(paineis[canal.id]).edit(
                            embed=embed, allowed_mentions=discord.AllowedMentions.none()
                        )
                        await salvar_painel(canal.id, paineis[canal.id], periodo)
                        return await interaction.followup.send("Painel deste canal atualizado.", ephemeral=True)
                    except discord.NotFound:
                        pass
                mensagem = await canal.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
                try:
                    await salvar_painel(canal.id, mensagem.id, periodo)
                except sqlite3.Error:
                    await mensagem.delete()
                    raise
            except discord.HTTPException:
                return await interaction.followup.send("Confira as permissões do bot para ver o canal, enviar mensagens e inserir links.", ephemeral=True)
            except sqlite3.Error:
                log.exception("Falha ao salvar ou consultar painel de ranking")
                return await interaction.followup.send("Não foi possível salvar o painel no banco de dados.", ephemeral=True)
        await interaction.followup.send("Painel de compradores publicado neste canal.", ephemeral=True)

    @tasks.loop(minutes=1)
    async def atualizar(self):
        await self.atualizar_paineis()

    async def atualizar_paineis(self):
        try:
            async with self.lock:
                paineis = await paineis_salvos()
                if not paineis:
                    return 0, 0
                embeds = {}
                mes_atual = agora_loja().strftime("%m/%Y")
                atualizados = falhas = 0
                for canal_id, mensagem_id, periodo in paineis:
                    if periodo not in embeds:
                        embeds[periodo] = await montar_ranking(
                            mes_atual if periodo == "mensal" else None, automatico=True
                        )
                    try:
                        canal = self.bot.get_partial_messageable(canal_id)
                        await canal.get_partial_message(mensagem_id).edit(
                            embed=embeds[periodo], allowed_mentions=discord.AllowedMentions.none()
                        )
                        atualizados += 1
                    except discord.NotFound:
                        await esquecer_painel(canal_id, mensagem_id)
                        falhas += 1
                    except discord.HTTPException:
                        falhas += 1
                        log.exception("Falha ao atualizar painel de ranking no canal %s", canal_id)
                return atualizados, falhas
        except sqlite3.Error:
            log.exception("Falha ao consultar o banco do ranking")
            return None

    @atualizar.before_loop
    async def aguardar_discord(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="ranking", description="Publica ou atualiza o painel automático de compradores neste canal.")
    async def ranking(self, interaction: discord.Interaction):
        if not await is_staff(interaction):
            return await interaction.response.send_message("Comando reservado à equipe.", ephemeral=True)
        await self.publicar(interaction)

    @app_commands.command(name="ranking_mes", description="Publica ou muda o painel deste canal para o ranking automático do mês atual.")
    async def ranking_mes(self, interaction: discord.Interaction):
        if not await is_staff(interaction):
            return await interaction.response.send_message("Comando reservado à equipe.", ephemeral=True)
        await self.publicar(interaction, periodo="mensal")

    @app_commands.command(name="ranking_recalcular", description="Consulta todas as vendas do mês e atualiza os painéis salvos.")
    async def recalcular(self, interaction: discord.Interaction):
        if not await is_staff(interaction):
            return await interaction.response.send_message("Comando reservado à equipe.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        mes = agora_loja().strftime("%m/%Y")
        try:
            vendas, clientes, robux, centavos = await resumo_mes(mes)
            resultado = await self.atualizar_paineis()
        except sqlite3.Error:
            log.exception("Falha ao recalcular ranking")
            return await interaction.followup.send("Falha ao consultar o banco de vendas.", ephemeral=True)
        if resultado is None:
            return await interaction.followup.send("Vendas consultadas, mas houve uma falha no banco ao atualizar os painéis.", ephemeral=True)
        atualizados, falhas = resultado
        quantidade = f"{robux:,}".replace(",", ".")
        mensagem = (
            f"✅ Histórico de **{mes}** recalculado.\n"
            f"Vendas registradas: **{vendas}** • Compradores: **{clientes}**\n"
            f"Robux: **{quantidade}** • Total: **R$ {formatar_reais(centavos)}**\n"
        )
        mensagem += f"Painéis atualizados: **{atualizados}** • Falhas ou painéis removidos: **{falhas}**."
        if not atualizados:
            mensagem += "\nUse `/ranking` ou `/ranking_mes` para publicar um painel."
        await interaction.followup.send(mensagem, ephemeral=True)

    @app_commands.command(name="ranking_passado", description="Mostra o top do mês passado ou de outro mês encerrado.")
    @app_commands.describe(mes="Mês opcional no formato MM/AAAA")
    async def passado(self, interaction: discord.Interaction, mes: str | None = None):
        hoje = agora_loja().date()
        mes = mes_anterior(hoje) if mes is None else mes.strip()
        if not re.fullmatch(r"(0[1-9]|1[0-2])/[0-9]{4}", mes):
            return await interaction.response.send_message("Informe o mês no formato MM/AAAA.", ephemeral=True)
        if (int(mes[3:]), int(mes[:2])) >= (hoje.year, hoje.month):
            return await interaction.response.send_message("Escolha um mês que já terminou.", ephemeral=True)
        await interaction.response.send_message(embed=await montar_ranking(mes))


async def setup(bot):
    await bot.add_cog(Ranking(bot))
