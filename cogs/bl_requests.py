"""Публичные заявки на ЧС. Одна постоянная пара кнопок обслуживает все сообщения."""
import discord

from config import BLURPLE, GREEN, RED
from perms import can_review_bl, configured
from util import ID_RE, STEAM_RE, err_embed, issuer_display, ok_embed, resolve_target


async def submit_request(cog, inter, target, who, reason, cond):
    db = cog.bot.db
    guild = inter.guild
    if not configured(await db.settings(guild.id)):
        return err_embed("Сначала настройте сервер через `m!setup`.")
    can_send = (inter.permissions.send_messages_in_threads if isinstance(inter.channel, discord.Thread)
                else inter.permissions.send_messages)
    if not can_send:
        return err_embed("У вас нет права писать в этот канал.")
    target, reason, cond = target.strip(), reason.strip(), cond.strip()
    if not reason or not cond:
        return err_embed("Укажите причину и условие снятия ЧС.")
    match = ID_RE.fullmatch(target)
    if match and int(match.group(1) or match.group(2)) >= 2**63:
        return err_embed("Проверьте ID участника Discord.")
    player, member, _ = await resolve_target(cog.bot, guild, target, create=False)
    # Фиксируем Discord ID, чтобы смена ника не перенаправила ЧС другому участнику.
    if player and player["discord_id"]:
        target = f"<@{player['discord_id']}>"
    elif member:
        target = member.mention
    elif not (match or STEAM_RE.fullmatch(target)
              or (2 <= len(target.lstrip("@")) <= 32 and "\n" not in target)):
        return err_embed("Укажите участника Discord, игровой ник или Steam ID.")

    issuer = issuer_display(guild, inter.user, who)
    embed = discord.Embed(title="⏳ Запрос ЧС", color=BLURPLE, timestamp=discord.utils.utcnow())
    embed.add_field(name="Кому", value=discord.utils.escape_markdown(target))
    embed.add_field(name="Кто выдаёт", value=issuer)
    embed.add_field(name="Автор запроса", value=inter.user.mention)
    embed.add_field(name="За что", value=reason, inline=False)
    embed.add_field(name="Условие снятия", value=cond, inline=False)
    try:
        msg = await inter.channel.send(embed=embed, view=cog.review_view)
    except discord.HTTPException:
        return err_embed("Не удалось отправить запрос. Проверьте права бота в этом канале.")
    await db.save_bl_request(msg.id, guild.id, inter.user.id, target, issuer, reason, cond)
    return ok_embed(f"[Запрос ЧС отправлен на рассмотрение]({msg.jump_url})")


class ReviewView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(emoji="✅", style=discord.ButtonStyle.success, custom_id="bl:approve")
    async def approve(self, inter, button):
        await self.review(inter, True)

    @discord.ui.button(emoji="❌", style=discord.ButtonStyle.danger, custom_id="bl:reject")
    async def reject(self, inter, button):
        await self.review(inter, False)

    async def review(self, inter, approve):
        await inter.response.defer(ephemeral=True, thinking=True)
        guild, msg = inter.guild, inter.message
        db = self.cog.bot.db
        async with self.cog.bl_locks[guild.id]:
            if not await can_review_bl(db, inter.user):
                return await inter.followup.send("У вас нет права рассматривать запросы ЧС.", ephemeral=True)
            req = await db.bl_request(msg.id, guild.id)
            if not req:
                return await inter.followup.send("Запрос уже рассмотрен или недоступен.", ephemeral=True)

            if approve:
                settings = await db.settings(guild.id)
                if not configured(settings) or not guild.get_channel(settings["bl_channel_id"]):
                    return await inter.followup.send(
                        "Проверьте настройки сервера и канал ЧС (`m!set blacklist #канал`).", ephemeral=True)
                ok, result = await self.cog._issue(
                    guild, inter.user, settings, "bl", req["target"], req["reason"], req["who"], req["cond"],
                    request=req)
                if not ok:
                    return await inter.followup.send(embed=result, ephemeral=True)
            else:
                author = discord.Object(id=req["author_id"])
                try:
                    await msg.reply(f"<@{author.id}>, ваш запрос ЧС отклонён.",
                                    allowed_mentions=discord.AllowedMentions(
                                        everyone=False, roles=False, users=[author], replied_user=False))
                except discord.HTTPException:
                    return await inter.followup.send("Не удалось уведомить автора. Попробуйте ещё раз.", ephemeral=True)
                await db.close_bl_request(msg.id)
                result = ok_embed("Запрос отклонён. Автор уведомлён.")

        embed = msg.embeds[0].copy()
        embed.title = "✅ Запрос ЧС одобрен" if approve else "❌ Запрос ЧС отклонён"
        embed.color = GREEN if approve else RED
        embed.add_field(name="Решение принял(а)", value=inter.user.mention, inline=False)
        try:
            await msg.edit(embed=embed, view=None)
        except discord.HTTPException:
            result.add_field(name="Внимание", value="Решение сохранено, но сообщение не удалось обновить.")
        await inter.followup.send(embed=result, ephemeral=True)
