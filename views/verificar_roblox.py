"""Consulta da Roblox e navegação das boas-vindas. Os cargos usam o mesmo fluxo no painel."""
import asyncio
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone

import aiohttp
import discord

from config import (GUILD_ID, CANAL_AVALIACOES, CANAL_AVISOS, CANAL_PEDIDOS,
                    CANAL_ESTOQUE, CANAL_VALORES, CARGO_AGUARDANDO, CARGO_LIBERADO)
from database import campany as db

COMUNIDADES = {"857720455": "Campany", "1049350210": "KageNexus"}


ROBLOX_API_KEY = os.getenv("ROBLOX_API_KEY", "").strip()


async def buscar_id_roblox(username: str):
    """Converte o nome de usuário Roblox em userId."""
    url = "https://users.roblox.com/v1/usernames/users"
    payload = {"usernames": [username], "excludeBannedUsers": False}
    timeout = aiohttp.ClientTimeout(total=15)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=payload) as response:
            if response.status != 200:
                raise RuntimeError(
                    f"Não consegui consultar o usuário Roblox (HTTP {response.status})."
                )
            data = await response.json()

    usuarios = data.get("data", [])
    if not usuarios:
        return None, None
    return int(usuarios[0]["id"]), usuarios[0].get("name", username)


async def consultar_entrada_grupo(session, group_id: str, user_id: int):
    """Consulta a associação e a data de entrada, quando a API fornece createTime."""
    url = f"https://apis.roblox.com/cloud/v2/groups/{group_id}/memberships"
    params = {
        "filter": f"user == 'users/{user_id}'",
        "maxPageSize": "10",
    }

    async with session.get(
        url,
        params=params,
        headers={"x-api-key": ROBLOX_API_KEY},
    ) as response:
        if response.status == 401:
            raise RuntimeError("Chave Roblox inválida ou não autorizada (HTTP 401).")
        if response.status == 403:
            raise RuntimeError(
                "A Roblox negou o acesso (HTTP 403). Confira as permissões de leitura das duas comunidades."
            )
        if response.status == 429:
            raise RuntimeError("Limite de consultas Roblox atingido. Tente novamente em alguns instantes.")
        if response.status != 200:
            raise RuntimeError(f"Erro na API Roblox (HTTP {response.status}). Tente novamente.")
        data = await response.json()

    memberships = data.get("groupMemberships", [])
    if not isinstance(memberships, list) or (not memberships and data.get("nextPageToken")):
        raise RuntimeError("Resposta incompleta do Roblox. Tente novamente.")
    if not memberships:
        return {"membro": False, "createTime": None}
    if memberships[0].get("user") != f"users/{user_id}":
        raise RuntimeError("Não consegui confirmar a conta retornada pelo Roblox.")
    return {
        "membro": True,
        "createTime": memberships[0].get("createTime"),
    }


def calcular_dias(create_time: str):
    entrada = datetime.fromisoformat(create_time.replace("Z", "+00:00"))
    if entrada.tzinfo is None:
        entrada = entrada.replace(tzinfo=timezone.utc)
    agora = datetime.now(timezone.utc)
    return max(0, (agora - entrada).days), entrada


SERVIDOR = int(os.getenv("GUILD_ID") or GUILD_ID)
PRAZO = 15 * 86400
LINKS = {gid: f"https://www.roblox.com/pt/communities/{gid}/{nome}#!/about"
         for gid, nome in COMUNIDADES.items()}
log = logging.getLogger(__name__)
print("[ROBLOX] Consulta de dias por nick, sem código de perfil.")


def canal(nome, cid):
    return f"[{nome}](https://discord.com/channels/{SERVIDOR}/{cid})"


def tela(titulo, texto):
    return discord.Embed(title=titulo, description=texto, color=discord.Color.blurple())


def inicio():
    return tela("Olá, seja bem-vindo(a) à Campany! 👋",
                "Veio comprar Robux? Clique abaixo para conhecer as comunidades, conferir os prazos e saber onde fazer seu pedido.")


def atalhos():
    return "\n".join([canal("🛒 Fazer um pedido", CANAL_PEDIDOS),
                      canal("📦 Estoque de Robux", CANAL_ESTOQUE),
                      canal("💰 Valores", CANAL_VALORES)])


class Persistente(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)


class Inicio(Persistente):
    @discord.ui.button(label="Robux", emoji="💎", style=discord.ButtonStyle.primary, custom_id="campany:boas:robux")
    async def robux(self, interaction, button):
        embed = tela("Como comprar Robux por Grupo",
            "É muito importante entrar **nas duas comunidades**, KageNexus e Campany. "
            "Para receber por Grupo, você precisa estar há **pelo menos 15 dias em cada uma**. "
            "O prazo conta a partir da entrada mais recente.\n\n"
            "Depois desse prazo, abra um ticket de compra e informe seu nome de usuário do Roblox. "
            "O pagamento é antecipado e, após a confirmação, os Robux caem na hora.\n\n"
            f"Depois da entrega, deixe uma avaliação em {canal('⭐・avaliação', CANAL_AVALIACOES)}. "
            "Não precisa enviar foto, basta escrever como foi o atendimento. Agradecemos desde já!\n\n"
            "Entre pelos dois links abaixo e confirme quando terminar.")
        await interaction.response.edit_message(embed=embed, view=Comunidades())


class Comunidades(Persistente):
    def __init__(self):
        super().__init__()
        for gid in reversed(COMUNIDADES):
            self.add_item(discord.ui.Button(label=COMUNIDADES[gid], url=LINKS[gid], row=0))

    @discord.ui.button(label="Já entrei nas duas comunidades", style=discord.ButtonStyle.success,
                       custom_id="campany:boas:entrei", row=1)
    async def entrei(self, interaction, button):
        await interaction.response.edit_message(
            embed=tela("📣 Canal de avisos",
                       f"Este é o nosso {canal('canal de avisos', CANAL_AVISOS)}. "
                       "Aqui informamos tudo sobre reposições de estoque, novidades, próximos lançamentos e atualizações.\n\n"
                       "Agora clique abaixo e digite seu nome de usuário do Roblox para conferir sua entrada nas duas comunidades."),
            view=Avisos())


class Avisos(Persistente):
    @discord.ui.button(label="Informar nick do Roblox", style=discord.ButtonStyle.primary, custom_id="campany:boas:nick")
    async def nick(self, interaction, button):
        await interaction.response.send_modal(VerificarRobloxModal(editar=True))

    @discord.ui.button(label="Voltar", custom_id="campany:boas:voltar")
    async def voltar(self, interaction, button):
        await interaction.response.edit_message(embed=inicio(), view=Inicio())


class Repetir(Persistente):
    def __init__(self, faltam=()):
        super().__init__()
        for gid in faltam:
            self.add_item(discord.ui.Button(label=f"Entrar em {COMUNIDADES[gid]}", url=LINKS[gid], row=0))

    @discord.ui.button(label="Verificar novamente", style=discord.ButtonStyle.primary, row=1,
                       custom_id="campany:boas:repetir")
    async def verificar(self, interaction, button):
        await interaction.response.send_modal(VerificarRobloxModal(editar=True))


async def consultar(roblox_id):
    if not ROBLOX_API_KEY:
        raise RuntimeError("A equipe precisa configurar ROBLOX_API_KEY para as duas comunidades.")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        dados = await asyncio.gather(*(consultar_entrada_grupo(session, gid, roblox_id) for gid in COMUNIDADES))
    return dict(zip(COMUNIDADES, dados))


def entradas(resultados, anterior, agora):
    """Com createTime ausente, nunca presumir tempo anterior à primeira presença verificada."""
    datas = {}
    colunas = {"857720455": "campany", "1049350210": "kage"}
    for gid in COMUNIDADES:
        item = resultados[gid]
        if not item["membro"]:
            datas[gid] = None
        elif item["createTime"] and not item["createTime"].startswith("0001-"):
            datas[gid] = calcular_dias(item["createTime"])[1].timestamp()
        else:
            datas[gid] = (anterior[colunas[gid]] if anterior else None) or agora
    return datas


def resumo(nick, datas, resultados, agora):
    embed = tela("Verificação das comunidades", f"Conta Roblox • **{discord.utils.escape_markdown(nick)}**")
    for gid, ts in datas.items():
        if ts is None:
            texto = "❌ Ainda não participa"
        else:
            data = resultados[gid]["createTime"]
            tipo = "Entrada" if data and not data.startswith("0001-") else "Primeira presença confirmada"
            texto = f"✅ {max(0,int((agora-ts)//86400))} dias • {tipo} <t:{int(ts)}:f>"
        embed.add_field(name=COMUNIDADES[gid], value=texto, inline=False)
    return embed


async def aplicar_cargos(membro, alvo):
    guild = membro.guild
    cargos = {cid: guild.get_role(cid) for cid in (CARGO_AGUARDANDO, CARGO_LIBERADO)}
    if not all(cargos.values()):
        raise RuntimeError("Cargo de prazo não encontrado no servidor.")
    if alvo and cargos[alvo] not in membro.roles:
        await membro.add_roles(cargos[alvo], reason="Prazo de participação nas duas comunidades Roblox")
    for cid, cargo in cargos.items():
        if cid != alvo and cargo in membro.roles:
            await membro.remove_roles(cargo, reason="Atualização do prazo das comunidades Roblox")


async def sincronizar(membro, rid, nick, resultados, anterior, agora):
    """O prazo é o do nick informado. A consulta não atesta a titularidade da conta."""
    datas = entradas(resultados, anterior, agora)
    faltam = [gid for gid, ts in datas.items() if ts is None]
    prazo = None if faltam else max(datas.values()) + PRAZO
    alvo = None if faltam else (CARGO_LIBERADO if agora >= prazo else CARGO_AGUARDANDO)
    estado = {None: "incompleto", CARGO_LIBERADO: "liberado", CARGO_AGUARDANDO: "aguardando"}[alvo]
    await db.salvar_vinculo(SERVIDOR, membro.id, rid, nick, datas["857720455"], datas["1049350210"],
                            agora+300, "pendente")
    try:
        await aplicar_cargos(membro, alvo)
    except (discord.HTTPException, RuntimeError):
        log.exception("Falha ao atualizar cargos para %s", membro.id)
        return "pendente", prazo
    await db.agendar(SERVIDOR, membro.id, prazo if alvo == CARGO_AGUARDANDO else None, estado)
    return estado, prazo


async def obter_membro(client, uid):
    guild = client.get_guild(SERVIDOR)
    if not guild:
        raise RuntimeError("Não consegui acessar o servidor Campany.")
    return guild.get_member(uid) or await guild.fetch_member(uid)


async def resultado(interaction, rid, nick):
    uid = interaction.user.id
    membro = await obter_membro(interaction.client, uid)
    anterior = await db.vinculo(SERVIDOR, uid)
    if anterior and anterior["roblox_id"] != rid:
        anterior = None
    resultados = await consultar(rid)
    agora = time.time()
    datas = entradas(resultados, anterior, agora)
    embed = resumo(nick, datas, resultados, agora)
    faltam = [gid for gid, ts in datas.items() if ts is None]
    # O nick de outra pessoa continua consultável, sem transferir seu cadastro.
    if anterior or not faltam:
        try:
            estado, prazo = await sincronizar(membro, rid, nick, resultados, anterior, agora)
        except sqlite3.IntegrityError as erro:
            if getattr(erro, "sqlite_errorname", None) != "SQLITE_CONSTRAINT_UNIQUE":
                raise
            embed.add_field(name="Consulta de dias", value="Esse nick já está cadastrado em outro Discord. Seus cargos não foram alterados.", inline=False)
            return embed, Repetir()
    if faltam:
        embed.add_field(name="Falta entrar", value="Entre pelas opções abaixo e verifique novamente.", inline=False)
        return embed, Repetir(faltam)
    if estado == "pendente":
        embed.add_field(name="Verificação salva", value="Não consegui atualizar seus cargos. Vou tentar novamente. Avise a equipe se persistir.", inline=False)
    elif estado == "liberado":
        embed.add_field(name="✅ Cargo +15 dias", value="A conta informada completou 15 dias nas duas comunidades.", inline=False)
    else:
        embed.add_field(name="⏳ Cargo -14 dias",
            value=f"Previsão para +15 dias em <t:{int(prazo)}:f> (<t:{int(prazo)}:R>). "
                  "Permaneça nas duas comunidades. A troca de cargo será automática.", inline=False)
    embed.add_field(name="Canais da Campany", value=atalhos(), inline=False)
    return embed, Repetir()


async def processar(interaction, nick):
    try:
        rid, nick = await buscar_id_roblox(nick)
        if not rid:
            raise RuntimeError("Não encontrei esse usuário. Digite o nome da conta, sem @, em vez do nome de exibição.")
        async with interaction.client.get_cog("BoasVindas").trava(interaction.user.id):
            embed, view = await resultado(interaction, rid, nick)
    except RuntimeError as erro:
        embed, view = tela("Verificação indisponível", str(erro)), Repetir()
    except Exception:
        log.exception("Erro na verificação Roblox")
        embed, view = tela("Verificação indisponível", "Não consegui concluir a consulta. Tente novamente em instantes."), Repetir()
    await interaction.edit_original_response(content=None, embed=embed, view=view)


class VerificarRobloxModal(discord.ui.Modal, title="Verificar tempo nas comunidades"):
    username = discord.ui.TextInput(label="Seu nome de usuário do Roblox", placeholder="Use o nome de usuário, sem @",
                                    min_length=3, max_length=20, required=True)

    def __init__(self, editar=False):
        super().__init__()
        self.editar = editar

    async def on_submit(self, interaction):
        # No painel público crie uma resposta privada. Na DM atualize a mesma tela.
        if self.editar:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        await processar(interaction, self.username.value.strip().lstrip("@"))
