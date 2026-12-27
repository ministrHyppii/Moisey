import asyncio
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord

from cogs.bl_requests import submit_request
from cogs.punish import Punish, PunishModal
from db import Database
from perms import can_review_bl


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(tmp.name + "/test.db")
        await self.db.connect()
        self.addAsyncCleanup(self.db.close)
        await self.db.set_settings(1, mode="moderator", head_role_id=10, bl_channel_id=20, bl_action="ban")
        await self.db.bind_role(1, 11, 1)
        await self.db.bind_role(1, 12, 2)
        self.log = SimpleNamespace(send=AsyncMock(return_value=SimpleNamespace(jump_url="https://discord.com/log")))
        self.guild = SimpleNamespace(id=1, name="Test", ban=AsyncMock(), get_member_named=lambda _: None,
                                     get_channel=lambda cid: self.log if cid == 20 else None,
                                     get_member=lambda uid: self.target if uid == self.target.id else None)
        self.target = self.member(123456789012345678, 12)
        self.author = self.member(41, 12)
        self.deputy = self.member(42, 11)
        self.head = self.member(43, 10)
        self.bot = SimpleNamespace(db=self.db, get_guild=lambda _: self.guild, add_view=Mock())
        self.cog = Punish(self.bot)
        self.msg = SimpleNamespace(id=100, edit=AsyncMock(), reply=AsyncMock(), jump_url="https://discord.com/req")
        self.channel = SimpleNamespace(send=AsyncMock(return_value=self.msg))

    def member(self, uid, role):
        return SimpleNamespace(id=uid, guild=self.guild, roles=[SimpleNamespace(id=role)],
                               name=str(uid), display_name=str(uid), mention=f"<@{uid}>")

    def interaction(self, user):
        return SimpleNamespace(guild=self.guild, message=self.msg, user=user, channel=self.channel,
                               permissions=discord.Permissions.all(), response=AsyncMock(), followup=AsyncMock())

    async def submit(self):
        await submit_request(self.cog, self.interaction(self.author), self.target.mention,
                             "Другой", "Причина", "Условие")
        kw = self.channel.send.call_args.kwargs
        self.msg.embeds = [kw["embed"]]
        self.assertTrue(kw["view"].is_persistent())
        self.assertEqual(len(kw["view"].children), 2)
        self.assertFalse(await self.db.all("SELECT * FROM punishments"))
        self.log.send.assert_not_awaited()
        self.guild.ban.assert_not_awaited()

    async def test_same_modal_and_no_direct_permission(self):
        inter = self.interaction(self.author)
        await self.cog.slash_bl_request.callback(self.cog, inter)
        modal = inter.response.send_modal.call_args.args[0]
        direct = PunishModal(self.cog, self.author, "bl", "add")
        self.assertEqual(len(modal.children), 4)
        self.assertEqual([x.max_length for x in modal.children], [x.max_length for x in direct.children])
        ok, _ = await self.cog.issue(self.guild, self.author, "bl", self.target.mention, "reason")
        self.assertFalse(ok)

    async def test_approval_after_restart_once(self):
        await self.submit()
        await self.db.close()
        await self.db.connect()
        cog = Punish(self.bot)
        await cog.cog_load()
        self.bot.add_view.assert_called_once_with(cog.review_view)
        await asyncio.gather(*(cog.review_view.review(self.interaction(self.deputy), True) for _ in range(2)))
        self.log.send.assert_awaited_once()
        self.guild.ban.assert_awaited_once_with(self.target, reason="ЧС: Причина")
        row, = await self.db.all("SELECT * FROM punishments")
        self.assertEqual((row["status"], row["kind"], row["reason"], row["cond"], row["issuer_id"]),
                         ("active", "bl", "Причина", "Условие", self.deputy.id))
        self.assertIsNone(self.msg.edit.call_args.kwargs["view"])
        self.assertIsNone(await self.db.bl_request(100, 1))
        self.msg.reply.assert_not_awaited()

    async def test_unauthorized_then_rejection(self):
        await self.submit()
        for decision in (True, False):
            await self.cog.review_view.review(self.interaction(self.author), decision)
        self.msg.edit.assert_not_awaited()
        self.msg.reply.assert_not_awaited()
        self.assertIsNotNone(await self.db.bl_request(100, 1))
        await self.cog.review_view.review(self.interaction(self.head), False)
        await self.cog.review_view.review(self.interaction(self.deputy), True)
        self.msg.reply.assert_awaited_once()
        self.assertIn(self.author.mention, self.msg.reply.call_args.args[0])
        self.assertEqual(self.msg.reply.call_args.kwargs["allowed_mentions"].to_dict()["users"], [41])
        self.assertIsNone(await self.db.bl_request(100, 1))
        self.assertFalse(await self.db.all("SELECT * FROM punishments"))
        self.log.send.assert_not_awaited()
        self.guild.ban.assert_not_awaited()

    async def test_failed_publication_can_retry(self):
        await self.submit()
        self.log.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "Denied")
        await self.cog.review_view.review(self.interaction(self.head), True)
        self.assertIsNotNone(await self.db.bl_request(100, 1))
        self.assertFalse(await self.db.all("SELECT * FROM punishments"))
        self.guild.ban.assert_not_awaited()
        self.msg.edit.assert_not_awaited()
        self.log.send.side_effect = None
        await self.cog.review_view.review(self.interaction(self.head), True)
        self.guild.ban.assert_awaited_once()

    async def test_custom_role_and_reset(self):
        await self.db.set_bl_review_role(1, 12)
        self.assertTrue(await can_review_bl(self.db, self.author))
        self.assertTrue(await can_review_bl(self.db, self.head))
        self.assertFalse(await can_review_bl(self.db, self.deputy))
        await self.db.set_bl_review_role(1, None)
        self.assertTrue(await can_review_bl(self.db, self.deputy))
        self.assertFalse(await can_review_bl(self.db, self.author))

    async def test_conflicting_decisions(self):
        await self.submit()
        await asyncio.gather(self.cog.review_view.review(self.interaction(self.head), False),
                             self.cog.review_view.review(self.interaction(self.deputy), True))
        self.assertEqual(self.msg.reply.await_count + self.log.send.await_count, 1)
        self.msg.edit.assert_awaited_once()

    async def test_watcher_does_not_ban(self):
        await self.db.set_settings(1, mode="watcher")
        await self.submit()
        await self.cog.review_view.review(self.interaction(self.deputy), True)
        self.guild.ban.assert_not_awaited()
        self.log.send.assert_awaited_once()
        self.assertIsNotNone(await self.db.one("SELECT * FROM punishments WHERE status='active'"))

    async def test_direct_bl_prevents_duplicate(self):
        await self.submit()
        ok, _ = await self.cog.issue(self.guild, self.head, "bl", self.target.mention, "direct")
        self.assertTrue(ok)
        await self.cog.review_view.review(self.interaction(self.deputy), True)
        self.log.send.assert_awaited_once()
        self.guild.ban.assert_awaited_once()
        self.assertEqual(len(await self.db.all("SELECT * FROM punishments")), 1)
