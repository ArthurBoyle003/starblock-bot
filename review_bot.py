import asyncio
import json
import logging
import os
import random
from pathlib import Path
from typing import Any

import discord
from discord import app_commands

# ==========================================
# Configuration
# ==========================================
TOKEN = os.getenv("REVIEW_TOKEN", "").strip()

STAFF_ROLE_ID = 1571831874559418428
NO_VOTE_ROLE_IDS: frozenset[int] = frozenset({
    1571831158566817822,
    1571831874559418428,
    1571833501873995817,
})

DATA_FILE = Path("review_data.json")

# UI Display Constants (Keep UI strings intact)
STAR_FULL = "🌟"
STAR_EMPTY = "▫️"
BUTTON_EMOJI = "🌟"

COLORS: tuple[int, ...] = (
    0xF8BBD0,
    0xCE93D8,
    0x90CAF9,
    0x80DEEA,
    0xA5D6A7,
    0xFFF59D,
    0xFFCC80,
    0xFFAB91,
)

MODAL_LABEL = "พวกเราอยากบอกทีมงานว่า"
CARD_LABEL = "รีวิวทีมงานว่า"
HIDE_AFTER_CARD = 45
HIDE_AFTER_LIST = 120

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("staff_review_bot")

_background_tasks: set[asyncio.Task[Any]] = set()


# ==========================================
# Storage & Permissions
# ==========================================
def load_data() -> dict[str, dict[str, Any]]:
    if not DATA_FILE.exists():
        return {"sb": {}, "sr": {}}

    try:
        with DATA_FILE.open("r", encoding="utf-8") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to load %s: %s", DATA_FILE, exc)
        return {"sb": {}, "sr": {}}

    if not isinstance(raw, dict):
        return {"sb": {}, "sr": {}}

    sb = raw.get("sb") if isinstance(raw.get("sb"), dict) else {}
    sr = raw.get("sr") if isinstance(raw.get("sr"), dict) else {}
    return {"sb": sb, "sr": sr}


def save_data(data: dict[str, dict[str, Any]]) -> None:
    tmp_path = DATA_FILE.with_suffix(f"{DATA_FILE.suffix}.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, DATA_FILE)


def has_any_role(member: Any, role_ids: set[int] | frozenset[int]) -> bool:
    roles = getattr(member, "roles", None)
    if not roles:
        return False
    return any(getattr(role, "id", None) in role_ids for role in roles)


def is_staff(member: Any) -> bool:
    return has_any_role(member, {STAFF_ROLE_ID})


def is_blocked_from_voting(member: Any) -> bool:
    return has_any_role(member, NO_VOTE_ROLE_IDS)


async def resolve_user(interaction: discord.Interaction, user_id: int) -> discord.abc.User:
    if interaction.guild is not None:
        member = interaction.guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await interaction.guild.fetch_member(user_id)
        except discord.NotFound:
            pass
    return await interaction.client.fetch_user(user_id)


def schedule_ephemeral_delete(interaction: discord.Interaction, delay_seconds: int) -> None:
    async def _runner() -> None:
        await asyncio.sleep(delay_seconds)
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass

    task = asyncio.create_task(_runner())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# ==========================================
# Embed & UI Builders
# ==========================================
def format_rating_summary(votes: dict[str, Any]) -> str:
    count = len(votes)
    if count == 0:
        return "ยังไม่มีรีวิว"

    avg = sum(int(v["rating"]) for v in votes.values()) / count
    filled = max(0, min(5, round(avg)))
    bar = (STAR_FULL * filled) + (STAR_EMPTY * (5 - filled))
    return f"{bar}\n**{avg:.1f}** / 5  ·  {count} รีวิว"


def build_board_embed(user: discord.abc.User, board: dict[str, Any], votes: dict[str, Any]) -> discord.Embed:
    display_name = getattr(user, "display_name", None) or getattr(user, "name", "Staff")
    avatar = getattr(user, "display_avatar", None)

    embed = discord.Embed(
        title=f"📝 Review Card · {display_name}",
        description=f"*“{board['motto']}”*",
        color=board["color"],
    )
    embed.add_field(name="คะแนน", value=format_rating_summary(votes), inline=False)
    if avatar is not None:
        embed.set_thumbnail(url=avatar.url)
    embed.set_footer(text="กดดาวเพื่อรีวิว • 1 บัญชีรีวิวได้ 1 ครั้ง/คน • กด 📖 เพื่อดูรีวิวทั้งหมด")
    return embed


def build_review_card(name: str, feedback: str, rating: int, color: int) -> discord.Embed:
    safe_rating = max(1, min(5, int(rating)))
    embed = discord.Embed(title="ꕤ Review Card 📝", color=color)
    embed.add_field(name="Name", value=name, inline=False)
    embed.add_field(name=CARD_LABEL, value=feedback, inline=False)
    embed.add_field(name="Rating", value=STAR_FULL * safe_rating, inline=False)
    return embed


BOARD_NOT_FOUND_MSG = "ยังไม่พบบอร์ดของทีมงานคนนี้ ให้ทีมงานพิมพ์ /reviewboard ก่อน"


# ==========================================
# Components (Dynamic Items, Modal, Pager)
# ==========================================
class RateButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"rate:(?P<staff>[0-9]+):(?P<rating>[1-5])",
):
    def __init__(self, staff_id: int, rating: int) -> None:
        super().__init__(
            discord.ui.Button(
                label=str(rating),
                emoji=BUTTON_EMOJI,
                style=discord.ButtonStyle.primary,
                custom_id=f"rate:{staff_id}:{rating}",
            )
        )
        self.staff_id = staff_id
        self.rating = rating

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: Any,
    ) -> "RateButton":
        return cls(int(match["staff"]), int(match["rating"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        data = load_data()
        staff_key = str(self.staff_id)
        voter_key = str(interaction.user.id)

        if staff_key not in data["sb"]:
            await interaction.response.send_message(BOARD_NOT_FOUND_MSG, ephemeral=True)
            return

        if is_blocked_from_voting(interaction.user) or interaction.user.id == self.staff_id:
            await interaction.response.send_message(
                "ทีมงาน/แอดมินไม่สามารถโหวตให้กันเองได้นะ",
                ephemeral=True,
            )
            return

        if voter_key in data["sr"].get(staff_key, {}):
            await interaction.response.send_message(
                "คุณรีวิวทีมงานคนนี้ไปแล้ว (1 บัญชีโหวตได้ 1 ครั้งต่อทีมงาน 1 คน)",
                ephemeral=True,
            )
            return

        await interaction.response.send_modal(
            FeedbackModal(self.staff_id, self.rating, interaction.message)
        )


class ReviewPager(discord.ui.View):
    PER_PAGE = 4

    def __init__(self, user: discord.abc.User, board: dict[str, Any], votes: dict[str, Any]) -> None:
        super().__init__(timeout=300)
        self.user = user
        self.board = board
        self.votes = votes
        self.entries = list(votes.items())[::-1]
        self.page = 0
        self.total_pages = max(1, (len(self.entries) + self.PER_PAGE - 1) // self.PER_PAGE)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        self.prev_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.total_pages - 1

    def build_embeds(self) -> list[discord.Embed]:
        display_name = getattr(self.user, "display_name", None) or getattr(self.user, "name", "Staff")
        summary_line = format_rating_summary(self.votes).replace("\n", "  ")

        header = discord.Embed(
            title=f"📖 รีวิวของ {display_name}",
            description=summary_line,
            color=self.board["color"],
        )
        header.set_footer(text=f"หน้า {self.page + 1}/{self.total_pages}")

        embeds = [header]
        start = self.page * self.PER_PAGE
        for uid, vote in self.entries[start : start + self.PER_PAGE]:
            reviewer_name = vote.get("name") or f"<@{uid}>"
            feedback_text = vote.get("feedback") or "-"
            embeds.append(
                build_review_card(
                    reviewer_name,
                    feedback_text,
                    int(vote["rating"]),
                    self.board["color"],
                )
            )
        return embeds

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = max(0, self.page - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embeds=self.build_embeds(), view=self)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        self.page = min(self.total_pages - 1, self.page + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embeds=self.build_embeds(), view=self)


class ViewReviewsButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"reviews:(?P<staff>[0-9]+)",
):
    def __init__(self, staff_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="ดูรีวิวทั้งหมด",
                emoji="📖",
                style=discord.ButtonStyle.secondary,
                custom_id=f"reviews:{staff_id}",
            )
        )
        self.staff_id = staff_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: Any,
    ) -> "ViewReviewsButton":
        return cls(int(match["staff"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        data = load_data()
        staff_key = str(self.staff_id)
        board = data["sb"].get(staff_key)
        if not board:
            await interaction.response.send_message(BOARD_NOT_FOUND_MSG, ephemeral=True)
            return

        votes = data["sr"].get(staff_key, {})
        staff_user = await resolve_user(interaction, self.staff_id)
        pager = ReviewPager(staff_user, board, votes)

        await interaction.response.send_message(
            embeds=pager.build_embeds(),
            view=pager if pager.total_pages > 1 else discord.utils.MISSING,
            ephemeral=True,
        )
        schedule_ephemeral_delete(interaction, HIDE_AFTER_LIST)


def build_board_view(staff_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for rating in range(1, 6):
        view.add_item(RateButton(staff_id, rating))
    view.add_item(ViewReviewsButton(staff_id))
    return view


class FeedbackModal(discord.ui.Modal, title="รีวิวทีมงาน"):
    feedback = discord.ui.TextInput(
        label=MODAL_LABEL,
        style=discord.TextStyle.paragraph,
        required=False,
        max_length=300,
        placeholder="เขียนถึงทีมงานคนนี้ (ไม่ใส่ก็ได้)",
    )

    def __init__(self, staff_id: int, rating: int, source_message: discord.Message | None) -> None:
        super().__init__()
        self.staff_id = staff_id
        self.rating = rating
        self.source_message = source_message

    async def on_submit(self, interaction: discord.Interaction) -> None:
        data = load_data()
        staff_key = str(self.staff_id)
        voter_key = str(interaction.user.id)

        board = data["sb"].get(staff_key)
        if not board:
            await interaction.response.send_message(BOARD_NOT_FOUND_MSG, ephemeral=True)
            return

        if is_blocked_from_voting(interaction.user) or interaction.user.id == self.staff_id:
            await interaction.response.send_message(
                "ทีมงาน/แอดมินไม่สามารถโหวตให้กันเองได้นะ",
                ephemeral=True,
            )
            return

        votes = data["sr"].setdefault(staff_key, {})
        if voter_key in votes:
            await interaction.response.send_message(
                "คุณรีวิวทีมงานคนนี้ไปแล้ว (1 บัญชีโหวตได้ 1 ครั้งต่อทีมงาน 1 คน)",
                ephemeral=True,
            )
            return

        feedback_text = str(self.feedback.value).strip() or "-"
        reviewer_display = getattr(interaction.user, "display_name", None) or interaction.user.name

        votes[voter_key] = {
            "rating": self.rating,
            "feedback": feedback_text,
            "name": reviewer_display,
        }
        save_data(data)

        card = build_review_card(reviewer_display, feedback_text, self.rating, board["color"])
        card.set_footer(text="ขอบคุณที่รีวิวนะ!")
        await interaction.response.send_message(embed=card, ephemeral=True)
        schedule_ephemeral_delete(interaction, HIDE_AFTER_CARD)

        if self.source_message is not None:
            staff_user = await resolve_user(interaction, self.staff_id)
            try:
                await self.source_message.edit(
                    embed=build_board_embed(staff_user, board, votes),
                    view=build_board_view(self.staff_id),
                )
            except discord.HTTPException:
                logger.warning("Failed to update board message %s", self.source_message.id)


# ==========================================
# Bot Client & Slash Commands
# ==========================================
class StaffReviewBot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        self.add_dynamic_items(RateButton, ViewReviewsButton)
        await self.tree.sync()

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (ID: %s)", self.user, getattr(self.user, "id", None))


bot = StaffReviewBot()


@bot.tree.command(
    name="reviewboard",
    description="Post or refresh your staff review board (one board per account).",
)
@app_commands.describe(motto="Motto displayed on the review board.")
async def reviewboard(interaction: discord.Interaction, motto: str) -> None:
    if not is_staff(interaction.user):
        await interaction.response.send_message(
            "เฉพาะทีมงานเท่านั้นนะ",
            ephemeral=True,
        )
        return

    if interaction.channel is None or not isinstance(interaction.channel, discord.abc.Messageable):
        await interaction.response.send_message(
            "Cannot post review board in this channel.",
            ephemeral=True,
        )
        return

    data = load_data()
    staff_key = str(interaction.user.id)
    board = data["sb"].get(staff_key)

    if board is not None:
        board["motto"] = motto
    else:
        board = {
            "motto": motto,
            "color": random.choice(COLORS),
        }
        data["sb"][staff_key] = board

    save_data(data)
    votes = data["sr"].get(staff_key, {})

    await interaction.response.send_message(
        "✅ โพสต์หรืออัปเดตบอร์ดรีวิวเรียบร้อยแล้ว",
        ephemeral=True,
    )
    await interaction.channel.send(
        embed=build_board_embed(interaction.user, board, votes),
        view=build_board_view(interaction.user.id),
    )


def main() -> None:
    if not TOKEN:
        raise RuntimeError("Missing TOKEN environment variable.")
    bot.run(TOKEN)


if __name__ == "__main__":
    main()
