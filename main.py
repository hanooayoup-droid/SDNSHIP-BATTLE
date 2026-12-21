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


class SiteLinkView(discord.ui.View):
    def __init__(self, url: str) -> None:
        super().__init__(timeout=None)
        self.add_item(
            discord.ui.Button(
                emoji="🌐",
                style=discord.ButtonStyle.link,
                url=url,
            )
        )


bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)


async def send_site_message(channel: discord.abc.Messageable, site_num: int) -> None:
    banner = find_asset(
        ["website_banner.jpg", "1000263108.jpg"],
        ["website_banner", "website", "banner", "header"],
    )
    second_img = find_asset(
        ["second_website.jpg", "website_banner.jpg"],
        ["second", "site2", "promo", "web2"],
    )

    if site_num == 2:
        text = "موقع sudanship"
        url = SITE_2_URL
        chosen_img = second_img or banner
    else:
        text = "موقع sudanship للالعاب"
        url = SITE_1_URL
        chosen_img = banner

    file = discord.File(chosen_img, filename="banner.jpg") if chosen_img else None
    if file:
        await channel.send(content=text, file=file, view=SiteLinkView(url))
    else:
        await channel.send(content=text, view=SiteLinkView(url))


@bot.event
async def on_ready() -> None:
    print(f"[SUDANSHIP] Ready as {bot.user}")


@bot.command(name="موقع")
async def site_cmd(ctx: commands.Context, number: Optional[int] = 1) -> None:
    if number not in (1, 2):
        await ctx.send("استخدم `+موقع 1` أو `+موقع 2`.")
        return
    await send_site_message(ctx.channel, number)


@bot.command(name="موقع1")
async def site1_alias_cmd(ctx: commands.Context) -> None:
    await send_site_message(ctx.channel, 1)


@bot.command(name="موقع2")
async def site2_alias_cmd(ctx: commands.Context) -> None:
    await send_site_message(ctx.channel, 2)


if __name__ == "__main__":
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise RuntimeError("DISCORD_TOKEN environment variable is missing.")
    bot.run(token)
