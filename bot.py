import asyncio
import hashlib
import os
import traceback
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from db import Database, period_bounds

load_dotenv()

# ── Configuration ──────────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN")
WATCHED_CHANNEL_ID = int(os.getenv("CHANNEL_ID") or 0)
# Where finished weekly/monthly/yearly leaderboards are posted (default: the meme channel)
LEADERBOARD_CHANNEL_ID = int(os.getenv("LEADERBOARD_CHANNEL_ID") or 0) or WATCHED_CHANNEL_ID
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE") or "Europe/Bucharest")

STARTING_TOKENS = 10
IMAGE_COST = 3  # for each image or video, also inside one message
TEXT_COST = 3
REACTION_REWARD = 1
BOOSTER_BONUS = 1

DAILY_RESET_TOKENS = 10
WEEKLY_MIN_TOKENS = 10  # on Sunday, whoever has less is raised to this
WEEKLY_MAX_TOKENS = 20  # and whoever has more keeps only this much

# Anti-spam and anti-cheat. Every image or video counts, also inside one message.
MAX_MEMES_PER_DAY = 5
MAX_WEAK_PER_DAY = 3     # memes today that have not reached WEAK_BELOW reactions yet
WEAK_BELOW = 2
MIN_ACCOUNT_DAYS = 14    # reactions from newer accounts don't count
MIN_MEMBER_DAYS = 3      # nor from people who only just joined the server
MAX_HASH_BYTES = 50 * 1024 * 1024  # larger files are not checked for reposts

BEST_MEME_BONUS = {"week": 10, "month": 20, "year": 30}  # tokens for the winning author

CATCH_UP_DAYS = 7  # how far back to look after the bot was offline

KEK_THRESHOLD = 3
KEK_EMOJI = "kek"

EXEMPT_ROLES = {"Mod", "Centaur Suprem"}
BOOSTER_ROLE = "Server Boosters-Jupânii"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.getenv("DB_FILE") or os.path.join(BASE_DIR, "memeconomy.db")
LEGACY_JSON = os.path.join(os.path.dirname(os.path.abspath(DB_FILE)), "tokens.json")
# ───────────────────────────────────────────────────────────────────────────────

intents = discord.Intents.default()
intents.message_content = True
intents.reactions = True
intents.members = True


class MemeBot(commands.Bot):
    async def setup_hook(self):
        # Runs once per process, unlike on_ready, which repeats on reconnects.
        imported = db.import_json(LEGACY_JSON, REACTION_REWARD)
        if imported:
            print(f"Imported {imported} user(s) from tokens.json")
        scheduler.start()
        try:
            await self.tree.sync()
        except discord.HTTPException as error:
            print(f"⚠️ Could not register slash commands: {error}")


bot = MemeBot(command_prefix="!", case_insensitive=True, intents=intents,
              help_command=None, allowed_mentions=discord.AllowedMentions.none())
db: Database = None  # opened in main()
POST_TYPES = (discord.MessageType.default, discord.MessageType.reply)
catch_up_lock = asyncio.Lock()
reaction_lock = asyncio.Lock()  # keeps add/remove events in the order they arrived

# ── Helpers ────────────────────────────────────────────────────────────────────

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".svg"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".wmv", ".m4v"}

def file_kind(attachment: discord.Attachment):
    ct = attachment.content_type or ""
    ext = os.path.splitext(attachment.filename.lower())[1]
    if ct.startswith("image/") or (not ct.startswith("video/") and ext in IMAGE_EXTENSIONS):
        return "image"
    if ct.startswith("video/") or ext in VIDEO_EXTENSIONS:
        return "video"
    return None

def get_media(message: discord.Message):
    """The images and videos uploaded directly with the message."""
    return [a for a in message.attachments if file_kind(a)]

def get_content_type(message: discord.Message):
    """Returns 'image', 'video', or None. Only counts direct file uploads."""
    media = get_media(message)
    return file_kind(media[0]) if media else None

async def hash_file(attachment: discord.Attachment):
    if attachment.size > MAX_HASH_BYTES:
        return None
    try:
        return hashlib.sha256(await attachment.read()).hexdigest()
    except (discord.HTTPException, aiohttp.ClientError, OSError):  # includes timeouts
        return None  # not worth losing the post over: it just isn't checked for reposts

def is_exempt(member: discord.Member) -> bool:
    return bool({role.name for role in getattr(member, "roles", ())} & EXEMPT_ROLES)

def is_booster(member: discord.Member) -> bool:
    return any(role.name == BOOSTER_ROLE for role in member.roles)

def post_cost(kind: str) -> int:
    """Base price, for messages charged by the old version."""
    return TEXT_COST if kind == "text" else IMAGE_COST

def day_start(now: datetime) -> int:
    return int(now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0).timestamp())

def can_vote(member) -> bool:
    """Fresh accounts and members who just joined are how votes get faked."""
    now = discord.utils.utcnow()
    return (member is not None and now - member.created_at >= timedelta(days=MIN_ACCOUNT_DAYS)
            and getattr(member, "joined_at", None) is not None
            and now - member.joined_at >= timedelta(days=MIN_MEMBER_DAYS))

def emoji_key(emoji) -> str:
    """Only kek is recognised by name; the rest by ID, which survives a rename."""
    if isinstance(emoji, str):
        return emoji
    name = emoji.name or ""
    if emoji.id is None:
        return name
    return f"{KEK_EMOJI if name.lower() == KEK_EMOJI.lower() else ''}:{emoji.id}"

async def try_dm(user, text: str):
    if user is None:
        return
    try:
        await user.send(text)
    except discord.HTTPException:
        pass  # DMs closed

async def live_reactions(message: discord.Message):
    """{(user_id, emoji), ...} now on Discord, without bots and the author."""
    found = set()
    for reaction in message.reactions:
        types = [discord.ReactionType.normal]
        if reaction.burst_count:
            types.append(discord.ReactionType.burst)  # super reactions are listed separately
        for kind in types:
            async for user in reaction.users(type=kind):
                if not user.bot and user.id != message.author.id:
                    found.add((user.id, emoji_key(reaction.emoji)))
    return found

async def apply_reaction(guild: discord.Guild, message_id: int, author_id: int, user_id: int, emoji: str):
    if not can_vote(guild.get_member(user_id)):
        return
    author = guild.get_member(author_id)
    reward = REACTION_REWARD + (BOOSTER_BONUS if author and is_booster(author) else 0)
    refund = db.add_reaction(message_id, user_id, emoji, reward, KEK_EMOJI, KEK_THRESHOLD)
    if refund:
        await try_dm(author,
            f"😂 Your message got **{KEK_THRESHOLD} :kek: reactions** — you got your tokens back!\n"
            f"💰 Balance: **{db.get_tokens(author_id)} tokens**")

def register_post(message: discord.Message, reactions):
    """Store a message the bot did not see being posted."""
    kind = get_content_type(message) or "text"
    created = int(message.created_at.timestamp())
    member = message.guild.get_member(message.author.id)
    # Messages sent while the bot was offline were never charged: nothing to refund.
    paid = db.was_paid(created) and not (member and is_exempt(member))
    db.register_old_post(message.id, message.author.id, message.author.display_name, kind,
                         post_cost(kind) if paid else 0, created, reactions,
                         len(get_media(message)) or 1)

async def sync_reactions(message: discord.Message):
    """Apply reactions added or removed while the bot was offline."""
    live = await live_reactions(message)
    known = db.get_reactions(message.id)
    for user_id, emoji in live - known:
        await apply_reaction(message.guild, message.id, message.author.id, user_id, emoji)
    for user_id, emoji in known - live:
        db.remove_reaction(message.id, user_id, emoji)

async def ensure_post(channel_id: int, message_id: int):
    """Return the stored post, fetching it from Discord if it is unknown."""
    post = db.get_post(message_id)
    if post:
        return post
    channel = bot.get_channel(channel_id)
    if channel is None:
        return None
    try:
        message = await channel.fetch_message(message_id)
        if message.author.bot:
            return None
        if message.created_at.timestamp() >= db.tracking_since:
            register_post(message, ())
            await sync_reactions(message)
        else:  # its earlier reactions were already rewarded by the old version
            register_post(message, await live_reactions(message))
    except discord.HTTPException:
        pass
    return db.get_post(message_id)

async def catch_up():
    """Process what happened on recent posts while the bot was offline."""
    channel = bot.get_channel(WATCHED_CHANNEL_ID)
    if channel is None:
        print(f"⚠️ Channel {WATCHED_CHANNEL_ID} not found: check CHANNEL_ID and the bot's access.")
        return
    if not channel.permissions_for(channel.guild.me).read_message_history:
        print("⚠️ The bot needs the Read Message History permission.")
        return
    now = discord.utils.utcnow()
    since = max(now - timedelta(days=CATCH_UP_DAYS),
                datetime.fromtimestamp(db.tracking_since, now.tzinfo))
    seen = set()
    async for message in channel.history(after=since, before=now, limit=None):
        seen.add(message.id)
        if message.author.bot or message.type not in POST_TYPES:
            continue
        # Totals alone can hide a swap (one user out, another in), so every
        # post that has or had reactions is compared user by user.
        if db.get_post(message.id) and not message.reactions and not db.get_reactions(message.id):
            continue
        async with reaction_lock:
            try:
                message = await channel.fetch_message(message.id)
                if not db.get_post(message.id):
                    register_post(message, ())
                await sync_reactions(message)
            except discord.HTTPException as error:
                print(f"⚠️ Could not catch up on message {message.id}: {error}")
    # +1: skip posts from the very second the scan starts at
    db.mark_deleted(db.live_posts(int(since.timestamp()) + 1, int(now.timestamp())) - seen)

# ── Events ─────────────────────────────────────────────────────────────────────

@bot.event
async def on_ready():
    print(f"✅ Logged in as {bot.user} (ID: {bot.user.id})")
    if not catch_up_lock.locked():
        async with catch_up_lock:
            await catch_up()

async def reject(message: discord.Message, reason: str):
    """Delete a message and tell its author why."""
    async with reaction_lock:
        db.forget_post(message.id)
    try:
        await message.delete()
    except discord.NotFound:
        pass
    except discord.Forbidden:
        print("⚠️ Cannot delete messages: the bot needs the Manage Messages permission.")
        return
    await try_dm(message.author, reason)

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    # Pins, boosts, thread notices etc. are not posts, so they are not charged.
    is_post = message.type in POST_TYPES
    if message.channel.id != WATCHED_CHANNEL_ID or not is_post:
        await bot.process_commands(message)
        return

    kind = get_content_type(message) or "text"
    if kind == "text" and (await bot.get_context(message)).valid:
        await bot.process_commands(message)  # bot commands are free
        return

    author = message.author
    exempt = is_exempt(author)
    created = int(message.created_at.timestamp())
    now = datetime.now(TIMEZONE)
    if kind == "text":
        cost = 0 if exempt else TEXT_COST
        result = db.charge_post(message.id, author.id, author.display_name, kind, cost, created)
    else:
        media = get_media(message)
        hashes = [h for h in [await hash_file(a) for a in media] if h]
        cost = 0 if exempt else IMAGE_COST * len(media)
        limits = None if exempt else {
            "day_start": day_start(now), "max_per_day": MAX_MEMES_PER_DAY,
            "max_weak": MAX_WEAK_PER_DAY, "min_votes": WEAK_BELOW}
        result = db.charge_post(message.id, author.id, author.display_name, kind, cost, created,
                                len(media), hashes, limits)
    balance = db.get_tokens(author.id)

    if result == "limit":
        await reject(message, f"⏳ **The limit is {MAX_MEMES_PER_DAY} images/videos per day.**\n"
                              "Save this for after midnight. You were not charged.")
        return
    if result == "weak":
        await reject(message,
            f"📉 **Only {MAX_WEAK_PER_DAY} images/videos per day may have fewer than {WEAK_BELOW} reactions**, "
            f"counting every file in this message.\n"
            f"You can post more once an earlier one reaches {WEAK_BELOW}, or after midnight. "
            f"You were not charged.")
        return
    if result == "repost":
        await reject(message, "♻️ **This exact file was already posted here.**\n"
                              "Bring something fresh! You were not charged.")
        return
    if result == "broke":
        action = "Sending a message" if kind == "text" else f"Posting a {kind}"
        await reject(message,
            f"🚫 **Not enough tokens!**\n"
            f"{action} costs you **{cost} tokens**, but you only have **{balance}**.\n"
            f"Earn tokens by getting reactions on your memes, or wait until midnight: "
            f"whoever can't afford a meme is topped up to {DAILY_RESET_TOKENS}.")
        return

    if kind != "text" and cost:
        try:
            await message.add_reaction("🪙")
        except discord.HTTPException:
            pass
        emoji = "🖼️" if kind == "image" else "🎬"
        await try_dm(author,
            f"{emoji} {kind.capitalize()} posted! **-{cost} tokens**\n"
            f"💰 Balance: **{balance} tokens**")

    await bot.process_commands(message)

# Raw events also fire for messages sent before the bot last started.
@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    if payload.channel_id != WATCHED_CHANNEL_ID or payload.member is None or payload.member.bot:
        return
    async with reaction_lock:
        post = await ensure_post(payload.channel_id, payload.message_id)
        if post is None or post[0] == payload.user_id:
            return
        await apply_reaction(payload.member.guild, payload.message_id, post[0],
                             payload.user_id, emoji_key(payload.emoji))

@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    if payload.channel_id != WATCHED_CHANNEL_ID:
        return
    async with reaction_lock:
        if await ensure_post(payload.channel_id, payload.message_id):
            db.remove_reaction(payload.message_id, payload.user_id, emoji_key(payload.emoji))

async def clear_reactions(payload, emoji: str = None):
    if payload.channel_id != WATCHED_CHANNEL_ID:
        return
    async with reaction_lock:
        for user_id, key in db.get_reactions(payload.message_id):
            if emoji is None or key == emoji:
                db.remove_reaction(payload.message_id, user_id, key)

# A moderator removed all reactions, or all of one emoji.
@bot.event
async def on_raw_reaction_clear(payload: discord.RawReactionClearEvent):
    await clear_reactions(payload)

@bot.event
async def on_raw_reaction_clear_emoji(payload: discord.RawReactionClearEmojiEvent):
    await clear_reactions(payload, emoji_key(payload.emoji))

@bot.event
async def on_raw_message_delete(payload: discord.RawMessageDeleteEvent):
    if payload.channel_id == WATCHED_CHANNEL_ID:
        db.mark_deleted([payload.message_id])

@bot.event
async def on_raw_bulk_message_delete(payload: discord.RawBulkMessageDeleteEvent):
    if payload.channel_id == WATCHED_CHANNEL_ID:
        db.mark_deleted(payload.message_ids)

@bot.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, (commands.MissingAnyRole, commands.NoPrivateMessage)):
        reply = "🚫 Only moderators can use this command."
    elif isinstance(error, commands.UserInputError):
        # Never quote the input: the bot would repost whatever was typed.
        reply = "⚠️ I didn't understand that command. See `!tokenhelp`."
    else:
        traceback.print_exception(error)
        return
    if ctx.channel.id == WATCHED_CHANNEL_ID and not is_exempt(ctx.author):
        # Commands are free, so "!tokenhelp free chat" must not stay in the channel.
        try:
            await ctx.message.delete()
        except discord.HTTPException:
            pass
        await ctx.send(reply, delete_after=15)
    else:
        await ctx.send(reply)

# ── Leaderboards ───────────────────────────────────────────────────────────────

MEDALS = ["🥇", "🥈", "🥉"] + ["🏅"] * 7
PERIODS = {
    "week": "week", "weekly": "week", "saptamana": "week", "săptămâna": "week", "saptamanal": "week",
    "month": "month", "monthly": "month", "luna": "month", "lunar": "month",
    "year": "year", "yearly": "year", "an": "year", "anual": "year",
}

def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"

def user_name(user_id: int, stored: str, guild: discord.Guild = None) -> str:
    member = guild.get_member(user_id) if guild else None
    return discord.utils.escape_markdown(
        member.display_name if member else stored or f"User {user_id}")

def period_label(period: str, start: datetime, end: datetime) -> str:
    if period == "week":
        last = end - timedelta(days=1)
        return f"{start:%d %b} – {last:%d %b %Y}"
    return f"{start:%B %Y}" if period == "month" else f"{start:%Y}"

def meme_leaderboard(period: str, now: datetime, guild: discord.Guild, previous: bool = False):
    """Leaderboard text, or None if nobody scored in that period."""
    start, end = period_bounds(period, now, previous)
    rows = db.top_memers(start, end)
    if not rows:
        return None
    title = {"week": "Weekly", "month": "Monthly", "year": "Yearly"}[period]
    lines = [f"🏆 **{title} Top Memers** · {period_label(period, start, end)}"]
    for medal, (uid, name, votes, memes) in zip(MEDALS, rows):
        lines.append(f"{medal} **{user_name(uid, name, guild)}** — "
                     f"{plural(votes, 'reaction')} · {plural(memes, 'meme')}")
    return "\n".join(lines)

async def best_meme(period: str, now: datetime, previous: bool = False):
    """(text, embed or None, author_id), or None if no meme scored in that period."""
    channel = bot.get_channel(WATCHED_CHANNEL_ID)
    if channel is None:
        return None
    start, end = period_bounds(period, now, previous)
    while row := db.best_meme(start, end):
        message_id, author_id, name, kind, votes = row
        embed = None
        try:
            message = await channel.fetch_message(message_id)
        except discord.NotFound:
            db.mark_deleted([message_id])  # deleted while the bot was offline: next one
            continue
        except discord.HTTPException:
            message = None
        if message and kind == "image" and get_media(message):
            embed = discord.Embed().set_image(url=get_media(message)[0].url)
        link = f"https://discord.com/channels/{channel.guild.id}/{channel.id}/{message_id}"
        text = (f"👑 **Meme of the {period.capitalize()}** · {period_label(period, start, end)}\n"
                f"By **{user_name(author_id, name, channel.guild)}** with "
                f"**{plural(votes, 'reaction')}** → {link}")
        return text, embed, author_id
    return None

# ── Scheduled Tasks ────────────────────────────────────────────────────────────
# Checked every minute against dates saved in the database, so a reset or an
# announcement missed while the bot was offline is caught up at the next start.

def run_resets(today: date):
    saved = db.get_meta("last_reset")
    if saved is None:
        db.set_meta("last_reset", today.isoformat())
        return
    last = date.fromisoformat(saved)
    if last >= today:
        return
    last_sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    if last_sunday > last:
        count = db.weekly_reset(WEEKLY_MIN_TOKENS, WEEKLY_MAX_TOKENS)
        print(f"[{today}] Weekly reset: {count} user(s) brought between {WEEKLY_MIN_TOKENS} and {WEEKLY_MAX_TOKENS} tokens.")
    else:
        count = db.top_up(IMAGE_COST, DAILY_RESET_TOKENS)
        print(f"[{today}] Daily reset: topped up {count} user(s).")
    db.set_meta("last_reset", today.isoformat())

async def announce_finished(now: datetime):
    for period in ("week", "month", "year"):
        key = f"announced_{period}"
        current = period_bounds(period, now)[0].date().isoformat()
        saved = db.get_meta(key)
        if saved == current:
            continue
        winner, bonus = None, 0
        if saved is not None:  # on the very first run there is nothing finished to announce
            channel = bot.get_channel(LEADERBOARD_CHANNEL_ID)
            if channel is None:
                raise RuntimeError(f"Leaderboard channel {LEADERBOARD_CHANNEL_ID} not found")
            best = await best_meme(period, now, previous=True)
            text = meme_leaderboard(period, now, channel.guild, previous=True)
            if best and text:
                best_text, embed, winner = best
                bonus = BEST_MEME_BONUS[period]
                if bonus:
                    best_text += f"\n🎁 **+{bonus} tokens** for the author!"
                if not channel.permissions_for(channel.guild.me).embed_links:
                    embed = None
                await channel.send(f"{text}\n\n{best_text}", embed=embed)
        db.finish_announcement(key, current, winner, bonus)

last_scheduler_error = None

@tasks.loop(minutes=1)
async def scheduler():
    global last_scheduler_error
    now = datetime.now(TIMEZONE)
    try:
        run_resets(now.date())
        await announce_finished(now)
        last_scheduler_error = None
    except Exception as error:  # an uncaught error would stop the loop for good
        if repr(error) != last_scheduler_error:  # retried every minute, logged once
            traceback.print_exception(error)
            last_scheduler_error = repr(error)

@scheduler.before_loop
async def before_scheduler():
    await bot.wait_until_ready()

# ── Commands ───────────────────────────────────────────────────────────────────

@bot.command(name="tokens", ignore_extra=False)
async def check_tokens(ctx: commands.Context, member: discord.Member = None):
    target = member or ctx.author
    balance = db.get_tokens(target.id)
    total, weak = db.memes_since(target.id, day_start(datetime.now(TIMEZONE)), WEAK_BELOW)
    left = max(0, min(MAX_MEMES_PER_DAY - total, MAX_WEAK_PER_DAY - weak))
    emoji = "💰" if balance >= IMAGE_COST else "⚠️"
    allowance = ("Posts for free, without limits." if is_exempt(target)
                 else f"Can post {plural(left, 'more meme')} right now.")
    await ctx.send(f"{emoji} **{discord.utils.escape_markdown(target.display_name)}** has "
                   f"**{plural(balance, 'token')}**. {allowance}")

def leaderboard_text(period: str, guild: discord.Guild) -> str:
    """`period` is week, month, year or tokens."""
    if period != "tokens":
        return (meme_leaderboard(period, datetime.now(TIMEZONE), guild)
                or "No meme reactions in this period yet!")
    rows = db.top_tokens()
    if not rows:
        return "No token data yet!"
    lines = ["**Token Leaderboard**"]
    for medal, (uid, name, tokens) in zip(MEDALS, rows):
        lines.append(f"{medal} **{user_name(uid, name, guild)}** — {plural(tokens, 'token')}")
    return "\n".join(lines)

@bot.command(name="leaderboard", aliases=["lb", "top"], ignore_extra=False)
async def leaderboard(ctx: commands.Context, period: str = "tokens"):
    period = period.lower()
    if period != "tokens" and period not in PERIODS:
        raise commands.BadArgument("unknown period")
    await ctx.send(leaderboard_text(PERIODS.get(period, "tokens"), ctx.guild))

PERIOD_CHOICES = [
    app_commands.Choice(name="săptămâna", value="week"),
    app_commands.Choice(name="luna", value="month"),
    app_commands.Choice(name="anul", value="year"),
]

# Named differently from the trivia bot's /leaderboard so the two are never confused.
@bot.tree.command(name="memari", description="Clasamentul celor mai buni memari")
@app_commands.guild_only()
@app_commands.rename(period="perioada")
@app_commands.describe(period="Implicit: săptămâna curentă")
@app_commands.choices(period=PERIOD_CHOICES + [app_commands.Choice(name="tokeni", value="tokens")])
async def memari(interaction: discord.Interaction, period: str = "week"):
    await interaction.response.send_message(leaderboard_text(period, interaction.guild))

@bot.tree.command(name="mema", description="Mema cu cele mai multe reacții")
@app_commands.guild_only()
@app_commands.rename(period="perioada")
@app_commands.describe(period="Implicit: săptămâna curentă")
@app_commands.choices(period=PERIOD_CHOICES)
async def mema(interaction: discord.Interaction, period: str = "week"):
    await interaction.response.defer()  # fetching the meme can take a moment
    best = await best_meme(period, datetime.now(TIMEZONE))
    if best is None:
        await interaction.followup.send("No meme reactions in this period yet!")
    elif best[1]:
        await interaction.followup.send(best[0], embed=best[1])
    else:
        await interaction.followup.send(best[0])

@bot.command(name="give")
@commands.has_any_role(*EXEMPT_ROLES)
async def give_tokens(ctx: commands.Context, member: discord.Member, amount: commands.Range[int, 1, 1_000_000]):
    balance = db.add_tokens(member.id, amount)
    await ctx.send(f"✅ Gave **{amount}** token(s) to **{member.display_name}**. New balance: **{balance}**.")

@bot.command(name="take")
@commands.has_any_role(*EXEMPT_ROLES)
async def take_tokens(ctx: commands.Context, member: discord.Member, amount: commands.Range[int, 1, 1_000_000]):
    balance = db.add_tokens(member.id, -amount)
    await ctx.send(f"✅ Removed **{amount}** token(s) from **{member.display_name}**. New balance: **{balance}**.")

@bot.command(name="tokenhelp", aliases=["help"], ignore_extra=False)
async def token_help(ctx: commands.Context):
    await ctx.send(
        "🪙 **Token Economy Rules**\n"
        f"• Everyone starts with **{STARTING_TOKENS} tokens**\n"
        f"• Sending a text message costs **{TEXT_COST} tokens**\n"
        f"• Posting an image or video costs **{IMAGE_COST} tokens**, text included; every extra file "
        f"in the same message costs another **{IMAGE_COST}**\n"
        f"• At most **{MAX_MEMES_PER_DAY} images/videos per day**, of which **{MAX_WEAK_PER_DAY}** "
        f"with fewer than {WEAK_BELOW} reactions; no reposts\n"
        f"• Each unique user reaction on your image/video gives **+{REACTION_REWARD} token**, however many emojis they use\n"
        f"• **{BOOSTER_ROLE}** earn **+{REACTION_REWARD + BOOSTER_BONUS} tokens** per unique reaction\n"
        f"• Get **{KEK_THRESHOLD} :kek: reactions** on a message to get your tokens refunded\n"
        f"• At midnight, users who can't afford a meme are topped up to **{DAILY_RESET_TOKENS}**\n"
        f"• Every **Sunday at midnight**, everyone is raised to at least **{WEEKLY_MIN_TOKENS} tokens**; "
        f"savings are kept up to **{WEEKLY_MAX_TOKENS}**\n"
        "• **Top Memers** are ranked by unique user reactions on their images/videos; "
        "winners are posted every week, month and year\n"
        f"• Best meme bonus: **+{BEST_MEME_BONUS['week']}** for the week, **+{BEST_MEME_BONUS['month']}** "
        f"for the month, **+{BEST_MEME_BONUS['year']}** for the year\n"
        "• Commands are free\n\n"
        "**Commands:** `/memari` · `/mema` · `!tokens` · `!leaderboard` · `!leaderboard week/month/year` · `!tokenhelp`"
    )

# ── Run ────────────────────────────────────────────────────────────────────────

def main():
    global db
    if not BOT_TOKEN or not WATCHED_CHANNEL_ID:
        raise SystemExit("Set BOT_TOKEN and CHANNEL_ID in .env (see .env.example).")
    db = Database(DB_FILE, STARTING_TOKENS)
    try:
        bot.run(BOT_TOKEN)
    finally:
        db.close()

if __name__ == "__main__":
    main()
