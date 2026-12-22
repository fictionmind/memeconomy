"""Checks token, channel, permissions and roles on the real server, without
starting the bot: it posts nothing and does not touch the database."""
import asyncio
import sys

import discord

import bot as config

REQUIRED = {
    "view_channel": "View Channel",
    "send_messages": "Send Messages",
    "read_message_history": "Read Message History",
    "add_reactions": "Add Reactions",
    "embed_links": "Embed Links",
    "manage_messages": "Manage Messages (to delete unpaid posts)",
}


def inspect(channel, leaderboard_channel):
    """(errors, warnings) for the channels as the bot sees them."""
    errors, warnings = [], []
    if channel is None:
        return [f"Channel {config.WATCHED_CHANNEL_ID} not found: wrong CHANNEL_ID, "
                "or the bot was not invited to the server / cannot see the channel."], []
    if not isinstance(channel, discord.TextChannel):
        return ["CHANNEL_ID must be a normal text channel."], []
    allowed = channel.permissions_for(channel.guild.me)
    errors += [f"Missing permission in #{channel.name}: {label}"
               for name, label in REQUIRED.items() if not getattr(allowed, name)]
    if leaderboard_channel is None:
        errors.append(f"Leaderboard channel {config.LEADERBOARD_CHANNEL_ID} not found.")
    elif leaderboard_channel.id != channel.id:
        allowed = leaderboard_channel.permissions_for(leaderboard_channel.guild.me)
        errors += [f"Missing permission in #{leaderboard_channel.name}: {REQUIRED[name]}"
                   for name in ("view_channel", "send_messages", "embed_links") if not getattr(allowed, name)]
    roles = {role.name for role in channel.guild.roles}
    for name in sorted(config.EXEMPT_ROLES | {config.BOOSTER_ROLE}):
        if name not in roles:
            warnings.append(f"No role is named exactly \"{name}\" (see the top of bot.py).")
    if not any(e.name.lower() == config.KEK_EMOJI for e in channel.guild.emojis):
        warnings.append(f"The server has no :{config.KEK_EMOJI}: emoji, so refunds need one from another server.")
    return errors, warnings


async def run() -> int:
    if not config.BOT_TOKEN or not config.WATCHED_CHANNEL_ID:
        print("❌ Set BOT_TOKEN and CHANNEL_ID in .env (see .env.example).")
        return 1
    client = discord.Client(intents=config.intents)
    result = []

    @client.event
    async def on_ready():
        result.append(inspect(client.get_channel(config.WATCHED_CHANNEL_ID),
                              client.get_channel(config.LEADERBOARD_CHANNEL_ID)))
        print(f"✅ Logged in as {client.user}")
        await client.close()

    try:
        async with client:
            await asyncio.wait_for(client.start(config.BOT_TOKEN), timeout=60)
    except discord.LoginFailure:
        print("❌ Discord rejected BOT_TOKEN. Reset it in the Developer Portal → Bot.")
    except discord.PrivilegedIntentsRequired:
        print("❌ Turn on Message Content Intent and Server Members Intent in the Developer Portal → Bot.")
    except (OSError, asyncio.TimeoutError) as error:
        print(f"❌ Could not reach Discord: {error or 'timeout'}")
    if not result:
        return 1
    errors, warnings = result[0]
    for line in errors:
        print(f"❌ {line}")
    for line in warnings:
        print(f"⚠️ {line}")
    print("❌ Fix the errors above and try again." if errors else "✅ Ready to start.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
