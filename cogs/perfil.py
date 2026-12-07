import asyncio
import logging
import re
import sqlite3
import time
from config import CANAL_AVALIACOES, GUILD_ID
from datetime import datetime
from database.ranking import ler_avaliacao, importar_avaliacoes, FORMATO, FUSO_LOJA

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


async def link_perfil(bot, usuario, cache):
    uid = int(usuario)
    agora = time.monotonic()
    pessoa = bot.get_user(uid)
    if pessoa is not None:
        nome = pessoa.display_name
    else:
        entrada = cache.get(uid)
        if entrada is not None and entrada[0] > agora:
            nome = entrada[1]
        else:
            try:
                pessoa = await asyncio.wait_for(bot.fetch_user(uid), timeout=5)
                nome = pessoa.display_name
            except (discord.HTTPException, asyncio.TimeoutError):
                nome = None
            if len(cache) >= 512:
                cache.pop(next(iter(cache)))
            cache[uid] = (agora + (300 if nome else 60), nome)
    nome = nome or f"Perfil {uid}"
    nome = " ".join(nome.split())[:80] or f"Perfil {uid}"
    nome = discord.utils.escape_mentions(discord.utils.escape_markdown(nome))
    return f"[{nome}](https://discord.com/users/{uid})"


async def montar_ranking(mes=None, automatico=False, *, bot, cache):
    resultados = await compradores(mes)
    periodo = mes if mes is not None else "Geral"
    embed = discord.Embed(title=f"🏆 Top compradores • {periodo}", color=discord.Color.gold(), timestamp=agora_loja())
    if resultados:
        linhas = []
        perfis = await asyncio.gather(*(link_perfil(bot, linha[0], cache) for linha in resultados))
        for posicao, ((usuario, robux, centavos, compras), perfil) in enumerate(zip(resultados, perfis), 1):
            dinheiro = formatar_reais(centavos)
            quantidade = f"{robux:,}".replace(",", ".")
            linhas.append(f"**{posicao}.** {perfil}\n{quantidade} Robux • R$ {dinheiro} • {compras} compra(s)")
        embed.description = "\n\n".join(linhas)
        lider = bot.get_user(int(resultados[0][0]))
        if lider is not None:
            embed.set_thumbnail(url=lider.display_avatar.url)
    else:
        embed.description = "Nenhuma compra registrada neste mês." if mes else "Nenhuma compra registrada."
    periodo_texto = "Compras do mês" if mes else "Histórico completo"
    rodape = f"Top 10 por valor gasto • {periodo_texto}"
    if automatico:
        rodape += " • Atualização a cada minuto"
    embed.set_footer(text=rodape)
    return embed


class Ranking(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()
        self.cache_perfis = {}
        self.recuperacao_concluida = False
        self.lock_recuperacao = asyncio.Lock()

    async def cog_load(self):
        self.atualizar.start()
        self.recuperar_historico.start()

    def cog_unload(self):
        self.atualizar.cancel()
        self.recuperar_historico.cancel()

    async def publicar(self, interaction, periodo="geral"):
        if interaction.guild is None or not isinstance(interaction.channel, (discord.TextChannel, discord.Thread)):
            return await interaction.response.send_message("Use este comando em um canal de texto do servidor.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        canal = interaction.channel
        async with self.lock:
            try:
                paineis = {canal_id: mensagem_id for canal_id, mensagem_id, _ in await paineis_salvos()}
                mes = agora_loja().strftime("%m/%Y") if periodo == "mensal" else None
                embed = await montar_ranking(mes, automatico=True, bot=self.bot, cache=self.cache_perfis)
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
        try:
            await asyncio.wait_for(self.atualizar_paineis(), timeout=45)
        except Exception:
            log.exception("Falha na atualização automática do ranking")

    @tasks.loop(minutes=1)
    async def recuperar_historico(self):
        if not self.recuperacao_concluida:
            try:
                canal = self.bot.get_channel(CANAL_AVALIACOES) or await self.bot.fetch_channel(CANAL_AVALIACOES)
                if not isinstance(canal, discord.TextChannel) or canal.guild.id != GUILD_ID:
                    raise ValueError("Canal de avaliações inválido")
                inicio = datetime(2026, 12, 1, tzinfo=FUSO_LOJA)
                fim = min(agora_loja(), datetime(2026, 12, 8, tzinfo=FUSO_LOJA))
                if fim > inicio:
                    async with self.lock_recuperacao:
                        candidatos, ignorados, _ = await self.ler_canal(canal, inicio, fim, editar=False)
                        resultado = await importar_avaliacoes(candidatos, True)
                        self.recuperacao_concluida = True
                        _, _, edits = await self.ler_canal(canal, inicio, fim, editar=True)
                    log.info("Recuperação histórica: %s avaliações, %s ignoradas, %s links corrigidos, extras=%s", len(candidatos), ignorados, edits, resultado)
                self.recuperacao_concluida = True
            except Exception:
                log.exception("Falha na recuperação histórica; nova tentativa no próximo ciclo")
    @recuperar_historico.before_loop
    async def aguardar_recuperacao(self):
        await self.bot.wait_until_ready()

    async def ler_canal(self, canal, inicio, fim, editar=False):
        candidatos = []
        ignorados = edits = 0
        async for msg in canal.history(limit=None, after=inicio, before=fim, oldest_first=True):
            if msg.author.id != self.bot.user.id:
                continue
            for indice, embed in enumerate(msg.embeds):
                if embed.title != "⭐ Nova Avaliação":
                    continue
                compra = ler_avaliacao(embed.title, {f.name: f.value for f in embed.fields})
                if compra is None:
                    ignorados += 1
                    continue
                # Avaliações novas vinculadas a venda já persistida não são uma segunda venda.
                if not re.search(r"\| Ticket \d+$", embed.footer.text or ""):
                    candidatos.append((msg.id, *compra, msg.created_at.astimezone(FUSO_LOJA).strftime(FORMATO)))
                if editar:
                    for i, campo in enumerate(embed.fields):
                        if campo.name == "👤 Cliente" and "https://discord.com/users/" not in campo.value:
                            perfil = await link_perfil(self.bot, compra[0], self.cache_perfis)
                            novo = embed.copy()
                            novo.set_field_at(i, name=campo.name, value=perfil, inline=campo.inline)
                            embeds = list(msg.embeds)
                            embeds[indice] = novo
                            try:
                                await msg.edit(embeds=embeds, allowed_mentions=discord.AllowedMentions.none())
                                edits += 1
                            except discord.HTTPException:
                                log.warning("Não foi possível editar avaliação %s", msg.id)
                            break
                break
        return candidatos, ignorados, edits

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
                            mes_atual if periodo == "mensal" else None, automatico=True,
                            bot=self.bot, cache=self.cache_perfis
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
            vendas, clientes, robux, centavos = await asyncio.wait_for(resumo_mes(mes), timeout=20)
            resultado = await asyncio.wait_for(self.atualizar_paineis(), timeout=25)
        except asyncio.TimeoutError:
            return await interaction.followup.send("O ranking está ocupado ou o Discord demorou a responder. A atualização automática continuará; tente novamente em instantes.", ephemeral=True)
        except Exception as exc:
            log.exception("Falha ao recalcular ranking")
            return await interaction.followup.send(f"Falha ao atualizar ranking ({type(exc).__name__}). Confira o console.", ephemeral=True)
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

    @app_commands.command(name="ranking_adicionar", description="Recupera uma venda confirmada ausente do banco.")
    @app_commands.describe(referencia="ID da avaliação, ticket, transação ou referência manual única", data="Data real: DD/MM/AAAA HH:MM", confirmar_distinta="True somente se conferiu que uma possível duplicata é outra compra")
    async def adicionar(self, interaction: discord.Interaction, cliente: discord.User, robux: int, valor: float, referencia: str, data: str, confirmar_distinta: bool = False):
        if not interaction.guild or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("Apenas administradores.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        from database.database import get_db, registrar_venda, adicionar_cliente, atualizar_cliente, adicionar_staff, atualizar_staff
        import math
        from datetime import timedelta
        referencia = referencia.strip().casefold()
        try:
            dt = datetime.strptime(data, FORMATO).replace(tzinfo=FUSO_LOJA)
            if dt > agora_loja() or not re.fullmatch(r"[a-z0-9][a-z0-9._:-]{2,119}", referencia) or robux <= 0 or not math.isfinite(valor) or valor <= 0 or round(valor*100) <= 0 or abs(valor*100-round(valor*100)) > 0.00001:
                raise ValueError()
            data = dt.strftime(FORMATO)
            cents = round(valor*100)
            numeric_id = int(referencia) if referencia.isdecimal() and 15 <= len(referencia) <= 19 and int(referencia) < 2**63 else None
        except ValueError:
            return await interaction.followup.send("Confira referência única (sem espaços), data, Robux e valor pago.", ephemeral=True)
        db = await get_db()
        try:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute("CREATE TABLE IF NOT EXISTS ranking_referencias_manuais (referencia TEXT PRIMARY KEY, venda_id INTEGER NOT NULL)")
            await db.execute("CREATE TABLE IF NOT EXISTS ranking_avaliacoes_recuperadas (mensagem_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, robux INTEGER NOT NULL, centavos INTEGER NOT NULL, data TEXT NOT NULL)")
            existente = await (await db.execute("SELECT venda_id FROM ranking_referencias_manuais WHERE referencia = ?", (referencia,))).fetchone()
            if existente:
                return await interaction.followup.send(f"Referência já registrada na venda #{existente[0]}. Nenhuma alteração.", ephemeral=True)
            if numeric_id is not None:
                existente = await (await db.execute("SELECT id FROM vendas WHERE ticket_id = ?", (numeric_id,))).fetchone()
                avaliacao = await (await db.execute("SELECT mensagem_id FROM ranking_avaliacoes_recuperadas WHERE mensagem_id = ?", (numeric_id,))).fetchone()
                if existente or avaliacao:
                    return await interaction.followup.send("Essa referência já consta no histórico de vendas ou avaliações. Nenhuma alteração.", ephemeral=True)
            vendas = await (await db.execute("SELECT id, data FROM vendas WHERE user_id = ? AND robux = ? AND ROUND(valor*100) = ?", (cliente.id, robux, cents))).fetchall()
            avaliacoes = await (await db.execute("SELECT mensagem_id, data FROM ranking_avaliacoes_recuperadas WHERE user_id = ? AND robux = ? AND centavos = ?", (cliente.id, robux, cents))).fetchall()
            def proxima(registro):
                try:
                    outra = datetime.strptime(registro[1], FORMATO).replace(tzinfo=FUSO_LOJA)
                    return abs(outra - dt) <= timedelta(hours=48)
                except (TypeError, ValueError):
                    return True
            suspeitas = sum(proxima(r) for r in vendas + avaliacoes)
            if suspeitas and not confirmar_distinta:
                return await interaction.followup.send(f"Encontrei {suspeitas} registro(s) semelhante(s) no histórico. Nada foi salvo. Confira os comprovantes; somente se for outra compra, repita com a mesma referência e confirmar_distinta: True.", ephemeral=True)
            await adicionar_cliente(db, cliente.id, cliente.display_name)
            await adicionar_staff(db, interaction.user.id, interaction.user.display_name)
            venda = await registrar_venda(db, cliente.id, interaction.user.id, valor, robux, "Recuperado", data, "Recuperação administrativa: " + referencia, ticket_id=numeric_id)
            await db.execute("INSERT INTO ranking_referencias_manuais (referencia, venda_id) VALUES (?, ?)", (referencia, venda))
            await atualizar_cliente(db, cliente.id, valor, robux, data)
            await atualizar_staff(db, interaction.user.id, valor, robux)
            await db.commit()
        except Exception:
            await db.rollback()
            log.exception("Erro na recuperação manual")
            return await interaction.followup.send("Falha ao salvar; confira os logs.", ephemeral=True)
        finally:
            await db.close()
        await interaction.followup.send(f"Venda #{venda} salva para {cliente.mention}. Ranking e cargos serão sincronizados automaticamente.", ephemeral=True)

    @app_commands.command(name="ranking_importar_avaliacoes", description="Recupera compras antigas do canal de avaliações deste mês.")
    @app_commands.describe(aplicar="False: simular. True: incluir no ranking após conferir a simulação.", canal="Canal de avaliações de compra (opcional)")
    async def importar(self, interaction: discord.Interaction, aplicar: bool = False, canal: discord.TextChannel | None = None):
        if not await is_staff(interaction):
            return await interaction.response.send_message("Comando reservado à equipe.", ephemeral=True)
        if interaction.guild is None:
            return await interaction.response.send_message("Use no servidor.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if canal is None:
                canal = interaction.guild.get_channel(CANAL_AVALIACOES)
                if canal is None:
                    canal = await interaction.guild.fetch_channel(CANAL_AVALIACOES)
            if not isinstance(canal, discord.TextChannel) or canal.guild.id != interaction.guild.id:
                return await interaction.followup.send("Selecione o canal de avaliações de compras deste servidor.", ephemeral=True)
            inicio = agora_loja().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            fim = agora_loja()
            if self.lock_recuperacao.locked():
                return await interaction.followup.send("A recuperação automática está em andamento. O ranking continua independente.", ephemeral=True)
            async with self.lock_recuperacao:
                candidatos, ignorados, edits = await asyncio.wait_for(self.ler_canal(canal, inicio, fim, editar=False), timeout=90)
                quantidade, robux, centavos = await importar_avaliacoes(candidatos, aplicar)
            mensagem = (
                f"**{'Importação concluída' if aplicar else 'Simulação — nenhuma compra importada'}** • {inicio:%m/%Y}\n"
                f"Avaliações válidas encontradas: **{len(candidatos)}**\n"
                f"Avaliações sem dados válidos: **{ignorados}**\n"
                f"Compras das avaliações sem venda correspondente: **{quantidade}**\n"
                f"Total recuperável: **{robux:,} Robux** • **R$ {formatar_reais(centavos)}**\n"
                "A correspondência é estimada por cliente, quantidade, valor e proximidade de datas. "
                "Avaliações não são comprovantes de pagamento; confira os pedidos antes de aplicar. "
                "A recuperação afeta o ranking e os cargos de comprador."
            )
            if aplicar:
                resultado = await asyncio.wait_for(self.atualizar_paineis(), timeout=25)
                mensagem += f"\nPainéis atualizados: **{resultado[0]}**." if resultado else "\nNão foi possível atualizar os painéis agora."
            else:
                mensagem += "\nSe os dados estiverem corretos, execute novamente com `aplicar: True`."
            await interaction.followup.send(mensagem, ephemeral=True)
        except asyncio.TimeoutError:
            await interaction.followup.send("A atualização demorou demais. Confira o ranking automático e o console.", ephemeral=True)
        except discord.HTTPException:
            log.exception("Falha ao ler canal de avaliações")
            await interaction.followup.send("Confira se o canal existe e se o bot tem permissões Ver canal e Ler histórico de mensagens.", ephemeral=True)
        except sqlite3.Error:
            log.exception("Falha ao recuperar avaliações")
            await interaction.followup.send("Falha no banco ao recuperar avaliações.", ephemeral=True)

    @app_commands.command(name="ranking_passado", description="Mostra o top do mês passado ou de outro mês encerrado.")
    @app_commands.describe(mes="Mês opcional no formato MM/AAAA")
    async def passado(self, interaction: discord.Interaction, mes: str | None = None):
        hoje = agora_loja().date()
        mes = mes_anterior(hoje) if mes is None else mes.strip()
        if not re.fullmatch(r"(0[1-9]|1[0-2])/[0-9]{4}", mes):
            return await interaction.response.send_message("Informe o mês no formato MM/AAAA.", ephemeral=True)
        if (int(mes[3:]), int(mes[:2])) >= (hoje.year, hoje.month):
            return await interaction.response.send_message("Escolha um mês que já terminou.", ephemeral=True)
        await interaction.response.send_message(embed=await montar_ranking(mes, bot=self.bot, cache=self.cache_perfis), allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(Ranking(bot))
