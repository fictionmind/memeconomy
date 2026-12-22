import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import discord
from discord.ext import commands
from discord.ext.commands.view import StringView

import bot
import check
from db import Database, period_bounds

TZ = bot.TIMEZONE
CH = 555


def at(*args):
    return datetime(*args, tzinfo=TZ)


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.dir.name, "t.db"), 10)
        for name, value in (("db", self.db), ("WATCHED_CHANNEL_ID", CH), ("LEADERBOARD_CHANNEL_ID", CH)):
            p = patch.object(bot, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def post(self, mid, author, kind="image", cost=0):
        return self.db.charge_post(mid, author, f"u{author}", kind, cost, 1)

    def react(self, mid, user, emoji="x", reward=1, now=None):
        return self.db.add_reaction(mid, user, emoji, reward, "kek", 3, now)


class Economy(Base):
    def test_charge_until_broke(self):
        self.assertEqual([self.post(i, 1, cost=3) for i in range(4)], ["ok"] * 3 + ["broke"])
        self.assertEqual(self.db.get_tokens(1), 1)
        self.assertIsNone(self.db.get_post(3))

    def test_one_vote_per_user_and_removal(self):
        self.post(1, 1)
        self.react(1, 2, "a", 2)
        self.react(1, 2, "b", 2)
        self.assertEqual(self.db.get_tokens(1), 12)
        self.db.remove_reaction(1, 2, "a")
        self.assertEqual(self.db.get_tokens(1), 12)
        self.db.remove_reaction(1, 2, "b")
        self.db.remove_reaction(1, 2, "b")
        self.assertEqual(self.db.get_tokens(1), 10)

    def test_toggling_creates_no_tokens(self):
        self.post(1, 1)
        self.react(1, 2, reward=2)
        self.db.add_tokens(1, -11)  # spent; 1 left
        for _ in range(3):
            self.db.remove_reaction(1, 2, "x")
            self.assertEqual(self.db.get_tokens(1), 0)
            self.react(1, 2, reward=2)
            self.assertEqual(self.db.get_tokens(1), 1)

    def test_old_reaction_after_reset(self):
        self.post(1, 1)
        self.react(1, 2, now=100)
        self.db.weekly_reset(10, 20)
        self.db.remove_reaction(1, 2, "x")
        self.assertEqual(self.db.get_tokens(1), 11)
        self.react(1, 2, now=900)
        self.assertEqual(self.db.get_tokens(1), 11)
        self.assertEqual(self.db.conn.execute("SELECT created_at FROM votes").fetchall(), [(100,)])

    def test_kek_refund_once(self):
        self.post(1, 1, "text", 3)
        self.assertEqual([self.react(1, u, "kek") for u in (2, 3, 4, 5)], [0, 0, 3, 0])
        self.assertEqual(self.db.get_tokens(1), 10)

    def test_json_import_once(self):
        path = os.path.join(self.dir.name, "tokens.json")
        with open(path, "w") as f:
            json.dump({"1": {"tokens": 7, "reacted_messages": {"99": True}, "kek_refunded": ["98"]}}, f)
        self.assertEqual(self.db.import_json(path, 1), 1)
        self.db.add_tokens(1, 5)
        self.assertEqual(self.db.import_json(path, 1), 0)
        self.assertEqual(self.db.get_tokens(1), 12)
        self.post(99, 2)
        self.react(99, 1)
        self.assertEqual(self.db.get_tokens(2), 10)  # already rewarded in the old version

    def test_resets_catch_up(self):
        self.db.add_tokens(1, 40)
        self.db.add_tokens(2, -9)
        bot.run_resets(date(2026, 12, 15))  # first run only records the date
        self.assertEqual(self.db.get_tokens(2), 1)
        bot.run_resets(date(2026, 12, 16))
        self.assertEqual((self.db.get_tokens(1), self.db.get_tokens(2)), (50, 10))
        bot.run_resets(date(2026, 12, 22))  # Sunday the 20th was missed
        self.assertEqual(self.db.get_tokens(1), 20)
        self.db.add_tokens(1, 40)
        bot.run_resets(date(2026, 12, 22))
        self.assertEqual(self.db.get_tokens(1), 60)

    def test_weekly_reset_keeps_up_to_20(self):
        before = {1: 0, 2: 4, 3: 10, 4: 15, 5: 20, 6: 40}
        for uid, tokens in before.items():
            self.db.add_tokens(uid, tokens - 10)
        bot.run_resets(date(2027, 1, 2))
        bot.run_resets(date(2027, 1, 3))  # Sunday
        self.assertEqual([self.db.get_tokens(u) for u in before], [10, 10, 10, 15, 20, 20])


class Leaderboards(Base):
    def test_bounds(self):
        now = at(2026, 12, 22, 16)
        self.assertEqual(period_bounds("week", now), (at(2026, 12, 21), at(2026, 12, 28)))
        self.assertEqual(period_bounds("month", now), (at(2026, 12, 1), at(2027, 1, 1)))
        self.assertEqual(period_bounds("month", at(2027, 1, 31), True), (at(2026, 12, 1), at(2027, 1, 1)))
        self.assertEqual(period_bounds("year", now, True), (at(2025, 1, 1), at(2026, 1, 1)))
        # week with the DST switch is 169 hours long
        a, b = period_bounds("week", at(2026, 10, 25, 12))
        self.assertEqual(b.timestamp() - a.timestamp(), 169 * 3600)

    def test_ranking(self):
        for mid, author in ((1, 1), (2, 1), (3, 2), (4, 3), (5, 4)):
            self.post(mid, author)
        self.post(6, 5, "text")
        w = int(at(2026, 12, 21).timestamp())
        for mid, user in ((1, 10), (2, 10), (3, 10), (3, 11), (5, 10), (6, 10)):
            self.react(mid, user, now=w)
        self.react(4, 10, now=w - 1)  # previous week
        self.db.mark_deleted([5])
        now = at(2026, 12, 22)
        week = self.db.top_memers(*period_bounds("week", now))
        self.assertEqual([(r[0], r[2], r[3]) for r in week], [(2, 2, 1), (1, 2, 2)])
        self.assertEqual(len(self.db.top_memers(*period_bounds("month", now))), 3)

    async def test_announcements(self):
        channel = MagicMock(send=AsyncMock(), fetch_message=AsyncMock(
            return_value=message(1, member(1), files=["image/png"])))
        channel.guild.get_member.return_value = None
        self.post(1, 1)
        self.react(1, 2, now=int(at(2026, 12, 30).timestamp()))
        with patch.object(bot.bot, "get_channel", return_value=channel):
            await bot.announce_finished(at(2026, 12, 31, 23, 59))
            channel.send.assert_not_awaited()
            await bot.announce_finished(at(2027, 1, 1))
            await bot.announce_finished(at(2027, 1, 1, 0, 1))
            await bot.announce_finished(at(2027, 1, 4))
        texts = [c.args[0] for c in channel.send.await_args_list]
        self.assertEqual([t.split("\n")[0] for t in texts], [
            "🏆 **Monthly Top Memers** · December 2026",
            "🏆 **Yearly Top Memers** · 2026",
            "🏆 **Weekly Top Memers** · 28 Dec – 03 Jan 2027"])
        self.assertIn("🥇 **u1** — 1 reaction · 1 meme", texts[0])
        self.assertIn("Meme of the Week", texts[2])
        self.assertIn("+10 tokens", texts[2])
        self.assertEqual(self.db.get_tokens(1), 71)  # 1 reaction + 20 month + 30 year + 10 week
        self.assertIsNotNone(channel.send.await_args.kwargs["embed"])


def message(mid, author, content="", files=(), type=discord.MessageType.default, data=""):
    return MagicMock(id=mid, author=author, content=content, type=type, channel=NS(id=CH),
                     attachments=[NS(content_type=t, filename="f", size=9, url="http://x/f.png",
                                     read=AsyncMock(return_value=f"{mid}{data}".encode())) for t in files],
                     created_at=datetime.now(TZ), delete=AsyncMock(), add_reaction=AsyncMock())


def member(uid, *roles):
    old = datetime.now(TZ) - timedelta(days=99)
    return MagicMock(id=uid, bot=False, created_at=old, joined_at=old, display_name=f"u{uid}", send=AsyncMock(),
                     roles=[NS(name=r) for r in roles])


class Events(Base):
    async def asyncSetUp(self):
        for name, value in (("get_context", AsyncMock(side_effect=lambda m: NS(valid=m.content.startswith("!")))),
                            ("process_commands", AsyncMock())):
            p = patch.object(bot.bot, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(bot, "reaction_lock", bot.asyncio.Lock())
        p.start()
        self.addCleanup(p.stop)

    async def test_messages(self):
        u = member(1)
        await bot.on_message(message(1, u, files=["image/png"]))
        self.assertEqual(self.db.get_tokens(1), 7)
        await bot.on_message(message(2, u, "!tokens"))
        await bot.on_message(message(3, u, type=discord.MessageType.pins_add))
        self.assertEqual(self.db.get_tokens(1), 7)
        await bot.on_message(message(4, u, "!tokens", ["video/mp4"]))  # no free memes via a command
        await bot.on_message(message(5, u, "hi"))
        self.assertEqual(self.db.get_tokens(1), 1)
        broke = message(6, u, "hi")
        await bot.on_message(broke)
        broke.delete.assert_awaited_once()
        await bot.on_message(message(7, member(2, "Mod"), files=["image/png"]))
        self.assertEqual(self.db.get_tokens(2), 10)

    async def test_reactions_on_untracked_message(self):
        author = member(1, bot.BOOSTER_ROLE)
        guild = MagicMock()
        guild.get_member.return_value = author
        old = message(50, author, files=["image/png"])
        old.created_at = at(2020, 1, 1)

        async def users(type):
            for uid in (2, 3):
                yield member(uid)
        kek = discord.PartialEmoji(name="Kek", id=9)
        old.reactions = [NS(emoji=kek, users=users, burst_count=0)]
        old.guild = guild
        self.db.set_meta("json_imported", "1")  # paid for in the old version
        channel = MagicMock(guild=guild, fetch_message=AsyncMock(return_value=old))

        def payload(uid):
            m = member(uid)
            m.guild = guild
            return NS(channel_id=CH, message_id=50, user_id=uid, member=m, emoji=kek)
        with patch.object(bot.bot, "get_channel", return_value=channel):
            await bot.on_raw_reaction_add(payload(1))  # own reaction
            self.assertEqual(self.db.get_tokens(1), 10)
            await bot.on_raw_reaction_add(payload(4))
            self.assertEqual(self.db.get_tokens(1), 15)  # booster reward 2 + kek refund 3
            await bot.on_raw_reaction_remove(payload(4))
            self.assertEqual(self.db.get_tokens(1), 13)
        channel.fetch_message.assert_awaited_once()
        author.send.assert_awaited_once()


    async def test_catch_up(self):
        author, guild = member(1), MagicMock()
        guild.get_member.return_value = author
        now = discord.utils.utcnow()
        self.db.tracking_since = int(now.timestamp()) - 1000
        sent = int(now.timestamp()) - 500

        def reaction(emoji, normal, burst=()):
            async def users(type):
                for uid in (burst if type is discord.ReactionType.burst else normal):
                    yield member(uid)
            return NS(emoji=emoji, users=users, count=len(normal) + len(burst),
                      burst_count=len(burst), me=False)

        def msg(mid, *reactions):
            m = message(mid, author, files=["image/png"])
            m.guild, m.reactions, m.created_at = guild, list(reactions), datetime.fromtimestamp(sent, TZ)
            return m
        kek = discord.PartialEmoji(name="kek", id=9)
        live = {60: msg(60, reaction("a", [2], [3])),       # user 4 removed theirs, 3 is new
                61: msg(61, reaction(kek, [2, 3, 4])),      # posted offline: votes but no refund
                63: msg(63, reaction("a", [2]))}            # unchanged, still compared
        for mid in (60, 62, 63):                            # 62 was deleted offline
            self.db.charge_post(mid, 1, "u1", "image", 0, sent)
        for mid, user in ((60, 2), (60, 4), (62, 2), (63, 2)):
            self.react(mid, user, "a")

        async def history(**_):
            for m in live.values():
                yield m
        channel = MagicMock(guild=guild, history=history, fetch_message=AsyncMock(side_effect=live.get))
        with patch.object(bot.bot, "get_channel", return_value=channel):
            for _ in range(2):  # the second run must change nothing
                await bot.catch_up()
                self.assertEqual(self.db.get_tokens(1), 10 + 2 + 3 + 1 + 1)
                top = self.db.top_memers(*period_bounds("week", datetime.now(TZ)))
                self.assertEqual(top, [(1, "u1", 6, 3)])
            self.assertEqual(channel.fetch_message.await_count, 6)
            channel.permissions_for.return_value.read_message_history = False
            live.clear()
            await bot.catch_up()  # an unreadable channel is not an empty one
            self.assertEqual(self.db.live_posts(0, 10**10), {60, 61, 63})
        await bot.on_raw_reaction_clear_emoji(NS(channel_id=CH, message_id=61, emoji=kek))
        await bot.on_raw_reaction_clear(NS(channel_id=CH, message_id=60))
        self.assertEqual(self.db.get_tokens(1), 12)

    def test_two_kek_emojis_are_one_person(self):
        self.post(1, 1, "text", 3)
        a, b = (bot.emoji_key(discord.PartialEmoji(name=n, id=i)) for n, i in (("kek", 1), ("KEK", 2)))
        self.assertEqual([self.react(1, u, e) for u, e in ((2, a), (2, b), (3, a), (4, b))], [0, 0, 0, 3])


    async def send(self, mid, user, *data):
        m = message(mid, user, files=["image/png"] * len(data))
        for a, d in zip(m.attachments, data):
            a.read.return_value = d.encode()
        await bot.on_message(m)
        return m.delete.await_count == 0  # accepted?

    async def test_price_and_limits(self):
        u = member(1)
        self.db.add_tokens(1, 90)
        self.assertTrue(await self.send(1, u, "a"))
        self.assertEqual(self.db.get_tokens(1), 97)
        self.assertTrue(await self.send(2, u, "b", "c"))  # 3 tokens per image
        self.assertEqual(self.db.get_tokens(1), 91)
        self.assertFalse(await self.send(3, u, "d"))  # 3 weak ones already
        self.db.mark_deleted([1])
        self.assertFalse(await self.send(4, u, "d"))  # deleting doesn't help
        self.react(2, 8, reward=0)
        self.assertFalse(await self.send(5, u, "d"))
        self.react(2, 9, reward=0)
        self.assertFalse(await self.send(6, u, "x", "c"))  # one of the files is a repost
        self.assertTrue(await self.send(7, u, "d"))  # still 3 tokens, with a weak meme behind
        self.assertEqual(self.db.get_tokens(1), 88)
        self.react(7, 8, reward=0)
        self.react(7, 9, reward=0)
        self.assertFalse(await self.send(8, u, "e", "f"))  # would be 6 today
        self.assertTrue(await self.send(9, u, "e"))
        self.assertFalse(await self.send(10, u, "f"))
        self.assertEqual(self.db.get_tokens(1), 85)

    async def test_text_with_image_and_commands(self):
        u = member(1)
        await bot.on_message(message(1, u, "text and a picture", ["image/png"]))
        self.assertEqual(self.db.get_tokens(1), 7)
        self.db.add_tokens(1, -7)  # even with nothing left, commands work
        for i, text in enumerate(("!tokens", "!leaderboard week", "!tokenhelp")):
            m = message(10 + i, u, text)
            await bot.on_message(m)
            m.delete.assert_not_awaited()
        self.assertEqual((self.db.get_tokens(1), bot.bot.process_commands.await_count), (0, 4))

    async def test_album_needs_tokens_for_every_file(self):
        self.db.add_tokens(1, -5)
        self.assertFalse(await self.send(1, member(1), "a", "b"))
        self.assertEqual(self.db.get_tokens(1), 5)

    def test_upgrade_older_database(self):
        path = os.path.join(self.dir.name, "old.db")
        old = Database(path, 10)
        old.charge_post(1, 1, "u", "image", 3, 5)
        old.conn.execute("ALTER TABLE posts DROP COLUMN files")
        old.close()
        new = Database(path, 10)
        self.assertEqual(new.memes_since(1, 0, 2), (1, 1))
        new.close()

    async def test_new_accounts_do_not_vote(self):
        self.post(1, 1)
        alt, joined = member(2), member(3)
        alt.created_at = joined.joined_at = datetime.now(TZ) - timedelta(days=1)
        people = {1: member(1), 2: alt, 3: joined, 4: member(4)}
        for uid in (2, 3, 4):
            await bot.apply_reaction(MagicMock(get_member=people.get), 1, 1, uid, "x")
        self.assertEqual(self.db.get_tokens(1), 11)

    async def test_mema_skips_deleted(self):
        self.post(1, 1)
        self.post(2, 1, "video")
        for mid, user in ((1, 2), (1, 3), (2, 2)):
            self.react(mid, user)
        gone = discord.NotFound(MagicMock(status=404, reason=""), "")
        channel = MagicMock(fetch_message=AsyncMock(side_effect=[gone, message(2, member(1), files=["video/mp4"])]))
        channel.guild.get_member.return_value = None
        interaction = MagicMock()
        interaction.response.defer = interaction.followup.send = AsyncMock()
        with patch.object(bot.bot, "get_channel", return_value=channel):
            await bot.mema.callback(interaction)
        self.assertIn("**1 reaction**", interaction.followup.send.await_args.args[0])


    async def test_reaction_on_refused_message(self):
        self.db.add_tokens(1, -9)
        self.db.register_old_post(1, 1, "u1", "image", 0, 5, ())  # reaction event came first
        self.react(1, 2, reward=2)
        await bot.on_message(message(1, member(1), files=["image/png"] * 2))
        self.assertEqual(self.db.get_tokens(1), 1)
        self.assertIsNone(self.db.get_post(1))
        self.assertEqual(self.db.memes_since(1, 0, 2), (0, 0))

    async def test_failed_download_still_charges(self):
        for mid, error in ((1, aiohttp.ClientError()), (2, TimeoutError())):
            m = message(mid, member(1), files=["image/png"])
            m.attachments[0].read.side_effect = error
            await bot.on_message(m)
        self.assertEqual(self.db.get_tokens(1), 4)


class RealCommands(Base):
    """Through discord.py's own parser."""

    async def run_command(self, text, author):
        m = message(1, author, text)
        ctx = commands.Context(message=m, bot=bot.bot, view=StringView(text), prefix="!")
        ctx.view.skip_string("!")
        ctx.invoked_with = ctx.view.get_word()
        ctx.command = bot.bot.get_command(ctx.invoked_with)
        sent = AsyncMock()
        with patch.object(commands.Context, "send", sent), \
                patch.object(commands.Context, "channel", m.channel, create=True):
            try:
                await ctx.command._parse_arguments(ctx) if not ctx.command.checks else await ctx.command.prepare(ctx)
                await ctx.command.callback(*ctx.args, **ctx.kwargs)
            except commands.CommandError as error:
                await bot.on_command_error(ctx, error)
        return sent.await_args.args[0], m.delete.await_count

    async def test_commands_are_not_free_chat(self):
        for text in ("!tokenhelp hello everyone", "!leaderboard hello", "!leaderboard week hello",
                     "!give hello everyone", "!help hello"):
            reply, deleted = await self.run_command(text, member(1))
            self.assertEqual(deleted, 1, text)
            self.assertNotIn("hello", reply)
        for text in ("!tokenhelp", "!help", "!leaderboard week", "!tokens"):
            self.assertEqual((await self.run_command(text, member(1)))[1], 0, text)
        self.assertIn("for free", (await self.run_command("!tokens", member(2, "Mod")))[0])


class Preflight(Base):
    def test_inspect(self):
        def channel(cid, **missing):
            c = MagicMock(spec=discord.TextChannel, id=cid)
            c.name = f"c{cid}"
            c.permissions_for.return_value = NS(**{**dict.fromkeys(check.REQUIRED, True), **missing})
            c.guild.roles = [NS(name=n) for n in ("Mod", bot.BOOSTER_ROLE)]
            c.guild.emojis = [NS(name="KEK")]
            return c
        good = channel(1)
        errors, warnings = check.inspect(good, good)
        self.assertEqual((errors, len(warnings)), ([], 1))
        self.assertIn("Centaur Suprem", warnings[0])
        errors, _ = check.inspect(channel(1, manage_messages=False), channel(2, embed_links=False))
        self.assertEqual(len(errors), 2)
        self.assertEqual(len(check.inspect(None, None)[0]), 1)


class Commands(Base):
    async def test_leaderboard_command(self):
        ctx = MagicMock(send=AsyncMock())
        ctx.guild.get_member.return_value = None
        await bot.leaderboard.callback(ctx, "luna")
        self.assertIn("No meme", ctx.send.await_args.args[0])
        self.post(1, 1)
        self.react(1, 2)
        for arg, title in (("SAPTAMANA", "Weekly"), ("luna", "Monthly"), ("year", "Yearly"), ("tokens", "Token")):
            await bot.leaderboard.callback(ctx, arg)
            self.assertIn(title, ctx.send.await_args.args[0])
            self.assertIn("u1", ctx.send.await_args.args[0])
        interaction = MagicMock(guild=ctx.guild)
        interaction.response.send_message = AsyncMock()
        await bot.memari.callback(interaction)
        self.assertIn("Weekly", interaction.response.send_message.await_args.args[0])
        self.assertEqual(bot.memari.to_dict(bot.bot.tree)["options"][0]["name"], "perioada")
        await bot.token_help.callback(ctx)
        self.assertLess(len(ctx.send.await_args.args[0]), 2000)


if __name__ == "__main__":
    unittest.main()
