# -*- coding: utf-8 -*-
"""
Vinted IT-figyelő – Discord-bot.

Két módon fut:
  * a Windows-os appba beépítve (app.py indítja, ha a beállításokban van bot-token), vagy
  * önállóan Linux szerveren:  DISCORD_TOKEN=... python discord_bot.py

Az akciók magától, témánként mennek ki (#iphone, #videokartyak, #skullcandy-fulesek,
#nintendo-jatekok, a többi a #akciok-ba), és slash-parancsokkal lehet kezelni:
/akciok, /allapot, /keresesek, /celar, /kereses_uj, /kereses_torol, /kereses_szunet, /start, /stop
"""
import asyncio
import copy
import json
import os
import sys
import threading
import time

import discord
from discord import app_commands

HERE = os.path.dirname(os.path.abspath(__file__))
CHANNEL_NAME = os.environ.get("DISCORD_CHANNEL", "akciok")

STATUS = {"state": "off", "msg": "", "user": None}  # a felületnek: fut-e a bot

# Témánkénti csatornák: a keresés neve alapján dől el, hova megy az akció (a többi a #akciok-ba).
# Egy keresés saját csatornát is kaphat a config.json-ban: "discord_channel": "csatorna-neve".
TOPIC_CHANNELS = [
    ("iphone", ("iphone",), "iPhone-akciók (pl. iPhone 30 000 Ft alatt, legalább nagyon jó állapotban)"),
    ("videokartyak", ("videókártya", "videokartya", "rtx", "rx 6", "rx 7", "gtx", "radeon"),
     "Videókártya-akciók (pl. bármilyen videókártya 30 000 Ft alatt)"),
    ("skullcandy-fulesek", ("skullcandy",), "Skullcandy fülhallgatók 10 000 Ft alatt"),
    ("nintendo-jatekok", ("nintendo", "switch"), "Nintendo Switch játékok 5 000 Ft alatt"),
]


def topic_channel(search_name, search_cfg=None):
    """Melyik csatornába menjen egy keresés akciója (None = az alap #akciok)."""
    if search_cfg and search_cfg.get("discord_channel"):
        return str(search_cfg["discord_channel"]).strip().lstrip("#").lower()
    n = (search_name or "").lower()
    for name, words, _ in TOPIC_CHANNELS:
        if any(w in n for w in words):
            return name
    return None
_RUN = {"thread": None, "client": None, "loop": None}


def build(engine, app):
    """Elkészíti a Discord-klienst a parancsokkal; az akciókat a megadott motorból küldi."""
    core = app.core
    client = discord.Client(intents=discord.Intents.default())
    tree = app_commands.CommandTree(client)
    state = {"channel": None, "channels": {}, "loop": None, "watch": False, "alerts": {}}
    # az eredeti (webhookos) küldő megmarad tartaléknak, akkor is, ha a bot újraindul
    webhook_post = getattr(app, "_webhook_post", None) or app.discord_post
    app._webhook_post = webhook_post

    def to_embed(rec):
        return discord.Embed.from_dict(app.discord_payload(rec)["embeds"][0])

    def target_channel(rec):
        with engine.lock:
            scfg = next((x for x in engine.cfg.get("searches", []) if x.get("name") == rec.get("search")), None)
        name = topic_channel(rec.get("search"), scfg)
        return state["channels"].get(name) or state["channel"]

    # Mely akciók mentek már ki (hirdetés + ár), hogy újraindításkor se küldje kétszer.
    posted_path = os.path.join(os.path.dirname(getattr(app, "DEALS_PATH", "") or HERE), "discord_posted.json")
    posted_lock = threading.Lock()
    try:
        with open(posted_path, encoding="utf-8") as f:
            posted = list(json.load(f))
    except Exception:
        posted = []
    posted_set = set(posted)

    def deal_key(rec):
        return f"{rec.get('id')}@{rec.get('total_huf')}"

    def mark_posted(rec):
        """True, ha ez az akció még nem ment ki (és most megjelöli)."""
        k = deal_key(rec)
        with posted_lock:
            if k in posted_set:
                return False
            posted.append(k)
            posted_set.add(k)
            del posted[:-5000]
            try:
                tmp = posted_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(posted, f)
                os.replace(tmp, posted_path)
            except OSError:
                pass
            if len(posted_set) > 6000:
                posted_set.intersection_update(posted)
        return True

    def post(url, rec):
        """A figyelő szálaiból hívódik minden új akciónál: magától a témájához illő csatornába küldi."""
        ch, loop = target_channel(rec), state["loop"]
        if ch and loop and not client.is_closed():
            if mark_posted(rec):
                asyncio.run_coroutine_threadsafe(ch.send(embed=to_embed(rec)), loop)
        elif url and url != "bot":
            webhook_post(url, rec)

    async def backfill(per_channel=10):
        """Induláskor a már meglévő, még ki nem küldött akciókat is beküldi, csatornánként max. 10-et."""
        with engine.lock:
            deals = list(engine.deals)
        groups = {}
        for rec in deals:  # legújabb elöl
            if deal_key(rec) in posted_set:
                continue
            ch = target_channel(rec)
            if ch is None:
                continue
            groups.setdefault(ch.id, (ch, []))[1].append(rec)
        for ch, recs in groups.values():
            for rec in recs[per_channel:]:
                mark_posted(rec)  # a régebbieket nem árasztjuk rá a csatornára
            for rec in reversed(recs[:per_channel]):
                if mark_posted(rec):
                    try:
                        await ch.send(embed=to_embed(rec))
                    except discord.HTTPException:
                        pass

    app.discord_post = post

    def find_channel():
        for g in client.guilds:
            for ch in g.text_channels:
                if ch.name == CHANNEL_NAME and ch.permissions_for(g.me).send_messages:
                    return ch
        for g in client.guilds:
            for ch in g.text_channels:
                if ch.permissions_for(g.me).send_messages:
                    return ch
        return None

    async def setup_channels():
        """Megkeresi a témacsatornákat; ha hiányoznak és a botnak van joga, létrehozza őket."""
        found = {}
        for g in client.guilds:
            names = {ch.name: ch for ch in g.text_channels}
            category = state["channel"].category if state["channel"] and state["channel"].guild == g else None
            for name, _, topic in TOPIC_CHANNELS:
                ch = names.get(name)
                if ch is None and g.me.guild_permissions.manage_channels:
                    try:
                        ch = await g.create_text_channel(name, topic=topic, category=category)
                    except discord.HTTPException:
                        ch = None
                if ch is not None and ch.permissions_for(g.me).send_messages and name not in found:
                    found[name] = ch
        state["channels"] = found

    async def watchdog():
        """Szól a csatornában, ha egy ország tartósan hibás (pl. a Vinted letiltja a lekérést)."""
        while not client.is_closed():
            await asyncio.sleep(60)
            ch = state["channel"]
            if not ch:
                continue
            for c, st in engine.snapshot(engine.seq)["status"].items():
                bad = st.get("state") == "error"
                last = state["alerts"].get(c)
                if bad and (not last or time.time() - last > 3600):
                    state["alerts"][c] = time.time()
                    await ch.send(f"⚠️ **{c.upper()}**: {st.get('msg') or 'hiba a lekérésnél'}")
                elif not bad and last:
                    state["alerts"].pop(c, None)
                    await ch.send(f"✅ **{c.upper()}** újra rendben.")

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

    async def search_ac(_inter, current):
        cur = (current or "").lower()
        return [app_commands.Choice(name=s["name"][:100], value=s["name"][:100])
                for s in searches() if cur in s["name"].lower()][:25]

    def find_search(cfg, name):
        return next((s for s in cfg.get("searches", []) if s["name"][:100] == name), None)

    @tree.command(name="akciok", description="A legfrissebb akciók (alapból 5)")
    @app_commands.describe(kereses="Csak ennek a keresésnek az akciói", db="Hány akciót mutasson (1–10)")
    @app_commands.autocomplete(kereses=search_ac)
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
        embeds = [discord.Embed(title="Keresések", description=text[i:i + 4000])
                  for i in range(0, len(text), 4000)][:10]
        await inter.response.send_message(embeds=embeds)

    @tree.command(name="celar", description="Egy keresés célárának átírása")
    @app_commands.describe(kereses="Melyik keresés", ar="Új célár forintban (díjjal együtt)")
    @app_commands.autocomplete(kereses=search_ac)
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
    @app_commands.autocomplete(kereses=search_ac)
    @app_commands.default_permissions(manage_guild=True)
    async def kereses_torol(inter: discord.Interaction, kereses: str):
        def do(cfg):
            before = len(cfg.get("searches", []))
            cfg["searches"] = [s for s in cfg.get("searches", []) if s["name"][:100] != kereses]
            return len(cfg["searches"]) < before
        ok = edit_config(do)
        await inter.response.send_message(f"Töröltem: **{kereses}**." if ok else "Nincs ilyen keresés.")

    @tree.command(name="kereses_szunet", description="Egy keresés szüneteltetése vagy folytatása")
    @app_commands.autocomplete(kereses=search_ac)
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

    @client.event
    async def on_ready():
        state["loop"] = asyncio.get_running_loop()
        state["channel"] = find_channel()
        await setup_channels()
        for g in client.guilds:  # szerverenkénti szinkron: a parancsok azonnal megjelennek
            tree.copy_global_to(guild=g)
            await tree.sync(guild=g)
        STATUS.update(state="ok", msg="", user=str(client.user))
        if not state["watch"]:
            state["watch"] = True
            asyncio.create_task(backfill())
            engine.start()
            asyncio.create_task(watchdog())
            if state["channel"]:
                topics = " ".join(ch.mention for ch in state["channels"].values())
                missing = [n for n, _, _ in TOPIC_CHANNELS if n not in state["channels"]]
                await state["channel"].send(
                    f"🟢 A figyelő elindult: {len(searches())} keresés, HU · PL · RO. Parancsok: /akciok, /allapot, "
                    "/keresesek, /celar, /kereses_uj, /kereses_torol, /kereses_szunet, /start, /stop"
                    + (f"\nTémacsatornák: {topics}" if topics else "")
                    + (f"\nHiányzó csatornák (hozd létre őket, vagy adj a botnak „Csatornák kezelése” jogot): "
                       + ", ".join("#" + n for n in missing) if missing else ""))
        print(f"Bejelentkezve: {client.user} · csatorna: {state['channel']}", flush=True)

    @client.event
    async def on_guild_join(guild):
        tree.copy_global_to(guild=guild)
        await tree.sync(guild=guild)
        if not state["channel"]:
            state["channel"] = find_channel()
        await setup_channels()

    @client.event
    async def on_guild_channel_create(_channel):
        await setup_channels()

    @client.event
    async def on_guild_channel_delete(_channel):
        await setup_channels()

    client.vf_backfill = backfill
    return client


# ---------------------------------------------------------------- a Windows-os appból
def start_in_thread(engine, app, token):
    """Háttérszálon indítja a botot (a Windows-os app hívja). Hibánál STATUS-ban jelez."""
    token = (token or "").strip()
    if not token or (_RUN["thread"] and _RUN["thread"].is_alive()):
        return

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        client = build(engine, app)
        _RUN.update(client=client, loop=loop)
        STATUS.update(state="starting", msg="Kapcsolódás a Discordhoz…")
        try:
            loop.run_until_complete(client.start(token))
        except discord.LoginFailure:
            STATUS.update(state="error", msg="Hibás bot-token. Másold ki újra a Discord fejlesztői oldaláról.")
        except Exception as e:  # noqa: BLE001
            STATUS.update(state="error", msg=f"A Discord-bot leállt: {e}")
        finally:
            if STATUS["state"] != "error":
                STATUS.update(state="off", msg="")
            try:
                loop.run_until_complete(client.close())
            except Exception:  # noqa: BLE001
                pass
            loop.close()

    _RUN["thread"] = threading.Thread(target=run, daemon=True, name="discord-bot")
    _RUN["thread"].start()


def stop_thread():
    client, loop, t = _RUN["client"], _RUN["loop"], _RUN["thread"]
    if client and loop and loop.is_running():
        asyncio.run_coroutine_threadsafe(client.close(), loop)
    if t and t is not threading.current_thread():
        t.join(10)
    STATUS.update(state="off", msg="")


def is_running():
    return bool(_RUN["thread"] and _RUN["thread"].is_alive())


# ---------------------------------------------------------------- önálló szerver (Linux)
def _server_setup():
    data = os.path.abspath(os.path.expanduser(os.environ.get("VF_DATA", os.path.join(HERE, "data"))))
    os.makedirs(data, exist_ok=True)
    sys.path.insert(0, HERE)
    import vinted_bot as core
    # Az adatfájlok a programtól külön mappába kerülnek (az app importálása ELŐTT kell átállítani).
    core.BASE = data
    core.CONFIG_PATH = os.path.join(data, "config.json")
    core.STATE_PATH = os.path.join(data, "state.json")
    core.LOG_PATH = os.path.join(data, "talalatok.csv")
    with open(os.path.join(HERE, "config.json"), encoding="utf-8") as f:
        bundled = json.load(f)
    if os.path.exists(core.CONFIG_PATH):
        with open(core.CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = copy.deepcopy(bundled)
    # frissítés után az új akció-csomagok bekerülnek (amit egyszer kitöröltél, azt nem rakja vissza)
    known = set(cfg.get("known_presets") or [])
    have = {s.get("name") for s in cfg.setdefault("searches", [])}
    for s in bundled.get("searches", []):
        if s["name"] not in have and s["name"] not in known:
            cfg["searches"].append(s)
    cfg["known_presets"] = [s["name"] for s in bundled.get("searches", [])]
    cfg["discord_webhook"] = "bot"
    tmp = core.CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, core.CONFIG_PATH)


def main():
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        sys.exit("Hiányzik a DISCORD_TOKEN környezeti változó.")
    _server_setup()
    import app
    engine = app.Engine()
    client = build(engine, app)
    try:
        client.run(token)
    finally:
        engine.stop()
        engine.state.save()


if __name__ == "__main__":
    main()
