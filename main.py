"""PLAY Discord Bot.

Coins are redeemable for licenses and are NEVER used in random games.
Start: 1,000 coins once per member per server. 7 Days Key: 19,000 coins.
All games are free and never touch coins.
"""
import asyncio
import collections
import logging
import os
import random
import sqlite3
import time

import discord
from discord import app_commands
from discord.ext import commands
from google import genai
from google.genai import types

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("play")

TOKEN = os.getenv("DISCORD_TOKEN")
OWNER_ID = int(os.getenv("OWNER_ID") or 0)  # if set, only you mint/approve
DATA_DIR = os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or os.getenv("DATA_DIR") or "."
DATABASE_PATH = os.getenv("DATABASE_PATH") or os.path.join(DATA_DIR, "play.db")
if os.getenv("RAILWAY_ENVIRONMENT_ID"):
    volume = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    if not volume or not os.path.abspath(DATABASE_PATH).startswith(
            os.path.abspath(volume) + os.sep):
        raise SystemExit("Attach a Railway Volume and keep DATABASE_PATH inside it.")
os.makedirs(os.path.dirname(os.path.abspath(DATABASE_PATH)), exist_ok=True)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite"
ai = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None
START_COINS = 1_000
LICENSE_PRICE = 19_000  # 7 Days Key

# ---------- database (everything is separated per server) ----------
db = sqlite3.connect(DATABASE_PATH)
db.row_factory = sqlite3.Row
with db:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS settings(
        guild_id INTEGER PRIMARY KEY, chat_channel INTEGER,
        announce_channel INTEGER);
    CREATE TABLE IF NOT EXISTS balances(
        guild_id INTEGER, user_id INTEGER,
        coins INTEGER NOT NULL DEFAULT 0 CHECK(coins >= 0),
        PRIMARY KEY(guild_id, user_id));
    CREATE TABLE IF NOT EXISTS tickets(
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER,
        user_id INTEGER, channel_id INTEGER, price INTEGER,
        status TEXT NOT NULL DEFAULT 'open');
    CREATE TABLE IF NOT EXISTS spins(
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER,
        user_id INTEGER, number INTEGER, color TEXT, at INTEGER);
    CREATE TABLE IF NOT EXISTS ledger(
        ref TEXT PRIMARY KEY, guild_id INTEGER, user_id INTEGER,
        amount INTEGER, kind TEXT, at INTEGER);
    """)


def settings(guild_id):
    with db:
        db.execute("INSERT OR IGNORE INTO settings(guild_id) VALUES(?)", (guild_id,))
    return db.execute("SELECT * FROM settings WHERE guild_id=?", (guild_id,)).fetchone()


if "autochat" not in [c[1] for c in db.execute("PRAGMA table_info(settings)")]:
    with db:
        db.execute("ALTER TABLE settings ADD COLUMN autochat INTEGER NOT NULL DEFAULT 1")

# ---------- play points (for fun only, never linked to coins) ----------
with db:
    db.execute("CREATE TABLE IF NOT EXISTS fun(guild_id INTEGER, user_id INTEGER, "
               "points INTEGER NOT NULL DEFAULT 1000 CHECK(points >= 0), "
               "daily INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(guild_id, user_id))")


def points_row(guild_id, user_id):
    with db:
        db.execute("INSERT OR IGNORE INTO fun(guild_id,user_id) VALUES(?,?)",
                   (guild_id, user_id))
    return db.execute("SELECT * FROM fun WHERE guild_id=? AND user_id=?",
                      (guild_id, user_id)).fetchone()


def play(guild_id, user_id, bet, won, multiplier):
    """Settle a points bet. Returns False if not enough points."""
    if points_row(guild_id, user_id)["points"] < bet:
        return False
    change = bet * (multiplier - 1) if won else -bet
    with db:
        db.execute("UPDATE fun SET points=points+? WHERE guild_id=? AND user_id=?",
                   (change, guild_id, user_id))
    return True


def claim_daily(guild_id, user_id, now):
    """Returns 0 if claimed, else seconds left."""
    wait = points_row(guild_id, user_id)["daily"] + 86400 - now
    if wait > 0:
        return wait
    with db:
        db.execute("UPDATE fun SET points=points+1000, daily=? "
                   "WHERE guild_id=? AND user_id=?", (now, guild_id, user_id))
    return 0
# ---------- end play points ----------

if "ticket_category" not in [c[1] for c in db.execute("PRAGMA table_info(settings)")]:
    with db:
        db.execute("ALTER TABLE settings ADD COLUMN ticket_category INTEGER")

for table, column in (("balances", "golden INTEGER NOT NULL DEFAULT 0"),
                      ("tickets", "golden INTEGER NOT NULL DEFAULT 0")):
    if "golden" not in [c[1] for c in db.execute(f"PRAGMA table_info({table})")]:
        with db:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")

# ---------- money ----------
if "origin_id" not in [c[1] for c in db.execute("PRAGMA table_info(tickets)")]:
    with db:
        db.execute("ALTER TABLE tickets ADD COLUMN origin_id INTEGER")


def record(ref, guild_id, user_id, amount, kind):
    """Apply a coin change once per unique ref. Call inside `with db:`."""
    new = db.execute("INSERT OR IGNORE INTO ledger VALUES(?,?,?,?,?,?)",
                     (ref, guild_id, user_id, amount, kind, int(time.time()))).rowcount
    if new:
        db.execute("INSERT OR IGNORE INTO balances(guild_id,user_id) VALUES(?,?)",
                   (guild_id, user_id))
        db.execute("UPDATE balances SET coins=coins+? WHERE guild_id=? AND user_id=?",
                   (amount, guild_id, user_id))
    return bool(new)


def ensure(guild_id, user_id):
    """Give the starting coins, only the first time. Call inside `with db:`."""
    record(f"start:{guild_id}:{user_id}", guild_id, user_id, START_COINS, "start")


def coins_of(guild_id, user_id):
    return db.execute("SELECT coins FROM balances WHERE guild_id=? AND user_id=?",
                      (guild_id, user_id)).fetchone()["coins"]


def balance_of(guild_id, user_id):
    with db:
        ensure(guild_id, user_id)
    return coins_of(guild_id, user_id)


def transfer(ref, guild_id, sender, receiver, amount):
    with db:
        ensure(guild_id, sender)
        ensure(guild_id, receiver)
        if amount <= 0 or coins_of(guild_id, sender) < amount:
            return False
        if not record(f"{ref}:out", guild_id, sender, -amount, "send"):
            return False
        record(f"{ref}:in", guild_id, receiver, amount, "receive")
    return True


def grant(ref, guild_id, user_id, amount):
    with db:
        ensure(guild_id, user_id)
        return record(ref, guild_id, user_id, amount, "admin_add")


# give back coins for unused Golden Tickets from the previous version
with db:
    for row in db.execute("SELECT * FROM balances WHERE golden > 0").fetchall():
        db.execute("UPDATE balances SET golden=0, coins=coins+? "
                   "WHERE guild_id=? AND user_id=?",
                   (19_000 * row["golden"], row["guild_id"], row["user_id"]))
    db.execute("UPDATE tickets SET price=19000, golden=0 WHERE golden=1")


def open_ticket(guild_id, user_id, origin_id):
    """Returns (ticket_id, None) or (None, reason)."""
    with db:
        ensure(guild_id, user_id)
        if db.execute("SELECT 1 FROM tickets WHERE guild_id=? AND user_id=? "
                      "AND status IN ('open','processing')", (guild_id, user_id)).fetchone():
            return None, "You already have a pending ticket."
        have = coins_of(guild_id, user_id)
        if have < LICENSE_PRICE:
            return None, f"You need {LICENSE_PRICE:,} coins. You have {have:,}."
        ticket_id = db.execute(
            "INSERT INTO tickets(guild_id,user_id,price,origin_id) VALUES(?,?,?,?)",
            (guild_id, user_id, LICENSE_PRICE, origin_id)).lastrowid
        record(f"redeem:{ticket_id}", guild_id, user_id, -LICENSE_PRICE, "redeem")
    return ticket_id, None


def finish_ticket(ticket, status, refund):
    """Close an open ticket once; optionally refund. Returns True if changed."""
    with db:
        changed = db.execute("UPDATE tickets SET status=? WHERE id=? AND status='open'",
                             (status, ticket["id"])).rowcount
        if changed and refund:
            record(f"refund:{ticket['id']}", ticket["guild_id"], ticket["user_id"],
                   ticket["price"], "refund")
    return bool(changed)
# ---------- end money ----------


def ticket_for(channel_id):
    return db.execute("SELECT * FROM tickets WHERE channel_id=?",
                      (channel_id,)).fetchone()


def is_admin(user):
    if OWNER_ID:
        return user.id == OWNER_ID
    return user.guild_permissions.manage_guild


async def deny(interaction, text="Only an admin can do that."):
    await interaction.response.send_message(text, ephemeral=True)


async def publish(ticket, text):
    """Public transaction notice. Never pass a key here."""
    channel_id = settings(ticket["guild_id"])["announce_channel"] or ticket["origin_id"]
    channel = bot.get_channel(channel_id or 0)
    if channel:
        try:
            await channel.send(text)
        except discord.HTTPException:
            log.warning("Could not post public notice")


def refund_text(ticket):
    return f"↩️ <@{ticket['user_id']}> was refunded {ticket['price']:,} coins."


# ---------- ticket buttons (keep working after restarts) ----------
class KeyModal(discord.ui.Modal, title="Approve redemption"):
    key = discord.ui.TextInput(label="7 Days Key to send", max_length=500)

    async def on_submit(self, interaction: discord.Interaction):
        ticket = ticket_for(interaction.channel_id)
        if not ticket or not is_admin(interaction.user):
            return await deny(interaction)
        if not finish_ticket(ticket, "processing", refund=False):
            return await deny(interaction, "This ticket is already handled.")
        try:
            await interaction.response.send_message(
                f"✅ Approved, <@{ticket['user_id']}>. Your 7 Days Key:\n"
                f"||{discord.utils.escape_markdown(self.key.value)}||\n"
                "Save it before the ticket is closed.")
        except discord.HTTPException:
            with db:  # delivery failed, so reopen
                db.execute("UPDATE tickets SET status='open' WHERE id=?", (ticket["id"],))
            raise
        with db:
            db.execute("UPDATE tickets SET status='approved' WHERE id=?", (ticket["id"],))
        await publish(ticket, f"✅ Redemption #{ticket['id']} approved for "
                              f"<@{ticket['user_id']}> (7 Days Key).")


class TicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success,
                       custom_id="play:approve")
    async def approve(self, interaction: discord.Interaction, _):
        if not is_admin(interaction.user):
            return await deny(interaction)
        await interaction.response.send_modal(KeyModal())

    @discord.ui.button(label="Reject + refund", style=discord.ButtonStyle.danger,
                       custom_id="play:reject")
    async def reject(self, interaction: discord.Interaction, _):
        ticket = ticket_for(interaction.channel_id)
        if not ticket or not is_admin(interaction.user):
            return await deny(interaction)
        if not finish_ticket(ticket, "rejected", refund=True):
            return await deny(interaction, "This ticket is already handled.")
        await interaction.response.send_message(
            f"❌ Rejected. {ticket['price']:,} coins refunded to <@{ticket['user_id']}>.")
        await publish(ticket, refund_text(ticket))

    @discord.ui.button(label="Close", style=discord.ButtonStyle.secondary,
                       custom_id="play:close")
    async def close(self, interaction: discord.Interaction, _):
        if not is_admin(interaction.user):
            return await deny(interaction)
        ticket = ticket_for(interaction.channel_id)
        if ticket and ticket["status"] in ("open", "processing"):
            return await deny(interaction, "Approve or reject it first.")
        await interaction.response.send_message("Closing…")
        await interaction.channel.delete()


# ---------- bot ----------
class Play(commands.Bot):
    pending_notices = []

    async def setup_hook(self):
        with db:  # recover from a restart in the middle of an action
            db.execute("UPDATE tickets SET status='open' WHERE status='processing'")
        for t in db.execute("SELECT * FROM tickets WHERE channel_id IS NULL "
                            "AND status='open'").fetchall():
            if finish_ticket(t, "failed", refund=True):
                self.pending_notices.append(t)
        self.add_view(TicketView())
        await self.tree.sync()


intents = discord.Intents.default()
intents.message_content = True  # enable in the Developer Portal too
intents.members = True  # for welcome messages; enable in the Portal too
bot = Play(command_prefix="!", intents=intents,
           allowed_mentions=discord.AllowedMentions(everyone=False, roles=False))


@bot.event
async def on_ready():
    log.info("Logged in as %s in %d servers", bot.user, len(bot.guilds))
    while bot.pending_notices:
        t = bot.pending_notices.pop()
        await publish(t, refund_text(t))


# ---------- AI chat ----------
SYSTEM = ("You are PLAY BOT, a friendly Discord community bot. Reply in the user's "
          "language: Filipino, English or Taglish. Be natural and brief (under 120 "
          "words). You cannot change coins, approve redemptions or give keys; "
          "point members to /balance or /redeem.")
# memory only, separated per (server, channel); cleared on restart
chat_memory = collections.defaultdict(lambda: collections.deque(maxlen=12))
locks = collections.defaultdict(asyncio.Lock)
last_reply = {}


async def ask_ai(guild_id, channel_id, name, text):
    """Returns a reply, or None if the AI is unavailable."""
    if not ai:
        return None
    key = (guild_id, channel_id)
    async with locks[key]:
        said = f"{name}: {text[:1500]}"
        contents = [types.Content(role=role, parts=[types.Part(text=t)])
                    for role, t in [*chat_memory[key], ("user", said)]]
        try:
            response = await asyncio.wait_for(ai.aio.models.generate_content(
                model=GEMINI_MODEL, contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM, max_output_tokens=2048)), 45)
            reply = (response.text or "").strip()[:1800]
        except Exception:
            log.exception("Gemini request failed")
            return None
        if reply:
            chat_memory[key].extend([("user", said), ("model", reply)])
        return reply or None


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild or not message.content.strip():
        return
    config = settings(message.guild.id)
    mentioned = bot.user in message.mentions  # works in any channel
    auto = config["autochat"] and message.channel.id == config["chat_channel"]
    if not (mentioned or auto) or ticket_for(message.channel.id):
        return
    now = time.monotonic()
    if now - last_reply.get(message.channel.id, 0) < 8:
        return
    last_reply[message.channel.id] = now
    async with message.channel.typing():
        reply = await ask_ai(message.guild.id, message.channel.id,
                             message.author.display_name, message.clean_content)
    if not reply and mentioned:
        reply = "AI chat is unavailable right now. Try again later."
    if reply:
        await message.channel.send(reply, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(description="Talk to PLAY BOT")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 10)
async def chat(interaction: discord.Interaction,
               message: app_commands.Range[str, 1, 1000]):
    if ticket_for(interaction.channel_id):
        return await deny(interaction, "AI chat is off inside tickets.")
    await interaction.response.defer()
    name = interaction.user.display_name
    reply = await ask_ai(interaction.guild_id, interaction.channel_id, name, message)
    await interaction.followup.send(
        f"> **{name}:** {message[:150]}\n"
        f"{reply or 'AI chat is unavailable right now. Try again later.'}",
        allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(description="Admin: turn automatic chat on or off")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def autochat(interaction: discord.Interaction, enabled: bool):
    if not interaction.user.guild_permissions.manage_guild:
        return await deny(interaction)
    settings(interaction.guild_id)
    with db:
        db.execute("UPDATE settings SET autochat=? WHERE guild_id=?",
                   (int(enabled), interaction.guild_id))
    await interaction.response.send_message(
        f"Automatic chat {'enabled' if enabled else 'disabled'}. "
        "It replies only in the /setchat channel.", ephemeral=True)


@bot.tree.command(description="Admin: choose the category for redemption tickets")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def setcategory(interaction: discord.Interaction,
                      category: discord.CategoryChannel):
    if not interaction.user.guild_permissions.manage_guild:
        return await deny(interaction)
    settings(interaction.guild_id)
    with db:
        db.execute("UPDATE settings SET ticket_category=? WHERE guild_id=?",
                   (category.id, interaction.guild_id))
    await interaction.response.send_message(
        f"Tickets will be created in **{category.name}**.", ephemeral=True)


# ---------- welcome ----------
@bot.event
async def on_member_join(member: discord.Member):
    if member.bot:
        return
    balance_of(member.guild.id, member.id)  # gives the 1,000 once
    channel = (member.guild.get_channel(
        settings(member.guild.id)["announce_channel"] or 0)
        or member.guild.system_channel)
    if channel:
        try:
            await channel.send(
                f"👋 Welcome {member.mention}! New members get 1,000 starting "
                "coins once. Check /balance.")
        except discord.HTTPException:
            log.warning("Could not send welcome message")


# ---------- admin setup ----------
def setting_command(name, column, label):
    @bot.tree.command(name=name, description=f"Admin: set the {label} channel")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def command(interaction: discord.Interaction, channel: discord.TextChannel):
        if not interaction.user.guild_permissions.manage_guild:
            return await deny(interaction)
        settings(interaction.guild_id)
        with db:
            db.execute(f"UPDATE settings SET {column}=? WHERE guild_id=?",
                       (channel.id, interaction.guild_id))
        await interaction.response.send_message(
            f"{label.title()} channel: {channel.mention}", ephemeral=True)


setting_command("setchat", "chat_channel", "chat")
setting_command("setannounce", "announce_channel", "announcement")


# ---------- coins ----------
@bot.tree.command(description="Show a coin balance")
@app_commands.guild_only()
async def balance(interaction: discord.Interaction, member: discord.Member | None = None):
    member = member or interaction.user
    if member != interaction.user and not is_admin(interaction.user):
        return await deny(interaction, "You can only view your own balance.")
    if member.bot:
        return await deny(interaction, "Bots don't have coins.")
    await interaction.response.send_message(
        f"💰 {member.display_name}: {balance_of(interaction.guild_id, member.id):,} coins")


@bot.tree.command(description="Send your coins to a member")
@app_commands.guild_only()
async def sendcoins(interaction: discord.Interaction, member: discord.Member,
                    amount: app_commands.Range[int, 1, None]):
    if member.bot or member.id == interaction.user.id:
        return await deny(interaction, "Choose another member (not a bot).")
    if not transfer(str(interaction.id), interaction.guild_id,
                    interaction.user.id, member.id, amount):
        return await deny(interaction, "Not enough coins.")
    await interaction.response.send_message(
        f"💸 {interaction.user.mention} sent {amount:,} coins to {member.mention}.")


@bot.tree.command(description="Admin: give coins to a member")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def addcoins(interaction: discord.Interaction, member: discord.Member,
                   amount: app_commands.Range[int, 1, 1_000_000]):
    if not is_admin(interaction.user):
        return await deny(interaction)
    if member.bot:
        return await deny(interaction, "Bots can't hold coins.")
    if not grant(str(interaction.id), interaction.guild_id, member.id, amount):
        return await deny(interaction, "Already processed.")
    await interaction.response.send_message(f"➕ Added {amount:,} coins to {member.mention}.")


@bot.tree.command(description="Top coin holders in this server")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 10)
async def leaderboard(interaction: discord.Interaction):
    rows = db.execute("SELECT user_id, coins FROM balances WHERE guild_id=? "
                      "ORDER BY coins DESC, user_id LIMIT 10",
                      (interaction.guild_id,)).fetchall()
    text = "\n".join(f"{i}. <@{r['user_id']}>: {r['coins']:,} coins"
                     for i, r in enumerate(rows, 1)) or "No balances yet."
    await interaction.response.send_message(
        f"🏆 **Leaderboard**\n{text}",
        allowed_mentions=discord.AllowedMentions.none())


# ---------- private redemption tickets ----------
@bot.tree.command(description="Redeem 19,000 coins for a 7 Days Key")
@app_commands.guild_only()
async def redeem(interaction: discord.Interaction):
    guild, user = interaction.guild, interaction.user
    await interaction.response.defer(ephemeral=True)
    ticket_id, reason = open_ticket(guild.id, user.id, interaction.channel_id)
    if reason:
        return await interaction.followup.send(reason)

    allow = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, read_message_history=True)
    overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                  guild.me: allow, user: allow}
    if OWNER_ID:
        owner = guild.get_member(OWNER_ID)
        if not owner:
            try:
                owner = await guild.fetch_member(OWNER_ID)
            except discord.HTTPException:
                owner = None
        if owner:
            overwrites[owner] = allow
    else:
        for role in guild.roles:
            if role.permissions.manage_guild and not role.managed:
                overwrites[role] = allow
    ticket = db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
    try:
        category = guild.get_channel(settings(guild.id)["ticket_category"] or 0)
        channel = await guild.create_text_channel(
            f"7days-key-{ticket_id}", overwrites=overwrites,
            category=category)
        with db:
            db.execute("UPDATE tickets SET channel_id=? WHERE id=?", (channel.id, ticket_id))
        await channel.send(
            f"{user.mention} redemption #{ticket_id} (7 Days Key): "
            f"{LICENSE_PRICE:,} coins deducted. Waiting for admin approval.", view=TicketView())
    except discord.HTTPException:
        log.exception("Ticket creation failed")
        if finish_ticket(ticket, "failed", refund=True):
            await publish(ticket, refund_text(ticket))
        return await interaction.followup.send(
            "I couldn't create the ticket. Coins refunded. "
            "An admin should check my Manage Channels permission.")
    await interaction.followup.send(f"Ticket created: {channel.mention}")
    await publish(ticket, f"🎟️ <@{user.id}> redeemed {LICENSE_PRICE:,} coins "
                          f"(ticket #{ticket_id}, pending approval).")


@bot.event
async def on_guild_channel_delete(channel):
    ticket = ticket_for(channel.id)
    # refunds only if it was still waiting
    if ticket and finish_ticket(ticket, "deleted", refund=True):
        await publish(ticket, refund_text(ticket))


# ---------- free games (no coins) ----------
class JoinView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.players = set()

    @discord.ui.button(label="Join (free)", style=discord.ButtonStyle.primary)
    async def join(self, interaction: discord.Interaction, _):
        self.players.add(interaction.user.id)
        await interaction.response.send_message("You're in!", ephemeral=True)


@bot.tree.command(description="Admin: start a free public draw (no prizes in coins)")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
@app_commands.checks.cooldown(1, 45)
async def game(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.manage_guild:
        return await deny(interaction)
    channel = (interaction.guild.get_channel(
        settings(interaction.guild_id)["announce_channel"] or 0) or interaction.channel)
    await interaction.response.defer(ephemeral=True)
    view = JoinView()
    msg = await channel.send("🎮 **Free Lucky Draw!** Join within 30 seconds.", view=view)
    await interaction.followup.send(f"Game started in {channel.mention}.")
    await asyncio.sleep(30)
    view.stop()
    result = (f"🏆 Winner: <@{random.choice(list(view.players))}> (just for fun!)"
              if view.players else "Nobody joined this round.")
    await msg.edit(content="🎮 Lucky Draw closed.", view=None)
    await channel.send(result)


RED = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}


def color_of(n):
    return "🟢" if n == 0 else "🔴" if n in RED else "⚫"


SPIN_COST = 1_000  # Play Points
PRIZES = [0, 1, 100, 500, 10_000]  # 0 = no prize
ODDS = [13, 60, 20, 5, 2]  # percent


@bot.tree.command(description="Prize roulette: 1,000 Play Points per spin (no real value)")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 10)
async def roulette(interaction: discord.Interaction):
    prize = random.choices(PRIZES, weights=ODDS)[0]
    # settle first: take the cost, then add the prize
    if points_row(interaction.guild_id, interaction.user.id)["points"] < SPIN_COST:
        return await deny(interaction, NO_POINTS)
    with db:
        db.execute("UPDATE fun SET points=points-?+? WHERE guild_id=? AND user_id=?",
                   (SPIN_COST, prize, interaction.guild_id, interaction.user.id))
        db.execute("INSERT INTO spins(guild_id,user_id,number,color,at) VALUES(?,?,?,?,?)",
                   (interaction.guild_id, interaction.user.id, prize, "🎁", int(time.time())))
    head = (f"**{interaction.user.display_name}** paid 🎲 **{SPIN_COST:,}** points "
            "to spin the roulette")
    await interaction.response.send_message(f"{head}\n🎡 Spinning…")
    for delay in (0.8, 1.0, 1.2, 1.5):
        await asyncio.sleep(delay)
        strip = " | ".join(f"{p:,}" for p in random.sample(PRIZES, len(PRIZES)))
        await interaction.edit_original_response(content=f"{head}\n🎡 {strip}")
    await interaction.edit_original_response(
        content=f"{head}\n🎯 " + (f"You got **{prize:,}** Play Points!"
                                    if prize else "No prize this time. 😢"))


@bot.tree.command(description="Last 10 roulette spins in this server")
@app_commands.guild_only()
async def history(interaction: discord.Interaction):
    rows = db.execute("SELECT * FROM spins WHERE guild_id=? ORDER BY id DESC LIMIT 10",
                      (interaction.guild_id,)).fetchall()
    text = "\n".join(f"{r['color']} **{r['number']}** <@{r['user_id']}> <t:{r['at']}:R>"
                     for r in rows) or "No spins yet."
    await interaction.response.send_message(
        text, allowed_mentions=discord.AllowedMentions.none())


COLORS = {"Red": "🔴", "Blue": "🔵", "Green": "🟢", "Yellow": "🟡",
          "White": "⚪", "Purple": "🟣"}


NO_POINTS = "Not enough Play Points. Try /daily."


@bot.tree.command(description="Color Game for fun (Play Points, no real value)")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 5)
@app_commands.choices(color=[app_commands.Choice(name=c, value=c) for c in COLORS])
async def colorgame(interaction: discord.Interaction, color: app_commands.Choice[str],
                    bet: app_commands.Range[int, 1, None] = 100):
    dice = random.choices(list(COLORS), k=3)
    hits = dice.count(color.value)
    # 1, 2 or 3 matches win 1x, 2x or 3x the bet, plus the bet back
    if not play(interaction.guild_id, interaction.user.id, bet, hits > 0, hits + 1):
        return await deny(interaction, NO_POINTS)
    head = (f"**{interaction.user.display_name}** bet 🎲 **{bet:,}** points "
            f"on {COLORS[color.value]} **{color.value}**")
    await interaction.response.send_message(f"{head}\nRolling 3 dice... 🎲🎲🎲")
    for delay in (0.8, 1.0, 1.2, 1.4):
        await asyncio.sleep(delay)
        frame = " ".join(random.choices(list(COLORS.values()), k=3))
        await interaction.edit_original_response(content=f"{head}\n🎲 {frame}")
    await asyncio.sleep(1)
    end = (f"{hits}x {color.value}! You won **{bet * hits:,}** "
           f"(total back **{bet * (hits + 1):,}**) 🎉" if hits else "No match. 😢")
    await interaction.edit_original_response(
        content=f"{head}\n{' '.join(COLORS[d] for d in dice)}\n{end}")


@bot.tree.command(description="Coin Flip for fun (Play Points, no real value)")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 5)
@app_commands.choices(side=[app_commands.Choice(name=n, value=n)
                            for n in ("Heads", "Tails")])
async def coinflip(interaction: discord.Interaction, side: app_commands.Choice[str],
                   bet: app_commands.Range[int, 1, None] = 100):
    result = random.choice(["Heads", "Tails"])
    won = result == side.value
    if not play(interaction.guild_id, interaction.user.id, bet, won, 2):
        return await deny(interaction, NO_POINTS)
    head = (f"**{interaction.user.display_name}** bet 🎲 **{bet:,}** points "
            f"and chose **{side.value.lower()}**")
    await interaction.response.send_message(f"{head}\nThe coin spins... 🪙")
    await asyncio.sleep(2)
    end = f"you won **{bet * 2:,}**!! 🎉" if won else "you lost. 😢"
    await interaction.edit_original_response(
        content=f"{head}\nThe coin landed on **{result}**... and {end}")


@bot.tree.command(description="Your Play Points (for fun only)")
@app_commands.guild_only()
async def points(interaction: discord.Interaction):
    have = points_row(interaction.guild_id, interaction.user.id)["points"]
    await interaction.response.send_message(
        f"🎲 | **{interaction.user.display_name}**, you currently have "
        f"**{have:,}** Play Points!")


@bot.tree.command(description="Claim 1,000 free Play Points every 24 hours")
@app_commands.guild_only()
async def daily(interaction: discord.Interaction):
    wait = claim_daily(interaction.guild_id, interaction.user.id, int(time.time()))
    await interaction.response.send_message(
        f"Come back <t:{int(time.time()) + wait}:R>." if wait
        else "🎁 You got 1,000 Play Points!", ephemeral=True)


@bot.tree.command(description="Admin: post a public announcement")
@app_commands.guild_only()
@app_commands.default_permissions(manage_guild=True)
async def announce(interaction: discord.Interaction, message: str):
    if not interaction.user.guild_permissions.manage_guild:
        return await deny(interaction)
    channel = interaction.guild.get_channel(
        settings(interaction.guild_id)["announce_channel"] or 0)
    if not channel:
        return await deny(interaction, "Run /setannounce first.")
    await interaction.response.defer(ephemeral=True)
    await channel.send(f"📢 {message[:1900]}")
    await interaction.followup.send("Posted.")


@bot.tree.error
async def on_error(interaction: discord.Interaction, error):
    if isinstance(error, app_commands.CommandOnCooldown):
        text = f"Wait {error.retry_after:.0f}s and try again."
    else:
        log.error("Command failed", exc_info=error)
        text = "Something went wrong. Check my channel permissions."
    send = (interaction.followup.send if interaction.response.is_done()
            else interaction.response.send_message)
    await send(text, ephemeral=True)


if not TOKEN:
    raise SystemExit("Set the DISCORD_TOKEN variable in Railway.")
bot.run(TOKEN, log_handler=None)
