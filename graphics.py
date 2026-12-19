import io
import os
import time
from typing import Dict, List, Optional, Tuple

import discord
from PIL import Image, ImageDraw, ImageFont

from main import bot

ASSET_BASES = [
    "battle_panel",
    "battle_match",
    "battle_duo",
    "battle_winner",
    "battle_duo_winner",
    "leaderboard_panel",
    "shop_panel",
]


def discover_assets() -> Dict[str, str]:
    resolved: Dict[str, str] = {}
    search_dirs = [".", "assets", "/assets"]
    exts = [".png", ".jpg", ".jpeg", ".webp", ".png.jpg", ".jpg.jpg"]

    all_files: List[str] = []
    for folder in search_dirs:
        if os.path.isdir(folder):
            for root, _, files in os.walk(folder):
                for f in files:
                    all_files.append(os.path.join(root, f))

    for base in ASSET_BASES:
        found = None
        for folder in ["assets", "."]:
            for ext in exts:
                candidate = os.path.join(folder, f"{base}{ext}")
                if os.path.isfile(candidate):
                    found = candidate
                    break
            if found:
                break
        if not found:
            for path in all_files:
                if os.path.basename(path).lower().startswith(base.lower()):
                    found = path
                    break
        if found:
            resolved[base] = found
    return resolved


ASSET_CACHE: Dict[str, str] = discover_assets()


def load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def open_template(key: str, fallback_size: Tuple[int, int] = (1024, 1024)) -> Image.Image:
    path = ASSET_CACHE.get(key) or discover_assets().get(key)
    if path and os.path.isfile(path):
        try:
            return Image.open(path).convert("RGBA")
        except Exception:
            pass
    return Image.new("RGBA", fallback_size, (26, 12, 10, 255))


def make_circle_avatar(img_bytes: bytes, size: int) -> Image.Image:
    avatar = Image.open(io.BytesIO(img_bytes)).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
    mask = Image.new("L", (size, size), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((0, 0, size, size), fill=255)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(avatar, (0, 0), mask)
    return out


async def resolve_member(guild: discord.Guild, user_id: int) -> Optional[discord.abc.User]:
    member = guild.get_member(user_id)
    if member:
        return member
    try:
        return await guild.fetch_member(user_id)
    except Exception:
        pass
    try:
        return await bot.fetch_user(user_id)
    except Exception:
        return None


async def fetch_avatar_bytes(user: Optional[discord.abc.User]) -> Optional[bytes]:
    if not user:
        return None
    try:
        return await user.display_avatar.replace(size=256, format="png").read()
    except Exception:
        return None


def draw_centered_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    center_x: int,
    top_y: int,
    font: ImageFont.ImageFont,
    fill=(255, 240, 200, 255),
    stroke=(20, 8, 5, 255),
) -> None:
    bbox = draw.textbbox((0, 0), text, font=font)
    w = bbox[2] - bbox[0]
    draw.text((int(center_x - w / 2), top_y), text, font=font, fill=fill, stroke_width=3, stroke_fill=stroke)


def image_to_discord_file(img: Image.Image, filename: str) -> discord.File:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=92)
    buf.seek(0)
    return discord.File(buf, filename=filename)


async def render_battle_card(guild: discord.Guild, battle: dict) -> discord.File:
    is_duo = battle["mode"] == "duo"
    img = open_template("battle_duo" if is_duo else "battle_match", (1024, 1024))
    w, h = img.size
    draw = ImageDraw.Draw(img)

    font_name = load_font(max(22, int(w * 0.032)), bold=True)
    font_score = load_font(max(34, int(w * 0.055)), bold=True)

    team_a = battle["team_a"]
    team_b = battle["team_b"]
    slots = (
        [
            (team_a[0], int(w * 0.23), int(h * 0.45), int(w * 0.17)),
            (team_b[0], int(w * 0.77), int(h * 0.45), int(w * 0.17)),
        ]
        if not is_duo
        else [
            (team_a[0], int(w * 0.13), int(h * 0.46), int(w * 0.12)),
            (team_a[1] if len(team_a) > 1 else team_a[0], int(w * 0.30), int(h * 0.46), int(w * 0.12)),
            (team_b[0], int(w * 0.70), int(h * 0.46), int(w * 0.12)),
            (team_b[1] if len(team_b) > 1 else team_b[0], int(w * 0.87), int(h * 0.46), int(w * 0.12)),
        ]
    )

    for uid, cx, cy, diam in slots:
        user = await resolve_member(guild, uid)
        raw = await fetch_avatar_bytes(user)
        if raw:
            circle = make_circle_avatar(raw, diam)
            img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
        name = (user.display_name if user else str(uid))[:14]
        draw_centered_text(draw, name, cx, cy + diam // 2 + 12, font_name)

    remaining = max(0, int(battle["ends_at"] - time.time()))
    mins, secs = divmod(remaining, 60)
    draw_centered_text(
        draw,
        f"{battle['score_a']:,}  |  {mins:02d}:{secs:02d}  |  {battle['score_b']:,}",
        w // 2,
        int(h * 0.79),
        font_score,
    )
    return image_to_discord_file(img, "battle_live.jpg")


async def render_result_card(guild: discord.Guild, battle: dict, outcome: str, support_value: int) -> discord.File:
    is_duo = battle["mode"] == "duo"
    img = open_template("battle_duo_winner" if is_duo else "battle_winner", (900, 1600))
    w, h = img.size
    draw = ImageDraw.Draw(img)

    font_name = load_font(max(30, int(w * 0.042)), bold=True)
    font_total = load_font(max(46, int(w * 0.062)), bold=True)

    if outcome == "DRAW":
        draw_centered_text(draw, "تعادل", w // 2, int(h * 0.28), font_total)
        participants = (battle["team_a"] + battle["team_b"])[:2] if not is_duo else (battle["team_a"] + battle["team_b"])[:2]
        coords = [(int(w * 0.36), int(h * 0.41)), (int(w * 0.64), int(h * 0.41))]
        diam = int(w * 0.21)
        for idx, (cx, cy) in enumerate(coords):
            uid = participants[idx] if idx < len(participants) else participants[0]
            user = await resolve_member(guild, uid)
            raw = await fetch_avatar_bytes(user)
            if raw:
                circle = make_circle_avatar(raw, diam)
                img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
            name = (user.display_name if user else str(uid))[:14]
            draw_centered_text(draw, name, cx, int(h * 0.58), font_name)
    else:
        winners = battle["team_a"] if outcome == "A" else battle["team_b"]
        if not is_duo:
            uid = winners[0]
            user = await resolve_member(guild, uid)
            raw = await fetch_avatar_bytes(user)
            diam = int(w * 0.25)
            cx, cy = w // 2, int(h * 0.41)
            if raw:
                circle = make_circle_avatar(raw, diam)
                img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
            name = (user.display_name if user else str(uid))[:18]
            draw_centered_text(draw, name, cx, int(h * 0.56), font_name)
        else:
            coords = [(int(w * 0.36), int(h * 0.41)), (int(w * 0.64), int(h * 0.41))]
            diam = int(w * 0.21)
            for idx, (cx, cy) in enumerate(coords):
                uid = winners[idx] if idx < len(winners) else winners[0]
                user = await resolve_member(guild, uid)
                raw = await fetch_avatar_bytes(user)
                if raw:
                    circle = make_circle_avatar(raw, diam)
                    img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
                name = (user.display_name if user else str(uid))[:14]
                draw_centered_text(draw, name, cx, int(h * 0.58), font_name)

    draw_centered_text(draw, f"{support_value:,}", w // 2, int(h * 0.75), font_total)
    return image_to_discord_file(img, "battle_result.jpg")


async def render_leaderboard_card(guild: discord.Guild) -> discord.File:
    assert bot.db is not None
    img = open_template("leaderboard_panel", (900, 1800))
    w, h = img.size
    draw = ImageDraw.Draw(img)

    async with bot.db.acquire() as conn:
        top_wins = await conn.fetchrow("SELECT user_id, wins FROM users ORDER BY wins DESC LIMIT 1")
        top_recv = await conn.fetchrow("SELECT user_id, gifts_received FROM users ORDER BY gifts_received DESC LIMIT 1")
        top_sent = await conn.fetchrow("SELECT user_id, gifts_sent FROM users ORDER BY gifts_sent DESC LIMIT 1")
        top_rew = await conn.fetchrow("SELECT user_id, total_rewards FROM users ORDER BY total_rewards DESC LIMIT 1")
        top_week = await conn.fetchrow("SELECT user_id, weekly_score FROM users ORDER BY weekly_score DESC LIMIT 1")
        top_act = await conn.fetchrow("SELECT user_id, battles_played FROM users ORDER BY battles_played DESC LIMIT 1")

    rows_data = [
        (top_wins["user_id"] if top_wins else None, f"{top_wins['wins'] if top_wins else 0} فوز"),
        (top_recv["user_id"] if top_recv else None, f"{top_recv['gifts_received'] if top_recv else 0} هدية"),
        (top_sent["user_id"] if top_sent else None, f"{top_sent['gifts_sent'] if top_sent else 0} إرسال"),
        (top_rew["user_id"] if top_rew else None, f"{top_rew['total_rewards'] if top_rew else 0} عملة"),
        (top_week["user_id"] if top_week else None, f"{top_week['weekly_score'] if top_week else 0} أسبوعي"),
        (top_act["user_id"] if top_act else None, f"{top_act['battles_played'] if top_act else 0} مواجهة"),
    ]

    font_val = load_font(max(24, int(w * 0.032)), bold=True)
    diam = int(w * 0.11)
    cx = int(w * 0.84)
    start_y = int(h * 0.365)
    step_y = int(h * 0.105)

    for idx, (uid, label) in enumerate(rows_data):
        cy = start_y + idx * step_y
        if uid:
            user = await resolve_member(guild, uid)
            raw = await fetch_avatar_bytes(user)
            if raw:
                circle = make_circle_avatar(raw, diam)
                img.paste(circle, (cx - diam // 2, cy - diam // 2), circle)
            name = (user.display_name if user else str(uid))[:12]
            draw.text((int(w * 0.50), cy - 16), f"{name} • {label}", font=font_val, fill=(255, 240, 200, 255))

    return image_to_discord_file(img, "leaderboard.jpg")
