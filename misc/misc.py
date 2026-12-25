import asyncio
import logging
import os
import re
import time as pytime
from typing import Optional

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands, tasks

logger = logging.getLogger(__name__)

ROLE_NAME = "Self Block"
MAX_SECONDS = 30 * 86400
RETRY_SECONDS = 60

TIME_UNITS = {
    unit: seconds
    for seconds, names in (
        (1, "s sec seconde seconden second seconds"),
        (60, "m min minuut minuten minute minutes"),
        (3600, "u uur uren h hr hrs hour hours"),
        (86400, "d dag dagen day days"),
        (604800, "w wk week weken weeks"),
    )
    for unit in names.split()
}
TIME_PART = re.compile(r"(\d+)\s*([a-z]*)")


def parse_time_to_seconds(time_str: str) -> Optional[int]:
    """Parse e.g. '5s', '5m' or '1u30m' into seconds. Return None if invalid."""
    text = (time_str or "").strip().lower()
    if TIME_PART.sub("", text).strip():
        return None

    total = 0
    for value, unit in TIME_PART.findall(text):
        factor = TIME_UNITS.get(unit or "s")
        if factor is None:
            return None
        total += int(value) * factor
    return total or None


class UnblockView(discord.ui.View):
    """Persistent view: the button keeps working after a restart."""

    def __init__(self, cog: "MiscModule"):
        super().__init__(timeout=None)
        self.cog = cog

    # The message is ephemeral, so only the blocked user can click this.
    @discord.ui.button(label="Selfblock opheffen", emoji="🔓",
                       style=discord.ButtonStyle.danger, custom_id="self_censor:unblock")
    async def unblock(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        try:
            removed = await self.cog.unblock_user(interaction.guild, interaction.user.id)
        except discord.HTTPException:
            logger.exception("Selfblock opheffen mislukt voor user %s", interaction.user.id)
            await interaction.followup.send("Opheffen is mislukt, probeer het opnieuw.", ephemeral=True)
            return

        embed = discord.Embed(
            title="🔓 Selfblock Opgeheven",
            description=("Je selfblock is beëindigd. Je hebt weer toegang tot de server!"
                         if removed else "Er was geen actieve blokkade meer."),
            color=discord.Color.green(),
        )
        await interaction.edit_original_response(embed=embed, view=None)


class MiscModule(commands.Cog, name="misc"):
    def __init__(self, bot: commands.Bot, con: Optional[aiosqlite.Connection] = None):
        self.bot = bot
        self.con = con
        self.owns_con = False
        self.lock = asyncio.Lock()  # keeps blocking and unblocking from overlapping
        self.view: Optional[UnblockView] = None

    async def cog_load(self) -> None:
        if self.con is None:
            self.con = getattr(self.bot, "con", None)
        if self.con is None:
            self.con = await aiosqlite.connect("bot.db")
            self.owns_con = True

        await self._write(
            "CREATE TABLE IF NOT EXISTS active_censor_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "guild_id INTEGER NOT NULL, "
            "user_id INTEGER NOT NULL UNIQUE, "
            "role_id INTEGER NOT NULL, "
            "unmute_at REAL NOT NULL)"
        )
        self.view = UnblockView(self)
        self.bot.add_view(self.view)
        self.expire_sessions.start()

    async def cog_unload(self) -> None:
        self.expire_sessions.cancel()
        self.view.stop()
        if self.owns_con:
            await self.con.close()

    # --- database ---

    async def _write(self, sql: str, params: tuple = ()) -> None:
        await self.con.execute(sql, params)
        await self.con.commit()

    async def _fetch(self, sql: str, params: tuple = ()) -> list:
        async with self.con.execute(sql, params) as cursor:
            return await cursor.fetchall()

    # --- roles ---

    def _find_role(self, guild: discord.Guild) -> Optional[discord.Role]:
        role_id = os.getenv("CENSOR_ROLE_ID", "")
        role = guild.get_role(int(role_id)) if role_id.isdecimal() else None
        return role or discord.utils.get(guild.roles, name=ROLE_NAME)

    async def _remove_role(self, guild: discord.Guild, user_id: int, role_id: int) -> bool:
        """Remove the role. Return True if the member had it."""
        try:
            member = guild.get_member(user_id) or await guild.fetch_member(user_id)
            had_role = member.get_role(role_id) is not None
            await member.remove_roles(discord.Object(role_id), reason="Selfblock beëindigd")
        except discord.NotFound:  # member left or role was deleted
            return False
        return had_role

    async def unblock_user(self, guild: discord.Guild, user_id: int) -> bool:
        """End a user's selfblock now. Return True if there was one."""
        async with self.lock:
            key = (guild.id, user_id)
            rows = await self._fetch(
                "SELECT role_id FROM active_censor_sessions WHERE guild_id = ? AND user_id = ?", key)
            role = self._find_role(guild)
            role_id = rows[0][0] if rows else role.id if role else None
            if role_id is None:
                return False

            had_role = await self._remove_role(guild, user_id, role_id)
            await self._write(
                "DELETE FROM active_censor_sessions WHERE guild_id = ? AND user_id = ?", key)
            return had_role or bool(rows)

    # --- expiry: one loop handles all timers, including those from before a restart ---

    @tasks.loop(seconds=1)
    async def expire_sessions(self):
        try:
            async with self.lock:
                expired = await self._fetch(
                    "SELECT guild_id, user_id, role_id FROM active_censor_sessions "
                    "WHERE unmute_at <= ?", (pytime.time(),))

                for guild_id, user_id, role_id in expired:
                    try:
                        guild = self.bot.get_guild(guild_id)
                        if guild:  # None means the bot left the server
                            await self._remove_role(guild, user_id, role_id)
                    except Exception:
                        logger.exception("Rol verwijderen mislukt voor user %s", user_id)
                        await self._write(
                            "UPDATE active_censor_sessions SET unmute_at = ? WHERE user_id = ?",
                            (pytime.time() + RETRY_SECONDS, user_id))
                    else:
                        await self._write(
                            "DELETE FROM active_censor_sessions WHERE user_id = ?", (user_id,))
        except Exception:  # an uncaught error would stop the loop for good
            logger.exception("Fout in expire_sessions")

    @expire_sessions.before_loop
    async def before_expire_sessions(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name="self_censor",
                          description="Elimineert alle afleidingen in deze discord")
    @app_commands.describe(time="De tijdsduur voor zelfcensuur (bijv. 5s, 5m, 5u, 1u30m)")
    @app_commands.guild_only()
    async def self_censor(self, interaction: discord.Interaction, time: str):
        await interaction.response.defer(ephemeral=True)
        guild, member = interaction.guild, interaction.user

        seconds = parse_time_to_seconds(time)
        if seconds is None or seconds > MAX_SECONDS:
            await interaction.followup.send(
                "Ongeldige tijdsduur. Gebruik bijvoorbeeld `5s`, `5m` of `5u` (max. 30 dagen).",
                ephemeral=True)
            return

        try:
            async with self.lock:
                other = await self._fetch(
                    "SELECT 1 FROM active_censor_sessions WHERE user_id = ? AND guild_id != ?",
                    (member.id, guild.id))
                if other:
                    await interaction.followup.send(
                        "Je hebt al een actieve selfblock in een andere server.", ephemeral=True)
                    return

                role = self._find_role(guild) or await guild.create_role(
                    name=ROLE_NAME, permissions=discord.Permissions.none(),
                    reason="Role for self_censor command")
                unmute_at = pytime.time() + seconds

                # Save first: a crash can then never leave someone blocked forever.
                await self._write(
                    "INSERT INTO active_censor_sessions (guild_id, user_id, role_id, unmute_at) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET "
                    "role_id = excluded.role_id, unmute_at = excluded.unmute_at",
                    (guild.id, member.id, role.id, unmute_at))
                await member.add_roles(role, reason=f"Self censor for {time}")
        except discord.Forbidden:
            await interaction.followup.send(
                "De bot heeft onvoldoende rechten om de rol aan te maken of toe te wijzen.",
                ephemeral=True)
            return
        except Exception:
            logger.exception("Selfblock starten mislukt voor user %s", member.id)
            await interaction.followup.send("Er is een fout opgetreden.", ephemeral=True)
            return

        stamp = int(unmute_at)
        embed = discord.Embed(
            title="🛡️ Focus Modus Geactiveerd",
            description=(
                f"Je hebt jezelf succesvol geblokkeerd voor **{time}**.\n\n"
                f"⏳ **Verloopt over:** <t:{stamp}:R> (<t:{stamp}:f>)\n"
                "⚠️ Serverkanalen en meldingen zijn tijdelijk uitgeschakeld om afleiding te voorkomen.\n\n"
                "Heb je toch eerder toegang nodig? Klik dan op de onderstaande knop."
            ),
            color=discord.Color.brand_red(),
        )
        await interaction.followup.send(embed=embed, view=self.view, ephemeral=True)