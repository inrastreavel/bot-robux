import asyncio
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks

from config import GUILD_ID, FUTURO_CLIENTE_ROLE, RANK_ROLES
from database.ranking import _totais
from utils.permissions import is_staff

log = logging.getLogger(__name__)
NIVEIS = sorted(RANK_ROLES, reverse=True)


def escolher_nivel(total):
    return next(((minimo, cargo_id) for minimo, cargo_id in NIVEIS
                 if total >= minimo), None)


class CargosCompradores(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.lock = asyncio.Lock()

    async def cog_load(self):
        self.sincronizacao.start()

    def cog_unload(self):
        self.sincronizacao.cancel()

    async def _aplicar(self, guild, uid, total):
        nivel = escolher_nivel(total)
        if nivel is None:
            return 'sem_nivel'
        minimo, cargo_id = nivel
        membro = guild.get_member(uid)
        if membro is None:
            try:
                membro = await guild.fetch_member(uid)
            except discord.NotFound:
                return 'ausente'
        if membro.bot:
            return 'ausente'
        atuais = {r.id for r in membro.roles}
        # Histórico incompleto nunca deve rebaixar um cargo conquistado.
        if any(limite > minimo and rid in atuais for limite, rid in NIVEIS):
            return 'preservado'
        cargo = guild.get_role(cargo_id)
        if cargo is None:
            raise LookupError(f'Cargo configurado {cargo_id} não existe')
        inferiores = [r for r in membro.roles if r.id in {
            rid for limite, rid in NIVEIS if limite < minimo
        } or r.id == FUTURO_CLIENTE_ROLE]
        adicionar = cargo_id not in atuais
        if not adicionar and not inferiores:
            return 'correto'
        me = guild.me
        if me is None or not me.guild_permissions.manage_roles:
            raise PermissionError('Bot sem permissão Gerenciar cargos')
        if adicionar and not cargo.is_assignable():
            raise PermissionError(f'Cargo {cargo.name} acima do bot ou não gerenciável')
        motivo = f'Compras acumuladas: {total} Robux'
        # Primeiro garante o cargo novo, depois remove os inferiores.
        if adicionar:
            await membro.add_roles(cargo, reason=motivo)
        removiveis = [r for r in inferiores if r.is_assignable()]
        if removiveis:
            await membro.remove_roles(*removiveis, reason=motivo)
        if len(removiveis) != len(inferiores):
            raise PermissionError('Alguns cargos antigos não são gerenciáveis pelo bot')
        return 'atualizado'

    async def atualizar_cliente(self, guild, uid):
        if guild is None or guild.id != GUILD_ID:
            raise ValueError('Servidor diferente do configurado')
        async with self.lock:
            totais = await _totais(None)
            return await self._aplicar(guild, uid, totais.get(uid, [0])[0])

    async def atualizar_todos(self, guild):
        if guild is None or guild.id != GUILD_ID:
            raise ValueError('Servidor configurado não encontrado')
        contagem = dict.fromkeys(('atualizado', 'correto', 'ausente', 'preservado', 'sem_nivel', 'falha'), 0)
        async with self.lock:
            totais = await _totais(None)
            for uid, dados in totais.items():
                try:
                    resultado = await self._aplicar(guild, int(uid), int(dados[0]))
                    contagem[resultado] += 1
                except (discord.HTTPException, LookupError, PermissionError):
                    contagem['falha'] += 1
                    log.exception('Falha ao sincronizar cargo do comprador %s', uid)
        return contagem

    @tasks.loop(minutes=1)
    async def sincronizacao(self):
        guild = self.bot.get_guild(GUILD_ID)
        if guild is None:
            return
        try:
            await self.atualizar_todos(guild)
        except Exception:
            log.exception('Falha na sincronização periódica dos cargos')

    @sincronizacao.before_loop
    async def aguardar(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name='cargos_recalcular', description='Sincroniza os cargos de todos os compradores pelo histórico acumulado.')
    async def recalcular(self, interaction: discord.Interaction):
        if not await is_staff(interaction) or interaction.guild_id != GUILD_ID:
            return await interaction.response.send_message('Comando reservado à equipe do servidor configurado.', ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            r = await self.atualizar_todos(interaction.guild)
        except Exception:
            log.exception('Falha no recálculo de cargos')
            return await interaction.followup.send('Falha ao consultar o histórico. Confira os logs do bot.', ephemeral=True)
        await interaction.followup.send(
            f"✅ Cargos sincronizados pelo histórico geral.\n"
            f"Atualizados: **{r['atualizado']}** • Já corretos: **{r['correto']}**\n"
            f"Cargos superiores preservados: **{r['preservado']}** • Fora do servidor: **{r['ausente']}**\n"
            f"Sem nível alcançado: **{r['sem_nivel']}** • Falhas: **{r['falha']}**\n"
            'Se houver falhas, confira Gerenciar cargos, hierarquia e IDs dos cargos.', ephemeral=True)


async def setup(bot):
    await bot.add_cog(CargosCompradores(bot))
