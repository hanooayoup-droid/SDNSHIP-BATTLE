import os
from typing import Optional

import discord
from discord.ext import commands

PREFIX = "+"

SITE_1_URL = "https://sudansh1p.vercel.app/"
SITE_2_URL = "https://sudanship-production.up.railway.app/"

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True


def find_asset(preferred_names: list[str], keywords: list[str]) -> Optional[str]:
    folders = ["assets", "."]
    exts = (".png", ".jpg", ".jpeg", ".webp")

    for folder in folders:
        if not os.path.isdir(folder):
            continue
        for name in preferred_names:
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate):
                return candidate

    for folder in folders:
        if not os.path.isdir(folder):
            continue
        for fname in sorted(os.listdir(folder)):
            low = fname.lower()
            if low.endswith(exts) and any(k in low for k in keywords):
                return os.path.join(folder, fname)
    return None


def build_activity_control_embed(user: discord.abc.User, site_url: str, mode_text: str = "جاهز للاختيار") -> discord.Embed:
    embed = discord.Embed(
        title="🎮 كنترول الأنشطة — SUDANSHIP",
        description=(
            f"**اللاعب:** {user.mention}\n"
            f"**الوضع الحالي:** {mode_text}\n"
            "اختار اللعبة أو ادخل الموقع وسجّل — بدون أي أزرار اتصال أو مكالمات."
        ),
        color=discord.Color.from_rgb(30, 31, 34),
    )
    embed.add_field(name="الموقع", value=site_url, inline=False)
    embed.set_footer(text="sudanship • Activity Control")
    return embed


class ActivityControlView(discord.ui.View):
    def __init__(self, site_url: str) -> None:
        super().__init__(timeout=300)
        self.site_url = site_url
        self.add_item(discord.ui.Button(label="دخول الموقع والتسجيل", style=discord.ButtonStyle.link, url=site_url))

    @discord.ui.button(label="Codenames", emoji="🕵️", style=discord.ButtonStyle.secondary)
    async def codenames_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = build_activity_control_embed(interaction.user, self.site_url, "غرفة Codenames جاهزة — شارك الرابط مع التيم.")
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="STG", emoji="⚡", style=discord.ButtonStyle.secondary)
    async def stg_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = build_activity_control_embed(interaction.user, self.site_url, "غرفة STG جاهزة — ادخل الموقع وسجّل للبدء.")
        await interaction.response.edit_message(embed=embed, view=self)

    @discord.ui.button(label="تسجيل دخول", emoji="📝", style=discord.ButtonStyle.primary)
    async def register_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        embed = build_activity_control_embed(
            interaction.user,
            self.site_url,
            f"تم تجهيز رابط التسجيل لـ {interaction.user.mention} — افتح زر الموقع للتسجيل.",
        )
        await interaction.response.edit_message(embed=embed, view=self)


class SitePanelView(discord.ui.View):
    def __init__(self, panel_key: str, site_url: str) -> None:
        super().__init__(timeout=None)
        self.panel_key = panel_key
        self.site_url = site_url

        btn = discord.ui.Button(
            emoji="🌐",
            style=discord.ButtonStyle.secondary,
            custom_id=f"sdn_activity_{panel_key}",
        )
        btn.callback = self.open_control
        self.add_item(btn)

    async def open_control(self, interaction: discord.Interaction) -> None:
        files = []
        control_img = find_asset(
            ["active_voice.jpg", "1000263111.jpg"],
            ["1000263111", "voice", "active", "control"],
        )
        embed = build_activity_control_embed(interaction.user, self.site_url)
        if control_img:
            files.append(discord.File(control_img, filename="activity_control.jpg"))
            embed.set_image(url="attachment://activity_control.jpg")
        await interaction.response.send_message(
            embed=embed,
            view=ActivityControlView(self.site_url),
            files=files,
            ephemeral=True,
        )


class SudanshipBot(commands.Bot):
    def __init__(self) -> None:
        super().__init__(command_prefix=PREFIX, intents=intents, help_command=None)

    async def setup_hook(self) -> None:
        self.add_view(SitePanelView("site1", SITE_1_URL))
        self.add_view(SitePanelView("site2", SITE_2_URL))


bot = SudanshipBot()


async def send_site_panel(channel: discord.abc.Messageable, site_num: int) -> None:
    banner = find_asset(
        ["website_banner.jpg", "1000263108.jpg"],
        ["website_banner", "website", "banner", "header"],
    )
    second_img = find_asset(
        ["second_website.jpg", "website_banner.jpg"],
        ["second", "site2", "promo", "web2"],
    )

    if site_num == 2:
        panel_key = "site2"
        title = "🌐 الموقع الثاني — SUDANSHIP"
        url = SITE_2_URL
        chosen_img = second_img or banner
    else:
        panel_key = "site1"
        title = "🌐 موقعنا للألعاب — SUDANSHIP"
        url = SITE_1_URL
        chosen_img = banner

    embed = discord.Embed(
        title=title,
        description=f"{url}\nدوس 🌐 لفتح كنترول الألعاب (Codenames / STG) والتسجيل.",
        color=discord.Color.from_rgb(92, 46, 24),
    )

    files = []
    if chosen_img:
        files.append(discord.File(chosen_img, filename="panel.jpg"))
        embed.set_image(url="attachment://panel.jpg")

    await channel.send(embed=embed, files=files, view=SitePanelView(panel_key, url))


@bot.event
async def on_ready() -> None:
    print(f"[SUDANSHIP] Ready as {bot.user}")


@bot.command(name="موقع")
@commands.has_permissions(administrator=True)
async def site_cmd(ctx: commands.Context, number: Optional[int] = 1) -> None:
    if number not in (1, 2):
        await ctx.send("استخدم `+موقع 1` أو `+موقع 2`.")
        return
    await send_site_panel(ctx.channel, number)


@bot.command(name="موقع1")
@commands.has_permissions(administrator=True)
async def site1_alias_cmd(ctx: commands.Context) -> None:
    await send_site_panel(ctx.channel, 1)


@bot.command(name="موقع2")
@commands.has_permissions(administrator=True)
async def site2_alias_cmd(ctx: commands.Context) -> None:
    await send_site_panel(ctx.channel, 2)


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN environment variable is missing.")
    bot.run(token)
