import discord
from discord.ext import commands, tasks
import json
import os
from datetime import datetime, timezone, time
from dotenv import load_dotenv

load_dotenv()

# ── Configuration ──────────────────────────────────────────────────────────────
BOT_TOKEN = os.getenv("BOT_TOKEN")
WATCHED_CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))

STARTING_TOKENS = 10
IMAGE_COST = 3
VIDEO_COST = 3
TEXT_COST = 3
REACTION_REWARD = 1
BOOSTER_BONUS = 1

DAILY_RESET_THRESHOLD = 2
DAILY_RESET_TOKENS = 10
WEEKLY_RESET_TOKENS = 10

KEK_THRESHOLD = 3
KEK_EMOJI = "kek"

EXEMPT_ROLES = {"Mod", "Centaur Suprem"}
BOOSTER_ROLE = "Server Boosters-Jupânii"

DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tokens.json")
# ───────────────────────────────────────────────────────────────────────────────

intents = discord.Intents.default()
intents.message_content = True
intents.reactions = True
intents.members = True

bot = commands.Bot(command_prefix="!", intents=intents)

# ── Persistence ────────────────────────────────────────────────────────────────

def load_data() -> dict:
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r") as f:
            return json.load(f)
    return {}

def save_data(data: dict):
    with open(DATA_FILE, "w") as f:
        json.dump(data, f, indent=2)

def get_tokens(data: dict, user_id: str) -> int:
    return data.get(user_id, {}).get("tokens", STARTING_TOKENS)

def set_tokens(data: dict, user_id: str, amount: int):
    if user_id not in data:
        data[user_id] = {"tokens": STARTING_TOKENS, "reacted_messages": {}, "kek_refunded": []}
    data[user_id]["tokens"] = max(0, amount)

def get_reacted_messages(data: dict, user_id: str) -> dict:
    return data.get(user_id, {}).get("reacted_messages", {})

def set_reacted(data: dict, user_id: str, message_id: str, value: bool):
    if user_id not in data:
        data[user_id] = {"tokens": STARTING_TOKENS, "reacted_messages": {}, "kek_refunded": []}
    if "reacted_messages" not in data[user_id]:
        data[user_id]["reacted_messages"] = {}
    if value:
        data[user_id]["reacted_messages"][message_id] = True
    else:
        data[user_id]["reacted_messages"].pop(message_id, None)

def has_kek_refund(data: dict, user_id: str, message_id: str) -> bool:
    return message_id in data.get(user_id, {}).get("kek_refunded", [])

def set_kek_refund(data: dict, user_id: str, message_id: str):
    if user_id not in data:
        data[user_id] = {"tokens": STARTING_TOKENS, "reacted_messages": {}, "kek_refunded": []}
    if "kek_refunded" not in data[user_id]:
        data[user_id]["kek_refunded"] = []
    if message_id not in data[user_id]["kek_refunded"]:
        data[user_id]["kek_refunded"].append(message_id)

# ── Helpers ────────────────────────────────────────────────────────────────────

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tiff", ".svg"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".flv", ".wmv", ".m4v"}

def get_content_type(message: discord.Message):
    """Returns 'image', 'video', or None. Only counts direct file uploads."""
    for attachment in message.attachments:
        ct = attachment.content_type or ""
        if ct.startswith("image/"):
            return "image"
        if ct.startswith("video/"):
            return "video"
        ext = os.path.splitext(attachment.filename.lower())[1]
        if ext in IMAGE_EXTENSIONS:
            return "image"
        if ext in VIDEO_EXTENSIONS:
            return "video"
    return None

def is_exempt(member: discord.Member) -> bool:
    return bool({role.name for role in member.roles} & EXEMPT_ROLES)

def is_booster(member: discord.Member) -> bool:
    return any(role.name == BOOSTER_ROLE for role in member.roles)

async def count_kek_reactions(message: discord.Message) -> int:
    for reaction in message.reactions:
        emoji = reaction.emoji
        name = emoji.name if hasattr(emoji, "name") else str(emoji)
        if name.lower() == KEK_EMOJI.lower():
            users = [u async for u in reaction.users() if not u.bot]
            return len(users)
    return 0

# ── Events ─────────────────────────────────────────────────────────────────────

@bot.event
async def on_ready():
    print(f"✅ Logged in as {bot.user} (ID: {bot.user.id})")
    daily_reset.start()
    weekly_reset.start()

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        await bot.process_commands(message)
        return

    if message.channel.id != WATCHED_CHANNEL_ID:
        await bot.process_commands(message)
        return

    if is_exempt(message.author):
        await bot.process_commands(message)
        return

    content_type = get_content_type(message)

    if content_type in ("image", "video"):
        cost = IMAGE_COST if content_type == "image" else VIDEO_COST
        label = "image" if content_type == "image" else "video"
        emoji = "🖼️" if content_type == "image" else "🎬"

        data = load_data()
        user_id = str(message.author.id)
        current = get_tokens(data, user_id)

        if current < cost:
            await message.delete()
            try:
                await message.author.send(
                    f"🚫 **Not enough tokens!**\n"
                    f"Posting a {label} costs **{cost} tokens**, but you only have **{current}**.\n"
                    f"Earn tokens by getting reactions, or wait until midnight if you have {DAILY_RESET_THRESHOLD} or fewer tokens."
                )
            except discord.Forbidden:
                pass
            return

        set_tokens(data, user_id, current - cost)
        save_data(data)

        new_balance = get_tokens(data, user_id)
        await message.add_reaction("🪙")
        try:
            await message.author.send(
                f"{emoji} {label.capitalize()} posted! **-{cost} tokens**\n"
                f"💰 Balance: **{new_balance} tokens**"
            )
        except discord.Forbidden:
            pass

    else:
        # Plain text message — costs TEXT_COST tokens
        data = load_data()
        user_id = str(message.author.id)
        current = get_tokens(data, user_id)

        if current < TEXT_COST:
            await message.delete()
            try:
                await message.author.send(
                    f"🚫 **Not enough tokens!**\n"
                    f"Sending a message costs **{TEXT_COST} tokens**, but you only have **{current}**.\n"
                    f"Earn tokens by getting reactions on your posts, or wait until midnight."
                )
            except discord.Forbidden:
                pass
            return

        set_tokens(data, user_id, current - TEXT_COST)
        save_data(data)

    await bot.process_commands(message)


@bot.event
async def on_reaction_add(reaction: discord.Reaction, user: discord.Member):
    if user.bot:
        return
    if reaction.message.channel.id != WATCHED_CHANNEL_ID:
        return
    if reaction.message.author.bot:
        return
    if user.id == reaction.message.author.id:
        return

    message = reaction.message
    author_id = str(message.author.id)
    message_id = str(message.id)
    reactor_id = str(user.id)
    content_type = get_content_type(message)

    data = load_data()

    # ── Kek refund logic ───────────────────────────────────────────────────────
    emoji_name = reaction.emoji.name if hasattr(reaction.emoji, "name") else str(reaction.emoji)
    if emoji_name.lower() == KEK_EMOJI.lower():
        kek_count = await count_kek_reactions(message)
        if kek_count >= KEK_THRESHOLD and not has_kek_refund(data, author_id, message_id):
            set_kek_refund(data, author_id, message_id)
            current = get_tokens(data, author_id)
            set_tokens(data, author_id, current + TEXT_COST)
            save_data(data)
            try:
                await message.author.send(
                    f"😂 Your message got **{KEK_THRESHOLD} :kek: reactions** — you got your tokens back!\n"
                    f"💰 Balance: **{get_tokens(data, author_id)} tokens**"
                )
            except discord.Forbidden:
                pass
            return

    # ── Reaction reward (images and videos only) ───────────────────────────────
    if content_type not in ("image", "video"):
        return

    reacted = get_reacted_messages(data, reactor_id)
    if message_id in reacted:
        return

    set_reacted(data, reactor_id, message_id, True)

    reward = REACTION_REWARD
    author_member = message.guild.get_member(message.author.id)
    if author_member and is_booster(author_member):
        reward += BOOSTER_BONUS

    current = get_tokens(data, author_id)
    set_tokens(data, author_id, current + reward)
    save_data(data)


@bot.event
async def on_reaction_remove(reaction: discord.Reaction, user: discord.Member):
    if user.bot:
        return
    if reaction.message.channel.id != WATCHED_CHANNEL_ID:
        return
    if reaction.message.author.bot:
        return
    if user.id == reaction.message.author.id:
        return

    content_type = get_content_type(reaction.message)
    if content_type not in ("image", "video"):
        return

    data = load_data()
    reactor_id = str(user.id)
    message_id = str(reaction.message.id)
    author_id = str(reaction.message.author.id)

    reacted = get_reacted_messages(data, reactor_id)
    if message_id not in reacted:
        return

    still_reacted = False
    for r in reaction.message.reactions:
        async for u in r.users():
            if u.id == user.id:
                still_reacted = True
                break
        if still_reacted:
            break

    if still_reacted:
        return

    set_reacted(data, reactor_id, message_id, False)

    reward = REACTION_REWARD
    author_member = reaction.message.guild.get_member(reaction.message.author.id)
    if author_member and is_booster(author_member):
        reward += BOOSTER_BONUS

    current = get_tokens(data, author_id)
    set_tokens(data, author_id, current - reward)
    save_data(data)

# ── Scheduled Tasks ────────────────────────────────────────────────────────────

MIDNIGHT = time(hour=0, minute=0, tzinfo=timezone.utc)

@tasks.loop(time=MIDNIGHT)
async def daily_reset():
    now = datetime.now(timezone.utc)
    if now.weekday() == 6:
        return
    data = load_data()
    reset_count = 0
    for user_id, info in data.items():
        if info.get("tokens", STARTING_TOKENS) <= DAILY_RESET_THRESHOLD:
            info["tokens"] = DAILY_RESET_TOKENS
            reset_count += 1
    save_data(data)
    print(f"[{now.strftime('%Y-%m-%d')} midnight UTC] Daily reset: topped up {reset_count} user(s).")

@tasks.loop(time=MIDNIGHT)
async def weekly_reset():
    now = datetime.now(timezone.utc)
    if now.weekday() != 6:
        return
    data = load_data()
    for user_id in data:
        data[user_id]["tokens"] = WEEKLY_RESET_TOKENS
        data[user_id]["reacted_messages"] = {}
        data[user_id]["kek_refunded"] = []
    save_data(data)
    print(f"[{now.strftime('%Y-%m-%d')} midnight UTC] Weekly reset: all users reset to {WEEKLY_RESET_TOKENS} tokens.")

@daily_reset.before_loop
async def before_daily():
    await bot.wait_until_ready()

@weekly_reset.before_loop
async def before_weekly():
    await bot.wait_until_ready()

# ── Commands ───────────────────────────────────────────────────────────────────

@bot.command(name="tokens")
async def check_tokens(ctx: commands.Context, member: discord.Member = None):
    target = member or ctx.author
    data = load_data()
    balance = get_tokens(data, str(target.id))
    emoji = "💰" if balance > DAILY_RESET_THRESHOLD else "⚠️"
    await ctx.send(f"{emoji} **{target.display_name}** has **{balance} token{'s' if balance != 1 else ''}**.")

@bot.command(name="leaderboard", aliases=["lb"])
async def leaderboard(ctx: commands.Context):
    data = load_data()
    if not data:
        await ctx.send("No token data yet!")
        return
    guild = ctx.guild
    entries = []
    for user_id, info in data.items():
        member = guild.get_member(int(user_id))
        name = member.display_name if member else f"User {user_id}"
        entries.append((name, info.get("tokens", STARTING_TOKENS)))
    entries.sort(key=lambda x: x[1], reverse=True)
    top = entries[:10]
    medals = ["🥇", "🥈", "🥉"] + ["🏅"] * 7
    lines = ["**Token Leaderboard**"]
    for i, (name, tokens) in enumerate(top):
        lines.append(f"{medals[i]} **{name}** — {tokens} token{'s' if tokens != 1 else ''}")
    await ctx.send("\n".join(lines))

@bot.command(name="give")
@commands.has_any_role("Mod", "Centaur Suprem")
async def give_tokens(ctx: commands.Context, member: discord.Member, amount: int):
    data = load_data()
    user_id = str(member.id)
    current = get_tokens(data, user_id)
    set_tokens(data, user_id, current + amount)
    save_data(data)
    await ctx.send(f"✅ Gave **{amount}** token(s) to **{member.display_name}**. New balance: **{get_tokens(data, user_id)}**.")

@bot.command(name="take")
@commands.has_any_role("Mod", "Centaur Suprem")
async def take_tokens(ctx: commands.Context, member: discord.Member, amount: int):
    data = load_data()
    user_id = str(member.id)
    current = get_tokens(data, user_id)
    set_tokens(data, user_id, current - amount)
    save_data(data)
    await ctx.send(f"✅ Removed **{amount}** token(s) from **{member.display_name}**. New balance: **{get_tokens(data, user_id)}**.")

@bot.command(name="tokenhelp")
async def token_help(ctx: commands.Context):
    await ctx.send(
        "🪙 **Token Economy Rules**\n"
        f"• Everyone starts with **{STARTING_TOKENS} tokens**\n"
        f"• Sending a text message costs **{TEXT_COST} tokens**\n"
        f"• Posting an image or video costs **{IMAGE_COST} tokens**\n"
        f"• Each unique user reaction on your image/video gives **+{REACTION_REWARD} token**\n"
        f"• **{BOOSTER_ROLE}** earn **+{REACTION_REWARD + BOOSTER_BONUS} tokens** per unique reaction\n"
        f"• Get **{KEK_THRESHOLD} :kek: reactions** on a text message to get your tokens refunded\n"
        f"• At midnight, users with **{DAILY_RESET_THRESHOLD} or fewer tokens** are topped up to **{DAILY_RESET_TOKENS}**\n"
        f"• Every **Sunday at midnight**, everyone resets to **{WEEKLY_RESET_TOKENS} tokens**\n\n"
        "**Commands:** `!tokens` · `!leaderboard` · `!tokenhelp`"
    )

# ── Run ────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    bot.run(BOT_TOKEN)
