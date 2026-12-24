
import discord
import asyncio
import logging
from pathlib import Path
from discord.ext import commands, tasks
from weakref import WeakValueDictionary
from discord import app_commands

from views.painel import AbrirTicket
from utils.permissions import is_staff
from database.configuracoes import obter_configuracoes, salvar_configuracoes
from database.tickets import (
    buscar_ticket, atualizar_status_ticket, fechar_ticket, listar_fechamentos_pendentes,
)
from utils.ticket_support import PURCHASE_METHODS, eh_anexo_comprovante, mencoes_administracao


from utils.transcript import arquivar_ticket, AnexoIncompleto

logger = logging.getLogger(__name__)


class Tickets(commands.Cog):

    def __init__(self, bot):
        self.bot = bot
        self._locks_fechamento = WeakValueDictionary()
        self._falhas_fechamento = {}
        self._em_andamento = {}
        self._arquivos = asyncio.Semaphore(4)
        self._paineis_atualizados = False
        self._avisados = set()

    @commands.Cog.listener()
    async def on_ready(self):
        if not self._paineis_atualizados:
            self._paineis_atualizados = True
            from views.asas import atualizar_botoes, recuperar_aberturas
            await asyncio.gather(atualizar_botoes(self.bot), recuperar_aberturas(self.bot))

    @app_commands.command(name="repararmush", description="Recuperar a abertura deste ticket do Mush sem refazer a compra.")
    async def repararmush(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await is_staff(interaction) or not isinstance(interaction.channel, discord.TextChannel):
            return await interaction.followup.send("Apenas a equipe pode reparar um ticket do Mush.", ephemeral=True)
        from views.asas import garantir_abertura
        try:
            resultado = await garantir_abertura(interaction.channel, manual=True)
        except discord.Forbidden:
            resultado = "Confira Ver canal, Ler histórico, Enviar mensagens, Inserir links e Anexar arquivos."
        except Exception:
            logger.exception("Erro ao reparar o ticket Mush %s", interaction.channel_id)
            resultado = "Falha ao recuperar a abertura. Confira o log do bot."
        await interaction.followup.send(resultado, ephemeral=True)

    @app_commands.command(name="fecharticket", description="Tentar novamente fechar um ticket Mush já processado.")
    async def fecharticket(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if not await is_staff(interaction):
            return await interaction.followup.send("Apenas a equipe pode fechar tickets.", ephemeral=True)
        ticket = await buscar_ticket(interaction.channel_id)
        if not ticket or ticket[12] != "Mush" or ticket[15] is None:
            return await interaction.followup.send("Este ticket não possui fechamento Mush pendente.", ephemeral=True)
        await self.fechar_mush(interaction.channel_id)
        await interaction.followup.send("Fechamento solicitado. O estoque não foi alterado.", ephemeral=True)

    async def fechar_mush(self, canal_id):
        ticket = await buscar_ticket(canal_id)
        if not ticket or ticket[12] != "Mush" or ticket[15] is None:
            return
        if canal_id not in self._em_andamento:
            self._falhas_fechamento.pop(canal_id, None)
            self._em_andamento[canal_id] = asyncio.create_task(self._finalizar(canal_id, ticket[15]))


    def _lock_ticket(self, canal_id):
        lock = self._locks_fechamento.get(canal_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks_fechamento[canal_id] = lock
        return lock

    async def cog_load(self):
        from views.asas import LiberarMush
        self.liberacao_mush = LiberarMush()
        self.bot.add_view(self.liberacao_mush)
        self.processar_fechamentos.start()

    def cog_unload(self):
        self.liberacao_mush.stop()
        self.processar_fechamentos.cancel()
        for tarefa in list(self._em_andamento.values()):
            tarefa.cancel()

    @tasks.loop(seconds=1)
    async def processar_fechamentos(self):
        try:
            pendentes = await listar_fechamentos_pendentes()
        except Exception:
            logger.exception("[TICKETS] Falha ao consultar fechamentos programados.")
            return
        for canal_id, prazo in pendentes:
            if canal_id in self._em_andamento:
                continue
            if self._falhas_fechamento.get(canal_id, 0) > asyncio.get_running_loop().time():
                continue
            self._em_andamento[canal_id] = asyncio.create_task(self._finalizar(canal_id, prazo))

    async def _finalizar(self, canal_id, prazo):
        etapa = "consulta"
        canal = ticket = None
        try:
            async with self._lock_ticket(canal_id):
                ticket = await buscar_ticket(canal_id)
                if not ticket or ticket[15] != prazo:
                    return
                etapa = "localizar canal"
                canal = self.bot.get_channel(canal_id)
                if canal is None:
                    try:
                        canal = await self.bot.fetch_channel(canal_id)
                    except discord.NotFound as exc:
                        if exc.code != 10003:
                            raise
                        await fechar_ticket(canal_id)
                        return

                # Fecha o acesso do comprador mesmo quando o arquivo ainda está na fila.
                cliente_id = int(ticket[1])
                if canal.topic == str(cliente_id) or canal.topic == f"Mush {cliente_id}" or (ticket[12] == "Mush" and canal.topic != f"Encerrado {cliente_id}"):
                    try:
                        cliente = canal.guild.get_member(cliente_id)
                        if cliente is None:
                            try:
                                cliente = await canal.guild.fetch_member(cliente_id)
                            except discord.NotFound:
                                cliente = None
                        if cliente and cliente.id != self.bot.user.id:
                            perm = canal.overwrites_for(cliente)
                            perm.view_channel = False
                            perm.send_messages = False
                            await canal.set_permissions(cliente, overwrite=perm, reason="Prazo do ticket encerrado")
                        if ticket[12] != "Mush":
                            await canal.edit(topic=f"Encerrado {cliente_id}", reason="Liberar novo atendimento")
                    except discord.HTTPException:
                        logger.exception("[TICKETS] Falha ao restringir acesso no canal %s", canal_id)

                etapa = "arquivar histórico"
                async with self._arquivos:
                    await asyncio.wait_for(arquivar_ticket(canal, ticket), timeout=900)
                atual = await buscar_ticket(canal_id)
                if not atual or atual[15] != prazo:
                    return
                etapa = "excluir canal"
                try:
                    await canal.delete(reason="Histórico arquivado")
                except discord.NotFound as exc:
                    if exc.code != 10003:
                        raise
                etapa = "limpar banco"
                await fechar_ticket(canal_id)
                self._avisados.discard(canal_id)
                self._falhas_fechamento.pop(canal_id, None)
                logger.info("[TICKETS] Ticket %s encerrado", canal_id)
        except Exception as exc:
            self._falhas_fechamento[canal_id] = asyncio.get_running_loop().time() + 60
            logger.exception("[TICKETS] Canal %s, etapa %s. Nova tentativa em 60s.", canal_id, etapa)
            if canal and ticket and canal_id not in self._avisados:
                motivo = "Confira as permissões do bot e o canal privado de históricos."
                if isinstance(exc, AnexoIncompleto):
                    motivo = f"{exc}. O canal será preservado para proteger os comprovantes."
                elif etapa == "excluir canal":
                    motivo = "Histórico salvo. Confira a permissão Gerenciar canais."
                elif isinstance(exc, RuntimeError) and str(exc).startswith(("Canal de transcripts", "Bot sem permissões")):
                    motivo = str(exc)
                try:
                    texto = (f"Pedido encerrado. Falha ao {etapa}. {motivo} "
                             "Nova tentativa automática em 60 segundos. Não repita a operação de estoque.")
                    async for msg in canal.history(limit=50):
                        if msg.author.id == self.bot.user.id and msg.content.startswith("Pedido encerrado. Falha ao "):
                            if msg.content != texto:
                                await msg.edit(content=texto, allowed_mentions=discord.AllowedMentions.none())
                            break
                    else:
                        from views.asas import RepetirFechamentoMush
                        await canal.send(texto, allowed_mentions=discord.AllowedMentions.none(), view=RepetirFechamentoMush() if ticket[12] == "Mush" else None)
                    self._avisados.add(canal_id)
                except discord.HTTPException:
                    pass
        finally:
            self._em_andamento.pop(canal_id, None)

    @processar_fechamentos.before_loop
    async def antes_processar_fechamentos(self):
        await self.bot.wait_until_ready()

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        from views.asas import encerrar
        if encerrar(channel.id, True):
            await atualizar_status_ticket(channel.id, "Fechado")

    @app_commands.command(
        name="painel",
        description="Escolher e publicar o painel de Robux ou de Asas Mush."
    )
    @app_commands.choices(tipo=[app_commands.Choice(name="Robux", value="robux"), app_commands.Choice(name="Asas Mush", value="asas")])
    async def painel(self, interaction: discord.Interaction, tipo: str | None = None):
        await self._publicar_painel(interaction, tipo)

    async def _publicar_painel(self, interaction, tipo):

        etapa = "Iniciando comando"

        try:
            # Confirma a interação
            etapa = "Confirmando interação"
            await interaction.response.defer(
                ephemeral=True,
                thinking=True
            )

            # Verifica permissão
            etapa = "Verificando permissão de Staff"
            print(f"[PAINEL] {etapa}")

            permitido = await asyncio.wait_for(
                is_staff(interaction),
                timeout=15
            )

            if not permitido:
                await interaction.followup.send(
                    "❌ Você não possui permissão.",
                    ephemeral=True
                )
                return

            if tipo is None:
                menu = discord.ui.View(timeout=180)
                usado = False

                async def escolher(clique, valor):
                    nonlocal usado
                    if clique.user.id != interaction.user.id or clique.channel_id != interaction.channel_id:
                        return await clique.response.send_message("Execute /painel no canal desejado.", ephemeral=True)
                    if usado:
                        return await clique.response.send_message("Escolha já registrada.", ephemeral=True)
                    usado = True
                    menu.stop()
                    try:
                        await self._publicar_painel(clique, valor)
                    finally:
                        try:
                            await interaction.edit_original_response(content="Seleção encerrada.", view=None)
                        except discord.HTTPException:
                            pass

                async def robux(clique):
                    await escolher(clique, "robux")

                async def asas(clique):
                    await escolher(clique, "asas")

                for nome, emoji, callback in [("Robux", "💰", robux), ("Asas Mush", "🪽", asas)]:
                    button = discord.ui.Button(label=nome, emoji=emoji, style=discord.ButtonStyle.primary)
                    button.callback = callback
                    menu.add_item(button)
                await interaction.followup.send(
                    "Qual painel você quer publicar neste canal?",
                    view=menu, ephemeral=True
                )
                return

            if tipo == "asas":
                from views.asas import publicar
                return await publicar(interaction)

            # Busca configurações
            etapa = "Carregando configurações"
            print(f"[PAINEL] {etapa}")

            config = await asyncio.wait_for(
                obter_configuracoes(),
                timeout=15
            )

            if not isinstance(config, dict):
                raise TypeError(
                    "obter_configuracoes() não retornou um dicionário."
                )

            # Cria embed
            etapa = "Montando embed"
            print(f"[PAINEL] {etapa}")

            enabled_methods = config.get("enabled_methods", {})
            korblox_enabled = bool(enabled_methods.get("Korblox", True))

            descricao_painel = config.get(
                "panel_description",
                "Escolha uma opção abaixo."
            )

            # Esconde a linha de Korblox da descrição quando o botão estiver desativado.
            if not korblox_enabled:
                descricao_painel = "\n".join(
                    linha
                    for linha in descricao_painel.splitlines()
                    if not (
                        "comprar" in linha.casefold()
                        and "korblox" in linha.casefold()
                    )
                ).strip()

            embed = discord.Embed(
                title=config.get(
                    "panel_title",
                    "🛒 Atendimento Campany"
                ),
                description=descricao_painel,
                color=discord.Color.blue()
            )

            # Localiza imagem
            etapa = "Localizando imagem"
            print(f"[PAINEL] {etapa}")

            image_path = (
                Path(__file__).resolve().parent.parent
                / "assets"
                / "campany-store.png"
            )

            if not image_path.is_file():
                raise FileNotFoundError(
                    f"Imagem não encontrada: {image_path}"
                )

            embed.set_image(
                url="attachment://campany-store.png"
            )

            embed.set_footer(
                text="Campany • Atendimento Automático"
            )

            # Cria botões
            etapa = "Criando botões"
            print(f"[PAINEL] {etapa}")

            view = AbrirTicket(korblox_enabled=korblox_enabled)

            # Envia painel
            etapa = "Enviando painel no Discord"
            print(f"[PAINEL] {etapa}")

            if interaction.channel is None:
                raise RuntimeError(
                    "Não foi possível identificar o canal."
                )

            arquivo = discord.File(
                str(image_path),
                filename="campany-store.png"
            )

            try:
                await asyncio.wait_for(
                    interaction.channel.send(
                        embed=embed,
                        view=view,
                        file=arquivo
                    ),
                    timeout=30
                )
            finally:
                arquivo.close()

            # Confirma sucesso
            await interaction.followup.send(
                "✅ Painel enviado com sucesso!",
                ephemeral=True
            )

            print("[PAINEL] Painel enviado com sucesso!")

        except asyncio.TimeoutError:
            logger.exception(
                f"[PAINEL] Tempo esgotado na etapa: {etapa}"
            )

            mensagem = (
                f"⏳ O comando demorou demais na etapa: **{etapa}**."
            )

            try:
                await interaction.followup.send(
                    mensagem,
                    ephemeral=True
                )
            except discord.HTTPException:
                pass

        except Exception as erro:
            logger.exception(
                f"[PAINEL] Erro na etapa: {etapa}"
            )

            mensagem = (
                f"❌ Erro ao executar o painel.\n"
                f"**Etapa:** {etapa}\n"
                f"**Erro:** `{type(erro).__name__}`"
            )

            try:
                if interaction.response.is_done():
                    await interaction.followup.send(
                        mensagem,
                        ephemeral=True
                    )
                else:
                    await interaction.response.send_message(
                        mensagem,
                        ephemeral=True
                    )
            except discord.HTTPException:
                logger.exception(
                    "[PAINEL] Não foi possível responder ao Discord."
                )



    @app_commands.command(
        name="canalavaliacao",
        description="Define onde serão publicadas as avaliações dos tickets de suporte.",
    )
    @app_commands.describe(canal="Canal de texto para receber as avaliações de suporte.")
    async def canalavaliacao(
        self,
        interaction: discord.Interaction,
        canal: discord.TextChannel,
    ):
        if interaction.guild is None:
            return await interaction.response.send_message(
                "❌ Este comando só pode ser usado dentro de um servidor.",
                ephemeral=True,
            )

        administradores_fixos = {
            1459424313483591711,
            1395249767671660584,
        }
        permitido = (
            interaction.user.id == interaction.guild.owner_id
            or interaction.user.id in administradores_fixos
            or interaction.user.guild_permissions.administrator
        )
        if not permitido:
            return await interaction.response.send_message(
                "❌ Apenas o dono ou administradores do servidor podem configurar o canal de avaliações.",
                ephemeral=True,
            )

        config = await obter_configuracoes()
        config["support_reviews_channel_id"] = canal.id
        await salvar_configuracoes(config)

        await interaction.response.send_message(
            f"✅ Canal de avaliações do suporte configurado: {canal.mention}.\n"
            "A partir de agora, as avaliações dos tickets de **Suporte Técnico** serão publicadas nesse canal. "
            "As avaliações de compras continuam no canal de avaliações já utilizado.",
            ephemeral=True,
        )

    @app_commands.command(
        name="reabrirticket",
        description="Reabrir um ticket encerrado e reativar os botões de atendimento."
    )
    async def reabrirticket(self, interaction: discord.Interaction):
        if not await is_staff(interaction):
            return await interaction.response.send_message(
                "❌ Apenas a equipe pode reabrir tickets.", ephemeral=True
            )

        if interaction.channel.id in self._em_andamento:
            return await interaction.response.send_message("O histórico está sendo salvo. Aguarde o fim da tentativa.", ephemeral=True)
        async with self._lock_ticket(interaction.channel.id):
            await self._reabrir_ticket(interaction)

    async def _reabrir_ticket(self, interaction: discord.Interaction):
        ticket = await buscar_ticket(interaction.channel.id)
        if ticket is None:
            return await interaction.response.send_message(
                "❌ Este canal não possui um ticket no banco de dados.", ephemeral=True
            )
        if ticket[12] == "Mush":
            return await interaction.response.send_message("Abra um novo pedido pelo catálogo.", ephemeral=True)
        if str(ticket[10]).casefold() != "fechado":
            return await interaction.response.send_message(
                "ℹ️ Este ticket já está aberto.", ephemeral=True
            )

        await interaction.response.defer(ephemeral=True)
        from views.botoes import TicketButtons, SupportTicketButtons
        from views.tutorial_gamepass import TutorialGamepassTicketButton

        eh_suporte = "suporte" in str(ticket[4] or "").casefold()
        painel = None
        avaliacoes = []
        async for msg in interaction.channel.history(limit=100):
            ids = {
                component.custom_id
                for row in msg.components
                for component in row.children
                if getattr(component, "custom_id", None)
            }
            if "assumir_ticket" in ids or "support_assumir_ticket" in ids:
                painel = msg
            if "avaliacao_iniciar" in ids or (
                msg.embeds and msg.embeds[0].title and
                msg.embeds[0].title.startswith("⭐ Avaliação")
            ):
                avaliacoes.append(msg)

        if painel is None:
            return await interaction.followup.send(
                "❌ Não encontrei a mensagem original com os botões. Nenhuma alteração foi feita.",
                ephemeral=True
            )

        if eh_suporte:
            view = SupportTicketButtons()
        else:
            vip_aplicado = bool(ticket[9]) or bool(ticket[14])
            view = TicketButtons(vip_aplicado=vip_aplicado)
            if ticket[12] == "Plus" and ticket[2]:
                from database.campany import pix_enviado
                view.assumir.disabled = await pix_enviado(interaction.channel.id)
            if str(ticket[12] or "") == "Gamepass":
                view.add_item(TutorialGamepassTicketButton())

        embed = painel.embeds[0].copy() if painel.embeds else None
        if embed is not None:
            linhas = (embed.description or "").splitlines()
            linhas = [
                "📌 **Status:** 🟢 Aguardando atendimento"
                if linha.startswith("📌 **Status:**") else linha
                for linha in linhas
            ]
            embed.description = "\n".join(linhas)
            embed.color = discord.Color.green()

        try:
            await painel.edit(embed=embed, view=view)
        except discord.HTTPException:
            return await interaction.followup.send(
                "❌ Não foi possível restaurar os botões. Verifique as permissões do bot.",
                ephemeral=True
            )

        from database.tickets import cancelar_fechamento
        await cancelar_fechamento(interaction.channel.id)
        if interaction.channel.topic == f"Encerrado {ticket[1]}":
            await interaction.channel.edit(topic=str(ticket[1]))
            cliente = interaction.guild.get_member(int(ticket[1]))
            if cliente is None:
                cliente = await interaction.guild.fetch_member(int(ticket[1]))
            perm = interaction.channel.overwrites_for(cliente)
            perm.view_channel = True
            perm.send_messages = True
            await interaction.channel.set_permissions(cliente, overwrite=perm)
        self._falhas_fechamento.pop(interaction.channel.id, None)
        # Restaura a permissão individual retirada de quem fechou o ticket.
        fechado_por = ticket[3]
        if fechado_por:
            membro = interaction.guild.get_member(int(fechado_por))
            if membro:
                overwrite = interaction.channel.overwrites_for(membro)
                if overwrite.send_messages is False:
                    overwrite.send_messages = None
                    try:
                        await interaction.channel.set_permissions(membro, overwrite=overwrite)
                    except discord.HTTPException:
                        pass

        # A avaliação anterior já não deve aceitar respostas.
        for msg in avaliacoes:
            try:
                await msg.edit(view=None)
            except discord.HTTPException:
                pass

        await interaction.followup.send(
            "✅ Ticket reaberto. Os botões do painel estão ativos novamente.",
            ephemeral=True
        )

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type != discord.InteractionType.component or not interaction.data:
            return
        codigo = interaction.data.get("custom_id", "")
        if codigo.startswith("mush2:"):
            from views.asas import tratar_catalogo
            await tratar_catalogo(interaction, codigo)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        """Notifica os dois responsáveis quando o cliente envia comprovante no ticket de compra."""
        if message.author.bot or message.guild is None or not message.attachments:
            return

        try:
            ticket = await buscar_ticket(message.channel.id)
            if ticket is None:
                return

            cliente_id = int(ticket[1])
            metodo = ticket[12] if len(ticket) > 12 and ticket[12] else "Outro"
            status = str(ticket[10] or "")
            if message.author.id != cliente_id or metodo not in PURCHASE_METHODS or status.casefold() == "fechado":
                return

            comprovantes = [anexo for anexo in message.attachments if eh_anexo_comprovante(anexo)]
            if not comprovantes:
                return

            config = await obter_configuracoes()
            mencoes, allowed_mentions = mencoes_administracao(config)
            nomes = discord.utils.escape_mentions(", ".join(anexo.filename for anexo in comprovantes)).replace("`", "")
            texto = (
                f"📎 **Comprovante recebido!**\n"
                f"Cliente: **{discord.utils.escape_mentions(message.author.display_name)}** (`{message.author.id}`)\n"
                f"Arquivo(s): `{nomes[:500]}`\n"
                f"{mencoes}"
            ).strip()
            extra = {}
            if metodo == "Mush":
                from views.asas import LiberarMush, registrar_comprovante
                if registrar_comprovante(message.guild.id, message.channel.id, cliente_id, message.id):
                    texto += "\n-# Moderação: confira o pagamento antes de liberar o link."
                    extra["view"] = LiberarMush()
            await message.channel.send(content=texto, allowed_mentions=allowed_mentions, **extra)
        except Exception:
            logger.exception("[TICKETS] Erro ao processar possível comprovante enviado no ticket.")



async def setup(bot):
    await bot.add_cog(Tickets(bot))


