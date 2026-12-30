"""
Parser générique pour les exports XML Sportscode (Hudl Sportscode / Focus X2).

Ce module ne suppose rien de figé sur les noms de codes utilisés par l'analyste :
il détecte automatiquement les codes numérotés du type "<n> - <Catégorie> <Côté>"
(ex: "21 - Plaquage Nice", "43 - Mêlées Adverse", "22 - Duels aériens") et classe
tout le reste (surnoms de joueurs, marqueurs type STOP) comme des "tags" séparés.
"""
import math
import pickle
import re
import copy
import functools
import hashlib
import statistics
import threading
import unicodedata
import xml.etree.ElementTree as ET
from collections import defaultdict, Counter
from datetime import datetime, timedelta


# Mémo par requête : certains résultats ne dépendent que de la liste d'instances et sont redemandés
# des centaines de fois pendant un même affichage (adversaire détecté, liste des joueurs).
# Un mémo par fil d'exécution, vidé à la fin de chaque requête (voir app.py), qui garde une
# référence à la liste pour qu'aucune adresse mémoire ne puisse être réutilisée par une autre.
_memo_local = threading.local()


def _memo_instances(nom, instances, calcul):
    if not isinstance(instances, list):
        return calcul()
    memo = getattr(_memo_local, "d", None)
    if memo is None:
        memo = _memo_local.d = {}
    cle = (nom, id(instances), len(instances))
    hit = memo.get(cle)
    if hit is not None and hit[0] is instances:
        return hit[1]
    val = calcul()
    if len(memo) >= 64:
        memo.clear()
    memo[cle] = (instances, val)
    return val


def vider_memos():
    _memo_local.d = {}


# ---------------------------------------------------------------------------------------------
# Mémo PAR CONTENU, entre requêtes (et, si app.py le branche, entre redémarrages).
#
# Les gros calculs d'un match (tableaux joueurs, bilans, zone gold, touches, discipline...) ne
# dépendent que du contenu du match et de leurs arguments. app.py marque la liste d'instances d'un
# match chargé depuis la base avec l'empreinte de son contenu (marquer_contenu) ; tant que cette
# empreinte est la même, le résultat est relu au lieu d'être recalculé. Toute modification du match
# change l'empreinte, donc rien de périmé ne peut être servi. Une liste filtrée, copiée ou modifiée
# n'a pas les marqueurs (premier/dernier élément + longueur) : elle est calculée normalement.
_STORE = {}                        # clé -> octets (pickle de (valeur,))
_STORE_LOCK = threading.Lock()
_STORE_MAX = 4000
STORE_BRANCHEMENT = {"get": None, "set": None}   # branchés par app.py (persistance en base)


class ListeMarquee(list):
    """Liste d'instances portant l'empreinte de son contenu. L'empreinte est portée par la liste
    elle-même (jamais par les instances, partagées entre listes) et ne survit à aucune copie,
    tranche, filtre ou modification : une liste dérivée est donc toujours calculée normalement."""
    __slots__ = ("cle", "n")

    def __copy__(self):
        return list(self)

    def __deepcopy__(self, memo):
        return copy.deepcopy(list(self), memo)

    def __reduce_ex__(self, protocol):
        return (list, (list(self),))


def marquer_contenu(instances, cle):
    """Renvoie la liste marquée avec l'empreinte du contenu (ou la liste telle quelle sans empreinte)."""
    if isinstance(instances, list) and instances and cle:
        marquee = ListeMarquee(instances)
        marquee.cle = cle
        marquee.n = len(marquee)
        return marquee
    return instances


def _cle_contenu(instances):
    if type(instances) is ListeMarquee and len(instances) == instances.n:
        return instances.cle
    return None


def combiner_instances(matchs):
    """Instances de plusieurs matchs mises bout à bout. Si chaque match porte l'empreinte de son contenu
    (clé « _cle_row » posée par app.py), la liste obtenue porte celle de l'ensemble (ordre compris) :
    ses gros calculs sont gardés et changent dès qu'un seul des matchs change."""
    combinees = [i for m in matchs for i in m["instances"]]
    cles = [m.get("_cle_row") for m in matchs]
    if matchs and all(cles):
        emp = hashlib.md5("|".join("%s:%s" % (m.get("id"), c) for m, c in zip(matchs, cles)).encode("utf-8")).hexdigest()
        return marquer_contenu(combinees, "saison-" + emp)
    return combinees


def store_get(k):
    """Renvoie (valeur,) ou None si absent. Chaque appel redonne un objet neuf (aucun partage)."""
    with _STORE_LOCK:
        b = _STORE.get(k)
    if b is None and STORE_BRANCHEMENT["get"]:
        try:
            b = STORE_BRANCHEMENT["get"](k)
        except Exception:
            b = None
        if b is not None:
            with _STORE_LOCK:
                _STORE[k] = b
    if b is None:
        return None
    try:
        return pickle.loads(b)
    except Exception:
        return None


def store_set(k, valeur):
    try:
        b = pickle.dumps((valeur,), protocol=4)
    except Exception:
        return
    with _STORE_LOCK:
        _STORE[k] = b
        if len(_STORE) > _STORE_MAX:
            for kk in list(_STORE)[: _STORE_MAX // 10]:
                _STORE.pop(kk, None)
    if STORE_BRANCHEMENT["set"]:
        try:
            STORE_BRANCHEMENT["set"](k, b)
        except Exception:
            pass


def memo_contenu(fonction=None, *, ignore_disc_ind=False):
    """Décorateur : fonction(instances, *args) mémorisée par contenu du match + arguments.
    ignore_disc_ind=True pour une fonction qui ne lit pas la discipline individuelle posée par app.py
    sur la 1re instance (les autres la lisent : sa présence fait partie de la clé)."""
    def deco(f):
        nom = f.__qualname__

        @functools.wraps(f)
        def enveloppe(instances, *args, **kwargs):
            cle = _cle_contenu(instances)
            if not cle:
                return f(instances, *args, **kwargs)
            rep = repr((args, sorted(kwargs.items())))
            if " at 0x" in rep:
                return f(instances, *args, **kwargs)
            drapeau = 0 if ignore_disc_ind else int("_disc_ind" in instances[0])
            k = "%s|%s|%d|%s" % (nom, cle, drapeau, hashlib.md5(rep.encode("utf-8", "replace")).hexdigest())
            hit = store_get(k)
            if hit is not None:
                return hit[0]
            val = f(instances, *args, **kwargs)
            store_set(k, val)
            return val
        return enveloppe
    return deco(fonction) if fonction is not None else deco



ZONE_RE = re.compile(r"^\d+-\d+$")
NUMBERED_RE = re.compile(r"^\d+\s*-\s*(.+)$")
# Ex : "Birdie 9" -> type "Birdie", numéro de maillot "9" (le joueur qui a tapé).
TRAILING_NUMBER_RE = re.compile(r"^(.+?)\s+(\d+)$")

# Vocabulaire heuristique succès / échec trouvé dans les labels Sportscode
SUCCESS_TOKENS = {"REUSSI", "reussi", "GAGNE", "O", "VERT"}
FAIL_TOKENS = {"RATE", "raté", "PERDU", "ROUGE"}
POS_NEG_GROUPS_POSITIVE = {"+"}
POS_NEG_GROUPS_NEGATIVE = {"-"}

CONTROL_CODES = {"Ball In Play", "COACH"}

SIDE_ADVERSE_TOKENS = {"Adverse", "Adv"}


# Premiers mots de codes qui ne sont PAS des équipes mais des familles de codes
# ("Jab Shape +", "Jab Connecté -", "Punch Shape +", "Time off", "Ball in play"...) :
# sans cette liste, "JAB" préfixe 4 codes distincts et serait pris pour l'adversaire
# (cas réel : UBB-AB, où l'adversaire est tagué "ADV").
NON_TEAM_PREFIXES = {"JAB", "PUNCH", "TIME", "BALL", "KICK", "RESTART", "GOLD", "RUMBLE",
                     "COP", "ROUGE"}


def _detect_adverse_token(instances):
    """Voir _detect_adverse_token_calcul (résultat mémorisé pendant la requête)."""
    return _memo_instances("adv", instances, lambda: _detect_adverse_token_calcul(instances))


def _detect_adverse_token_calcul(instances):
    """Auto-détecte le préfixe d'équipe adverse pour la convention 2026 ('<EQUIPE>
    <Categorie>', ex: 'UBB POSSESSION' / 'USC POSSESSION') : chaque adversaire est tagué
    avec son propre nom plutôt qu'un mot générique fixe ('ADV'/'ADVERSE'), donc il change
    à chaque match et ne peut pas être codé en dur comme 'UBB' (toujours nous).

    Principe : un vrai préfixe d'équipe revient en tête d'une dizaine de codes distincts
    différents (ex: 'USC POSSESSION', 'USC RUMBLE', 'USC PDB', 'USC TOUCHES'...), alors
    qu'un nom de famille de joueur ('SILVAIN POUVREAU') ne préfixe jamais que lui-même.
    On prend donc le premier mot (hors 'UBB'/'ADV'/'ADVERSE') qui préfixe le plus de codes
    distincts, à condition qu'il en préfixe au moins 3 pour écarter les faux positifs.
    Renvoie None si rien de tel n'est détecté (fichier à l'ancienne convention, ou déjà
    tagué 'ADV'/'ADVERSE' directement — auquel cas ces mots génériques suffisent déjà)."""
    prefix_codes = defaultdict(set)
    for i in instances:
        tokens = _normalize_tag(i.get("code_raw")).split()
        if len(tokens) >= 2 and tokens[0] not in ("UBB", "ADV", "ADVERSE") \
                and tokens[0] not in NON_TEAM_PREFIXES:
            prefix_codes[tokens[0]].add(tuple(tokens))
    candidates = {tok: codes for tok, codes in prefix_codes.items() if len(codes) >= 3}
    if not candidates:
        return None
    return max(candidates, key=lambda t: len(candidates[t]))


def _split_side(rest):
    """Given the text after 'N - ', split off trailing side/zone qualifiers.

    Returns (category, side, zone_extra) where side is 'own' | 'adverse' | 'neutral',
    and zone_extra holds a trailing purely-numeric qualifier like '50' if present.
    """
    tokens = rest.split()
    zone_extra = None
    # strip trailing purely numeric qualifier (e.g. "Ruck Nice 50")
    if tokens and tokens[-1].isdigit():
        zone_extra = tokens.pop()

    if not tokens:
        return rest, "neutral", zone_extra

    last = tokens[-1]
    if last in SIDE_ADVERSE_TOKENS:
        category = " ".join(tokens[:-1]).strip()
        return category, "adverse", zone_extra
    if last == "Nice" or last.lower() == "nice":
        category = " ".join(tokens[:-1]).strip()
        return category, "own", zone_extra

    # No recognizable side marker -> neutral / shared category (e.g. "Duels aériens")
    return rest.strip(), "neutral", zone_extra


def _label_success(labels):
    """Heuristic success/fail detection by scanning label texts."""
    for lab in labels:
        txt = (lab.get("text") or "").strip()
        if txt in SUCCESS_TOKENS or txt in POS_NEG_GROUPS_POSITIVE:
            return True
        if txt in FAIL_TOKENS or txt in POS_NEG_GROUPS_NEGATIVE:
            return False
    return None


def parse_sportscode_xml(path, own_team_label=None):
    """Parse a Sportscode XML export.

    Returns a dict:
      {
        'own_team_tag': str,        # detected label used for "our" side (e.g. "Nice")
        'instances': [ {...}, ... ],
        'code_catalog': {code_raw: count},
        'row_order': [code_raw, ...],  # ordre des boutons dans Sportscode (balise ROWS)
      }
    """
    # Un export Sportscode ne déclare jamais d'entités XML. Un fichier qui en contient (attaque
    # « billion laughs » : quelques lignes qui se développent en gigaoctets) est refusé avant lecture.
    with open(path, "rb") as _f:
        _brut = _f.read()
    for _enc in ("utf-8", "utf-16-le", "utf-16-be"):
        if "<!ENTITY".encode(_enc) in _brut:
            raise ValueError("Fichier XML refusé : il contient des déclarations d'entités, absentes d'un export Sportscode.")
    del _brut
    tree = ET.parse(path)
    root = tree.getroot()
    all_instances = root.find("ALL_INSTANCES")
    if all_instances is None:
        raise ValueError("Fichier XML invalide : balise ALL_INSTANCES introuvable (export Sportscode attendu).")

    # Ordre des boutons/lignes tel que configuré dans Sportscode (balise <ROWS>), dans
    # l'ordre du fichier : pour les codes joueurs, c'est l'ordre exact dans lequel
    # l'analyste vidéo a rangé l'effectif (typiquement n°1 à n°23) — Téo veut que les
    # tableaux joueurs du site respectent cet ordre plutôt qu'un tri alphabétique.
    row_order = []
    rows_el = root.find("ROWS")
    if rows_el is not None:
        for row in rows_el.findall("row"):
            code = (row.findtext("code") or "").strip()
            if code:
                row_order.append(code)

    own_tag_votes = defaultdict(int)
    instances = []
    code_catalog = defaultdict(int)

    raw_instances = all_instances.findall("instance")
    for inst in raw_instances:
        code_raw = (inst.findtext("code") or "").strip()
        if not code_raw:
            continue
        code_catalog[code_raw] += 1
        start = float(inst.findtext("start") or 0)
        end = float(inst.findtext("end") or 0)

        labels = []
        zone = None
        for lab in inst.findall("label"):
            grp = lab.findtext("group")
            txt = (lab.findtext("text") or "").strip()
            labels.append({"group": grp, "text": txt})
            if grp is None and ZONE_RE.match(txt):
                zone = txt

        m = NUMBERED_RE.match(code_raw)
        if m:
            rest = m.group(1).strip()
            if rest in CONTROL_CODES:
                kind = "control"
                category, side, zone_extra = rest, "neutral", None
            else:
                category, side, zone_extra = _split_side(rest)
                kind = "stat"
                if side == "own":
                    own_tag_votes["Nice" if False else _last_own_token(rest)] += 1
        else:
            kind = "player"
            category, side, zone_extra = code_raw, "neutral", None

        success = _label_success(labels) if kind == "stat" else None

        instances.append({
            "id": inst.findtext("ID"),
            "code_raw": code_raw,
            "kind": kind,           # 'stat' | 'player' | 'control'
            "category": category,
            "side": side,           # 'own' | 'adverse' | 'neutral'
            "zone": zone,
            "zone_extra": zone_extra,
            "start": start,
            "end": end,
            "duration": round(end - start, 2),
            "success": success,
            "labels": labels,
        })

    # Determine the literal own-team tag word used in the coding window (e.g. "Nice"
    # sur les anciens exports — un reliquat du club d'origine pour lequel ce site a
    # été construit avant d'être repris par UBB). Si aucun code numéroté n'est
    # trouvé du tout (nouvelle convention de tagging 2026, ex: "UBB Essai"), on ne
    # peut rien détecter honnêtement : on renvoie None plutôt qu'un "Nice" par
    # défaut trompeur, à charge de l'appelant de choisir un nom d'équipe correct
    # (voir app.py, route /upload : repli sur le vrai nom du club).
    detected_tag = own_team_label
    if not detected_tag:
        tag_counts = defaultdict(int)
        for code in code_catalog:
            m = NUMBERED_RE.match(code)
            # « 00 - BALL IN PLAY » est le temps de jeu effectif, pas un code « <n> - Catégorie Équipe » :
            # sans ce garde-fou, l'équipe du match était nommée « PLAY ».
            if m and not _is_bip_code(code):
                tokens = m.group(1).strip().split()
                if tokens and tokens[-1].isdigit():
                    tokens = tokens[:-1]
                if tokens and tokens[-1] not in SIDE_ADVERSE_TOKENS and tokens[-1] != "Adverse":
                    if tokens[-1].lower() not in ("adverse", "adv"):
                        tag_counts[tokens[-1]] += code_catalog[code]
        detected_tag = max(tag_counts, key=tag_counts.get) if tag_counts else None

    return {
        "own_team_tag": detected_tag,
        "instances": instances,
        "code_catalog": dict(code_catalog),
        "row_order": row_order,
    }


def _last_own_token(rest):
    tokens = rest.split()
    if tokens and tokens[-1].isdigit():
        tokens = tokens[:-1]
    return tokens[-1] if tokens else "Nice"


GENERIC_BINARY_TEXTS = {"+", "-", "REUSSI", "reussi", "RATE", "raté", "GAGNE", "PERDU"}


@memo_contenu
def aggregate_match_stats(instances):
    """Build per-category, per-side aggregates for dashboard rendering."""
    cats = defaultdict(lambda: {"own": {"count": 0, "success": 0, "fail": 0, "duration": 0.0},
                                 "adverse": {"count": 0, "success": 0, "fail": 0, "duration": 0.0},
                                 "neutral": {"count": 0, "success": 0, "fail": 0, "duration": 0.0}})
    # Détail des sous-labels Sportscode (rôles, zones, types de faute...) par catégorie/côté
    breakdown = defaultdict(lambda: {"own": defaultdict(int), "adverse": defaultdict(int), "neutral": defaultdict(int)})
    players = defaultdict(lambda: {"count": 0, "tags": defaultdict(int)})

    for inst in instances:
        if inst["kind"] == "stat":
            bucket = cats[inst["category"]][inst["side"]]
            bucket["count"] += 1
            bucket["duration"] += max(inst["duration"], 0)
            if inst["success"] is True:
                bucket["success"] += 1
            elif inst["success"] is False:
                bucket["fail"] += 1

            bside = breakdown[inst["category"]][inst["side"]]
            for lab in inst["labels"]:
                txt = lab["text"]
                if not txt or ZONE_RE.match(txt) or txt in GENERIC_BINARY_TEXTS:
                    continue
                bside[txt] += 1
        elif inst["kind"] == "player":
            p = players[inst["code_raw"]]
            p["count"] += 1
            for lab in inst["labels"]:
                txt = lab["text"]
                if txt and not ZONE_RE.match(txt):
                    # Préfixe par le groupe Sportscode (ex: "RUCK: ANCREUR") quand il est renseigné,
                    # pour distinguer les rôles (ruck, touche...) des tags libres ("Passe +").
                    label = f"{lab['group']}: {txt}" if lab["group"] else txt
                    p["tags"][label] += 1

    # convert to plain dicts, sorted
    result_cats = {}
    for cat, sides in cats.items():
        result_cats[cat] = {
            side: {
                "count": v["count"],
                "success": v["success"],
                "fail": v["fail"],
                "duration": round(v["duration"], 1),
                "success_rate": round(v["success"] / (v["success"] + v["fail"]) * 100, 1) if (v["success"] + v["fail"]) > 0 else None,
                "breakdown": dict(sorted(breakdown[cat][side].items(), key=lambda x: -x[1])[:8]),
            } for side, v in sides.items()
        }

    result_players = {}
    for name, v in players.items():
        result_players[name] = {
            "count": v["count"],
            "tags": dict(sorted(v["tags"].items(), key=lambda x: -x[1])),
        }

    return result_cats, result_players


ZONE_ORDER = ["0-20", "20-40", "40-60", "60-80", "80-100"]


def aggregate_zones(instances):
    """Territory breakdown: count of stat events per side per pitch zone."""
    zones = defaultdict(lambda: defaultdict(int))
    for inst in instances:
        if inst["kind"] == "stat" and inst["zone"] and inst["side"] in ("own", "adverse"):
            zones[inst["side"]][inst["zone"]] += 1
    result = {}
    for side in ("own", "adverse"):
        result[side] = {z: zones[side].get(z, 0) for z in ZONE_ORDER if z in zones[side] or True}
    return result


# Regroupement des catégories en sections lisibles pour le dashboard
CATEGORY_SECTIONS = {
    "Conquête": ["Ruck", "Touches", "Touches Lancements", "Mêlées", "Mêlées Lancements", "MEP"],
    "Défense": ["Plaquage", "PRESSION", "Duels aériens"],
    "Discipline & pertes": ["Disciplines", "Perte de balles", "Turnover", "Penalité", "ROUGE"],
    "Jeu & territoire": ["Possession", "RAID", "ACTION", "EXIT", "Retour 22", "KICK", "Contre attaque",
                          "Break", "Offload", "CE/CR", "RCE/RCR"],
    "Plans de jeu": ["BULL", "TIGER", "KILL", "BLAST", "CRUNCH", "CHAUD", "ZOOM", "BINGO", "BLANC",
                      "FLASH", "AUTRE"],
    "Marque": ["Essai", "Transformation"],
}

# Une courte phrase par section, pour du staff non-data
SECTION_ICONS = {
    "Conquête": "🤝",
    "Défense": "🛡️",
    "Discipline & pertes": "⚠️",
    "Jeu & territoire": "🧭",
    "Plans de jeu": "🎯",
    "Marque": "🏆",
}

SECTION_HELP = {
    "Conquête": "Qui gagne la bataille du ballon : rucks, touches, mêlées.",
    "Défense": "Solidité défensive : plaquages réussis/manqués, pression mise sur l'adversaire.",
    "Discipline & pertes": "Fautes concédées, ballons perdus, pénalités — ce qui coûte du terrain ou des points.",
    "Jeu & territoire": "Comment le ballon est utilisé et où le jeu se déroule sur le terrain.",
    "Plans de jeu": "Lancements et mouvements codés spécifiquement par le staff (noms de code interne).",
    "Marque": "Essais et transformations inscrits par chaque équipe.",
}

# Explications courtes par catégorie, affichées en info-bulle (tooltip) dans le tableau
CATEGORY_HELP = {
    "Ruck": "Nombre de rucks joués par chaque équipe.",
    "Touches": "Touches (remises en jeu) avec leur taux de réussite.",
    "Touches Lancements": "Lancements de touche spécifiques (jeu au pied ou variantes).",
    "Mêlées": "Mêlées ordonnées et leur issue.",
    "Mêlées Lancements": "Lancements de jeu depuis une mêlée.",
    "MEP": "Mise en place / entrée en jeu après un temps fort.",
    "Plaquage": "Plaquages tentés, avec taux de réussite (REUSSI vs RATE).",
    "PRESSION": "Séquences où l'équipe met l'adversaire sous pression défensive.",
    "Duels aériens": "Duels au pied contestés par les deux équipes (jeu aérien).",
    "Disciplines": "Fautes/pénalités concédées par chaque équipe.",
    "Perte de balles": "Ballons perdus en possession (turnovers subis).",
    "Turnover": "Ballons récupérés sur l'adversaire.",
    "Penalité": "Pénalités obtenues ou concédées.",
    "ROUGE": "Zone rouge / séquences à risque proche de sa ligne.",
    "Possession": "Temps de possession du ballon.",
    "RAID": "Séquences de portées de balle offensives.",
    "ACTION": "Actions de jeu significatives initiées.",
    "EXIT": "Sorties de camp (dégagements depuis sa propre zone).",
    "Retour 22": "Retours dans les 22 mètres adverses.",
    "KICK": "Coups de pied au jeu.",
    "Contre attaque": "Relances suite à une récupération de balle.",
    "Break": "Franchissements de la ligne défensive.",
    "Offload": "Passes après contact (offloads).",
    "CE/CR": "Changements d'espace / de rythme dans le jeu.",
    "RCE/RCR": "Réactions à un changement d'espace ou de rythme adverse.",
    "Essai": "Essais marqués.",
    "Transformation": "Transformations réussies après essai.",
}


def generate_highlights(stats, own_team, opponent):
    """Génère 3-5 phrases de synthèse en langage clair pour un staff non-data."""
    highlights = []

    poss = stats.get("Possession", {})
    poss_own_d = poss.get("own", {}).get("duration", 0)
    poss_adv_d = poss.get("adverse", {}).get("duration", 0)
    total_poss = poss_own_d + poss_adv_d
    if total_poss > 0:
        pct = round(poss_own_d / total_poss * 100)
        if pct >= 55:
            highlights.append(f"Possession dominée face à {opponent} ({pct}%).")
        elif pct <= 45:
            highlights.append(f"Possession plutôt subie face à {opponent} ({pct}%).")

    tackle = stats.get("Plaquage", {}).get("own", {})
    rate = tackle.get("success_rate")
    if rate is not None:
        if rate >= 85:
            highlights.append(f"Très bonne réussite au plaquage ({rate}%).")
        elif rate < 75:
            highlights.append(f"Réussite au plaquage à travailler ({rate}%).")

    ruck = stats.get("Ruck", {})
    ro = ruck.get("own", {}).get("count", 0)
    ra = ruck.get("adverse", {}).get("count", 0)
    if ro + ra > 0:
        share = ro / (ro + ra) * 100
        if share >= 55:
            highlights.append(f"Bataille du ruck gagnée ({ro} contre {ra}).")
        elif share <= 45:
            highlights.append(f"Bataille du ruck perdue ({ro} contre {ra}).")

    disc = stats.get("Disciplines", {})
    do = disc.get("own", {}).get("count", 0)
    da = disc.get("adverse", {}).get("count", 0)
    if do > da + 2:
        highlights.append(f"Plus indiscipliné que {opponent} ({do} fautes concédées contre {da}).")
    elif da > do + 2:
        highlights.append(f"Meilleure discipline que {opponent} ({do} fautes concédées contre {da}).")

    touches = stats.get("Touches", {}).get("own", {})
    trate = touches.get("success_rate")
    if trate is not None:
        if trate >= 80:
            highlights.append(f"Touche fiable ({trate}% de réussite).")
        elif trate < 60:
            highlights.append(f"Touche en difficulté ({trate}% de réussite).")

    if not highlights:
        highlights.append("Pas assez de signaux clairs sur ce match pour un résumé automatique — regarde le détail par catégorie ci-dessous.")

    return highlights[:5]


def compute_radar_metrics(stats):
    """5 indicateurs 0-100 (plus haut = mieux) pour un radar nous-vs-adversaire."""
    poss = stats.get("Possession", {})
    poss_own_d = poss.get("own", {}).get("duration", 0)
    poss_adv_d = poss.get("adverse", {}).get("duration", 0)
    poss_total = poss_own_d + poss_adv_d
    possession = round(poss_own_d / poss_total * 100, 1) if poss_total > 0 else 50.0

    plaquage_rate = stats.get("Plaquage", {}).get("own", {}).get("success_rate")
    plaquage = plaquage_rate if plaquage_rate is not None else 0.0

    ruck = stats.get("Ruck", {})
    ro = ruck.get("own", {}).get("count", 0)
    ra = ruck.get("adverse", {}).get("count", 0)
    ruck_share = round(ro / (ro + ra) * 100, 1) if (ro + ra) > 0 else 50.0

    touche_rate = stats.get("Touches", {}).get("own", {}).get("success_rate")
    touche = touche_rate if touche_rate is not None else 0.0

    disc = stats.get("Disciplines", {})
    do = disc.get("own", {}).get("count", 0)
    da = disc.get("adverse", {}).get("count", 0)
    discipline = round(da / (do + da) * 100, 1) if (do + da) > 0 else 50.0

    return {
        "Possession": possession,
        "Plaquage": plaquage,
        "Ruck": ruck_share,
        "Touche": touche,
        "Discipline": discipline,
    }


# ===========================================================================
# PAGES PAR SECTEUR : score réel, timing des phases, touches, mêlée, jeu au
# pied, joueurs. Toutes les formules ci-dessous ont été vérifiées contre un
# rapport de référence produit par le club sur ce même match (score exact,
# timing des phases au 1/10e de seconde, ratio touche exploitable exact,
# vitesse de ruck quasi exacte).
# ===========================================================================

def _has_label(inst, text, group="ANY"):
    for lab in inst["labels"]:
        if lab["text"] == text and (group == "ANY" or lab["group"] == group):
            return True
    return False


def _label_texts(inst, group="ANY"):
    return [l["text"] for l in inst["labels"] if group == "ANY" or l["group"] == group]


@memo_contenu
def compute_score(instances):
    """Score réel du match, calculé à partir des codes Essai / Transformation / Penalité."""
    own = adv = own_tries = adv_tries = 0
    for inst in instances:
        if inst["side"] not in ("own", "adverse"):
            continue
        cat = inst["category"]
        pts = 0
        if cat == "Essai":
            pts = 5
            if inst["side"] == "own":
                own_tries += 1
            else:
                adv_tries += 1
        elif cat == "Transformation" and _has_label(inst, "REUSSI"):
            pts = 2
        elif cat in ("Penalité", "Pénalité") and _has_label(inst, "REUSSI"):
            pts = 3
        elif cat in ("Drop", "Drop Goal") and _has_label(inst, "REUSSI"):
            pts = 3
        if pts:
            if inst["side"] == "own":
                own += pts
            else:
                adv += pts
    return {"own": own, "adverse": adv, "own_tries": own_tries, "adverse_tries": adv_tries}


def _new_convention_side(tokens, adv_token=None):
    """Détecte le côté (own/adverse) pour la nouvelle convention de tagging à partir
    des tokens normalisés d'un code : préfixe UBB/ADV (ou le vrai nom de l'adversaire,
    détecté par _detect_adverse_token et passé ici en 'adv_token', ex: "USC Essai")
    en tête, ou suffixe "A" en fin pour les codes de zone sans préfixe (ex: "GOLD A").
    Renvoie 'own' par défaut si rien ne l'indique clairement (mieux vaut sur-compter
    chez nous que rater un essai à cause d'un tag ambigu)."""
    if not tokens:
        return "own"
    if tokens[0] == "UBB":
        return "own"
    if tokens[0] in ("ADV", "ADVERSE") or (adv_token and tokens[0] == adv_token):
        return "adverse"
    if tokens[-1] in ("A", "ADV", "ADVERSE"):
        return "adverse"
    return "own"


def compute_new_convention_tries(instances):
    """Nombre d'essais marqués, calculé de façon fiable pour la nouvelle convention
    de tagging (un code "UBB Essai" / "<Adversaire> Essai" taggé = un essai marqué,
    sans ambiguïté possible — contrairement aux transformations/pénalités/drops dont on
    ne peut pas distinguer la réussite de l'échec avec cette convention, donc on ne
    les compte pas ici). Renvoie None si aucun tel code n'existe dans ce match
    (ancienne convention, ou pas encore taggé) plutôt qu'un faux 0-0."""
    adv_token = _detect_adverse_token(instances)
    own_tries = adv_tries = 0
    found = False
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if "ESSAI" not in tokens:
            continue
        found = True
        if _new_convention_side(tokens, adv_token) == "own":
            own_tries += 1
        else:
            adv_tries += 1
    if not found:
        return None
    return {"own_tries": own_tries, "adverse_tries": adv_tries}


SCORE_KIND_TOKENS = {
    "tries": {"ESSAI", "ESSAIS"},
    "conversions": {"TRANSFO", "TRANSFOS", "TRANSFORMATION", "TRANSFORMATIONS"},
    "penalties": {"PENALITE", "PENALITES"},
    "drops": {"DROP", "DROPS"},
}
SCORE_TRY_POINTS = 5
# Autres écritures de notre équipe en tête de code (fichiers codés en partie par un analyste extérieur).
OWN_TEAM_ALIASES = {"UBB", "BORDEAUX", "BORDEAUX BEGLES", "UNION BORDEAUX BEGLES"}
# Label « Points » écrit en toutes lettres (codage anglais) -> nature de la marque.
POINTS_EN_LETTRES = {"TRY": "tries", "TRIES": "tries", "CONVERSION": "conversions", "CONVERSIONS": "conversions",
                     "PENALTY": "penalties", "PENALTY GOAL": "penalties", "PENALTY KICK": "penalties",
                     "DROP": "drops", "DROP GOAL": "drops"}
# Délai max (s vidéo) entre un essai et son code Transfo pour les considérer liés.
CONVERSION_WINDOW = 240
SCORE_DEFAULT_POINTS = {"conversions": 2, "penalties": 3, "drops": 3}


# Descripteur « réussi » / « raté » posé sur un coup de pied au but (n'importe quel groupe de labels).
KICK_OK_LABELS = {"REUSSI", "REUSSIE", "REUSSITE", "REUSSIS", "REUSSIES", "OK", "+"}
KICK_KO_LABELS = {"RATE", "RATEE", "RATES", "RATEES", "MANQUE", "MANQUEE", "LOUPE", "LOUPEE", "NON REUSSI", "NON REUSSIE",
                  "ECHEC", "ECHOUE", "-"}


def _kick_result_label(inst):
    """True / False si l'instance porte un descripteur réussi / raté (hors label Points), sinon None.
    En cas de descripteurs contradictoires, le raté l'emporte."""
    ok = ko = False
    for lab in inst.get("labels") or []:
        if _normalize_tag(lab.get("group")) == "POINTS":
            continue
        txt = _normalize_tag(lab.get("text"))
        if txt in KICK_KO_LABELS:
            ko = True
        elif txt in KICK_OK_LABELS:
            ok = True
    return False if ko else (True if ok else None)


def _points_label(inst):
    """Valeur numérique du label 'Points' d'une instance (ex: 2, 3, 0), ou None."""
    for lab in inst.get("labels") or []:
        if _normalize_tag(lab.get("group")) == "POINTS":
            try:
                return int((lab.get("text") or "").strip())
            except ValueError:
                return None
    return None


def _scoring_events(instances, adv_token=None):
    """Liste des actions de score du match (convention 2026), dans l'ordre du temps :
    {'side': 'own'|'adverse', 'kind': 'tries'|'conversions'|'penalties'|'drops',
     'points': points marqués (0 = tir manqué), 'start', 'end', 'inst'}.
    Mêmes règles que compute_new_convention_score : essai = 5 points (le code, pas le
    label), coup de pied réussi par défaut sauf label "Points" à 0. Source unique pour
    le score, les points par quart-temps et les points par entrée en zone Gold."""
    events = []
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if len(tokens) != 2:
            continue
        if tokens[0] == "UBB":
            side = "own"
        elif tokens[0] in ("ADV", "ADVERSE") or (adv_token and tokens[0] == adv_token):
            side = "adverse"
        else:
            continue
        kind = next((k for k, toks in SCORE_KIND_TOKENS.items() if tokens[1] in toks), None)
        if kind is None:
            continue
        if kind == "tries":
            value = SCORE_TRY_POINTS
        else:
            value = _points_label(inst)
            if value is None:
                res = _kick_result_label(inst)
                value = SCORE_DEFAULT_POINTS[kind] if res is not False else 0
        events.append({"side": side, "kind": kind, "points": max(value, 0),
                       "start": inst.get("start") or 0, "end": inst.get("end") or inst.get("start") or 0,
                       "inst": inst, "explicite": kind == "tries" or _points_label(inst) is not None
                       or _kick_result_label(inst) is not None})
    # Codage « <équipe> Points » avec un label Points en toutes lettres (Try / Conversion / Penalty / Drop),
    # celui de l'analyste écossais sur UBB-Écosse (novembre 2026) : seuls les points MARQUÉS y sont
    # tagués. Les essais ne sont repris de là que si l'équipe n'a aucun code « Essai », pour ne pas
    # les compter deux fois.
    essais_codes = {e["side"] for e in events if e["kind"] == "tries"}
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if len(tokens) < 2 or tokens[-1] != "POINTS":
            continue
        if " ".join(tokens[:-1]) in OWN_TEAM_ALIASES:
            side = "own"
        elif tokens[0] in ("ADV", "ADVERSE") or (adv_token and tokens[0] == adv_token):
            side = "adverse"
        else:
            continue
        for lab in inst.get("labels") or []:
            if _normalize_tag(lab.get("group")) != "POINTS":
                continue
            kind = POINTS_EN_LETTRES.get(_normalize_tag(lab.get("text")))
            if kind is None or (kind == "tries" and side in essais_codes):
                continue
            events.append({"side": side, "kind": kind,
                           "points": SCORE_TRY_POINTS if kind == "tries" else SCORE_DEFAULT_POINTS[kind],
                           "start": inst.get("start") or 0, "end": inst.get("end") or inst.get("start") or 0,
                           "inst": inst})
    events.sort(key=lambda e: e["start"])
    # Repli : le descripteur réussi / raté est posé sur l'instance du botteur (Joueurs Off : Transformations /
    # Pénalité / Drop) et non sur la ligne d'équipe. On ne touche qu'aux coups de pied sans information explicite.
    joueurs = _new_convention_player_names(instances)
    mots = {"conversions": {"TRANSFORMATION", "TRANSFORMATIONS", "TRANSFO", "TRANSFOS"},
            "penalties": PLAYER_ACTION_PENALTY, "drops": {"DROP", "DROPS"}}
    deja = set()
    for e in events:
        if e["kind"] == "tries" or e.get("explicite") or e["side"] != "own":
            continue
        meilleur = None
        for idx, inst in enumerate(instances):
            if idx in deja or _normalize_tag(inst.get("code_raw")) not in joueurs:
                continue
            textes = {_normalize_tag(l.get("text")) for l in inst.get("labels") or []}
            if not (textes & mots[e["kind"]]):
                continue
            res = _kick_result_label(inst)
            if res is None:
                continue
            s, f = inst.get("start") or 0, inst.get("end") or inst.get("start") or 0
            ecart = max(e["start"] - f, s - e["end"], 0)
            if ecart <= KICK_MATCH_WINDOW and (meilleur is None or ecart < meilleur[0]):
                meilleur = (ecart, idx, res)
        if meilleur:
            deja.add(meilleur[1])
            if meilleur[2] is False:
                e["points"] = 0
            e["explicite"] = True
    # Essai transformé sans code Transfo : quand l'essai porte le label « Points » = 7
    # (5 + 2) et qu'aucun code Transfo de la même équipe ne le suit avant l'essai suivant,
    # on ajoute la transformation (2 points). Agen-UBB : 2e essai d'Agen tagué « 7 » sans
    # code « SUA Transfo » → 18 au lieu de 20.
    implicit = []
    for idx, e in enumerate(events):
        if e["kind"] != "tries" or _points_label(e["inst"]) != SCORE_TRY_POINTS + SCORE_DEFAULT_POINTS["conversions"]:
            continue
        has_conversion = False
        for nxt in events[idx + 1:]:
            if nxt["side"] != e["side"]:
                continue
            if nxt["kind"] == "tries" or nxt["start"] > e["start"] + CONVERSION_WINDOW:
                break
            if nxt["kind"] == "conversions":
                has_conversion = True
                break
        if not has_conversion:
            implicit.append({"side": e["side"], "kind": "conversions",
                             "points": SCORE_DEFAULT_POINTS["conversions"],
                             "start": e["start"] + 0.01, "end": e["end"], "inst": e["inst"],
                             "implicit": True})
    if implicit:
        events = sorted(events + implicit, key=lambda e: e["start"])
    return events


def _period_lookup(instances):
    """Renvoie une fonction inst -> tranche de jeu ('0-20'...). Si l'instance n'a pas de
    label Chrono (oubli de tagging), on prend celui de la dernière instance taguée qui
    commence avant elle : une transformation oubliée tombe ainsi dans le quart-temps de
    son essai."""
    import bisect
    marks = sorted((i.get("start") or 0, _new_convention_period(i))
                   for i in instances if _new_convention_period(i))
    starts = [m[0] for m in marks]

    def lookup(inst):
        own = _new_convention_period(inst)
        if own or not marks:
            return own
        k = bisect.bisect_right(starts, inst.get("start") or 0) - 1
        return marks[max(k, 0)][1]
    return lookup


def compute_points_par_quart(instances, side="own"):
    """Points marqués par tranche de 20 minutes ({'0-20': 12, ...}) pour 'own' (UBB) ou
    'adverse', ou None si aucune action de score n'est taguée."""
    adv_token = _detect_adverse_token(instances)
    events = _scoring_events(instances, adv_token)
    if not events:
        return None
    period_of = _period_lookup(instances)
    out = {q: 0 for q in POSSESSION_QUARTER_ORDER}
    for e in events:
        if e["side"] != side:
            continue
        q = period_of(e["inst"])
        if q in out:
            out[q] += e["points"]
    return out


def compute_new_convention_score(instances):
    """Score complet du match reconstruit depuis le XML (convention 2026), pour ne plus
    avoir à le saisir à la main :
      - essai = un code '<EQUIPE> Essai' (5 points) — on compte le code lui-même, pas
        le label 'Points', que l'analyste pose aussi sur d'autres instances actives au
        même moment (possession, zone Gold, Ball in play) et qui ferait doublon ;
      - transformation / pénalité / drop = code '<EQUIPE> Transfo' / 'Pénalité' /
        'Drop' : un coup de pied tenté au but, RÉUSSI par défaut (2 / 3 / 3 points),
        sauf si son label 'Points' dit autre chose (0 = manqué).
    Le préfixe désigne l'équipe qui marque : 'UBB' = nous, le vrai nom de l'adversaire
    (détecté par _detect_adverse_token, ex. 'USC') = eux.

    Renvoie None si aucun de ces codes n'existe (ancienne convention, ou pas tagué),
    sinon {'own': points, 'adverse': points, 'detail': {'own': {...}, 'adverse': {...}}}
    où chaque détail porte tries, conversions(_att), penalties(_att), drops(_att) — le
    même format que la saisie manuelle, pour alimenter la fiche match telle quelle."""
    adv_token = _detect_adverse_token(instances)
    detail = {side: {"tries": 0, "conversions": 0, "conversions_att": 0,
                     "penalties": 0, "penalties_att": 0, "drops": 0, "drops_att": 0}
              for side in ("own", "adverse")}
    points = {"own": 0, "adverse": 0}
    # Pas de label "Points" sur un tir = réussi (valeur par défaut). Vérifié sur USC-UBB
    # (21-28) : 3 pénalités sans label étaient bien des pénalités réussies.
    events = _scoring_events(instances, adv_token)
    for e in events:
        side, kind = e["side"], e["kind"]
        if kind == "tries":
            detail[side]["tries"] += 1
            points[side] += e["points"]
            continue
        detail[side][f"{kind}_att"] += 1
        if e["points"] > 0:
            detail[side][kind] += 1
            points[side] += e["points"]

    if not events:
        return None
    return {"own": points["own"], "adverse": points["adverse"], "detail": detail}


# ---- Évolution du score au fil du match (timeline sous la vue d'ensemble) -----------------------------
SCORE_KIND_LABEL = {"tries": ("E", "Essai"), "conversions": ("T", "Transformation"),
                    "penalties": ("P", "Pénalité"), "drops": ("D", "Drop")}


def _game_minute_fn(instances):
    """Renvoie (minute, debut, fin, mi_temps_debut) : une fonction qui convertit un temps vidéo (s) en
    minutes de jeu, la mi-temps (plus long silence du fichier, 4 min minimum) étant retirée de l'axe."""
    debut = min((i.get("start") or 0) for i in instances if i.get("start") is not None) if instances else 0
    fin = max((i.get("end") or i.get("start") or 0) for i in instances) if instances else 0
    actions = sorted([(i.get("start") or 0, i.get("end") or i.get("start") or 0) for i in instances
                      if (i.get("end") or 0) - (i.get("start") or 0) < 240 and i.get("start") is not None])
    f1 = d2 = None
    if actions:
        fin_max = actions[0][1]
        trous = []
        for s, e in actions[1:]:
            if s - fin_max >= 240:
                trous.append((s - fin_max, fin_max, s))
            fin_max = max(fin_max, e)
        if trous:
            _, f1, d2 = max(trous)

    def minute(t):
        if f1 is None or t <= f1:
            return max(0.0, (t - debut) / 60.0)
        return (f1 - debut) / 60.0 + max(0.0, (t - d2) / 60.0)

    return minute, debut, fin, f1


RUCK_ZONES_ORDRE = ("ROUGE", "COP", "RUMBLE", "GOLD")      # de nos 22 m vers ceux de l'adversaire
RUCK_ZONE_GAP = 4.5       # s : deux soutiens codés à moins de 4,5 s se rapportent au même ruck


def compute_ruck_zones(instances):
    """Soutiens par ruck et rang d'arrivée de chaque joueur, par zone du terrain.

    Un ruck = les instances joueur portant « Soutiens : 1er / 2eme / 3+ » regroupées dans le temps (écart < 4,5 s) ;
    un nouveau ruck démarre dès qu'un 1er ou un 2eme apparaît une seconde fois, ou qu'une cartouche arrive plus d'1 s après un soutien (une double cartouche, ou une cartouche simultanée d'un soutien = un seul ruck). Zone = zone de possession UBB
    (code de zone nu : GOLD / RUMBLE / COP / ROUGE) qui couvre le début du ruck. Les cartouches comptent comme des soutiens ; le porteur
    ne comptent pas : « joueurs impliqués » = soutiens codés. None si aucun soutien n'est codé."""
    joueurs = _new_convention_player_names(instances)
    zones = []
    for i in instances:
        mots = _normalize_tag(i.get("code_raw")).split()
        if len(mots) == 1 and mots[0] in RUCK_ZONES_ORDRE:
            zones.append((i.get("start") or 0, i.get("end") or i.get("start") or 0, mots[0]))
    soutiens = []
    for i in instances:
        code = (i.get("code_raw") or "").strip()
        if _normalize_tag(code) not in joueurs:
            continue
        # Mêmes lectures que la diapo individuelle (compute_player_attack_table) : rangs et « Cartouches » dans le
        # groupe Joueurs Off, qualité « + » / « - » dans le groupe Soutiens.
        off = {_normalize_tag(l.get("text")) for l in i.get("labels") or []
               if _normalize_tag(l.get("group")) == "JOUEURS OFF"}
        sq = {_normalize_tag(l.get("text")) for l in i.get("labels") or []
              if _normalize_tag(l.get("group")) == "SOUTIENS"}
        liste = [r for r in ("1ER", "2EME", "3+") if r in off] if "SOUTIENS OFF" in off else []
        cart = "CARTOUCHES" in off
        q = "+" if "+" in sq else ("-" if "-" in sq else None)
        if not liste and cart:
            liste = ["CART"]       # la cartouche est un soutien : elle compte dans le ruck et dans l'efficacité
            if "CARTOUCHES" not in sq:
                q = None
        for k, rang in enumerate(liste):
            # Le dernier élément signale une instance portant à la fois un rang et « Cartouches » : comptée aux
            # deux endroits (comme dans la diapo individuelle), mais une seule fois dans l'efficacité.
            soutiens.append((i.get("start") or 0, code, rang, q, cart and rang != "CART" and k == 0))
    if not soutiens:
        return None
    soutiens.sort()
    rucks = []
    for s in soutiens:
        cur = rucks[-1] if rucks else None
        # Une cartouche déclenche un ruck ; une double cartouche (deux cartouches quasi simultanées) reste un seul ruck.
        # Une cartouche posée à la même seconde qu'un soutien (moins d'1 s) appartient au même ruck.
        coupe_cart = s[2] == "CART" and cur and ((any(x[2] != "CART" for x in cur) and s[0] - cur[-1][0] > 1.0) or s[0] - cur[0][0] > 2.0)
        if (cur and not coupe_cart and s[0] - cur[-1][0] <= RUCK_ZONE_GAP and s[0] - cur[0][0] <= 10
                and not (s[2] in ("1ER", "2EME") and any(x[2] == s[2] for x in cur))):
            cur.append(s)
        else:
            rucks.append([s])

    def zone_de(t):
        tr = [z for a, b, z in zones if a - 1 <= t <= b + 1]
        if tr:
            return max(set(tr), key=tr.count)
        # Aucune zone codée à cet instant : la zone codée la plus proche (à moins de 12 s) sert de repli.
        proche = min(zones, key=lambda x: min(abs(t - x[0]), abs(t - x[1])), default=None)
        if proche and min(abs(t - proche[0]), abs(t - proche[1])) <= 12:
            return proche[2]
        return None

    par_zone = {z: {"rucks": 0, "soutiens": 0, "plus": 0, "moins": 0, "cart": 0, "cart_plus": 0, "cart_moins": 0}
                for z in RUCK_ZONES_ORDRE}
    joueurs_zone = {}
    sans_zone = 0
    for r in rucks:
        z = zone_de(r[0][0])
        if not z:
            sans_zone += 1
            continue
        par_zone[z]["rucks"] += 1
        par_zone[z]["soutiens"] += len({x[1] for x in r})
        for _, code, rang, q, aussi_cart in r:
            d = joueurs_zone.setdefault(code, {zz: [0] * 8 for zz in RUCK_ZONES_ORDRE})
            if rang == "CART":
                d[z][5] += 1
                par_zone[z]["cart"] += 1
                if q == "+":
                    d[z][6] += 1
                    par_zone[z]["cart_plus"] += 1
                elif q == "-":
                    d[z][7] += 1
                    par_zone[z]["cart_moins"] += 1
            else:
                d[z][{"1ER": 0, "2EME": 1, "3+": 2}[rang]] += 1
                if aussi_cart:
                    # La même instance est aussi une cartouche : une action de plus, avec sa qualité, dans l'efficacité.
                    d[z][5] += 1
                    par_zone[z]["cart"] += 1
                    if q == "+":
                        d[z][6] += 1
                        d[z][3] += 1
                        par_zone[z]["cart_plus"] += 1
                        par_zone[z]["plus"] += 1
                    elif q == "-":
                        d[z][7] += 1
                        d[z][4] += 1
                        par_zone[z]["cart_moins"] += 1
                        par_zone[z]["moins"] += 1
            # efficacité = tous les soutiens qualifiés, cartouches comprises
            if q == "+":
                d[z][3] += 1
                par_zone[z]["plus"] += 1
            elif q == "-":
                d[z][4] += 1
                par_zone[z]["moins"] += 1
    for z, v in par_zone.items():
        v["moyenne"] = round(v["soutiens"] / v["rucks"], 1) if v["rucks"] else None
        q = v["plus"] + v["moins"]
        v["efficacite"] = round(100 * v["plus"] / q) if q else None
        qc = v["cart_plus"] + v["cart_moins"]
        v["cart_eff"] = round(100 * v["cart_plus"] / qc) if qc else None
    tot_r = sum(v["rucks"] for v in par_zone.values())
    tot_s = sum(v["soutiens"] for v in par_zone.values())
    plus = sum(v["plus"] for v in par_zone.values()); moins = sum(v["moins"] for v in par_zone.values())
    cp = sum(v["cart_plus"] for v in par_zone.values()); cm = sum(v["cart_moins"] for v in par_zone.values())
    return {"zones": par_zone, "joueurs": joueurs_zone, "rucks": len(rucks), "sans_zone": sans_zone,
            "moyenne": round(tot_s / tot_r, 1) if tot_r else None,
            "efficacite": round(100 * plus / (plus + moins)) if plus + moins else None,
            "cartouches": sum(v["cart"] for v in par_zone.values()),
            "cart_eff": round(100 * cp / (cp + cm)) if cp + cm else None}


def _scorer_name(instances, e, joueurs=None, mots=None):
    """Joueur UBB qui porte le label correspondant (Essais, Pénalité, Transformations…) juste autour de l'action
    de score e : le plus proche dans la fenêtre [-10 s ; +70 s]. L'adversaire n'est pas tagué joueur par joueur :
    None."""
    if e["side"] != "own":
        return None
    joueurs = joueurs if joueurs is not None else _new_convention_player_names(instances)
    mots = mots or {"tries": {"ESSAI", "ESSAIS"}, "penalties": {"PENALITE", "PENALITES"},
                    "conversions": {"TRANSFO", "TRANSFOS", "TRANSFORMATION", "TRANSFORMATIONS", "CONVERSION", "CONVERSIONS"}, "drops": {"DROP"}}
    meilleur = None
    for inst in instances:
        code = (inst.get("code_raw") or "").strip()
        if _normalize_tag(code) not in joueurs:
            continue
        ecart = (inst.get("start") or 0) - e["start"]
        if not -10 <= ecart <= 70:
            continue
        if any(_normalize_tag(l.get("text")) in mots[e["kind"]] for l in inst.get("labels") or []):
            if meilleur is None or abs(ecart) < meilleur[0]:
                meilleur = (abs(ecart), code)
    return meilleur[1] if meilleur else None


def compute_score_timeline(instances):
    """Évolution du score au fil du temps de jeu : une ligne par action qui marque (essai, transformation,
    pénalité, drop réussis), avec le score cumulé de chaque équipe. Mêmes événements que
    compute_new_convention_score (_scoring_events), donc le même score final. Le temps est en minutes de
    jeu : la mi-temps (plus long silence du fichier, 4 min minimum) est retirée de l'axe. None si le match
    n'a aucune action de score codée."""
    adv_token = _detect_adverse_token(instances)
    events = [e for e in _scoring_events(instances, adv_token) if e["points"] > 0]
    if not events:
        return None
    events.sort(key=lambda e: e["start"])
    debut = min((i.get("start") or 0) for i in instances if i.get("start") is not None) if instances else 0
    fin = max((i.get("end") or i.get("start") or 0) for i in instances) if instances else 0
    # mi-temps : plus long trou entre deux actions (instances courtes), comme _momentum_periodes
    actions = sorted([(i.get("start") or 0, i.get("end") or i.get("start") or 0) for i in instances
                      if (i.get("end") or 0) - (i.get("start") or 0) < 240 and i.get("start") is not None])
    f1 = d2 = None
    if actions:
        fin_max = actions[0][1]
        trous = []
        for s, e in actions[1:]:
            if s - fin_max >= 240:
                trous.append((s - fin_max, fin_max, s))
            fin_max = max(fin_max, e)
        if trous:
            _, f1, d2 = max(trous)

    def minute(t):
        if f1 is None or t <= f1:
            return max(0.0, (t - debut) / 60.0)
        return (f1 - debut) / 60.0 + max(0.0, (t - d2) / 60.0)

    duree = minute(fin)
    score = {"own": 0, "adverse": 0}
    out = []
    joueurs = _new_convention_player_names(instances)
    mots = {"tries": {"ESSAI", "ESSAIS"}, "penalties": {"PENALITE", "PENALITES"},
            "conversions": {"TRANSFO", "TRANSFOS", "TRANSFORMATION", "TRANSFORMATIONS", "CONVERSION", "CONVERSIONS"}, "drops": {"DROP"}}

    def marqueur(e):
        return _scorer_name(instances, e, joueurs, mots)

    for e in events:
        score[e["side"]] += e["points"]
        sigle, nom = SCORE_KIND_LABEL[e["kind"]]
        out.append({"minute": round(minute(e["start"]), 1), "side": e["side"], "kind": e["kind"],
                    "sigle": sigle, "nom": nom, "points": e["points"], "joueur": marqueur(e),
                    "own": score["own"], "adverse": score["adverse"]})
    return {"events": out, "duree": max(80.0, duree), "mi_temps": round((f1 - debut) / 60.0, 1) if f1 is not None else None,
            "own": score["own"], "adverse": score["adverse"]}


def _fr1(v):
    """Nombre à une décimale, virgule française, sans « ,0 » inutile."""
    t = f"{v:.1f}".replace("-0.0", "0.0")
    return (t[:-2] if t.endswith(".0") else t).replace(".", ",")


def compute_season_score_evolution(timelines, finals=None):
    """Déroulé moyen des matchs : à partir des compute_score_timeline de chaque match (None ignoré),
    score moyen cumulé à chaque minute de jeu (UBB / adversaire), points marqués et encaissés par tranche de
    10 minutes, et quelques repères (premier score, écart à la mi-temps, matchs menés / remontés).
    `finals` : [(points UBB, points adverse) ou None] dans le même ordre, pour les résultats (score corrigé à la main
    prioritaire) ; à défaut le score déduit des actions codées."""
    lignes = []
    for i, tl in enumerate(timelines):
        if not tl:
            continue
        fin = (finals[i] if finals and i < len(finals) else None) or (tl["own"], tl["adverse"])
        if fin[0] is None or fin[1] is None:
            fin = (tl["own"], tl["adverse"])
        lignes.append((tl, fin))
    if not lignes:
        return None
    n = len(lignes)
    horizon = 80  # les actions après la 80e (arrêts de jeu) sont ramenées à la 80e minute

    def score_a(tl, side, m):
        v = 0
        for e in tl["events"]:
            if min(e["minute"], horizon) <= m:
                v = e[side]
            else:
                break
        return v

    minutes = list(range(0, horizon + 1))
    moy = {"own": [], "adverse": []}
    matchs = {"own": [], "adverse": []}
    for side in ("own", "adverse"):
        matchs[side] = [[score_a(tl, side, m) for m in minutes] for tl, _ in lignes]
        moy[side] = [round(sum(c[k] for c in matchs[side]) / n, 2) for k in range(len(minutes))]
    # tranches de 10 minutes : points marqués / encaissés par match (moyenne)
    nb_tr = horizon // 10
    tranches = []
    for t in range(nb_tr):
        a, b = t * 10, (t + 1) * 10
        dernier = t == nb_tr - 1
        po = pa = 0
        for tl, _ in lignes:
            for e in tl["events"]:
                if a <= e["minute"] < b or (dernier and e["minute"] >= b):
                    if e["side"] == "own":
                        po += e["points"]
                    else:
                        pa += e["points"]
        tranches.append({"de": a, "a": b, "own": round(po / n, 2), "adverse": round(pa / n, 2), "ecart": round((po - pa) / n, 2)})
    # repères
    prem_o = [next((e["minute"] for e in tl["events"] if e["side"] == "own"), None) for tl, _ in lignes]
    prem_a = [next((e["minute"] for e in tl["events"] if e["side"] == "adverse"), None) for tl, _ in lignes]
    moyenne = lambda v: round(sum(v) / len(v), 1) if v else None
    ecarts_mt, menes, gagnes_menes, perdus_menes, remontes, nb_mt = [], 0, 0, 0, 0, 0
    for tl, (fo, fa) in lignes:
        mt = tl.get("mi_temps")
        if mt is None:
            continue
        nb_mt += 1
        so, sa = score_a(tl, "own", mt), score_a(tl, "adverse", mt)
        ecarts_mt.append(so - sa)
        if so > sa:
            menes += 1
            gagnes_menes += 1 if fo > fa else 0
        elif so < sa:
            perdus_menes += 1
            remontes += 1 if fo > fa else 0
    victoires = sum(1 for _, (fo, fa) in lignes if fo > fa)
    return {"n": n, "minutes": minutes, "horizon": horizon, "moy": moy, "matchs": matchs, "tranches": tranches,
            "premier_own": moyenne([x for x in prem_o if x is not None]), "premier_adv": moyenne([x for x in prem_a if x is not None]),
            "ecart_mt": moyenne(ecarts_mt), "nb_mt": nb_mt, "menes": menes, "gagnes_menes": gagnes_menes,
            "menes_contre": perdus_menes, "remontes": remontes, "victoires": victoires,
            "own": round(moy["own"][-1], 1), "adverse": round(moy["adverse"][-1], 1)}


def render_season_score_svg(r):
    """Courbes du score moyen cumulé UBB / adversaire (courbes de chaque match en fond, très pâles)."""
    W, H, L, R, T, B = 1000, 400, 46, 28, 34, 42
    dur = r["horizon"]
    vmax = max(max(max(c) for c in r["matchs"]["own"]), max(max(c) for c in r["matchs"]["adverse"]), 10)
    ymax = int(math.ceil(vmax / 5.0) * 5)
    X = lambda m: L + (W - L - R) * m / dur
    Y = lambda v: T + (H - T - B) * (1 - v / float(ymax))
    parts = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Score moyen au fil du match" '
             f'style="max-width:100%;height:auto;font-family:\'Barlow Condensed\',sans-serif">']
    for v in range(0, ymax + 1, 5 if ymax <= 40 else 10):
        parts.append(f'<line x1="{L}" x2="{W-R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#e8d9d1"/>'
                     f'<text x="{L-8}" y="{Y(v)+4:.1f}" text-anchor="end" font-size="12" fill="#7a6a63">{v}</text>')
    for m in range(0, dur + 1, 10):
        parts.append(f'<text x="{X(m):.1f}" y="{H-18}" text-anchor="middle" font-size="12" fill="#7a6a63">{m}\'</text>')
    x = X(40)
    parts.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{T-6}" y2="{H-B}" stroke="#a5305f" stroke-dasharray="5 4"/>'
                 f'<text x="{x:.1f}" y="{T-12}" text-anchor="middle" font-size="12" font-weight="700" fill="#a5305f">MI-TEMPS</text>')
    mins = r["minutes"]
    for side, col in (("adverse", "#6b7a8f"), ("own", "#7b1b46")):
        for c in r["matchs"][side]:
            pts = " ".join(f"{X(m):.1f},{Y(v):.1f}" for m, v in zip(mins, c))
            parts.append(f'<polyline points="{pts}" fill="none" stroke="{col}" stroke-opacity=".16" stroke-width="2" stroke-linejoin="round"/>')
    for side, col, w in (("adverse", "#6b7a8f", 4), ("own", "#7b1b46", 5)):
        pts = " ".join(f"{X(m):.1f},{Y(v):.1f}" for m, v in zip(mins, r["moy"][side]))
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{col}" stroke-width="{w}" stroke-linejoin="round" stroke-linecap="round"/>')
    fo, fa = r["own"], r["adverse"]
    parts.append(f'<text x="{W-R}" y="{Y(fo)-14:.1f}" text-anchor="end" font-size="20" font-weight="800" fill="#7b1b46">UBB {_fr1(fo)}</text>')
    dy = Y(fa) + (24 if abs(Y(fa) - Y(fo)) < 26 else -14)
    parts.append(f'<text x="{W-R}" y="{dy:.1f}" text-anchor="end" font-size="20" font-weight="800" fill="#6b7a8f">Adversaires {_fr1(fa)}</text>')
    parts.append("</svg>")
    return "".join(parts)


def render_season_tranches_svg(r):
    """Points marqués / encaissés par tranche de 10 minutes (moyenne par match) et écart moyen."""
    W, H, L, R, T, B = 1000, 340, 46, 28, 24, 66
    tr = r["tranches"]
    vmax = max([max(t["own"], t["adverse"]) for t in tr] + [3])
    ymax = int(math.ceil(vmax / 2.0) * 2)
    Y = lambda v: T + (H - T - B) * (1 - v / float(ymax))
    cw = (W - L - R) / len(tr)
    parts = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Points par tranche de 10 minutes" '
             f'style="max-width:100%;height:auto;font-family:\'Barlow Condensed\',sans-serif">']
    for v in range(0, ymax + 1, 2 if ymax <= 12 else 5):
        parts.append(f'<line x1="{L}" x2="{W-R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#e8d9d1"/>'
                     f'<text x="{L-8}" y="{Y(v)+4:.1f}" text-anchor="end" font-size="12" fill="#7a6a63">{v}</text>')
    bw = cw * 0.3
    for i, t in enumerate(tr):
        cx = L + cw * (i + 0.5)
        for dx, key, col in ((-bw - 2, "own", "#7b1b46"), (2, "adverse", "#6b7a8f")):
            y = Y(t[key])
            parts.append(f'<rect x="{cx+dx:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{max(0, Y(0)-y):.1f}" rx="3" fill="{col}"/>'
                         f'<text x="{cx+dx+bw/2:.1f}" y="{y-5:.1f}" text-anchor="middle" font-size="14" font-weight="700" fill="{col}">{_fr1(t[key])}</text>')
        lab = f"{t['de']}-{t['a']}'"
        parts.append(f'<text x="{cx:.1f}" y="{H-B+20}" text-anchor="middle" font-size="14" fill="#7a6a63">{lab}</text>')
        e = t["ecart"]
        col = "#2a7d4f" if e > 0 else ("#b3261e" if e < 0 else "#7a6a63")
        parts.append(f'<text x="{cx:.1f}" y="{H-B+44}" text-anchor="middle" font-size="17" font-weight="800" fill="{col}">{("+" if e > 0 else "")}{_fr1(e)}</text>')
    parts.append(f'<text x="{L-8}" y="{H-B+44}" text-anchor="end" font-size="12" fill="#7a6a63">écart</text>')
    parts.append("</svg>")
    return "".join(parts)


def compute_cartons(instances):
    """Cartons du match (label « Carton jaune / rouge », ou groupe Carton) : côté, joueur (UBB seulement, l'adversaire
    n'est pas tagué joueur par joueur), couleur et minute de jeu (mi-temps retirée). Trié par minute."""
    if not instances:
        return []
    adv_token = _detect_adverse_token(instances)
    joueurs = _new_convention_player_names(instances)
    debut = min((i.get("start") or 0) for i in instances if i.get("start") is not None)
    actions = sorted([(i.get("start") or 0, i.get("end") or i.get("start") or 0) for i in instances
                      if (i.get("end") or 0) - (i.get("start") or 0) < 240 and i.get("start") is not None])
    f1 = d2 = None
    if actions:
        fin_max = actions[0][1]
        trous = []
        for s, e in actions[1:]:
            if s - fin_max >= 240:
                trous.append((s - fin_max, fin_max, s))
            fin_max = max(fin_max, e)
        if trous:
            _, f1, d2 = max(trous)

    def minute(t):
        if f1 is None or t <= f1:
            return max(0.0, (t - debut) / 60.0)
        return (f1 - debut) / 60.0 + max(0.0, (t - d2) / 60.0)

    out, vus = [], set()
    for inst in instances:
        code = _normalize_tag(inst.get("code_raw"))
        tokens = code.split()
        couleur = None
        for lab in inst.get("labels") or []:
            t = _normalize_tag(lab.get("text"))
            g = _normalize_tag(lab.get("group"))
            if "ROUGE" in t and (g in DISCIPLINE_CARD_GROUPS or "CARTON" in t or g == "DISCIPLINES"):
                couleur = "R"
                break
            if "JAUNE" in t and (g in DISCIPLINE_CARD_GROUPS or "CARTON" in t or g == "DISCIPLINES"):
                couleur = "J"
        if not couleur:
            continue
        if code in joueurs:
            side, nom = "own", inst.get("code_raw")
        elif len(tokens) == 2 and tokens[1] == "DISCIPLINES":
            side = "own" if tokens[0] == "UBB" else "adverse"
            nom = None
        else:
            continue
        cle = (side, nom, couleur, round(inst.get("start") or 0))
        if cle in vus:
            continue
        vus.add(cle)
        out.append({"side": side, "joueur": nom, "couleur": couleur, "minute": round(minute(inst.get("start") or 0), 1),
                    "t": inst.get("start") or 0})
    out.sort(key=lambda c: c["minute"])
    return out


def render_score_timeline_svg(r, adverse_name="Adversaire"):
    """Courbe en escalier du score cumulé (UBB en bordeaux, adversaire en gris-bleu), marqueurs E / T / P / D
    sur chaque action, mi-temps en pointillé. Rendu côté serveur, sans bibliothèque."""
    from html import escape
    W, H, L, R, T, B = 1000, 400, 46, 28, 34, 42
    dur = r["duree"]
    ymax = max(10, max(r["own"], r["adverse"]))
    ymax = int(math.ceil(ymax / 5.0) * 5)
    X = lambda m: L + (W - L - R) * m / dur
    Y = lambda v: T + (H - T - B) * (1 - v / float(ymax))
    parts = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="Évolution du score au fil du match" '
             f'style="max-width:100%;height:auto;font-family:\'Barlow Condensed\',sans-serif">']
    for v in range(0, ymax + 1, 5 if ymax <= 40 else 10):
        parts.append(f'<line x1="{L}" x2="{W-R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#e8d9d1"/>'
                     f'<text x="{L-8}" y="{Y(v)+4:.1f}" text-anchor="end" font-size="12" fill="#7a6a63">{v}</text>')
    for m in range(0, int(dur) + 1, 10):
        parts.append(f'<text x="{X(m):.1f}" y="{H-18}" text-anchor="middle" font-size="12" fill="#7a6a63">{m}\'</text>')
    if r.get("mi_temps"):
        x = X(r["mi_temps"])
        parts.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{T-6}" y2="{H-B}" stroke="#a5305f" stroke-dasharray="5 4"/>'
                     f'<text x="{x:.1f}" y="{T-12}" text-anchor="middle" font-size="12" font-weight="700" fill="#a5305f">MI-TEMPS</text>')
    for side, col, w in (("adverse", "#6b7a8f", 3), ("own", "#7b1b46", 4)):
        pts, cur, last_x = [f"{X(0):.1f},{Y(0):.1f}"], 0, X(0)
        for e in r["events"]:
            if e["side"] != side:
                continue
            pts.append(f"{X(e['minute']):.1f},{Y(cur):.1f}")
            cur = e[side]
            pts.append(f"{X(e['minute']):.1f},{Y(cur):.1f}")
        pts.append(f"{X(dur):.1f},{Y(cur):.1f}")
        parts.append(f'<polyline points="{" ".join(pts)}" fill="none" stroke="{col}" stroke-width="{w}" stroke-linejoin="round"/>')
    for e in r["events"]:
        col = "#7b1b46" if e["side"] == "own" else "#6b7a8f"
        cx, cy = X(e["minute"]), Y(e[e["side"]])
        qui = "UBB" if e["side"] == "own" else adverse_name
        parts.append(f'<g><title>{escape(str(int(e["minute"])))}\' · {escape(qui)} · {e["nom"]} (+{e["points"]}) · {e["own"]}-{e["adverse"]}</title>'
                     f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="10" fill="{col}" stroke="#fff" stroke-width="2"/>'
                     f'<text x="{cx:.1f}" y="{cy+4:.1f}" text-anchor="middle" font-size="12" font-weight="800" fill="#fff">{e["sigle"]}</text></g>')
    parts.append(f'<text x="{W-R}" y="{Y(r["own"])-14:.1f}" text-anchor="end" font-size="20" font-weight="800" fill="#7b1b46">UBB {r["own"]}</text>')
    dy = Y(r["adverse"]) + (24 if abs(Y(r["adverse"]) - Y(r["own"])) < 26 else -14)
    parts.append(f'<text x="{W-R}" y="{dy:.1f}" text-anchor="end" font-size="20" font-weight="800" fill="#6b7a8f">{escape(adverse_name)} {r["adverse"]}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _new_convention_code_match(tokens, suffix_tokens, adv_token=None):
    """Vrai si un code normalisé (déjà splitté en tokens) est bien 'UBB <suffixe>' ou
    '<Adverse> <suffixe>' (mot générique 'ADV'/'ADVERSE', ou le vrai nom de l'adversaire
    détecté pour ce match et passé en 'adv_token') — ex: suffix_tokens=['TOUCHES']
    matche 'UBB Touches' mais pas 'UBB Jeu touches' (3 tokens, contient 'JEU' en plus).
    Évite les faux positifs entre codes proches (ex: Touches vs Jeu touches, Mêlées vs
    Jeu mêlées)."""
    if len(tokens) != 1 + len(suffix_tokens):
        return False
    if tokens[0] not in ("UBB", "ADV", "ADVERSE") and tokens[0] != adv_token:
        return False
    return tokens[1:] == suffix_tokens


# Zones de terrain de la nouvelle convention, telles que définies par le staff :
# depuis notre ligne vers celle de l'adversaire, ROUGE et COP sont dans notre camp,
# RUMBLE et GOLD dans le camp adverse. Les mêmes zones vues du camp adverse portent
# le suffixe "A" et sont donc inversées (GOLD A / RUMBLE A = dans notre camp).
ZONE_OWN_HALF = {"ROUGE", "COP"}
ZONE_ADVERSE_HALF = {"RUMBLE", "GOLD"}
# Les quatre zones dans l'ordre de notre sens d'attaque (de notre ligne vers celle de l'adversaire),
# et leur équivalent vu du camp adverse (leur Gold = nos 22 m = notre Rouge).
ZONES_TERRAIN = ("ROUGE", "COP", "RUMBLE", "GOLD")
ZONE_MIROIR = {"GOLD": "ROUGE", "RUMBLE": "COP", "COP": "RUMBLE", "ROUGE": "GOLD"}

# Groupe de labels porté par les codes joueurs, qui recense leurs actions (passes,
# contacts, offloads, pénalités concédées, essais...). C'est la source qui fait foi
# pour les totaux du rapport vidéo, y compris quand un autre groupe semble parler de
# la même chose. "Oflloads" est orthographié ainsi dans le tagging : on accepte les
# variantes pour ne pas dépendre d'une coquille.
PLAYER_ACTION_GROUP = "JOUEURS OFF"
PLAYER_ACTION_OFFLOAD = {"OFLLOADS", "OFFLOADS", "OFLLOAD", "OFFLOAD", "OFLOAD", "OFLOADS"}
PLAYER_ACTION_PENALTY = {"PENALITE", "PENALITES"}


# Libellés acceptés pour la ligne d'équipe des défenseurs battus (après normalisation).
TEAM_DEF_BATTUS_SUFFIXES = {"DEF BATTUS", "DEF BATTU", "DEFENSEURS BATTUS", "DEFENSEUR BATTU"}


def team_def_battus_lines(instances):
    """Instances « UBB DEF BATTUS » du XML (une ligne = un défenseur battu de l'équipe,
    qualifiée Ring / Corde, avec son label Chrono). Liste vide si le fichier n'a pas cette
    ligne (anciens fichiers).

    Comme pour les offloads, c'est elle qui fait foi pour le TOTAL et pour la répartition par
    tranche (même source que Ring / Corde, donc les trois chiffres de la page concordent) ;
    les labels « DEF BATTUS » posés sur les joueurs restent le repli et servent à les
    attribuer à un joueur. Cas Bordeaux-Biarritz : 17 lignes d'équipe contre 18 labels joueurs,
    l'écart tombant dans la tranche 60-80."""
    lignes = []
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if len(tokens) >= 2 and tokens[0] == "UBB" and " ".join(tokens[1:]) in TEAM_DEF_BATTUS_SUFFIXES:
            lignes.append(inst)
    return lignes


def count_team_offloads(instances):
    """Nombre de lignes « UBB Offloads » du XML (une instance = un offload de l'équipe,
    qualifiée Super / Positif gardé / Négatif gardé / Perdu). Renvoie 0 si le fichier n'a
    pas cette ligne (anciens fichiers).

    Quand elle existe, c'est elle qui fait foi pour le TOTAL d'offloads (demande de Téo,
    match Bordeaux-Biarritz : 17 lignes, alors que les labels « Offloads » posés sur les
    joueurs en donnaient 18). Les labels des joueurs servent à les attribuer à un joueur
    et restent le repli quand la ligne d'équipe n'existe pas. Une seule fonction pour la
    page Review et le Bilan attaque, pour qu'elles affichent toujours le même chiffre."""
    total = 0
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if len(tokens) == 2 and tokens[0] == "UBB" and tokens[1] in PLAYER_ACTION_OFFLOAD:
            total += 1
    return total


def _new_convention_zone_side(tokens, adv_token=None):
    """Pour un code de zone ("GOLD", "COP A", "USC COP"...), renvoie quelle équipe
    occupe le terrain adverse pendant cette séquence : 'own' si le ballon est dans le
    camp adverse, 'adverse' s'il est dans le nôtre. Renvoie None si ce n'est pas un code
    de zone.

    Une zone vue du camp adverse s'écrit soit avec le suffixe "A" ("GOLD A"), soit
    préfixée par le nom de l'adversaire ("USC GOLD", détecté par _detect_adverse_token) :
    dans les deux cas elle est inversée (leur Gold = nos 22m). Validé sur USC-UBB :
    55,3 % / 44,7 % contre 55,1 % / 44,9 % au rapport (60/40 sans les zones préfixées)."""
    if (adv_token and len(tokens) == 2 and tokens[0] in ({adv_token, "ADV", "ADVERSE"})
            and tokens[1] in (ZONE_OWN_HALF | ZONE_ADVERSE_HALF)):
        tokens = [tokens[1], "A"]
    if not tokens or tokens[0] not in (ZONE_OWN_HALF | ZONE_ADVERSE_HALF):
        return None
    if len(tokens) > 2 or (len(tokens) == 2 and tokens[1] != "A"):
        return None
    is_adverse_zone = len(tokens) == 2  # suffixe "A" : zone vue du camp adverse
    in_adverse_half = tokens[0] in ZONE_ADVERSE_HALF
    if is_adverse_zone:
        in_adverse_half = not in_adverse_half
    return "own" if in_adverse_half else "adverse"


def _new_convention_period(inst):
    """Tranche de jeu (0-20, 20-40...) d'une instance, lue sur son label "Chrono"."""
    for lab in inst.get("labels") or []:
        if _normalize_tag(lab.get("group")) == "CHRONO":
            return (lab.get("text") or "").strip() or None
    return None


def compute_new_convention_overview(instances):
    """Métriques de synthèse façon page 'REVIEW' du rapport vidéo, calculées de façon
    fiable pour la nouvelle convention de tagging (Journée 1+) : touches, mêlées,
    discipline, franchissements, offloads, gain de ligne d'avantage, réussite au
    plaquage (snipers), possession, occupation, temps de jeu effectif, pertes de balle.
    Renvoie None si aucun de ces codes n'existe dans ce match (ancienne convention, ou
    pas encore taggé).

    Volontairement absents (pas taguables avec cette convention, voir échanges avec le
    staff) : détail offensif/défensif de la discipline, occupation du terrain (carte de
    chaleur dans le rapport), répartition des points par quart-temps."""
    touches = {"own": [], "adverse": []}
    melees = {"own": [], "adverse": []}
    disciplines = {"own": 0, "adverse": 0}
    breaks = {"own": 0, "adverse": 0}
    pdb = {"own": 0, "adverse": 0}
    penalties_own = 0
    gla_plus = gla_minus = 0
    offload_own = 0
    offload_adverse = 0
    snipers_ok = snipers_rates = 0
    possession = {"own": 0.0, "adverse": 0.0}
    possession_periods = defaultdict(lambda: {"own": 0.0, "adverse": 0.0})
    occupation = {"own": 0.0, "adverse": 0.0}
    occupation_periods = defaultdict(lambda: {"own": 0.0, "adverse": 0.0})
    # Temps par zone, pour les terrains de la page Review. Possession : zone vue du camp de
    # l'équipe qui a le ballon (les codes de zone nus suivent la possession UBB, les codes
    # préfixés / suffixés « A » celle de l'adversaire : vérifié sur les 4 matchs). Occupation :
    # tranche du terrain vue de notre camp (une zone de l'adversaire est ramenée à son
    # équivalent côté UBB : leur Gold = notre Rouge).
    zone_poss = {"own": defaultdict(float), "adverse": defaultdict(float)}
    zone_band = defaultdict(float)
    # Repli quand le fichier n'a pas de label « Chrono » : tranche estimée d'après l'horloge de jeu.
    _minute_q = _game_minute_fn(instances)[0] if instances else None
    poss_q_est = defaultdict(lambda: {"own": 0.0, "adverse": 0.0})
    occ_q_est = defaultdict(lambda: {"own": 0.0, "adverse": 0.0})
    _qlab = lambda inst: ("0-20", "20-40", "40-60", "60-80")[min(3, int(_minute_q(inst.get("start") or 0) // 20))]
    bip_durations = []
    found = False
    adv_token = _detect_adverse_token(instances)

    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if not tokens:
            continue
        if tokens[0] == "UBB":
            side = "own"
        elif tokens[0] in ("ADV", "ADVERSE") or (adv_token and tokens[0] == adv_token):
            side = "adverse"
        else:
            side = None

        if _is_bip_code(inst.get("code_raw")):
            # Temps de jeu effectif : chaque code "BIP" / "Ball in play" (nom utilisé
            # dans les fichiers 2026) est une séquence ballon en jeu (l'autre face de la
            # pièce étant les codes "TIME OFF", non comptés ici).
            found = True
            bip_durations.append(max(inst.get("duration") or 0, 0))
            continue

        zone_side = _new_convention_zone_side(tokens, adv_token)
        if zone_side:
            # Occupation du terrain = temps passé dans le camp adverse. Zones nues : COP
            # et ROUGE dans notre camp, GOLD et RUMBLE dans le camp adverse — et
            # inversement pour les zones vues du camp adverse ("GOLD A" ou "USC GOLD"),
            # qui se situent donc dans notre camp.
            found = True
            seconds = max(inst.get("duration") or 0, 0)
            occupation[zone_side] += seconds
            occ_q_est[_qlab(inst)][zone_side] += seconds
            _zt = [t for t in tokens if t in (ZONE_OWN_HALF | ZONE_ADVERSE_HALF)]
            if _zt:
                _vue_adverse = len(tokens) == 2  # suffixe « A » ou préfixe adverse
                zone_poss["adverse" if _vue_adverse else "own"][_zt[0]] += seconds
                zone_band[ZONE_MIROIR[_zt[0]] if _vue_adverse else _zt[0]] += seconds
            period = _new_convention_period(inst)
            if period:
                occupation_periods[period][zone_side] += seconds
        elif _new_convention_code_match(tokens, ["POSSESSION"], adv_token):
            # % de possession = temps total "UBB POSSESSION" vs "<Adverse> POSSESSION"
            # (méthode confirmée par le staff, conforme au rapport vidéo).
            found = True
            seconds = max(inst.get("duration") or 0, 0)
            possession[side] += seconds
            if side:
                poss_q_est[_qlab(inst)][side] += seconds
            period = _new_convention_period(inst)
            if period:
                possession_periods[period][side] += seconds
        elif _new_convention_code_match(tokens, ["TOUCHES"], adv_token):
            found = True
            touches[side].append(inst)
        elif (_new_convention_code_match(tokens, ["MELEES"], adv_token)
              or _new_convention_code_match(tokens, ["MELEE"], adv_token)):
            # « Mêlée » au singulier (codage d'un analyste extérieur) = même chose que « Mêlées ».
            found = True
            melees[side].append(inst)
        elif _new_convention_code_match(tokens, ["DISCIPLINES"], adv_token):
            found = True
            disciplines[side] += 1
        elif _new_convention_code_match(tokens, ["BREAK"], adv_token):
            found = True
            breaks[side] += 1
        elif _new_convention_code_match(tokens, ["PDB"], adv_token):
            # Pertes de balle. Comme partout dans cette convention, le préfixe désigne
            # l'équipe qui subit l'action : "UBB PDB" = ballon perdu par nous, "<Adverse>
            # PDB" = ballon perdu par l'adversaire (donc récupéré par nous).
            found = True
            pdb[side] += 1
        elif _new_convention_code_match(tokens, ["GLA"], adv_token) and side == "own":
            found = True
            for lab in inst.get("labels") or []:
                txt = _normalize_tag(lab.get("text"))
                if txt.endswith("+"):
                    gla_plus += 1
                elif txt.endswith("-"):
                    gla_minus += 1
        elif side == "adverse" and (_new_convention_code_match(tokens, ["OFLOAD"], adv_token)
                                    or _new_convention_code_match(tokens, ["OFFLOAD"], adv_token)):
            # "<Adverse> Ofload" (offloads adverses, comptés directement). Réservé au côté
            # adverse : une ligne « UBB Offload » est à nous, comptée par count_team_offloads.
            found = True
            offload_adverse += 1
        elif side is None:
            # Codes joueurs individuels (ex: "HUTTEAU") : chez nous, les actions sont
            # tagués comme des labels sur l'instance du joueur concerné, pas comme des
            # codes séparés (contrairement au camp adverse, qui n'est pas détaillé
            # joueur par joueur).
            for lab in inst.get("labels") or []:
                group = _normalize_tag(lab.get("group"))
                if group == PLAYER_ACTION_GROUP:
                    # Groupe de référence du rapport vidéo : c'est lui qui fait foi pour
                    # compter les actions, et pas les groupes qui ne font que les
                    # qualifier (le groupe "Offload" porte un +/-/= sur certaines
                    # actions, mais en compte une de plus que le rapport).
                    action = _normalize_tag(lab.get("text"))
                    if action in PLAYER_ACTION_OFFLOAD:
                        offload_own += 1
                    elif action in PLAYER_ACTION_PENALTY:
                        penalties_own += 1
                elif group == "SNIPERS":
                    # "Sniper" = plaquage réussi, "Sniper raté" = plaquage manqué. Les
                    # autres valeurs du même groupe (+/-/=, Haut/Bas) qualifient le
                    # plaquage sans dire s'il a abouti : on les ignore ici.
                    txt = _normalize_tag(lab.get("text"))
                    if txt == "SNIPER":
                        snipers_ok += 1
                        found = True
                    elif txt in ("SNIPER RATE", "SNIPER RATE."):
                        snipers_rates += 1
                        found = True

    if not found:
        return None

    def _pct(rows):
        if not rows:
            return {"total": 0, "won": 0, "lost": 0, "pct": None,
                    "tqb_plus": 0, "tqb_pct": None}
        won = lost = tqb_plus = 0
        for inst in rows:
            vals = {_normalize_tag(lab.get("text")) for lab in (inst.get("labels") or [])
                    if _normalize_tag(lab.get("group")) == "CONQUETE"}
            if "GAGNE" in vals:
                won += 1
                # TQB = qualité du ballon sur les conquêtes GAGNÉES uniquement
                # (une conquête perdue n'a pas de ballon à qualifier). Vérifié contre
                # le rapport vidéo : 6/7 = 85,7 % et 15/17 = 88,2 %.
                if "TQB +" in vals:
                    tqb_plus += 1
            elif "PERDU" in vals:
                lost += 1
        decided = won + lost
        return {"total": len(rows), "won": won, "lost": lost,
                "pct": round(100 * won / decided, 1) if decided else None,
                "tqb_plus": tqb_plus,
                "tqb_pct": round(100 * tqb_plus / won, 1) if won else None}

    gla_decided = gla_plus + gla_minus
    snipers_total = snipers_ok + snipers_rates

    def _share(totals, periods):
        """Met en forme un partage de temps nous/eux : secondes, % et détail par
        tranche de jeu (même structure que les anciens calculs, pour alimenter les
        graphiques existants sans les modifier)."""
        grand_total = totals["own"] + totals["adverse"]
        by_period = {}
        for period in sorted(periods, key=lambda p: POSSESSION_QUARTER_ORDER.index(p)
                             if p in POSSESSION_QUARTER_ORDER else 99):
            own_s = periods[period]["own"]
            adv_s = periods[period]["adverse"]
            tot = own_s + adv_s
            by_period[period] = {
                "own": round(own_s, 1), "adverse": round(adv_s, 1),
                "own_pct": round(own_s / tot * 100) if tot else None,
                "adverse_pct": round(adv_s / tot * 100) if tot else None,
            }
        return {
            "own_seconds": round(totals["own"], 1),
            "adverse_seconds": round(totals["adverse"], 1),
            "own_pct": round(100 * totals["own"] / grand_total, 1) if grand_total else None,
            "adverse_pct": round(100 * totals["adverse"] / grand_total, 1) if grand_total else None,
            "by_period": by_period,
        }

    bip_total = sum(bip_durations)
    return {
        "ball_in_play": {
            "duration": round(bip_total, 1),
            "duration_fmt": _fmt_mmss(bip_total),
            "pct_match": round(bip_total / MATCH_DURATION_REF_SECONDS * 100) if bip_total else 0,
            "sequences": _bucket_durations(bip_durations) if bip_durations else None,
        },
        "possession": dict(_share(possession, possession_periods), by_quarter_est=_share(possession, poss_q_est)["by_period"], zones={
            side: {z: round(zone_poss[side].get(z, 0.0)) for z in ZONES_TERRAIN} for side in ("own", "adverse")}),
        "occupation": dict(_share(occupation, occupation_periods), by_quarter_est=_share(occupation, occ_q_est)["by_period"], zones={
            z: round(zone_band.get(z, 0.0)) for z in ZONES_TERRAIN}),
        "plaquage": {
            "reussis": snipers_ok, "rates": snipers_rates, "total": snipers_total,
            "pct": round(100 * snipers_ok / snipers_total, 1) if snipers_total else None,
        },
        "touches": {"own": _pct(touches["own"]), "adverse": _pct(touches["adverse"])},
        "melees": {"own": _pct(melees["own"]), "adverse": _pct(melees["adverse"])},
        # Côté UBB : le code « UBB DISCIPLINES » (une faute = un code) fait foi, comme sur la page
        # Discipline. Avant, les labels « Pénalité » des joueurs passaient en premier : sur un XML où
        # seules quelques fautes portent aussi ce label, la Review affichait 3 au lieu de 13. Ces
        # labels ne servent plus que de repli pour les fichiers sans code « UBB DISCIPLINES ».
        # Côté adverse, seul le code existe : les joueurs d'en face ne sont pas tagués.
        "discipline": {
            "own": disciplines["own"] or penalties_own,
            "adverse": disciplines["adverse"],
        },
        "break": breaks,
        "pdb": pdb,
        # Total d'équipe = lignes « UBB Offloads » si le fichier en a, sinon labels des joueurs.
        "offload": {"own": count_team_offloads(instances) or offload_own, "adverse": offload_adverse},
        "gain_line": {
            "plus": gla_plus, "total": gla_decided,
            "pct": round(100 * gla_plus / gla_decided, 1) if gla_decided else None,
        },
    }


# ---- CSC : Chasseur / Sniper / Combattant -----------------------------------
# Trois rôles défensifs suivis joueur par joueur dans le rapport vidéo. Chacun a son
# groupe de labels, porté par le code du joueur concerné, avec un qualificatif
# +/=/- sur l'action. Les snipers portent en plus la hauteur du plaquage.

def _csc_texts(inst, group):
    """Valeurs (normalisées) d'un groupe de labels sur une instance."""
    return [_normalize_tag(lab.get("text")) for lab in (inst.get("labels") or [])
            if _normalize_tag(lab.get("group")) == group]


def _csc_share(parts):
    """Ajoute à chaque compteur sa part en %, pour les barres de dominance. Chaque
    segment porte aussi son sens ("pos", "neu", "neg", "gold") : c'est lui qui décide
    de la couleur, plutôt que la position du segment dans la barre."""
    total = sum(count for _, count, _ in parts)
    return [{"label": label, "count": count, "tone": tone,
             "pct": round(100 * count / total, 1) if total else None}
            for label, count, tone in parts]


@memo_contenu
def compute_csc(instances):
    """Page "CSC" du rapport vidéo : Chasseur, Sniper et Combattant. Renvoie None si
    ce match n'a aucun de ces trois groupes de labels.

    Ce qui n'est pas tagué n'est pas inventé : les cases du rapport sans équivalent
    dans le XML (motif des fautes du sniper, notamment) ne sont pas calculées."""
    chasseur = {"total": 0, "plus": 0, "minus": 0, "ballons_gagnes": 0, "contre_ruck": 0}
    sniper = {"reussis": 0, "rates": 0, "plus": 0, "neutre": 0, "minus": 0,
              "bas": 0, "haut": 0, "fautes": 0}
    combattant = {"total": 0, "plus": 0, "neutre": 0, "minus": 0, "balle": 0}
    found = False

    for inst in instances:
        vals = _csc_texts(inst, "CHASSEUR")
        if vals:
            found = True
            if "CHASSEUR" in vals:
                chasseur["total"] += 1
                if "+" in vals:
                    chasseur["plus"] += 1
                elif "-" in vals:
                    chasseur["minus"] += 1
            if "BALLONS GAGNES" in vals:
                chasseur["ballons_gagnes"] += 1
            if "CONTRE RUCK" in vals:
                chasseur["contre_ruck"] += 1

        vals = _csc_texts(inst, "SNIPERS")
        if vals:
            found = True
            # "Fautes" du rapport : un plaquage qui s'accompagne d'une pénalité
            # attribuée au joueur.
            if "PENALITE" in _csc_texts(inst, PLAYER_ACTION_GROUP):
                sniper["fautes"] += 1
            if "SNIPER RATE" in vals:
                sniper["rates"] += 1
            if "SNIPER" in vals:
                sniper["reussis"] += 1
                if "+" in vals:
                    sniper["plus"] += 1
                elif "-" in vals:
                    sniper["minus"] += 1
                elif "=" in vals:
                    sniper["neutre"] += 1
                if "BAS" in vals:
                    sniper["bas"] += 1
                elif "HAUT" in vals:
                    sniper["haut"] += 1

        vals = _csc_texts(inst, "COMBATTANT")
        if vals and "COMBATTANT" in vals:
            found = True
            combattant["total"] += 1
            if "+" in vals:
                combattant["plus"] += 1
            elif "-" in vals:
                combattant["minus"] += 1
            elif "=" in vals:
                combattant["neutre"] += 1
            if "BALLE" in vals:
                combattant["balle"] += 1

    if not found:
        return None

    sniper_total = sniper["reussis"] + sniper["rates"]
    # "Combat au ballon" (définition de Téo) : le combattant vient assister le plaquage
    # en plaquant AU BALLON, pas à l'épaule ni en bas — label "Balle" du groupe
    # Combattant. % = combats "Balle" / combats tagués. Si aucun label "Balle" n'existe
    # dans le match, la donnée n'est pas taguée : None (« — »), pas un faux 0 %.
    return {
        "chasseur": {
            **chasseur,
            "dominance": _csc_share([("Gagnés", chasseur["plus"], "pos"),
                                     ("Perdus", chasseur["minus"], "neg")]),
        },
        "sniper": {
            **sniper,
            "total_tentes": sniper_total,
            "pct_rates": round(100 * sniper["rates"] / sniper_total, 1) if sniper_total else None,
            "dominance": _csc_share([("Positif", sniper["plus"], "pos"),
                                     ("Neutre", sniper["neutre"], "neu"),
                                     ("Négatif", sniper["minus"], "neg")]),
            "hauteur": _csc_share([("Bas", sniper["bas"], "pos"), ("Haut", sniper["haut"], "neg")]),
        },
        "combattant": {
            **combattant,
            # « Balle » n'est pas un résultat mais une façon de plaquer (au ballon) : un
            # combat « Balle » est aussi +, = ou −. Le mettre dans la barre le comptait deux
            # fois ; il a sa propre case « Combat au ballon ».
            "dominance": _csc_share([("Positif", combattant["plus"], "pos"),
                                     ("Neutre", combattant["neutre"], "neu"),
                                     ("Subis", combattant["minus"], "neg")]),
            "combat_ballon_pct": (round(100 * combattant["balle"] / combattant["total"], 1)
                                  if combattant["total"] and combattant["balle"] else None),
        },
    }


# ---- Discipline (page "DISCIPLINE" du rapport vidéo) --------------------------
# Catégories du rapport et libellés acceptés dans le groupe de labels « Catégorie »
# posé sur la faute du joueur (sinon saisie à la main sur la page Discipline).
DISCIPLINE_CATEGORIES = [
    # « Off » / « Def » / « Conquête » / « Autres » : labels du groupe Disciplines posés sur
    # le code « UBB Disciplines » (XML d'Agen, octobre 2026). Sur les codes joueurs, les
    # labels sont « Disciplines Off / Def » : ils ne sont pas pris pour une catégorie.
    ("Attack", {"ATTACK", "ATTAQUE", "OFFENSIVE", "OFF"}),
    ("Defence", {"DEFENCE", "DEFENSE", "DEFENSIVE", "DEF"}),
    ("Set Piece", {"SET PIECE", "CONQUETE", "CONQUETES", "PHASE STATIQUE", "PHASES STATIQUES", "MELEE", "TOUCHE"}),
    ("Other", {"OTHER", "AUTRE", "AUTRES"}),
]
DISCIPLINE_REASON_GROUPS = {"RAISON", "RAISONS", "MOTIF", "RAISON FAUTE"}
DISCIPLINE_CATEGORY_GROUPS = {"CATEGORIE", "CATEGORIE FAUTE", "TYPE FAUTE"}
DISCIPLINE_CARD_GROUPS = {"CARTON", "CARTONS"}


def _discipline_category(texts):
    for label, keys in DISCIPLINE_CATEGORIES:
        if texts & keys:
            return label
    return None


def _reasons_text(counter):
    """« Mêlée x3, Tirage maillot » : chaque raison avec son nombre d'occurrences."""
    return ", ".join(f"{r} x{n}" if n > 1 else r for r, n in counter.most_common())


def compute_team_discipline_counts(instances):
    """Pénalités concédées (codes « <EQUIPE> Disciplines ») : {'own': n, 'adverse': n}, ou
    None si le match n'en a aucune (ancienne convention)."""
    adv_token = _detect_adverse_token(instances)
    out = {"own": 0, "adverse": 0}
    found = False
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if len(tokens) == 2 and tokens[1] == "DISCIPLINES":
            if tokens[0] == "UBB":
                out["own"] += 1; found = True
            elif tokens[0] in ("ADV", "ADVERSE") or tokens[0] == adv_token:
                out["adverse"] += 1; found = True
    return out if found else None


_FORWARD_POSITIONS = {"Pilier", "Talonneur", "2ème ligne", "3ème ligne"}


def _name_key(name):
    return " ".join(_normalize_tag(name).replace("-", " ").replace(".", " ").split())


def _best_match(name, candidates, threshold=0.8):
    """Rapproche deux écritures d'un même joueur (« COMBRICK » / « Combrinck »,
    « POUY-TOKOTUU » / « Pouye Tokotuu »). Renvoie le candidat le plus proche ou None."""
    import difflib
    key = _name_key(name)
    best, score = None, 0
    for cand in candidates:
        ratio = difflib.SequenceMatcher(None, key, _name_key(cand)).ratio()
        ta, tb = key.split(), _name_key(cand).split()
        court, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
        if len(court) >= 2 and set(court) <= set(long_):
            ratio = max(ratio, 0.9)   # « LE NAOUR » / « Perdigon Le Naour »
        if ratio > score:
            best, score = cand, ratio
    return best if score >= threshold else None


def _roster_position(name):
    """Poste du joueur dans l'effectif du club (SQUAD_ROSTER), par rapprochement de nom."""
    flat = [(p, n) for p, names in SQUAD_ROSTER.items() for n in names]
    hit = _best_match(name.split(".")[-1], [n for _p, n in flat], threshold=0.75)
    return next((p for p, n in flat if n == hit), None) if hit else None


def _fautes_premiere_mi_temps(instances, par_periode, team):
    """Nos fautes en 1re mi-temps. D'après les labels Chrono quand ils couvrent TOUTES les fautes ;
    sinon (XML sans Chrono, ou posé sur quelques instances seulement : le chiffre tombait à 0 ou
    à 3 au lieu de 13 sur le total) d'après la pause du match, repérée dans la vidéo."""
    chrono = sum(par_periode["own"].get(q, 0) for q in ("0-20", "20-40"))
    total_own = (team or {}).get("own")
    if total_own is not None and sum(par_periode["own"].values()) == total_own:
        return chrono
    half_time = detect_half_time(instances)
    if half_time is None:
        return chrono
    return sum(1 for i in instances
               if _normalize_tag(i.get("code_raw")) == "UBB DISCIPLINES" and (i.get("start") or 0) < half_time)


@memo_contenu(ignore_disc_ind=True)
def compute_discipline(instances, row_order=None, cards=None, composition=None, manual=None):
    """Voir _compute_discipline_calcul. Un même affichage la demande 2 à 3 fois pour chaque match
    (fiche individuelle, radar, tableau) avec les mêmes données : calculée une seule fois par requête."""
    empreinte = hashlib.md5(repr((row_order, cards, composition, manual)).encode("utf-8", "replace")).hexdigest()
    res = _memo_instances("disc|" + empreinte, instances,
                          lambda: _compute_discipline_calcul(instances, row_order, cards, composition, manual))
    return copy.deepcopy(res)


def _compute_discipline_calcul(instances, row_order=None, cards=None, composition=None, manual=None):
    """Page "DISCIPLINE" du rapport : fautes par joueur (raison, carton), par période
    (nous / eux), par catégorie (Attack / Defence / Set Piece / Other), avec les
    compléments saisis à la main sur la page (`manual`, voir app.match_discipline_save).

    - Fautes d'équipe et par période : codes « UBB Disciplines » / « <ADV> Disciplines ».
    - Fautes par joueur : instances du joueur portant un label Disciplines (ou Joueurs
      Off « Pénalité ») ; corrigeables à la main.
    - Liste des joueurs : TOUTE la feuille de match (page Composition, sinon ordre des
      boutons Sportscode, sinon tous les joueurs du XML rangés avants puis 3/4).
    - Raison, détail par catégorie et cartons : labels « Raison » / « Catégorie » /
      « Carton » s'ils existent, sinon saisie à la main sur la page.
    `cards` : {nom: {"yellow": n, "red": n}} (page Composition)."""
    manual = manual or {}
    man_players = manual.get("players") or {}
    man_cats = manual.get("categories") or {}
    adv_token = _detect_adverse_token(instances)
    team_tokens = {"UBB", "ADV", "ADVERSE"} | ({adv_token} if adv_token else set())
    period_of = _period_lookup(instances)
    par_periode = {"own": Counter(), "adverse": Counter()}
    team = compute_team_discipline_counts(instances)
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if len(tokens) == 2 and tokens[1] == "DISCIPLINES":
            side = "own" if tokens[0] == "UBB" else ("adverse" if tokens[0] in team_tokens else None)
            q = period_of(inst)
            if side and q:
                par_periode[side][q] += 1

    players = {}
    categories = {label: {"count": 0, "reasons": Counter()} for label, _k in DISCIPLINE_CATEGORIES}

    def _reasons_of(groups):
        # Raison = descripteurs : groupe « Raison » (ou variantes) et tout libellé du groupe
        # Disciplines AUTRE que « Disciplines Off / Def » (décision de Téo : pas ceux-là).
        out = [t for g in DISCIPLINE_REASON_GROUPS for t in groups.get(g, []) if t]
        out += [t for t in groups.get("DISCIPLINES", [])
                if t and _normalize_tag(t) not in ("DISCIPLINES OFF", "DISCIPLINES DEF", "DISCIPLINE OFF", "DISCIPLINE DEF")
                and _discipline_category({_normalize_tag(t)}) is None]  # Off / Def / Conquête / Autres = catégorie
        return out

    def _category_of(groups, team_code=False):
        # Sur le code « UBB Disciplines », la catégorie peut aussi être dans le groupe Disciplines.
        gs = DISCIPLINE_CATEGORY_GROUPS | ({"DISCIPLINES"} if team_code else set())
        return _discipline_category({_normalize_tag(t) for g in gs for t in groups.get(g, [])})

    def _count_fault(code, groups, reasons, cat=None, t=None, cat_eq=None):
        row = players.setdefault(code, {"fautes": 0, "reasons": Counter(), "yellow": 0, "red": 0,
                                        "off": 0, "def": 0, "autre": 0, "temps": [],
                                        "liste": []})
        row["fautes"] += 1
        if t is not None:
            row["temps"].append(float(t))
        # Ventilation pour la fiche individuelle : catégorie de la faute d'équipe, à défaut
        # le label « Disciplines Off / Def » posé sur le joueur ; sinon « autres ».
        if cat is None:
            dd = {_normalize_tag(t) for t in groups.get("DISCIPLINES", [])}
            cat = "Attack" if "DISCIPLINES OFF" in dd else ("Defence" if "DISCIPLINES DEF" in dd else None)
        col = "off" if cat == "Attack" else "def" if cat == "Defence" else "autre"
        row[col] += 1
        # Colonne de la faute et catégorie d'équipe où elle est comptée, pour suivre les changements de type à la main.
        row["liste"].append((col, cat_eq or _category_of(groups) or "Other"))
        for r in reasons:
            row["reasons"][r] += 1
        for g in DISCIPLINE_CARD_GROUPS:
            for t in groups.get(g, []):
                nt = _normalize_tag(t)
                if "JAUNE" in nt or "YELLOW" in nt:
                    row["yellow"] += 1
                elif "ROUGE" in nt or "RED" in nt:
                    row["red"] += 1

    def _count_category(groups, reasons, cat=None):
        cat = cat or _category_of(groups)
        if cat:
            categories[cat]["count"] += 1
            for r in reasons:
                categories[cat]["reasons"][r] += 1

    # 1) Méthode recommandée : le nom du joueur fautif est un label posé sur le code
    #    « UBB Disciplines » lui-même (une faute = un code). Le total équipe et la somme
    #    des joueurs sont alors forcément cohérents.
    player_codes = sorted({(n or "").strip() for n in _new_convention_player_names(instances)}
                          | {n for n in (composition or []) if n})
    by_key = {_name_key(n): n for n in player_codes}
    team_faults_with_player = 0
    team_faults_paired = 0
    labels_hors_penalite = 0
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if not (len(tokens) == 2 and tokens[0] == "UBB" and tokens[1] == "DISCIPLINES"):
            continue
        groups, fautif = {}, None
        for lab in inst.get("labels") or []:
            text = (lab.get("text") or "").strip()
            groups.setdefault(_normalize_tag(lab.get("group")), []).append(text)
            if fautif is None and text:
                fautif = by_key.get(_name_key(text)) or (
                    _best_match(text, player_codes, threshold=0.85) if len(text) > 3 else None)
        if fautif:
            team_faults_with_player += 1
            reasons = _reasons_of(groups)
            _cat1 = _category_of(groups, team_code=True)
            _count_fault(fautif, groups, reasons, _cat1, inst.get("start"), _cat1)
            _count_category(groups, reasons, _cat1)

    # 2) Sinon (fichiers actuels) : les labels Disciplines posés sur les codes joueurs,
    #    rapprochés UN PAR UN des codes « UBB Disciplines » (le label joueur est posé
    #    quelques secondes après le code). Un label sans pénalité d'équipe au même moment
    #    est ignoré : le total joueurs ne peut plus dépasser le total équipe.
    labels_hors_penalite = 0
    if not team_faults_with_player:
        candidates = []
        for inst in instances:
            code = (inst.get("code_raw") or "").strip()
            tokens = _normalize_tag(code).split()
            if not tokens or tokens[0] in team_tokens:
                continue
            groups = {}
            for lab in inst.get("labels") or []:
                groups.setdefault(_normalize_tag(lab.get("group")), []).append((lab.get("text") or "").strip())
            disc = {_normalize_tag(t) for t in groups.get("DISCIPLINES", [])}
            joueurs_off = {_normalize_tag(t) for t in groups.get(PLAYER_ACTION_GROUP, [])}
            if disc or (joueurs_off & PLAYER_ACTION_PENALTY):
                candidates.append((inst.get("start") or 0, code, groups))
        team_insts = sorted(
            ((inst.get("start") or 0), {g: [((l.get("text") or "").strip()) for l in inst.get("labels") or []
                                            if _normalize_tag(l.get("group")) == g]
                                        for g in {_normalize_tag(l.get("group")) for l in inst.get("labels") or []}})
            for inst in instances if _normalize_tag(inst.get("code_raw")) == "UBB DISCIPLINES")
        used = set()
        if team_insts:
            for t0, tgroups in team_insts:
                best = None
                for k, (t, _c, _g) in enumerate(candidates):
                    if k in used or not (t0 - 15 <= t <= t0 + 25):
                        continue
                    if best is None or abs(t - t0) < abs(candidates[best][0] - t0):
                        best = k
                treasons = _reasons_of(tgroups)
                tcat = _category_of(tgroups, team_code=True)
                if best is not None:
                    used.add(best)
                    _t, code, groups = candidates[best]
                    reasons = _reasons_of(groups) + treasons
                    # Catégorie vague du code d'équipe (« Autres ») : le label « Disciplines Off / Def » du joueur prime.
                    _count_fault(code, groups, reasons, None if tcat == "Other" else tcat, t0, tcat)
                    _count_category(groups, reasons, tcat)
                elif tcat:
                    # Faute sans joueur rapproché : sa catégorie compte quand même pour l'équipe.
                    _count_category(tgroups, treasons, tcat)
            labels_hors_penalite = len(candidates) - len(used)
        else:
            used = set(range(len(candidates)))  # pas de code équipe : on garde tout
            for k in sorted(used):
                _t, code, groups = candidates[k]
                reasons = _reasons_of(groups)
                _count_fault(code, groups, reasons, None, _t)
                _count_category(groups, reasons)
        team_faults_paired = len(used)

    if team is None and not players:
        return None

    # --- Toute la feuille de match, dans l'ordre n°1 à 23 ---------------------------
    xml_names = sorted({(n or "").strip() for n in _new_convention_player_names(instances)} | set(players))
    entries = []  # (nom affiché, groupe)
    used = set()
    squad = [n for n in (composition or []) if n]
    ordered = squad or [n.strip() for n in (row_order or []) if n]
    if ordered:
        for idx, name in enumerate(ordered):
            code = name if name in xml_names else _best_match(name, [n for n in xml_names if n not in used])
            if code:
                used.add(code)
            groupe = "avants" if (idx < 8 or 15 <= idx < 20) else "3/4"
            entries.append(((code or name).upper(), code, groupe))
    rest = [n for n in xml_names if n not in used]
    if rest:
        pos_order = list(SQUAD_ROSTER.keys())
        def _sort_key(n):
            pos = _roster_position(n)
            return (0 if pos in _FORWARD_POSITIONS else 1, pos_order.index(pos) if pos in pos_order else 99, n)
        for n in sorted(rest, key=_sort_key):
            pos = _roster_position(n)
            entries.append((n.upper(), n, ("avants" if pos in _FORWARD_POSITIONS else "3/4") if pos else None))

    rows = []
    cat_adj = Counter()  # corrections de type saisies à la main : fautes déplacées d'une catégorie à l'autre
    for display, code, groupe in entries:
        auto = players.get(code) if code else None
        key = display
        man = man_players.get(key) or {}
        fautes_auto = auto["fautes"] if auto else 0
        fautes = man.get("fautes") if isinstance(man.get("fautes"), int) else fautes_auto
        card = _match_card(code or display, cards)
        carton = man.get("carton")
        if carton not in ("J", "R", ""):
            carton = "R" if ((auto or {}).get("red") or card.get("red")) else ("J" if ((auto or {}).get("yellow") or card.get("yellow")) else "")
        raison = man.get("raison") if man.get("raison") is not None else _reasons_text(auto["reasons"]) if auto else ""
        # Avant / 3/4 corrigeable à la main (joueur qui a joué devant ou derrière ce jour-là).
        if man.get("groupe") in ("avants", "3/4"):
            groupe = man["groupe"]
        # Ventilation off / déf / autres de la fiche individuelle. Une correction manuelle du total
        # (page Discipline) pèse sur « autres » en plus, ou retire d'abord autres, puis déf, puis off.
        split = {"off": (auto or {}).get("off", 0), "def": (auto or {}).get("def", 0), "autre": (auto or {}).get("autre", 0)}
        delta = fautes - sum(split.values())
        if delta > 0:
            split["autre"] += delta
        else:
            for k in ("autre", "def", "off"):
                take = min(split[k], -delta)
                split[k] -= take
                delta += take
        ms = man.get("split")
        if isinstance(ms, dict):
            # Répartition saisie à la main (Off / Déf / Conquête) : elle fait foi, le total en est la somme.
            split = {k: int(ms.get(k) or 0) for k in ("off", "def", "autre")}
            fautes = sum(split.values())
            # Fautes que le joueur avait déjà dans le XML et dont tu changes le type : elles changent aussi de
            # catégorie à droite (Off → Attack, Déf → Defence, Conq → Set Piece). Une faute ajoutée à un joueur
            # sans changement de type n'y touche pas : le code d'équipe l'a déjà comptée dans sa catégorie.
            a0 = {k: (auto or {}).get(k, 0) for k in ("off", "def", "autre")}
            moins = {k: a0[k] - split[k] for k in a0 if a0[k] > split[k]}
            plus = {k: split[k] - a0[k] for k in a0 if split[k] > a0[k]}
            n = min(sum(moins.values()), sum(plus.values()))
            liste = list((auto or {}).get("liste") or [])
            enleve = 0
            for k, v in moins.items():
                for _ in range(v):
                    if enleve >= n:
                        break
                    cat_src = next((c for col, c in liste if col == k), None)
                    if cat_src:
                        liste.remove((k, cat_src))
                        cat_adj[cat_src] -= 1
                    enleve += 1
            reste = n
            for k, v in plus.items():
                mis = min(v, reste)
                reste -= mis
                cat_adj["Attack" if k == "off" else "Defence" if k == "def" else "Set Piece"] += mis

        rows.append({"key": key, "name": display, "code": code, "fautes": fautes, "fautes_auto": fautes_auto,
                     "raison": raison, "carton": carton, "groupe": groupe, "split": split,
                     "temps": sorted((auto or {}).get("temps") or [])})

    cats = []
    for label, _k in DISCIPLINE_CATEGORIES:
        man = man_cats.get(label) or {}
        auto_reasons = [f"{r} x{n}" if n > 1 else r for r, n in categories[label]["reasons"].most_common()]
        count = man.get("count") if isinstance(man.get("count"), int) else max(0, categories[label]["count"] + cat_adj.get(label, 0))
        reasons_txt = man.get("reasons") if man.get("reasons") is not None else "\n".join(auto_reasons)
        cats.append({"label": label, "count": count, "count_auto": categories[label]["count"],
                     "reasons_text": reasons_txt,
                     "reasons": [l.strip() for l in (reasons_txt or "").splitlines() if l.strip()]})

    # Toutes les fautes d'équipe (codes « UBB Disciplines »), avec le joueur quand il est rattaché.
    evenements = []
    for inst in instances:
        if _normalize_tag(inst.get("code_raw")) != "UBB DISCIPLINES":
            continue
        t0 = inst.get("start") or 0
        types = [(l.get("text") or "").strip() for l in inst.get("labels") or []
                 if _normalize_tag(l.get("group")) == "DISCIPLINES" and (l.get("text") or "").strip()]
        joueur = next((r["name"] for r in rows if any(abs(t - t0) < 0.5 for t in r.get("temps") or [])), None)
        evenements.append({"t": float(t0), "type": " · ".join(types), "joueur": joueur})
    evenements.sort(key=lambda e: e["t"])

    return {
        "evenements": evenements,
        "team": team or {"own": None, "adverse": None},
        "par_periode": {side: {q: par_periode[side].get(q, 0) for q in POSSESSION_QUARTER_ORDER}
                        for side in ("own", "adverse")},
        "premiere_mi_temps": _fautes_premiere_mi_temps(instances, par_periode, team),
        "rows": rows,
        "avants": sum(r["fautes"] for r in rows if r["groupe"] == "avants"),
        "trois_quarts": sum(r["fautes"] for r in rows if r["groupe"] == "3/4"),
        "joueurs_total": sum(r["fautes"] for r in rows),
        "categories": cats,
        "raisons_taguees": any(r["raison"] for r in rows),
        # Pénalités d'équipe sans joueur rattaché, et labels joueurs sans pénalité d'équipe.
        "fautes_sans_joueur": ((team or {}).get("own") or 0) - (team_faults_with_player or team_faults_paired),
        "labels_hors_penalite": labels_hors_penalite,
        "methode_code_equipe": bool(team_faults_with_player),
    }


def _match_card(name, cards):
    """Cartons d'un joueur saisis sur la page Composition (noms écrits à la main, ex.
    « Combrinck » pour le code « COMBRICK ») : rapprochement tolérant aux fautes."""
    if not cards:
        return {}
    import difflib
    key = _normalize_tag(name).replace("-", " ").replace(".", " ")
    best, score = None, 0
    for other, val in cards.items():
        k2 = _normalize_tag(other).replace("-", " ").replace(".", " ")
        ratio = difflib.SequenceMatcher(None, key, k2).ratio()
        if ratio > score:
            best, score = val, ratio
    return (best or {}) if score >= 0.8 else {}


# ---- Touches (page "TOUCHES" du rapport vidéo) --------------------------------
TOUCHES_ZONES = ("ROUGE", "COP", "RUMBLE", "GOLD")


@memo_contenu
def compute_touches_page(instances, manual=None):
    """Nos touches dans l'ordre du match, pour la page TOUCHES du rapport.

    Lu dans le XML (codes « UBB Touches », groupe Conquête) : QB (TQB + = ✓, TQB − ou
    rien = ✗) et Résultat (Gagné = ✓, Perdu = ✗). Saisi à la main sur la page
    (`manual` = {clé: {"lancement", "lance", "annonce"}}) : le lancement annoncé
    (« 61 TANK », « 50 »...) et la validation du lancer et de l'annonce."""
    manual = manual or {}
    touches = sorted((i for i in instances if _normalize_tag(i.get("code_raw")) == "UBB TOUCHES"),
                     key=lambda i: i.get("start") or 0)
    # Zone de chaque touche : le code de zone (nue = notre ballon) qui démarre environ 6 à 11 s après le
    # début du code Touches (la touche est jouée ~8 s après son début). Validé sur la J1 (11 touches sur 11).
    adv_tok = _normalize_tag(_detect_adverse_token(instances) or "ADV")
    bande_eux = {"GOLD": "ROUGE", "RUMBLE": "COP", "COP": "RUMBLE", "ROUGE": "GOLD"}
    zsegs = []
    for i in instances:
        tk = _normalize_tag(i.get("code_raw")).split()
        zn = None
        if len(tk) == 1 and tk[0] in TOUCHES_ZONES:
            zn = tk[0]
        elif len(tk) == 2 and tk[0] in TOUCHES_ZONES and tk[1] in ("A", "ADV"):
            zn = bande_eux[tk[0]]
        elif len(tk) == 2 and tk[1] in TOUCHES_ZONES and tk[0] in (adv_tok, "ADV", "ADVERSE"):
            zn = bande_eux[tk[1]]
        if zn:
            zsegs.append((float(i.get("start") or 0), float(i.get("end") or 0), zn))
    zsegs.sort(key=lambda z: z[0])
    manual = recaler_cles(manual or {}, [i.get("start") for i in touches])
    rows, cumul = [], 0
    for n, inst in enumerate(touches, start=1):
        vals = {_normalize_tag(l.get("text")) for l in inst.get("labels") or []
                if _normalize_tag(l.get("group")) in ("CONQUETE", "CONQUÊTE")}
        gagne = "GAGNE" in vals or "GAGNEE" in vals
        perdu = "PERDU" in vals or "PERDUE" in vals
        resultat = True if gagne else (False if perdu else None)
        qb = True if "TQB +" in vals else (False if (vals or resultat is not None) else None)
        # Tank (maul joué après la touche) : seulement quand il est tagué (TANK + / TANK −) ;
        # une touche sans label Tank n'est pas un tank raté, c'est une touche jouée autrement.
        tank = True if "TANK +" in vals else (False if "TANK -" in vals else None)
        key = gold_entry_key(inst.get("start"))
        man = manual.get(key) or {}
        lance = man.get("lance") if man.get("lance") in ("ok", "ko") else ""
        annonce = man.get("annonce") if man.get("annonce") in ("ok", "ko") else ""
        cumul += 1 if resultat else (-1 if resultat is False else 0)
        cause = ""
        if resultat is False:
            cause = "ANNONCE" if annonce == "ko" else ("LANCÉ" if lance == "ko" else "")
        t0 = float(inst.get("start") or 0)
        zc = [z for z in zsegs if t0 + 5 <= z[0] <= t0 + 11]
        if not zc:
            zc = [z for z in zsegs if z[0] - 0.5 <= t0 + 8 <= z[1] + 0.5]
        if not zc:
            # Jeu très rapide (essai direct après la touche) : la zone démarre un peu plus tard, jusqu'à 16 s.
            zc = [z for z in zsegs if t0 + 5 <= z[0] <= t0 + 16]
        zone = zc[0][2] if zc else ""
        rows.append({"num": n, "key": key, "zone": zone, "lancement": man.get("lancement") or "",
                     "lance": lance, "annonce": annonce, "qb": qb, "tank": tank, "resultat": resultat,
                     "cumul": cumul, "cause": cause})
    if not rows:
        return None
    gagnees = sum(1 for r in rows if r["resultat"])
    tanks = [r["tank"] for r in rows if r["tank"] is not None]
    tank_plus = sum(1 for t in tanks if t)
    zones = []
    for zn in TOUCHES_ZONES[::-1]:
        zr = [r for r in rows if r["zone"] == zn]
        zg = sum(1 for r in zr if r["resultat"])
        zt = [r["tank"] for r in zr if r["tank"] is not None]
        zq = [r["qb"] for r in zr if r["qb"] is not None]
        zones.append({"zone": zn, "touches": len(zr), "gagnees": zg,
                      "tqb": len(zq), "tqb_plus": sum(1 for q in zq if q),
                      "tqb_pct": round(100 * sum(1 for q in zq if q) / len(zq)) if zq else None,
                      "pct": round(100 * zg / len(zr)) if zr else None,
                      "tanks": len(zt), "tanks_plus": sum(1 for t in zt if t)})
    return {"rows": rows, "zones": zones, "total": len(rows), "gagnees": gagnees,
            "pct": round(100 * gagnees / len(rows), 1) if rows else None,
            # Tank : nombre de mauls joués après touche, leur réussite, et la part des touches jouées au tank.
            "tank_total": len(tanks), "tank_plus": tank_plus, "tank_moins": len(tanks) - tank_plus,
            "tank_pct": round(100 * tank_plus / len(tanks), 1) if tanks else None,
            "tank_ratio": round(100 * len(tanks) / len(rows), 1) if rows else None}


# ---- Mêlées (page "MÊLÉES", match et saison) --------------------------------
# Convention validée avec Téo (28 oct. 2026) :
#   « UBB Mêlées »  = mêlée avec NOTRE introduction (offensive)
#   « <ADV> Mêlées » = mêlée avec LEUR introduction (défensive pour nous)
#   groupe Conquête : « Gagné » / « Perdu » = qui sort le ballon, du point de vue de l'équipe du
#   préfixe ; une pénalité n'y change rien. Pas de descripteur = mêlée rejouée.
#   « TQB + » / « TQB − » : qualité du ballon sorti.
# Pénalités : croisement avec les codes Disciplines. Nos pénalités portent un descripteur
# (Off / Def / Conquête) : « Conquête » + mêlée la plus proche = pénalité concédée sur mêlée.
# Les pénalités adverses n'ont aucun descripteur : elles sont rattachées par le temps seul.
MELEE_FENETRE_TARD = 60.0   # repli : pénalité codée longtemps après la mêlée (pénalité jouée vite)
MELEE_FENETRE = 25.0   # secondes entre le début de la mêlée et celui du code Discipline


def _melee_cote(tokens, adv_token):
    if len(tokens) == 2 and tokens[1] in ("MELEES", "MELEE"):
        if tokens[0] == "UBB":
            return "off"
        if tokens[0] in ("ADV", "ADVERSE") or (adv_token and tokens[0] == adv_token):
            return "def"
    return None


def compute_melees_page(instances):
    """Mêlées du match : résultat (du point de vue de l'équipe qui introduit), TQB, mêlées rejouées et pénalités
    rattachées. Renvoie None si aucune mêlée n'est taguée."""
    adv_token = _detect_adverse_token(instances)
    melees, disc_own, disc_adv, touches = [], [], [], []
    conquete_taguee = False
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        cote = _melee_cote(tokens, adv_token)
        if cote:
            melees.append((cote, inst))
            continue
        if len(tokens) == 2 and tokens[1] == "TOUCHES":
            touches.append(inst)
        elif len(tokens) == 2 and tokens[1] == "DISCIPLINES":
            textes = {_normalize_tag(l.get("text")) for l in inst.get("labels") or []
                      if _normalize_tag(l.get("group")) == "DISCIPLINES"}
            if tokens[0] == "UBB":
                conquete_taguee = conquete_taguee or "CONQUETE" in textes
                disc_own.append((inst, "CONQUETE" in textes))
            elif tokens[0] in ("ADV", "ADVERSE") or (adv_token and tokens[0] == adv_token):
                # Comme pour nous : seule une pénalité marquée « Conquête » (ou « Scrum Penalty » dans le
                # codage de l'analyste écossais) vient d'une mêlée ; une faute au ruck juste après ne compte pas.
                scrum = "SCRUM PENALTY" in {_normalize_tag(l.get("text")) for l in inst.get("labels") or []
                                            if _normalize_tag(l.get("group")) == "PENALTY"}
                disc_adv.append((inst, "CONQUETE" in textes or scrum))
    if not melees:
        return None
    melees.sort(key=lambda c_i: c_i[1].get("start") or 0)
    debut = lambda i: float(i.get("start") or 0)

    def rattacher(inst, deja=()):
        """Mêlée la plus proche du code Discipline, si elle est plus proche qu'une touche.
        Repli : pénalité codée tard (jeu rapide) → dernière mêlée qui la précède à moins de
        MELEE_FENETRE_TARD s, non encore pénalisée, sans touche plus proche."""
        if not melees:
            return None
        t = debut(inst)
        k = min(range(len(melees)), key=lambda j: abs(t - debut(melees[j][1])))
        ecart = abs(t - debut(melees[k][1]))
        if ecart > MELEE_FENETRE:
            avant = [j for j in range(len(melees)) if 0 <= t - debut(melees[j][1]) <= MELEE_FENETRE_TARD
                     and j not in deja]
            if not avant:
                return None
            k = max(avant, key=lambda j: debut(melees[j][1]))
            ecart = t - debut(melees[k][1])
        if touches and min(abs(t - debut(x)) for x in touches) < ecart:
            return None      # la pénalité colle à une touche, pas à une mêlée
        return k

    pen = {}
    for inst, conquete in disc_own:
        if not conquete:
            continue        # règle de Téo : seules les pénalités « Conquête » viennent d'une mêlée ou d'une touche
        k = rattacher(inst, deja=set(pen))
        if k is not None:
            pen.setdefault(k, {})["contre"] = True
    for inst, conquete in disc_adv:
        if not conquete:
            continue        # règle de Téo : seule une pénalité « Conquête » (même moment que la mêlée) s'affiche
        k = rattacher(inst, deja=set(pen))
        if k is not None:
            pen.setdefault(k, {})["pour"] = True

    # Codage sur les joueurs : label « Gagné » (groupe « Mêlée def ») = pénalité obtenue en mêlée ; « Pénalisés » =
    # pénalité concédée. Rattaché à la mêlée qui précède de moins de 15 s (la mêlée est codée juste avant).
    joueurs_melee = _new_convention_player_names(instances)
    for inst in instances:
        if _normalize_tag(inst.get("code_raw")) not in joueurs_melee:
            continue
        t = debut(inst)
        for lab in inst.get("labels") or []:
            if _normalize_tag(lab.get("group")) not in ("MELEE DEF", "MELEES DEF"):
                continue
            txt = _normalize_tag(lab.get("text"))
            sens = "pour" if txt in ("GAGNE", "GAGNEE") else ("contre" if txt in ("PENALISE", "PENALISES") else None)
            if not sens:
                continue
            avant = [j for j in range(len(melees)) if 0 <= t - debut(melees[j][1]) <= 15]
            if avant:
                pen.setdefault(max(avant, key=lambda j: debut(melees[j][1])), {})[sens] = True

    rows, stats = [], {c: {"jouees": 0, "gagnees": 0, "perdues": 0, "rejouees": 0,
                           "tqb_plus": 0, "tqb_moins": 0, "pen_pour": 0, "pen_contre": 0} for c in ("off", "def")}
    for n, (cote, inst) in enumerate(melees, start=1):
        vals = {_normalize_tag(l.get("text")) for l in inst.get("labels") or []
                if _normalize_tag(l.get("group")) in ("CONQUETE", "CONQUÊTE")}
        gagne_prefixe = "GAGNE" in vals or "GAGNEE" in vals
        perdu_prefixe = "PERDU" in vals or "PERDUE" in vals
        brut = True if gagne_prefixe else (False if perdu_prefixe else None)
        # Résultat du point de vue de l'équipe qui introduit : sur leur mêlée, « gagnée » = EUX sortent le
        # ballon (leur pourcentage, directement comparable au nôtre ; c'est aussi le chiffre de la Review).
        resultat = brut
        tqb = True if "TQB +" in vals else (False if "TQB -" in vals else None)
        p = pen.get(n - 1) or {}
        st = stats[cote]
        st["jouees"] += 1
        if resultat is None:
            st["rejouees"] += 1
        elif resultat:
            st["gagnees"] += 1
        else:
            st["perdues"] += 1
        if tqb is True:
            st["tqb_plus"] += 1
        elif tqb is False:
            st["tqb_moins"] += 1
        st["pen_pour"] += 1 if p.get("pour") else 0
        st["pen_contre"] += 1 if p.get("contre") else 0
        rows.append({"num": n, "start": inst.get("start"), "cote": cote,
                     "periode": _new_convention_period(inst),
                     "resultat": resultat, "tqb": tqb,
                     "pen_pour": bool(p.get("pour")), "pen_contre": bool(p.get("contre"))})
    for st in stats.values():
        decidees = st["gagnees"] + st["perdues"]
        st["decidees"] = decidees
        st["pct"] = round(100 * st["gagnees"] / decidees, 1) if decidees else None
        tqb_tot = st["tqb_plus"] + st["tqb_moins"]
        st["tqb_total"] = tqb_tot
        st["tqb_pct"] = round(100 * st["tqb_plus"] / tqb_tot, 1) if tqb_tot else None
    return {"rows": rows, "off": stats["off"], "def": stats["def"],
            "total": len(rows), "conquete_taguee": conquete_taguee,
            "pen_pour_total": stats["off"]["pen_pour"] + stats["def"]["pen_pour"],
            "pen_contre_total": stats["off"]["pen_contre"] + stats["def"]["pen_contre"]}


# ---- Bilan attaque (page "ATTAQUE / BILAN" du rapport vidéo) -----------------
# Cibles fixées par le staff, affichées en titre des blocs correspondants.
BILAN_CIBLES = {"zone_gold": 7, "offloads": 13, "plaquages_casses": 18}


def _bilan_pair(plus, minus):
    """Une ligne des tableaux JAB / PUNCH : positifs, négatifs, total et % positif."""
    total = plus + minus
    return {"plus": plus, "minus": minus, "total": total,
            "pct": round(100 * plus / total, 1) if total else None}


# Les 4 familles d'offloads du rapport, et les libellés acceptés dans le groupe de
# labels "Offload" de Sportscode (comparés sans accents ni majuscules).
OFFLOAD_FAMILLES = [
    ("Super", "bil-tile-gold", {"SUPER", "SUPER OFFLOAD", "SUPERS"}),
    ("Positifs gardés", "bil-tile-green", {"POSITIF GARDE", "POSITIFS GARDES", "+ GARDE", "+ GARDES", "GARDE +"}),
    ("Négatifs gardés", "bil-tile-orange", {"NEGATIF GARDE", "NEGATIFS GARDES", "- GARDE", "- GARDES", "GARDE -"}),
    ("Négatifs perdus", "bil-tile-red", {"NEGATIF PERDU", "NEGATIFS PERDUS", "- PERDU", "- PERDUS", "PERDU", "PERDUS"}),
]


def _offloads_detail(qualif):
    """Cases de la répartition des offloads. Si les 4 familles du rapport sont taguées,
    on les affiche ; sinon, on montre le + / = / − du groupe "Offload" tel qu'il est tagué
    (anciens fichiers). None si aucun label n'est posé."""
    if not qualif:
        return None
    familles = [{"label": label, "tone": tone, "count": sum(qualif.get(k, 0) for k in cles)}
                for label, tone, cles in OFFLOAD_FAMILLES]
    if any(f["count"] for f in familles):
        return familles
    return [{"label": "Positifs", "tone": "bil-tile-green", "count": qualif.get("+", 0)},
            {"label": "Neutres", "tone": "bil-tile-orange", "count": qualif.get("=", 0)},
            {"label": "Négatifs", "tone": "bil-tile-red", "count": qualif.get("-", 0)}]


def _tranche_depuis_temps(inst, minute_fn):
    """Tranche 0-20 / 20-40 / 40-60 / 60-80 d'une instance d'après son temps de jeu (mi-temps retirée)."""
    if not minute_fn or inst.get("start") is None:
        return None
    return POSSESSION_QUARTER_ORDER[min(3, int(minute_fn(inst["start"]) // 20))]


@memo_contenu
def compute_bilan_attaque(instances, own_points=None):
    """Page "Bilan attaque" du rapport. Renvoie None si le match n'est pas tagué avec
    cette convention. Les cases du rapport qu'on ne sait pas déduire du XML valent
    None et sont laissées vides à l'affichage, elles ne sont pas reconstituées."""
    codes = Counter()
    par_quart = {"essais": Counter(), "plaquages_casses": Counter()}
    contacts = Counter()
    vitesse = Counter()
    def_battus = Counter()
    def_battus_joueurs = Counter()
    offload_qualif = Counter()
    offload_team = Counter()
    joueurs_def_battus = set()
    actions = Counter()
    gla_plus = gla_total = 0
    found = False
    # Codes d'équipe ("UBB DEF BATTUS", "UBB ESSAI"...) : l'analyste y pose souvent les
    # mêmes labels Joueurs Off / Contacts / Offload que sur le joueur qui a fait l'action.
    # Les compter en plus des joueurs doublait les chiffres (USC-UBB : 36 défenseurs battus
    # au lieu de 18, 18 offloads au lieu de 14 — rapport individuel du staff).
    adv_token = _detect_adverse_token(instances)
    team_tokens = {"UBB", "ADV", "ADVERSE"} | ({adv_token} if adv_token else set())
    minute_fn = _game_minute_fn(instances)[0] if instances else None

    for inst in instances:
        code = _normalize_tag(inst.get("code_raw"))
        tokens = code.split()
        codes[code] += 1
        is_team_code = bool(tokens) and tokens[0] in team_tokens
        if code.startswith(("JAB", "PUNCH")) or code in ("UBB CLIC", "UBB GLA"):
            found = True
        quart = _new_convention_period(inst)

        if _new_convention_code_match(tokens, ["ESSAI"]) and tokens[0] == "UBB" and quart:
            par_quart["essais"][quart] += 1
        if code == "UBB GLA":
            for lab in inst.get("labels") or []:
                txt = _normalize_tag(lab.get("text"))
                if txt.endswith("+"):
                    gla_plus += 1
                    gla_total += 1
                elif txt.endswith("-"):
                    gla_total += 1

        for lab in inst.get("labels") or []:
            groupe = _normalize_tag(lab.get("group"))
            texte = _normalize_tag(lab.get("text"))
            if groupe == "VITESSE RUCK":
                vitesse[texte] += 1
            elif groupe == "DEF BATTUS":
                # Qualificatif du plaquage cassé (RING / CORDE). Anciens fichiers : porté par le code
                # d'équipe. Nouvelle grille : posé sur chaque joueur, et qui fait foi (le code d'équipe
                # « UBB Def battus » en est alors un doublon, parfois incomplet).
                if is_team_code:
                    def_battus[texte] += 1
                else:
                    def_battus_joueurs[texte] += 1
            elif is_team_code and groupe in ("OFFLOAD", "OFFLOADS", "OFLLOAD", "OFLLOADS"):
                # Ligne « UBB Offloads » qualifiée Super / + Gardé / - Gardé / Perdu
                # (XML d'Agen, octobre 2026) : c'est elle qui fait foi pour la répartition.
                offload_team[texte] += 1
            elif is_team_code:
                continue  # doublon des labels posés sur le joueur
            elif groupe == "CONTACTS":
                contacts[texte] += 1
            elif groupe in ("OFFLOAD", "OFFLOADS", "OFLLOAD", "OFLLOADS"):
                offload_qualif[texte] += 1
            elif groupe == PLAYER_ACTION_GROUP:
                actions[texte] += 1
                found = True
                # Comme pour les offloads et les pénalités, le décompte qui fait foi
                # est celui des joueurs, pas celui du code d'équipe.
                if texte == "DEF BATTUS":
                    joueurs_def_battus.add(code)
                    # Sans label Chrono sur le joueur (cas des XML 2026-27), la tranche est déduite du
                    # temps de jeu (mi-temps retirée) pour que « Par période » ne reste pas vide.
                    q_db = quart or _tranche_depuis_temps(inst, minute_fn)
                    if q_db:
                        par_quart["plaquages_casses"][q_db] += 1

    if not found:
        return None

    # Vitesse de libération : trois tranches, et le total qui sert de référence.
    v_rapide, v_moyen, v_lent = vitesse.get("-2", 0), vitesse.get("-4", 0), vitesse.get("+4", 0)
    v_total = v_rapide + v_moyen + v_lent

    def _pct(n, d):
        return round(100 * n / d, 1) if d else None

    contacts_total = sum(contacts.values())
    # Même total que la page Review : lignes « UBB Offloads » si elles existent, sinon labels
    # des joueurs (anciens fichiers).
    offloads = count_team_offloads(instances) or sum(actions.get(k, 0) for k in PLAYER_ACTION_OFFLOAD)
    lignes_def_battus = team_def_battus_lines(instances)
    # Nouvelle grille : défenseurs battus, Ring / Corde et période lus UNIQUEMENT sur les codages
    # individuels (le code d'équipe n'est plus utilisé).
    def_battus_indiv = any(def_battus_joueurs.get(k) for k in ("RING", "RINGS", "CORDE", "CORDES"))
    if def_battus_indiv:
        def_battus = def_battus_joueurs
        plaquages_casses = actions.get("DEF BATTUS", 0) or (
            def_battus.get("RING", 0) + def_battus.get("RINGS", 0) + def_battus.get("CORDE", 0) + def_battus.get("CORDES", 0))
    elif lignes_def_battus:
        plaquages_casses = len(lignes_def_battus)
        # Répartition par tranche lue sur les mêmes lignes ; si certaines n'ont pas de label
        # Chrono, on garde celle des joueurs plutôt que d'afficher des tranches incomplètes.
        quarts_equipe = Counter(q for q in (_new_convention_period(i) for i in lignes_def_battus) if q)
        if sum(quarts_equipe.values()) == plaquages_casses:
            par_quart["plaquages_casses"] = quarts_equipe
    else:
        plaquages_casses = actions.get("DEF BATTUS", 0)
    contacts_joueurs = actions.get("CONTACTS", 0) or contacts_total

    return {
        "cibles": BILAN_CIBLES,
        "essais_par_quart": {q: par_quart["essais"].get(q, 0) for q in POSSESSION_QUARTER_ORDER},
        # Lus sur les codes Essai / Transfo / Pénalité / Drop et leur label Chrono.
        "points_par_quart": compute_points_par_quart(instances, "own"),
        "jab": {"shape": _bilan_pair(codes.get("JAB SHAPE +", 0), codes.get("JAB SHAPE -", 0)),
                "connecte": _bilan_pair(codes.get("JAB CONNECTE +", 0), codes.get("JAB CONNECTE -", 0))},
        "punch": {"shape": _bilan_pair(codes.get("PUNCH SHAPE +", 0), codes.get("PUNCH SHAPE -", 0)),
                  "connecte": _bilan_pair(codes.get("PUNCH CONNECTE +", 0), codes.get("PUNCH CONNECTE -", 0))},
        "gain_line_pct": _pct(gla_plus, gla_total),
        "essais": actions.get("ESSAIS", 0),
        "franchissements": codes.get("UBB BREAK", 0),
        "contacts": contacts_total,
        # Dominance (règle de Téo) : contacts + ÷ total des contacts, en %. Mêmes labels
        # « Contacts » des joueurs que le total « Contacts » affiché juste au-dessus.
        "dominants_pct": _pct(contacts.get("+", 0), contacts_total),
        "dominants": contacts.get("+", 0),
        # "Libération i" du rapport : aucun tag ne la distingue encore.
        "liberation_i_pct": None,
        "plaquages_casses": plaquages_casses,
        "offloads": offloads,
        # Offloads / contacts : les deux lus sur les joueurs (labels Joueurs Off).
        "offloads_contacts_pct": _pct(offloads, contacts_joueurs),
        # Ratio brut (offloads par contact), affiché tronqué à 2 décimales : 14/78 → 0,17.
        "offloads_contacts_ratio": (offloads / contacts_joueurs) if contacts_joueurs else None,
        "contacts_joueurs": contacts_joueurs,
        "passes": actions.get("PASSES", 0),
        "clics": codes.get("UBB CLIC", 0),
        # Répartition : la ligne « UBB Offloads » si ses 4 familles y sont taguées,
        # sinon les labels « Offload » posés sur les joueurs (anciens fichiers).
        "offloads_detail": (_offloads_detail(offload_team)
                            if any(offload_team.get(k, 0) for _l, _t, cles in OFFLOAD_FAMILLES for k in cles)
                            else _offloads_detail(offload_qualif)),
        "plaquages_detail": {
            "joueurs": len(joueurs_def_battus),
            "ring": def_battus.get("RING", 0) + def_battus.get("RINGS", 0),
            "cordes": def_battus.get("CORDES", 0) + def_battus.get("CORDE", 0),
            "ring_corde_tagues": bool(sum(def_battus.values())),
            "par_quart": {q: par_quart["plaquages_casses"].get(q, 0) for q in POSSESSION_QUARTER_ORDER},
        },
        "vitesse_liberation": {
            "total": v_total, "rapide": v_rapide, "moyen": v_moyen, "lent": v_lent,
            "pct_rapide": _pct(v_rapide, v_total),
            "pct_sous_4s": _pct(v_rapide + v_moyen, v_total),
        },
    }


# ---- Bilan défense (page "DEFENSE" du rapport vidéo) ------------------------
# Lignes du rapport, dans l'ordre exact de la page, et les libellés du tagging qui
# les alimentent. Ce qui n'est pas tagué reste à zéro : rien n'est reconstitué.
DEFENSE_ESSAI_ORIGINES = [
    ("Lancements Melees", ["MELEE", "MELEES", "LANCEMENT MELEE", "LANCEMENTS MELEES"]),
    ("Lancements Touches", ["TOUCHE", "TOUCHES", "LANCEMENT TOUCHE", "LANCEMENTS TOUCHES"]),
    ("Ballon Porté", ["BALLON PORTE", "MAUL", "MAULS"]),
    ("Pick & Go", ["PICK", "PICK & GO", "PICK AND GO", "PICK GO"]),
    ("Dans le jeu", ["JEU", "JEU COURANT", "DANS LE JEU"]),
    ("Contre Attaque", ["CONTRE ATTAQUE", "CE", "CA"]),
    ("Turnovers", ["TURNOVER", "TURNOVERS"]),
    ("De Penalites", ["PENALITE", "PENALITES", "DE PENALITE", "DE PENALITES"]),
    ("Penalites Jouees vite", ["PENALITE VITE", "PENALITE JOUEE VITE", "PENALITES JOUEES VITE"]),
    ("Penalites Jouees à la main", ["PENALITE MAIN", "PENALITE A LA MAIN", "PENALITE JOUEE A LA MAIN",
                                    "PENALITES JOUEES A LA MAIN"]),
]
DEFENSE_PHASES = ["1er Temps", "2eme Temps", "3eme Temps", "4eme Temps", "5eme Temps",
                  "6eme Temps", "7eme Temps", "8eme Temps", "9eme Temps", "10eme Temps",
                  "11eme Temps", "12eme Temps", "+ 12 Temps"]
DEFENSE_FRANCHI_RESULTATS = [
    ("Franchissement - Essai", ["ESSAI", "ESSAIS"]),
    # Pénalité concédée PAR NOUS au bout du franchissement adverse (libellé de Téo).
    ("Franchissement - Pénalité Contre", ["PENALITE CONTRE", "PENALITES CONTRE", "PENALITE POUR",
                                          "PENALITE", "PENALITES"]),
    ("Franchissement - Ballon Récup", ["BALLON RECUP", "BALLON RECUPERE", "BALLONS RECUP", "RECUP"]),
    ("Franchissement - Arret", ["ARRET", "ARRETE", "STOP"]),
]
DEFENSE_FRANCHI_ORIGINES = [
    # Coup d'envoi compté en contre-attaque (demande de Téo).
    ("Franchi Contre Attaque", ["CONTRE ATTAQUE", "CE", "CA", "C.A", "C A", "COUP D'ENVOI", "COUPS D'ENVOI",
                                "COUP D ENVOI", "COUPS D ENVOI", "COUP DENVOI", "COUP D'ENVOIE"]),
    ("Franchi Turnovers", ["TURNOVER", "TURNOVERS"]),
    ("Franchi Touches", ["TOUCHE", "TOUCHES"]),
    ("Franchi Mêlées", ["MELEE", "MELEES"]),
    ("Franchi Pénalités à la main", ["PENALITE MAIN", "PENALITE A LA MAIN", "PENALITES A LA MAIN",
                                     "PENALITE JOUEE A LA MAIN"]),
    ("Franchi Pénalités Jouée Vite", ["PENALITE VITE", "PENALITE JOUEE VITE", "PENALITES JOUEES VITE"]),
    ("Jeu Courant", ["JEU", "JEU COURANT", "DANS LE JEU"]),
]
# Groupes de labels lus sur les codes Essai et Break adverses (comparés sans accents).
DEFENSE_ORIGINE_GROUPS = {"ORIGINE POSSESSION", "ORIGINE", "ORIGINES",
                          # Groupes du XML de Téo (Agen, octobre 2026), sur « <ADV> Break »
                          "ORIGINE FRANCHISSEMENT SUBIT", "ORIGINE FRANCHISSEMENT", "ORIGINE FRANCHISSEMENTS"}
DEFENSE_RESULTAT_GROUPS = {"RESULTAT", "RESULTATS", "RESULTAT FRANCHISSEMENT",
                           "FIN FRANCHISSEMENT SUBIT", "FIN FRANCHISSEMENT", "FIN FRANCHISSEMENTS"}
DEFENSE_TEMPS_GROUPS = {"TEMPS DE JEU", "TEMPS", "NB TEMPS", "PHASES", "PHASES DE JEU", "PHASE DE JEU"}


def _label_key(text):
    """Libellé comparable : sans accents ni majuscules, tirets remplacés par des espaces
    (« Contre-attaque » = « CONTRE ATTAQUE »)."""
    return " ".join(_normalize_tag(text).replace("-", " ").replace("’", "'").split())


def _phase_index(text):
    """« 3eme temps », « 3 », « +12 », « 12+ »... → index dans DEFENSE_PHASES (ou None)."""
    txt = _label_key(text)
    m = re.search(r"\d+", txt)
    if not m:
        return None
    n = int(m.group())
    if "+" in txt or n > 12:
        return len(DEFENSE_PHASES) - 1
    return n - 1 if n >= 1 else None


# Ballons que l'adversaire a perdus (code "ADV PDB"), par nature — le "CLASH" du rapport.
DEFENSE_CLASH = [
    ("En-Avants", ["SUR EN-AVANTS", "SUR EN AVANTS", "EN-AVANT", "EN AVANT"]),
    ("Sur Rucks", ["SUR RUCK", "SUR RUCKS"]),
    ("Contacts", ["AU CONTACT", "CONTACT", "CONTACTS"]),
    ("Passes", ["SUR PASSE", "SUR PASSES", "PASSE", "PASSES"]),
    ("CE", ["SUR NOS CE", "CE", "CONTRE ATTAQUE"]),
    ("JAP", ["SUR NOTRE JAP", "JAP", "JEU AU PIED"]),
    ("Touches", ["SUR TOUCHE", "SUR TOUCHES", "TOUCHE", "TOUCHES"]),
    ("Mauls", ["SUR MAUL", "SUR MAULS", "MAUL", "MAULS"]),
    ("Mêlées", ["SUR MELEE", "SUR MELEES", "MELEE", "MELEES"]),
    ("Duels Aériens", ["DUEL AERIEN", "DUELS AERIENS", "AERIEN", "AERIENS"]),
    ("Fautes", ["SUR FAUTES", "SUR FAUTE", "FAUTE", "FAUTES"]),
]


def _loose_key(text):
    """Comme _label_key, mais sans les pluriels (« Pénalités Jouée Vite » = « Pénalité
    jouée vite », « Mêlées » = « Mêlée ») : le libellé tagué n'a pas à coller au mot près."""
    mots = _label_key(text).split()
    # « Sur CA » = « CA », « Sur touche » = « Touche » : le « sur » de tête ne change pas la catégorie.
    if len(mots) > 1 and mots[0] == "SUR":
        mots = mots[1:]
    return " ".join(w[:-1] if len(w) > 3 and w.endswith("S") else w for w in mots)


def _defense_ligne(libelles, compte):
    """Une ligne de liste du rapport : son libellé et son total (0 si rien de tagué).
    `compte` est indexé par _label_key(texte du label) ; comparaison sans pluriels."""
    loose = Counter()
    for cle, n in compte.items():
        loose[_loose_key(cle)] += n
    lignes = []
    for label, cles in libelles:
        total = 0
        for cle in {_loose_key(c) for c in cles}:
            total += loose.get(cle, 0)
        lignes.append({"label": label, "count": total})
    return lignes


@memo_contenu
def compute_bilan_defense(instances, adverse_points=None, zone_gold=None):
    """Page "DEFENSE" du rapport vidéo : ce que l'adversaire a produit contre nous.

    Renvoie None si le match n'est pas tagué avec la convention du rapport. Les cases
    du rapport qui n'ont pas d'équivalent dans le XML (nombre de temps de jeu avant
    l'essai, détail des franchissements, points par quart-temps) valent None ou zéro
    et restent vides à l'affichage : elles ne sont pas reconstituées."""
    essais = franchissements = 0
    origines = Counter()
    phases = Counter()
    franchi_resultats = Counter()
    franchi_origines = Counter()
    essais_par_quart = Counter()
    clash = Counter()
    snipers_reussis = Counter()
    snipers_rates = 0
    found = False
    adv_token = _detect_adverse_token(instances)
    adv_set = {"ADV", "ADVERSE"} | ({adv_token} if adv_token else set())

    for inst in instances:
        code = _normalize_tag(inst.get("code_raw"))
        tokens = code.split()
        quart = _new_convention_period(inst)

        if _new_convention_code_match(tokens, ["ESSAI"], adv_token) and tokens[0] in adv_set:
            found = True
            essais += 1
            if quart:
                essais_par_quart[quart] += 1
            for lab in inst.get("labels") or []:
                groupe = _normalize_tag(lab.get("group"))
                if groupe in DEFENSE_ORIGINE_GROUPS:
                    origines[_label_key(lab.get("text"))] += 1
                elif groupe in DEFENSE_TEMPS_GROUPS:
                    idx = _phase_index(lab.get("text"))
                    if idx is not None:
                        phases[idx] += 1
        elif _new_convention_code_match(tokens, ["BREAK"], adv_token) and tokens[0] in adv_set:
            found = True
            franchissements += 1
            for lab in inst.get("labels") or []:
                groupe = _normalize_tag(lab.get("group"))
                if groupe in DEFENSE_ORIGINE_GROUPS:
                    franchi_origines[_label_key(lab.get("text"))] += 1
                elif groupe in DEFENSE_RESULTAT_GROUPS:
                    franchi_resultats[_label_key(lab.get("text"))] += 1
        elif _new_convention_code_match(tokens, ["PDB"], adv_token) and tokens[0] in adv_set:
            found = True
            # Un ballon perdu ne compte qu'une fois, même si le tagueur a posé deux
            # fois le même libellé sur l'instance.
            natures = {_label_key(lab.get("text"))
                       for lab in inst.get("labels") or []
                       if _normalize_tag(lab.get("group")) == "TYPE DE BP"}
            for nature in natures:
                clash[nature] += 1

        # Snipers : le code de l'instance est le nom du joueur.
        textes = {_normalize_tag(lab.get("text"))
                  for lab in inst.get("labels") or []
                  if _normalize_tag(lab.get("group")) == "SNIPERS"}
        if textes:
            found = True
            if "SNIPER RATE" in textes:
                snipers_rates += 1
            if "SNIPER" in textes:
                snipers_reussis[inst.get("code_raw", "").strip()] += 1

    if not found:
        return None

    reussis = sum(snipers_reussis.values())
    total_snipers = reussis + snipers_rates
    danger = (zone_gold or {}).get("adverse") or {}

    return {
        "essais": essais,
        "franchissements": franchissements,
        "snipers": {
            "reussis": reussis,
            "rates": snipers_rates,
            "total": total_snipers,
            "pct_manques": round(100 * snipers_rates / total_snipers, 1) if total_snipers else None,
        },
        "zone_danger": {
            "entrees": danger.get("total"),
            "ballons_recup": danger.get("ballons_perdus"),
            "efficacite": danger.get("efficacite"),
            "points_par_entree": danger.get("points_par_entree"),
        },
        "essais_origines": _defense_ligne(DEFENSE_ESSAI_ORIGINES, origines),
        # Labels « Temps de jeu » (essais), « Résultat » et « Origine possession »
        # (franchissements) posés sur les codes adverses ; 0 tant que ce n'est pas tagué.
        "essais_phases": [{"label": p, "count": phases.get(i, 0)} for i, p in enumerate(DEFENSE_PHASES)],
        "franchi_resultats": _defense_ligne(DEFENSE_FRANCHI_RESULTATS, franchi_resultats),
        "franchi_origines": _defense_ligne(DEFENSE_FRANCHI_ORIGINES, franchi_origines),
        "clash": _defense_ligne(DEFENSE_CLASH, clash),
        "essais_par_quart": {q: essais_par_quart.get(q, 0) for q in POSSESSION_QUARTER_ORDER},
        "points_par_quart": compute_points_par_quart(instances, "adverse"),
        "top_defensif": [{"name": nom, "snipers": n} for nom, n in snipers_reussis.most_common(3)],
    }


PHASE_TAGS = ["EXIT", "PRESSION", "ACTION", "RAID"]
PHASE_ICONS = {"EXIT": "🚪", "PRESSION": "🧱", "ACTION": "⚡", "RAID": "🏃"}
PHASE_HELP = {
    "EXIT": "Sortie de camp : dégagement depuis sa propre zone.",
    "PRESSION": "Séquence de jeu où l'on met l'adversaire sous pression, proche de sa ligne.",
    "ACTION": "Phase de jeu courant, dans le camp adverse ou en zone neutre.",
    "RAID": "Portée de balle offensive, souvent proche de la ligne adverse.",
}


def _fmt_mmss(seconds):
    seconds = int(round(max(seconds, 0)))
    return f"{seconds // 60}:{seconds % 60:02d}"


def compute_phase_timing(instances):
    """Temps (mm:ss) + % passé dans chaque phase de jeu, par côté."""
    data = {side: {tag: {"duration": 0.0, "count": 0} for tag in PHASE_TAGS} for side in ("own", "adverse")}
    for inst in instances:
        if inst["kind"] == "stat" and inst["category"] in PHASE_TAGS and inst["side"] in ("own", "adverse"):
            b = data[inst["side"]][inst["category"]]
            b["duration"] += max(inst["duration"], 0)
            b["count"] += 1
    result = {}
    for side in data:
        total = sum(v["duration"] for v in data[side].values())
        result[side] = {}
        for tag in PHASE_TAGS:
            v = data[side][tag]
            result[side][tag] = {
                "duration": round(v["duration"], 1),
                "duration_fmt": _fmt_mmss(v["duration"]),
                "count": v["count"],
                "pct": round(v["duration"] / total * 100) if total > 0 else 0,
            }
    return result


RELANCE_CATEGORIES = ["BULL", "TIGER", "KILL", "BLAST", "CRUNCH", "CHAUD", "ZOOM", "BINGO",
                      "BLANC", "FLASH", "AUTRE", "SKY", "RHINO", "SHARKS", "ROUGE"]




    


def _cat_count(instances, cat, side, success=None):
    n = 0
    for i in instances:
        if i["category"] == cat and i["side"] == side:
            if success is None or i["success"] == success:
                n += 1
    return n



RUCK_SPEED_BUCKET_LABELS = ["-3s", "3-6s", "+6s"]
RUCK_ZONE_PHASES = ["RAID", "ACTIONS", "PRESSION", "EXIT"]



# ---- Touches (lineouts) ----------------------------------------------------

TOUCH_CALL_NAMES = {"Inverse", "Rocket", "Turbo", "Mortier", "Bombe", "Crochet", "JAB", "Tempo", "Buste", "Direct"}
TOUCH_JUMP_COUNTS = ["T4/T4+1", "T5/T5+1", "T6/T6+1", "T7/T7+1"]
TOUCH_COLORS = ["NOIR", "JAUNE", "ROUGE", "VERT", "BLANC"]
TOUCH_LETTERS = ["P", "O", "I", "N", "G"]


def compute_lineout_detail(instances):
    result = {}
    for side in ("own", "adverse"):
        touches = [i for i in instances if i["category"] == "Touches" and i["side"] == side]
        total = len(touches)
        won = sum(1 for i in touches if i["success"] is True)
        tqb_plus = sum(1 for i in touches if "TQB +" in _label_texts(i, None))

        call_names = defaultdict(int)
        jump_success = {j: {"gagne": 0, "perdu": 0} for j in TOUCH_JUMP_COUNTS}
        colors = defaultdict(int)
        letters = defaultdict(int)
        for i in touches:
            conquete = _label_texts(i, "CONQUETE")
            for c in conquete:
                if c in TOUCH_CALL_NAMES:
                    call_names[c] += 1
                elif c in TOUCH_COLORS:
                    colors[c] += 1
                elif c in TOUCH_LETTERS:
                    letters[c] += 1
            jnum = next((t for t in conquete if t in TOUCH_JUMP_COUNTS), None)
            if jnum:
                if "GAGNE" in conquete:
                    jump_success[jnum]["gagne"] += 1
                elif "PERDU" in conquete:
                    jump_success[jnum]["perdu"] += 1

        jump_rates = {}
        for j in TOUCH_JUMP_COUNTS:
            g, p = jump_success[j]["gagne"], jump_success[j]["perdu"]
            jump_rates[j] = {"gagne": g, "perdu": p, "pct": round(g / (g + p) * 100) if (g + p) else None}

        result[side] = {
            "total": total,
            "won": won,
            "success_rate": round(won / total * 100, 1) if total else None,
            "tqb_plus": tqb_plus,
            "exploitable_rate": round(tqb_plus / total * 100, 2) if total else None,
            "call_names": dict(sorted(call_names.items(), key=lambda x: -x[1])),
            "jump_rates": jump_rates,
            "colors": dict(sorted(colors.items(), key=lambda x: -x[1])),
            "letters": dict(sorted(letters.items(), key=lambda x: -x[1])),
        }
    return result


# ---- Mêlée (scrum) ----------------------------------------------------------

def compute_scrum_detail(instances):
    result = {}
    for side in ("own", "adverse"):
        melees = [i for i in instances if i["category"] == "Mêlées" and i["side"] == side]
        total = len(melees)
        avance = sum(1 for i in melees if "AVANCE" in _label_texts(i, "MÊLÉE"))
        stable = sum(1 for i in melees if "STABLE" in _label_texts(i, "MÊLÉE"))
        rejoue = sum(1 for i in melees if "REJOUE" in _label_texts(i, "MÊLÉE"))
        won = sum(1 for i in melees if "GAGNE" in _label_texts(i, "MÊLÉE"))
        lost = sum(1 for i in melees if "PERDU" in _label_texts(i, "MÊLÉE"))

        zone_grid = {tag: {"count": 0, "gagne": 0} for tag in PHASE_TAGS}
        for i in melees:
            mtags = _label_texts(i, "MÊLÉE")
            for tag in PHASE_TAGS:
                if tag in mtags:
                    zone_grid[tag]["count"] += 1
                    if "GAGNE" in mtags:
                        zone_grid[tag]["gagne"] += 1

        result[side] = {
            "total": total,
            "avance": avance,
            "stable": stable,
            "avance_pct": round(avance / (avance + stable) * 100) if (avance + stable) else None,
            "stable_pct": round(stable / (avance + stable) * 100) if (avance + stable) else None,
            "won": won,
            "lost": lost,
            "won_pct": round(won / (won + lost) * 100) if (won + lost) else None,
            "rejoue": rejoue,
            "zone_grid": zone_grid,
        }
    return result


# ---- Jeu au pied (kicking) --------------------------------------------------

def _normalize_label(text):
    """Minuscule + sans accents, pour comparer des labels codés à la main sans se soucier
    de la casse ou des accents (ex : "Gagne" / "gagné" / "GAGNE" doivent tous matcher)."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.strip().lower()


# Labels codés sur les coups de pied qui ne sont pas des "types" de coup de pied
# (résultat de duel aérien, qualité de zone...) : à exclure du graphique par type,
# sinon ils s'affichent comme des barres à côté des vrais types de coup de pied.
# Comparaison insensible à la casse/aux accents (voir _normalize_label).
KICK_SUBTYPE_EXCLUDED = {
    _normalize_label(t) for t in
    ["bon jump", "bonne zone", "mauvaise zone", "gagne", "perdu", "contestable", "conteste"]
}



# ---- Tableaux joueurs --------------------------------------------------------

PLAYER_NAME_HELP = "Regroupe toutes les actions individuelles codées sous le nom du joueur dans Sportscode."



# ---- Tableaux joueurs (convention 2026) --------------------------------------
# Alignés sur la méthodologie du rapport vidéo de référence "Statistiques
# individuelles Bordeaux" (bilan positif/neutre/négatif + détail par secteur) :
# "JOUEURS OFF" fait foi pour les totaux d'actions individuelles, les groupes
# "Contacts"/"Passes"/"Offload"/"RCE"/"Aériens" qualifient certaines d'entre elles
# en +/-/= (ou +/- pour Chasseur, +/= pour Duels aériens/Rebonds), et
# "Snipers"/"Chasseur"/"Combattant"/"Disciplines" sont les rôles défensifs (comme
# sur la page CSC), ici recensés joueur par joueur plutôt qu'agrégés pour l'équipe.

_ATTACK_ACTION_KEYS = {
    "DEF BATTUS": "def_battu", "PDB": "pdb",
    "BREAK": "break", "CARTOUCHES": "cartouche", "MELEES": "melee_portee",
}

# Regroupe les "ballons gagnés" et "contre-rucks" (groupe Chasseur) avec les
# interceptions (Joueurs Off) : le rapport de référence les affiche sous une seule
# colonne "Ballons récupérés dans le jeu".
CHASSEUR_RECUP_TEXTS = {"CONTRE RUCK", "BALLONS GAGNES"}


# ---- Grille de codage individuelle 2026-27 (novembre 2026) --------------------
# Dans la nouvelle grille de Téo, le nom de l'action n'est plus un label du groupe
# « Joueurs Off » : chaque action a son propre groupe (« Contact » / « Contacts »,
# « Passes », « Offload », « Soutiens », « Def battus », « Pertes de balles », « Score »,
# « Coup d'envoi », « Reception CE », « JAP », « Jeu aériens », « Joueur Défense »,
# « Contre Ruck »…). Plutôt que de réécrire chaque calcul, on TRADUIT ces labels dans
# l'ancienne écriture au chargement du match (voir app._row_to_match) : toutes les pages
# (joueurs, bilan attaque, CSC, notes, saison) lisent alors les deux grilles avec le même
# code. Rien n'est modifié en base, et une instance déjà codée à l'ancienne n'est pas
# touchée (un label n'est ajouté que s'il manque) : un fichier mi-ancien mi-nouveau ne
# compte jamais une action deux fois.
NG_GROUPE_ACTIONS = "Joueurs Off"
NG_QUALITES = ("+", "=", "-")
# Groupes de qualité du jeu au pied, un par type de coup de pied.
NG_JAP_GROUPES = ("PENALTOUCHE", "JAP LONG", "JAP PRESSION", "AUTRE JAP", "50/22")
# Résultats négatifs du jeu au pied : touche non trouvée, directe en touche, coup de pied contré.
NG_JAP_NEGATIFS = {"RATE", "RATEE", "DIRECT", "CONTRE"}
NG_AERIENS_OFF = {"DUELS AERIENS OFF", "REBONDS", "REBOND", "CORBEILLES", "CORBEILLE", "RECEPTION JAP SOL"}
NG_AERIENS_DEF = {"DUELS AERIENS DEF"}
NG_GROUPES_JOUEUR_DEF = ("JOUEUR DEFENSE", "JOUEURS DEFENSE", "JOUEUR DEF", "JOUEURS DEF")
# Groupes qui n'existent que dans la nouvelle grille et n'ont pas d'équivalent « Joueurs Off » :
# une instance qui n'a qu'eux reçoit un label neutre pour compter comme une action codée.
NG_GROUPES_SEULS = {"TOUCHES", "TOUCHES OFF", "TOUCHES DEF", "TOUCHES OFF LANCE", "TOUCHES OFF SAUTEUR",
                    "TOUCHES OFF TQB", "TOUCHES DEF SAUTEUR", "MELEE OFF", "MELEES OFF", "MELEE DEF",
                    "MELEES DEF", "CONTRE RUCK"} | set(NG_GROUPES_JOUEUR_DEF)
NG_ACTION_NEUTRE = "Action"
GROUPES_ACTIONS_INDIV = ("JOUEURS OFF", "SNIPERS", "CHASSEUR", "COMBATTANT", "DISCIPLINES")


def _ng_groupes(instance):
    """{groupe normalisé: [textes normalisés, dans l'ordre, doublons gardés]} d'une instance."""
    g = {}
    for lab in instance.get("labels") or []:
        g.setdefault(_normalize_tag(lab.get("group")), []).append(_normalize_tag(lab.get("text")))
    return g


def _ng_joueur_def(g):
    """Textes du groupe « Joueur Défense » (Effort, Erreur def, Interception, Ballons gagnés, Ballon
    contré), quelle que soit l'écriture du groupe ; « Effort » a aussi été codé sans groupe."""
    vals = []
    for nom in NG_GROUPES_JOUEUR_DEF:
        vals += g.get(nom, [])
    if "EFFORT" in g.get("", []):
        vals.append("EFFORT")
    return vals


def _traduire_instance(inst):
    """Labels à ajouter à une instance de joueur pour l'écrire aussi dans l'ancienne grille
    (liste de {group, text}, vide si rien à traduire)."""
    g = _ng_groupes(inst)
    if not g:
        return []
    jo = set(g.get("JOUEURS OFF", ()))
    ajouts = []

    def action(texte, n=1):
        if _normalize_tag(texte) not in jo:
            ajouts.extend({"group": NG_GROUPE_ACTIONS, "text": texte} for _ in range(n))
            jo.add(_normalize_tag(texte))

    def qualite(cible, sources):
        """Recopie les + / = / - des groupes 'sources' dans le groupe 'cible' s'il n'en a pas déjà."""
        if any(q in g.get(_normalize_tag(cible), ()) for q in NG_QUALITES):
            return
        vus = []
        for src in sources:
            for t in g.get(src, ()):
                if t in NG_QUALITES and t not in vus:
                    vus.append(t)
        ajouts.extend({"group": cible, "text": t} for t in vus)

    if "CONTACTS" in g.get("CONTACT", ()):
        action("Contacts")
    if "PASSES" in g.get("PASSES", ()):
        action("Passes")
    if set(g.get("OFFLOAD", ())) & PLAYER_ACTION_OFFLOAD:
        if not (jo & PLAYER_ACTION_OFFLOAD):
            action("Offloads")
    n = g.get("DEF BATTUS", []).count("DEF BATTUS")
    if n:
        action("Def battus", n)
    soutiens = g.get("SOUTIENS", [])
    if "SOUTIENS OFF" in soutiens:
        action("Soutiens off")
        for rang, texte in (("1ER", "1er"), ("2EME", "2eme"), ("3+", "3+")):
            if rang in soutiens:
                action(texte)
    if "CARTOUCHES" in soutiens:
        action("Cartouches", soutiens.count("CARTOUCHES"))
    n = g.get("PERTES DE BALLES", []).count("PDB")
    if n:
        action("PDB", n)
    n = g.get("BREAK", []).count("BREAK")
    if n:
        action("Break", n)
    score = set(g.get("SCORE", ()))
    if score:
        if score & {"ESSAIS", "ESSAI"}:
            action("Essais")
        if score & {"TRANSFORMATIONS", "TRANSFORMATION"}:
            action("Transformations")
        if score & PLAYER_ACTION_PENALTY and not (jo & PLAYER_ACTION_PENALTY):
            action("Pénalité")
        if score & {"DROP", "DROPS"} and not (jo & {"DROP", "DROPS"}):
            action("Drop")
        if "SPECIFIQUES" not in g:
            if score & {"REUSSI", "REUSSIE"}:
                ajouts.append({"group": "Spécifiques", "text": "Réussi"})
            elif score & {"RATE", "RATEE"}:
                ajouts.append({"group": "Spécifiques", "text": "Raté"})
    if "COUP D'ENVOI" in g.get("COUP D'ENVOI", ()):
        action("Coup d'envoi")
    if "RECEPTION CE" in g.get("RECEPTION CE", ()):
        action("Reception CE")
        qualite("RCE", ["RECEPTION CE"])
    jap = g.get("JAP", [])
    pt = "PENALTOUCHE" in jap or "PENALTOUCHE" in g
    # Pénaltouche = une action à part (jamais comptée dans le jeu au pied) : son libellé et sa qualité
    # (groupe « Pénaltouche » du XML) sont lus tels quels par compute_player_ruck_table.
    if pt:
        action("Pénaltouche")
    jap = [t for t in jap if t != "PENALTOUCHE"]
    if jap or any(grp in g for grp in NG_JAP_GROUPES if grp != "PENALTOUCHE"):
        action("JAP")
        if not any(q in jap for q in NG_QUALITES):
            vus = []
            for grp in (x for x in NG_JAP_GROUPES if x != "PENALTOUCHE"):
                for t in g.get(grp, ()):
                    t = "-" if t in NG_JAP_NEGATIFS else t
                    if t in NG_QUALITES and t not in vus:
                        vus.append(t)
            if not vus and set(jap) & NG_JAP_NEGATIFS:
                vus.append("-")
            if not vus and "50/22" in jap:
                vus.append("+")
            ajouts.extend({"group": "JAP", "text": t} for t in vus)
    aer = g.get("JEU AERIENS", [])
    if aer or "JEU AERIENS DEF" in g or "JEU AERIENS OFF" in g:
        if set(aer) & {"REBONDS", "REBOND"}:
            action("Rebonds")
        else:
            action("Duels aériens")
        qualite("Aériens", ["JEU AERIENS", "JEU AERIENS OFF", "JEU AERIENS DEF"])
    jd = _ng_joueur_def(g)
    if "INTERCEPTION" in jd:
        action("Interception")
    if "BALLONS GAGNES" in jd and "BALLONS GAGNES" not in g.get("CHASSEUR", ()):
        ajouts.append({"group": "Chasseur", "text": "Ballons gagnés"})
    cr = g.get("CONTRE RUCK", [])
    if "CONTRE RUCK" in cr and "GAGNE" in cr and "CONTRE RUCK" not in g.get("CHASSEUR", ()):
        ajouts.append({"group": "Chasseur", "text": "Contre ruck"})
    if "MELEES OFF" in g.get("MELEE OFF", ()) and not (jo & {"MELEES", "MELEES OFF"}):
        action("Mêlées off")
    # Action sans équivalent dans l'ancienne grille (rôle de touche, mêlée, effort…) : label neutre,
    # pour que l'instance compte comme une action codée et que son code soit reconnu comme un joueur.
    groupes_apres = set(g) | {_normalize_tag(a["group"]) for a in ajouts}
    if (not (groupes_apres & set(GROUPES_ACTIONS_INDIV))
            and (set(g) & NG_GROUPES_SEULS or "EFFORT" in jd)):
        ajouts.append({"group": NG_GROUPE_ACTIONS, "text": NG_ACTION_NEUTRE})
    return ajouts


# Actions qui doivent porter une qualité dans la nouvelle grille : (libellé, groupe de l'action, texte de
# l'action, groupes où chercher la qualité, qualités admises).
NG_CONTROLE_QUALITE = [
    ("Contact", "CONTACT", "CONTACTS", ("CONTACTS",), {"+", "=", "-"}),
    ("Passe", "PASSES", "PASSES", ("PASSES",), {"+", "=", "-", "RATE", "RATEE"}),
    ("Offload", "OFFLOAD", "OFFLOADS", ("OFFLOAD",), {"+", "=", "-", "SUPER", "+ GARDE", "- GARDE", "PERDU"}),
    ("Soutien", "SOUTIENS", "SOUTIENS OFF", ("SOUTIENS",), {"+", "-"}),
    ("Cartouche", "SOUTIENS", "CARTOUCHES", ("SOUTIENS",), {"+", "-"}),
    ("Plaquage (sniper)", "SNIPERS", "SNIPER", ("SNIPERS",), {"+", "=", "-"}),
    ("Combattant", "COMBATTANT", "COMBATTANT", ("COMBATTANT",), {"+", "=", "-"}),
    ("Chasseur", "CHASSEUR", "CHASSEUR", ("CHASSEUR",), {"+", "=", "-"}),
    ("Coup d'envoi", "COUP D'ENVOI", "COUP D'ENVOI", ("COUP D'ENVOI", "RCE"), {"+", "=", "-"}),
    ("Réception CE", "RECEPTION CE", "RECEPTION CE", ("RECEPTION CE", "RCE"), {"+", "=", "-"}),
    ("Lancer en touche", "TOUCHES OFF", "LANCE", ("TOUCHES OFF LANCE",), {"+", "-"}),
    ("Prise en touche", "TOUCHES OFF", "PRISE EN TOUCHE", ("TOUCHES OFF SAUTEUR",), {"+", "-"}),
    ("TQB", "TOUCHES OFF", "TQB", ("TOUCHES OFF TQB",), {"+", "-"}),
    ("Sauteur déf.", "TOUCHES DEF", "SAUTEUR DEF", ("TOUCHES DEF SAUTEUR",), {"+", "-"}),
    ("Mêlée off.", "MELEE OFF", "MELEES OFF", ("MELEE OFF", "MELEES OFF"), {"+", "-", "GAGNE", "PERDU", "PENALISES", "PENALISE"}),
    ("Mêlée déf.", "MELEE DEF", "MELEES DEF", ("MELEE DEF", "MELEES DEF"), {"+", "-", "GAGNE", "PERDU", "PENALISES", "PENALISE"}),
    ("Transformation", "SCORE", "TRANSFORMATIONS", ("SCORE", "SPECIFIQUES"), {"REUSSI", "REUSSIE", "RATE", "RATEE"}),
    ("Duel aérien déf.", "JEU AERIENS", "DUELS AERIENS DEF", ("JEU AERIENS DEF", "JEU AERIENS"), {"+", "=", "-"}),
    ("Duel aérien off.", "JEU AERIENS", "DUELS AERIENS OFF", ("JEU AERIENS OFF", "JEU AERIENS"), {"+", "=", "-"}),
]
# Actions dont l'absence de qualité est normale : prise en touche non réalisée (le sauteur saute mais le
# lancer ne lui permet pas d'attraper) et mêlée rejouée. Elles ne sont pas signalées.
NG_SANS_QUALITE_NORMAL = {"Prise en touche", "Mêlée off.", "Mêlée déf."}
# Groupes de labels connus sur un code de joueur (les autres sont signalés : rien n'est ignoré en silence).
NG_GROUPES_CONNUS = ({"", "JOUEURS OFF", "SNIPERS", "CHASSEUR", "COMBATTANT", "DISCIPLINES", "CHRONO", "CONTACT",
                      "CONTACTS", "PASSES", "OFFLOAD", "DEF BATTUS", "SOUTIENS", "PERTES DE BALLES", "BREAK", "SCORE",
                      "SPECIFIQUES", "COUP D'ENVOI", "RECEPTION CE", "RCE", "JAP", "JEU AERIENS", "JEU AERIENS DEF",
                      "JEU AERIENS OFF", "AERIENS", "POINTS", "CHASSE", "CHASSES", "LANCER", "LANCEUR", "LANCE"}
                     | NG_GROUPES_SEULS | set(NG_JAP_GROUPES))


def controle_codage(instances):
    """Défauts de codage des actions individuelles, pour que Téo les corrige dans Sportscode plutôt que
    de les voir comptés de travers : instance de joueur sans aucun label, action sans qualité (elle
    n'est alors rangée ni en +, ni en =, ni en -), même action posée plusieurs fois sur une instance,
    groupe de labels inconnu du site. Chaque ligne : {type, joueur, temps (mm:ss de la vidéo), detail}.
    Se lit sur les instances du fichier, traduites ou non."""
    if not instances:
        return []
    noms = _new_convention_player_names(traduire_grille(instances))
    out = []

    def ligne(type_, inst, detail):
        t = int(inst.get("start") or 0)
        out.append({"type": type_, "joueur": inst.get("code_raw"), "temps": f"{t // 60}:{t % 60:02d}",
                    "start": inst.get("start") or 0, "detail": detail})

    for inst in instances:
        if inst.get("code_raw") not in noms:
            continue
        g = _ng_groupes(inst)
        if not inst.get("labels"):
            continue  # instance posée seulement pour montrer l'image aux coachs : normal, pas signalée
        for libelle, groupe, texte, groupes_q, admises in NG_CONTROLE_QUALITE:
            n = g.get(groupe, []).count(texte)
            if not n:
                continue
            if n > 1 and groupe not in ("SOUTIENS",):
                ligne("doublon", inst, f"{libelle} posé {n} fois sur la même instance (compté une seule fois)")
            if libelle not in NG_SANS_QUALITE_NORMAL and not any(
                    q in admises for gq in groupes_q for q in g.get(gq, ())):
                ligne("sans_qualite", inst, f"{libelle} sans qualité")
        if "SOUTIENS OFF" in g.get("SOUTIENS", ()) and not (set(g["SOUTIENS"]) & {"1ER", "2EME", "3+"}):
            ligne("sans_qualite", inst, "Soutien sans rang (1er / 2e / 3+)")
        for type_jap in g.get("JAP", ()):
            if type_jap in NG_JAP_GROUPES and not (set(g.get(type_jap, ())) & ({"+", "=", "-"} | NG_JAP_NEGATIFS)):
                ligne("sans_qualite", inst, f"Jeu au pied « {type_jap.capitalize()} » sans qualité")
        for groupe in g:
            if groupe not in NG_GROUPES_CONNUS:
                ligne("inconnu", inst, f"Groupe de labels non lu par le site : « {groupe} » ({', '.join(sorted(set(g[groupe])))})")
    out.sort(key=lambda r: r["start"])
    return out


def traduire_grille(instances):
    """Renvoie les instances avec, sur les codes de joueurs, les actions de la nouvelle grille
    réécrites AUSSI dans l'ancienne (voir le commentaire ci-dessus). Les instances sans rien à
    traduire sont rendues telles quelles ; les autres sont copiées (la liste d'origine n'est pas
    modifiée). Les codes d'équipe (« UBB … », « <adversaire> … ») ne sont jamais traduits."""
    if not instances:
        return instances
    adv_token = _detect_adverse_token(instances)
    equipes = {"UBB", "ADV", "ADVERSE"} | ({adv_token} if adv_token else set())
    out = []
    for inst in instances:
        if inst.get("labels"):
            tokens = _normalize_tag(inst.get("code_raw")).split()
            if tokens and tokens[0] not in equipes:
                ajouts = _traduire_instance(inst)
                if ajouts:
                    inst = dict(inst)
                    inst["labels"] = list(inst["labels"]) + ajouts
        out.append(inst)
    return out


def _new_convention_player_names(instances):
    """Voir _new_convention_player_names_calcul (résultat mémorisé pendant la requête ; copie rendue)."""
    return set(_memo_instances("joueurs", instances, lambda: _new_convention_player_names_calcul(instances)))


def _new_convention_player_names_calcul(instances):
    """Noms de joueurs réels : tout code qui porte au moins un label des groupes propres
    aux actions individuelles (JOUEURS OFF/SNIPERS/CHASSEUR/COMBATTANT/DISCIPLINES).

    Exclut les codes "bucket" par équipe (ex. 'UBB DEF BATTUS', 'UBB POSSESSION', ou côté
    adverse 'USC POSSESSION' — le vrai nom de l'adversaire, détecté par
    _detect_adverse_token, change à chaque match) : quand l'analyste n'a pas pu
    identifier le porteur de balle en direct, il arrive qu'il tague l'action sur un code
    d'équipe générique plutôt que sur un joueur — ce code porte alors lui aussi ces
    groupes, mais commence toujours par le préfixe d'équipe, jamais par un nom de
    famille."""
    adv_token = _detect_adverse_token(instances)
    bucket_prefixes = {"UBB", "ADV", "ADVERSE"} | ({adv_token} if adv_token else set())
    names = set()
    for i in instances:
        tokens = _normalize_tag(i["code_raw"]).split()
        if tokens[:1] and tokens[0] in bucket_prefixes:
            continue
        for lab in i["labels"]:
            if _normalize_tag(lab["group"]) in ("JOUEURS OFF", "SNIPERS", "CHASSEUR", "COMBATTANT", "DISCIPLINES"):
                names.add(i["code_raw"])
                break
    return names


def player_row_order(instances, row_order):
    """Filtre 'row_order' (ordre des boutons du fichier Sportscode, voir
    parse_sportscode_xml) pour ne garder que les codes joueurs (mêmes critères que
    _new_convention_player_names), dans leur ordre d'origine — celui-là même dans
    lequel l'analyste vidéo a rangé l'effectif (typiquement n°1 à n°23). Les boutons
    d'équipe/catégorie (ex. 'UBB POSSESSION') sont écartés pour que la numérotation
    obtenue commence bien à 1 pour le premier joueur, plutôt que de reprendre l'index
    brut dans la liste complète des boutons."""
    player_names = _new_convention_player_names(instances)
    return [c for c in (row_order or []) if c in player_names]


@memo_contenu
def compute_player_activity(instances):
    """Nombre d'actions codées par joueur et par tranche de 20 minutes (0-20, 20-40, 40-60,
    60-80) : une action = une instance posée sur le code du joueur, rangée dans le quart-temps
    de son label « Chrono » (à défaut, celui de l'instance taguée précédente). Renvoie
    {nom: {'0-20': n, ..., 'total': n}} pour tous les joueurs du XML."""
    period_of = _period_lookup(instances)
    out = {name: {q: 0 for q in POSSESSION_QUARTER_ORDER} for name in _new_convention_player_names(instances)}
    for i in instances:
        row = out.get(i["code_raw"])
        if row is None:
            continue
        q = period_of(i)
        if q in row:
            row[q] += 1
    for row in out.values():
        row["total"] = sum(row[q] for q in POSSESSION_QUARTER_ORDER)
    return out


@memo_contenu
def compute_player_attack_table(instances):
    """Contact, passes, offloads, soutien au ruck, déchet/discipline offensive par joueur
    (convention 2026 : groupes 'Contacts'/'Passes'/'Offload'/'Disciplines').

    « % propres » (passes) et « % réussite » (offload) comptent les + ET les = comme
    réussis, seuls les - (imprécis) comptent contre — c'est la même règle que pour le
    contact, et celle du rapport vidéo de référence (« % propres regroupe les + et les
    = »). Les essais/transformations sont sur le tableau Conquête (voir
    compute_player_ruck_table), pas ici."""
    rows = {}
    for name in _new_convention_player_names(instances):
        rows[name] = {"contact_plus": 0, "contact_minus": 0, "contact_neutre": 0,
                      "passe_plus": 0, "passe_minus": 0, "passe_neutre": 0, "passes": 0,
                      "offload_plus": 0, "offload_minus": 0, "offload_neutre": 0, "offloads": 0,
                      "def_battu": 0, "pdb": 0, "soutien_1er": 0, "soutien_2eme": 0, "soutien_3plus": 0,
                      "break": 0, "cartouche": 0, "melee_portee": 0, "penalite_off": 0, "penalite_def": 0,
                      "penalite_autre": 0,
                      # Grille 2026-27 : passe ratée (n'arrive pas), passes break et décisives (comptées
                      # à part, hors qualité), offloads « Super » / « Perdu », type du défenseur battu,
                      # qualité + / - de chaque soutien (par rang) et des cartouches.
                      "passe_ratee": 0, "passe_break": 0, "passe_decisive": 0,
                      "offload_super": 0, "offload_perdu": 0, "offload_garde_plus": 0, "offload_garde_moins": 0,
                      "def_battu_ring": 0, "def_battu_cordes": 0,
                      "soutien_1er_plus": 0, "soutien_1er_moins": 0, "soutien_2eme_plus": 0,
                      "soutien_2eme_moins": 0, "soutien_3plus_plus": 0, "soutien_3plus_moins": 0,
                      "cartouche_plus": 0, "cartouche_moins": 0}

    # Pénalités : la Discipline collective de chaque match fait foi (voir app._row_to_match, qui
    # pose le détail {joueur: {off, def, autre}} sur la 1re instance du match). Les labels
    # « Disciplines Off / Def » des codes joueurs ne servent que si le match n'a pas de
    # discipline collective.
    couvert = False
    for i in instances:
        if "_disc_ind" in i:
            d_ind = i["_disc_ind"]
            couvert = d_ind is not None
            for nom, s in (d_ind or {}).items():
                if nom in rows:
                    rows[nom]["penalite_off"] += s.get("off", 0)
                    rows[nom]["penalite_def"] += s.get("def", 0)
                    rows[nom]["penalite_autre"] += s.get("autre", 0)
        code = i["code_raw"]
        if code not in rows:
            continue
        row = rows[code]
        groups = {}
        for lab in i["labels"]:
            groups.setdefault(_normalize_tag(lab["group"]), set()).add(_normalize_tag(lab["text"]))
        off = groups.get("JOUEURS OFF", set())

        c = groups.get("CONTACTS", set())
        if "CONTACTS" in off:
            if "+" in c:
                row["contact_plus"] += 1
            elif "-" in c:
                row["contact_minus"] += 1
            else:
                row["contact_neutre"] += 1
        p = groups.get("PASSES", set())
        if "PASSES" in off:
            row["passes"] += 1
            if p & {"RATE", "RATEE"}:
                # Passe ratée : elle n'arrive pas. Comptée dans le total (donc contre le « % propres »),
                # à part du « - » qui est une passe de mauvaise qualité mais arrivée.
                row["passe_ratee"] += 1
            elif "+" in p:
                row["passe_plus"] += 1
            elif "-" in p:
                row["passe_minus"] += 1
            else:
                row["passe_neutre"] += 1
        o = groups.get("OFFLOAD", set())
        if off & PLAYER_ACTION_OFFLOAD:
            row["offloads"] += 1
            # Grille 2026-27 : « Super » et « + Gardé » = offload réussi ; « - Gardé » (mauvais mais
            # gardé) et « Perdu » = négatif. « Super » et « Perdu » ont en plus leur compteur.
            if o & {"+", "SUPER", "+ GARDE"}:
                row["offload_plus"] += 1
                if "SUPER" in o:
                    row["offload_super"] += 1
                elif "+ GARDE" in o:
                    row["offload_garde_plus"] += 1
            elif o & {"-", "- GARDE", "PERDU"}:
                row["offload_minus"] += 1
                if "PERDU" in o:
                    row["offload_perdu"] += 1
                elif "- GARDE" in o:
                    row["offload_garde_moins"] += 1
            else:
                row["offload_neutre"] += 1
        sq = groups.get("SOUTIENS", set())
        if "SOUTIENS OFF" in off:
            # Plusieurs rangs sur la même instance (« 2eme » et « 3+ ») = plusieurs soutiens.
            # Qualité du soutien (grille 2026-27) : + ou - posé dans le groupe « Soutiens ».
            signe = "plus" if "+" in sq else ("moins" if "-" in sq else None)
            for rang, cle in (("1ER", "soutien_1er"), ("2EME", "soutien_2eme"), ("3+", "soutien_3plus")):
                if rang in off:
                    row[cle] += 1
                    if signe:
                        row[f"{cle}_{signe}"] += 1
        disc = groups.get("DISCIPLINES", set())
        if not couvert:
            if "DISCIPLINES OFF" in disc:
                row["penalite_off"] += 1
            if "DISCIPLINES DEF" in disc:
                row["penalite_def"] += 1
        # Un label répété sur la même instance (« Def battus » posé deux fois) = deux actions :
        # on compte chaque occurrence, pas seulement les labels distincts.
        for lab in i["labels"]:
            grp = _normalize_tag(lab["group"])
            txt = _normalize_tag(lab["text"])
            if grp == "JOUEURS OFF":
                if txt in _ATTACK_ACTION_KEYS:
                    row[_ATTACK_ACTION_KEYS[txt]] += 1
                    if txt == "CARTOUCHES" and "CARTOUCHES" in sq:
                        # Qualité de la cartouche : + ou - du groupe « Soutiens » (grille 2026-27).
                        if "+" in sq:
                            row["cartouche_plus"] += 1
                        elif "-" in sq:
                            row["cartouche_moins"] += 1
            elif grp == "PASSES":
                if txt == "BREAK":
                    row["passe_break"] += 1
                elif txt in ("DECISIVE", "DECISIVES"):
                    row["passe_decisive"] += 1
            elif grp == "DEF BATTUS":
                if txt in ("RING", "RINGS"):
                    row["def_battu_ring"] += 1
                elif txt in ("CORDE", "CORDES"):
                    row["def_battu_cordes"] += 1

    result = []
    totals = defaultdict(int)
    for name, r in rows.items():
        contact_tot = r["contact_plus"] + r["contact_minus"] + r["contact_neutre"]
        offload_tot = r["offload_plus"] + r["offload_minus"] + r["offload_neutre"]
        soutien_total = r["soutien_1er"] + r["soutien_2eme"] + r["soutien_3plus"]
        if (contact_tot + r["passes"] + offload_tot + soutien_total + r["def_battu"] + r["pdb"]
                + r["break"] + r["cartouche"] + r["melee_portee"] + r["penalite_off"] + r["penalite_def"]
                + r["penalite_autre"] + r["passe_break"] + r["passe_decisive"]) == 0:
            continue
        passe_pct_num = r["passe_plus"] + r["passe_neutre"]
        offload_pct_num = r["offload_plus"] + r["offload_neutre"]
        row_out = {
            "name": name, **r,
            "contact_total": contact_tot, "contact_pct": round(r["contact_plus"] / contact_tot * 100) if contact_tot else None,
            "passe_total": r["passes"], "passe_pct": round(passe_pct_num / r["passes"] * 100) if r["passes"] else None,
            "offload_total": r["offloads"], "offload_pct": round(offload_pct_num / r["offloads"] * 100) if r["offloads"] else None,
            "soutien_total": soutien_total,
        }
        result.append(row_out)
        for k, v in r.items():
            totals[k] += v
    result.sort(key=lambda x: x["name"].casefold())
    return {"rows": result, "totals": dict(totals)}


@memo_contenu
def compute_player_defense_table(instances):
    """Plaquages (Snipers : réussis/manqués/tentés, hauteur, qualité +/=/-), Combattant,
    Chasseur (montées sur jeu au pied, +/-) et ballons récupérés dans le jeu (contre-rucks
    + ballons gagnés + interceptions) par joueur — mêmes groupes que la page CSC et le
    rapport vidéo de référence, ici par joueur plutôt qu'agrégés pour l'équipe."""
    rows = {}
    for name in _new_convention_player_names(instances):
        rows[name] = {"plaquage_dominant": 0, "plaquage_neutre": 0, "plaquage_passif": 0, "plaquage_rate": 0,
                      "plaquage_bas": 0, "plaquage_haut": 0,
                      "combattant_plus": 0, "combattant_neutre": 0, "combattant_minus": 0, "combattant_balle": 0,
                      "chasseur_plus": 0, "chasseur_neutre": 0, "chasseur_minus": 0,
                      "ballons_recuperes": 0, "interception": 0, "contre_ruck": 0,
                      # Grille 2026-27 : Effort (action sans ballon), Erreur def, Ballon contré, contre-ruck
                      # de simple pression (sans ballon gagné), duels aériens défensifs + / = / -.
                      "effort": 0, "erreur_def": 0, "ballon_contre": 0, "contre_ruck_pression": 0,
                      "aer_def_plus": 0, "aer_def_neutre": 0, "aer_def_moins": 0}

    for i in instances:
        code = i["code_raw"]
        if code not in rows:
            continue
        row = rows[code]
        ng = _ng_groupes(i)
        jd = _ng_joueur_def(ng)
        row["effort"] += jd.count("EFFORT")
        row["erreur_def"] += jd.count("ERREUR DEF")
        row["ballon_contre"] += jd.count("BALLON CONTRE") + jd.count("BALLONS CONTRES")
        cr = ng.get("CONTRE RUCK", ())
        if "CONTRE RUCK" in cr and "PRESSION" in cr and "GAGNE" not in cr:
            row["contre_ruck_pression"] += 1
        if set(ng.get("JEU AERIENS", ())) & NG_AERIENS_DEF:
            qa = set(ng.get("JEU AERIENS DEF", ())) or (set() if set(ng.get("JEU AERIENS", ())) & NG_AERIENS_OFF
                                                         else set(ng.get("JEU AERIENS", ())))
            if "+" in qa:
                row["aer_def_plus"] += 1
            elif "-" in qa:
                row["aer_def_moins"] += 1
            elif "=" in qa:
                row["aer_def_neutre"] += 1
        sniper_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "SNIPERS"}
        if sniper_vals:
            # « Sniper » et « Sniper raté » sur la même instance : un plaquage réussi ET un
            # manqué (deux plaquages enchaînés), pas seulement le manqué.
            if "SNIPER RATE" in sniper_vals:
                row["plaquage_rate"] += 1
            if "SNIPER" in sniper_vals:
                if "+" in sniper_vals:
                    row["plaquage_dominant"] += 1
                elif "-" in sniper_vals:
                    row["plaquage_passif"] += 1
                else:
                    row["plaquage_neutre"] += 1
                if "BAS" in sniper_vals:
                    row["plaquage_bas"] += 1
                elif "HAUT" in sniper_vals:
                    row["plaquage_haut"] += 1
        combattant_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "COMBATTANT"}
        if "COMBATTANT" in combattant_vals:
            if "+" in combattant_vals:
                row["combattant_plus"] += 1
            elif "-" in combattant_vals:
                row["combattant_minus"] += 1
            else:
                row["combattant_neutre"] += 1
            if "BALLE" in combattant_vals:
                row["combattant_balle"] += 1
        chasseur_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "CHASSEUR"}
        if "CHASSEUR" in chasseur_vals:
            if "+" in chasseur_vals:
                row["chasseur_plus"] += 1
            elif "-" in chasseur_vals:
                row["chasseur_minus"] += 1
            else:
                row["chasseur_neutre"] += 1
        if chasseur_vals & CHASSEUR_RECUP_TEXTS:
            row["ballons_recuperes"] += 1
        if "CONTRE RUCK" in chasseur_vals:
            row["contre_ruck"] += 1
        off_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "JOUEURS OFF"}
        if "INTERCEPTION" in off_vals:
            row["ballons_recuperes"] += 1
            row["interception"] += 1

    result = []
    totals = defaultdict(int)
    for name, r in rows.items():
        tackle_total = r["plaquage_dominant"] + r["plaquage_neutre"] + r["plaquage_passif"] + r["plaquage_rate"]
        chasseur_total = r["chasseur_plus"] + r["chasseur_neutre"] + r["chasseur_minus"]
        combattant_total = r["combattant_plus"] + r["combattant_neutre"] + r["combattant_minus"]
        nouveau = (r["effort"] + r["erreur_def"] + r["ballon_contre"] + r["contre_ruck_pression"]
                   + r["aer_def_plus"] + r["aer_def_neutre"] + r["aer_def_moins"])
        if tackle_total + combattant_total + chasseur_total + r["ballons_recuperes"] + nouveau == 0:
            continue
        made = r["plaquage_dominant"] + r["plaquage_neutre"] + r["plaquage_passif"]
        row_out = {
            "name": name, **r,
            "plaquage_tentes": tackle_total,
            "plaquage_pct": round(made / tackle_total * 100) if tackle_total else None,
            "plaquage_low_sample": tackle_total < 3,
            "combattant_total": combattant_total,
            "chasseur_total": chasseur_total,
        }
        result.append(row_out)
        for k, v in r.items():
            totals[k] += v
    result.sort(key=lambda x: x["name"].casefold())
    return {"rows": result, "totals": dict(totals)}


# ===========================================================================
# TABLEAU DE BORD PRINCIPAL (vue d'ensemble) : temps de jeu effectif (ball in
# play), % de gain de la ligne d'avantage, points par entrée, occupation du
# terrain nous vs adversaire. "Ball in play" est vérifié à la seconde près
# contre le chronomètre affiché sur le rapport de référence du club (39:07).
# ===========================================================================

MATCH_DURATION_REF_SECONDS = 80 * 60  # référence standard 80 minutes


def compute_ball_in_play(instances):
    """Temps de jeu effectif = somme des séquences codées 'Ball In Play'."""
    total = sum(max(i["duration"], 0) for i in instances
                if i["kind"] == "control" and i["category"] == "Ball In Play")
    return {
        "duration": round(total, 1),
        "duration_fmt": _fmt_mmss(total),
        "pct_match": round(total / MATCH_DURATION_REF_SECONDS * 100) if total else 0,
    }


BIP_DURATION_BUCKETS = [
    ("0-30s", 0, 30),
    ("30-45s", 30, 45),
    ("45s-1min", 45, 60),
    ("1min-1min15", 60, 75),
    ("1min15-1min30", 75, 90),
    ("1min30-1min45", 90, 105),
    ("1min45-2min", 105, 120),
    ("2min-2min30", 120, 150),
    ("2min30-3min", 150, 180),
    ("3min et +", 180, None),
]


def _bucket_durations(durations, buckets=BIP_DURATION_BUCKETS):
    """Répartit une liste de durées (secondes) dans des tranches, avec compte + %."""
    counts = {label: 0 for label, _, _ in buckets}
    for d in durations:
        d = max(d, 0)
        for label, lo, hi in buckets:
            if d >= lo and (hi is None or d < hi):
                counts[label] += 1
                break
    total = len(durations)
    return {
        "total": total,
        "buckets": {
            label: {"count": n, "pct": round(n / total * 100) if total else 0}
            for label, n in counts.items()
        },
    }


def compute_bip_sequences(instances):
    """Répartition des séquences 'Ball In Play' (temps de jeu effectif) par tranche de durée,
    à partir de la durée (end - start) de chaque séquence codée 'Ball In Play' dans le XML."""
    durations = [i["duration"] for i in instances
                 if i["kind"] == "control" and i["category"] == "Ball In Play"]
    return _bucket_durations(durations)



def compute_occupation(instances):
    """Occupation du terrain : répartition (nous vs adversaire) des événements
    codés géolocalisés par zone du terrain — un indicateur territorial distinct
    de la possession (basé sur l'espace, pas sur le temps de détention du ballon)."""
    zones = aggregate_zones(instances)
    own_total = sum(zones.get("own", {}).values())
    adv_total = sum(zones.get("adverse", {}).values())
    total = own_total + adv_total
    return {
        "own_events": own_total,
        "adverse_events": adv_total,
        "own_pct": round(own_total / total * 100, 1) if total else None,
        "adverse_pct": round(adv_total / total * 100, 1) if total else None,
    }


@memo_contenu
def compute_overview_dashboard(instances, score):
    """Regroupe les métriques du nouveau tableau de bord de la page principale :
    temps de jeu effectif, % gain ligne d'avantage, points par entrée, occupation.

    "Points par entrée" = points totaux de l'équipe / nombre d'entrées en zone RAID."""
    entries_own = _cat_count(instances, "RAID", "own")
    entries_adverse = _cat_count(instances, "RAID", "adverse")
    own_score = score["own"] if score else 0
    adverse_score = score["adverse"] if score else 0
    return {
        "ball_in_play": compute_ball_in_play(instances),
        "gain_line": None,  # pas encore codé dans le XML : "Duel Contact" est un concept différent pour Téo
        "occupation": compute_occupation(instances),
        "entries": entries_own,
    "entries_adverse": entries_adverse,
        "points_per_entry": round(own_score / entries_own, 2) if entries_own else None,
        "points_per_entry_adverse": round(adverse_score / entries_adverse, 2) if entries_adverse else None,
        "lost_balls_own": _cat_count(instances, "Perte de balles", "own"),
        "lost_balls_adverse": _cat_count(instances, "Perte de balles", "adverse"),
        "score_detail": compute_score_detail(instances),
        "entry_types_own": compute_entry_types(instances, "own"),
        "entry_types_adverse": compute_entry_types(instances, "adverse"),
        "lineout": compute_lineout_detail(instances),
        "scrum": compute_scrum_detail(instances),
        "possession_by_period": compute_possession_by_period(instances),
        "occupation_by_period": compute_occupation_by_period(instances),
        "bip_sequences": compute_bip_sequences(instances),
    }


def compute_score_detail(instances):
    """Détail du score par type de points : essais, transformations, pénalités, drops."""
    result = {}
    for side in ("own", "adverse"):
        tries = _cat_count(instances, "Essai", side)
        conversions = sum(1 for i in instances if i["category"] == "Transformation" and i["side"] == side and _has_label(i, "REUSSI"))
        conversions_att = _cat_count(instances, "Transformation", side)
        penalties = sum(1 for i in instances if i["category"] in ("Penalité", "Pénalité") and i["side"] == side and _has_label(i, "REUSSI"))
        penalties_att = sum(1 for i in instances if i["category"] in ("Penalité", "Pénalité") and i["side"] == side)
        drops = sum(1 for i in instances if i["category"] in ("Drop", "Drop Goal") and i["side"] == side and _has_label(i, "REUSSI"))
        drops_att = sum(1 for i in instances if i["category"] in ("Drop", "Drop Goal") and i["side"] == side)
        result[side] = {
            "tries": tries,
            "conversions": conversions, "conversions_att": conversions_att,
            "penalties": penalties, "penalties_att": penalties_att,
            "drops": drops, "drops_att": drops_att,
        }
    return result


def compute_entry_types(instances, side):
    """Répartition des entrées en zone RAID par origine : course (RUN), sortie de camp (EXIT), pénalité (PENALITE)."""
    counts = defaultdict(int)
    for i in instances:
        if i["category"] == "RAID" and i["side"] == side:
            for lab in i["labels"]:
                if lab["group"] is None and lab["text"] in ("RUN", "EXIT", "PENALITE"):
                    counts[lab["text"]] += 1
    return dict(counts)


def _detect_halves(instances):
    """Détecte les deux mi-temps via la plus grande coupure temporelle dans le flux vidéo codé."""
    timed = sorted(instances, key=lambda x: x["start"])
    if len(timed) < 2:
        return None
    best_gap, split_idx = 0, None
    for idx in range(1, len(timed)):
        gap = timed[idx]["start"] - timed[idx - 1]["end"]
        if gap > best_gap:
            best_gap, split_idx = gap, idx
    if split_idx is None or best_gap < 300:
        return None
    return {
        "h1_start": timed[0]["start"], "h1_end": timed[split_idx - 1]["end"],
        "h2_start": timed[split_idx]["start"], "h2_end": timed[-1]["end"],
    }


def _period_bounds(instances):
    """4 tranches de jeu façon 'quart-temps' (2 par mi-temps), à partir de la coupure détectée.
    Approximation : chaque mi-temps codée est divisée en 2 moitiés égales (pas d'horloge de
    match exacte disponible dans le XML), étiquetées 0-20/20-40/40-60/60-80 par convention."""
    halves = _detect_halves(instances)
    if not halves:
        return None
    h1_mid = (halves["h1_start"] + halves["h1_end"]) / 2
    h2_mid = (halves["h2_start"] + halves["h2_end"]) / 2
    return [
        (halves["h1_start"], h1_mid, "0-20"),
        (h1_mid, halves["h1_end"], "20-40"),
        (halves["h2_start"], h2_mid, "40-60"),
        (h2_mid, halves["h2_end"], "60-80"),
    ]


def compute_possession_by_period(instances):
    """Répartition du temps de possession par tranche de jeu (approx. 20 minutes)."""
    bounds = _period_bounds(instances)
    if not bounds:
        return None
    result = {}
    for start, end, label in bounds:
        own = adv = 0.0
        for i in instances:
            if i["category"] == "Possession" and i["side"] in ("own", "adverse") and start <= i["start"] < end:
                if i["side"] == "own":
                    own += max(i["duration"], 0)
                else:
                    adv += max(i["duration"], 0)
        total = own + adv
        result[label] = {
            "own": round(own, 1), "adverse": round(adv, 1),
            "own_pct": round(own / total * 100) if total else None,
            "adverse_pct": round(adv / total * 100) if total else None,
        }
    return result


def compute_occupation_by_period(instances):
    """Répartition de l'occupation du terrain (événements géolocalisés) par tranche de jeu."""
    bounds = _period_bounds(instances)
    if not bounds:
        return None
    result = {}
    for start, end, label in bounds:
        own = adv = 0
        for i in instances:
            if i["kind"] == "stat" and i["zone"] and i["side"] in ("own", "adverse") and start <= i["start"] < end:
                if i["side"] == "own":
                    own += 1
                else:
                    adv += 1
        total = own + adv
        result[label] = {
            "own": own, "adverse": adv,
            "own_pct": round(own / total * 100) if total else None,
            "adverse_pct": round(adv / total * 100) if total else None,
        }
    return result


# ===========================================================================
# MOMENTUM — porté à l'identique du script "suivi_saison.py" développé à part
# par Téo (même constantes, mêmes formules : ne pas modifier les poids/seuils
# ci-dessous sans re-valider sur le match de référence qui a servi à les
# régler). Le modèle : cinq familles de codes symétriques, toutes exprimées
# en points espérés, lissées dans le temps puis comparées à une échelle FIXE
# (±3.5) pour que les matchs restent comparables entre eux d'une journée à
# l'autre. Un "temps fort" est une séquence d'au moins 2 minutes où le
# momentum reste au-dessus du seuil ; il est "converti" si l'équipe marque
# pendant la séquence ou dans les 90 secondes qui suivent.
#
# Contrainte importante : ce calcul lit les codes Sportscode BRUTS
# (match["instances"][i]["code_raw"]) selon la convention de tagging utilisée
# pour ce modèle ("01 - Possession", "UBB PDB" / "ADV PDB", "Possession
# Gold/Rumble/Cop/Rouge", "Défense <zone>", "UBB Ruck <zone>", "Marque" avec
# un label groupe "Type de marque"). Un match importé avec une autre
# convention de tagging (ex. la voie rapide "Importer un match UBB", ou
# l'ancien gabarit "N - Catégorie Côté") n'aura simplement aucun de ces codes
# reconnus : compute_momentum() renvoie alors un résultat avec des indicateurs
# à 0 et une alerte de conformité l'explique (voir "alerts" dans le retour),
# plutôt qu'un chiffre silencieusement faux.
# ===========================================================================

MOMENTUM_EQUIPE = "UBB"
MOMENTUM_ZONES = {"Gold": 11.0, "Rumble": 36.0, "Cop": 64.0, "Rouge": 89.0}


def _momentum_ep(m):
    """Points espérés d'une possession à m mètres de la ligne adverse."""
    return max(4.2 * math.exp(-m / 28.0) - 0.2, -0.2)


MOMENTUM_CODE_POSSESSION = {"01 - Possession": +1, "02 - Possesion": -1}
MOMENTUM_POIDS_POSSESSION = 0.30
MOMENTUM_POIDS_PDB = -2.0
MOMENTUM_POIDS_PENALITE = -2.5          # pénalité concédée (spécification de Téo)
MOMENTUM_POIDS_JAUNE = -3.0             # carton jaune : au moment de la sanction...
MOMENTUM_POIDS_JAUNE_INFERIORITE = -3.0 # ...puis réparti sur les 10 min d'infériorité
MOMENTUM_DUREE_JAUNE = 600.0
MOMENTUM_POIDS_ROUGE = -6.0
MOMENTUM_CODES_PDB_TPL = {"{E} PDB": +1, "ADV PDB": -1}
MOMENTUM_CODES_PENALITE_TPL = {"{E} Penalités concedées": +1, "ADV Penalités concedées": -1}
MOMENTUM_VALEUR_POINTS = {"Essai": 5, "Transformation": 2, "Pénalité": 3, "Drop": 3}
MOMENTUM_CODE_MARQUE = "Marque"
# Lettre du marqueur sur la courbe (E = essai, P = pénalité, D = drop).
MOMENTUM_LETTRE_MARQUE = {"Essai": "E", "Pénalité": "P", "Drop": "D"}
# Convention 2026 : mêmes zones, en codes normalisés ('GOLD', 'USC RUMBLE'...), et
# marques lues sur les codes '<EQUIPE> Essai/Transfo/Pénalité/Drop'.
MOMENTUM_NC_ZONES = {z.upper(): m for z, m in MOMENTUM_ZONES.items()}
MOMENTUM_NC_MARQUES = {
    "ESSAI": "Essai", "ESSAIS": "Essai",
    "TRANSFO": "Transformation", "TRANSFOS": "Transformation",
    "TRANSFORMATION": "Transformation", "TRANSFORMATIONS": "Transformation",
    "PENALITE": "Pénalité", "PENALITES": "Pénalité",
    "DROP": "Drop", "DROPS": "Drop",
}

MOMENTUM_BIN, MOMENTUM_DEMI_VIE = 30.0, 90.0
MOMENTUM_POIDS_ETAT = 0.80
MOMENTUM_POIDS_TRANSIT = 1.50
MOMENTUM_AMORTI_ESSAI = 0.30
MOMENTUM_SEUIL_TF, MOMENTUM_DUREE_TF = 0.80, 120.0
MOMENTUM_FENETRE_CONV = 90.0
MOMENTUM_ECHELLE = 3.50
MOMENTUM_TROU_MI_TEMPS = 240.0  # mi-temps = silence du fichier d'au moins 4 min


def _momentum_periodes(inst):
    """Détecte les 2 mi-temps : la mi-temps est le plus long SILENCE du fichier (aucune
    instance en cours) d'au moins 4 min. On suit la fin la plus tardive déjà vue, pour
    qu'une longue instance (possession, Ball in play) qui chevauche ne cache pas le trou."""
    d1, f2 = inst[0]["s"], max(x["e"] for x in inst)
    # Les codes de chronométrage (« Time off », « Temps de récupération »...) ou toute
    # instance de plus de 4 min ne sont pas des actions : ils peuvent couvrir la pause.
    actions = [x for x in inst
               if x["e"] - x["s"] < MOMENTUM_TROU_MI_TEMPS
               and not ({"TIME", "TEMPS", "RECUPERATION"} & set(x.get("n", ())))]
    actions = actions or inst
    trous, fin_max = [], actions[0]["e"]
    for b in actions[1:]:
        if b["s"] - fin_max >= MOMENTUM_TROU_MI_TEMPS:
            trous.append((b["s"] - fin_max, fin_max, b["s"]))
        fin_max = max(fin_max, b["e"])
    if not trous:
        return d1, f2, f2, f2
    _, f1, d2 = max(trous)
    return d1, f1, d2, f2


MOMENTUM_POSITION_DEFAUT = 50.0  # ballon au centre : avant toute zone et après chaque marque


def compute_expected_points(instances, equipe=MOMENTUM_EQUIPE):
    """Points espérés (expected points) du match, méthode de Téo :
    1. une séquence = un code « BIP » / « Ball in play » (une occasion) ;
    2. elle appartient à l'équipe qui tient le ballon à son début (code POSSESSION qui
       couvre cet instant), sinon à celle qui a eu le ballon le plus longtemps pendant
       la séquence ;
    3. elle vaut EP(m) = 4,2 × e^(−m/28) − 0,2, m = distance à la ligne adverse de
       l'équipe qui attaque, lue sur la DERNIÈRE zone taguée avant le début de la
       séquence (Gold 11 m, Rumble 36, Cop 64, Rouge 89 ; zone adverse vue depuis leur
       sens d'attaque). Position remise au centre (50 m) après chaque marque, et 50 m
       tant qu'aucune zone n'est taguée.
    On additionne sur tout le match. None si aucune séquence Ball in play."""
    adv_token = _detect_adverse_token(instances)
    E = _normalize_tag(equipe)
    A = {"ADV", "ADVERSE"} | ({adv_token} if adv_token else set())
    seqs, poss, obs = [], [], []
    for i in instances:
        n = tuple(_normalize_tag(i.get("code_raw")).split())
        s, e = i.get("start") or 0, i.get("end") or i.get("start") or 0
        raw = i.get("code_raw") or ""
        if _is_bip_code(raw):
            seqs.append((s, e))
            continue
        # Possession : convention 2026 ('UBB POSSESSION' / '<ADV> POSSESSION') ou ancien
        # gabarit ('01 - Possession' / '02 - Possesion').
        cote = 0
        if len(n) == 2 and n[1] == "POSSESSION":
            cote = 1 if n[0] == E else (-1 if n[0] in A else 0)
        else:
            cote = next((v for p_, v in MOMENTUM_CODE_POSSESSION.items() if raw.startswith(p_)), 0)
        if cote:
            poss.append((s, e, cote))
            continue
        # Zones : position exprimée en mètres de la ligne adverse, vue de NOTRE sens
        # d'attaque (11 = dans leurs 22, 89 = dans nos 22).
        pos = None
        for z, m in MOMENTUM_ZONES.items():
            if raw in (f"Possession {z}", f"{equipe} Ruck {z}", f"Défense {z}"):
                pos = m
                break
        if pos is None:
            if len(n) == 1 and n[0] in MOMENTUM_NC_ZONES:
                pos = MOMENTUM_NC_ZONES[n[0]]
            elif len(n) == 3 and n[0] == E and n[1] == "RUCK" and n[2] in MOMENTUM_NC_ZONES:
                pos = MOMENTUM_NC_ZONES[n[2]]
            elif len(n) == 2 and n[0] in MOMENTUM_NC_ZONES and n[1] == "A":
                pos = 100.0 - MOMENTUM_NC_ZONES[n[0]]
            elif len(n) == 2 and n[0] in A and n[1] in MOMENTUM_NC_ZONES:
                pos = 100.0 - MOMENTUM_NC_ZONES[n[1]]
        if pos is not None:
            obs.append((s, pos))
    if not seqs:
        return None
    # Remise au centre après chaque marque réussie.
    for ev in _scoring_events(instances, adv_token):
        if ev["points"] > 0 and ev["kind"] != "conversions":
            obs.append((ev["start"] + 0.01, MOMENTUM_POSITION_DEFAUT))
    obs.sort()
    seqs.sort()

    def _position(t):
        cur = MOMENTUM_POSITION_DEFAUT
        for ts, p in obs:
            if ts > t:
                break
            cur = p
        return cur

    def _cote(s, e):
        for ps, pe, c in poss:
            if ps <= s < pe:
                return c
        tenu = {1: 0.0, -1: 0.0}
        for ps, pe, c in poss:
            tenu[c] += max(0.0, min(pe, e) - max(ps, s))
        if tenu[1] == tenu[-1]:
            return 0
        return 1 if tenu[1] > tenu[-1] else -1

    detail, total, nb, sans = [], {"own": 0.0, "adverse": 0.0}, {"own": 0, "adverse": 0}, 0
    for s, e in seqs:
        c = _cote(s, e)
        if not c:
            sans += 1
            continue
        side = "own" if c > 0 else "adverse"
        m = _position(s)
        m_att = m if c > 0 else 100.0 - m
        xp = _momentum_ep(m_att)
        total[side] += xp
        nb[side] += 1
        detail.append({"start": s, "side": side, "metres": m_att, "xp": xp})
    return {"own": round(total["own"], 1), "adverse": round(total["adverse"], 1),
            "sequences_own": nb["own"], "sequences_adverse": nb["adverse"],
            "sequences_sans_equipe": sans, "detail": detail}


def compute_momentum(instances, equipe=MOMENTUM_EQUIPE, libelle=""):
    """Calcule le momentum minute par minute d'un match : renvoie un dict avec le
    signal lissé (r["sig"]), les temps forts détectés (r["tf"]), les essais marqués
    (r["marques"]), le score recalculé depuis les codes "Marque", et les indicateurs
    de synthèse (temps forts créés/subis, essais hors temps fort, possession...).

    `instances` : la liste brute d'un match tel que stockée par l'appli (mêmes champs
    que parse_sportscode_xml : start/end/code_raw/labels). Renvoie None si le match
    n'a pas assez d'événements horodatés pour construire une chronologie (import sans
    XML, ou moins de 2 instances)."""
    inst = sorted(
        (
            {"s": i["start"], "e": i["end"], "c": i.get("code_raw") or "",
             "n": tuple(_normalize_tag(i.get("code_raw")).split()),
             "L": [(l.get("group"), l.get("text")) for l in i.get("labels") or []]}
            for i in instances
        ),
        key=lambda x: x["s"],
    )
    if len(inst) < 2:
        return None
    _k = lambda s: s.replace("{E}", equipe)
    codes_pdb = {_k(a): v for a, v in MOMENTUM_CODES_PDB_TPL.items()}
    codes_penalite = {_k(a): v for a, v in MOMENTUM_CODES_PENALITE_TPL.items()}
    # Le mot "ADV" du gabarit est un repli générique : si l'adversaire est tagué avec son
    # propre nom (ex. "USC PDB" plutôt que "ADV PDB"), on ajoute aussi ces variantes sans
    # retirer "ADV" (compatibilité avec d'anciens matchs qui l'utiliseraient tel quel).
    adv_token = _detect_adverse_token(instances)
    if adv_token:
        codes_pdb.update({k.replace("ADV", adv_token): v for k, v in MOMENTUM_CODES_PDB_TPL.items() if "ADV" in k})
        codes_penalite.update({k.replace("ADV", adv_token): v for k, v in MOMENTUM_CODES_PENALITE_TPL.items() if "ADV" in k})

    # Convention 2026 ('<EQUIPE> <Catégorie>', zones GOLD/RUMBLE/COP/ROUGE) : côté de
    # chaque code lu sur ses tokens normalisés. +1 = nous, -1 = l'adversaire (son vrai
    # nom, ex. 'USC', ou 'ADV'/'ADVERSE'), 0 = ni l'un ni l'autre.
    E = _normalize_tag(equipe)
    A = {"ADV", "ADVERSE"} | ({adv_token} if adv_token else set())

    def _nc_side(n, *suffixes):
        if len(n) != 2 or n[1] not in suffixes:
            return 0
        return 1 if n[0] == E else (-1 if n[0] in A else 0)

    d1, f1, d2, f2 = _momentum_periodes(inst)
    duree1 = f1 - d1
    if duree1 <= 0:
        return None
    # La mi-temps est retirée de l'axe et la 2e période redémarre sur une frontière de
    # tranche de 30 s (le graphique passe directement de la 41e à la 42e minute).
    bin_mt = int(math.ceil(duree1 / MOMENTUM_BIN)) if f1 < f2 else int(duree1 / MOMENTUM_BIN) + 1
    debut2 = bin_mt * MOMENTUM_BIN
    tj = lambda t: t - d1 if t <= f1 else debut2 + (t - d2)
    pause = lambda t: f1 < t < d2
    N = int(tj(f2) / MOMENTUM_BIN) + 1

    # ---- 5. points : score et marqueurs (codes "Marque" + label "Type de marque")
    marques, score, sans_type = [], {equipe: 0, "ADV": 0}, 0
    for x in inst:
        if MOMENTUM_CODE_MARQUE not in x["c"] or pause(x["s"]):
            continue
        eq = equipe if equipe in x["c"] else "ADV"
        types = [t for g, t in x["L"] if g == "Type de marque" and t in MOMENTUM_VALEUR_POINTS]
        if not types:
            types = ["Essai"]; sans_type += 1
        for t in types:
            score[eq] += MOMENTUM_VALEUR_POINTS[t]
            if t == "Transformation":
                continue
            tt = tj(x["s"])
            if not any(m["equipe"] == eq and tt - m["t"] < 60 for m in marques):
                marques.append({"t": tt, "equipe": eq, "type": t})
    # Convention 2026 : 'UBB Essai' / 'USC Pénalité' / 'UBB Transfo' / '... Drop'. Les
    # points viennent du label "Points" (0 = coup de pied manqué), sinon de la valeur
    # par défaut — même règle que compute_new_convention_score.
    for x in inst:
        n = x["n"]
        if len(n) != 2 or n[1] not in MOMENTUM_NC_MARQUES or pause(x["s"]):
            continue
        cote = 1 if n[0] == E else (-1 if n[0] in A else 0)
        if not cote:
            continue
        eq = equipe if cote > 0 else "ADV"
        t = MOMENTUM_NC_MARQUES[n[1]]
        pts = MOMENTUM_VALEUR_POINTS[t]
        if t != "Essai":
            for g, txt in x["L"]:
                if _normalize_tag(g) == "POINTS":
                    try:
                        pts = int((txt or "").strip())
                    except ValueError:
                        pass
                    break
        score[eq] += pts
        if t == "Transformation":
            continue
        tt = tj(x["s"])
        if not any(m["equipe"] == eq and tt - m["t"] < 60 for m in marques):
            marques.append({"t": tt, "equipe": eq, "type": t, "manque": pts == 0})
    # Codage « <équipe> Points » avec le label Points en toutes lettres (voir _scoring_events) :
    # transformations, pénalités et drops marqués. Les essais restent lus sur les codes « Essai ».
    for x in inst:
        n = x["n"]
        if len(n) < 2 or n[-1] != "POINTS" or pause(x["s"]):
            continue
        cote = 1 if " ".join(n[:-1]) in OWN_TEAM_ALIASES else (-1 if n[0] in A else 0)
        if not cote:
            continue
        eq = equipe if cote > 0 else "ADV"
        for g, txt in x["L"]:
            if _normalize_tag(g) != "POINTS":
                continue
            t = {"conversions": "Transformation", "penalties": "Pénalité",
                 "drops": "Drop"}.get(POINTS_EN_LETTRES.get(_normalize_tag(txt)))
            if not t:
                continue
            score[eq] += MOMENTUM_VALEUR_POINTS[t]
            if t != "Transformation":
                tt = tj(x["s"])
                if not any(m["equipe"] == eq and tt - m["t"] < 60 for m in marques):
                    marques.append({"t": tt, "equipe": eq, "type": t, "manque": False})
    bins_marque = {int(m["t"] / MOMENTUM_BIN) for m in marques if not m.get("manque")}

    # ---- 1. occupation : état territorial maintenu (zones Gold/Rumble/Cop/Rouge)
    obs = []
    for x in inst:
        if pause(x["s"]):
            continue
        for z, m in MOMENTUM_ZONES.items():
            if x["c"] in (f"Possession {z}", f"{equipe} Ruck {z}"):
                obs.append((tj(x["s"]), _momentum_ep(m))); break
            if x["c"] == f"Défense {z}":
                obs.append((tj(x["s"]), -_momentum_ep(100.0 - m))); break
        else:
            # Convention 2026 : zone nue ('GOLD') = ballon chez nous dans cette zone de
            # notre sens d'attaque ; zone préfixée par l'adversaire ('USC GOLD') ou
            # suffixée 'A' ('GOLD A') = ballon chez eux, dans la même zone de LEUR sens
            # d'attaque (leur Gold = nos 22m) ; 'UBB Ruck Rumble' = ruck à nous.
            n = x["n"]
            zone = cote = None
            if len(n) == 1 and n[0] in MOMENTUM_NC_ZONES:
                zone, cote = n[0], 1
            elif len(n) == 2 and n[0] in MOMENTUM_NC_ZONES and n[1] == "A":
                zone, cote = n[0], -1
            elif len(n) == 2 and n[0] in A and n[1] in MOMENTUM_NC_ZONES:
                zone, cote = n[1], -1
            elif len(n) == 3 and n[0] == E and n[1] == "RUCK" and n[2] in MOMENTUM_NC_ZONES:
                zone, cote = n[2], 1
            if zone:
                obs.append((tj(x["s"]), cote * _momentum_ep(MOMENTUM_NC_ZONES[zone])))
    # Remise à zéro du territoire après chaque marque (le renvoi remet le jeu au centre) :
    # une observation « 0 » à l'instant de la marque, que le prochain marqueur de zone
    # remplacera.
    for m in marques:
        if not m.get("manque"):
            obs.append((m["t"] + 0.01, 0.0))
    obs.sort()
    terr, cur, k = [], 0.0, 0
    for b in range(N):
        while k < len(obs) and obs[k][0] < (b + 1) * MOMENTUM_BIN:
            cur = obs[k][1]; k += 1
        terr.append(cur)

    # ---- 2. possession : secondes signées par tranche
    poss, sec = [0.0] * N, {equipe: 0.0, "ADV": 0.0}
    for x in inst:
        s = (next((v for p, v in MOMENTUM_CODE_POSSESSION.items() if x["c"].startswith(p)), 0)
             or _nc_side(x["n"], "POSSESSION"))
        if not s or pause(x["s"]):
            continue
        sec[equipe if s > 0 else "ADV"] += x["e"] - x["s"]
        t = x["s"]
        while t < x["e"]:
            b = min(max(int(tj(t) / MOMENTUM_BIN), 0), N - 1)
            pas = MOMENTUM_BIN - (tj(t) % MOMENTUM_BIN)
            if pas < 1e-6:
                pas = MOMENTUM_BIN
            nxt = min(x["e"], t + pas)
            if nxt <= t:
                break
            poss[b] += s * (nxt - t); t = nxt

    # ---- 3 et 4 : pertes de balle et pénalités concédées, en points
    ev = [0.0] * N
    cpt = {"pdb_pour": 0, "pdb_contre": 0, "pen_pour": 0, "pen_contre": 0, "cartons": 0}
    for x in inst:
        if pause(x["s"]):
            continue
        b = min(int(tj(x["s"]) / MOMENTUM_BIN), N - 1)
        # Pertes de balle : "UBB PDB" = ballon perdu par nous (+1, pèse contre nous),
        # "<Adversaire> PDB" = perdu par eux. Pénalités concédées : ancien gabarit
        # "... Penalités concedées", ou "UBB DISCIPLINES" / "<Adversaire> Disciplines".
        s = codes_pdb.get(x["c"]) or _nc_side(x["n"], "PDB")
        if s:
            ev[b] += MOMENTUM_POIDS_PDB * s
            cpt["pdb_pour" if s > 0 else "pdb_contre"] += 1
        s = codes_penalite.get(x["c"]) or _nc_side(x["n"], "DISCIPLINES", "DISCIPLINE")
        if s:
            ev[b] += MOMENTUM_POIDS_PENALITE * s
            cpt["pen_pour" if s > 0 else "pen_contre"] += 1
            # Carton (label « Carton : Jaune / Rouge », ou libellé « Carton jaune ») posé
            # sur la pénalité : jaune = −3 tout de suite puis −3 étalés sur 10 min
            # d'infériorité ; rouge = −6. Signé comme la pénalité.
            textes = {_normalize_tag(t) for _g, t in x["L"]}
            if any("ROUGE" in t for t in textes):
                ev[b] += MOMENTUM_POIDS_ROUGE * s
                cpt["cartons"] += 1
            elif any("JAUNE" in t for t in textes):
                ev[b] += MOMENTUM_POIDS_JAUNE * s
                nb = int(MOMENTUM_DUREE_JAUNE / MOMENTUM_BIN)
                for j in range(1, nb + 1):
                    if b + j < N and (b < bin_mt) == (b + j < bin_mt):
                        ev[b + j] += MOMENTUM_POIDS_JAUNE_INFERIORITE * s / nb
                cpt["cartons"] += 1

    # ---- signal, en points espérés absolus, puis lissage (demi-vie 90s)
    dt = [0.0] + [terr[b] - terr[b - 1] for b in range(1, N)]
    if bin_mt < N:
        dt[bin_mt] = 0.0
    # Pas de transition sur le renvoi après une marque : sinon encaisser un essai (le
    # territoire repasse à 0 depuis nos 22m) ferait remonter la courbe de celui qui
    # vient de l'encaisser.
    for mb in bins_marque:
        for b in (mb, mb + 1):
            if b < N:
                dt[b] = 0.0
    brut = [ev[b] + MOMENTUM_POIDS_ETAT * terr[b] + MOMENTUM_POIDS_TRANSIT * dt[b]
            + MOMENTUM_POIDS_POSSESSION * (poss[b] / MOMENTUM_BIN) for b in range(N)]
    alpha = 1 - 0.5 ** (MOMENTUM_BIN / MOMENTUM_DEMI_VIE)
    sig, acc = [], 0.0
    for b, v in enumerate(brut):
        if b == bin_mt:
            acc = 0.0
        if b - 1 in bins_marque:
            acc *= MOMENTUM_AMORTI_ESSAI
        acc = alpha * v + (1 - alpha) * acc
        sig.append(acc)

    # ---- temps forts, conversion, et essais tombés en dehors de tout temps fort
    tf, i = [], 0
    while i < N:
        s = 1 if sig[i] > MOMENTUM_SEUIL_TF else (-1 if sig[i] < -MOMENTUM_SEUIL_TF else 0)
        if s == 0:
            i += 1; continue
        j = i
        while j < N and (sig[j] > MOMENTUM_SEUIL_TF if s > 0 else sig[j] < -MOMENTUM_SEUIL_TF):
            j += 1
        if (j - i) * MOMENTUM_BIN >= MOMENTUM_DUREE_TF:
            eq = equipe if s > 0 else "ADV"
            tf.append({"debut": i * MOMENTUM_BIN, "fin": j * MOMENTUM_BIN, "equipe": eq,
                       "pic": max(sig[i:j], key=abs), "periode": 1 if i < bin_mt else 2,
                       "converti": any(m["equipe"] == eq and i * MOMENTUM_BIN <= m["t"] <= j * MOMENTUM_BIN + MOMENTUM_FENETRE_CONV
                                       for m in marques)})
        i = j
    couvert = {round(m["t"], 1) for t in tf for m in marques
               if m["equipe"] == t["equipe"] and t["debut"] <= m["t"] <= t["fin"] + MOMENTUM_FENETRE_CONV}

    def _compte(eq):
        e = [t for t in tf if t["equipe"] == eq]
        c = sum(t["converti"] for t in e)
        return len(e), c, (100.0 * c / len(e) if e else 0.0)

    n_c, k_c, p_c = _compte(equipe)
    n_s, k_s, p_s = _compte("ADV")
    moy = lambda v, a, b: (sum(v[a:b]) / (b - a)) if b > a else 0.0
    tot_sec = sec[equipe] + sec["ADV"]

    r = {
        "libelle": libelle, "equipe": equipe, "N": N, "bin_mt": bin_mt, "bin": MOMENTUM_BIN,
        "echelle": MOMENTUM_ECHELLE, "duree_mt1": duree1 / 60.0,
        "sig": sig, "terr": terr, "marques": marques, "tf": tf,
        "score_pour": score[equipe], "score_contre": score["ADV"],
        "marques_sans_type": sans_type,
        "essais_pour": sum(1 for m in marques if m["equipe"] == equipe),
        "essais_contre": sum(1 for m in marques if m["equipe"] == "ADV"),
        # Essais seulement (pas les pénalités ni les drops), hors de tout temps fort.
        "essais_pour_hors_tf": sum(1 for m in marques if m["equipe"] == equipe and m.get("type") == "Essai"
                                   and round(m["t"], 1) not in couvert),
        "essais_contre_hors_tf": sum(1 for m in marques if m["equipe"] == "ADV" and m.get("type") == "Essai"
                                     and round(m["t"], 1) not in couvert),
        "tf_crees": n_c, "tf_convertis": k_c, "taux_cree": p_c,
        "tf_subis": n_s, "tf_encaisses": k_s, "taux_subi": p_s,
        "possession": 100.0 * sec[equipe] / tot_sec if tot_sec else 0.0,
        "momentum_mt1": moy(sig, 0, bin_mt), "momentum_mt2": moy(sig, bin_mt, N),
        "ecart_mt": moy(sig, bin_mt, N) - moy(sig, 0, bin_mt),
        **cpt,
    }
    # Points espérés (une séquence Ball in play = une occasion, voir compute_expected_points).
    r["xp"] = compute_expected_points(instances, equipe)
    r["alerts"] = _momentum_controls(inst, r, equipe)
    return r


def _momentum_controls(inst, r, equipe):
    """Conformité du tagging, famille par famille — une dérive de codage se lit
    exactement comme une dérive de performance, donc on la signale plutôt que de
    laisser un indicateur silencieusement faux ou vide."""
    al = []
    vues = {z for z in MOMENTUM_ZONES for x in inst
            if x["c"] in (f"Possession {z}", f"Défense {z}", f"{equipe} Ruck {z}")
            or z.upper() in x.get("n", ())}
    if set(MOMENTUM_ZONES) - vues:
        al.append("occupation : zones jamais taguées avec ce modèle — vérifie que ce match "
                  "utilise bien le gabarit de tagging du suivi momentum")
    if r["possession"] and (r["possession"] < 25 or r["possession"] > 75):
        al.append(f"possession : {r['possession']:.0f} % — invraisemblable, codes de durée incomplets ?")
    if r["pdb_pour"] + r["pdb_contre"] < 8:
        al.append(f"pertes de balle : {r['pdb_pour']+r['pdb_contre']} au total, saisie partielle")
    if r["pen_pour"] + r["pen_contre"] < 8:
        al.append(f"pénalités : {r['pen_pour']+r['pen_contre']} au total, saisie partielle")
    if r["score_pour"] + r["score_contre"] == 0:
        al.append("points : aucune marque taguée (codes \"Marque\" ou \"UBB Essai\"/\"Transfo\"/\"Pénalité\") "
                  "— le score momentum reste à 0-0")
    if r["marques_sans_type"]:
        al.append(f"points : {r['marques_sans_type']} marque(s) sans type — comptées comme essais, "
                  f"vérifie le score {r['score_pour']}-{r['score_contre']}")
    if r["duree_mt1"] < 30 or r["duree_mt1"] > 55:
        al.append(f"périodes : 1re mi-temps de {r['duree_mt1']:.0f} min, mi-temps mal détectée ?")
    return al


def render_momentum_svg(r):
    """SVG de la courbe momentum (barres vertes/rouges par tranche de 30s, temps forts
    encadrés au-dessus/en-dessous, essais marqués "E"), pensé pour être intégré dans une
    page HTML : contrairement au script d'origine, le titre et la ligne de stats ne sont
    PAS dessinés dans le SVG (le gabarit les affiche en HTML autour), donc le cadrage
    (viewBox) est simplement recentré sur la zone du graphique."""
    n = r["N"]
    BIN = r["bin"]
    ECHELLE = r["echelle"]
    EQUIPE = r["equipe"]
    # Couleurs du rapport vidéo : bordeaux UBB au-dessus, gris adversaire en dessous
    # (noms de variables conservés : VERT = nous, ROUGE = eux).
    VERT, ROUGE, TRAIT = "#6b1a33", "#8a939b", "#d3dacf"
    X0, P = 62.0, max(3.0, min(9.0, 1080.0 / n))
    BW, W = P * 0.78, 62 + n * P + 50
    AT, AB, MH = 250.0, 272.0, 140.0
    bx = lambda i: X0 + i * P
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 40 {W:.0f} 520" '
         f'style="width:100%;height:auto;display:block" preserveAspectRatio="xMidYMid meet" '
         f'role="img" aria-label="Courbe de momentum">',
         '<g transform="translate(0,40)">',
         f'<rect x="{X0-4:.0f}" y="{AT}" width="{n*P+8:.0f}" height="{AB-AT}" fill="#e5eae3" stroke="{TRAIT}"/>']
    for i, v in enumerate(r["sig"]):
        h = min(abs(v) / ECHELLE, 1.0) * MH
        if h < 0.6:
            continue
        o.append(f'<rect x="{bx(i):.1f}" y="{(AT-h) if v>=0 else AB:.1f}" width="{BW:.1f}" '
                 f'height="{h:.1f}" fill="{VERT if v>=0 else ROUGE}"/>')
    for t in r["tf"]:
        y = AT - MH - 14 if t["equipe"] == EQUIPE else AB + MH + 6
        o.append(f'<rect x="{bx(t["debut"]/BIN):.1f}" y="{y:.1f}" '
                 f'width="{(t["fin"]-t["debut"])/BIN*P:.1f}" height="8" '
                 f'fill="{VERT if t["equipe"]==EQUIPE else ROUGE}" '
                 f'opacity="{0.95 if t["converti"] else 0.28}"/>')
    o.append(f'<line x1="{bx(r["bin_mt"])-P/2:.1f}" y1="92" x2="{bx(r["bin_mt"])-P/2:.1f}" '
             f'y2="430" stroke="#6b766a" stroke-dasharray="4 4"/>')
    for m in r["marques"]:
        x = bx(m["t"] / BIN) + BW / 2
        haut = m["equipe"] == EQUIPE
        c, cy = (VERT, 116) if haut else (ROUGE, 406)
        o.append(f'<line x1="{x:.1f}" y1="{AT if haut else AB}" x2="{x:.1f}" '
                 f'y2="{cy+10 if haut else cy-10}" stroke="{c}" stroke-width="1.5"/>'
                 f'<circle cx="{x:.1f}" cy="{cy}" r="9" fill="{c}"/>'
                 f'<text x="{x:.1f}" y="{cy+4}" text-anchor="middle" fill="#fff" '
                 f'font-family="monospace" font-size="9" font-weight="700">'
                 f'{MOMENTUM_LETTRE_MARQUE.get(m.get("type"), "E")}</text>')
    for mn in range(0, int(n * BIN / 60) + 1, 10):
        o.append(f'<text x="{bx(mn*60/BIN)+BW/2:.1f}" y="{AT+15:.0f}" text-anchor="middle" '
                 f'fill="#3b453a" font-family="monospace" font-size="10" font-weight="700">{mn}</text>')
    xp = r.get("xp") or {}
    fr = lambda v: f"{v:.1f}".replace(".", ",")
    xp_pour = (f' · {fr(xp["own"])} PTS ESPÉRÉS ({xp["sequences_own"]} séquences)'
               if xp.get("sequences_own") is not None else "")
    xp_contre = (f' · {fr(xp["adverse"])} PTS ESPÉRÉS ({xp["sequences_adverse"]} séquences)'
                 if xp.get("sequences_adverse") is not None else "")
    o.append(f'<text x="{X0}" y="{AT-MH-26:.0f}" fill="{VERT}" font-family="monospace" font-size="11" '
             f'font-weight="700">{EQUIPE} · {r["score_pour"]} PTS{xp_pour}</text>'
             f'<text x="{X0}" y="{AB+MH+34:.0f}" fill="{ROUGE}" font-family="monospace" font-size="11" '
             f'font-weight="700">ADVERSAIRE · {r["score_contre"]} PTS{xp_contre}</text></g></svg>')
    return "".join(o)


def compute_match_baseline(matches_with_instances, exclude_id=None):
    """Moyennes 'saison' (tous les autres matchs, hors celui affiché) pour comparer les
    stats d'un match à ce que l'équipe fait habituellement — sert à voir d'un coup d'œil
    si un match est bon ou mauvais par rapport à la norme. Renvoie None s'il n'y a pas
    d'autre match avec des données pour calculer une moyenne."""
    others = [m for m in matches_with_instances if m["id"] != exclude_id and m["instances"]]
    if not others:
        return None
    nb = len(others)
    instances = combiner_instances(others)

    score = compute_score(instances)
    dash = compute_overview_dashboard(instances, score)
    stats, _ = aggregate_match_stats(instances)

    poss = stats.get("Possession", {})
    poss_own = poss.get("own", {}).get("duration", 0)
    poss_adv = poss.get("adverse", {}).get("duration", 0)
    poss_total = poss_own + poss_adv

    plaquage = stats.get("Plaquage", {}).get("own", {})
    ruck = stats.get("Ruck", {})
    discipline = stats.get("Disciplines", {})
    lineout = dash.get("lineout") or {}
    scrum = dash.get("scrum") or {}

    return {
        # Même calcul que la page Zone Gold (règle « 22 »), match par match.
        "points_per_entry": gold_points_par_entree_matchs([m["instances"] for m in others], "own"),
        "discipline_own": round(discipline.get("own", {}).get("count", 0) / nb, 1),
        "lost_balls_own": round(dash.get("lost_balls_own", 0) / nb, 1),
        "possession_pct": round(poss_own / poss_total * 100, 1) if poss_total else None,
        "plaquage_success_rate": plaquage.get("success_rate"),
        "ruck_own": round(ruck.get("own", {}).get("count", 0) / nb, 1),
        "lineout_success_rate": (lineout.get("own") or {}).get("success_rate"),
        "scrum_won_pct": (scrum.get("own") or {}).get("won_pct"),
    }

    
    


KICK_RESULT_LABELS = {"REUSSI", "REUSSIE", "RATE", "RATEE", "MANQUE", "MANQUEE", "LOUPE", "LOUPEE",
                      "NON REUSSI", "NON REUSSIE", "ECHEC", "ECHOUE"}
KICK_MATCH_WINDOW = 20  # s vidéo entre l'instance du botteur et la ligne d'équipe


def _match_own_kick_event(inst, kind, events, used):
    """Ligne d'équipe « UBB Pénalité / Drop » qui coïncide dans le temps avec l'instance
    d'un joueur (la plus proche, pas déjà attribuée), ou None."""
    start = inst.get("start") or 0
    end = inst.get("end") or start
    best, best_gap = None, None
    for idx, e in enumerate(events):
        if e["kind"] != kind or idx in used:
            continue
        gap = max(e["start"] - end, start - e["end"], 0)
        if gap <= KICK_MATCH_WINDOW and (best is None or gap < best_gap):
            best, best_gap = idx, gap
    if best is None:
        return None
    used.add(best)
    return events[best]


@memo_contenu
def _conquete_auto(instances):
    """Réussite des touches et des mêlées UBB rattachée aux joueurs qui y participent, par
    simple chronologie : la ligne d'équipe « UBB Touches » / « UBB Mêlées » porte le résultat
    (groupe Conquête : Gagné / Perdu) et les joueurs dont l'action (Lancé, Sauteur, Lifteur,
    Mêlées) démarre pendant elle, ou quelques secondes avant, y sont associés. Chaque action
    de joueur n'est rattachée qu'à la ligne d'équipe la plus proche dans le temps. Les
    résultats sont ceux de l'équipe : un lifteur « gagne » la touche avec ses coéquipiers."""
    out = defaultdict(lambda: defaultdict(int))
    roles = {"LANCE": "lanceur", "SAUTEUR": "sauteur", "LIFTEUR": "lifteur", "MELEES": "melee"}
    teams = []
    for i in instances:
        toks = _normalize_tag(i["code_raw"]).split()
        if toks[:1] != ["UBB"] or i["kind"] != "player":
            continue
        res = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "CONQUETE"}
        kind = "touche" if "TOUCHES" in toks[1:2] else ("melee" if "MELEES" in toks[1:2] else None)
        if kind and res & {"GAGNE", "PERDU"}:
            teams.append((kind, i["start"], i["end"], "gagne" if "GAGNE" in res else "perdu"))
    if not teams:
        return out
    for i in instances:
        if i["kind"] != "player" or _normalize_tag(i["code_raw"]).split()[:1] == ["UBB"]:
            continue
        for lab in i["labels"]:
            if _normalize_tag(lab["group"]) != "JOUEURS OFF":
                continue
            role = roles.get(_normalize_tag(lab["text"]))
            if not role:
                continue
            kind = "melee" if role == "melee" else "touche"
            best, gap = None, None
            for t in teams:
                if t[0] != kind or not (t[1] - 4 <= i["start"] <= t[2]):
                    continue
                d = abs(i["start"] - t[1])
                if gap is None or d < gap:
                    best, gap = t, d
            if best:
                out[i["code_raw"]][f"{role}_{best[3]}_auto"] += 1
    return out


@memo_contenu
def compute_player_ruck_table(instances):
    """Conquête, jeu au pied et marque par joueur (convention 2026) : mêlées/touche
    (LIFTEUR/SAUTEUR/LANCE), jeu au pied (JAP/COUP D'ENVOI/RECEPTION CE, qualifiés +/=/-
    par le groupe 'RCE'), duels aériens (groupe 'AERIENS', +/=), essais et
    transformations (réussies vs tentées : seules les instances 'TRANSFORMATIONS'
    portant en plus le label 'SPECIFIQUES'='REUSSI' sont des transformations réussies),
    et les points réels marqués par le joueur (5 × essais + 2 × transfos réussies
    + 3 × pénalités réussies + 3 × drops réussis)."""
    rows = {}
    kicks_own = [e for e in _scoring_events(instances, _detect_adverse_token(instances))
                 if e["side"] == "own" and e["kind"] in ("penalties", "drops")]
    kicks_used = set()
    auto = _conquete_auto(instances)
    for name in _new_convention_player_names(instances):
        rows[name] = {"melee_conquete": 0, "lifteur": 0, "sauteur": 0, "lanceur": 0,
                      "melee_off_gagnee": 0, "melee_off_perdue": 0,
                      "melee_def_gagnee": 0, "melee_def_perdue": 0,
                      "melee_off_penalisee": 0, "melee_def_penalisee": 0,
                      "melee_off_obtenue": 0, "melee_def_obtenue": 0,
                      "faute_off": 0, "faute_def": 0, "faute_conquete": 0, "actions_codees": 0,
                      "lancer_gagne": 0, "lancer_perdu": 0,
                      "sauteur_plus": 0, "sauteur_moins": 0, "tqb": 0, "tqb_plus": 0, "tqb_moins": 0,
                      "lifteur_def": 0, "sauteur_def": 0, "sauteur_def_plus": 0, "sauteur_def_moins": 0,
                      "lanceur_gagne_auto": auto.get(name, {}).get("lanceur_gagne_auto", 0), "lanceur_perdu_auto": auto.get(name, {}).get("lanceur_perdu_auto", 0), "sauteur_gagne_auto": auto.get(name, {}).get("sauteur_gagne_auto", 0), "sauteur_perdu_auto": auto.get(name, {}).get("sauteur_perdu_auto", 0), "lifteur_gagne_auto": auto.get(name, {}).get("lifteur_gagne_auto", 0), "lifteur_perdu_auto": auto.get(name, {}).get("lifteur_perdu_auto", 0), "melee_gagne_auto": auto.get(name, {}).get("melee_gagne_auto", 0), "melee_perdu_auto": auto.get(name, {}).get("melee_perdu_auto", 0), 
                      "jap": 0, "coup_envoi": 0, "recep_ce": 0,
                      "rce_plus": 0, "rce_neutre": 0, "rce_minus": 0,
                      "duels_aer_plus": 0, "duels_aer_neutre": 0, "duels_aer_moins": 0,
                      "jap_plus": 0, "jap_neutre": 0, "jap_moins": 0,
                      "pt": 0, "pt_plus": 0, "pt_neutre": 0, "pt_moins": 0,
                      "essai": 0, "transfo_reussies": 0, "transfo_tentees": 0,
                      "penalite_reussies": 0, "penalite_tentees": 0,
                      "drop_reussis": 0, "drop_tentes": 0, "chasses": 0,
                      # Grille 2026-27 : qualité du coup d'envoi (à part de la réception) et duels aériens
                      # offensifs + / = / - (duel, rebond, corbeille).
                      "ce_plus": 0, "ce_neutre": 0, "ce_moins": 0,
                      "aer_off_plus": 0, "aer_off_neutre": 0, "aer_off_moins": 0}

    # Chasses (kick chase, restart chase) : le nom du chasseur est un label du groupe « Chasse(s) » sur le
    # code d'équipe ; écritures rapprochées des codes joueurs (« HERRAUD » = « HERAUD », « FANTCHO TAMBO »…).
    _noms = list(rows)
    _cache_noms = {}
    for i in instances:
        for l in i.get("labels") or []:
            if _normalize_tag(l.get("group")) not in ("CHASSE", "CHASSES"):
                continue
            txt = (l.get("text") or "").strip()
            if txt not in _cache_noms:
                cle = _name_key(txt)
                exact = next((n for n in _noms if _name_key(n) == cle), None)
                if exact is None:
                    inverse = " ".join(reversed(cle.split()))
                    exact = next((n for n in _noms if _name_key(n) == inverse), None)
                _cache_noms[txt] = exact or _best_match(txt, _noms, threshold=0.8)
            nom = _cache_noms[txt]
            if nom:
                rows[nom]["chasses"] += 1
    # Nombre de chasses codées dans tout le match : 0 = chasses pas codées (le critère n'est alors pas noté).
    _chasses_match = sum(r["chasses"] for r in rows.values())
    for r in rows.values():
        r["chasses_match"] = _chasses_match

    couvert = False  # fautes : la Discipline collective du match fait foi (voir compute_player_attack_table)
    for i in instances:
        if "_disc_ind" in i:
            d_ind = i["_disc_ind"]
            couvert = d_ind is not None
            for nom, s in (d_ind or {}).items():
                if nom in rows:
                    rows[nom]["faute_off"] += s.get("off", 0)
                    rows[nom]["faute_def"] += s.get("def", 0)
                    rows[nom]["faute_conquete"] += s.get("autre", 0)
        code = i["code_raw"]
        if code not in rows:
            continue
        row = rows[code]
        off_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "JOUEURS OFF"}
        # Activité : instances du joueur portant au moins un label d'action individuelle (même
        # définition que « Actions codées » du bilan joueur).
        if any(_normalize_tag(l["group"]) in ("JOUEURS OFF", "SNIPERS", "CHASSEUR", "COMBATTANT", "DISCIPLINES")
               for l in i["labels"]):
            row["actions_codees"] += 1
        melee_grp_txt = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "MELEE DEF"}
        if "MELEES" in off_vals or "MELEES OFF" in off_vals or "MELEES DEF" in melee_grp_txt:
            row["melee_conquete"] += 1
        if "LIFTEUR" in off_vals:
            row["lifteur"] += 1
        if "SAUTEUR" in off_vals:
            row["sauteur"] += 1
        if "LANCE" in off_vals:
            row["lanceur"] += 1
        # Descripteurs de conquête (groupes dédiés sur l'instance du joueur) : « Mêlée Off » et
        # « Mêlée Def » (Gagné / Perdu), « Lancer » (Touche gagnée / Touche perdue).
        for l in i["labels"]:
            grp, txt = _normalize_tag(l["group"]), _normalize_tag(l["text"])
            # Grille de codage 2026-27 : rôles et résultats de touche saisis par le joueur.
            if grp == "TOUCHES OFF":
                if txt == "LANCE":
                    row["lanceur"] += 1
                elif txt == "PRISE EN TOUCHE":
                    row["sauteur"] += 1
                elif txt == "TQB":
                    row["tqb"] += 1
                continue
            if grp == "TOUCHES":
                if txt == "LIFTEUR OFF":
                    row["lifteur"] += 1
                continue
            if grp == "TOUCHES DEF":
                if txt == "LIFTEUR DEF":
                    row["lifteur_def"] += 1
                elif txt == "SAUTEUR DEF":
                    row["sauteur_def"] += 1
                continue
            qual = "plus" if txt in ("+", "GAGNE") else ("moins" if txt in ("-", "PERDU") else None)
            if qual and grp in ("TOUCHES OFF LANCE", "TOUCHES OFF SAUTEUR", "TOUCHES OFF TQB", "TOUCHES DEF SAUTEUR"):
                if grp == "TOUCHES OFF LANCE":
                    row["lancer_gagne" if qual == "plus" else "lancer_perdu"] += 1
                elif grp == "TOUCHES OFF SAUTEUR":
                    row["sauteur_" + qual] += 1
                elif grp == "TOUCHES OFF TQB":
                    row["tqb_" + qual] += 1
                else:
                    row["sauteur_def_" + qual] += 1
                continue
            if grp.startswith("MELEE") and "OFF" in grp:
                pref = "melee_off_"
            elif grp.startswith("MELEE") and "DEF" in grp:
                pref = "melee_def_"
            elif grp in ("LANCER", "LANCEUR", "LANCE"):
                pref = "lancer_"
            else:
                continue
            if txt == "GAGNE" and pref != "lancer_":
                row[pref + "obtenue"] += 1   # « Gagné » en mêlée = pénalité obtenue
            elif "GAGN" in txt or txt == "+":
                row[pref + ("gagne" if pref == "lancer_" else "gagnee")] += 1
            elif "PENALIS" in txt and pref != "lancer_":
                row[pref + "penalisee"] += 1
            elif "PERD" in txt or txt == "-":
                row[pref + ("perdu" if pref == "lancer_" else "perdue")] += 1
        disc_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "DISCIPLINES"}
        if not couvert:
            if "DISCIPLINES OFF" in disc_vals:
                row["faute_off"] += 1
            if "DISCIPLINES DEF" in disc_vals:
                row["faute_def"] += 1
            if "CONQUETE" in disc_vals:
                row["faute_conquete"] += 1
        jap_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "JAP"}
        if "PENALTOUCHE" in jap_vals or "PENALTOUCHE" in off_vals:
            # Pénaltouche : suivie à part du jeu au pied (qualité + / = / − ; « Raté » = touche non trouvée).
            pt_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "PENALTOUCHE"}
            row["pt"] += 1
            if "+" in pt_vals:
                row["pt_plus"] += 1
            elif "-" in pt_vals or pt_vals & NG_JAP_NEGATIFS:
                row["pt_moins"] += 1
            elif "=" in pt_vals:
                row["pt_neutre"] += 1
            jap_vals.discard("PENALTOUCHE")
        if "JAP" in off_vals or jap_vals:
            row["jap"] += 1
            if "+" in jap_vals:
                row["jap_plus"] += 1
            elif "-" in jap_vals:
                row["jap_moins"] += 1
            elif "=" in jap_vals:
                row["jap_neutre"] += 1
        if "ESSAIS" in off_vals:
            row["essai"] += 1
        specifiques = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "SPECIFIQUES"}
        if "TRANSFORMATIONS" in off_vals:
            row["transfo_tentees"] += 1
            if "REUSSI" in specifiques:
                row["transfo_reussies"] += 1
        # Coups de pied au but du joueur (pénalités et drops, réussis ET manqués). Le
        # résultat vient, dans l'ordre : de la ligne d'équipe « UBB Pénalité / Drop »
        # qui coïncide dans le temps (label Points à 0 = manqué, même source que le
        # score), puis du label Points du joueur, puis du label Spécifiques. Une
        # « Pénalité » sans aucun de ces indices est une pénalité concédée (discipline).
        kick_kinds = [k for k, toks in (("drops", {"DROP", "DROPS"}), ("penalties", PLAYER_ACTION_PENALTY))
                      if off_vals & toks]
        for kind in kick_kinds:
            ev = _match_own_kick_event(i, kind, kicks_own, kicks_used)
            pts = _points_label(i)
            if ev is not None:
                tente, reussi = True, ev["points"] > 0
            elif pts is not None:
                tente, reussi = True, pts > 0
            elif specifiques & KICK_RESULT_LABELS:
                tente, reussi = True, bool(specifiques & {"REUSSI", "REUSSIE"})
            elif kind == "drops":
                tente, reussi = True, bool(specifiques & {"REUSSI", "REUSSIE"})
            else:
                tente = reussi = False
            if tente:
                key = "drop" if kind == "drops" else "penalite"
                row[key + ("_tentes" if kind == "drops" else "_tentees")] += 1
                if reussi:
                    row[key + ("_reussis" if kind == "drops" else "_reussies")] += 1
        rce_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "RCE"}
        if "COUP D'ENVOI" in off_vals:
            row["coup_envoi"] += 1
            if "+" in rce_vals:
                row["rce_plus"] += 1
            elif "-" in rce_vals:
                row["rce_minus"] += 1
            elif rce_vals:
                row["rce_neutre"] += 1
        if "RECEPTION CE" in off_vals:
            row["recep_ce"] += 1
            if "+" in rce_vals:
                row["rce_plus"] += 1
            elif "-" in rce_vals:
                row["rce_minus"] += 1
            elif rce_vals:
                row["rce_neutre"] += 1
        ng = _ng_groupes(i)
        if "COUP D'ENVOI" in ng.get("COUP D'ENVOI", ()) and not rce_vals:
            # Qualité du coup d'envoi posée dans son propre groupe (les anciens fichiers la mettaient
            # dans « RCE », déjà comptée ci-dessus).
            qce = ng["COUP D'ENVOI"]
            if "+" in qce:
                row["ce_plus"] += 1
            elif "-" in qce:
                row["ce_moins"] += 1
            elif "=" in qce:
                row["ce_neutre"] += 1
        types_aer = set(ng.get("JEU AERIENS", ()))
        if types_aer & NG_AERIENS_OFF or "JEU AERIENS OFF" in ng:
            qa = set(ng.get("JEU AERIENS OFF", ())) | types_aer
            if "+" in qa:
                row["aer_off_plus"] += 1
            elif "-" in qa:
                row["aer_off_moins"] += 1
            elif "=" in qa:
                row["aer_off_neutre"] += 1
        aeriens_vals = {_normalize_tag(l["text"]) for l in i["labels"] if _normalize_tag(l["group"]) == "AERIENS"}
        if aeriens_vals:
            if "+" in aeriens_vals:
                row["duels_aer_plus"] += 1
            elif "=" in aeriens_vals:
                row["duels_aer_neutre"] += 1
            elif "-" in aeriens_vals:
                row["duels_aer_moins"] += 1

    result = []
    totals = defaultdict(int)
    for name, r in rows.items():
        if sum(r.values()) == 0:
            continue
        touche_total = r["lifteur"] + r["sauteur"] + r["lanceur"]
        rce_total = r["rce_plus"] + r["rce_neutre"] + r["rce_minus"]
        duels_aer_total = r["duels_aer_plus"] + r["duels_aer_neutre"] + r["duels_aer_moins"]
        points = r["essai"] * 5 + r["transfo_reussies"] * 2 + r["penalite_reussies"] * 3 + r["drop_reussis"] * 3
        row_out = {
            "name": name, **r,
            "touche_total": touche_total,
            "coup_envoi_recep_total": r["coup_envoi"] + r["recep_ce"],
            "rce_total": rce_total,
            "duels_aer_total": duels_aer_total,
            "points": points,
        }
        result.append(row_out)
        for k, v in r.items():
            totals[k] += v
        totals["points"] += points
    result.sort(key=lambda x: x["name"].casefold())
    return {"rows": result, "totals": dict(totals)}


def compute_player_bilan_table(instances, attack_table=None, defense_table=None, ruck_table=None):
    """Vue d'ensemble individuelle : bilan positif/neutre/négatif par joueur, méthodologie
    du rapport vidéo de référence utilisé par le staff (celui qui gère déjà les stats
    indiv en dehors du site).

    Positives : les actions codées + (contact, passe, offload, plaquage, combattant,
    chasseur, RCE, duels aériens), chaque défenseur battu, chaque arrivée en 1er soutien
    au ruck, les franchissements (breaks), les ballons récupérés dans le jeu (contre-rucks,
    ballons gagnés, interceptions), les essais et les transformations réussies.
    Neutres : les actions codées = et les arrivées en 2e soutien au ruck.
    Négatives : les actions codées - ainsi que les plaquages manqués (ratés), les ballons
    perdus (PDB), les pénalités concédées (attaque et défense) et les transformations
    manquées. Les arrivées en 3e soutien ou au-delà, les mêlées, les rôles de touche
    (lifteur/sauteur/lanceur), le jeu au pied brut et les courses ne sont pas comptabilisés
    dans le bilan (actions de volume pur), seulement affichés en brut ailleurs.
    Bilan net = positives - négatives.

    'instances' sert toujours au comptage brut 'actions_codees' (voir plus bas) ; les 3
    tableaux de détail (attack_table/defense_table/ruck_table) peuvent en plus être passés
    tout faits par l'appelant pour éviter de les recalculer une 2e fois quand il les a déjà
    sous la main (pages joueurs, comparateur, moyennes saison, effectif saison) — sinon ils
    sont recalculés ici à partir de 'instances'."""
    attack = attack_table if attack_table is not None else compute_player_attack_table(instances)
    defense = defense_table if defense_table is not None else compute_player_defense_table(instances)
    ruck = ruck_table if ruck_table is not None else compute_player_ruck_table(instances)
    names = set()
    for t in (attack, defense, ruck):
        names.update(r["name"] for r in t["rows"])

    a_by_name = {r["name"]: r for r in attack["rows"]}
    d_by_name = {r["name"]: r for r in defense["rows"]}
    u_by_name = {r["name"]: r for r in ruck["rows"]}

    # "Actions codées" = total brut de toutes les actions individuelles taguées pour le
    # joueur (y compris les actions de volume pur non comptées dans le bilan, ex. soutien
    # 3e+, rôles de touche) — distinct du "Total signées" (= positives + neutres +
    # négatives uniquement), comme dans le rapport de référence.
    raw_actions = defaultdict(int)
    adv_token = _detect_adverse_token(instances)
    bucket_prefixes = {"UBB", "ADV", "ADVERSE"} | ({adv_token} if adv_token else set())
    for i in instances:
        tokens = _normalize_tag(i["code_raw"]).split()
        if tokens[:1] and tokens[0] in bucket_prefixes:
            continue
        for lab in i["labels"]:
            if _normalize_tag(lab["group"]) in ("JOUEURS OFF", "SNIPERS", "CHASSEUR", "COMBATTANT", "DISCIPLINES"):
                raw_actions[i["code_raw"]] += 1
                break

    result = []
    totals = defaultdict(int)
    for name in names:
        a = a_by_name.get(name) or _zero_attack_row(name)
        d = d_by_name.get(name) or _zero_defense_row(name)
        u = u_by_name.get(name) or _zero_ruck_row(name)

        positives = (a["contact_plus"] + a["passe_plus"] + a["offload_plus"]
                     + a["def_battu"] + a["soutien_1er"] + a["break"]
                     + d["plaquage_dominant"] + d["combattant_plus"] + d["chasseur_plus"]
                     + d["ballons_recuperes"]
                     + u["rce_plus"] + u["duels_aer_plus"] + u.get("jap_plus", 0) + u.get("pt_plus", 0)
                     + u["essai"] + u["transfo_reussies"]
                     # Grille 2026-27 : un Effort (action sans ballon) et un ballon contré comptent en
                     # positif (règle de Téo pour l'Effort), comme un coup d'envoi +.
                     + d.get("effort", 0) + d.get("ballon_contre", 0) + u.get("ce_plus", 0))
        neutres = (a["contact_neutre"] + a["passe_neutre"] + a["offload_neutre"]
                   + a["soutien_2eme"]
                   + d["plaquage_neutre"] + d["combattant_neutre"] + d["chasseur_neutre"]
                   + u["rce_neutre"] + u["duels_aer_neutre"] + u.get("jap_neutre", 0) + u.get("pt_neutre", 0) + u.get("ce_neutre", 0))
        negatives = (a["contact_minus"] + a["passe_minus"] + a["offload_minus"]
                     + a["pdb"] + a["penalite_off"] + a["penalite_def"] + a.get("penalite_autre", 0)
                     + d["plaquage_rate"] + d["combattant_minus"] + d["chasseur_minus"]
                     + u["transfo_tentees"] - u["transfo_reussies"] + u.get("jap_moins", 0) + u.get("pt_moins", 0)
                     # Grille 2026-27 : passe ratée, erreur défensive, coup d'envoi -.
                     + a.get("passe_ratee", 0) + d.get("erreur_def", 0) + u.get("ce_moins", 0))

        actions_codees = raw_actions.get(name, 0)
        if actions_codees == 0:
            continue
        row_out = {
            "name": name,
            "actions_codees": actions_codees,
            "positives": positives,
            "neutres": neutres,
            "negatives": negatives,
            "total_signees": positives + neutres + negatives,
            "bilan_net": positives - negatives,
        }
        result.append(row_out)
        for k, v in row_out.items():
            if k != "name":
                totals[k] += v
    result.sort(key=lambda x: -x["bilan_net"])
    return {"rows": result, "totals": dict(totals)}


def compute_player_season_baselines(matches_with_instances, exclude_id=None):
    """Moyennes saison PAR JOUEUR (hors le match affiché), pour comparer la perf d'un
    joueur sur un match à ce qu'il fait d'habitude. Les % sont recalculés sur le cumul
    des autres matchs ; le bilan net est ramené à une moyenne par match joué (nombre de
    matchs où le joueur apparaît). Renvoie None s'il n'y a pas d'autre match."""
    others = [m for m in matches_with_instances if m["id"] != exclude_id and m["instances"]]
    if not others:
        return None
    combined = combiner_instances(others)
    appearances = defaultdict(int)
    for m in others:
        for name in _new_convention_player_names(m["instances"]):
            appearances[name] += 1

    attack = compute_player_attack_table(combined)
    defense = compute_player_defense_table(combined)
    ruck = compute_player_ruck_table(combined)
    bilan = compute_player_bilan_table(combined, attack_table=attack, defense_table=defense, ruck_table=ruck)

    result = {}

    def _entry(name):
        return result.setdefault(name, {"matches": appearances.get(name, 0)})

    for r in attack["rows"]:
        _entry(r["name"])["attack"] = {
            "contact_pct": r["contact_pct"], "passe_pct": r["passe_pct"],
            "offload_pct": r["offload_pct"],
        }
    for r in defense["rows"]:
        _entry(r["name"])["defense"] = {
            "plaquage_pct": r["plaquage_pct"],
        }
    for r in ruck["rows"]:
        _entry(r["name"])["ruck"] = {
            "points_total": r["points"],
        }
    for r in bilan["rows"]:
        n = appearances.get(r["name"], 0) or 1
        _entry(r["name"])["bilan_net_avg"] = round(r["bilan_net"] / n, 1)
    return result


def _name_order_index(ordered_names):
    """Construit {nom en casefold: position (1, 2, 3...)} à partir d'une liste de noms
    déjà dans l'ordre voulu. Sert aussi bien pour l'ordre des boutons joueurs du fichier
    Sportscode (row_order, voir parse_sportscode_xml — l'ordre où l'analyste vidéo a
    rangé l'effectif, typiquement n°1 à n°23) que pour la composition saisie à la main
    sur le site (numéro de maillot). Le row_order du XML fait foi quand il est
    disponible (demande de Téo : garder le même ordre que dans le fichier envoyé) ;
    la composition ne sert qu'en repli pour les matchs importés avant l'ajout du
    row_order, ou si le fichier n'en fournissait pas."""
    numbers = {}
    for i, n in enumerate(ordered_names or []):
        if n:
            numbers.setdefault(n.strip().casefold(), i + 1)
    return numbers


@functools.lru_cache(maxsize=200000)
def _composition_name_score(comp_name, xml_name):
    """Ressemblance entre un nom de la page Composition (« Tambo-Fantcho », « Combrinck »)
    et un code joueur du XML (« FANTCHO TAMBO », « COMBRICK », « L.FUKWAMOKO ») : on ignore
    l'initiale du XML et l'ordre des mots, et on tolère une faute de frappe."""
    import difflib
    # Initiale du prénom (« L.Fukwamoko » / « L.FUKWAMOKO ») : si les deux noms en ont une
    # et qu'elles diffèrent, ce sont deux joueurs différents (homonymes).
    ini_c = comp_name.split(".")[0].strip().casefold() if "." in comp_name else ""
    ini_x = xml_name.split(".")[0].strip().casefold() if "." in xml_name else ""
    if ini_c and ini_x and ini_c != ini_x:
        return 0.0
    a = _name_key(comp_name.split(".")[-1])
    b = _name_key(xml_name.split(".")[-1])
    if not a or not b:
        return 0.0
    direct = difflib.SequenceMatcher(None, a, b).ratio()
    sorted_tokens = difflib.SequenceMatcher(None, " ".join(sorted(a.split())), " ".join(sorted(b.split()))).ratio()
    score = max(direct, sorted_tokens)
    # Nom de famille composé écrit en entier d'un côté, partiellement de l'autre (« Perdigon Le Naour » /
    # code XML « LE NAOUR ») : tous les mots du plus court (au moins 2) figurent dans le plus long.
    ta, tb = a.split(), b.split()
    court, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if len(court) >= 2 and set(court) <= set(long_):
        score = max(score, 0.9)
    if ini_c and ini_c == ini_x:
        score = min(1.0, score + 0.001)
    return score


def composition_ordered_names(composition, player_names, row_order=None, threshold=0.8):
    """Remplace chaque nom de la composition saisie sur le site (23 emplacements, n°1 à
    n°23, cases vides comprises) par le code joueur correspondant du XML, pour que la page
    Joueurs reprenne les numéros de la compo (demande de Téo). Renvoie une liste de même
    longueur que la composition : code XML à l'emplacement du numéro, None si personne.

    Rapprochement global « meilleur score d'abord », chaque code XML n'étant utilisé
    qu'une fois. Deux joueurs au même nom (L. et M. Fukwamoko) : à score égal, le premier
    numéro de la compo prend celui qui vient en premier dans les boutons Sportscode."""
    comp = list(composition or [])
    order_idx = {n: i for i, n in enumerate(row_order or [])}
    xml = sorted(set(player_names or []), key=lambda n: (order_idx.get(n, 10_000), n.casefold()))
    pairs = []
    for slot, cname in enumerate(comp):
        if not cname:
            continue
        for xi, xname in enumerate(xml):
            score = _composition_name_score(cname, xname)
            if score >= threshold:
                pairs.append((-round(score, 4), slot, xi, xname))
    pairs.sort()
    slots = [None] * len(comp)
    used = set()
    for _neg, slot, _xi, xname in pairs:
        if slots[slot] is None and xname not in used:
            slots[slot] = xname
            used.add(xname)
    return slots


def order_rows_by_reference_order(rows, ordered_names):
    """Trie une liste de lignes joueur (chacune avec une clé 'name') selon 'ordered_names'
    (row_order du XML, ou à défaut composition saisie sur le site) et renseigne 'number'
    (position 1, 2, 3...) sur chaque ligne. Les joueurs absents de 'ordered_names' sont
    mis à la suite par ordre alphabétique plutôt que de disparaître. Ne mute pas les
    lignes d'origine (utile quand la même ligne est partagée entre plusieurs tableaux,
    ex. bilan/attack/defense/ruck)."""
    numbers = _name_order_index(ordered_names)
    out = []
    for r in rows:
        r2 = dict(r)
        r2["number"] = numbers.get(r["name"].strip().casefold())
        out.append(r2)
    out.sort(key=lambda r: (r["number"] is None, r["number"] or 0, r["name"].casefold()))
    return out


def build_player_cards(bilan_table, attack_table, defense_table, ruck_table, ordered_names=None):
    """Fusionne le tableau bilan (vue d'ensemble) avec les 3 tableaux de détail en une
    liste de lignes (une par joueur).

    Ordre (pas de classement à la performance, demande de Téo) :
    - si 'ordered_names' est fourni (row_order du XML, ou composition saisie sur le site
      en repli — voir _name_order_index), les joueurs sont ordonnés en conséquence
      (avec 'number' renseigné), les joueurs hors liste à la suite par ordre
      alphabétique ;
    - sinon, ordre alphabétique. La comparaison des noms est insensible à la casse
      (le XML tague 'ROUET', la feuille de composition 'Rouet')."""
    cards = {}
    for section, table in (("bilan", bilan_table), ("attack", attack_table), ("defense", defense_table), ("ruck", ruck_table)):
        for r in table["rows"]:
            cards.setdefault(r["name"], {"name": r["name"], "bilan": None, "attack": None, "defense": None, "ruck": None})[section] = r
    out = list(cards.values())

    numbers = _name_order_index(ordered_names)
    for c in out:
        c["number"] = numbers.get(c["name"].strip().casefold())
    out.sort(key=lambda c: (c["number"] is None, c["number"] or 0, c["name"].casefold()))
    return out


# ---- Comparateur de joueurs (saison) ------------------------------------------

def _zero_attack_row(name):
    return {
        "name": name, "contact_plus": 0, "contact_minus": 0, "contact_neutre": 0,
        "contact_total": 0, "contact_pct": None,
        "passe_plus": 0, "passe_minus": 0, "passe_neutre": 0, "passes": 0,
        "passe_total": 0, "passe_pct": None,
        "offload_plus": 0, "offload_minus": 0, "offload_neutre": 0, "offloads": 0,
        "offload_total": 0, "offload_pct": None,
        "def_battu": 0, "pdb": 0, "soutien_1er": 0, "soutien_2eme": 0, "soutien_3plus": 0,
        "soutien_total": 0, "break": 0, "cartouche": 0,
        "melee_portee": 0, "penalite_off": 0, "penalite_def": 0, "penalite_autre": 0,
    }


def _zero_defense_row(name):
    return {
        "name": name, "plaquage_dominant": 0, "plaquage_neutre": 0, "plaquage_passif": 0,
        "plaquage_rate": 0, "plaquage_bas": 0, "plaquage_haut": 0,
        "plaquage_tentes": 0, "plaquage_pct": None, "plaquage_low_sample": True,
        "combattant_plus": 0, "combattant_neutre": 0, "combattant_minus": 0, "combattant_balle": 0,
        "combattant_total": 0,
        "chasseur_plus": 0, "chasseur_neutre": 0, "chasseur_minus": 0, "chasseur_total": 0,
        "ballons_recuperes": 0, "contre_ruck": 0,
    }


def _zero_ruck_row(name):
    return {
        "name": name, "melee_conquete": 0, "lifteur": 0, "sauteur": 0, "lanceur": 0, "touche_total": 0,
        "melee_off_gagnee": 0, "melee_off_perdue": 0, "melee_def_gagnee": 0, "melee_def_perdue": 0,
        "melee_off_penalisee": 0, "melee_def_penalisee": 0,
        "melee_off_obtenue": 0, "melee_def_obtenue": 0,
        "faute_off": 0, "faute_def": 0, "faute_conquete": 0, "actions_codees": 0,
        "lancer_gagne": 0, "lancer_perdu": 0,
        "sauteur_plus": 0, "sauteur_moins": 0, "tqb": 0, "tqb_plus": 0, "tqb_moins": 0,
        "lifteur_def": 0, "sauteur_def": 0, "sauteur_def_plus": 0, "sauteur_def_moins": 0,
        "jap": 0, "coup_envoi": 0, "recep_ce": 0, "coup_envoi_recep_total": 0,
        "rce_plus": 0, "rce_neutre": 0, "rce_minus": 0, "rce_total": 0,
        "duels_aer_plus": 0, "duels_aer_neutre": 0, "duels_aer_moins": 0, "duels_aer_total": 0,
        "jap_plus": 0, "jap_neutre": 0, "jap_moins": 0, "chasses": 0, "chasses_match": 0,
        "pt": 0, "pt_plus": 0, "pt_neutre": 0, "pt_moins": 0,
        "essai": 0, "transfo_reussies": 0, "transfo_tentees": 0,
        "penalite_reussies": 0, "penalite_tentees": 0, "drop_reussis": 0, "drop_tentes": 0,
        "points": 0,
    }


def _zero_bilan_row(name):
    return {
        "name": name, "actions_codees": 0, "positives": 0, "neutres": 0, "negatives": 0,
        "total_signees": 0, "bilan_net": 0,
    }


def _find_or_zero(rows, name, zero_fn):
    """Comparaison insensible à la casse : le XML Sportscode tague les joueurs en
    MAJUSCULES ('ROUET') alors que la feuille de poste utilise la casse normale
    ('Rouet') — sans ça, un joueur avec des vraies stats afficherait des zéros."""
    target = name.strip().casefold()
    for r in rows:
        if r["name"].strip().casefold() == target:
            out = dict(r)
            out["name"] = name
            return out
    return zero_fn(name)


def compute_player_comparison(instances, player_a, player_b):
    """Page Comparateur (saison) : reprend exactement les tableaux de la page Joueurs
    (bilan/attaque/défense/ruck), calculés sur les matchs sélectionnés, et ne garde que
    les 2 lignes des joueurs choisis dans les menus déroulants. Si un joueur n'a aucune
    statistique sur la sélection (n'a pas joué, ou pas de data codée), on affiche une
    ligne à zéro plutôt que de le faire disparaître."""
    attack = compute_player_attack_table(instances)
    defense = compute_player_defense_table(instances)
    ruck = compute_player_ruck_table(instances)
    bilan = compute_player_bilan_table(instances, attack_table=attack, defense_table=defense, ruck_table=ruck)
    return {
        "bilan_rows": [_find_or_zero(bilan["rows"], player_a, _zero_bilan_row),
                       _find_or_zero(bilan["rows"], player_b, _zero_bilan_row)],
        "attack_rows": [_find_or_zero(attack["rows"], player_a, _zero_attack_row),
                        _find_or_zero(attack["rows"], player_b, _zero_attack_row)],
        "defense_rows": [_find_or_zero(defense["rows"], player_a, _zero_defense_row),
                          _find_or_zero(defense["rows"], player_b, _zero_defense_row)],
        "ruck_rows": [_find_or_zero(ruck["rows"], player_a, _zero_ruck_row),
                      _find_or_zero(ruck["rows"], player_b, _zero_ruck_row)],
    }



# ---- Effectif de la saison (feuille de poste, pas de hiérarchie/statut) ------

# Effectif Espoirs UBB 2026-2027 (mis à jour depuis le fichier Excel du club — voir
# /admin/joueurs pour gérer les comptes joueurs). NB : Fukwamoko et Poigneau sont
# chacun le nom de famille de 2 joueurs différents de l'effectif ; Sportscode ne
# codant que le nom de famille, leurs statistiques individuelles ne peuvent pas être
# distinguées automatiquement entre les deux homonymes (comparateur / stats indiv.).
SQUAD_ROSTER = {
    "Pilier": ["Alifanety", "Griffault", "Hattouma", "Masson", "Pargade", "Peters",
               "Pouye Tokotuu", "Pouypoudat", "Suicmez", "Tambo-Fantcho"],
    "Talonneur": ["Coetzee", "Everitt", "Freynet", "Malinowski", "Thibeau"],
    "2ème ligne": ["Augustyn", "Fukwamoko", "Girou", "Niuhina", "Salikikoro", "Schuster", "Zapedowski"],
    "3ème ligne": ["Argenton", "Camara", "Combrinck", "Fukwamoko", "Gardrat", "Gazzotti",
                   "Heraud", "Ibsaiene", "Jacobs", "Silvain Pouvreau", "Trebuchaire", "Valette"],
    "Charnière": ["Hutteau", "Laussucq", "Memet", "Poigneau", "Trillo", "Vaillier"],
    "Centre": ["Drault", "Duguay", "Favrau", "Lee", "Said"],
    "Ailier/Arrière": ["Avogadro", "Baronnet", "Bohn", "Delpeuch", "Erasmus", "Holisi", "Janiec",
                       "Kuilagi", "Laharrague", "Larrey", "Mousques", "Perdigon Le Naour", "Reihana"],
}
SQUAD_POSITION_ORDER = list(SQUAD_ROSTER.keys())


def _placeholder_attack_row(name):
    return {
        "name": name, "contact_plus": "—", "contact_minus": "—", "contact_neutre": "—",
        "contact_total": "—", "contact_pct": None,
        "passe_plus": "—", "passe_minus": "—", "passe_neutre": "—", "passe_total": "—", "passe_pct": None,
        "offload_plus": "—", "offload_minus": "—", "offload_neutre": "—", "offload_total": "—", "offload_pct": None,
        "def_battu": "—", "pdb": "—", "break": "—", "essai": "—", "transformation": "—",
        "penalite": "—", "points": "—",
    }


def _placeholder_defense_row(name):
    return {
        "name": name, "plaquage_dominant": "—", "plaquage_neutre": "—", "plaquage_passif": "—",
        "plaquage_rate": "—", "tackle_total": "—", "tackle_pct": None,
        "combattant_plus": "—", "combattant_neutre": "—", "combattant_minus": "—",
        "combattant_total": "—", "combattant_pct": None,
        "discipline": "—", "points": "—",
    }


def _placeholder_ruck_row(name):
    return {
        "name": name, "soutien_1er": "—", "soutien_2eme": "—", "soutien_3plus": "—", "soutien_total": "—",
        "contre_ruck": "—", "lifteur": "—", "sauteur": "—", "lanceur": "—",
        "reception_touche": "—", "interception": "—",
        "points": "—",
    }

def compute_squad_preview():
    """Effectif complet groupé par poste (feuille de poste fournie par Téo, sans ordre
    de hiérarchie ni statut), avec les 3 tableaux (attaque/défense/ruck) identiques à
    ceux de la page Joueurs d'un match. Toutes les valeurs sont des placeholders '—' :
    le cumul des vraies stats sur plusieurs matchs de la saison n'est pas encore branché,
    ceci sert à valider le rendu (regroupement par poste) avant de le faire."""
    groups = []
    for position in SQUAD_POSITION_ORDER:
        names = SQUAD_ROSTER[position]
        groups.append({
            "position": position,
            "attack_rows": [_placeholder_attack_row(n) for n in names],
            "defense_rows": [_placeholder_defense_row(n) for n in names],
            "ruck_rows": [_placeholder_ruck_row(n) for n in names],
        })
    return groups


def compute_player_tracking(selected_matches):
    """Suivi individuel (minutes jouées, cartons, matchs de suite) à partir des données
    saisies à la main match par match sur la page Composition. selected_matches doit être
    trié chronologiquement du plus ancien au plus récent (c'est déjà le cas de la liste
    renvoyée par _season_context()). Pour chaque match où la saisie minutes/cartons a été
    faite (match['player_match_stats'] non vide) : un joueur avec 0 minute ou absent de la
    composition ce match-là est considéré comme n'ayant pas joué, ce qui coupe sa série de
    matchs de suite. Les matchs pas encore renseignés (saisie vide) sont ignorés plutôt que
    comptés comme "pas joué", pour ne pas casser artificiellement les séries en cours."""
    tracking = {
        name: {"minutes": 0, "matches_played": 0, "yellow": 0, "red": 0, "streak": 0}
        for names in SQUAD_ROSTER.values() for name in names
    }
    for m in selected_matches:
        pstats = m.get("player_match_stats") or {}
        if not pstats:
            continue
        for name, row in tracking.items():
            s = pstats.get(name) or {}
            minutes = s.get("minutes") or 0
            yellow = s.get("yellow") or 0
            red = s.get("red") or 0
            row["minutes"] += minutes
            row["yellow"] += yellow
            row["red"] += red
            if minutes > 0:
                row["matches_played"] += 1
                row["streak"] += 1
            else:
                row["streak"] = 0
    return tracking


def compute_squad_season_stats(instances, selected_matches=None):
    """Effectif complet groupé par poste, avec les VRAIES statistiques cumulées sur les
    matchs sélectionnés (mêmes 3 tableaux attaque/défense/ruck que sur les autres pages),
    plus un tableau de suivi (minutes/cartons/matchs de suite) basé sur les données saisies
    à la main sur la page Composition de chaque match. Remplace compute_squad_preview (qui
    n'affichait que des '—' placeholder) maintenant que le calcul season-cumulé par joueur
    existe (voir compute_player_comparison). Un joueur de l'effectif qui n'a aucune stat sur
    la sélection (blessé, n'a pas joué...) affiche une ligne à zéro plutôt que de disparaître,
    pour garder tout l'effectif visible."""
    attack = compute_player_attack_table(instances)
    defense = compute_player_defense_table(instances)
    ruck = compute_player_ruck_table(instances)
    bilan = compute_player_bilan_table(instances, attack_table=attack, defense_table=defense, ruck_table=ruck)
    tracking = compute_player_tracking(selected_matches or [])
    groups = []
    for position in SQUAD_POSITION_ORDER:
        names = SQUAD_ROSTER[position]
        groups.append({
            "position": position,
            "bilan_rows": [_find_or_zero(bilan["rows"], n, _zero_bilan_row) for n in names],
            "attack_rows": [_find_or_zero(attack["rows"], n, _zero_attack_row) for n in names],
            "defense_rows": [_find_or_zero(defense["rows"], n, _zero_defense_row) for n in names],
            "ruck_rows": [_find_or_zero(ruck["rows"], n, _zero_ruck_row) for n in names],
            "tracking_rows": [{"name": n, **tracking[n]} for n in names],
        })
    return groups

# ---- Suivi JIFF (quota LNR) --------------------------------------------------
# Liste des joueurs NON-JIFF de l'effectif (donnée par Téo) ; tous les autres
# joueurs de SQUAD_ROSTER sont considérés JIFF par défaut.
NON_JIFF_PLAYERS = {
    "Thompson Stringer", "Kapanadze", "Leafa", "Pupuma", "Mudariki", "Kpoku", "Olmstead",
    "Sirgel", "Dakuwaqa", "Williams", "Ezcurra", "Morgan", "Saili",
    "Navarrete", "Fender", "Wolsink", "Bergamaschi", "Khaindrava",
}

JIFF_QUOTA = 14  # quota LNR (moyenne de joueurs JIFF par feuille de match sur la saison)


def is_jiff(player_name):
    return player_name not in NON_JIFF_PLAYERS



# ---- Transition (contre-attaques et turnovers) -------------------------------


# ---- Nos possessions (nouvelle convention de tagging 2026, façon rapport vidéo) ----
# À partir de la saison 2026-2027, le club tague ses possessions avec un code dédié
# "01 - Possession UBB" qui porte, en labels, l'origine (touche, mêlée, contre-attaque...),
# le nombre de phases et le résultat de la possession. Ceci est indépendant de l'ancienne
# convention numérotée "<n> - Catégorie Côté" : on relit ici le code brut et les labels
# directement, donc ça ne touche à rien pour les matchs importés avec l'ancien système.

POSSESSION_LOG_CODE = "01 - Possession UBB"

# L'analyste a tagué l'origine sous plusieurs noms de groupe légèrement différents
# (coquilles / renommages en cours de saison) : on les traite comme équivalents.
POSSESSION_ORIGIN_GROUPS = {
    "Origine Franchissements", "Origine Break et Marques",
    "Origine possession", "Origine possesions",
}
POSSESSION_RESULT_GROUP = "Résultats Lancements"
POSSESSION_PHASE_GROUP = "Phases de Jeu"
POSSESSION_QUARTER_GROUPS = {"Quart temps", "TEMPS"}

# Ordre d'affichage façon rapport vidéo (les origines non listées ici, ou absentes du
# match, sont ajoutées à la suite dans l'ordre où elles apparaissent).
POSSESSION_ORIGIN_ORDER = [
    "Coup d'envoi", "Touches", "Mêlées", "Contre Attaque",
    "Turnovers", "Pénalités Jouée Vite", "Pénalités à la main",
]
POSSESSION_ORIGIN_NON_TAGUEE = "Origine non taguée"

POSSESSION_RESULT_CLASS = {
    "Essai": "pos", "Pénalité Pour": "pos",
    "Pénalité Contre": "neg", "Perdu conquête": "neg", "Ballon Perdu Contact": "neg",
    "Ballon Perdu En-Avants": "neg", "Tranfert Pression": "neg",
    "Jeu au Pied": "neu", "JAP Manqué": "neu", "Sortie de Camp": "neu",
}

PHASE_NUMBER_RE = re.compile(r"\d+")


def compute_possession_log(instances, code=POSSESSION_LOG_CODE):
    """Journal des possessions propres (façon tableau 'Nos possessions' du rapport
    vidéo), regroupées par origine, avec numéro de phase et résultat, séparées par
    mi-temps. Renvoie None si ce match n'a pas été tagué avec ce nouveau code
    (ex : matchs importés avant la saison 2026-2027)."""
    rows = [inst for inst in instances if inst.get("code_raw") == code]
    if not rows:
        return None

    sections = defaultdict(lambda: {"half1": [], "half2": []})
    with_origin = 0
    with_result = 0
    with_phase = 0

    for inst in rows:
        origin = result = phase = half = None
        for lab in inst.get("labels") or []:
            grp = lab.get("group")
            txt = (lab.get("text") or "").strip()
            if not txt:
                continue
            if grp in POSSESSION_ORIGIN_GROUPS and origin is None:
                origin = txt
            elif grp == POSSESSION_RESULT_GROUP and result is None:
                result = txt
            elif grp == POSSESSION_PHASE_GROUP and phase is None:
                m = PHASE_NUMBER_RE.search(txt)
                if m:
                    phase = int(m.group())
            elif grp in POSSESSION_QUARTER_GROUPS and half is None:
                m = re.match(r"(\d+)\s*-\s*\d+", txt)
                if m:
                    half = 1 if int(m.group(1)) < 40 else 2

        if origin is not None:
            with_origin += 1
        if result is not None:
            with_result += 1
        if phase is not None:
            with_phase += 1

        bucket = sections[origin or POSSESSION_ORIGIN_NON_TAGUEE]
        target = bucket["half1"] if (half or 1) == 1 else bucket["half2"]
        target.append({
            "start": inst.get("start"),
            "phase": phase,
            "result": result,
            "result_class": POSSESSION_RESULT_CLASS.get(result, "neu") if result else None,
        })

    for bucket in sections.values():
        bucket["half1"].sort(key=lambda r: r["start"])
        bucket["half2"].sort(key=lambda r: r["start"])

    ordered_names = [n for n in POSSESSION_ORIGIN_ORDER if n in sections]
    ordered_names += [n for n in sections if n not in ordered_names and n != POSSESSION_ORIGIN_NON_TAGUEE]
    if POSSESSION_ORIGIN_NON_TAGUEE in sections:
        ordered_names.append(POSSESSION_ORIGIN_NON_TAGUEE)

    total = len(rows)
    return {
        "sections": [(name, sections[name]) for name in ordered_names],
        "total": total,
        "coverage": {
            "origin": with_origin,
            "result": with_result,
            "phase": with_phase,
        },
    }


# À partir de Journée 1 (2026-2027), la convention a encore changé : les possessions ne
# portent plus l'origine/le résultat/les phases en labels directs (compute_possession_log
# ci-dessus ne trouve donc plus rien sur ces matchs). Elles sont taguées "UBB POSSESSION" /
# "ADV POSSESSION" avec juste une plage horaire ("Chrono"), et l'origine/le résultat sont
# désormais des codes séparés qui se déclenchent pendant la possession (Rumble, Cop, Rouge,
# Touches, Mêlées, Essai, perte de balle...). Reconstruire un détail par possession
# demanderait de croiser les horaires de tous ces codes — hors périmètre pour l'instant.
# En attendant, on fait un résumé honnête : nombre de possessions et répartition par
# tranche de jeu de ~20 minutes, pour chaque équipe.
POSSESSION_QUARTER_ORDER = ["0-20", "20-40", "40-60", "60-80"]


def compute_possession_summary(instances):
    """Résumé simplifié des possessions 'UBB POSSESSION' / '<Adversaire> POSSESSION'
    (nouvelle convention Journée 1+) : nombre de possessions et répartition par tranche
    de jeu pour chaque équipe, sans détail d'origine/résultat (pas taguable avec cette
    convention, voir commentaire ci-dessus). L'adversaire est tagué avec son propre nom
    (ex. 'USC'), détecté automatiquement par match plutôt qu'un mot générique 'ADV' fixe.
    Renvoie None si ce match n'a pas ce tagging."""
    adv_token = _detect_adverse_token(instances)
    adv_tokens = {"ADV", "ADVERSE"} | ({adv_token} if adv_token else set())
    sides = {"own": [], "adverse": []}
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if "POSSESSION" not in tokens:
            continue
        if tokens[:1] == ["UBB"]:
            sides["own"].append(inst)
        elif tokens[:1] and tokens[0] in adv_tokens:
            sides["adverse"].append(inst)

    if not sides["own"] and not sides["adverse"]:
        return None

    def _summarize(rows):
        by_quarter = {q: 0 for q in POSSESSION_QUARTER_ORDER}
        durations = []
        uncategorized = 0
        for inst in rows:
            start = inst.get("start")
            end = inst.get("end")
            if start is not None and end is not None:
                durations.append(max(0.0, end - start))
            quarter = None
            for lab in inst.get("labels") or []:
                if (lab.get("group") or "").strip() == "Chrono":
                    txt = (lab.get("text") or "").strip()
                    if txt in by_quarter:
                        quarter = txt
                    break
            if quarter:
                by_quarter[quarter] += 1
            else:
                uncategorized += 1
        return {
            "total": len(rows),
            "avg_duration": round(sum(durations) / len(durations), 1) if durations else None,
            "by_quarter": by_quarter,
            "uncategorized": uncategorized,
        }

    return {
        "own": _summarize(sides["own"]),
        "adverse": _summarize(sides["adverse"]),
        "quarters": POSSESSION_QUARTER_ORDER,
    }


# ---- Nos possessions : tableaux à remplir (touches, mêlées, contre-attaques, jeu rapide, clics) ----
# Le XML donne seulement CE QU'IL Y A EU (une ligne par action de UBB, rangée par mi-temps) ;
# le détail (côté, option, QB, momentum, phases, résultat) se saisit sur la page, comme l'origine
# des entrées en Zone Gold. Chaque ligne est retrouvée par le début de l'instance (gold_entry_key).
POSSESSION_BOARD = [
    # clé, titre, colonnes [(champ, intitulé, type)]
    ("touches", "Touches", [("cote", "Touches", "txt"), ("option", "Options", "txt"), ("qb", "QB", "tick"),
                            ("mom", "Mom.", "tick"), ("ph", "Ph.", "num"), ("resultat", "Résultat", "res")]),
    ("melees", "Mêlées", [("cote", "Côtés", "txt"), ("option", "Options", "txt"), ("qb", "QB", "tick"),
                          ("mom", "Mom.", "tick"), ("ph", "Ph.", "num"), ("resultat", "Résultat", "res")]),
    ("ca", "Contre attaque", [("cote", "Côtés", "txt"), ("option", "CA", "txt"), ("ph", "Ph.", "num"),
                              ("resultat", "Résultats", "res")]),
    ("rapide", "Jeu rapide", [("cote", "Côtés", "txt"), ("option", "Récup", "free"), ("ph", "Ph.", "num"),
                              ("resultat", "Résultats", "res")]),
    ("clics", "Clics", [("cote", "Côtés", "txt"), ("option", "Récup", "free"), ("ph", "Ph.", "num"),
                        ("resultat", "Résultats", "res")]),
]
# Codes UBB reconnus pour chaque tableau (mots normalisés après « UBB »).
POSSESSION_BOARD_CODES = {
    "touches": {"TOUCHES"},
    "melees": {"JEU MELEES"},
    "ca": {"CA", "CONTRE ATTAQUE"},
    "rapide": {"JEU RAPIDE", "PENALITE JOUEE VITE", "PENALITES JOUEE VITE", "PENALITE JOUE VITE",
               "PENALITE RAPIDE", "JEU VITE"},
    "clics": {"CLIC", "CLICS"},
}


def possession_tone(text):
    """Couleur d'un résultat saisi à la main : pos (vert), neg (rouge), neu (ambre) ou None."""
    t = _normalize_tag(text)
    if not t:
        return None
    if "ESSAI" in t or "PENALITE POUR" in t:
        return "pos"
    if any(w in t for w in ("PERDU", "PERTE", "CONTRE", "EN AVANT", "ARRACH", "TURNOVER")):
        return "neg"
    return "neu"


def compute_possession_board(instances, overrides=None, touches_manual=None):
    """Lignes pré-créées des tableaux de la page « Nos possessions » (une par action UBB),
    avec les valeurs déjà saisies (overrides[section][clé][champ]). None si le match n'a aucune
    de ces actions."""
    half_time = detect_half_time(instances)
    period_of = _period_lookup(instances)
    # Touches : Options = lancement et QB = QB de la page Touches (saisis une seule fois là-bas) ; une valeur
    # saisie directement sur cette page garde la priorité.
    page_touches = {}
    try:
        for tr in (compute_touches_page(instances, touches_manual) or {}).get("rows") or []:
            page_touches[tr["key"]] = tr
    except Exception:
        page_touches = {}
    wanted = {}
    for sec, codes in POSSESSION_BOARD_CODES.items():
        for c in codes:
            wanted[c] = sec
    rows = {sec: [] for sec, _t, _c in POSSESSION_BOARD}
    if overrides:
        starts = {}
        for inst in instances:
            tk = _normalize_tag(inst.get("code_raw")).split()
            if len(tk) >= 2 and tk[0] == "UBB" and wanted.get(" ".join(tk[1:])):
                starts.setdefault(wanted[" ".join(tk[1:])], []).append(inst.get("start"))
        overrides = {sec: (recaler_cles(v, starts.get(sec, [])) if isinstance(v, dict) else v)
                     for sec, v in overrides.items()}
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if len(tokens) < 2 or tokens[0] != "UBB":
            continue
        sec = wanted.get(" ".join(tokens[1:]))
        if sec is None:
            continue
        key = gold_entry_key(inst.get("start"))
        saved = dict(((overrides or {}).get(sec) or {}).get(key) or {})
        if sec == "touches" and key in page_touches:
            tr = page_touches[key]
            if not saved.get("option") and tr.get("lancement"):
                saved["option"] = tr["lancement"]
            if not saved.get("qb") and tr.get("qb") is not None:
                saved["qb"] = "ok" if tr["qb"] else "ko"
        half = (2 if (inst.get("start") or 0) >= half_time else 1) if half_time is not None \
            else (2 if period_of(inst) in ("40-60", "60-80") else 1)
        rows[sec].append({"key": key, "start": inst.get("start") or 0, "half": half, "vals": dict(saved),
                          "manuel": False, "tone": saved.get("ton") or possession_tone(saved.get("resultat"))})
    # Lignes ajoutées à la main (action non codée dans le XML) : clés « m<mi-temps>-<n> ».
    for sec, _t, _c in POSSESSION_BOARD:
        for key, saved in ((overrides or {}).get(sec) or {}).items():
            m = re.fullmatch(r"m([12])-(\d+)", str(key))
            if m:
                rows[sec].append({"key": key, "start": 1e9 + int(m.group(2)), "half": int(m.group(1)),
                                  "vals": dict(saved), "manuel": True,
                                  "tone": saved.get("ton") or possession_tone(saved.get("resultat"))})
    sections = []
    for sec, title, cols in POSSESSION_BOARD:
        rs = sorted(rows[sec], key=lambda r: (r["half"], r["start"]))
        sections.append({"key": sec, "title": title, "cols": cols, "rows": rs})
    return sections


# ---- Zone Gold (entrées en zone des 22m, nouvelle convention de tagging) -----
# Même logique que "Nos possessions" : on relit le code brut et les labels
# directement (rien ne dépend du classificateur catégorie/côté de l'ancienne
# convention numérotée), donc c'est indépendant des matchs déjà importés.
#
# La convention de tags a déjà changé une fois cette saison (ex: "01 - Possession
# UBB" -> "UBB POSSESSION") et peut encore bouger : on reconnaît les codes de
# façon tolérante (casse/accents ignorés) plutôt que par correspondance exacte,
# pour limiter la casse si l'analyste renomme légèrement ses codes.

@functools.lru_cache(maxsize=65536)
def _normalize_tag(text):
    """Casse et accents neutralisés, espaces normalisés — pour comparer les noms
    de codes/groupes de labels sans être sensible aux petites variations de
    frappe (ex: 'Gold' / 'GOLD' / ' Gold ').
    Mis en cache : un match compte quelques centaines de noms différents mais ils sont normalisés
    des millions de fois (chaque calcul relit tous les labels)."""
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(c for c in nfkd if not unicodedata.combining(c))
    return " ".join(ascii_text.upper().split())


# Temps de jeu effectif : le code s'écrit différemment d'un fichier à l'autre (« BIP », « Ball in play »,
# « Ball-in-play », « B.I.P », « Ballon en jeu », « Temps de jeu effectif »…). On compare sans
# ponctuation ni espaces.
_BIP_NOMS = {"BIP", "BALLINPLAY", "BALLSINPLAY", "BALLONENJEU", "BALLONSENJEU", "TEMPSDEJEU", "TEMPSDEJEUEFFECTIF",
             "TEMPSEFFECTIF", "JEUEFFECTIF", "BALLINPLAYTIME", "BIPTIME", "INPLAY"}


def _is_bip_code(code_raw):
    k = re.sub(r"[^A-Z0-9]", "", _normalize_tag(code_raw))
    # Un numéro d'ordre devant le nom (« 00 - BALL IN PLAY ») ne change pas le code.
    return k in _BIP_NOMS or re.sub(r"^[0-9]+", "", k) in _BIP_NOMS


ZONE_GOLD_RESULT_GROUPS = {"RESULTAT Z.MARQUE", "RESULTATS Z.MARQUE", "RESULTAT ZONE MARQUE", "RESULTAT Z MARQUE"}

ZONE_GOLD_RESULT_CLASS = {
    "ESSAI": "pos", "PENALITE POUR": "pos", "PENALITE": "pos", "DROP": "pos",
    "BALLON PERDU": "neg", "PENALITE CONTRE": "neg",
}
# Tout autre résultat (détail d'une perte : « En avant », « Ruck perdu », « Sortie du
# terrain », « Interception »...) compte comme un ballon perdu, comme dans le rapport.
ZONE_GOLD_RESULT_DISPLAY = {
    "ESSAI": "ESSAI", "PENALITE POUR": "PÉNALITÉ POUR", "PENALITE": "PÉNALITÉ",
    "PENALITE CONTRE": "PÉNALITÉ CONTRE", "BALLON PERDU": "PERDU", "DROP": "DROP",
}
# Les 5 résultats possibles d'une entrée, proposés dans le menu déroulant de la page
# Zone Gold (choix de Téo) : 2 positifs, 3 négatifs. Valeur par défaut déduite du label
# « Resultat Z.Marque » du XML, corrigeable à la main sur le site.
ZONE_GOLD_CHOICES = [
    ("ESSAI", "ESSAI", "pos"),
    ("PENALITE_POUR", "PÉNALITÉ POUR", "pos"),
    ("PENALITE_CONTRE", "PÉNALITÉ CONTRE", "neg"),
    ("PERTE_BALLE", "PERTE DE BALLE", "neg"),
    ("RETOUR_RUMBLE", "RETOUR RUMBLE", "neg"),
]
ZONE_GOLD_CHOICE_INFO = {code: (label, tone) for code, label, tone in ZONE_GOLD_CHOICES}


def _gold_default_choice(result):
    r = _normalize_tag(result).replace("-", " ")
    if r == "ESSAI":
        return "ESSAI"
    if r in ("PENALITE POUR", "PENALITE", "DROP"):
        return "PENALITE_POUR"
    if r == "PENALITE CONTRE":
        return "PENALITE_CONTRE"
    if "RUMBLE" in r:
        return "RETOUR_RUMBLE"
    return "PERTE_BALLE"


def detect_half_time(instances):
    """Instant (secondes vidéo) de la mi-temps. La pause se repère comme le plus long
    trou entre deux séquences « Ball in play » (une dizaine de minutes sur les 3 matchs
    de référence, contre 3 au plus pendant le jeu) : on prend le milieu de ce trou.
    À défaut de « Ball in play », on se rabat sur les labels Chrono (entre la dernière
    action 0-40 et la première 40-80). None si rien ne permet de la situer."""
    bip = sorted(((i.get("start") or 0, i.get("end") or i.get("start") or 0)
                  for i in instances if _is_bip_code(i.get("code_raw"))))
    best = None
    for (s1, e1), (s2, _e2) in zip(bip, bip[1:]):
        gap = s2 - e1
        if gap > 300 and (best is None or gap > best[0]):
            best = (gap, (e1 + s2) / 2)
    if best:
        return best[1]
    first = [i.get("start") or 0 for i in instances if _new_convention_period(i) in ("0-20", "20-40")]
    second = [i.get("start") or 0 for i in instances if _new_convention_period(i) in ("40-60", "60-80")]
    if first and second:
        return (max(first) + min(second)) / 2
    return None


def gold_entry_key(start):
    """Identifiant stable d'une entrée (début de l'instance dans la vidéo), qui sert à
    retrouver ses corrections manuelles."""
    return f"{float(start or 0):.2f}"


def recaler_cles(saved, starts, tol=1.0):
    """Rattache les saisies manuelles (clé = début de l'action, au centième) aux actions du fichier actuel.
    Quand un XML est remplacé ou recodé, une action peut bouger de quelques centièmes de seconde : sa saisie
    n'était alors plus retrouvée. Une clé qui ne correspond à aucune action est donc rapprochée de l'action
    la plus proche (à `tol` secondes près), une action n'héritant que d'une seule saisie. Lecture seule : rien
    n'est modifié en base. Les lignes ajoutées à la main (« m1-3 ») et les clés qui correspondent déjà restent telles quelles."""
    if not saved:
        return saved
    cles = {gold_entry_key(t): float(t or 0) for t in starts}
    out = {k: v for k, v in saved.items() if k in cles or not re.fullmatch(r"-?\d+(\.\d+)?", str(k))}
    orphelines = []
    for k, v in saved.items():
        if k in out:
            continue
        try:
            orphelines.append((float(k), k, v))
        except ValueError:
            out[k] = v
    libres = {c: t for c, t in cles.items() if c not in out}
    for t0, k, v in sorted(orphelines):
        if not libres:
            break
        c, t = min(libres.items(), key=lambda x: abs(x[1] - t0))
        if abs(t - t0) <= tol:
            out[c] = v
            del libres[c]
    return out


# Groupe de labels « possession à l'origine de l'entrée » (Touche, Jeu, Mêlée, JAP...)
# et détail facultatif du résultat, posés sur l'entrée en zone Gold.
ZONE_GOLD_ORIGIN_GROUPS = {"ORIGINE POSSESSION", "ORIGINE", "POSSESSION ENTREE 22M", "ENTREE 22M"}
ZONE_GOLD_DETAIL_GROUPS = {"DETAIL RESULTAT", "DETAIL", "RESULTAT DETAIL"}


# Fenêtres de rattachement d'une action de score à une entrée en zone Gold (secondes
# vidéo) : l'essai peut être codé un peu avant le début de l'entrée, la pénalité est
# tirée après la fin de l'entrée, la transformation suit l'essai d'une à deux minutes.
GOLD_SCORE_BEFORE = 20
GOLD_SCORE_AFTER = 150
GOLD_CONVERSION_AFTER = 240


def _zone_22(inst):
    """Descripteur « 22 » / « Hors 22 » posé sur une pénalité ou un drop (critère de Téo
    pour les points par entrée) : True = tiré dans les 22m, False = hors 22, None = pas de
    descripteur."""
    verdict = None
    for lab in inst.get("labels") or []:
        txt = " ".join(_normalize_tag(lab.get("text")).replace("-", " ").split())
        if txt in ("HORS 22", "HORS 22M", "HORS DES 22", "HORS DES 22M"):
            return False
        if txt in ("22", "22M", "DANS LES 22", "DANS LES 22M"):
            verdict = True
    return verdict


def _points_par_entree_22(events, side):
    """Points comptés pour les points par entrée (règle de Téo, octobre 2026) : tous les
    essais et toutes les transformations de l'équipe, plus les pénalités et drops RÉUSSIS
    qui portent le descripteur « 22 » ; ceux marqués « Hors 22 » (ou sans descripteur)
    ne comptent pas. Renvoie None si aucune pénalité ni aucun drop du match ne porte de
    descripteur 22 / Hors 22 pour cette équipe (XML d'avant ce critère) : on garde alors
    l'ancienne méthode (points rattachés à chaque entrée)."""
    kicks = [e for e in events if e["side"] == side and e["kind"] in ("penalties", "drops")]
    if kicks and not any(_zone_22(e["inst"]) is not None for e in kicks):
        return None
    if not kicks and not any(_zone_22(e["inst"]) is not None for e in events
                             if e["kind"] in ("penalties", "drops")):
        return None
    total = 0
    for e in events:
        if e["side"] != side:
            continue
        if e["kind"] in ("tries", "conversions"):
            total += e["points"]
        elif _zone_22(e["inst"]) is True:
            total += e["points"]
    return total


def _attach_entry_points(rows, events, side):
    """Points marqués à la suite de chaque entrée en zone Gold, lus sur les codes de
    score du match (Essai, Transfo, Pénalité, Drop) plutôt que sur des labels saisis à la
    main : chaque action de score de l'équipe est rattachée à la dernière entrée qui a
    commencé avant elle (et pas plus de GOLD_SCORE_AFTER s après sa fin), et une
    transformation suit son essai. Une entrée sans action de score vaut 0. Seule
    exception : une entrée finie en essai sans code Essai rattachable garde son label
    "Points" s'il existe, sinon reste None (signalée à l'écran)."""
    team = [e for e in events if e["side"] == side]
    for r in rows:
        r["points"] = 0
        r["points_auto"] = True
    used = set()
    for idx, e in enumerate(team):
        if e["kind"] == "conversions":
            continue
        if e["kind"] in ("penalties", "drops") and _zone_22(e["inst"]) is False:
            continue  # tir « Hors 22 » : ne compte pour aucune entrée
        best = None
        for r in rows:
            result = _normalize_tag(r["result"])
            # Une pénalité ne compte que pour une entrée finie sur pénalité obtenue, un
            # drop pour une entrée qui n'a pas fini sur ballon perdu : évite d'attribuer
            # à l'entrée précédente une pénalité tentée de loin quelques instants après.
            if e["kind"] == "penalties" and "PENALITE" not in result:
                continue
            if e["kind"] == "drops" and r["result_class"] == "neg":
                continue
            if r["start"] - GOLD_SCORE_BEFORE <= e["start"] <= r["end"] + GOLD_SCORE_AFTER:
                if best is None or r["start"] > best["start"]:
                    if r["start"] <= e["start"] + GOLD_SCORE_BEFORE:
                        best = r
        if best is None:
            continue
        best["points"] += e["points"]
        used.add(idx)
        if e["kind"] == "tries":
            # Transformation : le premier tir de l'équipe après l'essai, avant l'essai suivant.
            for j in range(idx + 1, len(team)):
                nxt = team[j]
                if nxt["kind"] == "tries" or nxt["start"] > e["start"] + GOLD_CONVERSION_AFTER:
                    break
                if nxt["kind"] == "conversions" and j not in used:
                    best["points"] += nxt["points"]
                    used.add(j)
                    break
    for r in rows:
        if _normalize_tag(r["result"]) == "ESSAI" and r["points"] == 0:
            r["points"] = r.get("label_points")
            r["points_auto"] = False


@memo_contenu
def compute_zone_gold_log(instances, own_points=None, adverse_points=None, overrides=None):
    """Journal des entrées en zone Gold (22m adverse pour nous / notre 22m pour
    l'adversaire), façon page 'Zone Gold' du rapport vidéo : liste des entrées
    avec résultat, + comparatif nombre d'entrées / ballons perdus / % efficacité
    / points par entrée pour les deux équipes.

    Ne reconnaît que les codes dont un des "mots" est GOLD et qui portent un
    label de résultat (groupe contenant "Resultat Z.Marque" ou une variante
    proche) — les tags de zone sans résultat (simple occupation de terrain) sont
    ignorés. Renvoie None si rien de tel n'est tagué dans ce match (ancienne
    convention, ou pas encore taggé).

    Points par entrée (règle d'octobre 2026, dès que les tirs portent le descripteur
    « 22 » / « Hors 22 ») = tous les essais + transformations + pénalités et drops réussis
    marqués « 22 », divisés par le nombre d'entrées (voir _points_par_entree_22).
    Sans ce descripteur (anciens XML) : points marqués À LA SUITE d'une entrée en zone Gold (essais,
    transformations, pénalités réussies dans les 22m), divisés par le nombre d'entrées —
    pas le score total du match (une pénalité de loin n'a rien à voir avec l'efficacité
    dans les 22m). Ces points sont calculés à partir des codes de score du match (voir
    _attach_entry_points) : plus besoin de label "Points" sur l'entrée. Pour un match
    sans aucun code de score, on retombe sur les labels "Points" posés sur les entrées
    (ancienne méthode), et None si rien n'est tagué plutôt qu'un faux 0.

    own_points / adverse_points : conservés pour compatibilité d'appel, plus utilisés
    (c'était le score total du match, ce qui faussait le ratio).
    """
    adv_token = _detect_adverse_token(instances)
    own_rows, adv_rows = [], []
    events = _scoring_events(instances, adv_token)
    period_of = _period_lookup(instances)
    half_time = detect_half_time(instances)
    if overrides:
        starts = {"own": [], "adverse": []}
        for inst in instances:
            tk = _normalize_tag(inst.get("code_raw")).split()
            if "GOLD" not in tk:
                continue
            if not any(_normalize_tag(l.get("group")) in ZONE_GOLD_RESULT_GROUPS for l in inst.get("labels") or []):
                continue
            adv = (tk[-1] in ("A", "ADV", "ADVERSE") or tk[0] in ("ADV", "ADVERSE")
                   or (adv_token and tk[0] == adv_token))
            starts["adverse" if adv else "own"].append(inst.get("start"))
        overrides = {side: (recaler_cles(v, starts.get(side, [])) if side in starts and isinstance(v, dict) else v)
                     for side, v in overrides.items()}
    for inst in instances:
        tokens = _normalize_tag(inst.get("code_raw")).split()
        if "GOLD" not in tokens:
            continue
        # Suffixe "A" (ancien/alternatif gabarit de zone) OU préfixe d'équipe en tête
        # ("USC GOLD" — le vrai nom de l'adversaire, détecté par match).
        is_adverse = (tokens[-1] in ("A", "ADV", "ADVERSE")
                      or tokens[0] in ("ADV", "ADVERSE")
                      or (adv_token and tokens[0] == adv_token))
        result = origine = detail = None
        for lab in inst.get("labels") or []:
            groupe = _normalize_tag(lab.get("group"))
            if groupe in ZONE_GOLD_RESULT_GROUPS and result is None:
                result = (lab.get("text") or "").strip()
            elif groupe in ZONE_GOLD_ORIGIN_GROUPS and origine is None:
                origine = (lab.get("text") or "").strip()
            elif groupe in ZONE_GOLD_DETAIL_GROUPS and detail is None:
                detail = (lab.get("text") or "").strip()
        if result is None:
            continue  # tag d'occupation de zone, pas une entrée avec résultat
        entry_points = None
        for lab in inst.get("labels") or []:
            if _normalize_tag(lab.get("group")) == "POINTS":
                try:
                    entry_points = (entry_points or 0) + int((lab.get("text") or "").strip())
                except ValueError:
                    pass
        side = "adverse" if is_adverse else "own"
        key = gold_entry_key(inst.get("start"))
        manual = ((overrides or {}).get(side) or {}).get(key) or {}
        # Le résultat vient TOUJOURS du XML (label « Resultat Z.Marque »), rangé dans l'une
        # des 5 catégories ; seule la façon d'entrer dans les 22m se saisit sur le site.
        choice = _gold_default_choice(result)
        label, tone = ZONE_GOLD_CHOICE_INFO[choice]
        origine_txt = manual.get("origine") if manual.get("origine") is not None else origine
        row = {
            "key": key,
            "start": inst.get("start"),
            "end": inst.get("end") or inst.get("start"),
            "side": side,
            "result": result,
            "choice": choice,
            "result_class": tone,
            "result_display": label,
            "origine": origine_txt.upper() if origine_txt else None,
            "half": (2 if (inst.get("start") or 0) >= half_time else 1) if half_time is not None
                    else (2 if period_of(inst) in ("40-60", "60-80") else 1),
            "points": entry_points,
            "label_points": entry_points,
        }
        (adv_rows if is_adverse else own_rows).append(row)

    if not own_rows and not adv_rows:
        return None

    own_rows.sort(key=lambda r: r["start"])
    adv_rows.sort(key=lambda r: r["start"])
    if events:
        _attach_entry_points(own_rows, events, "own")
        _attach_entry_points(adv_rows, events, "adverse")

    def _summary(rows, side):
        total = len(rows)
        lost = sum(1 for r in rows if r["result_class"] == "neg")
        positive = sum(1 for r in rows if r["result_class"] == "pos")
        tagged = [r for r in rows if r["points"] is not None]
        points = sum(r["points"] for r in tagged)
        # Critère « 22 » (dès qu'il est tagué dans le match) : essais + transformations +
        # pénalités / drops « 22 », quelle que soit l'entrée à laquelle on les rattache.
        points_22 = _points_par_entree_22(events, side) if events else None
        if points_22 is not None and total:
            points, tagged = points_22, rows
        return {
            "rows": rows,
            "total": total,
            "ballons_perdus": lost,
            "efficacite": round(100 * positive / total, 1) if total else None,
            "points": points if tagged else None,
            "points_par_entree": round(points / total, 2) if (tagged and total) else None,
            # Contrôle de tagging : une entrée finie en essai sans label "Points" fausse
            # le ratio (l'essai compterait pour 0) — signalé à l'écran.
            "essais_sans_points": sum(1 for r in rows if r["points"] is None
                                      and _normalize_tag(r["result"]) == "ESSAI"),
            "origines_taguees": sum(1 for r in rows if r["origine"]),
        }

    return {
        "own": _summary(own_rows, "own"),
        "adverse": _summary(adv_rows, "adverse"),
        "adv_token": adv_token,
    }


def gold_points_par_entree_matchs(instances_par_match, side="own"):
    """Points par entrée sur plusieurs matchs, avec EXACTEMENT le calcul de la page Zone
    Gold (compute_zone_gold_log, règle « 22 » comprise) : chaque match est calculé à part
    (les temps vidéo de deux matchs ne se mélangent pas), puis total des points ÷ total
    des entrées. Sert aux moyennes saison (flèches de comparaison) et aux indicateurs
    par match. None si aucun match n'a d'entrée Gold avec des points connus."""
    points = entrees = 0
    for insts in instances_par_match:
        g = compute_zone_gold_log(insts or [])
        d = (g or {}).get(side) or {}
        if d.get("points") is None or not d.get("total"):
            continue
        points += d["points"]
        entrees += d["total"]
    return round(points / entrees, 2) if entrees else None


    # ---- Entraînement (suivi du volume par thème, saisie manuelle) ---------------
# Taxonomie fournie par Téo (grille de suivi du coach) : 5 grandes catégories, chacune
# divisée en sous-catégories, chacune listant des éléments précis travaillés à l'entraînement.
# Rien ici ne vient du XML Sportscode : c'est une liste de référence saisie manuellement,
# séance par séance, pour suivre combien de fois (et combien de temps) chaque thème est abordé.
TRAINING_TAXONOMY = {
    "Attaque": {
        "Individual Attack": [
            "Catch and pass", "Passing under pressure", "Ball carry techniques",
            "Footwork and evasion", "Acceleration into contact", "Offloads",
            "Finishing", "Kicking in attack", "Decision making",
        ],
        "Unit Attack": [
            "Pod play", "Forward handling", "Backline attack", "Strike plays",
            "Multi-phase attack", "Support lines", "Width and depth", "Continuity",
        ],
        "Team Attack": [
            "Shape", "Tempo", "Territory vs possession", "Transition attack",
            "Counter attack", "Red zone attack", "Exit attack", "Advantage play",
        ],
    },
    "Défense": {
        "Individual Defence": [
            "Tackle technique", "Tracking", "Dominant collisions", "Chop tackles",
            "Ball steals", "Defensive footwork",
        ],
        "Unit Defence": [
            "Fold defence", "Drift defence", "Blitz defence", "Line speed",
            "Connection", "Edge defence", "Goal-line defence",
        ],
        "Team Defence": [
            "Defensive systems", "Transition defence", "Kick chase",
            "Defensive communication", "Turnover response", "Pressure strategies",
        ],
        "Defensive Ruck": [
            "Jackal", "Counter-ruck", "Defensive decision making", "Ruck organisation",
        ],
    },
    "Contact": {
        "Ball Carry": [
            "Winning collisions", "Leg drive", "Body position",
            "Ball presentation", "Fighting through contact",
        ],
        "Cleanout": [
            "Accuracy", "Power", "Decision making", "Speed",
        ],
    },
    "Set Piece": {
        "Scrum": [
            "Individual technique", "Unit cohesion", "Stability",
            "Attack from scrum", "Defensive scrum", "Scrum exits",
        ],
        "Lineout": [
            "Throwing", "Jumping", "Lifting", "Calling", "Movement",
            "Maul launch", "Defensive lineout",
        ],
        "Restart": [
            "Kick receipt", "Contestable restarts", "Receiving organisation", "Exit structures",
        ],
    },
    "Jeu au pied": {
        "Technique": [
            "Punt", "Spiral", "Box kick", "Chip", "Grubber", "Drop-out", "Goal kicking",
        ],
        "Tactique": [
            "Exit kicking", "Contestable kicking", "Territory",
            "Kick return", "Kick pressure", "Kick chase",
        ],
    },
}


def compute_training_volume(sessions):
    """sessions : liste de séances (dicts avec 'id' et 'items' = liste de
    {category, subcategory, element, minutes}). Calcule, pour chaque catégorie >
    sous-catégorie > élément de TRAINING_TAXONOMY, le nombre de séances distinctes où cet
    élément a été coché et le total de minutes renseignées. 'minutes' reste None pour un
    élément si aucune séance n'a jamais précisé de durée dessus (distingue '0 minute
    saisie' de 'pas de data'), pour ne pas afficher un faux 0 dans le template."""
    stats = defaultdict(lambda: {"session_ids": set(), "minutes": 0, "has_minutes": False})
    for s in sessions:
        for item in (s.get("items") or []):
            key = (item.get("category"), item.get("subcategory"), item.get("element"))
            stats[key]["session_ids"].add(s["id"])
            if item.get("minutes") is not None:
                stats[key]["minutes"] += item["minutes"]
                stats[key]["has_minutes"] = True

    categories = []
    for cat_name, subcats in TRAINING_TAXONOMY.items():
        cat_session_ids = set()
        cat_minutes = 0
        cat_has_minutes = False
        subcat_list = []
        for subcat_name, elements in subcats.items():
            subcat_session_ids = set()
            subcat_minutes = 0
            subcat_has_minutes = False
            element_list = []
            for element in elements:
                d = stats.get((cat_name, subcat_name, element))
                if d:
                    element_list.append({
                        "name": element,
                        "session_count": len(d["session_ids"]),
                        "minutes": d["minutes"] if d["has_minutes"] else None,
                    })
                    subcat_session_ids |= d["session_ids"]
                    subcat_minutes += d["minutes"]
                    subcat_has_minutes = subcat_has_minutes or d["has_minutes"]
                else:
                    element_list.append({"name": element, "session_count": 0, "minutes": None})
            subcat_list.append({
                "name": subcat_name,
                "session_count": len(subcat_session_ids),
                "minutes": subcat_minutes if subcat_has_minutes else None,
                "elements": element_list,
            })
            cat_session_ids |= subcat_session_ids
            cat_minutes += subcat_minutes
            cat_has_minutes = cat_has_minutes or subcat_has_minutes
        categories.append({
            "name": cat_name,
            "session_count": len(cat_session_ids),
            "minutes": cat_minutes if cat_has_minutes else None,
            "subcategories": subcat_list,
        })

    return {"categories": categories, "total_sessions": len(sessions)}


def compute_subcategory_breakdown(volume):
    """Aplatit les sous-catégories d'un volume (compute_training_volume) en une liste prête
    pour un graphique camembert : une part par sous-catégorie effectivement travaillée sur
    la période. Utilise les minutes comme poids si TOUTES les sous-catégories actives ont
    une durée renseignée cette période, sinon retombe sur le nombre de séances — pour ne
    jamais mélanger deux unités différentes (minutes et séances) dans le même camembert."""
    active = [sub for cat in volume["categories"] for sub in cat["subcategories"] if sub["session_count"] > 0]
    if not active:
        return {"labels": [], "values": [], "metric": None}
    use_minutes = all(s["minutes"] is not None for s in active)
    if use_minutes:
        return {"labels": [s["name"] for s in active], "values": [s["minutes"] for s in active], "metric": "minutes"}
    return {"labels": [s["name"] for s in active], "values": [s["session_count"] for s in active], "metric": "séances"}


_MONTHS_FR = [
    "Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
    "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre",
]


# Lundi de la "Semaine 1" de la saison (reprise de la présaison, donné par Téo :
# la semaine du 13 au 19 juillet 2026 est la Semaine 3, donc la Semaine 1 démarre
# le lundi 29 juin 2026). Toute la numérotation "Semaine N" du rapport se cale sur
# cette date plutôt que sur le numéro de semaine calendaire (ISO), qui ne correspond
# pas au découpage du club.
SEASON_WEEK1_MONDAY = datetime(2026, 6, 29).date()


def _week_label(d):
    monday = d - timedelta(days=d.weekday())
    sunday = monday + timedelta(days=6)
    week_number = (monday - SEASON_WEEK1_MONDAY).days // 7 + 1
    if week_number < 1:
        return f"Avant-saison ({monday.strftime('%d/%m')} au {sunday.strftime('%d/%m/%Y')})"
    return f"Semaine {week_number} ({monday.strftime('%d/%m')} au {sunday.strftime('%d/%m/%Y')})"


def _month_label(d):
    return f"{_MONTHS_FR[d.month - 1]} {d.year}"


def group_training_sessions_by_period(sessions, period="week"):
    """Regroupe les séances par semaine calendaire (ISO) ou par mois, et calcule pour
    chaque période le volume par catégorie/sous-catégorie/élément (compute_training_volume)
    sur les seules séances de cette période. Pour le rapport coach hebdo/mensuel : pas
    besoin du détail jour par jour, juste le temps passé par thème sur la période. Périodes
    triées de la plus récente à la plus ancienne. Les séances sans date valide sont ignorées."""
    groups = {}
    for s in sessions:
        raw_date = s.get("session_date")
        if not raw_date:
            continue
        try:
            d = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        if period == "month":
            key = (d.year, d.month)
            label = _month_label(d)
        else:
            iso_year, iso_week, _ = d.isocalendar()
            key = (iso_year, iso_week)
            label = _week_label(d)
        groups.setdefault(key, {"label": label, "sessions": []})
        groups[key]["sessions"].append(s)

    periods = []
    for key in sorted(groups.keys(), reverse=True):
        g = groups[key]
        volume = compute_training_volume(g["sessions"])
        periods.append({
            "label": g["label"],
            "session_count": len(g["sessions"]),
            "volume": volume,
            "breakdown": compute_subcategory_breakdown(volume),
        })
    return periods
# ---- Data Analyse (corrélation indicateurs / victoire-défaite) --------------
# Jeu d'indicateurs par match, réutilisant les fonctions déjà utilisées sur les pages
# sectorielles (Attaque/Défense/Ruck/Touches/Mêlée). 'higher_is_better' indique le sens
# souhaité (ex: plus de réussite au plaquage = mieux, mais moins de pertes de balle = mieux)
# pour que le calcul d'écart victoire/défaite pointe dans le bon sens.
KPI_DEFINITIONS = [
    {"key": "bip_minutes", "label": "Temps de jeu effectif (Ball in Play)", "unit": " min", "higher_is_better": True},
    {"key": "possession_pct", "label": "Possession", "unit": "%", "higher_is_better": True},
    {"key": "occupation_pct", "label": "Occupation du terrain", "unit": "%", "higher_is_better": True},
    {"key": "tackle_pct", "label": "Réussite au plaquage", "unit": "%", "higher_is_better": True},
    {"key": "lineout_pct", "label": "Réussite en touche", "unit": "%", "higher_is_better": True},
    {"key": "scrum_pct", "label": "Réussite en mêlée", "unit": "%", "higher_is_better": True},
    {"key": "points_per_entry", "label": "Points par entrée en zone d'attaque", "unit": "", "higher_is_better": True},
    {"key": "offloads", "label": "Offloads", "unit": "", "higher_is_better": True},
    {"key": "breaks", "label": "Franchissements (breaks)", "unit": "", "higher_is_better": True},
    {"key": "lost_balls", "label": "Pertes de balle", "unit": "", "higher_is_better": False},
    {"key": "turnovers_won", "label": "Turnovers gagnés", "unit": "", "higher_is_better": True},
    {"key": "discipline", "label": "Fautes concédées (discipline)", "unit": "", "higher_is_better": False},
    {"key": "ruck_speed_fast_pct", "label": "Rucks joués en moins de 3s", "unit": "%", "higher_is_better": True},
    {"key": "duels_aeriens_pct", "label": "Réussite duels aériens", "unit": "%", "higher_is_better": True},
    {"key": "contre_ruck", "label": "Contre-rucks gagnés", "unit": "", "higher_is_better": True},
]


