import asyncio
import logging
import time
from weakref import WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands, tasks

from database import campany as db
from views import verificar_roblox as r
from views.painel import AbrirTicket

log = logging.getLogger(__name__)


class BoasVindas(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.travas = WeakValueDictionary()
        self.views = [r.Inicio(), r.Comunidades(), r.Avisos(), r.Repetir()]
        self.painel_conferido = False

    def trava(self, uid):
        return self.travas.setdefault(uid, asyncio.Lock())

    async def cog_load(self):
        for view in self.views:
            self.bot.add_view(view)
        self.verificar_prazos.start()

    def cog_unload(self):
        self.verificar_prazos.cancel()
        for view in self.views:
            view.stop()

    @commands.Cog.listener()
    async def on_ready(self):
        if self.painel_conferido:
            return
        canal = self.bot.get_channel(r.CANAL_PEDIDOS)
        if not canal or canal.guild.id != r.SERVIDOR:
            return
        try:
            async for mensagem in canal.history(limit=100):
                if mensagem.author.id != self.bot.user.id:
                    continue
                ids = {getattr(b, "custom_id", None) for row in mensagem.components
                       for b in getattr(row, "children", [])}
                if {"calcular_robux", "verificar_dias_roblox"} <= ids:
                    if "campany:cupom" not in ids:
                        view = AbrirTicket(korblox_enabled="comprar_korblox" in ids)
                        await mensagem.edit(view=view)
                    break
            self.painel_conferido = True
        except discord.HTTPException:
            log.warning("Não consegui atualizar o painel existente. Use /painel no canal de pedidos.")

    @commands.Cog.listener()
    async def on_member_join(self, member):
        if member.bot or member.guild.id != r.SERVIDOR:
            return
        # Se voltar ao Discord, recuperar os cargos após uma nova consulta ao Roblox.
        async with self.trava(member.id):
            await db.agendar(r.SERVIDOR, member.id, time.time(), "retorno")
        try:
            await member.send(embed=r.inicio(), view=r.Inicio())
        except discord.HTTPException:
            log.info("DM indisponível para %s. O guia pode ser aberto com /boasvindas.", member.id)

    @app_commands.command(name="boasvindas", description="Abrir o guia da Campany e verificar seu Roblox em particular.")
    @app_commands.guild_only()
    async def guia(self, interaction: discord.Interaction):
        await interaction.response.send_message(embed=r.inicio(), view=r.Inicio(), ephemeral=True)

    async def revisar(self, uid):
        async with self.trava(uid):
            anterior = await db.vinculo(r.SERVIDOR, uid)
            if not anterior or anterior["proxima"] is None or anterior["proxima"] > time.time():
                return
            try:
                membro = await r.obter_membro(self.bot, uid)
            except discord.NotFound:
                await db.agendar(r.SERVIDOR, uid, None, "ausente")
                return
            rid = anterior["roblox_id"]
            dados = await r.consultar(rid)
            estado, prazo = await r.sincronizar(membro, rid, anterior["nick"], dados, anterior, time.time())
            if estado == "liberado":
                try:
                    await membro.send(embed=r.tela("🎉 Você completou 15 dias nas duas comunidades!",
                                                   "Seu cargo **+15 dias** já está ativo.\n\n" + r.atalhos()))
                except discord.HTTPException:
                    pass
            if estado == "incompleto":
                faltam = [gid for gid, dado in dados.items() if not dado["membro"]]
                try:
                    await membro.send(embed=r.tela("Confira suas comunidades",
                        "Ainda falta participar das comunidades abaixo. Entre e verifique novamente."), view=r.Repetir(faltam))
                except discord.HTTPException:
                    pass

    @tasks.loop(seconds=60)
    async def verificar_prazos(self):
        try:
            for uid in await db.vencidos(r.SERVIDOR, time.time()):
                try:
                    await self.revisar(uid)
                except Exception:
                    log.exception("Falha ao revalidar o vínculo de %s. Nova tentativa em 5 minutos.", uid)
                    async with self.trava(uid):
                        registro = await db.vinculo(r.SERVIDOR, uid)
                        if registro and registro["proxima"] is not None and registro["proxima"] <= time.time():
                            await db.agendar(r.SERVIDOR, uid, time.time()+300)
                await asyncio.sleep(0.5)
        except Exception:
            log.exception("Erro ao ler a fila de verificação Roblox")

    @verificar_prazos.before_loop
    async def aguardar(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(BoasVindas(bot))
