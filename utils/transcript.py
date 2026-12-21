"""Arquivo privado de tickets, enviado antes de excluir o canal."""
import asyncio
import html
import re
import logging
import mimetypes
import tempfile
import zipfile
from pathlib import Path
from datetime import timezone

import aiosqlite
import discord
from database.database import DATABASE

CANAL_TRANSCRIPTS = 1579361831577718794


def esc(value):
    return html.escape(str(value if value is not None else ''), quote=True)


def link(url, label):
    url = str(url or '')
    if not url.startswith(('https://', 'http://', 'anexos/')):
        return esc(label)
    return f'<a href="{esc(url)}">{esc(label)}</a>'


def render_embed(embed):
    data = embed.to_dict()
    out = ['<div class="embed">']
    for key in ('author', 'title', 'description'):
        value = data.get(key)
        if isinstance(value, dict):
            value = value.get('name')
        if value:
            out.append(f'<div>{esc(value)}</div>')
    for field in data.get('fields', []):
        out.append(f'<div><b>{esc(field.get("name"))}</b><br>{esc(field.get("value"))}</div>')
    for key in ('image', 'thumbnail', 'video'):
        if data.get(key, {}).get('url'):
            out.append(link(data[key]['url'], f'Mídia do embed ({key})'))
    if data.get('url'):
        out.append(link(data['url'], 'Link do embed'))
    if data.get('footer', {}).get('text'):
        out.append(f'<small>{esc(data["footer"]["text"])}</small>')
    out.append('</div>')
    return ''.join(out)


class AnexoIncompleto(IOError):
    pass


async def salvar_anexo(attachment, path):
    import aiohttp
    tmp = path.with_suffix(path.suffix + ".part")
    motivo = ""
    try:
        for cached in (False, True):
            try:
                await asyncio.wait_for(attachment.save(tmp, use_cached=cached), timeout=12)
                tamanho = tmp.stat().st_size
                if tamanho == attachment.size:
                    tmp.replace(path)
                    return
                motivo = f"{tamanho} de {attachment.size} bytes"
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                motivo = type(exc).__name__
            tmp.unlink(missing_ok=True)
            if cached:
                await asyncio.sleep(2)
        raise AnexoIncompleto(f"Anexo {attachment.id} incompleto ({motivo})")
    finally:
        tmp.unlink(missing_ok=True)


async def salvar_anexo_ticket(channel, msg, attachment, path):
    # O arquivo do próprio produto pode ser recuperado mesmo se a CDN falhar.
    # Só aceita exatamente a foto do pedido vinculada a esta mensagem do bot.
    produto = msg.author.id == channel.guild.me.id and re.fullmatch(
        r"asa_[0-9]+[.](?:png|webp|jpg|jpeg|gif)", attachment.filename, re.I
    )
    if produto:
        async with aiosqlite.connect(str(DATABASE)) as db:
            existe = await (await db.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('mush_fotos','asas','reservas')"
            )).fetchone()
            if existe[0] == 3:
                row = await (await db.execute(
                    """SELECT f.dados FROM reservas r JOIN asas a ON r.asa=a.id
                       JOIN mush_fotos f ON f.asa=a.id
                       WHERE r.canal=? AND a.foto=? AND length(f.dados)>0""",
                    (channel.id, "attachment://" + attachment.filename)
                )).fetchone()
                if row:
                    await asyncio.to_thread(path.write_bytes, row[0])
                    return "Foto original do catálogo"
    try:
        try:
            await salvar_anexo(attachment, path)
        except AnexoIncompleto:
            nova = await channel.fetch_message(msg.id)
            atual = next((a for a in nova.attachments if a.id == attachment.id), None)
            if atual is None:
                raise
            await salvar_anexo(atual, path)
    except (AnexoIncompleto, discord.HTTPException, asyncio.TimeoutError) as exc:
        if not produto:
            raise AnexoIncompleto(f"Anexo {attachment.id} da mensagem {msg.id} indisponível") from exc
        logging.getLogger(__name__).warning("Foto de catálogo indisponível no ticket %s: %s", channel.id, attachment.id)
        return False
    return "Anexo"


async def gerar_transcript(channel, pasta):
    pasta = Path(pasta)
    anexos = pasta / 'anexos'
    anexos.mkdir()
    count = 0
    files = 0
    faltantes = 0
    doc = pasta / 'transcript.html'
    with doc.open('w', encoding='utf-8') as f:
        f.write('''<!doctype html><html lang="pt-BR"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Transcript</title><style>body{background:#181a20;color:#e5e7eb;font:15px system-ui;margin:24px auto;max-width:1000px;padding:0 16px}article{border-bottom:1px solid #343740;padding:14px 0;overflow-wrap:anywhere}small{color:#a6adba}a{color:#8cbaff}p,.embed{white-space:pre-wrap;margin:8px 0}.embed{border-left:3px solid #e9b949;background:#22252d;padding:10px}img,video{max-width:100%;max-height:620px;display:block;margin:8px 0}h1{font-size:24px}</style><body>''')
        f.write(f'<h1>#{esc(channel.name)}</h1><p>Ticket ID: {channel.id} • Horários em UTC</p>')
        async for msg in channel.history(limit=None, oldest_first=True):
            count += 1
            author = msg.author
            f.write(f'<article id="m{msg.id}"><b>{esc(author.display_name)}</b> <small>{esc(str(author))} • ID {author.id} • {esc(msg.created_at.astimezone(timezone.utc).isoformat())} • Mensagem {msg.id}</small>')
            if msg.edited_at:
                f.write(f'<small> • Editada: {esc(msg.edited_at.isoformat())}</small>')
            if msg.reference and msg.reference.message_id:
                f.write(f'<p>Resposta à mensagem <a href="#m{msg.reference.message_id}">{msg.reference.message_id}</a></p>')
            if msg.content:
                f.write(f'<p>{esc(msg.clean_content)}</p>')
            for embed in msg.embeds:
                f.write(render_embed(embed))
            for sticker in msg.stickers:
                f.write(f'<p>Sticker: {link(sticker.url, sticker.name)}</p>')
            for attachment in msg.attachments:
                # Nome local sem entrada do usuário; extensão limitada a caracteres seguros.
                suffix = Path(attachment.filename).suffix.lower()
                if not suffix.isascii() or not suffix[1:].isalnum() or len(suffix) > 12:
                    suffix = '.bin'
                local = f'{attachment.id}{suffix}'
                path = anexos / local
                try:
                    origem = await salvar_anexo_ticket(channel, msg, attachment, path)
                except (AnexoIncompleto, discord.HTTPException, asyncio.TimeoutError) as exc:
                    logging.getLogger(__name__).warning("Anexo indisponível no ticket %s: %s", channel.id, exc)
                    origem = False
                if origem is False:
                    faltantes += 1
                    f.write(f'<p><b>Anexo indisponível — não incluído no ZIP:</b> {esc(attachment.filename)} (ID {attachment.id}, {attachment.size} bytes). {link(attachment.url, "Link original (pode expirar)")}</p>')
                    continue
                files += 1
                rel = 'anexos/' + local
                mime = attachment.content_type or mimetypes.guess_type(attachment.filename)[0] or ''
                f.write(f'<p>{origem}: {link(rel, attachment.filename)} ({path.stat().st_size} bytes)</p>')
                if mime in ('image/png','image/jpeg','image/gif','image/webp','image/avif','image/bmp'):
                    f.write(f'<img loading="lazy" src="{esc(rel)}" alt="{esc(attachment.filename)}">')
                elif mime in ('video/mp4','video/webm'):
                    f.write(f'<video controls preload="none" src="{esc(rel)}"></video>')
                elif mime.startswith('audio/'):
                    f.write(f'<audio controls preload="none" src="{esc(rel)}"></audio>')
            f.write('</article>')
        f.write(f'<p>{count} mensagens • {files} anexos salvos • {faltantes} indisponíveis</p></body></html>')
    return count, files, faltantes


def compactar(pasta, destino):
    with zipfile.ZipFile(destino, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        for path in sorted(pasta.rglob('*')):
            if path.is_file():
                archive.write(path, path.relative_to(pasta))


async def arquivar_ticket(channel, ticket):
    """Só retorna após o envio do histórico, com registro explícito de anexos indisponíveis."""
    async with aiosqlite.connect(str(DATABASE)) as db:
        await db.execute('CREATE TABLE IF NOT EXISTS transcripts_enviados (ticket_id INTEGER PRIMARY KEY, mensagem_id INTEGER NOT NULL)')
        await db.commit()
        if await (await db.execute('SELECT 1 FROM transcripts_enviados WHERE ticket_id = ?', (channel.id,))).fetchone():
            return
    dest = channel.guild.get_channel(CANAL_TRANSCRIPTS)
    if dest is None:
        dest = await channel.guild.fetch_channel(CANAL_TRANSCRIPTS)
    if not isinstance(dest, discord.TextChannel) or dest.guild.id != channel.guild.id or dest.id == channel.id:
        raise RuntimeError('Canal de transcripts inválido')
    if dest.permissions_for(dest.guild.default_role).view_channel:
        raise RuntimeError('Canal de transcripts deve ser privado: remova Ver canal de @everyone')
    perms = dest.permissions_for(dest.guild.me)
    if not (perms.view_channel and perms.send_messages and perms.attach_files):
        raise RuntimeError('Bot sem permissões para enviar transcripts')
    with tempfile.TemporaryDirectory(prefix=f'ticket-{channel.id}-') as tmp:
        root = Path(tmp)
        content = root / 'conteudo'
        content.mkdir()
        count, files, faltantes = await gerar_transcript(channel, content)
        archive = root / f'ticket-{channel.id}.zip'
        await asyncio.to_thread(compactar, content, archive)
        limit = min(channel.guild.filesize_limit, 24 * 1024 * 1024) - 65536
        if limit <= 0:
            raise RuntimeError('Limite de upload inválido')
        size = archive.stat().st_size
        parts = (size + limit - 1) // limit
        embed = discord.Embed(title='📁 Transcript de ticket', color=discord.Color.gold(), description=f'Canal: {discord.utils.escape_markdown(channel.name)}\nID do ticket: `{channel.id}`\nCliente: <@{ticket[1]}> (`{ticket[1]}`)\nCategoria: {ticket[4]}\nRobux no ticket: {ticket[5]}\nValor informado: R$ {float(ticket[6] or 0):.2f}\nMensagens: {count} • Anexos salvos: {files} • Indisponíveis: {faltantes}')
        mentions = discord.AllowedMentions.none()
        if parts == 1:
            file = discord.File(archive)
            try:
                receipt = await dest.send(embed=embed, file=file, allowed_mentions=mentions)
            finally:
                file.close()
        else:
            # Partes binárias ordenadas; preserva todos os bytes mesmo acima do limite do Discord.
            with archive.open('rb') as source:
                for idx in range(1, parts + 1):
                    part = root / f'{archive.name}.{idx:04d}'
                    part.write_bytes(source.read(limit))
                    file = discord.File(part)
                    try:
                        await dest.send(content=f'Ticket `{channel.id}` — parte {idx}/{parts}', file=file, allowed_mentions=mentions)
                    finally:
                        file.close()
                    part.unlink()
            receipt = await dest.send(embed=embed, content=f'Arquivo dividido em {parts} partes. Baixe todas e una em ordem binária (Windows: `copy /b "ticket-{channel.id}.zip.0001"+"ticket-{channel.id}.zip.0002"+... "ticket-{channel.id}.zip"`, incluindo todas as partes). Depois extraia o ZIP e abra transcript.html.', allowed_mentions=mentions)
        async with aiosqlite.connect(str(DATABASE)) as db:
            await db.execute('INSERT OR IGNORE INTO transcripts_enviados VALUES (?, ?)', (channel.id, receipt.id))
            await db.commit()

