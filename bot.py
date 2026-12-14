import os
import time
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import discord
import psycopg2
from psycopg2.pool import SimpleConnectionPool
from discord.ext import commands, tasks

TZ = ZoneInfo("Europe/Paris")

# ==================== CONFIG ====================
LOG_CHANNEL_ID = 1508882228166398073
ROLE_NAME = "vendetta"   # si aucun rôle n'est choisi avec !setrole : rôles dont le nom CONTIENT ce mot
ROLE_IDS = []            # optionnel : IDs exacts des rôles suivis (sinon !setrole)
RESET_HOUR = 0           # heure (Paris) à laquelle une nouvelle journée commence (ex: 6 = 6h du matin)
NOM_SERVEUR_RP = "Diamond City"

# clé -> (nom affiché, emoji, code court pour l'historique)
TYPES = {
    "Contenair": ("Contenair", "📦", "CONT"),
    "Atm": ("ATM", "🏧", "ATM"),
    "Superette": ("Superette", "🏪", "SUPE"),
}


# ==================== BOT ====================
class QuotaBot(commands.Bot):
    async def setup_hook(self):
        # Réenregistre les boutons permanents après un redémarrage (Railway)
        self.add_view(TableauView())
        self.add_view(ValidationView())


intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = QuotaBot(command_prefix="!", intents=intents)


# ==================== DATABASE ====================
_pool = None


def get_pool():
    """Pool de connexions : on réutilise les connexions au lieu d'en ouvrir une à chaque requête."""
    global _pool
    if _pool is None:
        _pool = SimpleConnectionPool(
            1, 5, os.getenv("DATABASE_URL"),
            keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
        )
    return _pool


@contextmanager
def db():
    """Donne un curseur, commit à la fin, rend la connexion au pool (ou la jette si elle est cassée)."""
    pool = get_pool()
    conn = pool.getconn()
    if conn.closed:
        pool.putconn(conn, close=True)
        conn = pool.getconn()
    broken = False
    try:
        with conn.cursor() as c:
            yield c
        conn.commit()
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        broken = True
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn, close=broken or bool(conn.closed))


def migrate_database():
    with db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS authorized_users (
                user_id BIGINT PRIMARY KEY,
                username TEXT
            )""")
        c.execute("""
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT
            )""")
        # Une ligne = une remise VALIDÉE (jour, membre, type)
        c.execute("""
            CREATE TABLE IF NOT EXISTS remises_jour (
                day DATE NOT NULL,
                user_id BIGINT NOT NULL,
                type TEXT NOT NULL,
                checked_by BIGINT,
                checked_at TIMESTAMP DEFAULT NOW(),
                PRIMARY KEY (day, user_id, type)
            )""")
        # Une ligne = une déclaration d'un joueur ("J'ai remis ...")
        c.execute("""
            CREATE TABLE IF NOT EXISTS declarations (
                id SERIAL PRIMARY KEY,
                day DATE NOT NULL,
                user_id BIGINT NOT NULL,
                type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                msg_id BIGINT,
                created_at TIMESTAMP DEFAULT NOW(),
                handled_by BIGINT,
                handled_at TIMESTAMP
            )""")
        # Une seule déclaration en attente par (jour, membre, type) : évite les doublons en cas de double clic
        c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS declarations_une_en_attente
                     ON declarations (day, user_id, type) WHERE status = 'pending'""")
        c.execute("CREATE INDEX IF NOT EXISTS declarations_msg ON declarations (msg_id)")
    print("✅ Base de données prête !")


def get_config(key):
    with db() as c:
        c.execute("SELECT value FROM config WHERE key = %s", (key,))
        row = c.fetchone()
    return row[0] if row else None


def set_config(key, value):
    with db() as c:
        c.execute("""
            INSERT INTO config (key, value) VALUES (%s, %s)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """, (key, str(value)))


def today():
    """Jour de jeu actuel (tient compte de RESET_HOUR)."""
    return (datetime.now(TZ) - timedelta(hours=RESET_HOUR)).date()


def get_members():
    with db() as c:
        c.execute("SELECT user_id, username FROM authorized_users ORDER BY LOWER(username)")
        return c.fetchall()


def get_done(day=None):
    """Ensemble des (user_id, type) validés pour un jour."""
    with db() as c:
        c.execute("SELECT user_id, type FROM remises_jour WHERE day = %s", (day or today(),))
        return set(c.fetchall())


def get_pending(day=None):
    """Ensemble des (user_id, type) déclarés par les joueurs et en attente de validation."""
    with db() as c:
        c.execute("SELECT user_id, type FROM declarations WHERE day = %s AND status = 'pending'",
                  (day or today(),))
        return set(c.fetchall())


def toggle(user_id, key, by):
    """Coche ou décoche une case. Retourne True si la case est maintenant cochée."""
    day = today()
    with db() as c:
        c.execute("DELETE FROM remises_jour WHERE day = %s AND user_id = %s AND type = %s",
                  (day, user_id, key))
        if c.rowcount:
            return False
        c.execute("INSERT INTO remises_jour (day, user_id, type, checked_by) VALUES (%s, %s, %s, %s)",
                  (day, user_id, key, by))
        return True


def check_all(user_id, by):
    day = today()
    with db() as c:
        for key in TYPES:
            c.execute("""INSERT INTO remises_jour (day, user_id, type, checked_by) VALUES (%s, %s, %s, %s)
                         ON CONFLICT DO NOTHING""", (day, user_id, key, by))


def set_type_for(key, a_cocher, a_decocher, by):
    """Applique uniquement les changements faits par le gradé (n'écrase pas ce qu'un autre a fait)."""
    day = today()
    with db() as c:
        for uid in a_cocher:
            c.execute("""INSERT INTO remises_jour (day, user_id, type, checked_by) VALUES (%s, %s, %s, %s)
                         ON CONFLICT DO NOTHING""", (day, uid, key, by))
        for uid in a_decocher:
            c.execute("DELETE FROM remises_jour WHERE day = %s AND user_id = %s AND type = %s",
                      (day, uid, key))


async def log(text):
    # Salon choisi avec !setlogs, sinon LOG_CHANNEL_ID
    channel = bot.get_channel(int(get_config("log_channel") or LOG_CHANNEL_ID))
    if channel:
        try:
            await channel.send(text[:1990])
        except discord.HTTPException as e:
            print(f"Erreur log: {e}")


# ==================== OUTILS ====================
def nom_propre(name):
    """Enlève les polices fantaisie (𝗩𝗘𝗡𝗗𝗘𝗧𝗧𝗔 -> VENDETTA) et les caractères invisibles."""
    t = unicodedata.normalize("NFKC", name or "")
    return "".join(ch for ch in t if unicodedata.category(ch) not in ("Cf", "Mn")).strip()


def norm(text):
    """Version pour comparer : nom propre + insensible à la casse."""
    return nom_propre(text).casefold()


def affichage(uid, name):
    return nom_propre(name) or str(uid)


def tableau_url():
    g, ch, msg = get_config("tableau_guild"), get_config("tableau_channel"), get_config("tableau_msg")
    if g and ch and msg:
        return f"https://discord.com/channels/{g}/{ch}/{msg}"
    return None


# ==================== PERMISSIONS ====================
def grade_role_ids():
    raw = get_config("grade_role_ids")
    return {int(x) for x in raw.split(",") if x.strip()} if raw else set()


def is_grade(member):
    """Gradé = admin du serveur OU possède un des rôles choisis avec !setgrade."""
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator:
        return True
    ids = grade_role_ids()
    return any(r.id in ids for r in member.roles)


def grade_only():
    async def predicate(ctx):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        if is_grade(ctx.author):
            return True
        raise commands.CheckFailure("grade")
    return commands.check(predicate)


async def refuser_si_pas_grade(interaction):
    """Retourne True (et répond) si l'utilisateur n'est pas gradé."""
    if is_grade(interaction.user):
        return False
    await interaction.response.send_message("❌ Réservé aux gradés.", ephemeral=True)
    return True


# ==================== TABLEAU ====================
def build_embed():
    day = today()
    users = get_members()
    done = get_done(day)
    pending = get_pending(day)

    embed = discord.Embed(title=f"📋 Remises du {day:%d/%m/%Y}", color=discord.Color.blue())
    if not users:
        embed.description = "Aucun membre suivi. Un admin doit taper `!setrole`."
        return embed

    def case(uid, key):
        if (uid, key) in done:
            return "✅"
        if (uid, key) in pending:
            return "⏳"
        return "❌"

    incomplets, complets = [], []
    for uid, name in users:
        nom = discord.utils.escape_markdown(affichage(uid, name))
        if all((uid, k) in done for k in TYPES):
            complets.append(nom)
        else:
            incomplets.append(" ".join(case(uid, k) for k in TYPES) + f"  {nom}")

    colonnes = " ".join(emoji for _l, emoji, _c in TYPES.values())
    legende = " · ".join(f"{emoji} {label}" for label, emoji, _c in TYPES.values())
    parts = [
        f"{legende}\n✅ validé · ⏳ en attente de validation · ❌ pas remis",
        "👉 **Joueurs :** une fois ta remise faite en jeu, clique sur **J'ai remis …** ci-dessous.",
    ]
    if incomplets:
        parts.append(f"**⏳ Il manque ({len(incomplets)})**\n{colonnes}\n" + "\n".join(incomplets))
    if complets:
        parts.append(f"**✅ Complets ({len(complets)})**\n" + ", ".join(complets))

    desc = "\n\n".join(parts)
    if len(desc) > 4000:
        desc = desc[:3990] + "\n…"
    embed.description = desc

    counts = {k: sum(1 for uid, _n in users if (uid, k) in done) for k in TYPES}
    compteurs = " • ".join(f"{TYPES[k][1]} {counts[k]}/{len(users)}" for k in TYPES)
    embed.set_footer(text=f"{compteurs} • {len(complets)}/{len(users)} complets • MAJ {datetime.now(TZ):%H:%M}")
    return embed


async def post_tableau(channel):
    # Supprime l'ancien tableau suivi (évite les doublons quand on retape !settableaux)
    old_ch, old_msg = get_config("tableau_channel"), get_config("tableau_msg")
    if old_ch and old_msg:
        try:
            ch = bot.get_channel(int(old_ch))
            if ch:
                await (await ch.fetch_message(int(old_msg))).delete()
        except Exception:
            pass

    msg = await channel.send(embed=build_embed(), view=TableauView())
    set_config("tableau_guild", channel.guild.id)
    set_config("tableau_channel", channel.id)
    set_config("tableau_msg", msg.id)
    set_config("tableau_day", today())


async def refresh_tableau():
    ch_id, msg_id = get_config("tableau_channel"), get_config("tableau_msg")
    if not ch_id or not msg_id:
        return
    channel = bot.get_channel(int(ch_id))
    if not channel:
        return
    try:
        msg = channel.get_partial_message(int(msg_id))
        await msg.edit(embed=build_embed(), view=TableauView())
    except discord.NotFound:
        print("Message du tableau introuvable : refais !settableaux")
    except Exception as e:
        print(f"Erreur refresh tableau: {e}")


async def post_recap(day):
    """Récap dans les logs : qui n'a pas tout remis ce jour-là."""
    users = get_members()
    done = get_done(day)
    lignes = []
    for uid, name in users:
        manque = [f"{TYPES[k][1]} {TYPES[k][0]}" for k in TYPES if (uid, k) not in done]
        if manque:
            lignes.append(f"• **{affichage(uid, name)}** → {', '.join(manque)}")
    if lignes:
        await log(f"📊 **Récap du {day:%d/%m}** - il manquait :\n" + "\n".join(lignes))
    else:
        await log(f"📊 **Récap du {day:%d/%m}** - tout le monde a tout remis ✅")


# ==================== DÉCLARATIONS (joueurs) ====================
def creer_declaration(user_id, key):
    """Crée une déclaration en attente. Retourne (id, jour, raison_du_refus)."""
    day = today()
    with db() as c:
        c.execute("SELECT 1 FROM remises_jour WHERE day = %s AND user_id = %s AND type = %s",
                  (day, user_id, key))
        if c.fetchone():
            return None, day, "deja_valide"
        c.execute("""INSERT INTO declarations (day, user_id, type) VALUES (%s, %s, %s)
                     ON CONFLICT (day, user_id, type) WHERE status = 'pending' DO NOTHING
                     RETURNING id""", (day, user_id, key))
        row = c.fetchone()
    if not row:
        return None, day, "deja_en_attente"
    return row[0], day, None


def get_declaration(msg_id):
    with db() as c:
        c.execute("SELECT id, day, user_id, type, status FROM declarations WHERE msg_id = %s", (msg_id,))
        return c.fetchone()


def cloturer_declaration(decl_id, ok, by):
    """Valide ou refuse. Retourne False si un autre gradé l'a déjà traitée entre-temps."""
    with db() as c:
        c.execute("""UPDATE declarations SET status = %s, handled_by = %s, handled_at = NOW()
                     WHERE id = %s AND status = 'pending' RETURNING day, user_id, type""",
                  ("ok" if ok else "refused", by, decl_id))
        row = c.fetchone()
        if row and ok:
            c.execute("""INSERT INTO remises_jour (day, user_id, type, checked_by) VALUES (%s, %s, %s, %s)
                         ON CONFLICT DO NOTHING""", (row[0], row[1], row[2], by))
    return row is not None


async def declarer_remise(interaction: discord.Interaction, key):
    label, emoji, _c = TYPES[key]
    if interaction.user.id not in {uid for uid, _n in get_members()}:
        return await interaction.response.send_message(
            "❌ Tu ne fais pas partie des membres suivis.", ephemeral=True)

    ch_id = get_config("validation_channel")
    channel = bot.get_channel(int(ch_id)) if ch_id else None
    if not channel:
        return await interaction.response.send_message(
            "❌ Le salon de validation n'est pas configuré. Préviens un gradé (`!setvalidation`).", ephemeral=True)

    await interaction.response.defer(ephemeral=True)
    decl_id, day, raison = creer_declaration(interaction.user.id, key)
    if raison == "deja_valide":
        return await interaction.followup.send(f"✅ Ton {emoji} **{label}** est déjà validé aujourd'hui.",
                                               ephemeral=True)
    if raison == "deja_en_attente":
        return await interaction.followup.send(
            f"⏳ Ton {emoji} **{label}** est déjà en attente de validation par un gradé.", ephemeral=True)

    embed = discord.Embed(
        title=f"{emoji} {label} - à valider",
        description=f"{interaction.user.mention} dit avoir remis **{label}** en jeu.",
        color=discord.Color.orange(),
    )
    embed.set_footer(text=f"Remise du {day:%d/%m} • déclarée à {datetime.now(TZ):%H:%M}")
    try:
        msg = await channel.send(embed=embed, view=ValidationView())
    except discord.HTTPException:
        with db() as c:
            c.execute("DELETE FROM declarations WHERE id = %s", (decl_id,))
        return await interaction.followup.send(
            "❌ Impossible de poster dans le salon de validation. Préviens un gradé.", ephemeral=True)

    with db() as c:
        c.execute("UPDATE declarations SET msg_id = %s WHERE id = %s", (msg.id, decl_id))

    await interaction.followup.send(
        f"⏳ C'est noté ! Ton {emoji} **{label}** attend la validation d'un gradé.", ephemeral=True)
    await refresh_tableau()
    await log(f"📝 {interaction.user.mention} a déclaré {emoji} **{label}** (en attente)")


async def traiter_declaration(interaction: discord.Interaction, ok):
    if await refuser_si_pas_grade(interaction):
        return
    decl = get_declaration(interaction.message.id)
    if not decl:
        return await interaction.response.send_message("❌ Déclaration introuvable.", ephemeral=True)
    decl_id, day, user_id, key, status = decl
    if status != "pending":
        return await interaction.response.send_message("ℹ️ Déjà traitée par un autre gradé.", ephemeral=True)
    if user_id == interaction.user.id and not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message(
            "❌ Tu ne peux pas valider ta propre remise. Demande à un autre gradé.", ephemeral=True)
    if not cloturer_declaration(decl_id, ok, interaction.user.id):
        return await interaction.response.send_message("ℹ️ Déjà traitée par un autre gradé.", ephemeral=True)

    label, emoji, _c = TYPES.get(key, (key, "❔", ""))
    embed = interaction.message.embeds[0] if interaction.message.embeds else discord.Embed()
    embed.title = f"{emoji} {label} - {'validé' if ok else 'refusé'}"
    embed.color = discord.Color.green() if ok else discord.Color.red()
    embed.add_field(name="Validé par" if ok else "Refusé par",
                    value=f"{interaction.user.mention} à {datetime.now(TZ):%H:%M}")
    await interaction.response.edit_message(embed=embed, view=None)
    await refresh_tableau()

    if ok:
        await log(f"✅ {interaction.user.mention} a validé {emoji} **{label}** de <@{user_id}> ({day:%d/%m})")
    else:
        await log(f"❌ {interaction.user.mention} a refusé {emoji} **{label}** de <@{user_id}> ({day:%d/%m})")
        member = interaction.guild.get_member(user_id)
        if member:
            try:
                await member.send(f"❌ Ta remise {emoji} **{label}** du {day:%d/%m} a été refusée par "
                                  f"**{interaction.user.display_name}**. Rapproche-toi d'un gradé.")
            except discord.HTTPException:
                pass


class ValidationView(discord.ui.View):
    """Boutons sous chaque déclaration dans le salon de validation (permanents)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Valider", emoji="✅", style=discord.ButtonStyle.success,
                       custom_id="validation:ok")
    async def valider(self, interaction: discord.Interaction, button: discord.ui.Button):
        await traiter_declaration(interaction, True)

    @discord.ui.button(label="Refuser", emoji="❌", style=discord.ButtonStyle.danger,
                       custom_id="validation:non")
    async def refuser(self, interaction: discord.Interaction, button: discord.ui.Button):
        await traiter_declaration(interaction, False)


# ==================== HISTORIQUE ====================
JOURS = ["L", "M", "M", "J", "V", "S", "D"]
JOURS_FR = ["Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim"]


def week_start_of(offset=0):
    """Lundi de la semaine en cours (offset=0) ou d'il y a `offset` semaines."""
    t = today()
    return t - timedelta(days=t.weekday()) - timedelta(weeks=offset)


def get_week_rows(start):
    with db() as c:
        c.execute("SELECT day, user_id, type FROM remises_jour WHERE day BETWEEN %s AND %s",
                  (start, start + timedelta(days=6)))
        return c.fetchall()


def build_historique_embed(offset=0):
    t = today()
    start = week_start_of(offset)
    days = [start + timedelta(days=i) for i in range(7)]
    past = [d for d in days if d <= t]
    users = get_members()

    per_day = {}  # (user_id, jour) -> types remis ce jour-là
    for d, uid, typ in get_week_rows(start):
        per_day.setdefault((uid, d), set()).add(typ)

    embed = discord.Embed(
        title=f"📅 Historique - du {days[0]:%d/%m} au {days[-1]:%d/%m}",
        color=discord.Color.gold(),
    )
    if not users:
        embed.description = "Aucun membre suivi."
        return embed

    h1 = f"{'Membre':<12}" + "".join(f"{j:<3}" for j in JOURS) + "Total"
    h2 = f"{'Membre':<12}" + "".join(f"{code:<6}" for _l, _e, code in TYPES.values())
    t1, t2 = [h1, "-" * len(h1)], [h2, "-" * len(h2)]
    maxi = len(TYPES) * len(past)

    for uid, name in users:
        short = affichage(uid, name)[:11]
        cells, total = "", 0
        for d in days:
            if d > t:
                cells += f"{'-':<3}"
            else:
                n = len(per_day.get((uid, d), ()))
                total += n
                cells += f"{n:<3}"
        t1.append(f"{short:<12}{cells}{total}/{maxi}")

        par_type = ""
        for key in TYPES:
            n = sum(1 for d in past if key in per_day.get((uid, d), ()))
            par_type += f"{f'{n}/{len(past)}':<6}"
        t2.append(f"{short:<12}{par_type}")

    embed.description = (
        f"Chiffre = remises validées ce jour-là (sur {len(TYPES)})\n```\n" + "\n".join(t1) + "\n```\n"
        "Par type (nombre de jours remis)\n```\n" + "\n".join(t2) + "\n```"
    )[:4000]
    embed.set_footer(text="Semaine en cours" if offset == 0 else f"Il y a {offset} semaine(s)")
    return embed


def build_membre_embed(member, offset=0):
    t = today()
    start = week_start_of(offset)
    per_day = {}
    for d, uid, typ in get_week_rows(start):
        if uid == member.id:
            per_day.setdefault(d, set()).add(typ)

    lines, complets = [], 0
    for i in range(7):
        d = start + timedelta(days=i)
        if d > t:
            break
        types = [k for k in TYPES if k in per_day.get(d, ())]
        if len(types) == len(TYPES):
            complets += 1
        txt = " ".join(f"{TYPES[k][1]} {TYPES[k][0]}" for k in types) if types else "❌ rien"
        lines.append(f"**{JOURS_FR[i]} {d:%d/%m}** : {txt}")

    embed = discord.Embed(
        title=f"📅 {member.display_name} - semaine du {start:%d/%m}",
        description="\n".join(lines) or "Rien pour le moment.",
        color=discord.Color.gold(),
    )
    embed.set_footer(text=f"{complets} jour(s) complet(s)")
    return embed


# ==================== SYNC DU RÔLE ====================
def configured_role_ids():
    """IDs choisis : ROLE_IDS dans le code, sinon ceux enregistrés avec !setrole."""
    if ROLE_IDS:
        return list(ROLE_IDS)
    raw = get_config("role_ids")
    return [int(x) for x in raw.split(",") if x.strip()] if raw else []


def find_roles(guild):
    """Rôles suivis : par ID (code ou !setrole), sinon par nom (contient ROLE_NAME)."""
    ids = configured_role_ids()
    if ids:
        return [r for r in (guild.get_role(i) for i in ids) if r]
    return [r for r in guild.roles if norm(ROLE_NAME) in norm(r.name)]


def ids_config(key):
    raw = get_config(key)
    return {int(x) for x in raw.split(",") if x.strip()} if raw else set()


def est_exclu(member, role_ids, user_ids):
    """Sans quota : personne ou rôle choisi avec !setexclus."""
    return member.id in user_ids or any(r.id in role_ids for r in member.roles)


async def sync_members():
    """Les membres suivis = tous ceux qui ont un des rôles suivis, sauf les exclus (!setexclus)."""
    changed = False
    gid = get_config("guild_id")
    for guild in bot.guilds:
        if gid and guild.id != int(gid):
            continue  # serveur de test, etc. : ignoré une fois le serveur choisi avec !setrole
        roles = find_roles(guild)
        if not roles:
            print(f"⚠️ Aucun rôle '{ROLE_NAME}' trouvé dans {guild.name} (tape !setrole sur Discord)")
            continue
        if not guild.chunked:
            await guild.chunk()

        exclus = ids_config("exclus_role_ids"), ids_config("exclus_user_ids")
        members = {m.id: m.display_name for role in roles for m in role.members
                   if not m.bot and not est_exclu(m, *exclus)}
        with db() as c:
            c.execute("SELECT user_id, username FROM authorized_users")
            existing = dict(c.fetchall())

            for uid, name in members.items():
                if uid not in existing:
                    c.execute("INSERT INTO authorized_users (user_id, username) VALUES (%s, %s)", (uid, name))
                    changed = True
                elif existing[uid] != name:
                    c.execute("UPDATE authorized_users SET username = %s WHERE user_id = %s", (name, uid))
                    changed = True

            for uid in existing:
                if uid not in members:
                    c.execute("DELETE FROM authorized_users WHERE user_id = %s", (uid,))
                    changed = True

    if changed:
        await refresh_tableau()


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    # On ne resynchronise que si ça concerne un rôle suivi (pas pour chaque membre du serveur)
    if before.roles == after.roles and before.display_name == after.display_name:
        return
    suivis = {r.id for r in find_roles(after.guild)}
    exclus = ids_config("exclus_role_ids"), ids_config("exclus_user_ids")
    avant = any(r.id in suivis for r in before.roles) and not est_exclu(before, *exclus)
    apres = any(r.id in suivis for r in after.roles) and not est_exclu(after, *exclus)
    if avant != apres or (apres and before.display_name != after.display_name):
        await sync_members()


@bot.event
async def on_member_remove(member: discord.Member):
    if member.id in {uid for uid, _n in get_members()}:
        await sync_members()


# ==================== VIEWS GRADÉS : COCHER PAR TYPE ====================
class PresentSelect(discord.ui.Select):
    """Liste à choix multiples : on sélectionne tous ceux qui ont remis ce type aujourd'hui."""

    def __init__(self, key, chunk, done_ids, total_chunks):
        self.key = key
        self.names = {uid: affichage(uid, name) for uid, name in chunk}
        self.done_ids = {uid for uid, _n in chunk if uid in done_ids}
        options = [
            discord.SelectOption(label=self.names[uid][:100], value=str(uid), default=(uid in self.done_ids))
            for uid, _n in chunk
        ]
        label = TYPES[key][0]
        if total_chunks == 1:
            placeholder = f"{label} : qui l'a remis ?"
        else:
            first = (self.names[chunk[0][0]] or "?")[:1].upper()
            last = (self.names[chunk[-1][0]] or "?")[:1].upper()
            placeholder = f"{label} - membres {first} → {last}"
        super().__init__(placeholder=placeholder, options=options, min_values=0, max_values=len(options))

    async def callback(self, interaction: discord.Interaction):
        chosen = {int(v) for v in self.values}
        a_cocher = chosen - self.done_ids
        a_decocher = self.done_ids - chosen
        set_type_for(self.key, a_cocher, a_decocher, interaction.user.id)

        self.done_ids = chosen
        for opt in self.options:
            opt.default = int(opt.value) in chosen

        await interaction.response.edit_message(view=self.view)
        await refresh_tableau()

        label, emoji, _c = TYPES[self.key]
        if a_cocher:
            await log(f"✅ {interaction.user.mention} a coché {emoji} **{label}** : "
                      f"{', '.join(self.names[u] for u in a_cocher)}")
        if a_decocher:
            await log(f"↩️ {interaction.user.mention} a décoché {emoji} **{label}** : "
                      f"{', '.join(self.names[u] for u in a_decocher)}")


class ParTypeView(discord.ui.View):
    def __init__(self, key):
        super().__init__(timeout=300)
        self.key = key
        users = get_members()
        done_ids = {uid for uid, k in get_done() if k == key}
        chunks = [users[i:i + 25] for i in range(0, len(users), 25)][:5]  # 5 listes max = 125 membres
        for chunk in chunks:
            self.add_item(PresentSelect(key, chunk, done_ids, len(chunks)))

    def texte(self):
        label, emoji, _c = TYPES[self.key]
        return f"{emoji} **{label}** : sélectionne **tous ceux qui l'ont remis aujourd'hui**, puis ferme la liste."


class TypeChoix(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)
        for key, (label, emoji, _c) in TYPES.items():
            btn = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.primary)
            btn.callback = self.make_callback(key)
            self.add_item(btn)

    def make_callback(self, key):
        async def callback(interaction: discord.Interaction):
            view = ParTypeView(key)
            await interaction.response.edit_message(content=view.texte(), view=view)
        return callback


# ==================== VIEWS GRADÉS : COCHER PAR MEMBRE ====================
class CasesView(discord.ui.View):
    """Boutons (un par type + Tout) pour cocher / décocher un membre."""

    def __init__(self, member: discord.Member):
        super().__init__(timeout=180)
        self.member = member
        self.rebuild()

    def rebuild(self):
        self.clear_items()
        done = {k for uid, k in get_done() if uid == self.member.id}
        for key, (label, emoji, _c) in TYPES.items():
            style = discord.ButtonStyle.success if key in done else discord.ButtonStyle.secondary
            btn = discord.ui.Button(label=label, emoji=emoji, style=style)
            btn.callback = self.make_callback(key, label)
            self.add_item(btn)
        tout = discord.ui.Button(label="Tout", emoji="✅", style=discord.ButtonStyle.primary)
        tout.callback = self.tout_callback
        self.add_item(tout)

    def texte(self):
        return f"Remises de **{self.member.display_name}** aujourd'hui (vert = remis). Clique pour cocher / décocher :"

    def make_callback(self, key, label):
        async def callback(interaction: discord.Interaction):
            checked = toggle(self.member.id, key, interaction.user.id)
            self.rebuild()
            await interaction.response.edit_message(content=self.texte(), view=self)
            await refresh_tableau()
            action = "a coché" if checked else "a décoché"
            await log(f"✏️ {interaction.user.mention} {action} **{label}** pour {self.member.mention}")
        return callback

    async def tout_callback(self, interaction: discord.Interaction):
        check_all(self.member.id, interaction.user.id)
        self.rebuild()
        await interaction.response.edit_message(content=self.texte(), view=self)
        await refresh_tableau()
        await log(f"✅ {interaction.user.mention} a coché **tout** pour {self.member.mention}")


class MembreSelect(discord.ui.Select):
    """Liste déroulante (25 membres max par liste, limite Discord)."""

    def __init__(self, chunk, total_chunks):
        names = {uid: affichage(uid, name) for uid, name in chunk}
        options = [discord.SelectOption(label=names[uid][:100], value=str(uid)) for uid, _n in chunk]
        if total_chunks == 1:
            placeholder = "Choisis le membre..."
        else:
            first = names[chunk[0][0]][:1].upper()
            last = names[chunk[-1][0]][:1].upper()
            placeholder = f"Membres {first} → {last}"
        super().__init__(placeholder=placeholder, options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        member = interaction.guild.get_member(int(self.values[0]))
        if not member:
            return await interaction.response.send_message("❌ Membre introuvable sur le serveur.", ephemeral=True)
        view = CasesView(member)
        await interaction.response.edit_message(content=view.texte(), view=view)


class ChoisirMembre(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=120)
        users = get_members()
        chunks = [users[i:i + 25] for i in range(0, len(users), 25)][:5]
        for chunk in chunks:
            self.add_item(MembreSelect(chunk, len(chunks)))


# ==================== VIEW : CHOIX DES RÔLES ====================
class RoleMenu(discord.ui.Select):
    """Liste des rôles du serveur (25 par liste).
    mode "membres" : le rôle dont les membres apparaissent dans le tableau (1 seul).
    mode "grades"  : les rôles qui peuvent valider (plusieurs possibles)."""

    def __init__(self, chunk, total, index, mode):
        self.mode = mode
        self.chunk_ids = {r.id for r in chunk}
        actuels = grade_role_ids() if mode == "grades" else set()
        options = [
            discord.SelectOption(label=f"{r.name} ({len(r.members)})"[:100], value=str(r.id),
                                 default=(r.id in actuels))
            for r in chunk
        ]
        if mode == "grades":
            placeholder = "Rôles des gradés..." if total == 1 else f"Rôles gradés - liste {index}/{total}"
            super().__init__(placeholder=placeholder, options=options, min_values=0, max_values=len(options))
        else:
            placeholder = "Choisis le rôle à suivre..." if total == 1 else f"Rôles - liste {index}/{total}"
            super().__init__(placeholder=placeholder, options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("❌ Admin seulement.", ephemeral=True)

        if self.mode == "grades":
            chosen = {int(v) for v in self.values}
            ids = (grade_role_ids() - self.chunk_ids) | chosen
            set_config("grade_role_ids", ",".join(str(i) for i in ids))
            noms = [r.name for r in (interaction.guild.get_role(i) for i in ids) if r]
            txt = ", ".join(f"**{n}**" for n in noms) or "aucun (seuls les admins peuvent valider)"
            return await interaction.response.send_message(f"✅ Rôles gradés : {txt}", ephemeral=True)

        role = interaction.guild.get_role(int(self.values[0]))
        if not role:
            return await interaction.response.send_message("❌ Rôle introuvable.", ephemeral=True)
        set_config("role_ids", role.id)
        set_config("guild_id", interaction.guild.id)
        await interaction.response.edit_message(content="⏳ Synchronisation...", view=None)
        await sync_members()
        await refresh_tableau()
        await interaction.edit_original_response(
            content=f"✅ Rôle enregistré : **{role.name}** → **{len(get_members())}** membre(s) suivis.")


class RoleChoisir(discord.ui.View):
    def __init__(self, guild: discord.Guild, mode="membres"):
        super().__init__(timeout=180)
        roles = [r for r in reversed(guild.roles) if not r.is_default() and not r.managed]
        chunks = [roles[i:i + 25] for i in range(0, len(roles), 25)][:5]  # 5 listes max = 125 rôles
        for i, chunk in enumerate(chunks, 1):
            self.add_item(RoleMenu(chunk, len(chunks), i, mode))


# ==================== VIEW : PERSONNES SANS QUOTA ====================
class ExclusSelect(discord.ui.MentionableSelect):
    """Rôles et/ou personnes qui n'ont pas de quota à faire."""

    def __init__(self, guild):
        genre = discord.SelectDefaultValueType
        actuels = ([discord.SelectDefaultValue(id=i, type=genre.role)
                    for i in ids_config("exclus_role_ids") if guild.get_role(i)]
                   + [discord.SelectDefaultValue(id=i, type=genre.user)
                      for i in ids_config("exclus_user_ids") if guild.get_member(i)])
        super().__init__(placeholder="Choisis des rôles et/ou des personnes...", min_values=0, max_values=25,
                         default_values=actuels[:25])

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("❌ Admin seulement.", ephemeral=True)
        roles = [v for v in self.values if isinstance(v, discord.Role)]
        personnes = [v for v in self.values if not isinstance(v, discord.Role)]
        if any(r.is_default() for r in roles):
            return await interaction.response.send_message(
                "❌ Pas @everyone : plus personne n'aurait de quota. Rien n'a été changé.", ephemeral=True)
        suivis = {r.id for r in find_roles(interaction.guild)}
        if any(r.id in suivis for r in roles):
            return await interaction.response.send_message(
                "❌ C'est le rôle de tous les joueurs suivis : le tableau serait vide. Rien n'a été changé.",
                ephemeral=True)
        await interaction.response.edit_message(content="⏳ Mise à jour...", view=None)
        set_config("exclus_role_ids", ",".join(str(r.id) for r in roles))
        set_config("exclus_user_ids", ",".join(str(p.id) for p in personnes))
        await sync_members()
        await refresh_tableau()
        liste = ", ".join(v.mention for v in roles + personnes) or "personne"
        await interaction.edit_original_response(
            content=f"✅ Sans quota : {liste}\n**{len(get_members())}** membre(s) dans le tableau.",
            allowed_mentions=discord.AllowedMentions.none())


# ==================== VIEW : HISTORIQUE ====================
class HistoriqueView(discord.ui.View):
    def __init__(self, offset=0):
        super().__init__(timeout=300)
        self.offset = offset
        self.suivant.disabled = (offset == 0)

    @discord.ui.button(label="Semaine précédente", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def precedent(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = HistoriqueView(self.offset + 1)
        await interaction.response.edit_message(embed=build_historique_embed(view.offset), view=view)

    @discord.ui.button(label="Semaine suivante", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def suivant(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = HistoriqueView(self.offset - 1)
        await interaction.response.edit_message(embed=build_historique_embed(view.offset), view=view)


# ==================== VIEW DU TABLEAU ====================
class TableauView(discord.ui.View):
    """Ligne 1 : boutons des joueurs (J'ai remis ...). Ligne 2 : outils des gradés."""

    def __init__(self):
        super().__init__(timeout=None)
        for key, (label, emoji, _c) in TYPES.items():
            btn = discord.ui.Button(label=f"J'ai remis {label}", emoji=emoji, style=discord.ButtonStyle.success,
                                    custom_id=f"declare:{key}", row=0)
            btn.callback = self.make_declare(key)
            self.add_item(btn)

    @staticmethod
    def make_declare(key):
        async def callback(interaction: discord.Interaction):
            await declarer_remise(interaction, key)
        return callback

    @discord.ui.button(label="Cocher", emoji="⚡", style=discord.ButtonStyle.primary,
                       custom_id="tableau:type", row=1)
    async def par_type(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await refuser_si_pas_grade(interaction):
            return
        await interaction.response.send_message("Quel type veux-tu cocher ?", view=TypeChoix(), ephemeral=True)

    @discord.ui.button(label="Par membre", emoji="👤", style=discord.ButtonStyle.secondary,
                       custom_id="tableau:membre", row=1)
    async def par_membre(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await refuser_si_pas_grade(interaction):
            return
        await interaction.response.send_message("Choisis le membre :", view=ChoisirMembre(), ephemeral=True)

    @discord.ui.button(label="Historique", emoji="📅", style=discord.ButtonStyle.secondary,
                       custom_id="tableau:histo", row=1)
    async def historique_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await refuser_si_pas_grade(interaction):
            return
        await interaction.response.send_message(embed=build_historique_embed(0), view=HistoriqueView(0),
                                                ephemeral=True)

    @discord.ui.button(label="Rappel", emoji="📢", style=discord.ButtonStyle.danger,
                       custom_id="tableau:rappel", row=1)
    async def rappel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if await refuser_si_pas_grade(interaction):
            return
        await interaction.response.defer(ephemeral=True)

        done, pending = get_done(), get_pending()
        url = tableau_url()
        sent = 0
        for uid, _n in get_members():
            manque = [f"{TYPES[k][1]} {TYPES[k][0]}" for k in TYPES
                      if (uid, k) not in done and (uid, k) not in pending]
            if not manque:
                continue
            member = interaction.guild.get_member(uid)
            if not member:
                continue
            texte = (f"⚠️ **Rappel {NOM_SERVEUR_RP}**\n"
                     f"Il te reste à remettre aujourd'hui : {', '.join(manque)}.\n"
                     f"Une fois remis en jeu, clique sur **J'ai remis …** dans le tableau"
                     + (f" : {url}" if url else "."))
            try:
                await member.send(texte)
                sent += 1
            except discord.HTTPException:
                pass
        await interaction.followup.send(f"✅ Rappel envoyé à **{sent}** membre(s).", ephemeral=True)


# ==================== COMMANDES ADMIN (configuration) ====================
@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def settableaux(ctx):
    """Poste le tableau dans ce salon (à faire une seule fois)."""
    await post_tableau(ctx.channel)


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setvalidation(ctx):
    """Ce salon devient le salon où arrivent les déclarations à valider (réservé aux gradés)."""
    set_config("validation_channel", ctx.channel.id)
    await ctx.send("✅ Les déclarations des joueurs arriveront ici. "
                   "Pense à rendre ce salon visible **uniquement** par les gradés.")


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setlogs(ctx):
    """Ce salon devient le salon des logs (qui a déclaré / validé / coché quoi, récap de minuit)."""
    set_config("log_channel", ctx.channel.id)
    await ctx.send("✅ Les logs arriveront ici. Ne mets pas ce salon au même endroit que le tableau.")


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setrole(ctx):
    """Choisis dans une liste le rôle dont les membres sont suivis."""
    view = RoleChoisir(ctx.guild, "membres")
    if not view.children:
        return await ctx.send("❌ Je ne vois aucun rôle sur ce serveur.")
    await ctx.send(
        f"Serveur **{ctx.guild.name}** - choisis le rôle dont les membres doivent apparaître dans le tableau.\n"
        "Le nombre entre parenthèses = membres qui ont ce rôle.",
        view=view)


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setgrade(ctx):
    """Choisis les rôles qui peuvent valider les remises (les admins le peuvent toujours)."""
    view = RoleChoisir(ctx.guild, "grades")
    if not view.children:
        return await ctx.send("❌ Je ne vois aucun rôle sur ce serveur.")
    await ctx.send("Choisis le ou les rôles des **gradés** (ceux qui récupèrent les quotas et valident) :",
                   view=view)


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setexclus(ctx):
    """Choisis les rôles et/ou les personnes qui n'ont pas de quota (ex : haut gradés)."""
    view = discord.ui.View(timeout=180)
    view.add_item(ExclusSelect(ctx.guild))
    await ctx.send("Qui n'a **pas de quota** à faire ? (rôles et/ou personnes)\n"
                   "La liste choisie remplace l'ancienne.", view=view)


@bot.command(name="resetquotas", aliases=["reset", "resetquota"])
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def reset_quotas(ctx, confirm: str = None):
    """Décoche toutes les cases d'aujourd'hui."""
    day = today()
    if confirm != "confirm":
        return await ctx.send(f"⚠️ Pour tout décocher aujourd'hui ({day:%d/%m}), tape `!resetquotas confirm`")
    with db() as c:
        c.execute("DELETE FROM remises_jour WHERE day = %s", (day,))
        deleted = c.rowcount
    await ctx.send(f"✅ {deleted} case(s) décochée(s).")
    await refresh_tableau()


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def roles(ctx, filtre: str = ""):
    """!roles | !roles vendetta  -> liste les rôles du serveur avec leur ID."""
    lignes = [f"`{r.id}` **{r.name}** ({len(r.members)} membres)"
              for r in reversed(ctx.guild.roles)
              if not r.is_default() and norm(filtre) in norm(r.name)]
    await ctx.send("\n".join(lignes)[:1990] or "Aucun rôle trouvé.")


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def garderceserveur(ctx, confirm: str = None):
    """Le bot quitte tous les autres serveurs et ne garde que celui-ci."""
    autres = [g for g in bot.guilds if g.id != ctx.guild.id]
    if not autres:
        return await ctx.send("✅ Le bot n'est que dans ce serveur.")
    noms = ", ".join(f"**{g.name}**" for g in autres)
    if confirm != "confirm":
        return await ctx.send(f"⚠️ Le bot est aussi dans : {noms}.\n"
                              "Pour qu'il les quitte, tape `!garderceserveur confirm`.")
    for g in autres:
        await g.leave()
    set_config("guild_id", ctx.guild.id)
    await ctx.send(f"✅ Le bot a quitté : {noms}.")


# ==================== COMMANDES GRADÉS ====================
@bot.command()
@grade_only()
async def cocher(ctx, member: discord.Member, type_: str):
    """!cocher @membre atm  -> coche / décoche une case pour aujourd'hui."""
    key = next((k for k, (label, _e, _c) in TYPES.items()
                if type_.lower() in (k.lower(), label.lower())), None)
    if not key:
        return await ctx.send("❌ Type invalide : " + ", ".join(f"`{k.lower()}`" for k in TYPES))
    checked = toggle(member.id, key, ctx.author.id)
    await ctx.send(f"{'✅ Coché' if checked else '↩️ Décoché'} : **{TYPES[key][0]}** pour **{member.display_name}**.")
    await refresh_tableau()
    await log(f"✏️ {ctx.author.mention} {'a coché' if checked else 'a décoché'} "
              f"**{TYPES[key][0]}** pour {member.mention} (commande)")


@bot.command()
@grade_only()
async def sync(ctx):
    """Force la synchro avec le rôle."""
    roles_suivis = find_roles(ctx.guild)
    if not roles_suivis:
        return await ctx.send("❌ Rôle introuvable. Un admin doit taper `!setrole`.")
    await sync_members()
    await refresh_tableau()
    noms = ", ".join(r.name for r in roles_suivis)
    await ctx.send(f"✅ Synchronisé : **{len(get_members())}** membre(s) via : {noms}")


@bot.command(aliases=["histo"])
@grade_only()
async def historique(ctx, member: discord.Member = None, semaines: int = 0):
    """!historique | !historique @membre | !historique @membre 1 (semaine dernière)"""
    if member:
        return await ctx.send(embed=build_membre_embed(member, max(0, semaines)))
    await ctx.send(embed=build_historique_embed(0), view=HistoriqueView(0))


@bot.command()
@grade_only()
async def listusers(ctx):
    users = get_members()
    if not users:
        return await ctx.send("❌ Aucun membre suivi.")
    desc = "\n".join(f"• **{discord.utils.escape_markdown(affichage(uid, u))}** (`{uid}`)" for uid, u in users)
    await ctx.send(embed=discord.Embed(title="👥 Membres suivis", description=desc[:4000],
                                       color=discord.Color.green()))


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.NoPrivateMessage):
        return await ctx.send("❌ Cette commande marche seulement sur le serveur.")
    if isinstance(error, commands.MissingPermissions):
        return await ctx.send("❌ Admin seulement.")
    if isinstance(error, commands.CheckFailure):
        return await ctx.send("❌ Réservé aux gradés.")
    if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument)):
        return await ctx.send(f"❌ Utilisation incorrecte. Tape `!help {ctx.command}`.")
    print(f"Erreur commande {ctx.command}: {error!r}")
    await ctx.send("❌ Erreur interne, réessaie dans un instant.")


# ==================== TASKS ====================
@tasks.loop(minutes=5)
async def check_new_day():
    """Quand le jour change : récap de la veille dans les logs, puis le tableau repart à zéro."""
    try:
        last = get_config("tableau_day")
        if not last or not get_config("tableau_channel"):
            return
        if last != str(today()):
            set_config("tableau_day", today())
            await post_recap(date.fromisoformat(last))
            await refresh_tableau()
    except Exception as e:
        # Sans ce try/except, une erreur (ex: base indisponible) arrêterait la tâche pour toujours
        print(f"Erreur check_new_day: {e!r}")


@tasks.loop(minutes=10)
async def auto_sync():
    """Filet de sécurité : resynchronise le rôle toutes les 10 minutes."""
    try:
        await sync_members()
    except Exception as e:
        print(f"Erreur auto_sync: {e!r}")


@bot.event
async def on_ready():
    print(f"✅ {bot.user} est en ligne !")
    if not auto_sync.is_running():
        auto_sync.start()  # fait aussi une synchro immédiate au démarrage
    if not check_new_day.is_running():
        check_new_day.start()
    await refresh_tableau()  # met les boutons du tableau à jour après un changement de code


# ==================== DÉMARRAGE ====================
_lock_conn = None  # on garde la connexion ouverte : le verrou saute si le processus s'arrête


def wait_for_single_instance():
    """Pendant un redéploiement Railway, l'ancienne et la nouvelle version peuvent tourner ensemble
    (réponses en double). Verrou PostgreSQL : la nouvelle instance attend que l'ancienne soit arrêtée."""
    global _lock_conn
    _lock_conn = psycopg2.connect(os.getenv("DATABASE_URL"))
    _lock_conn.autocommit = True
    cur = _lock_conn.cursor()
    while True:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (727272,))
        if cur.fetchone()[0]:
            return
        print("⏳ Une autre instance du bot est encore active, j'attends...")
        time.sleep(5)


if __name__ == "__main__":
    token = os.getenv("TOKEN")
    if token:
        wait_for_single_instance()
        migrate_database()
        bot.run(token)
    else:
        print("❌ TOKEN manquant")
