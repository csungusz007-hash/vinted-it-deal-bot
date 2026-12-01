# -*- coding: utf-8 -*-
"""
Vinted IT-figyelő – Discord-bot (Linux szerverre, 0-24 futáshoz).

Ugyanazt a figyelő motort használja, mint a Windows-os app (app.py + vinted_bot.py),
csak ablak helyett a Discordon jelez: az akciók a #akciok csatornába mennek, és
slash-parancsokkal lehet kezelni (/akciok, /celar, /kereses_..., /start, /stop, /allapot).

Futtatás:  DISCORD_TOKEN=... python discord_bot.py
Az adatok (beállítások, akciók, állapot) a VF_DATA mappába kerülnek (alapból a program melletti data mappa),
így a program frissítése (git pull) nem írja felül őket.
"""
import asyncio
import copy
import json
import os
import sys
import time

import discord
from discord import app_commands

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.abspath(os.path.expanduser(os.environ.get("VF_DATA", os.path.join(HERE, "data"))))
CHANNEL_NAME = os.environ.get("DISCORD_CHANNEL", "akciok")
os.makedirs(DATA, exist_ok=True)
sys.path.insert(0, HERE)

import vinted_bot as core  # noqa: E402

# Az adatfájlok a programtól külön mappába kerülnek (az app importálása ELŐTT kell átállítani).
core.BASE = DATA
core.CONFIG_PATH = os.path.join(DATA, "config.json")
core.STATE_PATH = os.path.join(DATA, "state.json")
core.LOG_PATH = os.path.join(DATA, "talalatok.csv")


def prepare_config():
    """Első indításkor átmásolja a beépített beállítást; frissítés után az új akció-csomagokat
    hozzáadja a sajátokhoz (amit egyszer kitöröltél, azt nem rakja vissza)."""
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        bundled = json.load(f)
    if os.path.exists(core.CONFIG_PATH):
        with open(core.CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = copy.deepcopy(bundled)
    known = set(cfg.get("known_presets") or [])
    have = {s.get("name") for s in cfg.setdefault("searches", [])}
    for s in bundled.get("searches", []):
        if s["name"] not in have and s["name"] not in known:
            cfg["searches"].append(s)
    cfg["known_presets"] = [s["name"] for s in bundled.get("searches", [])]
    cfg["discord_webhook"] = "bot"  # az app ilyenkor a lenti discord_post-ot hívja
    tmp = core.CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, core.CONFIG_PATH)


prepare_config()
import app  # noqa: E402  (a fenti útvonalakkal tölti be az adatokat)

engine = app.Engine()
intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)
state = {"channel": None, "loop": None, "started": False, "alerts": {}}


# ---------------------------------------------------------------- akciók a csatornába
def to_embed(rec):
    return discord.Embed.from_dict(app.discord_payload(rec)["embeds"][0])


def post_from_engine(_url, rec):
    """A figyelő szálaiból hívódik minden új legjobb akciónál."""
    ch, loop = state["channel"], state["loop"]
    if ch and loop:
        asyncio.run_coroutine_threadsafe(ch.send(embed=to_embed(rec)), loop)


app.discord_post = post_from_engine


def find_channel():
    for g in client.guilds:
        for ch in g.text_channels:
            if ch.name == CHANNEL_NAME and ch.permissions_for(g.me).send_messages:
                return ch
    for g in client.guilds:  # nincs #akciok: az első csatorna, ahova írhat
        for ch in g.text_channels:
            if ch.permissions_for(g.me).send_messages:
                return ch
    return None


async def watchdog():
    """Szól a csatornában, ha egy ország tartósan hibás (pl. a Vinted letiltja a szervert)."""
    while True:
        await asyncio.sleep(60)
        ch = state["channel"]
        if not ch:
            continue
        snap = engine.snapshot(engine.seq)
        for c, st in snap["status"].items():
            bad = st.get("state") == "error"
            last = state["alerts"].get(c)
            if bad and (not last or time.time() - last > 3600):
                state["alerts"][c] = time.time()
                await ch.send(f"⚠️ **{c.upper()}**: {st.get('msg') or 'hiba a lekérésnél'}")
            elif not bad and last:
                state["alerts"].pop(c, None)
                await ch.send(f"✅ **{c.upper()}** újra rendben.")


# ---------------------------------------------------------------- segédek
def searches():
    with engine.lock:
        return list(engine.cfg.get("searches", []))


def edit_config(fn):
    with engine.lock:
        cfg = copy.deepcopy(engine.cfg)
    result = fn(cfg)
    engine.save_config(cfg)
    return result


def ft(n):
    return f"{core.fmt_num(n)} Ft" if n is not None else "–"


async def search_autocomplete(_inter, current):
    cur = (current or "").lower()
    return [app_commands.Choice(name=s["name"][:100], value=s["name"][:100])
            for s in searches() if cur in s["name"].lower()][:25]


def find_search(cfg, name):
    return next((s for s in cfg.get("searches", []) if s["name"][:100] == name), None)


# ---------------------------------------------------------------- parancsok
@tree.command(name="akciok", description="A legfrissebb akciók (alapból 5)")
@app_commands.describe(kereses="Csak ennek a keresésnek az akciói", db="Hány akciót mutasson (1–10)")
@app_commands.autocomplete(kereses=search_autocomplete)
async def akciok(inter: discord.Interaction, kereses: str = None, db: app_commands.Range[int, 1, 10] = 5):
    with engine.lock:
        deals = [d for d in engine.deals if not kereses or d["search"][:100] == kereses]
    deals = sorted(deals, key=lambda d: d.get("found", 0), reverse=True)[:db]
    if not deals:
        await inter.response.send_message("Még nincs akció" + (f" ennél: **{kereses}**" if kereses else "") + ".")
        return
    await inter.response.send_message(embeds=[to_embed(d) for d in deals])


@tree.command(name="allapot", description="Fut-e a figyelés, és hogy állnak az országok")
async def allapot(inter: discord.Interaction):
    snap = engine.snapshot(engine.seq)
    names = {"ok": "rendben", "starting": "kapcsolódik", "wait": "várakozik", "error": "hiba", "stopped": "leállítva"}
    lines = [f"**Figyelés:** {'fut' if snap['running'] else 'leállítva'}",
             f"**Akciók:** {len(engine.deals)} · **Lefutott keresések:** {core.fmt_num(snap['stats'].get('checked', 0))}"]
    for c, st in snap["status"].items():
        msg = f" – {st['msg']}" if st.get("msg") else ""
        lines.append(f"**{c.upper()}:** {names.get(st.get('state'), st.get('state'))}{msg}")
    r = snap.get("rates", {})
    if r:
        lines.append("**Árfolyam:** " + ", ".join(f"1 {k} = {v} Ft" for k, v in r.items()))
    await inter.response.send_message("\n".join(lines))


@tree.command(name="keresesek", description="A keresések listája célárakkal")
async def keresesek(inter: discord.Interaction):
    rows = [f"{'✅' if s.get('enabled', True) else '⏸️'} **{s['name']}** – célár: {ft(s.get('target_price_huf'))}"
            for s in searches()]
    text = "\n".join(rows) or "Nincs keresés."
    embeds = [discord.Embed(title="Keresések", description=text[i:i + 4000]) for i in range(0, len(text), 4000)][:10]
    await inter.response.send_message(embeds=embeds)


@tree.command(name="celar", description="Egy keresés célárának átírása")
@app_commands.describe(kereses="Melyik keresés", ar="Új célár forintban (díjjal együtt)")
@app_commands.autocomplete(kereses=search_autocomplete)
@app_commands.default_permissions(manage_guild=True)
async def celar(inter: discord.Interaction, kereses: str, ar: app_commands.Range[int, 500, 5_000_000]):
    def do(cfg):
        s = find_search(cfg, kereses)
        if s:
            s["target_price_huf"] = ar
        return s is not None
    ok = edit_config(do)
    await inter.response.send_message(f"**{kereses}** célára mostantól **{ft(ar)}**." if ok else "Nincs ilyen keresés.")


@tree.command(name="kereses_uj", description="Új keresés hozzáadása célárral")
@app_commands.describe(nev="A keresés neve, pl. „Steam Deck 90 000 Ft alatt”",
                       szavak="Keresőszavak vesszővel, pl. „steam deck, steamdeck”",
                       celar="Célár forintban (díjjal együtt)",
                       min_ar="Ennél olcsóbb hirdetést figyelmen kívül hagy (tokok, dobozok kiszűrésére)",
                       allapot="Legalább milyen állapotú legyen")
@app_commands.choices(allapot=[app_commands.Choice(name="Bármilyen", value=0),
                               app_commands.Choice(name="Jó vagy jobb", value=3),
                               app_commands.Choice(name="Nagyon jó vagy jobb", value=4),
                               app_commands.Choice(name="Csak új", value=5)])
@app_commands.default_permissions(manage_guild=True)
async def kereses_uj(inter: discord.Interaction, nev: str, szavak: str,
                     celar: app_commands.Range[int, 500, 5_000_000],
                     min_ar: app_commands.Range[int, 0, 5_000_000] = 0, allapot: int = 3):
    words = [w.strip() for w in szavak.split(",") if w.strip()]
    if not words:
        await inter.response.send_message("Adj meg legalább egy keresőszót.")
        return

    def do(cfg):
        if find_search(cfg, nev[:100]):
            return False
        cfg.setdefault("searches", []).append({
            "name": nev[:100], "enabled": True, "queries": {"all": words},
            "target_price_huf": celar, "min_price_huf": min_ar, "min_condition": allapot})
        return True
    ok = edit_config(do)
    await inter.response.send_message(
        f"Felvettem: **{nev[:100]}** ({', '.join(words)}), célár **{ft(celar)}**. A következő körtől figyeli."
        if ok else "Már van ilyen nevű keresés.")


@tree.command(name="kereses_torol", description="Egy keresés törlése")
@app_commands.autocomplete(kereses=search_autocomplete)
@app_commands.default_permissions(manage_guild=True)
async def kereses_torol(inter: discord.Interaction, kereses: str):
    def do(cfg):
        before = len(cfg.get("searches", []))
        cfg["searches"] = [s for s in cfg.get("searches", []) if s["name"][:100] != kereses]
        return len(cfg["searches"]) < before
    ok = edit_config(do)
    await inter.response.send_message(f"Töröltem: **{kereses}**." if ok else "Nincs ilyen keresés.")


@tree.command(name="kereses_szunet", description="Egy keresés szüneteltetése vagy folytatása")
@app_commands.autocomplete(kereses=search_autocomplete)
@app_commands.default_permissions(manage_guild=True)
async def kereses_szunet(inter: discord.Interaction, kereses: str):
    def do(cfg):
        s = find_search(cfg, kereses)
        if not s:
            return None
        s["enabled"] = not s.get("enabled", True)
        return s["enabled"]
    on = edit_config(do)
    await inter.response.send_message("Nincs ilyen keresés." if on is None else
                                      f"**{kereses}**: {'újra figyeli' if on else 'szünetel'}.")


@tree.command(name="start", description="Figyelés indítása")
@app_commands.default_permissions(manage_guild=True)
async def start(inter: discord.Interaction):
    engine.start()
    await inter.response.send_message("A figyelés fut.")


@tree.command(name="stop", description="Figyelés leállítása")
@app_commands.default_permissions(manage_guild=True)
async def stop(inter: discord.Interaction):
    engine.stop()
    await inter.response.send_message("A figyelés leállt. Újraindítás: /start")


# ---------------------------------------------------------------- indulás
@client.event
async def on_ready():
    state["loop"] = asyncio.get_running_loop()
    state["channel"] = find_channel()
    for g in client.guilds:  # szerverenkénti szinkron: a parancsok azonnal megjelennek
        tree.copy_global_to(guild=g)
        await tree.sync(guild=g)
    if not state["started"]:
        state["started"] = True
        engine.start()
        asyncio.create_task(watchdog())
        if state["channel"]:
            await state["channel"].send(
                f"🟢 A figyelő elindult: {len(searches())} keresés, HU · PL · RO. Parancsok: /akciok, /allapot, "
                "/keresesek, /celar, /kereses_uj, /kereses_torol, /kereses_szunet, /start, /stop")
    print(f"Bejelentkezve: {client.user} · csatorna: {state['channel']}", flush=True)


@client.event
async def on_guild_join(guild):
    tree.copy_global_to(guild=guild)
    await tree.sync(guild=guild)
    if not state["channel"]:
        state["channel"] = find_channel()


def main():
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        sys.exit("Hiányzik a DISCORD_TOKEN környezeti változó.")
    try:
        client.run(token)
    finally:
        engine.stop()
        engine.state.save()


if __name__ == "__main__":
    main()
