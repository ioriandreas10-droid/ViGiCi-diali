#!/usr/bin/env python3
"""
vgc_agg v2 — Agrégateur de données VGC / Pokémon Champions.

Sources :
  * Limitless (play.limitlesstcg.com/api) : tournois en ligne avec open team lists
    -> sets complets (objets, talents, natures, attaques) + appariements.
  * Pokémon Showdown (replay.pokemonshowdown.com) : replays classés publics
    -> 6 Pokémon de chaque équipe (team preview), vainqueur, rating,
       attaques/objets/talents révélés, et sets complets quand l'open team sheet est accepté.

Stockage SQLite, rapport HTML interactif (recherche multi-Pokémon + attaques + objets,
coéquipiers, sets, et "contre quoi ta sélection perd").

    python vgc_agg.py sync             # Limitless + Showdown
    python vgc_agg.py report           # crée report.html

Aucune dépendance externe (Python 3.9+).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from itertools import combinations
from pathlib import Path

LIMITLESS_URL = os.environ.get("LIMITLESS_BASE_URL", "https://play.limitlesstcg.com/api").rstrip("/")
SHOWDOWN_URL = os.environ.get("SHOWDOWN_REPLAY_URL", "https://replay.pokemonshowdown.com").rstrip("/")
POKEDATA_URL = os.environ.get("POKEDATA_URL", "https://pokedata.ovh/standings2").rstrip("/")
MC_START = "2026-09-09"  # début de la régulation M-C : point de départ par défaut de toutes les données
REGULATIONS = [("2026-04-08", "M-A"), ("2026-06-17", "M-B"), ("2026-09-09", "M-C"), ("2026-12-02", "M-D")]
SILPH_URL = os.environ.get("SILPH_URL", "https://silph-scope.com/api").rstrip("/")
SD_DATA_URL = os.environ.get("SD_DATA_URL", "https://play.pokemonshowdown.com/data").rstrip("/")
API_KEY = os.environ.get("LIMITLESS_API_KEY")  # optionnel
DEFAULT_SD_REGS = ["mc", "md"]  # régulations suivies sur Showdown (M-C et M-D)


def sd_candidates(regs):
    """Showdown peut nommer le format avec l'année 2026 ou 2027 : on essaie les deux, en Bo1 et Bo3."""
    return [f"gen9championsvgc{y}reg{r.lower().replace('-', '')}{b}" for r in regs for y in (2026, 2027) for b in ("", "bo3")]
log = logging.getLogger("vgc")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tournaments (
    id TEXT PRIMARY KEY, name TEXT, date TEXT, format TEXT, players INTEGER, organizer_id INTEGER,
    has_teams INTEGER NOT NULL DEFAULT 0, fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entries (
    tournament_id TEXT NOT NULL, player TEXT NOT NULL,
    placing INTEGER, wins INTEGER, losses INTEGER, ties INTEGER, dropped INTEGER,
    PRIMARY KEY (tournament_id, player)
);
CREATE TABLE IF NOT EXISTS team_members (
    tournament_id TEXT NOT NULL, player TEXT NOT NULL, slot INTEGER NOT NULL,
    species_id TEXT NOT NULL, species TEXT, item TEXT, ability TEXT, nature TEXT, tera TEXT, moves TEXT,
    PRIMARY KEY (tournament_id, player, slot)
);
CREATE TABLE IF NOT EXISTS matches (
    tournament_id TEXT NOT NULL, phase INTEGER, round INTEGER, player1 TEXT, player2 TEXT, winner TEXT
);
CREATE TABLE IF NOT EXISTS replays (
    id TEXT PRIMARY KEY, format TEXT NOT NULL, uploadtime INTEGER NOT NULL, rating INTEGER,
    winner INTEGER  -- 1 ou 2, 0 = égalité, NULL = inconnu
);
CREATE TABLE IF NOT EXISTS replay_teams (
    replay_id TEXT NOT NULL, side INTEGER NOT NULL, slot INTEGER NOT NULL,
    species_id TEXT NOT NULL, species TEXT, item TEXT, ability TEXT, nature TEXT, moves TEXT,
    full INTEGER NOT NULL DEFAULT 0, brought INTEGER NOT NULL DEFAULT 0, lead INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (replay_id, side, slot)
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, fetched_at TEXT NOT NULL, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS silph_snapshots (day TEXT NOT NULL, format TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (day, format));
CREATE INDEX IF NOT EXISTS idx_t_date ON tournaments(date);
CREATE INDEX IF NOT EXISTS idx_m_t ON matches(tournament_id);
CREATE INDEX IF NOT EXISTS idx_r_fmt ON replays(format, uploadtime);
"""


# --------------------------------------------------------------------------- utils
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_date(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def toid(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def species_key(name) -> str:
    """'Floette-Eternal' / 'floette-eternal' / 'Charizard-Mega-Y' -> 'floette-eternal' / 'charizard'."""
    s = str(name or "").strip()
    s = re.sub(r"-\*$", "", s)
    s = re.sub(r"-mega(-[xyz])?$", "", s, flags=re.I)
    s = s.lower().replace(" ", "-")
    return re.sub(r"[^a-z0-9-]", "", s)


def decamel(s: str) -> str:
    """'KowtowCleave' -> 'Kowtow Cleave' (noms compactés des open team sheets Showdown)."""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s or "").strip()


def sd_format_label(fmt: str) -> str:
    m = re.search(r"reg([a-z])([a-z])(?:bo3)?$", fmt or "")
    return f"{m.group(1).upper()}-{m.group(2).upper()}" if m else fmt


def connect(path: str) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=120)  # plusieurs sources peuvent écrire en parallèle
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(tournaments)")}
    for col in ("source", "url"):
        if col not in cols:
            con.execute(f"ALTER TABLE tournaments ADD COLUMN {col} TEXT")
    con.commit()
    return con


def regulation_for(d: datetime) -> str:
    reg = REGULATIONS[0][1]
    for start, name in REGULATIONS:
        if d.strftime("%Y-%m-%d") >= start:
            reg = name
    return reg


_REG_IN_NAME = re.compile(r"(?:\bM[-\s]?([A-E])\b)|(?:\bReg(?:ulation)?\.?\s*M?[-\s]?([A-E])\b)", re.I)


def effective_format(fmt, name, date_s):
    """Régulation réelle d'un tournoi Limitless.

    Limitless n'a pas encore de code « M-D » : les organisateurs choisissent « M-C » ou « CUSTOM ». On s'appuie
    donc sur le nom (« Reg M-D », « Champions-MD »…) et sur la date (régulation en vigueur ce jour-là).
    Renvoie None pour un format personnalisé sans indication (règles inconnues).
    """
    fmt = str(fmt or "").upper()
    d = parse_date(date_s)
    reg_d = regulation_for(d) if d else None
    m = _REG_IN_NAME.search(name or "")
    named = "M-" + (m.group(1) or m.group(2)).upper() if m else None
    if fmt.startswith("M-"):
        if named and named > fmt and (not reg_d or named <= reg_d):
            return named
        if reg_d and reg_d > fmt:
            return reg_d  # ex. tournoi « M-C » joué après le passage à M-D : Limitless n'a pas l'option M-D
        return fmt
    if fmt == "CUSTOM" and named and (not reg_d or named <= reg_d):
        return named
    return None if fmt == "CUSTOM" else fmt


def since_date(s: str | None) -> datetime:
    return parse_date((s or MC_START) + "T00:00:00+00:00")


# --------------------------------------------------------------------------- HTTP
class Api:
    """Client HTTP minimal : délai de politesse, retries avec backoff, timeouts."""

    def __init__(self, base: str, delay: float = 0.5, retries: int = 5, timeout: int = 30, headers=None):
        self.base, self.delay, self.retries, self.timeout = base, delay, retries, timeout
        self.base_delay, self._ok = delay, 0
        self.headers = {"User-Agent": "vgc-agg/2.0 (personal stats project)", "Accept": "application/json"}
        self.headers.update(headers or {})
        self._last = 0.0

    def _pace(self, headers):
        """Lit les en-têtes de quota (RateLimit-Remaining / Reset) et répartit les requêtes restantes
        jusqu'à la réinitialisation, pour ne jamais déclencher de 429."""
        h = {k.lower(): v for k, v in (headers or {}).items()}
        rem = h.get("x-ratelimit-remaining") or h.get("ratelimit-remaining")
        reset = h.get("x-ratelimit-reset") or h.get("ratelimit-reset")
        rl = h.get("ratelimit")  # format Limitless : '"50-in-5min"; r=49; t=300'
        if rl and rem is None:
            mr, mt = re.search(r"\br=(\d+)", rl), re.search(r"\bt=(\d+)", rl)
            if mr and mt:
                rem, reset = mr.group(1), mt.group(1)
        try:
            rem, reset = int(float(rem)), float(reset)
        except (TypeError, ValueError):
            return
        wait = reset - time.time() if reset > 1e9 else reset  # horodatage ou nombre de secondes
        if wait <= 0:
            return
        target = wait / max(rem, 1)
        if rem <= 1:
            log.info("Quota presque épuisé vers %s : pause de %.0fs", self.base, wait)
            time.sleep(min(wait, 600))
            self.delay = self.base_delay
        elif target > self.delay:
            self.delay = min(target, 30.0)

    def get_text(self, path: str):
        return self.get(path, raw=True)

    def get(self, path: str, params: dict | None = None, raw: bool = False):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        for attempt in range(self.retries):
            wait = self.delay - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=self.headers), timeout=self.timeout) as r:
                    body = r.read().decode("utf-8")
                    self._pace(r.headers)
                    self._ok += 1
                    if self._ok >= 50 and self.delay > self.base_delay:  # tout va bien : on réaccélère un peu
                        self.delay, self._ok = max(self.base_delay, self.delay * 0.8), 0
                    return body if raw else json.loads(body)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                if e.code in (429, 500, 502, 503, 504):
                    backoff = float(e.headers.get("Retry-After") or 2 ** (attempt + 1))
                    if e.code == 429:  # trop de requêtes : on espace durablement les suivantes
                        self.delay, self._ok = min(max(self.delay * 2, 1.0), 10.0), 0
                        log.info("Rythme réduit : une requête toutes les %.1fs vers %s", self.delay, self.base)
                    log.warning("HTTP %s sur %s, nouvel essai dans %.0fs", e.code, path, backoff)
                    time.sleep(backoff)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
                backoff = 2 ** (attempt + 1)
                log.warning("Erreur réseau (%s) sur %s, nouvel essai dans %ss", e, path, backoff)
                time.sleep(backoff)
        raise RuntimeError(f"Échec après {self.retries} essais : {url}")


# --------------------------------------------------------------------------- Limitless
def _team_list(decklist):
    if isinstance(decklist, list):
        return [p for p in decklist if isinstance(p, dict) and (p.get("id") or p.get("name"))]
    if isinstance(decklist, dict):
        for key in ("pokemon", "team"):
            if isinstance(decklist.get(key), list):
                return _team_list(decklist[key])
    return []


def store_tournament(con, t: dict, standings: list, pairings: list | None):
    tid = t["id"]
    with con:
        for table in ("entries", "team_members", "matches"):
            con.execute(f"DELETE FROM {table} WHERE tournament_id = ?", (tid,))
        has_teams = 0
        for s in standings or []:
            player = s.get("player")
            if not player:
                continue
            rec = s.get("record") or {}
            con.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?,?)",
                        (tid, player, s.get("placing"), rec.get("wins", 0), rec.get("losses", 0),
                         rec.get("ties", 0), s.get("drop")))
            team = _team_list(s.get("decklist"))
            has_teams |= bool(team)
            for slot, p in enumerate(team):
                con.execute("INSERT OR REPLACE INTO team_members VALUES (?,?,?,?,?,?,?,?,?,?)",
                            (tid, player, slot, species_key(p.get("id") or p.get("name")), p.get("name"),
                             p.get("item"), p.get("ability"), p.get("nature"), p.get("tera"),
                             json.dumps(p.get("attacks") or [])))
        for m in pairings or []:
            w = m.get("winner")
            con.execute("INSERT INTO matches VALUES (?,?,?,?,?,?)",
                        (tid, m.get("phase"), m.get("round"), m.get("player1"), m.get("player2"),
                         w if isinstance(w, str) else None))
        con.execute("INSERT OR REPLACE INTO tournaments (id, name, date, format, players, organizer_id, has_teams, fetched_at, source, url) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (tid, t.get("name"), t.get("date"), t.get("format"), t.get("players"), t.get("organizerId"),
                     int(has_teams), utcnow().isoformat(), t.get("source") or "limitless",
                     t.get("url") or f"https://play.limitlesstcg.com/tournament/{tid}/standings"))
    return has_teams


def sync_limitless(con, days, min_players, formats, refresh_days, page_size, max_pages, api: Api, since=None, deadline=None):
    now = utcnow()
    cutoff, settle = (since or now - timedelta(days=days)), now - timedelta(days=refresh_days)
    done = {r["id"]: parse_date(r["date"]) for r in con.execute("SELECT id, date FROM tournaments WHERE COALESCE(source, 'limitless') = 'limitless'")}
    new = updated = skipped = 0
    for page in range(1, max_pages + 1):
        if deadline is not None and time.monotonic() > deadline:
            log.info("[Limitless] temps alloué atteint : la suite au prochain passage.")
            break
        batch = api.get("/tournaments", {"game": "VGC", "limit": page_size, "page": page})
        if not batch:
            break
        in_window = 0
        for t in batch:
            d = parse_date(t.get("date"))
            if d is None or d < cutoff:
                continue
            in_window += 1
            if d > now:
                continue
            if (t.get("players") or 0) < min_players or (formats and t.get("format") not in formats):
                skipped += 1
                continue
            if t["id"] in done and done[t["id"]] and done[t["id"]] < settle:
                continue
            try:
                standings = api.get(f"/tournaments/{t['id']}/standings") or []
                has_teams = any(_team_list(s.get("decklist")) for s in standings)
                pairings = api.get(f"/tournaments/{t['id']}/pairings") if has_teams else None
                store_tournament(con, t, standings, pairings)
            except Exception as e:
                log.error("Tournoi %s ignoré : %s", t.get("id"), e)
                continue
            updated += t["id"] in done
            new += t["id"] not in done
            log.info("[Limitless] %s %s | %s | %s joueurs | équipes: %s", "MAJ" if t["id"] in done else "NEW",
                     (t.get("date") or "")[:10], t.get("name"), t.get("players"), "oui" if has_teams else "non")
            done[t["id"]] = d
        if in_window == 0:
            break
    log.info("[Limitless] terminé : %d nouveaux, %d mis à jour, %d ignorés (taille/format).", new, updated, skipped)


# --------------------------------------------------------------------------- Showdown
_IDENT = re.compile(r"(p[12])[a-d]?: (.+)")
_FROM_OF = re.compile(r"\[from\] (item|ability): ([^|]+)(?:\|\[of\] (p[12][a-d]?: [^|]+))?")


def parse_showteam(packed: str) -> list[dict]:
    sets = []
    for chunk in (packed or "").split("]"):
        f = chunk.split("|")
        if len(f) < 6:
            continue
        sets.append({"species": f[1] or f[0], "item": decamel(f[2]) or None, "ability": decamel(f[3]) or None,
                     "moves": [decamel(m) for m in f[4].split(",") if m], "nature": f[5] or None})
    return sets


def parse_replay(rep: dict) -> dict | None:
    """Extrait les 2 équipes d'un replay Showdown (team preview + infos révélées)."""
    lines = (rep.get("log") or "").split("\n")
    players, preview = {}, {"p1": [], "p2": []}
    nick: dict[tuple, str] = {}
    info = {"p1": {}, "p2": {}}
    order = {"p1": [], "p2": []}
    leads = {"p1": [], "p2": []}
    showteam: dict[str, list] = {}
    started, winner_name, tie = False, None, False

    def mon(side, key):
        return info[side].setdefault(key, {"moves": [], "item": None, "ability": None})

    def who(s):
        m = _IDENT.match((s or "").strip())
        if not m:
            return None
        key = nick.get((m.group(1), m.group(2)))
        return (m.group(1), key) if key else None

    for line in lines:
        p = line.split("|")
        if len(p) < 3:
            if len(p) == 2 and p[1] == "tie":
                tie = True
            continue
        cmd = p[1]
        if cmd == "player" and len(p) > 3 and p[3]:
            players[p[2]] = p[3]
        elif cmd == "poke" and p[2] in preview:
            preview[p[2]].append(p[3].split(",")[0])
        elif cmd in ("switch", "drag", "replace", "detailschange") and len(p) > 3:
            m = _IDENT.match(p[2])
            if m:
                side, key = m.group(1), species_key(p[3].split(",")[0])
                nick[(side, m.group(2))] = key
                if key not in order[side]:
                    order[side].append(key)
                if cmd == "switch" and not started and key not in leads[side]:
                    leads[side].append(key)
        elif cmd == "turn":
            started = True
        elif cmd == "move" and len(p) > 3:
            w = who(p[2])
            if w and "[from]" not in p[3]:
                mv = mon(*w)["moves"]
                if p[3] not in mv and p[3] != "Struggle":
                    mv.append(p[3])
        elif cmd == "-mega" and len(p) > 4:
            w = who(p[2])
            if w and p[4]:
                mon(*w)["item"] = p[4]
        elif cmd in ("-enditem", "-item") and len(p) > 3:
            w = who(p[2])
            if w and "[from] move:" not in line and not (cmd == "-item" and "[from]" in line and "Frisk" not in line):
                mon(*w)["item"] = p[3]
        elif cmd == "-ability" and len(p) > 3:
            w = who(p[2])
            if w and "[from]" not in line:
                mon(*w)["ability"] = p[3]
        elif cmd == "showteam":
            showteam[p[2]] = parse_showteam("|".join(p[3:]))
        elif cmd == "win":
            winner_name = p[2]
        if cmd not in ("-item", "-enditem", "-ability") and "[from] " in line:
            m = _FROM_OF.search(line)
            if m:
                w = who(m.group(3)) if m.group(3) else who(p[2])
                if w:
                    mon(*w)[m.group(1)] = m.group(2).strip()

    teams = {}
    for side in ("p1", "p2"):
        species = [species_key(s) for s in preview[side]] or order[side]
        if not species:
            return None
        names = {species_key(s): s for s in preview[side]}
        full_sets = {toid(s["species"]): s for s in showteam.get(side, [])}
        mons = []
        for key in dict.fromkeys(species):  # dédoublonne en gardant l'ordre
            fs = full_sets.get(toid(key))
            seen = info[side].get(key, {})
            mons.append({
                "id": key, "name": names.get(key) or key,
                "item": (fs or {}).get("item") or seen.get("item"),
                "ability": (fs or {}).get("ability") or seen.get("ability"),
                "nature": (fs or {}).get("nature"),
                "moves": (fs or {}).get("moves") or seen.get("moves") or [],
                "full": int(bool(fs)), "brought": int(key in order[side]), "lead": int(key in leads[side]),
            })
        teams[side] = mons
    if tie:
        winner = 0
    elif winner_name and winner_name == players.get("p1"):
        winner = 1
    elif winner_name and winner_name == players.get("p2"):
        winner = 2
    else:
        winner = None
    return {"teams": teams, "winner": winner}


def store_replay(con, meta: dict, parsed: dict):
    with con:
        con.execute("DELETE FROM replay_teams WHERE replay_id = ?", (meta["id"],))
        con.execute("INSERT OR REPLACE INTO replays VALUES (?,?,?,?,?)",
                    (meta["id"], meta["format"], meta["uploadtime"], meta.get("rating"), parsed["winner"]))
        for si, side in enumerate(("p1", "p2"), 1):
            for slot, m in enumerate(parsed["teams"][side]):
                con.execute("INSERT INTO replay_teams VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                            (meta["id"], si, slot, m["id"], m["name"], m["item"], m["ability"], m["nature"],
                             json.dumps(m["moves"]), m["full"], m["brought"], m["lead"]))


def _fetch_replays(ids, workers, delay):
    """Télécharge plusieurs replays en parallèle (chaque fil garde son propre délai de politesse)."""
    local = threading.local()

    def one(rid):
        if not hasattr(local, "api"):
            local.api = Api(SHOWDOWN_URL, delay=delay)
        try:
            return rid, local.api.get(f"/{rid}.json")
        except Exception as e:
            log.error("Replay %s ignoré : %s", rid, e)
            return rid, None
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        return list(ex.map(one, ids))


def sync_showdown(con, formats, days, min_rating, max_replays, api: Api, deadline=None, workers=5, delay=0.35, since=None,
                  recent_only=False):
    """Synchro incrémentale des replays, en deux passes pour avoir chaque nuit les données fraîches d'abord :

    passe 1 (tous les formats) : les nouveautés jusqu'au replay le plus récent déjà en base, puis les « trous »
    laissés par une synchro interrompue ; passe 2 (tous les formats) : le rattrapage vers le passé, ou un
    repassage complet si le filtre Elo a été abaissé. Les replays déjà en base ne sont jamais retéléchargés.
    Arrêt propre quand --time-budget est atteint : la position est notée et reprise au passage suivant.
    """
    cutoff = (since or utcnow() - timedelta(days=days)).timestamp()
    max_replays = max_replays or float("inf")  # 0 = pas de limite
    bot = re.compile(r"bot", re.I)
    out_of_time = lambda: deadline is not None and time.monotonic() > deadline
    # régulation la plus récente d'abord (M-D avant M-C)
    formats = sorted(formats, key=lambda f: (sd_format_label(f), f), reverse=True)

    st = {}
    for fmt in formats:
        known = {r[0] for r in con.execute("SELECT id FROM replays WHERE format = ?", (fmt,))}
        oldest, newest = con.execute("SELECT MIN(uploadtime), MAX(uploadtime) FROM replays WHERE format = ?", (fmt,)).fetchone()
        keys = {k: f"sd_{k}_{fmt}" for k in ("gaps", "rating", "rescan")}
        prev = kv_get(con, keys["rating"])[1]
        if prev is None and known:
            prev = 1300  # bases créées avant la v5 : synchro faite avec Elo ≥ 1300
        st[fmt] = {"known": known, "oldest": oldest, "newest": newest, "keys": keys, "prev": prev, "added": 0, "skipped": 0,
                   "gaps": [g for g in (kv_get(con, keys["gaps"])[1] or []) if g[1] and g[1] >= cutoff], "new_gaps": [],
                   "rescan": prev is not None and min_rating < prev, "rescan_pos": kv_get(con, keys["rescan"])[1], "rescan_done": False}

    def run(fmt, phase, start, stop_at):
        """Parcourt la recherche Showdown à partir de `start` vers le passé. Renvoie (terminé, position)."""
        S = st[fmt]
        before = start
        while True:
            if S["added"] >= max_replays or out_of_time():
                return False, before
            try:
                page = api.get("/search.json", {"format": fmt, **({"before": before} if before else {})}) or []
            except Exception as e:  # Showdown injoignable : on garde la position, la suite au prochain passage
                log.warning("[Showdown] %s indisponible (%s) : reprise au prochain passage.", fmt, e)
                S["failed"] = True
                return False, before
            if not page:
                return True, before
            batch, stop, todo = page[:50], False, []
            for r in batch:
                ut = r.get("uploadtime") or 0
                if ut < cutoff or (stop_at and ut <= stop_at):
                    stop = True
                    break
                if r["id"] in S["known"]:
                    S["skipped"] += 1
                    continue
                if (r.get("private") or r.get("password") or (r.get("rating") or 0) < min_rating
                        or any(bot.search(pl or "") for pl in r.get("players") or [])):
                    continue
                todo.append(r)
            meta = {r["id"]: r for r in todo}
            for rid, rep in _fetch_replays([r["id"] for r in todo], workers, delay):
                parsed = parse_replay(rep) if rep else None
                if parsed:
                    r = meta[rid]
                    store_replay(con, {"id": rid, "format": fmt, "uploadtime": r.get("uploadtime") or 0, "rating": r.get("rating")}, parsed)
                    S["known"].add(rid)
                    S["added"] += 1
            if todo:
                day = datetime.fromtimestamp(min(r.get("uploadtime") or 0 for r in batch), timezone.utc).strftime("%Y-%m-%d")
                log.info("[Showdown] %s (%s, jusqu'au %s) : %d ajoutés, %d déjà en base ignorés", fmt, phase, day, S["added"], S["skipped"])
            if stop or len(page) <= 50:
                return True, before
            nxt = min(r.get("uploadtime") or 0 for r in batch)
            if before and nxt >= before:
                log.warning("[Showdown] pagination bloquée sur %s, arrêt.", fmt)
                return True, before
            before = nxt

    # passe 1 : données fraîches de tous les formats
    for fmt in formats:
        S = st[fmt]
        tasks = [("nouveaux", None, S["newest"])] + [("trou", g[0], g[1]) for g in S["gaps"]]
        for i, (phase, start, stop_at) in enumerate(tasks):
            if out_of_time():
                S["new_gaps"] += [[t[1], t[2]] for t in tasks[i:] if t[0] == "trou"]
                break
            done, pos = run(fmt, phase, start, stop_at)
            if not done and stop_at and pos:
                S["new_gaps"].append([pos, stop_at])
            if S["newest"] is None:
                break  # format jamais synchronisé : « nouveaux » a parcouru toute la période
    # passe 2 : rattrapage historique / repassage complet (pas en mode rapide)
    for fmt in formats:
        S = st[fmt]
        if out_of_time() or recent_only:
            break
        if S["rescan"]:
            done, pos = run(fmt, "repassage", S["rescan_pos"], None)
            kv_put(con, S["keys"]["rescan"], None if done else pos)
            S["rescan_done"] = done
        elif S["oldest"] is not None:
            run(fmt, "historique", S["oldest"], None)
    # mémorisation
    for fmt in formats:
        S = st[fmt]
        kv_put(con, S["keys"]["gaps"], S["new_gaps"])
        if not S.get("failed") and (S["prev"] is None or (not recent_only and not S["rescan"] and min_rating <= S["prev"]) or S["rescan_done"]):
            kv_put(con, S["keys"]["rating"], min_rating)
        if S["added"] or S["known"]:
            log.info("[Showdown] %s : %d replays ajoutés, %d déjà en base ignorés%s.", fmt, S["added"], S["skipped"],
                     f", {len(S['new_gaps'])} zone(s) à compléter" if S["new_gaps"] else "")
    if out_of_time():
        log.info("[Showdown] temps alloué atteint : la suite au prochain passage (rien n'est retéléchargé).")


# --------------------------------------------------------------------------- Événements officiels (RK9 via pokedata.ovh)
_MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July", "August",
                                         "September", "October", "November", "December"], 1)}


def _event_dates(txt: str):
    """'October 31-November 1, 2026' -> (début, fin)."""
    year = int(re.findall(r"(\d{4})", txt)[-1])
    parts = re.findall(r"([A-Z][a-z]+)\s+(\d{1,2})|(?<=-)(\d{1,2})(?=,)", txt)
    month, days = None, []
    for mname, d1, d2 in parts:
        if mname:
            month = _MONTHS.get(mname, month)
            days.append((month, int(d1)))
        elif d2:
            days.append((month, int(d2)))
    start = datetime(year, *days[0], tzinfo=timezone.utc)
    end = datetime(year, *days[-1], tzinfo=timezone.utc) if len(days) > 1 else start
    if end < start:
        end = end.replace(year=year + 1)
    return start, end


OFFICIAL_FORMS = {**{}, ("Sinistcha", 1): "sinistcha", ("Poltchageist", 1): "poltchageist", ("Vivillon", None): "vivillon"}
_BRACKET = {"Female": "f", "Male": "", "Hisuian Form": "hisui", "Alolan Form": "alola", "Galarian Form": "galar", "Eternal Flower": "eternal",
            "Dusk Form": "dusk", "Midnight Form": "midnight", "Family of Four": "four", "Low Key Form": "low-key",
            "Small Size": "small", "Large Size": "large", "Super Size": "super", "Average Size": "",
            "Combat Breed": "paldea-combat", "Blaze Breed": "paldea-blaze", "Aqua Breed": "paldea-aqua", "Masterpiece Form": ""}


def official_species_key(dex, form, name: str) -> str:
    base = (name or "").split(" [")[0].strip()
    try:
        f = int(form or 0)
    except ValueError:
        f = 0
    k = OFFICIAL_FORMS.get((base, f)) or SILPH_FORMS.get((base, f))
    if k:
        return k
    m = re.search(r"\[(.+)\]", name or "")
    if not f or not m:
        return species_key(base)
    tag = m.group(1)
    if tag.endswith(" Rotom"):
        return "rotom-" + tag.split()[0].lower()
    suffix = _BRACKET.get(tag, re.sub(r"\s*(Form|Breed|Size|Style)$", "", tag).lower().replace(" ", "-"))
    return species_key(base + ("-" + suffix if suffix else ""))


def sync_official(con, since: datetime, api: Api, refresh_days: int = 2):
    """Regionals / Internationaux / Worlds : team lists complètes de tous les joueurs + toutes les rondes."""
    try:
        html = api.get_text("/")
    except Exception as e:
        log.warning("[Officiels] pokedata.ovh indisponible (%s).", e)
        return
    events = re.findall(r'<div class="tournament vg"[^>]*><div class="title">([^<]*)</div><div class="dates">([^<]*)</div>'
                        r'[\s\S]*?name="id" value="(\d+)"', html or "")
    known = {r["id"]: r["fetched_at"] for r in con.execute("SELECT id, fetched_at FROM tournaments WHERE source = 'pokedata'")}
    now, added = utcnow(), 0
    for title, dates, eid in events:
        try:
            start, end = _event_dates(dates)
        except Exception:
            continue
        if end < since or start > now:
            continue
        settled = end < now - timedelta(days=refresh_days)
        ids = {div: f"rk9-{eid}-{div[0]}" for div in ("Masters", "Senior", "Junior")}
        if settled and all(i in known for i in ids.values()):
            continue  # événement terminé et déjà en base
        try:
            roster = api.get(f"/RosterData/{eid}.json") or []
        except Exception as e:
            log.error("[Officiels] %s : roster illisible (%s)", title, e)
            continue
        teams = {}
        for p in roster:
            teams[(p.get("d"), p.get("n"), p.get("c"))] = p.get("tl") or []
        for div, tid in ids.items():
            if settled and tid in known:
                continue
            st = api.get(f"/standings/{eid}_{div}.json")
            players = ((st or {}).get("standings") or {}).get("players") or []
            if not players:
                continue
            rk9 = (st or {}).get("rk9id")
            standings, pairings = [], []
            for place, p in enumerate(players, 1):
                pid = str(p.get("i"))
                rec = p.get("s") or [0, 0, 0]
                tl = teams.get((div[0], p.get("n"), p.get("c"))) or []
                deck = [{"id": official_species_key(x[0], x[1], x[5]), "name": (x[5] or "").split(" [")[0], "nature": x[2],
                         "tera": x[3], "ability": x[4], "item": x[6], "attacks": x[7] or []} for x in tl if len(x) >= 8]
                standings.append({"player": pid, "placing": place, "record": {"wins": rec[0], "losses": rec[1], "ties": rec[2]},
                                  "drop": p.get("d"), "decklist": deck})
                for rd, r in enumerate(p.get("r") or [], 1):
                    opp, res = (r + [None, None])[:2]
                    if opp is None or opp == -1 or p.get("i") > opp:
                        continue  # bye, ou match déjà compté depuis l'autre joueur
                    winner = pid if res == 3 else str(opp) if res == 0 else None
                    pairings.append({"round": rd, "phase": 1, "player1": pid, "player2": str(opp), "winner": winner})
            t = {"id": tid, "name": f"{title}" + ("" if div == "Masters" else f" ({div})"), "date": start.isoformat(),
                 "format": regulation_for(start), "players": len(players), "source": "pokedata",
                 "url": f"https://rk9.gg/tournament/{rk9}" if rk9 else f"https://pokedata.ovh/standings2/{eid}"}
            has = store_tournament(con, t, standings, pairings)
            added += 1
            log.info("[Officiels] %s %s | %s | %d joueurs | équipes: %s", "MAJ" if tid in known else "NEW", start.strftime("%Y-%m-%d"),
                     t["name"], len(players), "oui" if has else "non")
    log.info("[Officiels] terminé : %d divisions ajoutées ou mises à jour.", added)


# --------------------------------------------------------------------------- Silph Scope (ladder in-game) + Pokédex
def kv_get(con, key):
    r = con.execute("SELECT fetched_at, value FROM kv WHERE key = ?", (key,)).fetchone()
    return (parse_date(r[0]), json.loads(r[1])) if r else (None, None)


def kv_put(con, key, value):
    with con:
        con.execute("INSERT OR REPLACE INTO kv VALUES (?,?,?)", (key, utcnow().isoformat(), json.dumps(value)))


def _stale(con, key, days):
    at, _ = kv_get(con, key)
    return at is None or at < utcnow() - timedelta(days=days)


def sync_silph(con, api: Api):
    """Stats du ladder classé in-game (Silph Scope) : 1 snapshot par jour, + attaques/objets (hebdo)."""
    try:
        d = api.get("/dexindex", {"format": "double"})
        if d and d.get("mons"):
            day = utcnow().strftime("%Y-%m-%d")
            with con:
                con.execute("INSERT OR REPLACE INTO silph_snapshots VALUES (?,?,?)", (day, "double", json.dumps(d)))
            kv_put(con, "silph_dexindex_double", d)
            log.info("[Silph] ladder in-game Doubles : %d Pokémon (snapshot du %s)", len(d["mons"]), day)
        for key, path in (("silph_moves", "/moves"), ("silph_items", "/items")):
            if _stale(con, key, 7):
                v = api.get(path)
                if v:
                    kv_put(con, key, v)
    except Exception as e:  # source optionnelle : ne bloque jamais la synchro
        log.warning("[Silph] indisponible (%s) — on garde les dernières données.", e)


MOVE_FLAGS = (("contact", 1), ("punch", 2), ("bite", 4), ("slicing", 8), ("pulse", 16), ("sound", 32), ("bullet", 128), ("wind", 256))


def sync_pokedex(con, api: Api):
    """Pokédex Showdown (types, stats, poids) + drapeaux des attaques (contact, poing…, multi-coups) pour le calc."""
    if _stale(con, "sd_pokedex3", 7):
        try:
            dex = api.get("/pokedex.json")
            if dex:
                slim = {k: {"num": v.get("num"), "name": v.get("name"), "types": v.get("types"), "w": v.get("weightkg"), "nfe": 1 if v.get("evos") else 0,
                            "bs": [v.get("baseStats", {}).get(s) for s in ("hp", "atk", "def", "spa", "spd", "spe")]}
                        for k, v in dex.items() if isinstance(v, dict) and (v.get("num") or 0) > 0}
                kv_put(con, "sd_pokedex", slim)
                kv_put(con, "sd_pokedex3", 1)
                log.info("[Pokédex] %d espèces (types, stats de base, poids).", len(slim))
        except Exception as e:
            log.warning("[Pokédex] indisponible (%s).", e)
    if _stale(con, "sd_moves2", 7):
        try:
            mv = api.get("/moves.json")
            if mv:
                flags, status = {}, {}
                for v in mv.values():
                    if not isinstance(v, dict) or not v.get("name"):
                        continue
                    if v.get("category") == "Status":  # Silph ne liste pas les capacités de statut (Protect, Perish Song…)
                        status[v["name"]] = [v.get("type"), v.get("accuracy") if v.get("accuracy") is not True else None,
                                             v.get("priority") or 0, v.get("shortDesc") or v.get("desc") or ""]
                        continue
                    fl = v.get("flags") or {}
                    mask = sum(b for f, b in MOVE_FLAGS if fl.get(f))
                    if v.get("secondary") or v.get("secondaries"):
                        mask |= 64
                    mh = v.get("multihit")
                    lo, hi = (mh if isinstance(mh, list) else [mh, mh]) if mh else (1, 1)
                    if mask or hi > 1:
                        flags[v["name"]] = [mask, lo, hi]
                kv_put(con, "sd_moves", flags)
                kv_put(con, "sd_moves_status", status)
                kv_put(con, "sd_moves2", 1)
                log.info("[Attaques] %d attaques offensives avec drapeaux (contact, poing, son…).", len(flags))
        except Exception as e:
            log.warning("[Attaques] drapeaux indisponibles (%s).", e)
    if _stale(con, "sd_itemspr", 7):
        # icônes d'objets : numéro dans la planche itemicons-sheet.png de Showdown (16 icônes de 24 px par ligne)
        try:
            txt = api.get_text("/items.js") or ""
            spr = {}
            for part in re.split(r'[{,]\w+:\{name:"', txt)[1:]:  # une entrée par objet (les sous-objets type fling:{…} gênent un découpage par accolades)
                name, k = part[:part.find('"')], re.search(r"\bspritenum:(\d+)", part)
                if name and k:
                    spr[name] = int(k.group(1))
            if spr:
                kv_put(con, "sd_itemspr", spr)
                log.info("[Objets] %d icônes d'objets.", len(spr))
        except Exception as e:
            log.warning("[Objets] icônes indisponibles (%s).", e)


# Formes Silph (nom, form) -> clé espèce style Showdown
SILPH_FORMS = {
    ("Indeedee", 1): "indeedee-f", ("Meowstic", 1): "meowstic-f", ("Basculegion", 1): "basculegion-f",
    ("Floette", 5): "floette-eternal", ("Arcanine", 1): "arcanine-hisui", ("Typhlosion", 1): "typhlosion-hisui",
    ("Samurott", 1): "samurott-hisui", ("Decidueye", 1): "decidueye-hisui", ("Goodra", 1): "goodra-hisui",
    ("Zoroark", 1): "zoroark-hisui", ("Avalugg", 1): "avalugg-hisui", ("Ninetales", 1): "ninetales-alola",
    ("Raichu", 1): "raichu-alola", ("Persian", 1): "persian-alola", ("Slowking", 1): "slowking-galar",
    ("Slowbro", 2): "slowbro-galar", ("Stunfisk", 1): "stunfisk-galar", ("Lycanroc", 1): "lycanroc-midnight",
    ("Lycanroc", 2): "lycanroc-dusk", ("Toxtricity", 1): "toxtricity-low-key", ("Maushold", 1): "maushold-four",
    ("Rotom", 1): "rotom-heat", ("Rotom", 2): "rotom-wash", ("Rotom", 3): "rotom-frost", ("Rotom", 4): "rotom-fan",
    ("Rotom", 5): "rotom-mow", ("Tauros", 1): "tauros-paldea-combat", ("Tauros", 2): "tauros-paldea-blaze",
    ("Tauros", 3): "tauros-paldea-aqua", ("Gourgeist", 1): "gourgeist-small", ("Gourgeist", 2): "gourgeist-large",
    ("Gourgeist", 3): "gourgeist-super",
}


def silph_key(m, by_num) -> str:
    k = SILPH_FORMS.get((m.get("name"), m.get("form")))
    if k:
        return k
    if not m.get("form"):
        return species_key(m.get("name"))
    cands = by_num.get(m.get("dex"), [])
    for exact in (True, False):  # même types + stats, puis mêmes types
        for name, types, bs in cands:
            if types == m.get("types") and (not exact or bs == m.get("base_stats")):
                return species_key(name)
    return species_key(m.get("name"))  # formes cosmétiques (Vivillon, Squawkabilly…)


# --------------------------------------------------------------------------- rapport
class Dict:
    """Interne des chaînes -> index, avec un nom d'affichage propre."""

    def __init__(self, keyfn=toid):
        self.keyfn, self.idx, self.names, self.nice = keyfn, {}, [], []

    def add(self, name, nice=True, key=None):
        if not name:
            return -1
        k = key or self.keyfn(name)
        if not k:
            return -1
        if k not in self.idx:
            self.idx[k] = len(self.names)
            self.names.append(name if nice else decamel(name))
            self.nice.append(nice)
        elif nice and not self.nice[self.idx[k]]:
            self.names[self.idx[k]], self.nice[self.idx[k]] = name, True
        return self.idx[k]


# forme déduite de l'objet quand la source ne précise pas la forme
FORM_BY_ITEM = {("floette", "Floettite"): "floette-eternal"}


def build_payload(con, days: int | None = None, all_formats: bool = False, since_s: str | None = None, sd_min_rating: int = 0,
                  sd_days: int | None = None, sd_unrated: bool = False, sd_min_rating_new: int = 1150) -> dict:
    since = utcnow() - timedelta(days=days) if days else since_date(since_s)
    sd_since = max(since, utcnow() - timedelta(days=sd_days)) if sd_days else since
    rids: list[str] = []
    SP, MV, IT, AB, NA, FM = Dict(species_key), Dict(), Dict(), Dict(), Dict(), Dict(lambda s: s)
    sp_keys: list[str] = []
    events, teams, games = [], [], []
    day = lambda d: int(d.timestamp() // 86400)

    def sp_idx(key, name, sd_name=False):
        i = SP.add(name, nice=sd_name, key=key)  # nom Showdown prioritaire (export compatible)
        if i == len(sp_keys):
            sp_keys.append(key)
        return i

    def mons_row(rows, full_default):
        out = []
        for m in rows:
            mvs = json.loads(m["moves"] or "[]")
            k = species_key(m["species_id"])
            k = FORM_BY_ITEM.get((k, m["item"]), k)  # ex. Limitless note parfois Floette-Eternal « floette »
            out.append([sp_idx(k, m["species"] or m["species_id"], sd_name=full_default is None),
                        IT.add(m["item"]), AB.add(m["ability"]), NA.add(m["nature"]),
                        [MV.add(x) for x in mvs if x],
                        1 if full_default == 1 else int(m["full"]),
                        # Showdown : bit 1 = lead, bit 2 = amené au combat (inconnu pour les tournois)
                        0 if full_default == 1 else int(m["lead"]) | (int(m["brought"]) << 1)])
        return out

    # Limitless
    tours = list(con.execute("SELECT * FROM tournaments WHERE has_teams = 1 AND date >= ? ORDER BY date",
                             (since.isoformat()[:19],)))
    for t in tours:
        # par défaut on ne garde que Pokémon Champions (M-A, M-B, M-C, M-D…) : Limitless liste aussi
        # des tournois Écarlate/Violet (SVI, SVF) et des formats personnalisés (CUSTOM)
        fmt_eff = effective_format(t["format"], t["name"], t["date"]) if (t["source"] or "limitless") == "limitless" else t["format"]
        if not all_formats and not str(fmt_eff or "").startswith("M-"):
            continue
        fmt_eff = fmt_eff or t["format"]
        d = parse_date(t["date"]) or since
        ev = len(events)
        events.append([t["name"], t["date"][:10], t["players"], t["id"], FM.add(fmt_eff),
                       1 if t["source"] == "pokedata" else 0, t["url"] or f"https://play.limitlesstcg.com/tournament/{t['id']}/standings"])
        members = defaultdict(list)
        for m in con.execute("SELECT * FROM team_members WHERE tournament_id = ? ORDER BY slot", (t["id"],)):
            members[m["player"]].append(m)
        pos = {}
        for e in con.execute("SELECT player, placing FROM entries WHERE tournament_id = ?", (t["id"],)):
            if members.get(e["player"]):
                pos[e["player"]] = len(teams)
                teams.append([0, ev, day(d), e["placing"] or 0, FM.add(fmt_eff), mons_row(members[e["player"]], 1)])
        for g in con.execute("SELECT player1, player2, winner FROM matches WHERE tournament_id = ? AND winner IS NOT NULL",
                             (t["id"],)):
            a, b = pos.get(g["player1"]), pos.get(g["player2"])
            if a is not None and b is not None and g["winner"] in (g["player1"], g["player2"]):
                games.append([a, b, 0 if g["winner"] == g["player1"] else 1])

    # Showdown
    # Showdown : tout est en base, mais le rapport ne garde que les parties au-dessus de --sd-min-rating
    # (et les parties sans classement Elo, souvent des tournois) pour rester léger sur téléphone
    # parties non classées : seulement les tournois Smogon (« smogtours ») par défaut, les autres sont surtout
    # des défis amicaux en Bo3 (très nombreux) ; --sd-unrated pour toutes les inclure
    unrated = "COALESCE(rating, 0) = 0" if sd_unrated else "(COALESCE(rating, 0) = 0 AND id LIKE 'smogtours-%')"
    # nouvelle régulation (moins de 30 jours) : le ladder vient d'être remis à zéro, presque personne n'est encore
    # au-dessus de 1400 -> seuil plus bas (--sd-min-rating-new) pour ses parties
    reg_start = datetime.strptime(REGULATIONS[-1][0], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    new_ts = reg_start.timestamp() if utcnow() - reg_start < timedelta(days=30) else float("inf")
    new_tag = "reg" + REGULATIONS[-1][1].replace("-", "").lower()  # « regmd »
    lo_rating = min(sd_min_rating, sd_min_rating_new) if new_ts != float("inf") else sd_min_rating
    cond = f"uploadtime >= ? AND ({unrated} OR rating >= ?)"
    reps = [r for r in con.execute(f"SELECT * FROM replays WHERE {cond} ORDER BY uploadtime", (sd_since.timestamp(), lo_rating))
            if not r["rating"] or r["rating"] >= (sd_min_rating_new if r["uploadtime"] >= new_ts and new_tag in (r["format"] or "") else sd_min_rating)]
    rt = defaultdict(lambda: defaultdict(list))
    for m in con.execute("SELECT rt.* FROM replay_teams rt JOIN replays r ON r.id = rt.replay_id "
                         "WHERE r.uploadtime >= ? AND (" + unrated.replace("rating", "r.rating").replace("id LIKE", "r.id LIKE") + " OR r.rating >= ?) ORDER BY rt.slot",
                         (sd_since.timestamp(), lo_rating)):
        rt[m["replay_id"]][m["side"]].append(m)
    for r in reps:
        sides = rt.get(r["id"])
        if not sides or not sides.get(1) or not sides.get(2):
            continue
        d = day(datetime.fromtimestamp(r["uploadtime"], timezone.utc))
        f = FM.add(sd_format_label(r["format"]))
        a = len(teams)
        rids.append(r["id"])  # l'identifiant du replay n'est stocké qu'une fois (les 2 équipes y renvoient)
        teams.append([1, len(rids) - 1, d, r["rating"] or 0, f, mons_row(sides[1], None)])
        teams.append([1, len(rids) - 1, d, r["rating"] or 0, f, mons_row(sides[2], None)])
        if r["winner"] in (1, 2):
            games.append([a, a + 1, 0 if r["winner"] == 1 else 1])

    # Pokédex (types, stats) + ladder in-game (Silph)
    _, dex = kv_get(con, "sd_pokedex")
    dex = dex or {}
    by_key = {species_key(v["name"]): v for v in dex.values() if v.get("name")}
    by_num = defaultdict(list)
    for v in dex.values():
        by_num[v["num"]].append((v["name"], v["types"], v["bs"]))
    at, silph = kv_get(con, "silph_dexindex_double")
    _, silph_moves = kv_get(con, "silph_moves")
    _, silph_items = kv_get(con, "silph_items")
    ingame, types, stats = [], {}, {}
    if silph and silph.get("mons"):
        keys = [silph_key(m, by_num) for m in silph["mons"]]
        idx = [sp_idx(k, (by_key.get(k) or {}).get("name") or m["name"], sd_name=k in by_key)
               for k, m in zip(keys, silph["mons"])]
        dex_first = {}
        for i, m in zip(idx, silph["mons"]):
            dex_first.setdefault(m["dex"], i)
            types[i], stats[i] = m.get("types"), m.get("base_stats")
        conv = lambda nums: [dex_first[n] for n in nums or [] if n in dex_first]
        pairs = lambda lst: [[x.get("n"), x.get("p")] for x in lst or []]
        for i, m in zip(idx, silph["mons"]):
            ingame.append({"s": i, "r": m.get("rank"), "rd": m.get("rank_delta"), "new": m.get("is_new"),
                           "it": pairs(m.get("items")), "mv": pairs(m.get("moves")), "ab": pairs(m.get("abilities")),
                           "na": pairs(m.get("natures")), "spr": pairs(m.get("spreads")),
                           "mates": conv(m.get("mates")), "ctr": conv(m.get("counters")), "beats": conv(m.get("beats")),
                           "mega": [[x.get("label"), x.get("stone"), x.get("types"), x.get("stats"), x.get("ability")]
                                    for x in m.get("mega") or []]})
    weights = [(by_key.get(k) or {}).get("w") for k in sp_keys]
    nfe = [(by_key.get(k) or {}).get("nfe", 0) for k in sp_keys]  # peut encore évoluer (Évoluroc)
    _, mvflags = kv_get(con, "sd_moves")
    for i, k in enumerate(sp_keys):  # types/stats des espèces absentes du ladder
        if i not in types and k in by_key:
            types[i], stats[i] = by_key[k]["types"], by_key[k]["bs"]
    mvinfo = {m["name"]: [m.get("mtype"), m.get("cat"), m.get("power"), m.get("acc"), m.get("pri"), m.get("desc"),
                          int(bool(m.get("spread")))]
              for m in silph_moves or [] if m.get("name")}
    _, status_mv = kv_get(con, "sd_moves_status")
    for name, (typ, acc, pri, desc) in (status_mv or {}).items():
        mvinfo.setdefault(name, [typ, "Status", 0, acc, pri, desc, 0])

    return {
        "rid": rids,
        "ingame": {"at": at.strftime("%Y-%m-%d %H:%M UTC") if at else None, "mons": ingame},
        "spt": [types.get(i) for i in range(len(sp_keys))], "sps": [stats.get(i) for i in range(len(sp_keys))],
        "mvinfo": mvinfo, "mvf": mvflags or {}, "spw": weights, "spnfe": nfe, "itspr": (kv_get(con, "sd_itemspr")[1] or {}), "items": [[x.get("name"), x.get("desc")] for x in (silph_items or {}).get("items", [])],
        "meta": {"generated": utcnow().strftime("%Y-%m-%d %H:%M UTC"), "days": days or (utcnow() - since).days + 1,
                 "since": since.strftime("%Y-%m-%d"), "sdSince": sd_since.strftime("%Y-%m-%d"), "sdMinRating": sd_min_rating, "sdMinRatingNew": sd_min_rating_new if new_ts != float("inf") else None, "newReg": REGULATIONS[-1][1],
                 "maxDay": max((t[2] for t in teams), default=day(utcnow()))},
        "sp": [[k, n] for k, n in zip(sp_keys, SP.names)], "mv": MV.names, "it": IT.names, "ab": AB.names,
        "na": NA.names, "fm": FM.names, "ev": events, "teams": teams, "games": games,
    }



# --------------------------------------------------------------------------- Données pour le coach IA (VGC Coach)
def build_coach(data: dict, recent_days: int = 30):
    """Résumé compact des données (Markdown lisible + JSON détaillé) pour un assistant IA.

    Par régulation : usage, win rate, sets complets (objets, attaques, talents, natures), duos et trios,
    meilleures équipes de tournoi (pastes), ladder in-game (Silph : rang, spreads de Stat Points)."""
    SPN = [n for _, n in data["sp"]]
    IT, MV, AB, NA, FMN = data["it"], data["mv"], data["ab"], data["na"], data["fm"]
    teams, games, ev = data["teams"], data["games"], data["ev"]
    W, L = [0] * len(teams), [0] * len(teams)
    for a, b, w in games:
        if w == 0:
            W[a] += 1; L[b] += 1
        else:
            W[b] += 1; L[a] += 1
    max_day = data["meta"]["maxDay"]
    wr = lambda w, l: round(100 * w / (w + l), 1) if w + l else None
    pct = lambda c, n: round(100 * c / n, 1) if n else 0
    name = lambda arr, i: arr[i] if 0 <= i < len(arr) else None

    def summarize(idx):
        n = len(idx)
        use, sets = defaultdict(lambda: [0, 0, 0]), defaultdict(lambda: {"n": 0, "it": Counter(), "mv": Counter(), "ab": Counter(), "na": Counter()})
        pairs, trios = defaultdict(lambda: [0, 0, 0]), defaultdict(lambda: [0, 0, 0])
        for i in idx:
            t = teams[i]
            sps = sorted({m[0] for m in t[5]})
            for m in t[5]:
                u = use[m[0]]; u[0] += 1; u[1] += W[i]; u[2] += L[i]
                if m[5]:
                    st = sets[m[0]]; st["n"] += 1
                    for k, v in (("it", m[1]), ("ab", m[2]), ("na", m[3])):
                        if v >= 0:
                            st[k][v] += 1
                    st["mv"].update(m[4])
            for x in combinations(sps, 2):
                c = pairs[x]; c[0] += 1; c[1] += W[i]; c[2] += L[i]
            for x in combinations(sps, 3):
                c = trios[x]; c[0] += 1; c[1] += W[i]; c[2] += L[i]
        mons = []
        for sp, (c, w, l) in sorted(use.items(), key=lambda kv: -kv[1][0])[:80]:
            st = sets.get(sp)
            top = lambda cnt, arr, k: [[name(arr, x), pct(v, st["n"])] for x, v in cnt.most_common(k)] if st and st["n"] else []
            mons.append({"pokemon": SPN[sp], "usage": pct(c, n), "teams": c, "wins": w, "losses": l, "winrate": wr(w, l),
                         "full_sets": st["n"] if st else 0, "items": top(st["it"], IT, 5) if st else [],
                         "moves": top(st["mv"], MV, 8) if st else [], "abilities": top(st["ab"], AB, 3) if st else [],
                         "natures": top(st["na"], NA, 4) if st else []})
        core = lambda d, k, mn: [{"pokemon": [SPN[x] for x in key], "teams": c, "usage": pct(c, n), "winrate": wr(w, l)}
                                 for key, (c, w, l) in sorted(d.items(), key=lambda kv: -kv[1][0]) if c >= mn][:k]
        return {"teams": n, "pokemon": mons, "pairs": core(pairs, 40, 5), "trios": core(trios, 25, 5)}

    def paste(t):
        out = []
        for m in t[5]:
            head = SPN[m[0]] + (f" @ {name(IT, m[1])}" if m[1] >= 0 else "")
            lines = [head] + ([f"Ability: {name(AB, m[2])}"] if m[2] >= 0 else []) + ["Level: 50"] \
                + ([f"{name(NA, m[3])} Nature"] if m[3] >= 0 else []) + [f"- {name(MV, x)}" for x in m[4]]
            out.append("\n".join(lines))
        return "\n\n".join(out)

    regs = {}
    for f, label in enumerate(FMN):
        all_i = [i for i, t in enumerate(teams) if t[4] == f]
        if not all_i:
            continue
        rec_i = [i for i in all_i if teams[i][2] >= max_day - recent_days]
        tour_i = [i for i in all_i if teams[i][0] == 0]
        # meilleures équipes : top 8 des tournois d'au moins 16 joueurs, les plus récents d'abord
        best = [i for i in tour_i if teams[i][3] and teams[i][3] <= 8 and (ev[teams[i][1]][2] or 0) >= 16]
        best.sort(key=lambda i: (-teams[i][2], teams[i][3]))
        top_teams = [{"event": ev[teams[i][1]][0], "date": ev[teams[i][1]][1], "players": ev[teams[i][1]][2],
                      "official": bool(ev[teams[i][1]][5]), "placing": teams[i][3], "record": f"{W[i]}-{L[i]}",
                      "url": ev[teams[i][1]][6], "pokemon": [SPN[m[0]] for m in teams[i][5]], "paste": paste(teams[i])} for i in best[:40]]
        regs[label] = {"all": summarize(all_i), "recent": summarize(rec_i) if rec_i and len(rec_i) < len(all_i) else None,
                       "sources": {"tournaments": sum(1 for i in all_i if teams[i][0] == 0), "showdown": sum(1 for i in all_i if teams[i][0] == 1),
                                   "events": len({teams[i][1] for i in tour_i})},
                       "first_day": str(date.fromordinal(date(1970, 1, 1).toordinal() + min(teams[i][2] for i in all_i))),
                       "top_teams": top_teams}
    ladder = []
    for g in data["ingame"]["mons"][:80]:
        ladder.append({"rank": g["r"], "pokemon": SPN[g["s"]], "rank_change": g.get("rd"), "items": g["it"][:4], "moves": g["mv"][:8],
                       "abilities": g["ab"][:3], "natures": g["na"][:3], "stat_point_spreads": g["spr"][:4],
                       "megas": [x[0] for x in g.get("mega") or []]})
    ladder.sort(key=lambda x: x["rank"] or 999)
    meta = {"generated": data["meta"]["generated"], "data_since": data["meta"]["since"], "showdown_since": data["meta"]["sdSince"],
            "showdown_min_elo": data["meta"]["sdMinRating"], "showdown_min_elo_new_regulation": data["meta"].get("sdMinRatingNew"),
            "current_regulation": REGULATIONS[-1][1], "current_regulation_start": REGULATIONS[-1][0],
            "ladder_snapshot": data["ingame"]["at"], "recent_days": recent_days,
            "notes": ["usage = % des équipes de la régulation qui contiennent le Pokémon",
                      "winrate = victoires/défaites des équipes qui le contiennent (matchs de tournoi + replays Showdown)",
                      "les sets (objets, attaques, talents, natures) ne comptent que les sets complets (tournois, open team sheets)",
                      "Stat Points : seul le ladder in-game (Silph Scope) les publie ; 1 SP = +1 stat au niveau 50, 66 au total, 32 max par stat"]}
    js = {"meta": meta, "regulations": regs, "ingame_ladder": ladder}

    # ----- Markdown
    o = [f"# Données méta Pokémon Champions (VGC doubles)", "",
         f"Générées le {meta['generated']} par l'agrégateur personnel (Limitless, événements officiels RK9, replays Showdown, ladder in-game Silph Scope).",
         f"Régulation en cours : **{meta['current_regulation']}** depuis le {meta['current_regulation_start']}. "
         f"Showdown : Elo ≥ {meta['showdown_min_elo']}" + (f" (≥ {meta['showdown_min_elo_new_regulation']} pour la nouvelle régulation)" if meta["showdown_min_elo_new_regulation"] else "")
         + f", depuis le {meta['showdown_since']}.", ""] + [f"- {x}" for x in meta["notes"]] + [""]
    order = sorted(regs, key=lambda k: k != meta["current_regulation"])
    for label in order:
        R = regs[label]; cur = label == meta["current_regulation"]
        S = R["all"]
        o += [f"## Régulation {label}" + (" (en cours)" if cur else ""), "",
              f"{S['teams']} équipes depuis le {R['first_day']} : {R['sources']['tournaments']} de tournois ({R['sources']['events']} événements), {R['sources']['showdown']} de Showdown.", ""]
        k = 50 if cur else 25
        o += [f"### Usage et sets ({label})", "", "| # | Pokémon | Usage | WR | Objets | Attaques | Talent | Nature |", "|---|---|---|---|---|---|---|---|"]
        f2 = lambda lst, k: ", ".join(f"{a} {b:.0f}%" for a, b in lst[:k]) or "–"
        for j, m in enumerate(S["pokemon"][:k], 1):
            o.append(f"| {j} | {m['pokemon']} | {m['usage']}% | {m['winrate'] if m['winrate'] is not None else '–'}% | {f2(m['items'], 3)} | {f2(m['moves'], 6)} | {f2(m['abilities'], 1)} | {f2(m['natures'], 2)} |")
        o += ["", f"### Duos les plus joués ({label})", "", "| Duo | Équipes | Usage | WR |", "|---|---|---|---|"]
        o += [f"| {' + '.join(c['pokemon'])} | {c['teams']} | {c['usage']}% | {c['winrate']}% |" for c in S["pairs"][:25 if cur else 12]]
        o += ["", f"### Trios les plus joués ({label})", "", "| Trio | Équipes | Usage | WR |", "|---|---|---|---|"]
        o += [f"| {' + '.join(c['pokemon'])} | {c['teams']} | {c['usage']}% | {c['winrate']}% |" for c in S["trios"][:15 if cur else 8]]
        if R["top_teams"]:
            o += ["", f"### Équipes du top 8 récentes ({label}, tournois ≥ 16 joueurs)", ""]
            for t in R["top_teams"][:20 if cur else 8]:
                o.append(f"- #{t['placing']}/{t['players']} {t['event']} ({t['date']}{', officiel' if t['official'] else ''}, {t['record']}) : {' / '.join(t['pokemon'])}")
        o.append("")
    if ladder:
        o += [f"## Ladder classé in-game (Doubles, capturé le {meta['ladder_snapshot']})", "",
              "| Rang | Pokémon | Objet | Attaques | Nature | Spread (SP) |", "|---|---|---|---|---|---|"]
        for g in ladder[:40]:
            pr = lambda lst, k=1: ", ".join(f"{a} {b:.0f}%" for a, b in (lst or [])[:k]) or "–"
            o.append(f"| {g['rank']} | {g['pokemon']}{' (Méga possible)' if g['megas'] else ''} | {pr(g['items'])} | {pr(g['moves'], 5)} | {pr(g['natures'])} | {pr(g['stat_point_spreads'])} |")
        o.append("")
    o += ["Détail complet (tous les Pokémon, pastes des équipes, sets du ladder) : coach.json, à côté de ce fichier."]
    return "\n".join(o), js


# --------------------------------------------------------------------------- CLI
def cmd_sync(a):
    con = connect(a.db)
    deadline = time.monotonic() + a.time_budget * 60 if a.time_budget else None
    since = None if a.days else since_date(a.since)
    days = a.days or (utcnow() - since_date(a.since)).days + 1
    recent = bool(a.recent_days)
    if recent:
        # mode rapide : on ne regarde que les derniers jours (pas de rattrapage de l'historique)
        since = max(since or since_date(a.since), utcnow() - timedelta(days=a.recent_days))
        days = a.recent_days
        log.info("Mode rapide : données des %d derniers jours seulement (le rattrapage se fait en mode complet).", a.recent_days)
    lim_thread = None
    if a.only in (None, "limitless"):
        # Limitless autorise 50 requêtes / 5 min : sa synchro tourne en parallèle des autres sources
        def run_limitless():
            c2 = connect(a.db)
            try:
                lim = Api(LIMITLESS_URL, delay=max(a.delay, 1.0), headers={"X-Access-Key": API_KEY} if API_KEY else None)
                sync_limitless(c2, days, a.min_players, set(a.format) if a.format else None,
                               a.refresh_days, a.page_size, a.max_pages, lim, since=since, deadline=deadline)
            except Exception as e:
                log.error("[Limitless] arrêt : %s", e)
            finally:
                c2.close()
        lim_thread = threading.Thread(target=run_limitless, name="limitless")
        lim_thread.start()
    if a.only in (None, "officiels"):
        sync_official(con, since or since_date(a.since), Api(POKEDATA_URL, delay=1.0))
    if a.only in (None, "silph"):
        sync_pokedex(con, Api(SD_DATA_URL, delay=0.5))
        sync_silph(con, Api(SILPH_URL, delay=1.0))
    if a.only in (None, "showdown"):
        sd = Api(SHOWDOWN_URL, delay=max(a.delay, 0.35))
        sync_showdown(con, a.sd_format or sd_candidates(a.sd_reg or DEFAULT_SD_REGS), days, a.min_rating, a.max_replays, sd,
                      deadline=deadline, workers=a.workers, delay=max(a.delay, 0.35), since=since, recent_only=recent)
    if lim_thread:
        lim_thread.join()
    con.close()


def cmd_report(a):
    con = connect(a.db)
    data = build_payload(con, a.days, a.all_formats, a.since, a.sd_min_rating, a.sd_days, a.sd_unrated, a.sd_min_rating_new)
    if not data["teams"]:
        sys.exit("Aucune équipe en base pour cette période. Lance d'abord `sync`.")
    tpl = Path(__file__).with_name("report_template.html").read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    Path(a.out).write_text(tpl.replace("/*__DATA__*/null", payload), encoding="utf-8")
    n_sd = sum(1 for t in data["teams"] if t[0] == 1)
    log.info("Rapport écrit : %s — %d équipes (%d Limitless, %d Showdown), %d matchs, %.1f Mo",
             a.out, len(data["teams"]), len(data["teams"]) - n_sd, n_sd, len(data["games"]),
             Path(a.out).stat().st_size / 1e6)
    md, js = build_coach(data)
    out_dir = Path(a.out).parent
    (out_dir / "coach.md").write_text(md, encoding="utf-8")
    (out_dir / "coach.json").write_text(json.dumps(js, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log.info("Données coach écrites : coach.md (%.0f Ko), coach.json (%.0f Ko)",
             (out_dir / "coach.md").stat().st_size / 1e3, (out_dir / "coach.json").stat().st_size / 1e3)
    if Path(a.out).stat().st_size > 25e6:
        log.warning("Rapport lourd (%.0f Mo) : il sera lent sur téléphone. Augmente --sd-min-rating ou réduis --sd-days.",
                    Path(a.out).stat().st_size / 1e6)


def cmd_stats(a):
    con = connect(a.db)
    n_t = con.execute("SELECT COUNT(*), COALESCE(SUM(has_teams),0) FROM tournaments").fetchone()
    n_r = con.execute("SELECT COUNT(*) FROM replays").fetchone()[0]
    print(f"Limitless : {n_t[0]} tournois ({n_t[1]} avec équipes)")
    print(f"Showdown  : {n_r} replays")
    at, d = kv_get(con, "silph_dexindex_double")
    print(f"Silph     : {len((d or {}).get('mons', []))} Pokémon du ladder in-game" + (f" (capturé le {at:%Y-%m-%d})" if at else ""))
    for r in con.execute("SELECT format, COUNT(*) n, MIN(uploadtime) a, MAX(uploadtime) b FROM replays GROUP BY format"):
        f = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")
        print(f"   {r['format']}: {r['n']} ({f(r['a'])} → {f(r['b'])})")


def main(argv=None):
    p = argparse.ArgumentParser(description="Agrégateur VGC / Pokémon Champions (Limitless + Showdown)")
    p.add_argument("--db", default="vgc.db")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sync", help="télécharge les nouvelles données")
    s.add_argument("--only", choices=["limitless", "officiels", "showdown", "silph"], help="une seule source")
    s.add_argument("--since", default=MC_START, help=f"récupérer tout depuis cette date (défaut {MC_START}, début de M-C)")
    s.add_argument("--days", type=int, default=None, help="alternative à --since : fenêtre en jours")
    s.add_argument("--recent-days", type=int, default=None,
                   help="mode rapide : ne regarder que les N derniers jours (pas de rattrapage historique)")
    s.add_argument("--min-players", type=int, default=4, help="Limitless : taille mini des tournois (défaut 4)")
    s.add_argument("--format", action="append", help="Limitless : ex. M-C (répétable, défaut tous)")
    s.add_argument("--refresh-days", type=int, default=3)
    s.add_argument("--page-size", type=int, default=50)
    s.add_argument("--max-pages", type=int, default=400)
    s.add_argument("--sd-reg", action="append",
                   help=f"Showdown : régulation à suivre, ex. md (répétable). Défaut : {', '.join(DEFAULT_SD_REGS)}")
    s.add_argument("--sd-format", action="append", help="Showdown : format exact (remplace --sd-reg)")
    s.add_argument("--min-rating", type=int, default=0, help="Showdown : rating mini à stocker (défaut 0 = tout, bots exclus)")
    s.add_argument("--max-replays", type=int, default=0, help="Showdown : max par format et par lancement (0 = sans limite)")
    s.add_argument("--delay", type=float, default=0.5, help="secondes entre requêtes")
    s.add_argument("--time-budget", type=float, default=None, help="minutes max pour la synchro Showdown (reprise au passage suivant)")
    s.add_argument("--workers", type=int, default=5, help="Showdown : téléchargements en parallèle (défaut 5)")
    s.set_defaults(func=cmd_sync)

    r = sub.add_parser("report", help="rapport HTML interactif")
    r.add_argument("--since", default=MC_START, help=f"données incluses depuis cette date (défaut {MC_START})")
    r.add_argument("--days", type=int, default=None, help="alternative à --since : derniers N jours")
    r.add_argument("--sd-min-rating", type=int, default=1400, help="Showdown : Elo mini inclus dans le rapport (défaut 1400)")
    r.add_argument("--sd-min-rating-new", type=int, default=1150,
                   help="Showdown : Elo mini pendant les 30 premiers jours d'une régulation, le temps que le ladder se remplisse (défaut 1150)")
    r.add_argument("--sd-unrated", action="store_true", help="Showdown : inclure toutes les parties non classées (défis Bo3…), pas seulement les tournois Smogon")
    r.add_argument("--sd-days", type=int, default=30, help="Showdown : derniers N jours inclus dans le rapport (défaut 30 ; 0 = toute la période)")
    r.add_argument("--out", default="report.html")
    r.add_argument("--all-formats", action="store_true", help="inclure aussi les formats hors Champions (SVI, SVF, CUSTOM…)")
    r.set_defaults(func=cmd_report)

    st = sub.add_parser("stats", help="état de la base")
    st.set_defaults(func=cmd_stats)

    a = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    a.func(a)


if __name__ == "__main__":
    main()
